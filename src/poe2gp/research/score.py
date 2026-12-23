"""Evidence / confidence / trend scoring (spec 4.7 step 6). Pure functions + `rescore_league`."""

from __future__ import annotations

import logging
import math
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from poe2gp import kb
from poe2gp.research.schemas import STANCES

logger = logging.getLogger(__name__)

# A bilibili title with any of these is a repost of a YouTube video, so it is not an
# independent kind: fold it into "youtube" for the diversity cap (reposts aren't new evidence).
_REPOST = re.compile(r"搬运|转载|翻译|熟肉|中字|中文字幕|youtube|油管", re.IGNORECASE)

KIND_WEIGHTS: dict[str, float] = {
    "youtube": 1.0,
    "bilibili": 1.0,
    "guide": 1.0,
    "pob": 1.0,
    "reddit": 0.8,
    "forum": 0.8,
    "tieba": 0.8,
    "wiki": 0.6,
    "ninja": 0.5,
    "other": 0.5,
}
HALF_LIFE_DAYS = 14.0
# claims with these stances (nerfed/outdated content) never support confidence, like
# before_league claims (spec D6)
NEGATIVE_STANCES = frozenset({"nerfed", "outdated"})
# claims about an earlier patch than the league count with this weight (Round 3 T2)
PREVIOUS_PATCH_FACTOR = 0.5
# pre-league claims that name the current league count at half weight (Round 3 D3)
CONFIRMED_OLD_FACTOR = 0.5
_PATCH_RE = re.compile(r"(\d+)\.(\d+)")
# PoB files of one entity collapse into one pseudo-source: N PoB claims add at most one PoB
# weight and "pob" is not a diversity kind (spec D5)
POB_SOURCE: tuple[str, ...] = ("pob",)
POB_ONLY_CAP = 0.3
FOCUS_VALUES: dict[str, float] = {"party": 1.0, "mixed": 0.6, "unknown": 0.3, "solo": 0.0}
CONFIDENCE_SCALE = 3.0
VERIFIED_MIN = 0.99
TREND_RECENT = timedelta(hours=72)
TREND_PRIOR = timedelta(days=7)
TREND_FACTOR = 7.0 / 3.0
_ENTITY_TABLES = {"build": "builds", "method": "farm_methods", "mechanic": "mechanics_facts"}


@dataclass(frozen=True)
class ClaimEvidence:
    """What scoring needs to know about one claim."""

    source_id: int
    kind: str
    quote_verified: float
    at: datetime | None
    focus: float = FOCUS_VALUES["unknown"]  # see focus_value()
    before_league: bool = False  # old content, shown separately; never supports confidence
    stance: str = "neutral"  # recommends|neutral|nerfed|outdated; negative = no support (D6)
    created: datetime | None = None  # row time: only a last_seen fallback, never a content date
    older_patch: bool = False  # claim's league_or_patch names an earlier major.minor patch
    before_league_confirmed: bool = False  # pre-league but its league_or_patch names this league


@dataclass(frozen=True)
class Scores:
    evidence_score: float
    confidence: float
    trend_score: float
    last_seen_at: str | None
    group_score: float = 0.0


def parse_ts(value: Any) -> datetime | None:
    """Parse ISO-ish timestamps / dates (naive = UTC); None when unparseable."""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def kind_weight(kind: str | None) -> float:
    return KIND_WEIGHTS.get(kind or "other", KIND_WEIGHTS["other"])


def quote_factor(quote_verified: float) -> float:
    """1.0 verified, 0.5 half-verified (source blocked us), 0.25 unverified."""
    if quote_verified >= 0.75:
        return 1.0
    if quote_verified >= 0.25:
        return 0.5
    return 0.25


def recency(at: datetime | None, as_of: datetime, half_life: float = HALF_LIFE_DAYS) -> float:
    """Exponential decay (14-day half-life by default); unknown dates get a neutral 0.5."""
    if at is None:
        return 0.5
    age_days = max(0.0, (as_of - at).total_seconds() / 86400.0)
    return float(0.5 ** (age_days / half_life))


def half_life_days(status: str, start_at: str | None, end_at: str | None) -> float:
    """14 d for current leagues; legacy leagues use max(14, league length / 2)."""
    start, end = parse_ts(start_at), parse_ts(end_at)
    if status != "legacy" or start is None or end is None or end <= start:
        return HALF_LIFE_DAYS
    return max(HALF_LIFE_DAYS, (end - start).total_seconds() / 86400.0 / 2.0)


