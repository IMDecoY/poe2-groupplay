from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

import httpx

from poe2gp.research._http import Throttle
from poe2gp.research.fetch import (
    _NINJA_RENDER_WAIT_MS,
    MAX_NINJA_RENDER_ATTEMPTS,
    MAX_REDDIT_RENDER_ATTEMPTS,
    Fetcher,
    _bilibili_date,
    _bilibili_video,
    _firecrawl_date,
    parse_vtt,
)

from .conftest import FakeClock

HTML = {"content-type": "text/html; charset=utf-8"}


def _fetcher(
    handler: Callable[[httpx.Request], httpx.Response],
    clock: FakeClock | None = None,
    **kw: Any,
) -> Fetcher:
    throttle = Throttle(2.0, clock=clock, sleep=clock.sleep) if clock else Throttle(0)
    return Fetcher(
        httpx.Client(transport=httpx.MockTransport(handler)),
        contact="me@example.org",
        throttle=throttle,
        **kw,
    )


def test_firecrawl(load_json: Callable[[str], Any]) -> None:
    seen: list[httpx.Request] = []
    body = load_json("firecrawl_scrape.json")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        seen.append(req)
        return httpx.Response(200, json=body)

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch(
        "https://example.com/?utm_source=x"
    )
    assert len(seen) == 1 and seen[0].url.path == "/v1/scrape"
    import json

    assert json.loads(seen[0].content) == {
        "url": "https://example.com/",
        "formats": ["markdown"],
        "onlyMainContent": True,
    }
    assert doc.status == "ok" and doc.title == "Example Domain"
    assert doc.text.startswith("Example Domain")
    assert doc.content_hash == hashlib.sha256(doc.text.encode()).hexdigest()


def test_firecrawl_down_falls_back_to_http(load_text: Callable[[str], str]) -> None:
    page = load_text("guide_article.html")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "fc.test":
            return httpx.Response(502)
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=page, headers=HTML)

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch("https://guides.test/party")
    assert doc.status == "ok" and "aurabot" in doc.text


def test_firecrawl_blocked(load_json: Callable[[str], Any]) -> None:
    body = load_json("firecrawl_scrape.json")
    body["data"]["metadata"]["statusCode"] = 403
    doc = _fetcher(lambda r: httpx.Response(200, json=body), firecrawl_url="http://fc.test").fetch(
        "https://poe2db.tw/us/Party", snippet="a search snippet"
    )
    assert doc.status == "snippet" and doc.text == "a search snippet"


def test_html_trafilatura(load_text: Callable[[str], str], clock: FakeClock) -> None:
    page = load_text("guide_article.html")
    ua: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        ua.append(req.headers["user-agent"])
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        return httpx.Response(200, text=page, headers=HTML)

    doc = _fetcher(handler, clock).fetch("https://guides.test/party")
    assert doc.status == "ok"
    assert "Ritualist aurabot" in doc.text
    assert "Copyright Example Guides" not in doc.text
    assert doc.title and "Party Farming Guide" in doc.title
    assert doc.published_at and doc.published_at.startswith("2026-11-20")
    assert all(u.startswith("poe2-groupplay/0.1.0 (+me@example.org)") for u in ua)
    assert clock.sleeps and clock.sleeps[0] >= 2.0 - 1e-9  # robots.txt then page, same host


def test_blocked(load_text: Callable[[str], str]) -> None:
    anubis = load_text("anubis.html")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "forbidden.test":
            return httpx.Response(403, text="nope")
        return httpx.Response(200, text=anubis, headers=HTML)

    f = _fetcher(handler)
    d1 = f.fetch("https://forbidden.test/x")
    d2 = f.fetch("https://anubis.test/x")
    d3 = f.fetch("https://anubis.test/y", snippet="snippet from search")
    assert d1.status == "blocked" and "403" in (d1.error or "")
    assert d2.status == "blocked"
    assert d3.status == "snippet" and d3.text == "snippet from search"
    assert d3.content_hash == hashlib.sha256(b"snippet from search").hexdigest()


