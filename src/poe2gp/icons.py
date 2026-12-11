"""Server-side cache for poe2db item icons (T33).

The browser never talks to the CDN: ``GET /icons/<path>`` (``web/icons_routes.py``) serves files
from ``<data_dir>/icons/<sha256(path)>.webp``, fetched once from
``https://cdn.poe2db.tw/image/<path>``. Only paths that the catalog knows (exact match) are
allowed, so the proxy cannot be used to fetch anything else. Failed fetches leave a small
``.miss`` marker for an hour, so a broken icon is not retried on every page view.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from poe2gp.research.catalog import ICON_BASE, load_catalog

logger = logging.getLogger(__name__)

MAX_ICON_BYTES = 512 * 1024
FETCH_TIMEOUT = 10.0
FETCH_DEADLINE = 15.0  # overall seconds one upstream download may take
SLOT_WAIT = 2.0  # seconds a request waits for one of the upstream fetch slots
BREAKER_FAILURES = 5  # consecutive upstream failures that open the circuit breaker
BREAKER_PAUSE = 60.0  # seconds upstream fetching is skipped once it is open
NEGATIVE_TTL = 3600.0  # seconds a failed icon is not retried
MAX_CONCURRENT_FETCHES = 4
_PATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./%-]{0,250}\.webp$")
_LOCK_STRIPES = 64


@dataclass(frozen=True)
class Upstream:
    """What a fetch returned: status, content-type header and the (already size-capped) body."""

    status: int
    content_type: str
    body: bytes


Fetcher = Callable[[str], Upstream]  # url -> Upstream; raises on transport errors / oversize

_fetch_slots = threading.BoundedSemaphore(MAX_CONCURRENT_FETCHES)
_stripes = [threading.Lock() for _ in range(_LOCK_STRIPES)]


class IconTooLarge(Exception):
    """The upstream body exceeded MAX_ICON_BYTES."""


class IconTimeout(Exception):
    """The upstream download took longer than FETCH_DEADLINE."""


class _Busy(Exception):
    """No upstream fetch slot / lock became free in time, or the breaker is open: not cached."""


def known_icon_paths() -> frozenset[str]:
    """Icon paths of the bundled catalog (monkeypatched in tests)."""
    return load_catalog().icon_paths()


def canonical(path: str) -> str:
    """URL-encoded form of a decoded request path, the form catalog paths are stored in
    ("The Auspex.webp" -> "The%20Auspex.webp")."""
    return quote(path, safe="/")


def is_allowed(path: str, known: frozenset[str]) -> bool:
    """Exact catalog match only (on the canonical, URL-encoded path); traversal, absolute paths
    and odd characters never pass."""
    if not _PATH_RE.match(path) or ".." in path.split("/") or "//" in path:
        return False
    return path in known


def cache_name(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8")).hexdigest()


def default_fetcher(user_agent: str) -> Fetcher:
    """Real fetcher: 10 s timeout, no redirects, body streamed and capped at MAX_ICON_BYTES."""

    def fetch(url: str) -> Upstream:
        deadline = time.monotonic() + FETCH_DEADLINE
        with (
            httpx.Client(
                headers={"User-Agent": user_agent}, timeout=FETCH_TIMEOUT, follow_redirects=False
            ) as client,
            client.stream("GET", url) as resp,
        ):
            body = bytearray()
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > MAX_ICON_BYTES:
                    raise IconTooLarge(url)
                if time.monotonic() > deadline:
                    raise IconTimeout(url)
            return Upstream(resp.status_code, resp.headers.get("content-type", ""), bytes(body))

    return fetch


def _looks_like_webp(body: bytes) -> bool:
    return len(body) > 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP"


class IconCache:
    """File cache + fetch-on-miss. ``get`` returns the cached file or None (-> 404)."""

    def __init__(
        self,
        directory: Path,
        fetch: Fetcher,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.directory = directory
        self._fetch = fetch
        self._clock = clock
        self._failures = 0  # consecutive upstream failures (circuit breaker)
        self._open_until = 0.0
        self._breaker_lock = threading.Lock()

    def _file(self, path: str) -> Path:
        return self.directory / (cache_name(path) + ".webp")

    def _miss(self, path: str) -> Path:
        return self.directory / (cache_name(path) + ".miss")

    def _recently_failed(self, path: str) -> bool:
        try:
            age = self._clock() - self._miss(path).stat().st_mtime
        except OSError:
            return False
        return age < NEGATIVE_TTL

    def get(self, path: str) -> Path | None:
        """The cached icon file for an (already validated) path, fetching it on first use."""
        target = self._file(path)
        if target.is_file():
            return target
        if self._recently_failed(path):
            return None
        if self._breaker_open():
            return None  # upstream is failing: no fetch, no negative marker
        stripe = _stripes[int(cache_name(path)[:8], 16) % _LOCK_STRIPES]
        if not stripe.acquire(timeout=FETCH_DEADLINE + SLOT_WAIT):
            return None
        try:  # two requests for the same missing icon fetch it once
            if target.is_file():
                return target
            if self._recently_failed(path):
                return None
            try:
                body = self._download(path)
            except _Busy:
                return None
            if body is None:
                self._mark_failed(path)
                return None
            self._store(target, body)
            return target
        finally:
            stripe.release()

    def _breaker_open(self) -> bool:
        with self._breaker_lock:
            return self._clock() < self._open_until

    def _upstream_result(self, ok: bool) -> None:
        with self._breaker_lock:
            if ok:
                self._failures = 0
                return
            self._failures += 1
            if self._failures >= BREAKER_FAILURES:
                self._open_until = self._clock() + BREAKER_PAUSE
                self._failures = 0
                logger.warning("icons: upstream failing, not fetching for %d s", BREAKER_PAUSE)

    def _download(self, path: str) -> bytes | None:
        url = ICON_BASE + path
        if not _fetch_slots.acquire(timeout=SLOT_WAIT):
            raise _Busy
        try:
            resp = self._fetch(url)
        except IconTooLarge:
            logger.warning("icon %s rejected: larger than %d bytes", path, MAX_ICON_BYTES)
            return None
        except Exception as exc:  # network errors / timeouts must not break a page view
            logger.warning("icon %s fetch failed: %s", path, exc)
            self._upstream_result(False)
            return None
        finally:
            _fetch_slots.release()
        # a 404 is a missing icon, not an unhealthy upstream
        self._upstream_result(resp.status in (200, 404))
        if resp.status != 200:
            logger.warning("icon %s returned HTTP %d", path, resp.status)
            return None
        if not resp.content_type.lower().startswith("image/"):
            logger.warning("icon %s rejected: content-type %r", path, resp.content_type)
            return None
        if len(resp.body) > MAX_ICON_BYTES or not _looks_like_webp(resp.body):
            logger.warning("icon %s rejected: not a webp or too large", path)
            return None
        return resp.body

    def _store(self, target: Path, body: bytes) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self.directory, prefix=".tmp-", suffix=".part")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
            os.replace(tmp_name, target)  # atomic: readers never see a half-written icon
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        self._miss_cleanup(target)

    def _miss_cleanup(self, target: Path) -> None:
        target.with_suffix(".miss").unlink(missing_ok=True)

    def _mark_failed(self, path: str) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._miss(path).write_bytes(b"")  # mtime is the timestamp
        except OSError as exc:
            logger.warning("could not write icon negative-cache marker: %s", exc)


def icon_url(path: str | None) -> str | None:
    """Local URL of an icon path, or None."""
    return f"/icons/{path}" if path else None


def make_cache(settings: Any, fetch: Fetcher | None = None) -> IconCache:
    """Cache under ``<data_dir>/icons`` with the real fetcher unless one is injected."""
    from poe2gp.research._http import user_agent

    return IconCache(
        Path(settings.data_dir) / "icons",
        fetch or default_fetcher(user_agent(getattr(settings, "contact", "") or "")),
    )
