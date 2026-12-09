from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from poe2gp.research._http import Throttle
from poe2gp.research.fetch import Fetcher
from poe2gp.research.search import RedditSearch, SearxngSearch, YoutubeSearch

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
