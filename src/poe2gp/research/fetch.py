from __future__ import annotations

import html
import json
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
import trafilatura

from poe2gp.research._http import (
    MAX_REDIRECTS,
    HostBlocks,
    RobotsGuard,
    Throttle,
    read_capped,
    user_agent,
)
from poe2gp.research.dates import extract_published_date
from poe2gp.research.errors import RedditApiError
from poe2gp.research.netguard import is_public_url
from poe2gp.research.types import FetchedDoc, FetchStatus, content_hash
from poe2gp.research.urls import canonical_url, classify_kind

if TYPE_CHECKING:
    from poe2gp.research.reddit_api import RedditApi

logger = logging.getLogger(__name__)

MAX_BYTES = 2 * 1024 * 1024
HTTP_TIMEOUT = 15.0
FIRECRAWL_TIMEOUT = 60.0
MAX_TRANSCRIPT_CHARS = 60_000
MAX_REDDIT_COMMENTS = 50
MAX_REDDIT_COMMENT_CHARS = 2000
MAX_REDDIT_SELFTEXT_CHARS = 8000
_BLOCK_STATUSES = frozenset({401, 403, 429, 503})

# Hosts that answer automated requests with an anti-bot challenge (checked 2026-12-10:
# mobalytics.gg returns 403 with cf-mitigated: challenge). Snippets only until the owner grants
# written permission; permitted hosts are then read via the rendering service (2026-12-11).
BOT_PROTECTED_HOSTS = ("mobalytics.gg",)


# Hosts whose owner has granted written permission can be lifted from the list by a setting:
# host -> Settings attribute (default off; see docs/deploy.md).
PERMISSION_SETTINGS = {"mobalytics.gg": "mobalytics_permitted"}


def permitted_hosts(settings: Any) -> frozenset[str]:
    """BOT_PROTECTED_HOSTS entries lifted by a setting (written permission from the host)."""
    return frozenset(h for h, attr in PERMISSION_SETTINGS.items() if getattr(settings, attr, False))


def _is_bot_protected(host: str, permitted: frozenset[str] = frozenset()) -> bool:
    """True for hosts that must not be fetched. `permitted`: hosts with written permission."""
    host = host.lower().split(":")[0]
    return any(
        (host == h or host.endswith("." + h)) and h not in permitted for h in BOT_PROTECTED_HOSTS
    )


_BLOCK_MARKERS = (
    "anubis",
    "making sure you're not a bot",
    "making sure you&#39;re not a bot",
    "just a moment...",
    "cf-chl",
    "checking your browser",
    "sign in to confirm you",
    # Reddit's edge answers some renders (2026-12-11) with its own block page.
    "blocked by network security",
)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SCRAPE_FAILED = "all scraping engines failed"
MAX_HOST_BLOCKS = 2
# Reddit's edge answers most renders with a "blocked by network security" page. Measured
# 2026-12-11: ~13% of render attempts get through regardless of gap, URL form or history (a
# 75s wait changed nothing: 1 of 8 threads both ways), so a thread is rendered several times:
# 3 attempts read 8 of 22 threads; 6 should reach ~1-(1-0.13)^6 ≈ 56%.
MAX_REDDIT_RENDER_ATTEMPTS = 6
# poe.ninja build/economy pages are Astro islands hydrated client-side: the SSR HTML carries
# only navigation text (~85 chars) and the default render strips the hydrated list too (~1k),
# while onlyMainContent=false + a hydration wait returns the full page (~67k, measured
# 2026-12-15). The engines fail flakily (~2 of 6 attempts), so a page is rendered up to
# MAX_NINJA_RENDER_ATTEMPTS times; the final failure is a rate limit, not a refusal.
MAX_NINJA_RENDER_ATTEMPTS = 3
_NINJA_RENDER_WAIT_MS = 6000  # time the headless browser gets to hydrate the build list
FETCH_DEADLINE = 60.0  # total seconds for one fetch (slow-drip responses)
MAX_API_BYTES = 4 * 1024 * 1024  # Firecrawl / Reddit JSON responses
MAX_VTT_BYTES = 1024 * 1024
_SHORT_TEXT = 2000  # markers only count when little real content was extracted
_REDDIT_THREAD = re.compile(r"^https://www\.reddit\.com/r/[^/]+/comments/[a-z0-9]+/$")
_VTT_TAG = re.compile(r"<[^>]+>")
_VTT_SKIP = ("WEBVTT", "Kind:", "Language:", "NOTE", "STYLE", "REGION")


