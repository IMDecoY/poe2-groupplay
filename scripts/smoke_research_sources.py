"""Manual live smoke test for the research sources (NOT part of the test suite).

Usage: uv run python scripts/smoke_research_sources.py [query]
Hits SearXNG, old.reddit.com, YouTube (yt-dlp) and a few fetches once each.
"""

from __future__ import annotations

import logging
import sys

import httpx

from poe2gp.config import Settings
from poe2gp.research._http import Throttle, user_agent
from poe2gp.research.fetch import Fetcher
from poe2gp.research.search import RedditSearch, SearchSource, SearxngSearch, YoutubeSearch
from poe2gp.research.types import SearchResult

logger = logging.getLogger("smoke_research")


class _Forum:
    """ForumSearch = SearXNG restricted to the official forum."""

    def __init__(self, searx: SearxngSearch) -> None:
        self._searx = searx

    def search(
        self, query: str, *, limit: int = 10, time_range: str | None = None
    ) -> list[SearchResult]:
        return self._searx.search(
            f"site:pathofexile.com/forum {query}", limit=limit, time_range=time_range
        )


def main(query: str) -> None:
    s = Settings()
    throttle = Throttle(2.0)
    with httpx.Client(headers={"User-Agent": user_agent(s.contact)}) as client:
        searx = SearxngSearch(client, s.searxng_url)
        sources: dict[str, SearchSource] = {
            "searxng-general": searx,
            "searxng-videos": _VideoSearx(searx),
            "reddit": RedditSearch(client, searx, contact=s.contact, throttle=throttle),
            "youtube": YoutubeSearch(),
            "forum": _Forum(searx),
        }
        found: dict[str, list[SearchResult]] = {}
        for name, src in sources.items():
            res = src.search(query, limit=10)
            found[name] = res
            via = {r.extra.get("fallback") or r.engine for r in res}
            print(f"[{name}] {len(res)} results (via {sorted(map(str, via))})")
            for r in res[:3]:
                print(f"    - {r.title[:90]} | {r.kind} | {r.published_at} | {r.url}")

        fetcher = Fetcher(
            client, firecrawl_url=s.firecrawl_url, contact=s.contact, throttle=throttle
        )
        picks: list[SearchResult] = []
        for want in ("reddit", "youtube", "forum"):
            for res in found.values():
                hit = next((r for r in res if r.kind == want and r not in picks), None)
                if hit:
                    picks.append(hit)
                    break
        print("--- fetch")
        for r in picks:
            doc = fetcher.fetch(r.url, snippet=r.snippet)
            print(
                f"{doc.kind:8s} status={doc.status:8s} chars={len(doc.text):6d} "
                f"published={doc.published_at} err={doc.error} {doc.url}"
            )


class _VideoSearx:
    def __init__(self, searx: SearxngSearch) -> None:
        self._searx = searx

    def search(
        self, query: str, *, limit: int = 10, time_range: str | None = None
    ) -> list[SearchResult]:
        return self._searx.search(query, limit=limit, time_range=time_range, categories="videos")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    main(" ".join(sys.argv[1:]) or "poe2 party farming")
