from __future__ import annotations

import logging
import time
from collections.abc import Callable
from urllib import robotparser
from urllib.parse import urljoin, urlsplit

import httpx

from poe2gp import __version__
from poe2gp.research.netguard import is_public_url

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL = 2.0


def user_agent(contact: str = "") -> str:
    suffix = f" (+{contact})" if contact else ""
    return f"poe2-groupplay/{__version__}{suffix}"


class Throttle:
    """Per-key minimum interval between requests (clock/sleep injectable for tests)."""

    def __init__(
        self,
        min_interval: float = DEFAULT_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.min_interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._last: dict[str, float] = {}

    def wait(self, key: str) -> None:
        last = self._last.get(key)
        if last is not None:
            remaining = self.min_interval - (self._clock() - last)
            if remaining > 0:
                logger.debug("Throttling %s for %.2fs", key, remaining)
                self._sleep(remaining)
        self._last[key] = self._clock()


class HostBlocks:
    """Hosts that blocked us, shared by every component talking to the same sites."""

    def __init__(self, limit: int = 2) -> None:
        self.limit = limit
        self._counts: dict[str, int] = {}

    def add(self, host: str) -> None:
        self._counts[host] = self._counts.get(host, 0) + 1

    def is_blocked(self, host: str) -> bool:
        return self._counts.get(host, 0) >= self.limit


MAX_ROBOTS_BYTES = 512 * 1024
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def read_capped(resp: httpx.Response, limit: int) -> tuple[bytes, bool]:
    """Read at most `limit` bytes of a streaming response; (data, truncated)."""
    buf = bytearray()
    for chunk in resp.iter_bytes():
        buf.extend(chunk)
        if len(buf) > limit:
            del buf[limit:]
            return bytes(buf), True
    return bytes(buf), False


class RobotsGuard:
    """robots.txt policy (RFC 9309): one fetch per origin, cached, shared between components.

    4xx (no robots.txt) allows; 5xx / unreachable / redirect to a non-public host disallows.
    """

    def __init__(
        self,
        client: httpx.Client,
        ua: str,
        throttle: Throttle,
        *,
        timeout: float = 15.0,
    ) -> None:
        self._client = client
        self._ua = ua
        self._throttle = throttle
        self._timeout = timeout
        self._cache: dict[str, robotparser.RobotFileParser | bool] = {}

    def allowed(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
            origin = f"{parts.scheme}://{parts.netloc}"
        except ValueError:
            return False
        if origin not in self._cache:
            self._cache[origin] = self._load(origin)
        rules = self._cache[origin]
        if isinstance(rules, bool):
            return rules
        return rules.can_fetch(self._ua, url)

    def _load(self, origin: str) -> robotparser.RobotFileParser | bool:
        url = f"{origin}/robots.txt"
        try:
            for _ in range(MAX_REDIRECTS + 1):
                if not is_public_url(url):
                    logger.info(
                        "robots.txt of %s redirects to a non-public URL; disallowing", origin
                    )
                    return False
                self._throttle.wait(urlsplit(url).netloc)
                with self._client.stream(
                    "GET",
                    url,
                    headers={"User-Agent": self._ua},
                    timeout=self._timeout,
                    follow_redirects=False,
                ) as resp:
                    if resp.status_code in _REDIRECT_STATUSES and resp.headers.get("location"):
                        url = urljoin(url, resp.headers["location"])
                        continue
                    status = resp.status_code
                    data, _ = read_capped(resp, MAX_ROBOTS_BYTES) if status == 200 else (b"", False)
                break
            else:
                return False
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("robots.txt unreachable for %s (%s); disallowing", origin, exc)
            return False
        if status == 200:
            parser = robotparser.RobotFileParser()
            parser.parse(data.decode("utf-8", errors="replace").splitlines())
            return parser
        if 400 <= status < 500 and status != 429:
            return True  # no robots.txt: everything allowed
        logger.info("robots.txt of %s answered HTTP %d; disallowing", origin, status)
        return False
