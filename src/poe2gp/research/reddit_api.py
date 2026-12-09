"""Reddit's official Data API (application-only OAuth, read-only).

www.reddit.com/robots.txt disallows crawlers, so without credentials Reddit is only reachable
through search-engine snippets. With a registered "script" app the API is the sanctioned route
for this non-commercial research use. Both hosts below are fixed constants (never derived from
untrusted input), so this client is a plain internal httpx client, not the SSRF web client.

Secrets: the client secret only goes into the token request's basic-auth header and the bearer
token only into `Authorization`; neither is ever logged or placed in a URL.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from poe2gp import __version__
from poe2gp.research._http import Throttle, read_capped
from poe2gp.research.errors import RedditApiError, RedditRateLimited, RedditServerError
from poe2gp.research.fetch import (
    MAX_BYTES,
    MAX_REDDIT_COMMENT_CHARS,
    MAX_REDDIT_COMMENTS,
    MAX_REDDIT_SELFTEXT_CHARS,
)
from poe2gp.research.types import FetchedDoc, SearchResult, content_hash

logger = logging.getLogger(__name__)

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
API_BASE = "https://oauth.reddit.com"
# Fixed constants only: if this ever stops holding, the plain (non-SSRF-guarded) client is unsafe.
assert TOKEN_URL.startswith("https://www.reddit.com/") and API_BASE == "https://oauth.reddit.com"

TOKEN_MARGIN = 60.0  # refresh this many seconds before the token expires
MAX_API_BYTES = 4 * 1024 * 1024
MAX_TOKEN_BYTES = 64 * 1024
MAX_WAIT = 120.0  # never sleep longer than this for a rate-limit reset
BACKOFF_SECONDS = 60.0  # after a 429/5xx: fail fast for this long instead of hammering
SNIPPET_CHARS = 300
_SUB = r"[A-Za-z0-9_]{1,50}"
_ID = r"[a-z0-9]{1,12}"
_THREAD_URL = re.compile(rf"https://www\.reddit\.com/r/({_SUB})/comments/({_ID})/")
_SAFE_SUB = re.compile(_SUB)
_SAFE_ID = re.compile(_ID)


def _iso_utc(value: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(value), tz=UTC).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class RedditApi:
    def __init__(
        self,
        client: httpx.Client,
        client_id: str,
        client_secret: str,
        username: str = "",
        throttle: Throttle | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 15.0,
    ) -> None:
        self._client = client
        self._id = client_id
        self._secret = client_secret
        self._clock = clock
        self._sleep = sleep
        self._timeout = timeout
        self._throttle = throttle or Throttle(1.0, clock, sleep)
        who = f"/u/{username}" if username else "poe2-groupplay"
        self._ua = f"linux:poe2-groupplay:{__version__} (by {who})"
        self._token: str | None = None
        self._token_expires = 0.0
        self._resume_at = 0.0  # rate-limit window: do not send before this time
        self._backoff_until = 0.0
        self._backoff_error: RedditApiError | None = None
        self._disabled = False  # credentials rejected: never try again (life of this object)

    # ------------------------------------------------------------------- public

    def search(
        self, sub: str, query: str, *, sort: str = "new", t: str = "month", limit: int = 50
    ) -> list[SearchResult]:
        if not _SAFE_SUB.fullmatch(sub):
            raise ValueError(f"invalid subreddit {sub!r}")
        params = {
            "q": query,
            "restrict_sr": "1",
            "sort": sort,
            "t": t,
            "limit": str(max(1, min(limit, 100))),
            "raw_json": "1",
        }
        body = self._get_json(f"/r/{sub}/search", params)
        try:
            children = body["data"]["children"]
        except (KeyError, TypeError) as exc:
            raise RedditApiError("unparseable search response") from exc
        out: list[SearchResult] = []
        for child in children if isinstance(children, list) else []:
            d = child.get("data") if isinstance(child, dict) else None
            if not isinstance(d, dict):
                continue
            post_id = str(d.get("id") or "")
            post_sub = str(d.get("subreddit") or sub)
            if not _SAFE_ID.fullmatch(post_id) or not _SAFE_SUB.fullmatch(post_sub):
                continue
            out.append(
                SearchResult(
                    url=f"https://www.reddit.com/r/{post_sub}/comments/{post_id}/",
                    title=str(d.get("title") or "").strip(),
                    snippet=str(d.get("selftext") or "").strip()[:SNIPPET_CHARS],
                    published_at=_iso_utc(d.get("created_utc")),
                    kind="reddit",
                    engine="reddit-api",
                    extra={
                        "subreddit": post_sub,
                        "score": d.get("score"),
                        "num_comments": d.get("num_comments"),
                        "author": d.get("author"),
                    },
                )
            )
            if len(out) >= limit:
                break
        return out

    def thread(self, url: str) -> FetchedDoc:
        m = _THREAD_URL.fullmatch(url)
        if m is None:
            raise ValueError(f"not a canonical reddit thread URL: {url!r}")
        sub, post_id = m.groups()
        params = {"sort": "top", "limit": "50", "depth": "2", "raw_json": "1"}
        listing = self._get_json(f"/r/{sub}/comments/{post_id}", params)
        try:
            post = listing[0]["data"]["children"][0]["data"]
            children = listing[1]["data"]["children"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RedditApiError("unparseable thread response") from exc
        comments: list[tuple[int, str, str]] = []
        _collect_comments(children, comments)
        comments.sort(key=lambda c: c[0], reverse=True)
        title = str(post.get("title") or "")
        selftext = str(post.get("selftext") or "").strip()[:MAX_REDDIT_SELFTEXT_CHARS]
        parts = [f"# {title}", selftext]
        if comments:
            parts.append("## Top comments")
            for score, author, body in comments[:MAX_REDDIT_COMMENTS]:
                parts.append(f"[comment by u/{author}, {score} points] {body}")
        text = "\n\n".join(p for p in parts if p)[:MAX_BYTES]
        return FetchedDoc(
            url=url,
            final_url=url,
            kind="reddit",
            title=title,
            author=post.get("author"),
            published_at=_iso_utc(post.get("created_utc")),
            text=text,
            status="ok",
            content_hash=content_hash(text),
        )

    # ------------------------------------------------------------------ plumbing

    def _get_token(self) -> str:
        self._check_enabled()
        if self._token is not None and self._clock() < self._token_expires - TOKEN_MARGIN:
            return self._token
        self._throttle.wait("www.reddit.com")
        with self._client.stream(
            "POST",
            TOKEN_URL,
            auth=(self._id, self._secret),
            data={"grant_type": "client_credentials"},
            headers={"User-Agent": self._ua},
            timeout=self._timeout,
        ) as resp:
            status = resp.status_code
            raw, _ = read_capped(resp, MAX_TOKEN_BYTES)
        if status in (401, 403):
            self._disabled = True
            logger.warning("Reddit API credentials rejected; disabled for this run")
            raise RedditApiError(f"Reddit API token request: HTTP {status}", status)
        self._raise_for_status(status, "token request", resp.headers)
        try:
            data = json.loads(raw)
            token = data["access_token"]
            expires_in = float(data.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError) as exc:
            # data may hold an error description, never print the body (could echo secrets)
            raise RedditApiError("unparseable token response") from exc
        if not isinstance(token, str) or not token:
            raise RedditApiError("token response had no access_token")
        self._token = token
        self._token_expires = self._clock() + expires_in
        return token

    def _pace(self) -> None:
        """Honour a pending rate-limit window, then the minimum interval between calls."""
        wait = self._resume_at - self._clock()
        if wait > 0:
            logger.info("Reddit API rate limit reached; waiting %.0fs for the window reset", wait)
            self._sleep(min(wait, MAX_WAIT))
        self._throttle.wait("oauth.reddit.com")

    def _note_rate_limit(self, headers: httpx.Headers) -> None:
        remaining = _float(headers.get("x-ratelimit-remaining"))
        reset = _float(headers.get("x-ratelimit-reset"))
        if remaining is not None and remaining < 2 and reset is not None:
            self._resume_at = self._clock() + max(0.0, reset)

    def _raise_for_status(self, status: int, what: str, headers: httpx.Headers) -> None:
        if status == 200:
            return
        err: RedditApiError
        if status == 429:
            err = RedditRateLimited(f"Reddit API {what}: HTTP 429", 429)
        elif status >= 500:
            err = RedditServerError(f"Reddit API {what}: HTTP {status}", status)
        else:
            raise RedditApiError(f"Reddit API {what}: HTTP {status}", status)
        reset = _float(headers.get("x-ratelimit-reset"))
        self._backoff_until = self._clock() + (reset if reset and reset > 0 else BACKOFF_SECONDS)
        self._backoff_error = err
        raise err

    def _check_enabled(self) -> None:
        if self._disabled:
            raise RedditApiError("Reddit API disabled: credentials rejected")

    def _get_json(self, path: str, params: dict[str, str]) -> Any:
        self._check_enabled()
        if self._backoff_error is not None and self._clock() < self._backoff_until:
            raise type(self._backoff_error)(str(self._backoff_error), self._backoff_error.status)
        for attempt in (0, 1):
            token = self._get_token()
            self._pace()
            with self._client.stream(
                "GET",
                f"{API_BASE}{path}",
                params=params,
                headers={"Authorization": f"bearer {token}", "User-Agent": self._ua},
                timeout=self._timeout,
            ) as resp:
                status = resp.status_code
                raw, too_big = read_capped(resp, MAX_API_BYTES) if status == 200 else (b"", False)
            self._note_rate_limit(resp.headers)
            if status == 401 and attempt == 0:
                logger.info("Reddit API answered 401; refreshing the token once")
                self._token = None
                continue
            self._raise_for_status(status, f"GET {path}", resp.headers)
            if too_big:
                raise RedditApiError("response too large")
            try:
                return json.loads(raw)
            except ValueError as exc:
                raise RedditApiError("unparseable JSON response") from exc
        raise RedditApiError("unreachable")  # pragma: no cover


def _collect_comments(children: list[Any], out: list[tuple[int, str, str]]) -> None:
    for child in children:
        if not isinstance(child, dict) or child.get("kind") != "t1":
            continue
        d = child.get("data", {})
        body = str(d.get("body") or "").strip()[:MAX_REDDIT_COMMENT_CHARS]
        if body and body not in ("[deleted]", "[removed]"):
            try:
                score = int(d.get("score") or 0)
            except (TypeError, ValueError):
                score = 0
            out.append((score, str(d.get("author") or "[unknown]"), body))
        replies = d.get("replies")
        if isinstance(replies, dict):
            _collect_comments(replies.get("data", {}).get("children", []), out)
