"""Relevance prefilter for search results + small URL/league helpers shared by the pipeline."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from poe2gp.leagues import PERMANENT
from poe2gp.research.netguard import is_public_url  # noqa: F401 - re-exported
from poe2gp.research.score import parse_ts
from poe2gp.research.types import SearchResult
from poe2gp.research.urls import canonical_url, is_search_page

logger = logging.getLogger(__name__)

_KEYWORDS = re.compile(
    r"party|parties|group|duo|trio|squad|6[- ]?man|aura ?bot|culler|support|carry|rarity"
    r"|iiq|iir|juic"
    r"|curse|cursebot|blasphemy|whispers of doom|banner"
    # Chinese community terms: party play, multi-player, loot group, carry runs, aura support,
    # rarity, profit, mapping, curse builds (Simplified + Traditional)
    r"|组队|多人|打宝团|带刷|光环|辅助|稀有度|收益|刷图|掉落|诅咒|亵渎"
    r"|組隊|多人|輔助|光環|詛咒|褻瀆|瀆神|稀有度|收益|刷圖|帶刷|掉落",
    re.IGNORECASE,
)
_POE2 = re.compile(r"poe ?2|path of exile 2|流放之路\s*2|流放2|流亡黯道\s*2|流亡2", re.IGNORECASE)
TITLE_WEIGHT = 1.5
SNIPPET_WEIGHT = 1.0
KEYWORD_CAP = 6.0
LEAGUE_BONUS = 3.0
PATCH_BONUS = 1.0
POE2_BONUS = 1.0
OTHER_LEAGUE_PENALTY = 8.0
KNOWN_URL_PENALTY = 0.5


@dataclass(frozen=True)
class RankedResult:
    result: SearchResult
    score: float


def other_league_names(conn: sqlite3.Connection, league_id: int) -> list[str]:
    """Names of the other known leagues, minus permanent/generic ones and substrings of ours."""
    own = conn.execute("SELECT name FROM leagues WHERE id = ?", (league_id,)).fetchone()
    own_name = (own["name"] if own else "").casefold()
    names: list[str] = []
    for row in conn.execute("SELECT name FROM leagues WHERE id != ?", (league_id,)):
        name = str(row["name"]).strip()
        if len(name) < 4 or name in PERMANENT or name.casefold() in own_name:
            continue
        if name not in names:
            names.append(name)
    return names


def _contains(text: str, name: str) -> bool:
    pattern = r"(?<![A-Za-z0-9])" + re.escape(name.casefold()) + r"(?![A-Za-z0-9])"
    return re.search(pattern, text.casefold()) is not None


def mentions_other_league(text: str | None, own_name: str, others: Iterable[str]) -> bool:
    """True when `text` names another known league and not ours."""
    if not text:
        return False
    if own_name and _contains(text, own_name):
        return False
    return any(_contains(text, other) for other in others)


def _major_minor(patch: str | None) -> str | None:
    if not patch:
        return None
    m = re.match(r"\s*v?(\d+)\.(\d+)", patch)
    return f"{m.group(1)}.{m.group(2)}" if m else None


def _distinct_hits(text: str) -> int:
    return len(
        {m.group(0).casefold().replace(" ", "").replace("-", "") for m in _KEYWORDS.finditer(text)}
    )


def score_result(
    result: SearchResult,
    league_name: str,
    patch: str | None,
    others: Collection[str],
) -> float:
    title, snippet = result.title or "", result.snippet or ""
    both = f"{title} {snippet}"
    score = min(
        KEYWORD_CAP, TITLE_WEIGHT * _distinct_hits(title) + SNIPPET_WEIGHT * _distinct_hits(snippet)
    )
    has_own = _contains(both, league_name) if league_name else False
    if has_own:
        score += LEAGUE_BONUS
    mm = _major_minor(patch)
    if mm and re.search(r"(?<![\d.])" + re.escape(mm) + r"(?![\d])", both):
        score += PATCH_BONUS
    if _POE2.search(both):
        score += POE2_BONUS
    if not has_own and any(_contains(both, o) for o in others):
        score -= OTHER_LEAGUE_PENALTY
    return score


def rank_results(
    results: Iterable[SearchResult],
    league_name: str,
    patch: str | None,
    others: Collection[str],
    *,
    known_urls: Collection[str] = (),
) -> list[RankedResult]:
    """Dedupe by canonical URL, score, drop clear other-league hits, sort best first.

    Ties keep the newest publication first, then search order (stable).
    """
    seen: dict[str, SearchResult] = {}
    for r in results:
        if is_search_page(r.url):  # search-result pages are not sources
            continue
        key = canonical_url(r.url)
        prev = seen.get(key)
        if prev is None:
            seen[key] = r
        elif len(r.snippet or "") > len(prev.snippet or ""):
            prev.snippet = r.snippet
    ranked = []
    for u, r in seen.items():
        base = score_result(r, league_name, patch, others)
        if base >= 0:  # known URLs only sort lower, they are never filtered out for being known
            ranked.append(RankedResult(r, base - (KNOWN_URL_PENALTY if u in known_urls else 0.0)))

    def newest(rr: RankedResult) -> float:
        dt = parse_ts(rr.result.published_at)
        return dt.timestamp() if dt else 0.0

    ranked.sort(key=lambda rr: (-rr.score, -newest(rr)))
    return ranked
