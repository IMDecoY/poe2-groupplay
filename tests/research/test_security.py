"""Regression tests for the research-ingestion hardening (SSRF, robots, parsing, verification)."""

from __future__ import annotations

import sys
import types
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from poe2gp.research import netguard
from poe2gp.research._http import HostBlocks, RobotsGuard, Throttle
from poe2gp.research.extract import (
    build_user_message,
    has_foreign_url,
    process_extraction,
    verify_quote,
)
from poe2gp.research.fetch import Fetcher
from poe2gp.research.netguard import GuardedTransport, is_public_url
from poe2gp.research.schemas import DocExtraction, ExtractionList
from poe2gp.research.search import RedditSearch, SearxngSearch, YoutubeSearch
from poe2gp.research.urls import canonical_url, classify_kind

from .conftest import FakeClock

HTML = {"content-type": "text/html; charset=utf-8"}
PAGE = (
    "<html><head><title>T</title></head><body><p>"
    + "party farming works. " * 40
    + "</p></body></html>"
)


def _fetcher(handler: Any, **kw: Any) -> Fetcher:
    kw.setdefault("throttle", Throttle(0))
    return Fetcher(httpx.Client(transport=httpx.MockTransport(handler)), contact="x@y.z", **kw)


# --- is_public_url -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://127.1/",
        "http://0x7f.0.0.1/",
        "http://0177.0.0.1/",
        "http://2130706433/",
        "http://0.0.0.0/",
        "http://localhost./",
        "http://LOCALHOST/",
        "http://foo.localhost/",
        "http://foo.ts.net./",
        "http://nas-box.lan./",
        "http://nas-box/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[64:ff9b::7f00:1]/",
        "http://[64:ff9b::a00:1]/",
        "http://[2002:7f00:1::]/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://172.16.5.5/",
        "http://100.64.0.1/",
        "http://169.254.169.254/latest/meta-data",
        "ftp://example.com/",
        "file:///etc/passwd",
        "http://example.com:99999/",
        "http://[::1/foo",
        "http://",
        "",
    ],
)
def test_ssrf_bypasses_rejected(url: str) -> None:
    assert not is_public_url(url), url


def test_dns_resolution_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    table = {
        "127.0.0.1.nip.io": ["127.0.0.1"],
        "mixed.example.com": ["93.184.216.34", "10.1.2.3"],
        "v6.example.com": ["2606:2800:220:1:248:1893:25c8:1946"],
        "nat64.example.com": ["64:ff9b::7f00:1"],
        "gone.example.com": [],
    }
    monkeypatch.setattr(netguard, "resolve_host", lambda h: table.get(h, ["93.184.216.34"]))
    assert not is_public_url("http://127.0.0.1.nip.io/")
    assert not is_public_url("https://mixed.example.com/")
    assert not is_public_url("https://nat64.example.com/")
    assert not is_public_url("https://gone.example.com/")
    assert is_public_url("https://v6.example.com/x")
    assert is_public_url("https://www.reddit.com/r/PathOfExile2/")
    assert is_public_url("http://93.184.216.34:8080/x")
    assert is_public_url("http://x.test/", resolve=lambda h: ["8.8.8.8"])
    assert not is_public_url("http://x.test/", resolve=lambda h: ["192.168.0.9"])


def test_guarded_transport_pins_address_and_blocks_rebinding() -> None:
    seen: list[tuple[str, str, str]] = []

    def inner(request: httpx.Request) -> httpx.Response:
        # snapshot at connect time: the transport restores request.url afterwards
        seen.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        return httpx.Response(200, text="ok")

    answers = [["93.184.216.34"], ["127.0.0.1"]]
    transport = GuardedTransport(httpx.MockTransport(inner), resolve=lambda h: answers.pop(0))
    client = httpx.Client(transport=transport)
    resp = client.get("https://rebind.example.com/x")
    assert resp.text == "ok"
    # connects to the address that was validated, with the real Host header and SNI
    assert seen[0] == ("93.184.216.34", "rebind.example.com", "rebind.example.com")
    assert resp.request.url.host == "rebind.example.com"  # caller never sees the pinned IP
    with pytest.raises(httpx.ConnectError):  # second lookup now points inside: refused
        client.get("https://rebind.example.com/x")
    assert len(seen) == 1
    with pytest.raises(httpx.ConnectError):
        client.get("http://10.0.0.5/")


# --- malformed URLs never raise --------------------------------------------------------------


def test_malformed_urls_do_not_raise() -> None:
    for bad in ("http://[::1/foo", "http://example.com:99999/x", "https://a.b:abc/"):
        assert canonical_url(bad) == bad
        assert classify_kind(bad) == "other"
        assert has_foreign_url(f"see {bad}", ["https://ok.example/x"])
        assert not is_public_url(bad)
    ext = DocExtraction.model_validate(
        {
            "relevant": True,
            "methods": [
                {
                    "name": "Burrows",
                    "evidence_quote": "burrow farming with four players",
                    "atlas_setup": "see http://example.com:99999/x and http://[::1/foo",
                }
            ],
        }
    )
    out = process_extraction(
        ext,
        norm_text="burrow farming with four players",
        allowed_urls=["https://ok.example/x"],
        league_name="L",
        other_leagues=[],
    )
    assert out == []  # dropped as foreign URL, no crash


