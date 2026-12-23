from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from poe2gp.research._http import Throttle
from poe2gp.research.fetch import Fetcher
from poe2gp.research.search import (
    ChineseSearch,
    RedditSearch,
    SearxngSearch,
    YoutubeSearch,
)
from poe2gp.research.types import SearchResult

from .conftest import FakeClock


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_searxng_parse(load_json: Callable[[str], Any]) -> None:
    seen: list[httpx.Request] = []
    general = load_json("searxng_general.json")
    videos = load_json("searxng_videos.json")

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        data = videos if req.url.params["categories"] == "videos" else general
        return httpx.Response(200, json=data)

    s = SearxngSearch(_client(handler), "http://searx.test")
    res = s.search("poe2 party farming", limit=3, time_range="month")
    assert 1 <= len(res) <= 3
    assert seen[0].url.params["format"] == "json"
    assert seen[0].url.params["time_range"] == "month"
    assert seen[0].url.params["language"] == "en"
    first = res[0]
    assert first.url.startswith("https://www.reddit.com/r/PathOfExile2/comments/")
    assert first.kind == "reddit" and first.engine and first.title and first.snippet
    assert any(r.kind == "forum" for r in s.search("x", limit=10))

    vids = s.search("poe2 party farming", categories="videos")
    assert vids[0].url == "https://www.youtube.com/watch?v=_AE06t1vvfA"
    assert vids[0].published_at == "2025-05-27T00:00:00"
    assert vids[0].kind == "youtube"
    assert seen[-1].url.params["categories"] == "videos"


def test_searxng_skips_hostless_urls() -> None:
    body = {
        "results": [
            {"url": "http:///go/v1/abc", "title": "ad", "content": "x", "engine": "brave"},
            {"url": "https://example.com/a?utm_source=z", "title": "ok", "content": "y"},
        ]
    }
    s = SearxngSearch(_client(lambda r: httpx.Response(200, json=body)), "http://searx.test")
    res = s.search("q")
    assert [r.url for r in res] == ["https://example.com/a"]
    assert res[0].engine == "searxng"


def test_searxng_failure_returns_empty() -> None:
    s = SearxngSearch(_client(lambda r: httpx.Response(500)), "http://searx.test")
    assert s.search("q") == []


def test_chinese_search_sends_zh_cn_and_engines() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={"results": [{"url": "https://example.com/a", "title": "t", "content": "s"}]},
        )

    searxng = SearxngSearch(_client(handler), "http://searx.test")
    cn = ChineseSearch(searxng)
    res = cn.search("流放之路2")
    assert [r.url for r in res] == ["https://example.com/a"]
    params = seen[0].url.params
    assert params["language"] == "zh-CN"
    assert params["engines"] == "yandex,quark,bing,360search"

    # default SearxngSearch call unchanged: language=en, no engines param
    searxng.search("q")
    assert seen[-1].url.params["language"] == "en"
    assert "engines" not in seen[-1].url.params


def test_chinese_search_with_dates_keeps_caller_engines() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"results": []})

    cn = ChineseSearch(SearxngSearch(_client(handler), "http://searx.test"))
    cn.search("流放之路2", after="2026-01-01", before="2026-02-01")
    params = seen[0].url.params
    assert params["engines"] == "yandex,quark,bing,360search"
    assert "%B" not in params["q"] and "January" not in params["q"]
    assert "after:2026-01-01" not in params["q"]  # date operators only apply to date engines


def test_empty_general_search_retries_with_fallback_engines() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path == "/config":
            return httpx.Response(200, json={"engines": [{"name": "google", "enabled": True}]})
        if req.url.params.get("engines") == "bing,yahoo,yandex":
            return httpx.Response(
                200, json={"results": [{"url": "https://x.test/a", "title": "A", "content": ""}]}
            )
        # default engines rate-limited: SearXNG answers but lists them as unresponsive
        return httpx.Response(
            200, json={"results": [], "unresponsive_engines": [["brave", "too many requests"]]}
        )

    s = SearxngSearch(_client(handler), "http://searx.test")
    out = s.search("poe2 party", after="2026-01-01", before="2026-02-01")
    assert [r.url for r in out] == ["https://x.test/a"]
    retry = [r for r in seen if r.url.path == "/search"][-1].url.params
    assert retry["engines"] == "bing,yahoo,yandex"
    assert "January 2026" in retry["q"] and "after:" not in retry["q"]
    assert out[0].extra["date_pinned"] is False
    # an explicit engine list is never second-guessed, and the fallback can be switched off
    seen.clear()
    assert ChineseSearch(s).search("流放之路2") == []
    assert len([r for r in seen if r.url.path == "/search"]) == 1
    off = SearxngSearch(_client(handler), "http://searx.test", fallback_engines=())
    assert off.search("poe2 party") == []