def test_robots(load_text: Callable[[str], str]) -> None:
    page = load_text("guide_article.html")
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        return httpx.Response(200, text=page, headers=HTML)

    f = _fetcher(handler)
    denied = f.fetch("https://guides.test/private/secret")
    allowed = f.fetch("https://guides.test/party")
    assert denied.status == "blocked" and "robots" in (denied.error or "")
    assert allowed.status == "ok"
    assert paths.count("/robots.txt") == 1  # cached per host
    assert "/private/secret" not in paths


def test_size_cap() -> None:
    sent = 0
    chunk = b"<p>" + b"party farming " * 1000 + b"</p>"

    def body() -> Any:
        nonlocal sent
        yield b"<html><head><title>Big</title></head><body>"
        for _ in range(300):  # ~4 MB if fully read
            sent += len(chunk)
            yield chunk

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=body(), headers=HTML)

    doc = _fetcher(handler, max_bytes=100_000).fetch("https://big.test/page")
    assert doc.status == "ok"
    assert sent < 300 * len(chunk)  # stopped reading early
    assert len(doc.text) < 150_000


def test_reddit_thread(load_json: Callable[[str], Any]) -> None:
    seen: list[httpx.Request] = []
    thread = load_json("reddit_thread.json")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        seen.append(req)
        return httpx.Response(200, json=thread)

    doc = _fetcher(handler).fetch("https://www.reddit.com/r/PathOfExile2/comments/1abc23/slug/")
    req = seen[0]
    assert req.url.host == "old.reddit.com"
    assert req.url.path == "/r/PathOfExile2/comments/1abc23.json"
    assert req.url.params["limit"] == "200" and req.url.params["sort"] == "top"
    assert doc.status == "ok" and doc.kind == "reddit"
    assert doc.title == "Party farming exploit?" and doc.author == "example_user"
    assert doc.published_at and doc.published_at.startswith("2026-")
    assert "Does party farming stack IIR" in doc.text
    assert doc.text.index("[u/bob, score 75]") < doc.text.index("[u/alice, score 50]")
    assert "[deleted]" not in doc.text and "zzz" not in doc.text


def test_reddit_thread_blocked() -> None:
    doc = _fetcher(lambda r: httpx.Response(403)).fetch(
        "https://www.reddit.com/r/PathOfExile2/comments/1abc23/", snippet="snip"
    )
    assert doc.status == "snippet" and doc.text == "snip"


def test_vtt_dedupe(load_text: Callable[[str], str]) -> None:
    text = parse_vtt(load_text("youtube_auto.vtt"))
    assert "<" not in text and "-->" not in text and "WEBVTT" not in text
    assert text.startswith("What's going on, boys? My name is K, the midter gamer")
    assert text.count("What's going on, boys?") == 1
    assert text.count("we're going to discuss how to get rich") == 1
    assert len(parse_vtt(load_text("youtube_auto.vtt"), max_chars=50)) <= 50


def test_reddit_thread_falls_back_to_firecrawl(load_json: Callable[[str], Any]) -> None:
    """old.reddit.com's login wall is answered by the rendering service (Public Content Policy)."""
    body = load_json("firecrawl_scrape.json")
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(f"{req.url.host}{req.url.path}")
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "old.reddit.com":
            return httpx.Response(302, headers={"location": "https://old.reddit.com/login/"})
        if req.url.host == "fc.test":
            return httpx.Response(200, json=body)
        raise AssertionError(f"unexpected request to {req.url}")

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch(
        "https://www.reddit.com/r/PathOfExile2/comments/1abc23/", snippet="snip"
    )
    assert doc.status == "ok" and doc.kind == "reddit"
    assert "old.reddit.com/r/PathOfExile2/comments/1abc23.json" in seen  # JSON route tried first
    assert "fc.test/v1/scrape" in seen  # then rendered


