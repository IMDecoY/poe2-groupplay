"""Tests for the site watch: sitemap parsing, DevilCat filtering, ordering and failure modes."""

from __future__ import annotations

from poe2gp.research.sitewatch import SITE_WATCH, SiteWatch, parse_sitemap, watch_urls
from poe2gp.research.types import FetchedDoc

from .helpers import FakeFetcher, make_doc

SITEMAP_URL = "https://devilcatpoe.com/sitemap.xml"
BUILD = "https://devilcatpoe.com/builds/motang-curse-support"


def _site(**overrides: object) -> SiteWatch:
    """A DevilCat-like watch: same host/prefix as SITE_WATCH, overridable fields."""
    base: dict[str, object] = {
        "host": "devilcatpoe.com",
        "sitemap_url": SITEMAP_URL,
        "path_prefix": "/builds/",
        "exclude": (),
        "max_per_run": 15,
    }
    base.update(overrides)
    return SiteWatch(**base)  # type: ignore[arg-type]


def _sitemap(urls: list[str], *, url: str = SITEMAP_URL, ns: bool = True) -> FetchedDoc:
    attrs = ' xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"' if ns else ""
    body = f"<urlset{attrs}>" + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"
    return make_doc(url, body)


def _fetcher(urls: list[str], **kw: object) -> FakeFetcher:
    return FakeFetcher({SITEMAP_URL: _sitemap(urls, **kw)})  # type: ignore[arg-type]


def test_parse_sitemap_namespace_and_order() -> None:
    urls = ["https://devilcatpoe.com/builds/b", "https://devilcatpoe.com/builds/a"]
    assert parse_sitemap(_sitemap(urls).text) == urls


def test_parse_sitemap_without_namespace() -> None:
    doc = _sitemap([BUILD], ns=False)
    assert parse_sitemap(doc.text) == [BUILD]


def test_parse_sitemap_broken_xml() -> None:
    assert parse_sitemap("<urlset><url><loc>unclosed") == []


def test_site_watch_devilcat_filter() -> None:
    fetcher = _fetcher(
        [
            "https://devilcatpoe.com/builds/",  # index
            BUILD,
            "https://devilcatpoe.com/en/builds/motang-curse-support",  # /en/ duplicate
            "https://devilcatpoe.com/builds/class-monk",  # class index page
            "https://devilcatpoe.com/builds/dragon-oil-barrage-leveling",  # leveling guide
            "https://devilcatpoe.com/gems",  # outside /builds/
            "https://evil.example/builds/x",  # other host
        ]
    )
    assert watch_urls(fetcher, SITE_WATCH) == [BUILD]


def test_site_watch_cap_keeps_sitemap_order() -> None:
    urls = [f"https://devilcatpoe.com/builds/b{i:02d}" for i in range(20)]
    out = watch_urls(_fetcher(urls), (_site(max_per_run=15),))
    assert out == urls[:15]


def test_site_watch_known_urls_come_last() -> None:
    urls = [f"https://devilcatpoe.com/builds/b{i:02d}" for i in range(16)]
    known = {urls[0], urls[1]}
    out = watch_urls(_fetcher(urls), (_site(max_per_run=15),), known=known)
    # fresh first in sitemap order, known after; the cap still applies (last known URL dropped)
    assert out == urls[2:] + [urls[0]]


def test_site_watch_dedupes() -> None:
    out = watch_urls(_fetcher([BUILD, BUILD]), (_site(),))
    assert out == [BUILD]


def test_site_watch_blocked_sitemap_returns_empty() -> None:
    fetcher = FakeFetcher(
        {SITEMAP_URL: make_doc(SITEMAP_URL, "", status="blocked", error="HTTP 403")}
    )
    assert watch_urls(fetcher, (_site(),)) == []


def test_site_watch_fetcher_raising_returns_empty() -> None:
    class RaisingFetcher:
        def fetch(self, url: str, snippet: str | None = None) -> FetchedDoc:
            raise RuntimeError("boom")

    assert watch_urls(RaisingFetcher(), (_site(),)) == []