def test_reddit_parse(load_json: Callable[[str], Any], clock: FakeClock) -> None:
    seen: list[httpx.Request] = []
    body = load_json("reddit_search.json")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        seen.append(req)
        if "/r/pathofexile/" in req.url.path:
            return httpx.Response(200, json={"data": {"children": []}})
        return httpx.Response(200, json=body)

    r = RedditSearch(
        _client(handler),
        contact="me@example.org",
        throttle=Throttle(2.0, clock=clock, sleep=clock.sleep),
    )
    res = r.search("party farming", limit=5, time_range="week")
    assert [x.title for x in res] == ["Party farming exploit?", "Duo juiced abyss results"]
    assert res[0].url == "https://www.reddit.com/r/PathOfExile2/comments/1abc23/"
    assert res[0].published_at and res[0].published_at.startswith("2026-")
    assert res[0].extra["score"] == 120
    req = seen[0]
    assert req.url.host == "old.reddit.com" and req.url.path == "/r/PathOfExile2/search.json"
    assert req.url.params["restrict_sr"] == "1" and req.url.params["sort"] == "new"
    assert req.url.params["t"] == "week"
    assert req.headers["user-agent"].startswith("poe2-groupplay/0.1.0 (+me@example.org)")
    assert len(seen) == 2  # both default subs queried
    assert clock.sleeps and clock.sleeps[0] >= 2.0 - 1e-9  # second request waited


def test_reddit_fallback(load_json: Callable[[str], Any], clock: FakeClock) -> None:
    reddit_calls = 0
    searx_queries: list[str] = []
    general = load_json("searxng_general.json")

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal reddit_calls
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "old.reddit.com":
            reddit_calls += 1
            return httpx.Response(403, text="blocked")
        searx_queries.append(req.url.params["q"])
        return httpx.Response(200, json=general)

    client = _client(handler)
    r = RedditSearch(
        client,
        SearxngSearch(client, "http://searx.test"),
        throttle=Throttle(2.0, clock=clock, sleep=clock.sleep),
    )
    res = r.search("party farming")
    assert reddit_calls == 1  # blocked once, not retried for the second sub
    assert searx_queries == [
        "site:reddit.com/r/PathOfExile2 party farming",
        "site:reddit.com/r/pathofexile party farming",
    ]
    assert res and all(x.extra.get("fallback") == "searxng" for x in res)


def test_reddit_redirect_to_login_is_blocked() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://old.reddit.com/login/"})

    r = RedditSearch(_client(handler), subs=("PathOfExile2",), throttle=Throttle(0))
    assert r.search("q") == []  # no searxng configured -> nothing, no crash


def test_youtube_parse(load_text: Callable[[str], str]) -> None:
    calls: list[tuple[str, int]] = []
    entries = [
        {
            "id": "PQ2w-4QObMU",
            "url": "https://www.youtube.com/watch?v=PQ2w-4QObMU",
            "title": "6 player group play blast",
            "description": "party of six farming abyss",
            "channel": "TheMidTierGamer",
            "upload_date": "20261208",
            "duration": 897,
        },
        {"id": "abcdefghijk", "title": "No date", "channel": "Other"},
        {"title": "no url or id"},
    ]

    def fake(query: str, n: int) -> list[dict[str, Any]]:
        calls.append((query, n))
        return entries

    res = YoutubeSearch(fake).search("poe2 party", limit=5)
    assert calls == [("poe2 party", 5)]
    assert len(res) == 2
    assert res[0].url == "https://www.youtube.com/watch?v=PQ2w-4QObMU"
    assert res[0].published_at == "2026-12-08"
    assert res[0].extra["channel"] == "TheMidTierGamer"
    assert res[0].snippet == "party of six farming abyss"
    assert res[1].published_at is None and res[1].url.endswith("abcdefghijk")

    # transcript for a found video comes from the fetcher (fake yt-dlp info + VTT fixture)
    vtt = load_text("youtube_auto.vtt")

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=vtt)

    info = {
        "title": "6 player group play blast",
        "channel": "TheMidTierGamer",
        "upload_date": "20261208",
        "description": "desc",
        "automatic_captions": {"en": [{"ext": "vtt", "url": "https://yt.test/api/timedtext?v=1"}]},
    }
    doc = Fetcher(_client(handler), ytdlp_info=lambda url: info, throttle=Throttle(0)).fetch(
        res[0].url
    )
    assert doc.status == "ok" and doc.published_at == "2026-12-08"
    assert "What's going on, boys?" in doc.text
    assert doc.text.count("What's going on, boys?") == 1


class _FakeSearx:
    """Stand-in for SearxngSearch that records the kwargs YoutubeSearch passes through."""

    def __init__(self, results: list[SearchResult]) -> None:
        self._results = results
        self.calls: list[dict[str, Any]] = []

    def search(self, query: str, **kw: Any) -> list[SearchResult]:
        self.calls.append({"query": query, **kw})
        return self._results


