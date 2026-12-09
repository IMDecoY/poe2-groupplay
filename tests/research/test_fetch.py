from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

import httpx

from poe2gp.research._http import Throttle
from poe2gp.research.fetch import Fetcher, parse_vtt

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


def test_reddit_blocked_no_firecrawl() -> None:
    hosts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hosts.append(req.url.host)
        if req.url.host == "old.reddit.com":
            return httpx.Response(302, headers={"location": "https://old.reddit.com/login/"})
        raise AssertionError(f"unexpected request to {req.url}")

    f = _fetcher(handler, firecrawl_url="http://fc.test")
    with_snip = f.fetch("https://www.reddit.com/r/PathOfExile2/comments/1abc23/", snippet="snip")
    no_snip = f.fetch("https://www.reddit.com/r/PathOfExile2/comments/1abc24/")
    assert with_snip.status == "snippet" and with_snip.text == "snip"
    assert no_snip.status == "blocked" and no_snip.text == ""
    assert "fc.test" not in hosts  # Firecrawl never used to route around the block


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
