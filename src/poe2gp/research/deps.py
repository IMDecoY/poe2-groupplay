"""Wire real (network / subprocess) clients into pipeline `Deps` from Settings."""

from __future__ import annotations

import httpx

from poe2gp.config import Settings
from poe2gp.research._http import HostBlocks, RobotsGuard, Throttle, user_agent
from poe2gp.research.fetch import Fetcher, permitted_hosts
from poe2gp.research.llm import ClaudeCodeRunner, HermesRunner, QwenLlm
from poe2gp.research.netguard import GuardedTransport
from poe2gp.research.pipeline import Deps
from poe2gp.research.reddit_api import RedditApi
from poe2gp.research.search import (
    ChineseSearch,
    RedditSearch,
    SearchSource,
    SearxngSearch,
    YoutubeSearch,
)
from poe2gp.research.types import SearchResult


class _SearxCategory:
    """SearxngSearch bound to one SearXNG category (e.g. 'videos')."""

    def __init__(self, searx: SearxngSearch, category: str) -> None:
        self._searx = searx
        self._category = category

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        time_range: str | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> list[SearchResult]:
        return self._searx.search(
            query,
            limit=limit,
            time_range=time_range,
            categories=self._category,
            after=after,
            before=before,
        )


def make_http_client(settings: Settings) -> httpx.Client:
    return httpx.Client(headers={"User-Agent": user_agent(settings.contact)}, timeout=30.0)


def make_web_client(settings: Settings) -> httpx.Client:
    """Client for untrusted public pages: refuses non-public hosts at connect time (SSRF) and
    never follows redirects by itself (the Fetcher re-validates every hop)."""
    return httpx.Client(
        headers={"User-Agent": user_agent(settings.contact)},
        timeout=30.0,
        transport=GuardedTransport(),
        follow_redirects=False,
    )


def make_reddit_api(
    settings: Settings, client: httpx.Client, throttle: Throttle | None = None
) -> RedditApi | None:
    """Official Reddit Data API client, only when credentials are configured.

    `client` is the plain internal client, not the SSRF web client: the API hosts are fixed
    constants (reddit_api.TOKEN_URL / API_BASE), never derived from untrusted input."""
    if not settings.reddit_configured:
        return None
    return RedditApi(
        client,
        settings.reddit_client_id,
        settings.reddit_client_secret,
        settings.reddit_username,
        throttle=throttle or Throttle(1.0),
    )


def make_fetcher(
    settings: Settings,
    client: httpx.Client | None = None,
    web_client: httpx.Client | None = None,
) -> Fetcher:
    """Fetcher with the SSRF-guarded web client (shared policy objects are built by build_deps)."""
    owns = client is None and web_client is None
    client = client or make_http_client(settings)
    web = web_client or make_web_client(settings)
    ua = user_agent(settings.contact)
    throttle = Throttle(2.0)
    return Fetcher(
        client,
        firecrawl_url=settings.firecrawl_url,
        contact=settings.contact,
        throttle=throttle,
        web_client=web,
        robots=RobotsGuard(web, ua, throttle),
        host_blocks=HostBlocks(),
        owns_clients=owns,
        reddit_api=make_reddit_api(settings, client),
        permitted_hosts=permitted_hosts(settings),
    )


def build_deps(
    settings: Settings,
    backend: str,
    client: httpx.Client,
    web_client: httpx.Client | None = None,
) -> Deps:
    """Real clients: SearXNG/Reddit/YouTube search, Firecrawl+httpx fetch, Qwen, Claude/Hermes.

    `client` is for trusted internal services (SearXNG, Firecrawl, Qwen); public pages and Reddit
    go through `web_client` (SSRF-guarded by default). One throttle, robots cache and host-block
    registry are shared by the Fetcher and Reddit search.
    """
    web = web_client or make_web_client(settings)
    ua = user_agent(settings.contact)
    throttle = Throttle(2.0)
    robots = RobotsGuard(web, ua, throttle)
    blocks = HostBlocks()
    searx = SearxngSearch(
        client, settings.searxng_url, fallback_engines=settings.searxng_fallback_engines
    )
    reddit_api = make_reddit_api(settings, client)
    search: dict[str, SearchSource] = {
        "searxng-general": searx,
        "searxng-videos": _SearxCategory(searx, "videos"),
        "youtube": YoutubeSearch(searx=searx),
        "reddit": RedditSearch(
            web,
            searx,
            contact=settings.contact,
            throttle=throttle,
            robots=robots,
            host_blocks=blocks,
            api=reddit_api,
        ),
    }
    if settings.research_chinese:
        search["chinese"] = ChineseSearch(searx)
    fetcher = Fetcher(
        client,
        firecrawl_url=settings.firecrawl_url,
        contact=settings.contact,
        throttle=throttle,
        web_client=web,
        robots=robots,
        host_blocks=blocks,
        reddit_api=reddit_api,
        permitted_hosts=permitted_hosts(settings),
    )
    llm = QwenLlm(client, settings.qwen_url, settings.qwen_model)
    runner: ClaudeCodeRunner | HermesRunner | None = None
    if backend == "claude-code":
        runner = ClaudeCodeRunner(
            settings.claude_bin, settings.claude_model, settings.claude_usage_file
        )
    elif backend == "hermes":
        runner = HermesRunner(settings.hermes_bin)
    return Deps(search=search, fetcher=fetcher, llm=llm, runner=runner)