def test_reddit_render_failure_keeps_snippet(load_json: Callable[[str], Any]) -> None:
    body = load_json("firecrawl_scrape.json")
    body["data"]["metadata"]["statusCode"] = 403

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "fc.test":
            return httpx.Response(200, json=body)
        return httpx.Response(302, headers={"location": "https://old.reddit.com/login/"})

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch(
        "https://www.reddit.com/r/PathOfExile2/comments/1abc23/", snippet="snip"
    )
    assert doc.status == "snippet" and doc.text == "snip"


def test_reddit_edge_block_page_counts_as_block() -> None:
    """Reddit's edge sometimes answers a render with its "blocked by network security" page."""
    body = {
        "success": True,
        "data": {
            "markdown": "You've been blocked by network security.  File a ticket below.",
            "metadata": {"statusCode": 200, "url": "https://www.reddit.com/r/PathOfExile2/x/"},
        },
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "fc.test":
            return httpx.Response(200, json=body)
        return httpx.Response(302, headers={"location": "https://old.reddit.com/login/"})

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch(
        "https://www.reddit.com/r/PathOfExile2/comments/1abc23/", snippet="snip"
    )
    assert doc.status == "snippet" and doc.text == "snip"
    no_snip = _fetcher(handler, firecrawl_url="http://fc.test").fetch(
        "https://www.reddit.com/r/PathOfExile2/comments/1abc24/"
    )
    assert no_snip.status == "blocked" and no_snip.text == ""


def test_reddit_render_retries_past_the_block_page(load_json: Callable[[str], Any]) -> None:
    """Reddit's edge answers most renders with a block page; retries eventually get through."""
    good = load_json("firecrawl_scrape.json")
    edge_page = {
        "success": True,
        "data": {
            "markdown": "You've been blocked by network security.  File a ticket below.",
            "metadata": {"statusCode": 200, "url": "https://www.reddit.com/r/PathOfExile2/x/"},
        },
    }
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "old.reddit.com":
            return httpx.Response(302, headers={"location": "https://old.reddit.com/login/"})
        if req.url.host == "fc.test":
            calls["n"] += 1
            return httpx.Response(200, json=good if calls["n"] >= 3 else edge_page)
        raise AssertionError(f"unexpected request to {req.url}")

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch(
        "https://www.reddit.com/r/PathOfExile2/comments/1abc23/"
    )
    assert doc.status == "ok" and doc.kind == "reddit"
    assert calls["n"] == 3  # two block pages, then the real thread


def test_reddit_edge_blocks_do_not_cut_off_the_host() -> None:
    """The edge block page is a flaky rate limit, not a refusal: later threads still render."""
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "old.reddit.com":
            return httpx.Response(302, headers={"location": "https://old.reddit.com/login/"})
        if req.url.host == "fc.test":
            calls["n"] += 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "markdown": "You've been blocked by network security.",
                        "metadata": {"statusCode": 200, "url": "https://www.reddit.com/x/"},
                    },
                },
            )
        raise AssertionError(f"unexpected request to {req.url}")

    f = _fetcher(handler, firecrawl_url="http://fc.test")
    for i in range(3):
        doc = f.fetch(f"https://www.reddit.com/r/PathOfExile2/comments/1abc2{i}/")
        assert doc.status == "blocked"
    # No host cut-off: every thread got its full MAX_REDDIT_RENDER_ATTEMPTS renders.
    assert calls["n"] == 3 * MAX_REDDIT_RENDER_ATTEMPTS


# --- poe.ninja: the build list is hydrated client-side -------------------------------------------


