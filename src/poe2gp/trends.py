"""Trend snapshots (poe.ninja class shares) and emerging-entity detection."""

from __future__ import annotations

import logging
import math
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import httpx

from poe2gp.research import playstyle
from poe2gp.research.score import NEGATIVE_STANCES, normalize_stance

logger = logging.getLogger(__name__)

BUILD_INDEX_URL = "https://poe.ninja/poe2/api/data/build-index-state"
_USER_AGENT = "poe2-groupplay/0.1"
_TIMEOUT = 20.0


def _parse_ts(value: object) -> datetime | None:
    """Parse ISO-ish timestamps/dates (naive = UTC); None when unparseable."""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _finite(value: object) -> float | None:
    """Float for real numbers (not bool/str/NaN/inf), else None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def snapshot_ninja_classes(
    conn: sqlite3.Connection, client: httpx.Client, league: Mapping, now: datetime
) -> int:
    """Fetch poe.ninja build-index state and store class shares for ``league``.

    Inserts one ``ninja_class_share`` row per class plus a ``ninja_total`` row.
    Returns the number of rows inserted, or 0 if a total snapshot already exists
    for the same UTC date or the request/parsing failed.
    """
    league_id = league["id"]
    day = _iso_z(now)[:10]
    existing = conn.execute(
        "SELECT 1 FROM metric_snapshots WHERE league_id = ? AND kind = 'ninja_total'"
        " AND taken_at LIKE ?",
        (league_id, day + "%"),
    ).fetchone()
    if existing is not None:
        logger.debug("ninja snapshot already taken for league %s on %s", league_id, day)
        return 0
    try:
        resp = client.get(BUILD_INDEX_URL, headers={"User-Agent": _USER_AGENT}, timeout=_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("ninja build-index fetch failed for league %s: %s", league_id, exc)
        return 0
    if not isinstance(payload, dict):
        logger.warning("ninja build-index payload is not an object")
        return 0
    builds = payload.get("leagueBuilds")
    entry = next(
        (
            e
            for e in (builds if isinstance(builds, list) else [])
            if isinstance(e, dict) and e.get("leagueUrl") == league["ninja_url"]
        ),
        None,
    )
    if entry is None:
        logger.warning("no ninja entry with leagueUrl=%r", league["ninja_url"])
        return 0
    taken_at = _iso_z(now)
    total = _finite(entry.get("total"))
    rows: list[tuple[int, str, str, str, float]] = [
        (league_id, taken_at, "ninja_total", "total", total if total is not None else 0.0)
    ]
    stats = entry.get("statistics")
    for stat in stats if isinstance(stats, list) else []:
        if not isinstance(stat, dict) or not isinstance(stat.get("class"), str):
            logger.debug("skipping malformed ninja statistic: %r", stat)
            continue
        share = _finite(stat.get("percentage"))
        if share is None:
            logger.debug("skipping ninja statistic without a numeric share: %r", stat)
            continue
        rows.append((league_id, taken_at, "ninja_class_share", stat["class"], share))
    conn.executemany(
        "INSERT INTO metric_snapshots (league_id, taken_at, kind, key, value)"
        " VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    logger.info("stored %d ninja metric rows for league %s", len(rows), league_id)
    return len(rows)


def class_risers(
    conn: sqlite3.Connection, league_id: int, now: datetime, days: int = 3, min_delta: float = 1.0
) -> list[dict]:
    """Classes whose latest share rose by at least ``min_delta`` vs ``days`` ago."""
    now_iso = _iso_z(now)
    cutoff = _iso_z(now - timedelta(days=days))
    rows = conn.execute(
        "SELECT key, taken_at, value FROM metric_snapshots"
        " WHERE league_id = ? AND kind = 'ninja_class_share' AND taken_at <= ?"
        " ORDER BY taken_at",
        (league_id, now_iso),
    ).fetchall()
    before: dict[str, float] = {}
    after: dict[str, float] = {}
    for key, taken_at, value in rows:
        if taken_at <= cutoff:
            before[key] = value
        after[key] = value
    risers = [
        {"class": key, "before": before[key], "after": value, "delta": value - before[key]}
        for key, value in after.items()
        if key in before and value - before[key] >= min_delta
    ]
    risers.sort(key=lambda r: r["delta"], reverse=True)
    return risers


def _scored_entities(
    conn: sqlite3.Connection, league_id: int, min_trend: float
) -> list[sqlite3.Row]:
    """Builds and farm methods of the league that are not rejected and score at least
    ``min_trend``. Only group-play methods trend (spec D5); carry services never do.

    Builds are unaffected; method rows carry the columns ``playstyle.is_group`` needs
    (group_score, party_size_min, party_size_max) and are filtered on them, with the
    archetype mapping computed once per call.
    """
    rows = conn.execute(
        "SELECT 'build' AS entity_type, id, name, trend_score,"
        " NULL AS group_score, NULL AS party_size_min, NULL AS party_size_max FROM builds"
        " WHERE league_id = ? AND status != 'rejected' AND trend_score >= ?"
        " UNION ALL"
        " SELECT 'method', id, name, trend_score, group_score, party_size_min, party_size_max"
        " FROM farm_methods"
        " WHERE league_id = ? AND status != 'rejected' AND trend_score >= ?"
        " AND (participation IS NULL OR participation != 'service')",
        (league_id, min_trend, league_id, min_trend),
    ).fetchall()
    archetypes = playstyle.method_archetypes(conn, league_id)
    return [
        row
        for row in rows
        if row["entity_type"] != "method"
        or playstyle.is_group(
            {
                "group_score": row["group_score"],
                "party_size_min": row["party_size_min"],
                "party_size_max": row["party_size_max"],
            },
            archetypes.get(row["id"]),
        )
    ]


def _verified_sources(
    conn: sqlite3.Connection,
    league_id: int,
    entity_type: str,
    entity_id: int,
    cutoff_dt: datetime,
) -> int:
    """Distinct verified sources of one entity whose claim date falls in the window.

    A claim's date is its source's ``published_at``, else the claim's own ``published_at``;
    ``created_at`` is never used as a fallback, so claims with no date at all are neutral.
    """
    claim_rows = conn.execute(
        "SELECT c.source_id, COALESCE(s.published_at, c.published_at) AS ts,"
        " json_extract(c.data_json, '$.stance') AS stance"
        " FROM claims c LEFT JOIN sources s ON s.id = c.source_id"
        " WHERE c.league_id = ? AND c.entity_type = ? AND c.entity_id = ?"
        " AND c.quote_verified >= 0.99",
        (league_id, entity_type, entity_id),
    ).fetchall()
    return len(
        {
            c["source_id"]
            for c in claim_rows
            if (ts := _parse_ts(c["ts"])) is not None
            and ts >= cutoff_dt
            # nerfed/outdated sources are no fresh corroboration (same rule as scoring)
            and normalize_stance(c["stance"]) not in NEGATIVE_STANCES
        }
    )


def emerging_entities(
    conn: sqlite3.Connection, league_id: int, now: datetime, threshold: float = 2.0
) -> list[dict]:
    """Entities that are hot and corroborated: ``trend_score >= threshold`` and at least
    ``threshold`` distinct verified sources published within the last 72 hours.

    A claim's date is its source's ``published_at``, else the claim's own ``published_at``;
    ``created_at`` is never used as a fallback, so claims with no date at all are neutral
    (they count toward neither ``sources_72h`` nor the emerging gate).
    """
    cutoff_dt = now.astimezone(UTC) - timedelta(hours=72)
    out: list[dict] = []
    for row in _scored_entities(conn, league_id, threshold):
        sources = _verified_sources(conn, league_id, row["entity_type"], row["id"], cutoff_dt)
        if sources >= threshold:
            out.append(
                {
                    "entity_type": row["entity_type"],
                    "id": row["id"],
                    "name": row["name"],
                    "trend_score": row["trend_score"],
                    "sources_72h": sources,
                }
            )
    out.sort(key=lambda e: e["trend_score"], reverse=True)
    return out


def watch_entities(
    conn: sqlite3.Connection,
    league_id: int,
    now: datetime,
    min_trend: float = 1.0,
    window_hours: int = 168,
    emerging_ids: set[tuple[str, int]] | None = None,
) -> list[dict]:
    """Entities with at least 1 verified source in the last 7 days.

    Same as ``emerging_entities`` but the corroboration gate is one distinct verified
    source in the last ``window_hours`` (default 7 days); entities that already qualify
    as emerging (default threshold) are excluded. Pass ``emerging_ids`` to reuse ids
    computed by an ``emerging_entities`` call instead of recomputing them here.
    """
    cutoff_dt = now.astimezone(UTC) - timedelta(hours=window_hours)
    if emerging_ids is None:
        emerging_ids = {
            (e["entity_type"], e["id"]) for e in emerging_entities(conn, league_id, now)
        }
    out: list[dict] = []
    for row in _scored_entities(conn, league_id, min_trend):
        if (row["entity_type"], row["id"]) in emerging_ids:
            continue
        sources = _verified_sources(conn, league_id, row["entity_type"], row["id"], cutoff_dt)
        if sources >= 1:
            out.append(
                {
                    "entity_type": row["entity_type"],
                    "id": row["id"],
                    "name": row["name"],
                    "trend_score": row["trend_score"],
                    "sources_7d": sources,
                }
            )
    out.sort(key=lambda e: e["trend_score"], reverse=True)
    return out