def _yt_result(url: str, *, published: str | None = None, title: str = "video") -> SearchResult:
    return SearchResult(
        url=url, title=title, snippet="", published_at=published, kind="youtube", engine="bing"
    )


def test_youtube_default_search_keeps_watch_and_youtu_be_links() -> None:
    fake = _FakeSearx(
        [
            _yt_result(
                "https://www.youtube.com/watch?v=PQ2w-4QObMU", published="2026-12-08T00:00:00"
            ),
            _yt_result("https://youtu.be/abcdefghijk"),
            _yt_result("https://m.youtube.com/watch?v=ZZZZZZZZZZZ"),
        ]
    )
    res = YoutubeSearch(searx=fake).search("poe2 party", limit=5)
    assert [r.url for r in res] == [
        "https://www.youtube.com/watch?v=PQ2w-4QObMU",
        "https://www.youtube.com/watch?v=abcdefghijk",
        "https://www.youtube.com/watch?v=ZZZZZZZZZZZ",
    ]
    assert res[0].published_at == "2026-12-08"  # published date -> YYYYMMDD -> ISO upload date
    assert res[1].published_at is None and res[2].published_at is None


def test_youtube_default_search_drops_non_youtube_results() -> None:
    fake = _FakeSearx(
        [
            _yt_result("https://example.com/guide"),
            _yt_result("https://www.youtube.com/"),
            _yt_result("https://www.youtube.com/shorts/PQ2w-4QObMU"),
            _yt_result("https://vimeo.com/123"),
        ]
    )
    assert YoutubeSearch(searx=fake).search("q", limit=5) == []


def test_youtube_default_search_passes_window_dates() -> None:
    fake = _FakeSearx([])
    res = YoutubeSearch(searx=fake).search("q", limit=3, after="2026-05-01", before="2026-05-31")
    assert res == []
    assert fake.calls == [
        {
            "query": "q",
            "limit": 24,  # windowed: min(limit * 4, 40), doubled for the YouTube filter
            "categories": "videos",
            "time_range": None,
            "after": "2026-05-01",
            "before": "2026-05-31",
        }
    ]


def test_youtube_without_search_source_returns_empty(caplog: pytest.LogCaptureFixture) -> None:
    yt = YoutubeSearch()
    with caplog.at_level("WARNING", logger="poe2gp.research.search"):
        assert yt.search("q") == []
        assert yt.search("q") == []  # no network, no crash
    warnings = [r for r in caplog.records if "no search source" in r.getMessage()]
    assert len(warnings) == 1  # warned once per instance


def test_reddit_blocked_memory(
    load_json: Callable[[str], Any], clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    reddit_calls = 0
    general = load_json("searxng_general.json")

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal reddit_calls
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "old.reddit.com":
            reddit_calls += 1
            return httpx.Response(429, text="slow down")
        return httpx.Response(200, json=general)

    client = _client(handler)
    r = RedditSearch(
        client,
        SearxngSearch(client, "http://searx.test"),
        throttle=Throttle(2.0, clock=clock, sleep=clock.sleep),
    )
    with caplog.at_level("WARNING", logger="poe2gp.research.search"):
        first = r.search("party")
        second = r.search("duo")
        third = r.search("culler")
    assert reddit_calls == 1  # one blocked request in the instance's whole life
    assert first and second and third
    assert all(x.extra.get("fallback") == "searxng" for x in second)
    blocked_warnings = [rec for rec in caplog.records if "blocked" in rec.getMessage()]
    assert len(blocked_warnings) == 1
    # a fresh instance tries reddit again
    RedditSearch(client, SearxngSearch(client, "http://searx.test")).search("party")
    assert reddit_calls == 2


def test_fallback_only_for_failed_engines_and_stops_after_misses() -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.params.get("engines", "default"))
        failed = req.url.params.get("q") != "quiet"
        body: dict[str, Any] = {"results": []}
        if failed:
            body["unresponsive_engines"] = [["duckduckgo", "CAPTCHA"]]
        return httpx.Response(200, json=body)

    s = SearxngSearch(_client(handler), "http://searx.test")
    s.search("quiet")  # no engine failed: a genuinely empty result is not retried
    assert calls == ["default"]
    calls.clear()
    for _ in range(5):
        s.search("poe2 party")
    # three empty fallbacks in a row, then the fallback is left alone
    assert calls.count("bing,yahoo,yandex") == 3 and calls.count("default") == 5

    def down(req: httpx.Request) -> httpx.Response:
        calls.append("down")
        return httpx.Response(502)

    calls.clear()
    SearxngSearch(_client(down), "http://searx.test").search("poe2 party")
    assert calls == ["down"]  # SearXNG itself down: no second request
