"""Stage 1: query planning (templates x league context + KB re-checks + optional LLM expansion)."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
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
    "curse bot",
    "aura bot",
    "rarity culler",
    "cursebot",
    "curse support Blasphemy",
    "Whispers of Doom curse",
    "aura stacker",
    "banner support",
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
    "pinnacle boss party",
)
SITES: tuple[str, ...] = (
    "pathofexile.com/forum",
    "maxroll.gg",
    "mobalytics.gg",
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
    ("pathofexile.com/forum/view-thread", "curse bot Blasphemy build"),
    ("pathofexile.com/forum/view-thread", "6 man party aurabot"),
    ("pathofexile.com/forum/view-thread", "group play loot rarity"),
)
VIDEO_TOPICS: tuple[str, ...] = (
    "party farming guide",
    "6 man party",
    "aurabot",
    "curse bot",
    "cursebot",
    "aura stacker",
    "banner support",
    "rarity culler support",
    "duo farm",
    "carry juiced maps",
    "group play",
    "best group farm",
)
# Creators often title videos by game version, not league name ("Party Builds for POE2 1.0"),
# so these video queries lead with the patch instead of the league name.
VIDEO_PATCH_TOPICS: tuple[str, ...] = (
    "party builds",
    "group builds",
    "party setup",
    "support builds",
)
# Build-defining uniques (D2): support tech built around one unique (Doryani's Prototype
# resistance shred), on the general web, videos and YouTube - league-scoped like other families.
DEFINING_TOPICS: tuple[str, ...] = (
    "Doryani's Prototype support",
    "negative lightning resistance party",
    "resistance shred bot",
    "Sacred Flame Doryani",
)
PATCH_TOPICS: tuple[str, ...] = (
    "group play farming",
    "party farm",
    "aurabot",
    "curse bot",
    "aura stacker",
    "rarity culler",
    "duo farm",
)
# General (solo or party) farm-strategy topics: the A4 planner family, on top of group play (D3).
# Tablet-setup topics (D6) sit early: a capped general run only reaches the head of this
# family, and at least two of them must survive the default budget (A7).
FARM_TOPICS: tuple[str, ...] = (
    "best farming strategy",
    "tablet setup",
    "best tablet mods",
    "currency farming strategy",
    "atlas strategy",
    "profit per hour farm",
    "endgame farming guide",
    "precursor tablet strategy",
    "league start farming",
)
FARM_VIDEO_TOPICS: tuple[str, ...] = ("farming strategy", "atlas strategy")
# Tablet-setup CN topic (D6) first: a capped general run only reaches the head of this family.
FARM_CN_TOPICS: tuple[str, ...] = (
    "流放之路2 石板 词缀 配置",
    "流放之路2 搬砖 攻略",
    "流放之路2 刷图 策略",
    "流亡黯道2 搬磚 攻略",
)
REDDIT_TERMS: tuple[str, ...] = (
    "party",
    "group play",
    "aurabot",
    "curse bot",
    "culler",
    "duo",
    "6 man",
)
# Support/curse topics first: a capped run only reaches the head of the chinese family.
CN_TOPICS: tuple[str, ...] = (
    "诅咒辅助 亵渎 组队",
    "光环辅助 光环堆叠",
    "组队 刷图 攻略",
    "组队 MF 辅助 BD",
    "多人 组队 收益",
    "光环辅助 组队 BD",
    "带刷 组队",
    "组队 掉宝 稀有度 机制",
    "负抗 辅助",
    "抗性 削减 辅助",
)
# caimogu.cc (踩蘑菇) carries long server-rendered build/farm guides for the China realm
CN_SITES: tuple[str, ...] = ("bilibili.com", "tieba.baidu.com", "caimogu.cc")
# Traditional-Chinese (TW) topics; 流亡黯道 is the PoE name there. A topic that already
# starts with the game name is used as-is, the others are prefixed with it.
CN_TW_TOPICS: tuple[str, ...] = (
    "詛咒輔助 褻瀆 組隊",
    "光環輔助 組隊",
    "流亡黯道2 輔助 組隊",
    "負抗 輔助",
    "抗性 削減 輔助",
)
# forum.gamer.com.tw (Bahamut) is the TW forum; searched with the Traditional topics only
CN_TW_SITES: tuple[str, ...] = ("forum.gamer.com.tw",)


def _tw_topic(topic: str) -> str:
    """Traditional-Chinese query body: prefix 流亡黯道2 unless the topic already names the game."""
    return topic if topic.startswith("流亡黯道") else f"流亡黯道2 {topic}"


def _cn_ordered() -> list[tuple[str, str | None]]:
    """Chinese queries as (body, site-or-None) in search order.

    Every topic's plain query comes first - support/curse topics first, alternating
    Simplified (CN_TOPICS) and Traditional (CN_TW_TOPICS) - then the site-scoped variants
    round-robin by topic (bilibili/tieba/caimogu for Simplified, forum.gamer.com.tw for
    Traditional). A run that only reaches the first few chinese queries therefore still
    sees the curse-bot and aura topics in both scripts before any site: variant.
    """
    cn = [(f"流放之路2 {t}", CN_SITES) for t in CN_TOPICS]
    tw = [(_tw_topic(t), CN_TW_SITES) for t in CN_TW_TOPICS]
    tops: list[tuple[str, tuple[str, ...]]] = []
    for i in range(max(len(cn), len(tw))):
        if i < len(cn):
            tops.append(cn[i])
        if i < len(tw):
            tops.append(tw[i])
    out: list[tuple[str, str | None]] = [(body, None) for body, _ in tops]
    for k in range(max((len(s) for _, s in tops), default=0)):
        for body, sites in tops:
            if k < len(sites):
                out.append((body, sites[k]))
    return out


RECHECK_TOP = 5
LLM_EXPAND_MAX = 10
_MAX_QUERY_LEN = 140
# Method names from the KB snapshot can bring service words back into recheck queries (C5).
SERVICE_WORDS: tuple[str, ...] = ("leech", "boost", "boostmatch", "carry service")


def _is_service_query(text: str) -> bool:
    low = text.casefold()
    return any(word in low for word in SERVICE_WORDS)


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


def _query_text_fn(
    league: Any, mode: str
) -> tuple[Callable[[str, str | None], str], str | None, bool]:
    """(q, patch, legacy) shared by plan_queries and plan_general_queries.

    q(topic, lead=None) -> "poe2 <lead or league name> <topic>"; legacy leagues and backtest
    runs append the league's start year as a date window hint.
    """
    name = str(_get(league, "name") or "").strip()
    patch = patch_short(_get(league, "patch"))
    legacy = _get(league, "status") == "legacy" or mode == "backtest"
    start = parse_ts(_get(league, "start_at"))
    year = f" {start.year}" if legacy and start is not None else ""

    def q(topic: str, lead: str | None = None) -> str:
        return f"poe2 {lead if lead is not None else name} {topic}{year}".replace("  ", " ").strip()

    return q, patch, legacy


def _deduped(families: Sequence[Sequence[PlannedQuery]], max_queries: int) -> list[PlannedQuery]:
    """Interleave families, dedupe per (source, casefolded text), skip service queries, cap."""
    seen: set[tuple[str, str]] = set()
    out: list[PlannedQuery] = []
    for pq in _interleave(families):
        if len(out) >= max_queries:
            break
        key = (pq.source, pq.text.casefold())
        if key in seen or not pq.text or _is_service_query(pq.text):
            continue
        seen.add(key)
        out.append(pq)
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
    q, patch, legacy = _query_text_fn(league, mode)
    name = str(_get(league, "name") or "").strip()  # reddit family drops the "poe2" lead-in
    reddit_range = "year" if legacy else "month"
    snap = kb_snapshot or {}

    families: list[list[PlannedQuery]] = []

    def family(items: list[PlannedQuery]) -> None:
        if items:
            families.append(items)

    family([PlannedQuery(q(t), GENERAL, "template") for t in TEMPLATES])
    family([PlannedQuery(q(t), VIDEOS, "video") for t in VIDEO_TOPICS])
    family([PlannedQuery(q(t), YOUTUBE, "youtube") for t in VIDEO_TOPICS])
    if patch:
        family(
            [
                # legacy/backtest: "0.4 patch" keeps the hint unambiguous next to the year
                PlannedQuery(q(t, f"{patch} patch" if legacy else patch), src, "video-patch")
                for t in VIDEO_PATCH_TOPICS
                for src in (YOUTUBE, VIDEOS)
            ]
        )
    family(
        [
            PlannedQuery(q(t), src, "defining")
            for t in DEFINING_TOPICS
            for src in (YOUTUBE, VIDEOS, GENERAL)
        ]
    )
    reddit = [PlannedQuery(t, REDDIT, "reddit", reddit_range) for t in REDDIT_TERMS]
    reddit += [
        PlannedQuery(f"{name} {t}", REDDIT, "reddit", reddit_range) for t in REDDIT_TERMS[:3]
    ]
    family(reddit)
    cn_patch = f" {patch}" if patch else ""
    if chinese:  # skipped when no Chinese searcher is configured, so no slots are wasted
        # Tieba/Bahamut threads rarely surface without site:, but the plain queries come
        # first so a capped run still reaches curse/aura topics in both scripts (_cn_ordered)
        cn: list[PlannedQuery] = []
        for body, site in _cn_ordered():
            text = f"site:{site} {body}" if site else body
            cn.append(PlannedQuery(f"{text}{cn_patch}", CHINESE, "chinese"))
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

    return _deduped(families, max_queries)


def plan_general_queries(
    league: Any,
    max_queries: int,
    *,
    mode: str = "normal",
    chinese: bool = True,
) -> list[PlannedQuery]:
    """Deduped general-farming queries (<= max_queries), category "farm", on top of plan_queries.

    Same league context and query text as plan_queries (spec D3): atlas/mechanic/currency/
    profit strategies for solo or party, YouTube variants, and Chinese titles (with the patch
    when known, no year hint, like the group-play chinese family).
    """
    if max_queries <= 0:
        return []
    q, patch, _legacy = _query_text_fn(league, mode)

    families: list[list[PlannedQuery]] = [
        [PlannedQuery(q(t), GENERAL, "farm") for t in FARM_TOPICS],
        [PlannedQuery(q(f"{m} farming strategy"), GENERAL, "farm") for m in MECHANICS],
        [PlannedQuery(q(t), YOUTUBE, "farm") for t in FARM_VIDEO_TOPICS],
    ]
    if chinese:  # skipped when no Chinese searcher is configured, so no slots are wasted
        cn_patch = f" {patch}" if patch else ""
        families.append([PlannedQuery(f"{t}{cn_patch}", CHINESE, "farm") for t in FARM_CN_TOPICS])
    return _deduped(families, max_queries)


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
    cn: list[PlannedQuery] = []
    if chinese:
        for body, site in _cn_ordered():  # plain first, site: variants after (_cn_ordered)
            text = f"site:{site} {body}" if site else body
            cn.append(pq(f"{text}{cn_patch}", CHINESE, "chinese"))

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