def test_ninja_pages_render_the_full_hydrated_page() -> None:
    """The default render strips the hydrated build list; only the full page carries it."""
    body = {
        "success": True,
        "data": {
            "markdown": "Walker 7% | Deadeye 6% | Shaman 2% | individual builds follow",
            "metadata": {
                "statusCode": 200,
                "url": "https://poe.ninja/poe2/builds/forbiddenrites",
                "title": "Builds - Forbidden Rites - poe.ninja",
            },
        },
    }
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "fc.test":
            seen.append(req)
            return httpx.Response(200, json=body)
        raise AssertionError(f"unexpected request to {req.url}")

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch(
        "https://poe.ninja/poe2/builds/forbiddenrites"
    )
    assert doc.status == "ok" and doc.kind == "ninja"
    assert "Shaman" in doc.text
    import json

    payload = json.loads(seen[0].content)
    assert payload["onlyMainContent"] is False
    assert payload["waitFor"] == _NINJA_RENDER_WAIT_MS


def test_ninja_render_retries_past_engine_failures() -> None:
    """The rendering engines fail flakily on poe.ninja; retries eventually get the page."""
    good = {
        "success": True,
        "data": {
            "markdown": "Walker 7% | Deadeye 6%",
            "metadata": {"statusCode": 200, "url": "https://poe.ninja/poe2/builds/fr"},
        },
    }
    failed = {
        "success": False,
        "code": 500,
        "error": "All scraping engines failed to retrieve content from this URL.",
    }
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "fc.test":
            calls["n"] += 1
            if calls["n"] >= 3:
                return httpx.Response(200, json=good)
            return httpx.Response(500, json=failed)
        raise AssertionError(f"unexpected request to {req.url}")

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch(
        "https://poe.ninja/poe2/builds/forbiddenrites"
    )
    assert doc.status == "ok"
    assert calls["n"] == 3  # two engine failures, then the full page


def test_ninja_engine_failures_do_not_cut_off_the_host() -> None:
    """A flaky engine is a rate limit, not a refusal: later poe.ninja pages still render."""
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "fc.test":
            calls["n"] += 1
            return httpx.Response(
                500, json={"success": False, "error": "All scraping engines failed to retrieve."}
            )
        raise AssertionError(f"unexpected request to {req.url}")

    f = _fetcher(handler, firecrawl_url="http://fc.test")
    for i in range(2):
        doc = f.fetch(f"https://poe.ninja/poe2/builds/league{i}")
        assert doc.status == "blocked"
        assert doc.error == f"ninja render failed after {MAX_NINJA_RENDER_ATTEMPTS} attempts"
    # No host cut-off: both pages got their full MAX_NINJA_RENDER_ATTEMPTS renders.
    assert calls["n"] == 2 * MAX_NINJA_RENDER_ATTEMPTS


def test_robots_checked_before_firecrawl(load_json: Callable[[str], Any]) -> None:
    body = load_json("firecrawl_scrape.json")
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(f"{req.url.host}{req.url.path}")
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        return httpx.Response(200, json=body)

    f = _fetcher(handler, firecrawl_url="http://fc.test")
    denied = f.fetch("https://guides.test/private/x", snippet="snip")
    assert denied.status == "snippet" and "robots" in (denied.error or "")
    assert not any(c.startswith("fc.test") for c in calls)
    assert f.fetch("https://guides.test/open").status == "ok"
    assert any(c.startswith("fc.test") for c in calls)


def test_firecrawl_block_not_retried_via_http(load_json: Callable[[str], Any]) -> None:
    body = load_json("firecrawl_scrape.json")
    body["data"]["metadata"]["statusCode"] = 429
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(f"{req.url.host}{req.url.path}")
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, json=body)

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch("https://guides.test/x")
    assert doc.status == "blocked"
    assert calls == ["guides.test/robots.txt", "fc.test/v1/scrape"]


def test_blocked_host_memory() -> None:
    hits: dict[str, int] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        hits[req.url.host] = hits.get(req.url.host, 0) + 1
        return httpx.Response(200 if req.url.host == "fine.test" else 403, text="x")

    f = _fetcher(handler)
    assert f.fetch("https://bad.test/a").status == "blocked"
    assert f.fetch("https://bad.test/b").status == "blocked"
    third = f.fetch("https://bad.test/c", snippet="kept snippet")
    assert third.status == "snippet" and third.text == "kept snippet"
    assert hits["bad.test"] == 2  # third fetch short-circuited, no request made
    f.fetch("https://fine.test/a")
    assert hits["fine.test"] == 1  # other hosts unaffected