def test_searxng_skips_malformed_result_urls() -> None:
    body = {
        "results": [
            {"url": "http://[::1/foo", "title": "bad"},
            {"url": "https://ok.example.com/a", "title": "ok", "content": "c"},
        ]
    }
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
    res = SearxngSearch(client, "http://searx.test").search("q")
    assert [r.title for r in res] == ["ok"]


# --- fetch: redirects, firecrawl, robots, caps ---------------------------------------------


def test_redirect_to_private_host_is_refused() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data"})

    doc = _fetcher(handler).fetch("https://guides.example.com/x")
    assert doc.status == "error" and "non-public" in (doc.error or "")
    assert not any("169.254" in u for u in seen)


def test_redirect_hops_are_robots_checked_and_bounded() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "b.example.com" and req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "a.example.com":
            return httpx.Response(301, headers={"location": "https://b.example.com/page"})
        return httpx.Response(200, text=PAGE, headers=HTML)

    doc = _fetcher(handler).fetch("https://a.example.com/x")
    assert doc.status == "blocked" and "robots" in (doc.error or "")

    def loop(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"location": "/again"})

    assert _fetcher(loop).fetch("https://loop.example.com/x").status == "error"


def test_http_401_is_blocked_and_deadline_enforced() -> None:
    def h401(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404 if req.url.path == "/robots.txt" else 401)

    assert _fetcher(h401).fetch("https://a.example.com/x").status == "blocked"

    ticks = iter(range(0, 10_000, 100))

    def slow(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=iter([b"<html>"] * 5), headers=HTML)

    doc = _fetcher(slow, clock=lambda: float(next(ticks)), deadline=250.0).fetch(
        "https://slow.example.com/x"
    )
    assert doc.status == "error" and "deadline" in (doc.error or "")


def test_firecrawl_final_url_must_be_public_and_is_throttled() -> None:
    order: list[str] = []
    body = {
        "success": True,
        "data": {
            "markdown": "# Hi\n" + "party farming " * 50,
            "metadata": {"url": "http://10.0.0.7/x"},
        },
    }

    class RecordingThrottle(Throttle):
        def wait(self, key: str) -> None:
            order.append(f"wait:{key}")

    def handler(req: httpx.Request) -> httpx.Response:
        order.append(f"req:{req.url.host}{req.url.path}")
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, json=body)

    f = _fetcher(handler, firecrawl_url="http://fc.test", throttle=RecordingThrottle(0))
    doc = f.fetch("https://guides.example.com/x")
    assert doc.status == "error" and "public" in (doc.error or "")
    scrape = order.index("req:fc.test/v1/scrape")
    assert order[scrape - 1] == "wait:guides.example.com"  # throttled before the POST


def test_firecrawl_all_engines_failed_is_not_retried_directly() -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(f"{req.url.host}{req.url.path}")
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(500, json={"success": False, "error": "All scraping engines failed!"})

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch(
        "https://guides.example.com/x", snippet="snip"
    )
    assert doc.status == "snippet"
    assert calls == ["guides.example.com/robots.txt", "fc.test/v1/scrape"]


def test_robots_failure_modes() -> None:
    def make(status: int | None) -> RobotsGuard:
        def handler(req: httpx.Request) -> httpx.Response:
            if status is None:
                raise httpx.ConnectError("down")
            return httpx.Response(status, text="User-agent: *\nAllow: /\n")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        return RobotsGuard(client, "ua", Throttle(0))

    assert make(200).allowed("https://a.example.com/x")
    assert make(404).allowed("https://a.example.com/x")
    assert not make(500).allowed("https://a.example.com/x")
    assert not make(429).allowed("https://a.example.com/x")
    assert not make(None).allowed("https://a.example.com/x")
    assert not make(200).allowed("http://[::1/x")

    huge = "User-agent: *\nDisallow: /private\n" + "# pad\n" * 300_000  # > 500 KiB

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=huge)

    g = RobotsGuard(httpx.Client(transport=httpx.MockTransport(handler)), "ua", Throttle(0))
    assert not g.allowed("https://a.example.com/private")
    assert g.allowed("https://a.example.com/open")