def focus_value(group_focus: str | None, party_evidence_verified: float | None) -> float:
    """Group-play value of one claim: by focus label; a verified party quote overrides all
    but "solo" (a solo-mapping quote in party_evidence_quote must not read as party)."""
    if group_focus == "solo":
        return FOCUS_VALUES["solo"]
    if party_evidence_verified is not None and party_evidence_verified >= VERIFIED_MIN:
        return 1.0
    return FOCUS_VALUES.get(group_focus or "unknown", FOCUS_VALUES["unknown"])


def _patch_version(value: Any) -> tuple[int, int] | None:
    """Major.minor from a patch string ("0.5", "v0.4", "1.0.0"); None when absent."""
    m = _PATCH_RE.search(str(value or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _counts(c: ClaimEvidence) -> bool:
    """True when a claim supports scoring: not before-league, not nerfed/outdated (D5/D6)."""
    return not c.before_league and c.stance not in NEGATIVE_STANCES


def normalize_stance(value: Any) -> str:
    """Lower-cased stance from data_json; missing or unknown -> neutral (D6)."""
    st = str(value or "").strip().lower()
    return st if st in STANCES else "neutral"


def _weighted_source_mean(
    claims: Iterable[ClaimEvidence], as_of: datetime, half_life: float, only_counted: bool
) -> float:
    """Source-deduped weighted mean over non-PoB claims.

    With ``only_counted`` (the default scoring path) before-league and nerfed/outdated
    claims are skipped and recency applies; in the fallback path they are included and
    recency is ignored (only kind weight, quote factor and older-patch factor count).
    """
    weight: dict[int, float] = {}
    focus: dict[int, float] = {}
    for c in claims:
        if c.kind == "pob":  # a PoB shows the build exists, not that it is played in a party
            continue
        if only_counted and not _counts(c):
            continue  # before-league or nerfed/outdated content supports nothing
        w = (
            kind_weight(c.kind)
            * quote_factor(c.quote_verified)
            * (recency(c.at, as_of, half_life) if only_counted else 1.0)
            * (PREVIOUS_PATCH_FACTOR if c.older_patch else 1.0)
            * (CONFIRMED_OLD_FACTOR if c.before_league_confirmed else 1.0)
        )
        weight[c.source_id] = max(weight.get(c.source_id, 0.0), w)
        focus[c.source_id] = max(focus.get(c.source_id, 0.0), c.focus)
    total = sum(weight.values())
    if total <= 0:
        return 0.0
    return sum(weight[s] * focus[s] for s in weight) / total


def group_score(
    claims: Iterable[ClaimEvidence], as_of: datetime, half_life: float = HALF_LIFE_DAYS
) -> float:
    """Source-deduped, weighted mean of the claims' focus values (0 = solo .. 1 = party).

    Each source contributes its best-focused claim, weighted like the evidence score.
    When no claim counts (all before-league or nerfed/outdated, total weight 0), fall
    back to the same mean over ALL non-PoB claims ignoring counts and recency; only if
    that too has zero total weight is the result 0.0.
    """
    claims = list(claims)  # scanned twice below; a generator would be exhausted
    if any(c.kind != "pob" and _counts(c) for c in claims):
        return _weighted_source_mean(claims, as_of, half_life, only_counted=True)
    return _weighted_source_mean(claims, as_of, half_life, only_counted=False)


def diversity_cap(n_kinds: int) -> float:
    if n_kinds <= 0:
        return 0.0
    if n_kinds == 1:
        return 0.6
    if n_kinds == 2:
        return 0.85
    return 1.0


def evidence_score(
    claims: Iterable[ClaimEvidence], as_of: datetime, half_life: float = HALF_LIFE_DAYS
) -> float:
    """Sum over distinct sources of the best claim weight (a source counts once per entity).

    All PoB claims of one entity share the POB_SOURCE key: N PoBs add one PoB weight (spec D5).
    """
    best: dict[Any, float] = {}
    for c in claims:
        if not _counts(c):  # before-league or nerfed/outdated content supports nothing
            continue
        key: Any = POB_SOURCE if c.kind == "pob" else c.source_id
        w = (
            kind_weight(c.kind)
            * quote_factor(c.quote_verified)
            * recency(c.at, as_of, half_life)
            * (PREVIOUS_PATCH_FACTOR if c.older_patch else 1.0)
            * (CONFIRMED_OLD_FACTOR if c.before_league_confirmed else 1.0)
        )
        if w > best.get(key, 0.0):
            best[key] = w
    return sum(best.values())


def confidence(evidence: float, n_kinds: int) -> float:
    """Evidence-based confidence, capped by source-kind diversity (spec 4.7 step 6)."""
    return min(1.0 - math.exp(-evidence / CONFIDENCE_SCALE), diversity_cap(n_kinds))


def trend_score(claims: Iterable[ClaimEvidence], as_of: datetime) -> float:
    """Verified mentions in the last 72 h / max(1, those in the 7 d before) * 7/3."""
    recent_start = as_of - TREND_RECENT
    prior_start = recent_start - TREND_PRIOR
    recent: set[int] = set()
    prior: set[int] = set()
    for c in claims:
        if c.at is None or c.quote_verified < VERIFIED_MIN or not _counts(c):
            continue
        if recent_start < c.at <= as_of:
            recent.add(c.source_id)
        elif prior_start < c.at <= recent_start:
            prior.add(c.source_id)
    return len(recent) / max(1, len(prior)) * TREND_FACTOR


def recent_verified_sources(
    conn: sqlite3.Connection, league_id: int, *, now: datetime | None = None
) -> dict[tuple[str, int], int]:
    """(entity_type, id) -> distinct verified sources in the last 72 h (as_of like rescore)."""
    now = now or datetime.now(UTC)
    claims = load_claims(conn, league_id)
    as_of = _league_as_of(conn, league_id, claims, now)
    start = as_of - TREND_RECENT
    return {
        key: len({c.source_id for c in cs if _recent_verified(c, start, as_of)})
        for key, cs in claims.items()
    }


def _recent_verified(c: ClaimEvidence, start: datetime, as_of: datetime) -> bool:
    return (
        c.at is not None
        and c.quote_verified >= VERIFIED_MIN
        and c.stance not in NEGATIVE_STANCES  # nerfed/outdated sources are no "fresh evidence"
        and not c.older_patch  # earlier-patch content is no "fresh evidence" either
        and not c.before_league_confirmed  # pre-league content is not fresh, even confirmed
        and start < c.at <= as_of
    )


def score_entity(
    claims: list[ClaimEvidence], as_of: datetime, half_life: float = HALF_LIFE_DAYS
) -> Scores:
    claims = list(claims)
    ev = evidence_score(claims, as_of, half_life)
    counted = [c for c in claims if _counts(c)]
    # diversity counts only claims whose quote was (at least half) verified; before-league,
    # negative-stance and "pob" claims are never a kind (spec D5/D6)
    kinds = {c.kind for c in counted if c.quote_verified >= 0.5 and c.kind != "pob"} or {
        c.kind for c in counted if c.kind != "pob"
    }  # nothing verified at all: the cap still applies by raw kinds (the evidence is tiny anyway)
    times = [c.at for c in claims if c.at is not None] or [
        c.created for c in claims if c.created is not None
    ]
    conf = confidence(ev, len(kinds))
    if not kinds and any(c.kind == "pob" for c in counted):
        # PoB-only entity: the PoBs are one pseudo-source and no kind, capped at POB_ONLY_CAP
        conf = min(1.0 - math.exp(-ev / CONFIDENCE_SCALE), POB_ONLY_CAP)
    return Scores(
        evidence_score=ev,
        confidence=conf,
        trend_score=trend_score(claims, as_of),
        last_seen_at=to_iso(max(times)) if times else None,
        group_score=group_score(claims, as_of, half_life),
    )


def _league_as_of(
    conn: sqlite3.Connection,
    league_id: int,
    claims: dict[tuple[str, int], list[ClaimEvidence]],
    now: datetime,
) -> datetime:
    league = conn.execute(
        "SELECT status, end_at FROM leagues WHERE id = ?", (league_id,)
    ).fetchone()
    times = [c.at for cs in claims.values() for c in cs if c.at is not None]
    return resolve_as_of(
        league["status"] if league else "current", league["end_at"] if league else None, times, now
    )


def resolve_as_of(
    status: str, end_at: str | None, claim_times: Iterable[datetime], now: datetime
) -> datetime:
    """`now` for current leagues; for legacy the league end, else the newest claim date."""
    if status != "legacy":
        return now
    end = parse_ts(end_at)
    if end is not None:
        return end
    newest = max(claim_times, default=None)
    return newest if newest is not None else now


def load_claims(
    conn: sqlite3.Connection, league_id: int
) -> dict[tuple[str, int], list[ClaimEvidence]]:
    league_row = conn.execute("SELECT patch FROM leagues WHERE id = ?", (league_id,)).fetchone()
    league_patch = _patch_version(league_row["patch"]) if league_row else None
    rows = conn.execute(
        """
        SELECT c.entity_type, c.entity_id, c.source_id, c.quote_verified,
               c.published_at AS cpub, c.created_at, s.kind, s.title, s.published_at AS spub,
               json_extract(c.data_json, '$.group_focus') AS focus,
               json_extract(c.data_json, '$.party_evidence_verified') AS party_ok,
               COALESCE(json_extract(c.data_json, '$.before_league'), 0) AS before,
               COALESCE(json_extract(c.data_json, '$.before_league_confirmed'), 0) AS before_conf,
               json_extract(c.data_json, '$.stance') AS stance,
               json_extract(c.data_json, '$.league_or_patch') AS lop,
               COALESCE(json_extract(c.data_json, '$.date_from_agent'), 0) AS agent_date
        FROM claims c JOIN sources s ON s.id = c.source_id
        WHERE c.league_id = ?
          AND COALESCE(json_extract(c.data_json, '$.after_league'), 0) = 0
        ORDER BY c.id
        """,
        (league_id,),
    ).fetchall()
    out: dict[tuple[str, int], list[ClaimEvidence]] = defaultdict(list)
    for r in rows:
        # one date precedence everywhere (backtest too): source date, then claim date. Undated
        # claims stay undated (neutral recency, no trend); an agent-supplied date is not trusted.
        at = None if r["agent_date"] else parse_ts(r["spub"]) or parse_ts(r["cpub"])
        claim_patch = _patch_version(r["lop"])
        older = claim_patch is not None and league_patch is not None and claim_patch < league_patch
        out[(r["entity_type"], int(r["entity_id"]))].append(
            ClaimEvidence(
                int(r["source_id"]),
                # bilibili reposts are not independent of their youtube original
                "youtube"
                if r["kind"] == "bilibili" and _REPOST.search(r["title"] or "")
                else r["kind"],
                float(r["quote_verified"]),
                at,
                focus_value(r["focus"], r["party_ok"]),
                bool(r["before"]),
                normalize_stance(r["stance"]),
                parse_ts(r["created_at"]),
                older_patch=older,
                before_league_confirmed=bool(r["before_conf"]),
            )
        )
    return out


def rescore_league(
    conn: sqlite3.Connection,
    league_id: int,
    as_of: datetime | None = None,
    *,
    now: datetime | None = None,
) -> int:
    """Recompute evidence/confidence/trend for every build, method and fact with claims.

    Entities without claims are left alone. Seeded / carried-over entities never lose the
    confidence they were given (max of stored and computed). Research-created, unlocked builds
    and methods that lost all their claims (evidence-cleanup) are reset to zero scores so the
    inflated numbers do not outlive the evidence. Returns entities updated.
    """
    now = now or datetime.now(UTC)
    claims = load_claims(conn, league_id)
    league = conn.execute(
        "SELECT status, start_at, end_at FROM leagues WHERE id = ?", (league_id,)
    ).fetchone()
    status = league["status"] if league else "current"
    if as_of is None:
        as_of = _league_as_of(conn, league_id, claims, now)
    half_life = (
        half_life_days(status, league["start_at"], league["end_at"]) if league else HALF_LIFE_DAYS
    )
    updated = 0
    for entity_type, table in _ENTITY_TABLES.items():
        rows = conn.execute(
            f"SELECT * FROM {table} WHERE league_id = ? AND status != 'rejected'",
            (league_id,),
        ).fetchall()
        for row in rows:
            cs = claims.get((entity_type, int(row["id"])))
            if not cs:
                if (
                    entity_type != "mechanic"
                    and row["created_by"] == "research"
                    and not row["locked"]
                    and (row["confidence"] or row["evidence_score"] or row["group_score"])
                ):
                    kb.update_scores(
                        conn,
                        entity_type,
                        int(row["id"]),
                        evidence_score=0.0,
                        confidence=0.0,
                        trend_score=0.0,
                        group_score=0.0,
                    )
                    updated += 1
                continue
            s = score_entity(cs, as_of, half_life)
            conf, group = s.confidence, s.group_score
            if row["created_by"] in ("seed", "carry"):
                conf = max(conf, float(row["confidence"]))
                if entity_type != "mechanic":
                    group = max(group, float(row["group_score"]))
            kb.update_scores(
                conn,
                entity_type,
                int(row["id"]),
                evidence_score=s.evidence_score,
                confidence=conf,
                trend_score=s.trend_score,
                last_seen_at=s.last_seen_at,
                group_score=group,
            )
            updated += 1
    logger.info("rescored %d entities for league %d (as_of %s)", updated, league_id, as_of)
    return updated