def test_firecrawl_date_meta_uploaddate() -> None:
    assert _firecrawl_date({"uploadDate": "2026-12-01"}) == "2026-12-01"
    assert (
        _firecrawl_date({"itemprop:uploadDate": "2026-12-01T08:00:00Z"}) == "2026-12-01T08:00:00Z"
    )
    assert _firecrawl_date({"og:video:release_date": "2026-12-01"}) == "2026-12-01"
    assert _firecrawl_date({"pubdate": "2026-12-01"}) == "2026-12-01"


def _bilibili_html(body: str) -> str:
    return f"<html><head><title>V</title></head><body><p>hello video page</p>{body}</body></html>"


def _bilibili_fetcher(page: str) -> Fetcher:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=page, headers=HTML)

    return _fetcher(handler)


def test_bilibili_jsonld_uploaddate() -> None:
    page = _bilibili_html(
        '<script type="application/ld+json">{"uploadDate": "2026-11-30T10:00:00+08:00"}</script>'
    )
    doc = _bilibili_fetcher(page).fetch("https://www.bilibili.com/video/BV1xx")
    assert doc.status == "ok"
    # on bilibili video URLs _bilibili_date runs first: 10:00 +08:00 == 02:00 UTC
    assert doc.published_at == "2026-11-30T02:00:00+00:00"


def test_bilibili_meta_itemprop_uploaddate() -> None:
    page = _bilibili_html('<meta itemprop="uploadDate" content="2026-11-30">')
    doc = _bilibili_fetcher(page).fetch("https://www.bilibili.com/video/BV1xx")
    assert doc.status == "ok"
    assert doc.published_at == "2026-11-30"


def test_bilibili_malformed_jsonld_returns_none() -> None:
    page = _bilibili_html('<script type="application/ld+json">{"uploadDate": {"broken": [</script>')
    doc = _bilibili_fetcher(page).fetch("https://www.bilibili.com/video/BV1xx")
    assert doc.status == "ok"
    assert doc.published_at is None


def test_bilibili_date_ignores_ordinary_meta_tags() -> None:
    page = '<html><head><meta charset="utf-8"><meta property="og:title" content="x"></head></html>'
    assert _bilibili_date(page) is None


def test_bilibili_date_is_linear_on_hostile_meta_tags() -> None:
    import time

    page = "<meta " + "a" * 190_000 + ">" + "<meta itemprop=x>" * 40_000
    t = time.perf_counter()
    assert _bilibili_date(page) is None
    assert time.perf_counter() - t < 1.0


_BILI_PAGE = (
    "<html><head><title>T_哔哩哔哩</title>"
    '<meta data-vue-meta="true" name="keywords" '
    'content="流放之路2组队刷图,组队,打宝团,哔哩哔哩,B站">'
    '<script type="application/ld+json">{"@type":"WebPage","name":"x"}</script>'
    '<script type="application/ld+json">{"@type":"VideoObject","name":"流放之路2组队刷图",'
    '"description":"四人组队光环辅助带两个输出，收益很高","uploadDate":"2026-05-10T19:11:14.000Z",'
    '"author":{"@type":"Person","name":"up主"}}</script>'
    "</head><body><nav>首页 番剧 直播 游戏中心</nav></body></html>"
)