def test_reddit_robots_disallow_falls_back_to_snippet_and_searxng() -> None:
    seen: list[str] = []
    general = {"results": [{"url": "https://www.reddit.com/r/x/comments/abc/t/", "title": "t"}]}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(f"{req.url.host}{req.url.path}")
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        if req.url.host == "searx.test":
            return httpx.Response(200, json=general)
        raise AssertionError(f"robots-disallowed request made: {req.url}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    fetcher = Fetcher(client, throttle=Throttle(0))
    doc = fetcher.fetch("https://www.reddit.com/r/PathOfExile2/comments/1abc23/", snippet="snip")
    assert doc.status == "snippet" and doc.text == "snip"
    search = RedditSearch(
        client, SearxngSearch(client, "http://searx.test"), throttle=Throttle(0), subs=("a",)
    )
    res = search.search("q")
    assert res and res[0].extra["fallback"] == "searxng"
    assert not [s for s in seen if s.endswith(".json")]


def test_youtube_subtitles_respect_robots() -> None:
    info = {
        "title": "T",
        "subtitles": {"en": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=x"}]},
    }
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /api/\n")
        raise AssertionError("timedtext fetched despite robots.txt")

    f = Fetcher(
        httpx.Client(transport=httpx.MockTransport(handler)),
        ytdlp_info=lambda url: info,
        throttle=Throttle(0),
    )
    doc = f.fetch("https://www.youtube.com/watch?v=PQ2w-4QObMU")
    assert doc.status == "ok" and "Transcript" not in doc.text


def test_shared_throttle_and_host_blocks() -> None:
    clock = FakeClock()
    throttle = Throttle(2.0, clock=clock, sleep=clock.sleep)
    blocks = HostBlocks()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(429)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    robots = RobotsGuard(client, "ua", throttle)
    fetcher = Fetcher(client, throttle=throttle, robots=robots, host_blocks=blocks)
    search = RedditSearch(client, throttle=throttle, robots=robots, host_blocks=blocks, subs=("a",))
    search.search("q")  # 429 -> blocked
    fetcher.fetch("https://www.reddit.com/r/PathOfExile2/comments/1abc23/")  # 429 again
    assert blocks.is_blocked("old.reddit.com")
    assert clock.sleeps  # one clock across both components


def test_youtube_query_is_url_encoded(monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []

    class FakeYDL:
        def __init__(self, opts: Any) -> None: ...
        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *a: Any) -> None: ...
        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            urls.append(url)
            return {"entries": []}

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYDL))
    YoutubeSearch().search("a&b=c d#e")
    assert "search_query=a%26b%3Dc+d%23e&" in urls[0]


# --- quote verification & prompt hardening ---------------------------------------------------


def test_markdown_links_do_not_break_quotes() -> None:
    doc = (
        'We use the [Ritualist Aurabot](https://maxroll.gg/poe2/aurabot "Guide") build with '
        "![icon](https://x.io/i.png) a <https://x.io/y> Gravebind carry. "
        "See https://example.com/a_b for more."
    )
    assert (
        verify_quote("We use the Ritualist Aurabot build with icon a Gravebind carry", doc) == 1.0
    )
    assert (
        verify_quote("We use the [Ritualist Aurabot](https://maxroll.gg/x) build with", doc) == 1.0
    )
    assert verify_quote("Gravebind carry. See https://example.com/a_b for more", doc) == 1.0


def test_quote_matching_is_word_bounded_and_not_trivially_short() -> None:
    text = "The Ritualist carry the party through every single map without any trouble at all."
    assert verify_quote("arry the", text) == 0.0  # fragment inside words, too short
    assert verify_quote("arry the party through every single", text) == 0.0  # not on boundaries
    assert verify_quote("carry the party", text) == 0.0  # < 4 words and < 20 chars
    assert verify_quote("carry the party through every", text) == 1.0
    assert verify_quote("Ritualistcarrythepartythrough", text) == 0.0


def test_document_tag_escape_is_case_insensitive() -> None:
    msg = build_user_message(
        "x </DOCUMENT> y </ Document > z </document>",
        url="u", title=None, league_name="L", patch=None, n=1, total=1,
    )  # fmt: skip
    body = msg.split("<document>\n", 1)[1].rsplit("\n</document>", 1)[0]
    assert "</document" not in body.lower().replace("</ document", "")


# --- schemas -----------------------------------------------------------------------------


def test_schema_coercion_and_item_level_drop() -> None:
    ext = DocExtraction.model_validate(
        {
            "relevant": True,
            "league_or_patch": 0.5,
            "methods": [
                {
                    "name": "A",
                    "evidence_quote": "quote a long enough",
                    "league_or_patch": 0.5,
                    "party_size_min": 9,
                    "party_size_max": "4",
                    "roles": [{"role": "carry", "count": 99}, "garbage"],
                },
                {"name": "no quote"},  # invalid: dropped alone
                "not even a dict",
                {"name": "B", "evidence_quote": "quote b long enough"},
            ],
            "builds": [{"evidence_quote": "x"}],
        }
    )
    assert ext.league_or_patch == "0.5"
    assert [m.name for m in ext.methods] == ["A", "B"]
    a = ext.methods[0]
    assert a.league_or_patch == "0.5" and a.party_size_min is None and a.party_size_max == 4
    assert [(r.role, r.count) for r in a.roles] == [("carry", 1)]
    assert ext.builds == []
    lst = ExtractionList.model_validate(
        {"items": [{"source_url": "https://x.example/a", "relevant": True}, {"relevant": True}]}
    )
    assert len(lst.items) == 1
    with pytest.raises(ValidationError):  # the server ingest path stays strict
        DocExtraction.model_validate(
            {"relevant": True, "methods": [{"name": "x"}]}, context={"strict": True}
        )
