from __future__ import annotations

import html
import json
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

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
_BLOCK_MARKERS = (
    "anubis",
    "making sure you're not a bot",
    "making sure you&#39;re not a bot",
    "just a moment...",
    "cf-chl",
    "checking your browser",
    "sign in to confirm you",
)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SCRAPE_FAILED = "all scraping engines failed"
MAX_HOST_BLOCKS = 2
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
        "dcterms.created",
        "date",
    ):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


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
    ) -> None:
        self._reddit_api = reddit_api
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
        if doc.status == "blocked" and not (doc.error or "").startswith("disallowed by robots"):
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

    # --------------------------------------------------------------- generic web

    def _fetch_web(self, canon: str, kind: str) -> FetchedDoc:
        if not self._robots.allowed(canon):
            return self._doc(canon, canon, kind, status="blocked", error="disallowed by robots.txt")
        if self._firecrawl:
            # Firecrawl is only a renderer for JS-heavy pages; a block it reports is final.
            doc = self._firecrawl_scrape(canon, kind)
            if doc is not None:
                return doc
        return self._fetch_http(canon, kind)

    def _firecrawl_scrape(self, url: str, kind: str) -> FetchedDoc | None:
        """Returns None when Firecrawl itself is unavailable (caller falls back to httpx)."""
        payload = {"url": url, "formats": ["markdown"], "onlyMainContent": True}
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
        return self._doc(
            url,
            final,
            kind,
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
        if not text:
            return self._doc(canon, final, kind, status="error", error="no extractable text")
        meta = trafilatura.extract_metadata(raw, default_url=final)
        title = getattr(meta, "title", None)
        author = getattr(meta, "author", None)
        published = extract_published_date(raw) or getattr(meta, "date", None)
        return self._doc(
            canon,
            final,
            kind,
            title=title,
            author=author,
            published_at=published,
            text=text,
            status="ok",
        )

    # -------------------------------------------------------------------- reddit

    def _fetch_reddit(self, canon: str) -> FetchedDoc:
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
            # Respect robots everywhere: the caller falls back to the search snippet.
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
            # Never route around a block (no Firecrawl retry): caller falls back to the snippet.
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
        )
