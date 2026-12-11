"""Stage 1: query planning (templates x league context + KB re-checks + optional LLM expansion)."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, Field

from poe2gp import kb
from poe2gp.research.errors import LlmError
from poe2gp.research.score import parse_ts

logger = logging.getLogger(__name__)

GENERAL = "searxng-general"
VIDEOS = "searxng-videos"
YOUTUBE = "youtube"
REDDIT = "reddit"
CHINESE = "chinese"

# Most valuable first: truncation keeps the head of each family.
TEMPLATES: tuple[str, ...] = (
    "group play farming",
    "party farm strategy",
    "aura bot",
    "rarity culler",
    "6 man party",
    "duo farm",
    "best group farm",
    "carry juiced maps",
    "support build party",
    "party loot quantity rarity",
    "trio farm",
    "aurabot",
    "culler",
)
MECHANICS: tuple[str, ...] = (
    "breach",
    "delirium",
    "ritual",
    "expedition",
    "abyss",
    "essence",
    "simulacrum",
    "vaal temple",
    "pinnacle boss carry",
)
SITES: tuple[str, ...] = (
    "pathofexile.com/forum",
    "maxroll.gg",
    "mobalytics.gg",
    "boostmatch.gg",
    "poe2db.tw",
)
SITE_TOPICS: tuple[str, ...] = ("party farm", "group play")
# Targeted queries for the official forum's group-play and build subforums / threads
# (T34): (site prefix, topic). Own family so they are not crowded out by the generic site queries.
FORUM_TARGETS: tuple[tuple[str, str], ...] = (
    ("pathofexile.com/forum/view-forum", "group play party"),
    ("pathofexile.com/forum/view-forum", "builds support aurabot"),
    ("pathofexile.com/forum/view-thread", "party farming guide"),
    ("pathofexile.com/forum/view-thread", "aurabot culler build"),
    ("pathofexile.com/forum/view-thread", "6 man party carry"),
    ("pathofexile.com/forum/view-thread", "group play loot rarity"),
)
VIDEO_TOPICS: tuple[str, ...] = (
    "party farming guide",
    "6 man party",
    "aurabot",
    "rarity culler support",
    "duo farm",
    "carry juiced maps",
    "group play",
    "best group farm",
)
PATCH_TOPICS: tuple[str, ...] = (
    "group play farming",
    "party farm",
    "aurabot",
    "rarity culler",
    "duo farm",
)
REDDIT_TERMS: tuple[str, ...] = ("party", "group play", "aurabot", "culler", "duo", "6 man")
CN_TOPICS: tuple[str, ...] = (
    "组队 刷图 攻略",
    "组队 MF 辅助 BD",
    "多人 组队 收益",
    "光环辅助 组队 BD",
    "带刷 组队",
    "组队 掉宝 稀有度 机制",
)
# caimogu.cc (踩蘑菇) carries long server-rendered build/farm guides for the China realm
CN_SITES: tuple[str, ...] = ("bilibili.com", "tieba.baidu.com", "caimogu.cc")
RECHECK_TOP = 5
LLM_EXPAND_MAX = 10
_MAX_QUERY_LEN = 140


@dataclass(frozen=True)
class PlannedQuery:
    text: str
    source: str
    category: str
    time_range: str | None = None
    window: str | None = None  # backtest window name (date-targeted query), else None


class _ChatJson(Protocol):
    def chat_json(self, system: str, user: str, model_cls: type[Any], **kwargs: Any) -> Any: ...


def _get(league: Any, key: str) -> Any:
    try:
        return league[key]
    except (KeyError, IndexError):
        return None


def kb_snapshot(conn: sqlite3.Connection, league_id: int) -> dict[str, list[str]]:
    """Names the planner needs: best methods/builds and facts still unverified."""
    methods = [m["name"] for m in kb.list_methods(conn, league_id)]
    builds = [b["name"] for b in kb.list_builds(conn, league_id)]
    unverified: list[str] = []
    for fact in kb.list_facts(conn, league_id):
        if fact["status"] == "unverified" and fact["topic"] not in unverified:
            unverified.append(fact["topic"])
    return {"methods": methods, "builds": builds, "unverified_topics": unverified}


def patch_short(patch: str | None) -> str | None:
    """'0.5.0' -> '0.5' (how players write it); None when no usable patch."""
    if not patch:
        return None
    m = re.match(r"\s*v?(\d+)\.(\d+)", patch)
    return f"{m.group(1)}.{m.group(2)}" if m else None


def _interleave[T](lists: Sequence[Sequence[T]]) -> list[T]:
    out: list[T] = []
    for i in range(max((len(x) for x in lists), default=0)):
        for lst in lists:
            if i < len(lst):
                out.append(lst[i])
    return out


def plan_queries(
    league: Any,
    kb_snapshot: Mapping[str, Sequence[str]] | None,
    max_queries: int,
    *,
    mode: str = "normal",
    extra: Sequence[PlannedQuery] = (),
    chinese: bool = True,
) -> list[PlannedQuery]:
    """Deduped queries (<= max_queries) interleaved over sources and categories.

    `league` needs name/patch/start_at/status (sqlite Row or mapping). Legacy leagues and
    backtest runs add the league's start year to every query as a date window hint.
    """
    name = str(_get(league, "name") or "").strip()
    patch = patch_short(_get(league, "patch"))
    legacy = _get(league, "status") == "legacy" or mode == "backtest"
    start = parse_ts(_get(league, "start_at"))
    year = f" {start.year}" if legacy and start is not None else ""
    reddit_range = "year" if legacy else "month"
    snap = kb_snapshot or {}

    def q(topic: str, lead: str | None = None) -> str:
        return f"poe2 {lead if lead is not None else name} {topic}{year}".replace("  ", " ").strip()

    families: list[list[PlannedQuery]] = []

    def family(items: list[PlannedQuery]) -> None:
        if items:
            families.append(items)

    family([PlannedQuery(q(t), GENERAL, "template") for t in TEMPLATES])
    family([PlannedQuery(q(t), VIDEOS, "video") for t in VIDEO_TOPICS])
    family([PlannedQuery(q(t), YOUTUBE, "youtube") for t in VIDEO_TOPICS])
    reddit = [PlannedQuery(t, REDDIT, "reddit", reddit_range) for t in REDDIT_TERMS]
    reddit += [
        PlannedQuery(f"{name} {t}", REDDIT, "reddit", reddit_range) for t in REDDIT_TERMS[:3]
    ]
    family(reddit)
    cn_patch = f" {patch}" if patch else ""
    if chinese:  # skipped when no Chinese searcher is configured, so no slots are wasted
        # site-specific queries alternate with the general ones: a run only reaches the first
        # few Chinese queries, and Tieba threads rarely surface without site:
        cn: list[PlannedQuery] = []
        for i, t in enumerate(CN_TOPICS):
            cn.append(PlannedQuery(f"流放之路2 {t}{cn_patch}", CHINESE, "chinese"))
            if i < 3:  # both sites for the first topics, the leading site rotating
                for k in range(len(CN_SITES)):
                    site = CN_SITES[(i + k) % len(CN_SITES)]
                    cn.append(
                        PlannedQuery(f"site:{site} 流放之路2 {t}{cn_patch}", CHINESE, "chinese")
                    )
        family(cn)
    family([PlannedQuery(f"site:{s} {q(t)}", GENERAL, "site") for t in SITE_TOPICS for s in SITES])
    family([PlannedQuery(f"site:{s} {q(t)}", GENERAL, "forum") for s, t in FORUM_TARGETS])
    family([PlannedQuery(q(f"{m} party farm"), GENERAL, "mechanic") for m in MECHANICS])
    if patch:
        patch_lead = f"{patch} patch"
        family([PlannedQuery(q(t, patch_lead), GENERAL, "patch") for t in PATCH_TOPICS])

    recheck = [
        PlannedQuery(q(f"{m} party"), GENERAL, "recheck")
        for m in list(snap.get("methods", ()))[:RECHECK_TOP]
    ]
    recheck += [
        PlannedQuery(q(f"{b} build party"), GENERAL, "recheck")
        for b in list(snap.get("builds", ()))[:RECHECK_TOP]
    ]
    recheck += [
        PlannedQuery(q(t), GENERAL, "recheck")
        for t in list(snap.get("unverified_topics", ()))[:RECHECK_TOP]
    ]
    recheck += [
        PlannedQuery(q(f"{m} party"), YOUTUBE, "recheck") for m in list(snap.get("methods", ()))[:3]
    ]
    family(recheck)
    family(list(extra))

    seen: set[tuple[str, str]] = set()
    out: list[PlannedQuery] = []
    for pq in _interleave(families):
        if len(out) >= max_queries:
            break
        key = (pq.source, pq.text.casefold())
        if key in seen or not pq.text:
            continue
        seen.add(key)
        out.append(pq)
    return out


# --- date-targeted queries for historical (backtest) research -----------------------------

BACKTEST_TERMS: tuple[str, ...] = (
    "party farm",
    "group play farming",
    "6 man party",
    "rarity bot",
    "aurabot culler",
    "duo farm",
    "carry juiced maps",
    "support build party",
)
WINDOW_ARCHETYPES = 6  # archetype keywords added per window


def archetype_terms(limit: int = WINDOW_ARCHETYPES) -> list[str]:
    """Strategy keywords from the taxonomy ("breach party farm"), channel-agnostic."""
    from poe2gp.research import taxonomy

    terms: list[str] = []
    for arch in taxonomy.load_taxonomy().archetypes:
        if arch.keywords and len(terms) < limit:
            terms.append(f"{arch.keywords[0]} party farm")
    return terms


def plan_window_queries(
    league: Any,
    window_name: str,
    max_queries: int,
    *,
    archetypes: Sequence[str] | None = None,
    chinese: bool = True,
) -> list[PlannedQuery]:
    """Queries pinned to one backtest window (the dates are applied by the search sources).

    Channel-agnostic: "<league> party farm", "poe2 <patch> group farming", "6 man party",
    "rarity bot" plus taxonomy archetype keywords, over general web, videos, YouTube, Reddit
    and the official forum. Interleaved across sources, deduped, capped at `max_queries`.
    """
    name = str(_get(league, "name") or "").strip()
    patch = patch_short(_get(league, "patch"))
    terms = list(BACKTEST_TERMS)
    extra_terms = list(archetype_terms() if archetypes is None else archetypes)

    def q(topic: str, lead: str | None = None) -> str:
        return f"poe2 {lead if lead is not None else name} {topic}".replace("  ", " ").strip()

    def pq(text: str, source: str, category: str) -> PlannedQuery:
        return PlannedQuery(text, source, category, window=window_name)

    general = [pq(q(t), GENERAL, "window") for t in terms]
    if patch:
        general += [pq(q(t, f"{patch} patch"), GENERAL, "window") for t in terms[:3]]
    general += [pq(q(t), GENERAL, "window") for t in extra_terms]
    forum = [
        pq(f"site:pathofexile.com/forum {q(t)}", GENERAL, "forum")
        for t in ("party farm", "group play")
    ]
    videos = [pq(q(t), VIDEOS, "video") for t in terms[:6]]
    youtube = [pq(q(t), YOUTUBE, "youtube") for t in (*terms[:6], *extra_terms[:2])]
    reddit = [pq(t, REDDIT, "reddit") for t in REDDIT_TERMS]
    reddit += [pq(f"{name} {t}", REDDIT, "reddit") for t in REDDIT_TERMS[:3]]
    cn_patch = f" {patch}" if patch else ""
    cn = [pq(f"流放之路2 {t}{cn_patch}", CHINESE, "chinese") for t in CN_TOPICS] if chinese else []

    seen: set[tuple[str, str]] = set()
    out: list[PlannedQuery] = []
    for item in _interleave([general, youtube, videos, reddit, forum, cn]):
        key = (item.source, item.text.casefold())
        if key in seen or not item.text or len(out) >= max_queries:
            continue
        seen.add(key)
        out.append(item)
    return out


# --- optional LLM expansion ---------------------------------------------------------------

_EXPAND_SYSTEM = (
    "You write web search queries that surface Path of Exile 2 GROUP PLAY content: party "
    "farming strategies, aurabot/culler/carry/support roles and builds, loot and rarity "
    "rules in parties, duo/trio/6-man setups. Queries must be short (3-8 words), concrete "
    "and different from each other. Reply with ONE JSON object: "
    '{"queries": ["...", "..."]}.'
)


class ExpandedQueries(BaseModel):
    queries: list[str] = Field(default_factory=list)


def expand_queries(
    llm: _ChatJson,
    league_name: str,
    snapshot: Mapping[str, Sequence[str]],
    limit: int = LLM_EXPAND_MAX,
) -> list[PlannedQuery]:
    """Ask the LLM for up to `limit` extra queries given what the KB already knows."""
    known = ", ".join([*snapshot.get("methods", ())[:10], *snapshot.get("builds", ())[:10]])
    user = (
        f"League: {league_name}\n"
        f"Already known methods/builds: {known or 'none yet'}\n"
        f"Suggest up to {limit} new queries for things we may be missing "
        "(new archetypes, unusual pairings, mechanics, other languages of naming)."
    )
    try:
        result = llm.chat_json(_EXPAND_SYSTEM, user, ExpandedQueries, max_tokens=1024)
    except LlmError as exc:
        logger.warning("LLM query expansion failed: %s", exc)
        return []
    out: list[PlannedQuery] = []
    for text in result.queries:
        clean = " ".join(str(text).split())[:_MAX_QUERY_LEN]
        if clean and not any(clean.casefold() == o.text.casefold() for o in out):
            out.append(PlannedQuery(clean, GENERAL, "llm"))
        if len(out) >= limit:
            break
    return out