def test_bilibili_video_page_read_directly_from_json_ld() -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(f"{req.url.host}{req.url.path}")
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=_BILI_PAGE, headers=HTML)

    f = _fetcher(handler, firecrawl_url="http://fc.test")
    doc = f.fetch("https://www.bilibili.com/video/BV1BY5H6cEiX")
    assert doc.status == "ok" and doc.kind == "bilibili"
    assert doc.published_at == "2026-05-10T19:11:14+00:00"
    assert doc.text.splitlines() == [
        "流放之路2组队刷图",
        "四人组队光环辅助带两个输出，收益很高",
        "标签: 组队, 打宝团",
    ]
    assert doc.author == "up主"
    assert not any(c.startswith("fc.test") for c in calls)  # Firecrawl is skipped for Bilibili


def test_bilibili_video_object_in_graph_and_bad_names() -> None:
    graph = (
        '<script type="application/ld+json">{"@graph":[{"@type":"WebPage"},'
        '{"@type":["VideoObject"],"name":"组队刷图","uploadDate":"2026-05-10"}]}</script>'
    )
    video = _bilibili_video(graph)
    assert video is not None and video["title"] == "组队刷图"
    bad = '<script type="application/ld+json">{"@type":"VideoObject","name":{"a":1}}</script>'
    assert _bilibili_video(bad) is None


def test_bilibili_video_scan_is_capped() -> None:
    import time

    page = '<script type="application/ld+json">' * 11_000
    t = time.perf_counter()
    assert _bilibili_video(page) is None
    assert time.perf_counter() - t < 1.0


# --- pobb.in build pages keep their PoB code --------------------------------------------------

_POB_CODE = "eNrtff1z2ziS6M" + "A" * 260
_POBB_HTML = (
    "<html><head><title data-x='1'>Level 90 Whirling Slash Ritualist [PoE 2]</title>"
    '<meta name="description" content="&#10145; Life: 2,251 | DPS: 33,593"/></head><body>'
    "<nav>Login</nav><textarea aria-label='Path of Building buildcode' readonly>"
    + _POB_CODE
    + "</textarea><p>Gear</p></body></html>"
)


def test_pobb_page_keeps_code_title_and_skips_firecrawl() -> None:
    from poe2gp.research.pob import find_codes

    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /raw\nDisallow: /api\n")
        return httpx.Response(200, text=_POBB_HTML, headers=HTML)

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch("https://pobb.in/JRM_JzYr625Y")
    assert doc.status == "ok" and doc.kind == "pob"
    assert doc.title == "Level 90 Whirling Slash Ritualist [PoE 2]"
    assert find_codes(doc.text) == [_POB_CODE]
    assert doc.text.splitlines()[0] == doc.title and "DPS: 33,593" in doc.text
    assert not any("fc.test" in u for u in seen)  # a renderer would drop the textarea


def test_sitemap_xml_skips_firecrawl_and_stays_raw() -> None:
    from poe2gp.research.sitewatch import parse_sitemap

    seen: list[str] = []
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc>https://devilcatpoe.com/builds/motang-curse-support</loc></url></urlset>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text=xml, headers={"content-type": "application/xml"})

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch(
        "https://devilcatpoe.com/sitemap.xml"
    )
    assert doc.status == "ok"
    assert parse_sitemap(doc.text) == ["https://devilcatpoe.com/builds/motang-curse-support"]
    assert not any("fc.test" in u for u in seen)  # a renderer would turn the XML into Markdown


def test_pobb_raw_is_barred_by_robots() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /raw\n")
        raise AssertionError("must not be fetched")

    doc = _fetcher(handler).fetch("https://pobb.in/raw/JRM_JzYr625Y")
    assert doc.status == "blocked" and "robots" in (doc.error or "")


def test_bot_protected_host_never_fetched() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, text="<html>page</html>", headers=HTML)

    fetcher = _fetcher(handler, firecrawl_url="http://fc.test")
    doc = fetcher.fetch(
        "https://mobalytics.gg/poe-2/builds/some-party-build", snippet="Aurabot party build"
    )
    assert seen == []
    assert doc.status == "snippet" and doc.text == "Aurabot party build"
    assert fetcher.fetch("https://www.mobalytics.gg/poe-2/x").status == "blocked"
    assert seen == []