def parse_vtt(vtt: str, max_chars: int = MAX_TRANSCRIPT_CHARS) -> str:
    """Plain text from a (rolling-cue) VTT: strip timing/tags and collapse repeated lines."""
    out: list[str] = []
    last = ""
    total = 0
    for raw in vtt.splitlines():
        line = raw.strip()
        if not line or "-->" in line or line.startswith(_VTT_SKIP):
            continue
        line = " ".join(html.unescape(_VTT_TAG.sub("", line)).split())
        if not line or line == last:
            continue
        last = line
        out.append(line)
        total += len(line) + 1
        if total >= max_chars:
            break
    return " ".join(out)[:max_chars]


def _default_ytdlp_info(url: str) -> dict[str, Any]:
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    return dict(info or {})


def _iso_from_epoch(value: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(value), tz=UTC).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _firecrawl_date(meta: dict[str, Any]) -> str | None:
    for key in (
        "publishedTime",
        "article:published_time",
        "og:article:published_time",
        "datePublished",
        "uploadDate",
        "itemprop:uploadDate",
        "og:video:release_date",
        "pubdate",
        "dcterms.created",
        "date",
    ):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


_BILIBILI_UPLOADDATE = re.compile(
    r"""["'](?:uploadDate|datePublished)["']\s*:\s*["']([^"']{4,60})["']""", re.IGNORECASE
)
# Bounded quantifiers keep the scan linear on hostile input (e.g. a 30k-char attribute).
_BILIBILI_META = re.compile(r"<meta\b[^>]{0,2048}>", re.IGNORECASE)
_BILIBILI_ATTR = re.compile(
    r"""([a-zA-Z_:.\-]{1,64})\s*=\s*(?:"([^"]{0,2048})"|'([^']{0,2048})')"""
)
_BILIBILI_TZ = timezone(timedelta(hours=8))  # a naive Bilibili timestamp is China time


_BILIBILI_VIDEO = re.compile(r"/video/(BV[0-9A-Za-z]+|av\d+)", re.IGNORECASE)


_KEYWORDS_META = re.compile(r"<meta\b[^>]{0,200}\bname=[\"']keywords[\"'][^>]{0,2048}>", re.I)
_CONTENT_ATTR = re.compile(r"\bcontent=(?:\"([^\"]{0,2048})\"|'([^']{0,2048})')", re.I)


def _ld_json_blocks(head: str, limit: int = 20) -> list[str]:
    """Bodies of the first `limit` JSON-LD script tags, found with str.find (linear: a regex
    re-scans the tail for every unclosed tag on hostile pages)."""
    lower = head.lower()
    out: list[str] = []
    pos = 0
    for _ in range(limit):
        at = lower.find("application/ld+json", pos)
        if at < 0:
            break
        open_end = lower.find(">", at)
        if open_end < 0:
            break
        close = lower.find("</script>", open_end, open_end + 20_001)
        if close >= 0:
            out.append(head[open_end + 1 : close])
            pos = close + 9
        else:
            pos = open_end + 1
    return out


def _video_object(parsed: Any) -> dict[str, Any] | None:
    """The schema.org VideoObject in a JSON-LD value (object, list or @graph), if any."""
    items = parsed if isinstance(parsed, list) else [parsed]
    for item in items[:20]:
        if not isinstance(item, dict):
            continue
        kind = item.get("@type")
        if kind == "VideoObject" or (isinstance(kind, list) and "VideoObject" in kind):
            return item
        graph = item.get("@graph")
        if isinstance(graph, list):
            found = _video_object(graph[:20])
            if found is not None:
                return found
    return None


def _bilibili_video(raw: str) -> dict[str, Any] | None:
    """Title, description, tags, author and upload date of a Bilibili video page, from its
    schema.org VideoObject (server-rendered). Subtitles and comments are only reachable through
    api.bilibili.com, which robots.txt disallows, so they are never fetched. None if absent."""
    head = raw[:400_000]
    for block in _ld_json_blocks(head):
        try:
            parsed = json.loads(block)
        except ValueError:
            continue
        data = _video_object(parsed)
        if data is None:
            continue
        name = data.get("name")
        title = name.strip() if isinstance(name, str) else ""
        description = data.get("description")
        desc = description.strip() if isinstance(description, str) else ""
        if not title:
            return None
        lines = [title]
        if desc and desc != title:
            lines.append(desc)
        tags = _KEYWORDS_META.search(head)
        if tags:
            m = _CONTENT_ATTR.search(tags.group(0))
            words = (m.group(1) or m.group(2) or "") if m else ""
            junk = {title, "哔哩哔哩", "bilibili", "B站", "弹幕"}
            kept = [w for w in (x.strip() for x in words.split(",")) if w and w not in junk]
            if kept:
                lines.append("标签: " + ", ".join(kept[:20]))
        author = data.get("author")
        name = author.get("name") if isinstance(author, dict) else None
        published = _bilibili_date(raw)
        return {
            "title": title,
            "author": str(name) if name else None,
            "published_at": published,
            "text": "\n".join(lines),
        }
    return None


