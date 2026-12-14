"""Backtest (spec 4.8): when did a method/build first have >= 2 independent verified sources?"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from poe2gp.links import ninja_builds_url
from poe2gp.research.score import NEGATIVE_STANCES, VERIFIED_MIN, normalize_stance, parse_ts

logger = logging.getLogger(__name__)

DEFAULT_WINDOWS: tuple[str, ...] = ("week-1", "week-2", "week-4", "end")
MIN_SOURCES = 2
WATCH_SOURCES = 1
PRE_LEAGUE_DAYS = 30  # content up to this long before the start is "pre-league", older is dropped
POB_SOURCE_ID = -1  # shared id of an entity's PoB claims
IN_PLACE_KINDS = ("guide", "wiki")  # edited in place: their dates cannot place them in a window
_WINDOW = re.compile(r"^(week|day)-(\d+)$")
_TABLES = {"method": "farm_methods", "build": "builds"}


@dataclass(frozen=True)
class BacktestRow:
    entity_type: str
    entity_id: int
    name: str
    first_window: str | None  # first window with >= 2 distinct verified sources (None = never)
    first_watch: str | None  # first window with >= 1 distinct verified source (None = never)
    rank: int  # 1 = highest final confidence within its type
    confidence: float
    evidence_score: float
    verified_sources: int  # distinct verified sources overall (older-than-league content excluded)
    window_counts: dict[str, int] = field(default_factory=dict)
    pre_league: int = 0  # distinct verified sources dated in [start-30d, start): not in any window
    in_place: int = 0  # guide/wiki sources: counted only in "end", never toward first signal


def _window_end(window: str, start: datetime) -> datetime | None:
    """Cut-off of a window; None for 'end' (everything counts, dated or not)."""
    if window == "end":
        return None
    m = _WINDOW.match(window)
    if m is None:
        raise ValueError(f"unknown backtest window {window!r} (use week-N, day-N or end)")
    unit = timedelta(weeks=1) if m.group(1) == "week" else timedelta(days=1)
    return start + int(m.group(2)) * unit


def compute_backtest(
    conn: sqlite3.Connection,
    league_id: int,
    *,
    windows: tuple[str, ...] = DEFAULT_WINDOWS,
) -> list[BacktestRow]:
    """Per method and build: first window with >= 2 distinct verified sources + final rank.

    Windows are cumulative and measured from the league's `start_at`; a window counts sources
    dated in [start, cutoff]. A claim is dated by its source's `published_at`, else its own (the
    same precedence as scoring); undated claims, and dates an agent supplied, only count toward
    "end". Content from the 30 days before the start is reported in `pre_league` only, older
    content (flagged `before_league`) and `after_league` claims never count. Guide/wiki sources
    are edited in place, so they count toward "end" and `in_place` but never toward a window.
    """
    league = conn.execute(
        "SELECT name, start_at FROM leagues WHERE id = ?", (league_id,)
    ).fetchone()
    if league is None:
        raise ValueError(f"league {league_id} not found")
    start = parse_ts(league["start_at"])
    if start is None:
        raise ValueError(
            f"league {league['name']!r} has no start_at; set it (admin league edit) "
            "before backtesting"
        )
    ends = [(w, _window_end(w, start)) for w in windows]

    claims = conn.execute(
        """
        SELECT c.entity_type, c.entity_id, c.source_id, c.quote_verified, s.kind,
               COALESCE(s.published_at, c.published_at) AS at,
               COALESCE(json_extract(c.data_json, '$.before_league'), 0) AS before,
               json_extract(c.data_json, '$.stance') AS stance,
               COALESCE(json_extract(c.data_json, '$.date_from_agent'), 0) AS agent_date
        FROM claims c JOIN sources s ON s.id = c.source_id
        WHERE c.league_id = ? AND c.entity_type IN ('method', 'build')
          AND c.quote_verified >= ?
          AND COALESCE(json_extract(c.data_json, '$.after_league'), 0) = 0
        """,
        (league_id, VERIFIED_MIN),
    ).fetchall()
    pre_start = start - timedelta(days=PRE_LEAGUE_DAYS)
    per_entity: dict[tuple[str, int], list[tuple[int, datetime | None, bool]]] = {}
    pre_league: dict[tuple[str, int], set[int]] = {}
    in_place: dict[tuple[str, int], set[int]] = {}
    for c in claims:
        at = None if c["agent_date"] else parse_ts(c["at"])
        key = (c["entity_type"], int(c["entity_id"]))
        # all PoB files of one entity are one pseudo-source (same rule as scoring)
        sid = POB_SOURCE_ID if c["kind"] == "pob" else int(c["source_id"])
        if normalize_stance(c["stance"]) in NEGATIVE_STANCES:
            continue  # nerfed/outdated content supports nothing
        if c["before"] or (at is not None and at < pre_start):
            continue  # older-than-league content never counts
        # date-only values (midnight) are compared by calendar day, so a post dated the start
        # day itself is not "before the league"
        day_start = start.replace(hour=0, minute=0, second=0, microsecond=0)
        if at is not None and at < (
            day_start if at == at.replace(hour=0, minute=0, second=0) else start
        ):
            pre_league.setdefault(key, set()).add(sid)
            continue
        windowed = c["kind"] not in IN_PLACE_KINDS
        if not windowed:
            in_place.setdefault(key, set()).add(sid)
        per_entity.setdefault(key, []).append((sid, at if windowed else None, windowed))

    rows: list[BacktestRow] = []
    for entity_type, table in _TABLES.items():
        entities = conn.execute(
            f"SELECT id, name, confidence, evidence_score FROM {table} "
            "WHERE league_id = ? AND status != 'rejected' "
            "ORDER BY confidence DESC, evidence_score DESC, name",
            (league_id,),
        ).fetchall()
        for rank, e in enumerate(entities, 1):
            ekey = (entity_type, int(e["id"]))
            mentions = per_entity.get(ekey, [])
            counts: dict[str, int] = {}
            first: str | None = None
            watch: str | None = None
            for window, cutoff in ends:
                sources = {
                    sid
                    for sid, at, _windowed in mentions
                    if (cutoff is None) or (at is not None and at <= cutoff)
                }
                counts[window] = len(sources)
                if watch is None and len(sources) >= WATCH_SOURCES:
                    watch = window
                if first is None and len(sources) >= MIN_SOURCES:
                    first = window
            rows.append(
                BacktestRow(
                    entity_type=entity_type,
                    entity_id=int(e["id"]),
                    name=str(e["name"]),
                    first_window=first,
                    first_watch=watch,
                    rank=rank,
                    confidence=float(e["confidence"]),
                    evidence_score=float(e["evidence_score"]),
                    verified_sources=len(
                        {sid for sid, _, _ in mentions} | pre_league.get(ekey, set())
                    ),
                    window_counts=counts,
                    pre_league=len(pre_league.get(ekey, set())),
                    in_place=len(in_place.get(ekey, set())),
                )
            )
    return rows


def _cell(text: Any) -> str:
    return " ".join(str(text).split()).replace("|", "/")


def render_backtest_md(conn: sqlite3.Connection, league_id: int, rows: list[BacktestRow]) -> str:
    """Markdown table: how early could we have known (first signal vs final rank)."""
    league = conn.execute("SELECT * FROM leagues WHERE id = ?", (league_id,)).fetchone()
    lines = [f"# Backtest: {league['name']}", ""]
    lines.append(
        f"Start: {league['start_at'] or '-'}  End: {league['end_at'] or '-'}. "
        "First signal = first window with at least 2 distinct sources that have a verified quote "
        "dated inside that window. First watch = first window with at least 1 such source. "
        "Pre-league = verified sources from the 30 days before the "
        "start (not in any window); older content is ignored. Guide/wiki pages are edited in "
        "place, so they only count toward 'end' (column G/W), never toward a first signal."
    )
    if league["ninja_url"]:
        links = ", ".join(
            f"[{w}]({ninja_builds_url(league['ninja_url'], timemachine=w)})"
            for w in ("week-1", "week-2", "week-4")
        )
        lines.append(f"poe.ninja time machine: {links}")
    lines.append("")
    if not rows:
        return "\n".join([*lines, "No methods or builds yet.", ""])
    windows = list(rows[0].window_counts)
    for entity_type, title in (("method", "Methods"), ("build", "Builds")):
        subset = [r for r in rows if r.entity_type == entity_type]
        if not subset:
            continue
        lines += [f"## {title}", ""]
        lines.append(
            "| Final rank | Name | First signal | First watch | Confidence | Evidence | "
            "Sources | " + " | ".join(windows) + " | Pre-league | G/W |"
        )
        lines.append("|" + "---|" * (9 + len(windows)))
        order = sorted(
            subset,
            key=lambda r: (
                r.first_window is None,
                windows.index(r.first_window) if r.first_window else 0,
                r.rank,
            ),
        )
        for r in order:
            counts = " | ".join(str(r.window_counts[w]) for w in windows)
            lines.append(
                f"| {r.rank} | {_cell(r.name)} | {r.first_window or 'never'} | "
                f"{r.first_watch or 'never'} | {r.confidence:.2f} | {r.evidence_score:.2f} | "
                f"{r.verified_sources} | {counts} | "
                f"{r.pre_league} | {r.in_place} |"
            )
        lines.append("")
    return "\n".join(lines)