def _bilibili_date(raw: str) -> str | None:
    """Upload date from a Bilibili video page: JSON-LD uploadDate/datePublished or meta tag.

    Returns an ISO string when parseable, else None; never raises on malformed HTML.
    """
    candidate: str | None = None
    try:
        head = raw[:200_000]
        for tag in _BILIBILI_META.finditer(head):
            attrs = {
                m.group(1).lower(): (m.group(2) or m.group(3) or "")
                for m in _BILIBILI_ATTR.finditer(tag.group(0))
            }
            key = (attrs.get("itemprop") or attrs.get("name") or "").lower()
            if key in ("uploaddate", "pubdate") and attrs.get("content"):
                candidate = attrs["content"]
                break
        else:
            m = _BILIBILI_UPLOADDATE.search(head)
            candidate = m.group(1) if m else None
        if not candidate:
            return None
        text = candidate.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        # date-only values stay plain dates; a naive clock time is China time (+08:00)
        if dt.time() == datetime.min.time():
            return dt.date().isoformat()
        dt = dt.replace(tzinfo=_BILIBILI_TZ)
    dt = dt.astimezone(UTC)
    return dt.date().isoformat() if dt.time() == datetime.min.time() else dt.isoformat()


_POBB_PATH = re.compile(r"^/[A-Za-z0-9_-]{4,40}/?$")
_TITLE_TAG = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_META_DESCRIPTION = re.compile(
    r"""<meta\b[^>]*\bname=["']description["'][^>]*\bcontent=(?:"([^"]*)"|'([^']*)')""",
    re.IGNORECASE | re.DOTALL,
)
_POBB_CODE_BOX = re.compile(r"<textarea[^>]*>\s*([A-Za-z0-9_=+/-]{200,})\s*</textarea>", re.I)


def _is_pobb_build_url(url: str) -> bool:
    """A pobb.in build page (`https://pobb.in/<id>`): the only pobb.in path we ever fetch."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.hostname or "").lower() in ("pobb.in", "www.pobb.in") and _POBB_PATH.match(
        parts.path or ""
    ) is not None


def _pobb_page(raw: str) -> dict[str, Any] | None:
    """Title and readable text (title, build summary, the PoB code) of a pobb.in build page.

    The page is server-rendered with the code in a read-only textarea; a text extractor would
    drop it, so it is kept verbatim for research.pob.find_codes. None when no code is found."""
    from poe2gp.research.pob import find_codes

    box = _POBB_CODE_BOX.search(raw)
    codes = [box.group(1)] if box else find_codes(raw)
    if not codes:
        return None
    title_m = _TITLE_TAG.search(raw[:200_000])
    title = " ".join(html.unescape(title_m.group(1)).split()) if title_m else ""
    desc_m = _META_DESCRIPTION.search(raw[:200_000])
    desc = html.unescape((desc_m.group(1) or desc_m.group(2) or "") if desc_m else "").strip()
    lines = [title] if title else []
    if desc:
        lines.append(desc)
    lines += ["Path of Building code:", codes[0]]
    return {"title": title or None, "text": "\n".join(lines)}


def is_caimogu_board(url: str) -> bool:
    """A caimogu.cc page that is not itself a post (board / circle index, listing)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (host == "caimogu.cc" or host.endswith(".caimogu.cc")) and not (
        parts.path or ""
    ).startswith("/post/")


_HREF = re.compile(r"""href\s*=\s*["']([^"'\s]{1,512})["']""", re.IGNORECASE)
MAX_BOARD_LINKS = 100


def caimogu_post_links(base: str, hrefs: list[str]) -> list[str]:
    """Canonical caimogu.cc /post/ URLs among `hrefs` (relative ones resolved on `base`)."""
    out: list[str] = []
    for href in hrefs:
        try:
            absolute = urljoin(base, html.unescape(href).strip())
            parts = urlsplit(absolute)
        except ValueError:
            continue
        host = (parts.hostname or "").lower().removeprefix("www.")
        if parts.scheme not in ("http", "https"):
            continue
        if not (host == "caimogu.cc" or host.endswith(".caimogu.cc")):
            continue
        if not (parts.path or "").startswith("/post/") or parts.path.rstrip("/") == "/post":
            continue
        canon = canonical_url(urlunsplit(("https", host, parts.path, parts.query, "")))
        if canon not in out:
            out.append(canon)
        if len(out) >= MAX_BOARD_LINKS:
            break
    return out


def _is_login_redirect(requested: str, final: str) -> bool:
    req, fin = urlsplit(requested), urlsplit(final)
    login = ("/login", "/signin", "/sign-in", "/account/login")
    return fin.path.lower().startswith(login) and not req.path.lower().startswith(login)


def _looks_blocked(raw: str, extracted: str) -> bool:
    if len(extracted) >= _SHORT_TEXT:
        return False
    head = raw[:20000].lower()
    return any(m in head for m in _BLOCK_MARKERS)


class Fetcher:
    def __init__(
        self,
        client: httpx.Client,
        *,
        firecrawl_url: str | None = None,
        contact: str = "",
        throttle: Throttle | None = None,
        ytdlp_info: Callable[[str], dict[str, Any]] | None = None,
        max_bytes: int = MAX_BYTES,
        timeout: float = HTTP_TIMEOUT,
        reddit_base: str = "https://old.reddit.com",
        web_client: httpx.Client | None = None,
        robots: RobotsGuard | None = None,
        host_blocks: HostBlocks | None = None,
        clock: Callable[[], float] = time.monotonic,
        deadline: float = FETCH_DEADLINE,
        owns_clients: bool = False,
        reddit_api: RedditApi | None = None,
        permitted_hosts: frozenset[str] = frozenset(),
    ) -> None:
        self._reddit_api = reddit_api
        self._permitted_hosts = permitted_hosts
        self._owns_clients = owns_clients  # close() only closes clients this fetcher owns
        # `client` talks to trusted internal services (Firecrawl); `web_client` fetches
        # untrusted public pages (production: SSRF-guarded transport, never follows redirects).
        self._client = client
        self._web = web_client or client
        self._clock = clock
        self._deadline = deadline
        self._firecrawl = firecrawl_url.rstrip("/") if firecrawl_url else None
        self._ua = user_agent(contact)
        self._throttle = throttle or Throttle(2.0)
        self._ytdlp_info = ytdlp_info or _default_ytdlp_info
        self._max_bytes = max_bytes
        self._timeout = timeout
        self._reddit_base = reddit_base.rstrip("/")
        self._robots = robots or RobotsGuard(self._web, self._ua, self._throttle, timeout=timeout)
        self._host_blocks = host_blocks or HostBlocks(MAX_HOST_BLOCKS)

    # ------------------------------------------------------------------ public

    def close(self) -> None:
        """Close the HTTP clients when this fetcher owns them (make_fetcher); else a no-op."""
        if not self._owns_clients:
            return
        self._client.close()
        if self._web is not self._client:
            self._web.close()

    def fetch(self, url: str, snippet: str | None = None) -> FetchedDoc:
        canon = canonical_url(url)
        kind = classify_kind(url)
        if not is_public_url(canon):
            return self._doc(canon, canon, kind, status="error", error="not a public URL")
        host = urlsplit(canon).netloc
        if _is_bot_protected(host, self._permitted_hosts):
            # Plain requests get an anti-bot challenge (HTTP 403). Without the owner's written
            # permission these hosts are never fetched; permitted ones are read via Firecrawl.
            doc = self._doc(canon, canon, kind, status="blocked", error="host refuses bots")
            return self._with_snippet(doc, snippet)
        if self._host_blocks.is_blocked(host):
            logger.info("Skipping %s: host blocked us %d times", canon, MAX_HOST_BLOCKS)
            doc = self._doc(
                canon, canon, kind, status="blocked", error="host blocked earlier in run"
            )
            return self._with_snippet(doc, snippet)
        try:
            if kind == "reddit" and _REDDIT_THREAD.match(canon):
                doc = self._fetch_reddit(canon)
            elif kind == "youtube" and "watch?v=" in canon:
                doc = self._fetch_youtube(canon)
            else:
                doc = self._fetch_web(canon, kind)
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Fetch failed for %s: %s", canon, exc)
            doc = self._doc(
                canon, canon, kind, status="error", error=f"{type(exc).__name__}: {exc}"
            )
        if doc.status == "blocked" and not (doc.error or "").startswith(
            ("disallowed by robots", "reddit edge block page", "ninja render failed")
        ):
            self._host_blocks.add(host)
            if kind == "reddit":
                self._host_blocks.add(urlsplit(self._reddit_base).netloc)
        return self._with_snippet(doc, snippet)

    def _with_snippet(self, doc: FetchedDoc, snippet: str | None) -> FetchedDoc:
        if doc.status == "blocked" and snippet:
            return self._doc(
                doc.url,
                doc.final_url,
                doc.kind,
                title=doc.title,
                text=snippet,
                status="snippet",
                error=doc.error,
            )
        return doc

    # --------------------------------------------------------------- poe.ninja

    def _fetch_ninja(self, canon: str) -> FetchedDoc | None:
        """Render the full hydrated page; returns None when Firecrawl is unavailable.

        The build list is an Astro island fetched client-side, so the page must be rendered
        with onlyMainContent=false and a hydration wait (see MAX_NINJA_RENDER_ATTEMPTS). The
        engines fail flakily (~2 of 6 attempts), so retry; the final failure is tagged as a
        rate limit so the host-block cutoff does not cut poe.ninja off after two bad pages.
        """
        doc: FetchedDoc | None = None
        for _ in range(MAX_NINJA_RENDER_ATTEMPTS):
            rendered = self._firecrawl_scrape(
                canon, "ninja", only_main_content=False, wait_ms=_NINJA_RENDER_WAIT_MS
            )
            if rendered is None:
                return None  # Firecrawl itself unavailable; the caller falls back to httpx
            doc = rendered
            if doc.status == "ok":
                return doc
        assert doc is not None
        if doc.status == "blocked":
            doc = self._doc(
                doc.url,
                doc.final_url,
                doc.kind,
                status="blocked",
                error=f"ninja render failed after {MAX_NINJA_RENDER_ATTEMPTS} attempts",
            )
        return doc

    # --------------------------------------------------------------- generic web

    def _fetch_web(self, canon: str, kind: str) -> FetchedDoc:
        if not self._robots.allowed(canon):
            return self._doc(canon, canon, kind, status="blocked", error="disallowed by robots.txt")
        if kind == "ninja":
            # The SSR page carries only navigation text and the default render strips the
            # hydrated build list too; read the full hydrated page (see MAX_NINJA_RENDER_ATTEMPTS).
            if self._firecrawl:
                doc = self._fetch_ninja(canon)
                if doc is not None:
                    return doc
            return self._fetch_http(canon, kind)
        if (
            self._firecrawl
            and kind != "bilibili"
            and not _is_pobb_build_url(canon)
            # Sitemaps (site watch) are XML for a parser, not a page to render into Markdown.
            and not urlsplit(canon).path.lower().endswith(".xml")
            # Unpermitted bot-protected hosts never reach here (fetch() short-circuits them);
            # permitted ones are read via the rendering service, which answers the challenge
            # their plain-HTTP endpoint raises (2026-12-11).
            and not _is_bot_protected(urlsplit(canon).netloc, self._permitted_hosts)
        ):
            # Firecrawl is only a renderer for JS-heavy pages; a block it reports is final.
            # Bilibili is read directly: its server HTML carries the video's JSON-LD, while the
            # rendered page is mostly site navigation. pobb.in likewise: the PoB code lives in a
            # textarea that renderers/extractors drop.
            doc = self._firecrawl_scrape(canon, kind)
            if doc is not None:
                return doc
        return self._fetch_http(canon, kind)

    def _firecrawl_scrape(
        self,
        url: str,
        kind: str,
        *,
        only_main_content: bool = True,
        wait_ms: int = 0,
    ) -> FetchedDoc | None:
        """Returns None when Firecrawl itself is unavailable (caller falls back to httpx)."""
        board = is_caimogu_board(url)
        payload: dict[str, Any] = {
            "url": url,
            "formats": ["markdown", "links"] if board else ["markdown"],
            "onlyMainContent": only_main_content,
        }
        if wait_ms:
            payload["waitFor"] = wait_ms
        self._throttle.wait(urlsplit(url).netloc)
        try:
            with self._client.stream(
                "POST", f"{self._firecrawl}/v1/scrape", json=payload, timeout=FIRECRAWL_TIMEOUT
            ) as resp:
                status_code = resp.status_code
                raw, too_big = read_capped(resp, MAX_API_BYTES)
        except httpx.HTTPError as exc:
            logger.warning("Firecrawl unavailable for %s: %s", url, exc)
            return None
        if too_big:
            return self._doc(url, url, kind, status="error", error="Firecrawl response too large")
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if status_code >= 500:
            if _SCRAPE_FAILED in raw.decode("utf-8", errors="replace").lower():
                # Firecrawl itself works; the target refused every engine: likely a block.
                return self._doc(
                    url, url, kind, status="blocked", error="Firecrawl: all scraping engines failed"
                )
            logger.warning("Firecrawl error HTTP %s for %s", status_code, url)
            return None
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            logger.warning("Firecrawl error HTTP %s for %s", status_code, url)
            return None
        meta = data.get("metadata") or {}
        text = (data.get("markdown") or "").strip()
        final = str(meta.get("url") or meta.get("sourceURL") or url)
        if not is_public_url(final):
            logger.warning("Firecrawl result for %s ended on a non-public URL", url)
            return self._doc(url, url, kind, status="error", error="final URL is not public")
        target_status = meta.get("statusCode")
        if (
            target_status in _BLOCK_STATUSES | {401}
            or _is_login_redirect(url, final)
            or _looks_blocked(text, text)
        ):
            return self._doc(url, final, kind, status="blocked", error=f"blocked ({target_status})")
        if not body.get("success") or not text:
            err = body.get("error") or f"empty Firecrawl result (status {target_status})"
            return self._doc(url, final, kind, status="error", error=str(err))
        links: list[str] = []
        if board and isinstance(data.get("links"), list):
            links = caimogu_post_links(final, [str(x) for x in data["links"] if isinstance(x, str)])
        return self._doc(
            url,
            final,
            kind,
            links=links,
            title=meta.get("title"),
            author=meta.get("author"),
            published_at=_firecrawl_date(meta),
            text=text,
            status="ok",
        )

    def _fetch_http(self, canon: str, kind: str) -> FetchedDoc:
        """GET with manual redirects: every hop must be public and allowed by robots.txt."""
        deadline = self._clock() + self._deadline
        current = canon
        hops = 0
        while True:
            if not is_public_url(current):
                return self._doc(
                    canon, current, kind, status="error", error="redirect to a non-public URL"
                )
            if not self._robots.allowed(current):
                return self._doc(
                    canon, current, kind, status="blocked", error="disallowed by robots.txt"
                )
            self._throttle.wait(urlsplit(current).netloc)
            with self._web.stream(
                "GET",
                current,
                headers={"User-Agent": self._ua},
                timeout=self._timeout,
                follow_redirects=False,
            ) as resp:
                if resp.status_code in _REDIRECT_STATUSES:
                    location = resp.headers.get("location")
                    hops += 1
                    if not location or hops > MAX_REDIRECTS:
                        return self._doc(
                            canon, current, kind, status="error", error="bad or endless redirect"
                        )
                    target = urljoin(current, location)
                    if _is_login_redirect(canon, target):
                        return self._doc(
                            canon, target, kind, status="blocked", error="login redirect"
                        )
                    current = target
                    continue
                final = current
                if resp.status_code in _BLOCK_STATUSES:
                    return self._doc(
                        canon, final, kind, status="blocked", error=f"HTTP {resp.status_code}"
                    )
                if resp.status_code >= 400:
                    return self._doc(
                        canon, final, kind, status="error", error=f"HTTP {resp.status_code}"
                    )
                ctype = resp.headers.get("content-type", "").lower()
                if ctype and not any(t in ctype for t in ("html", "text/", "xml")):
                    return self._doc(
                        canon,
                        final,
                        kind,
                        status="error",
                        error=f"unsupported content-type {ctype}",
                    )
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf.extend(chunk)
                    if self._clock() > deadline:
                        return self._doc(
                            canon, final, kind, status="error", error="fetch deadline exceeded"
                        )
                    if len(buf) >= self._max_bytes:
                        del buf[self._max_bytes :]
                        logger.info("Truncated %s at %d bytes", canon, self._max_bytes)
                        break
                charset = resp.charset_encoding or "utf-8"
            break
        try:
            raw = bytes(buf).decode(charset, errors="replace")
        except LookupError:
            raw = bytes(buf).decode("utf-8", errors="replace")
        if "html" not in ctype and "<html" not in raw[:2000].lower():
            text = raw.strip()
            return self._doc(canon, final, kind, text=text, status="ok" if text else "error")
        text = (
            trafilatura.extract(raw, url=final, include_comments=False, include_tables=True) or ""
        )
        if _looks_blocked(raw, text):
            return self._doc(canon, final, kind, status="blocked", error="bot-check page")
        if _is_pobb_build_url(final):
            pob_page = _pobb_page(raw)
            if pob_page is not None:
                return self._doc(canon, final, kind, status="ok", **pob_page)
        video = _bilibili_video(raw) if classify_kind(final) == "bilibili" else None
        if video is not None:
            return self._doc(canon, final, kind, status="ok", **video)
        links = caimogu_post_links(final, _HREF.findall(raw)) if is_caimogu_board(final) else []
        if not text:
            return self._doc(canon, final, kind, status="error", error="no extractable text")
        meta = trafilatura.extract_metadata(raw, default_url=final)
        title = getattr(meta, "title", None)
        author = getattr(meta, "author", None)
        if classify_kind(final) == "bilibili":  # host-checked, not just a /video/ path
            # On Bilibili video pages the page's own uploadDate wins over trafilatura's guess.
            published = (
                _bilibili_date(raw) or extract_published_date(raw) or getattr(meta, "date", None)
            )
        else:
            published = (
                extract_published_date(raw) or getattr(meta, "date", None) or _bilibili_date(raw)
            )
        return self._doc(
            canon,
            final,
            kind,
            title=title,
            author=author,
            published_at=published,
            text=text,
            status="ok",
            links=links,
        )

    # -------------------------------------------------------------------- reddit

    def _fetch_reddit(self, canon: str) -> FetchedDoc:
        doc = self._fetch_reddit_direct(canon)
        # robots.txt disallows every Reddit crawler, but the Public Content Policy grants
        # non-commercial reading of public content, and the rendering service reads a thread
        # the way a browser does (decided 2026-12-11). Reddit's edge answers most renders
        # with a block page, so retry: enough attempts get through for a few real threads
        # per run. Each attempt is throttled like any other request to the host.
        attempts = 0
        while doc.status != "ok" and self._firecrawl and attempts < MAX_REDDIT_RENDER_ATTEMPTS:
            rendered = self._firecrawl_scrape(canon, "reddit")
            if rendered is None:  # Firecrawl itself unavailable; keep the direct-route result
                break
            doc = rendered
            attempts += 1
        if doc.status == "blocked" and (doc.error or "").startswith("blocked (200)"):
            # A block page from Reddit's edge, not a refusal: mark it so the host-block
            # cutoff does not cut reddit short after two unlucky threads.
            doc = self._doc(
                doc.url,
                doc.final_url,
                doc.kind,
                status="blocked",
                error=f"reddit edge block page after {MAX_REDDIT_RENDER_ATTEMPTS} attempts",
            )
        return doc

    def _fetch_reddit_direct(self, canon: str) -> FetchedDoc:
        if self._reddit_api is not None:
            # No robots.txt check here: robots governs crawlers; oauth.reddit.com is the
            # official Data API, governed by Reddit's Data API terms (fixed host, read-only).
            try:
                return self._reddit_api.thread(canon)
            except (RedditApiError, httpx.HTTPError) as exc:
                logger.warning(
                    "Reddit API thread fetch failed for %s: %s; falling back", canon, exc
                )
        url = canon.replace("https://www.reddit.com", self._reddit_base, 1)
        json_url = f"{url.rstrip('/')}.json"
        if not self._robots.allowed(json_url):
            # The caller retries via the rendering service, then falls back to the snippet.
            return self._doc(
                canon, canon, "reddit", status="blocked", error="disallowed by robots.txt"
            )
        self._throttle.wait(urlsplit(self._reddit_base).netloc)
        with self._web.stream(
            "GET",
            json_url,
            params={"limit": "200", "sort": "top"},
            headers={"User-Agent": self._ua},
            timeout=self._timeout,
        ) as resp:
            status_code = resp.status_code
            raw, too_big = read_capped(resp, MAX_API_BYTES) if status_code == 200 else (b"", False)
        if status_code in _BLOCK_STATUSES | _REDIRECT_STATUSES:
            # No retry here: the caller decides (rendering service, then the search snippet).
            return self._doc(canon, canon, "reddit", status="blocked", error=f"HTTP {status_code}")
        if status_code != 200 or too_big:
            error = "reddit JSON too large" if too_big else f"HTTP {status_code}"
            return self._doc(canon, canon, "reddit", status="error", error=error)
        try:
            listing = json.loads(raw)
            post = listing[0]["data"]["children"][0]["data"]
            comment_children = listing[1]["data"]["children"]
        except (ValueError, KeyError, IndexError, TypeError):
            return self._doc(
                canon, canon, "reddit", status="error", error="unparseable reddit JSON"
            )
        comments: list[tuple[int, str, str]] = []
        self._collect_comments(comment_children, comments)
        comments.sort(key=lambda c: c[0], reverse=True)
        title = post.get("title") or ""
        parts = [f"# {title}", (post.get("selftext") or "").strip()[:MAX_REDDIT_SELFTEXT_CHARS]]
        if comments:
            parts.append("## Top comments")
            for score, author, body in comments[:MAX_REDDIT_COMMENTS]:
                parts.append(f"[u/{author}, score {score}] {body}")
        text = "\n\n".join(p for p in parts if p)
        return self._doc(
            canon,
            canon,
            "reddit",
            title=title,
            author=post.get("author"),
            published_at=_iso_from_epoch(post.get("created_utc")),
            text=text,
            status="ok",
        )

    def _collect_comments(self, children: list[Any], out: list[tuple[int, str, str]]) -> None:
        for child in children:
            if not isinstance(child, dict) or child.get("kind") != "t1":
                continue
            d = child.get("data", {})
            body = (d.get("body") or "").strip()[:MAX_REDDIT_COMMENT_CHARS]
            if body and body not in ("[deleted]", "[removed]"):
                out.append((int(d.get("score") or 0), d.get("author") or "[unknown]", body))
            replies = d.get("replies")
            if isinstance(replies, dict):
                self._collect_comments(replies.get("data", {}).get("children", []), out)

    # ------------------------------------------------------------------- youtube

    def _fetch_youtube(self, canon: str) -> FetchedDoc:
        from yt_dlp.utils import YoutubeDLError

        try:
            info = self._ytdlp_info(canon)
        except YoutubeDLError as exc:
            msg = str(exc)
            status: FetchStatus = "blocked" if "not a bot" in msg or "Sign in" in msg else "error"
            return self._doc(canon, canon, "youtube", status=status, error=msg[:300])
        title = info.get("title") or ""
        description = (info.get("description") or "").strip()
        transcript = ""
        vtt_url = self._pick_vtt(info)
        if vtt_url:
            transcript = self._fetch_vtt(vtt_url, canon)
        parts = [f"# {title}", f"Channel: {info.get('channel') or info.get('uploader') or ''}"]
        if description:
            parts.append(description)
        if transcript:
            parts.append("## Transcript\n" + transcript)
        published = None
        upload = info.get("upload_date")
        if isinstance(upload, str) and len(upload) == 8 and upload.isdigit():
            published = f"{upload[:4]}-{upload[4:6]}-{upload[6:]}"
        if published is None:
            published = _iso_from_epoch(info.get("timestamp") or info.get("release_timestamp"))
        return self._doc(
            canon,
            canon,
            "youtube",
            title=title,
            author=info.get("channel") or info.get("uploader"),
            published_at=published,
            text="\n\n".join(parts),
            status="ok",
        )

    def _fetch_vtt(self, vtt_url: str, canon: str) -> str:
        """Subtitle text, or "" when it may not / cannot be fetched (robots, non-public, size)."""
        if not is_public_url(vtt_url) or not self._robots.allowed(vtt_url):
            logger.info("Subtitle download for %s skipped (robots.txt / non-public)", canon)
            return ""
        self._throttle.wait(urlsplit(vtt_url).netloc)
        with self._web.stream(
            "GET", vtt_url, headers={"User-Agent": self._ua}, timeout=self._timeout
        ) as resp:
            if resp.status_code != 200:
                logger.info("Subtitle download HTTP %s for %s", resp.status_code, canon)
                return ""
            raw, _ = read_capped(resp, MAX_VTT_BYTES)
        return parse_vtt(raw.decode("utf-8", errors="replace"))

    @staticmethod
    def _pick_vtt(info: dict[str, Any]) -> str | None:
        for source in ("subtitles", "automatic_captions"):
            tracks = info.get(source) or {}
            for lang in ("en", "en-orig", "en-US", "en-GB"):
                for fmt in tracks.get(lang) or []:
                    if fmt.get("ext") == "vtt" and fmt.get("url"):
                        return str(fmt["url"])
        return None

    # -------------------------------------------------------------------- helper

    @staticmethod
    def _doc(
        url: str,
        final_url: str,
        kind: str,
        *,
        status: FetchStatus,
        text: str = "",
        title: str | None = None,
        author: str | None = None,
        published_at: str | None = None,
        error: str | None = None,
        links: list[str] | None = None,
    ) -> FetchedDoc:
        return FetchedDoc(
            url=url,
            final_url=final_url,
            kind=kind,
            title=title,
            author=author,
            published_at=published_at,
            text=text,
            status=status,
            content_hash=content_hash(text),
            error=error,
            links=list(links or []),
        )
