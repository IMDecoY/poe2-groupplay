"""Trade stat-id map: `/api/trade2/data/stats` cached 24 h; line text -> stat id."""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import httpx

from poe2gp.leagues import TIMEOUT, USER_AGENT
from poe2gp.trade_api import LIMITER, TradeError, retry_after_s

logger = logging.getLogger(__name__)

STATS_URL = "https://www.pathofexile.com/api/trade2/data/stats"
CACHE_NAME = "trade_stats.json"
TTL_S = 24 * 3600.0
STATS_POLICY = "stats"
# floor between two real downloads even when the server sends no rate-limit headers
MIN_FETCH_GAP_S = 0.1
_last_fetch = 0.0

# ranges ("70-80", "1.5 - 2.5") first, then single ints/decimals -> "#"
_RANGE_RE = re.compile(r"\d+(?:\.\d+)?\s*[-–]\s*\d+(?:\.\d+)?")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def _normalise(text: str) -> str:
    """Strip a leading "+"/"-" (the sign is the caller's business), replace
    numbers/ranges with "#"; case is preserved."""
    stripped = text.strip()
    if stripped[:1] in ("+", "-"):
        stripped = stripped[1:]
    return _NUM_RE.sub("#", _RANGE_RE.sub("#", stripped))


class StatIndex:
    """group -> normalised entry text -> matching stat ids (duplicates kept)."""

    def __init__(self, groups: list[Any]) -> None:
        self._ids: dict[str, dict[str, list[str]]] = {}
        for group in groups:
            if not isinstance(group, dict):
                continue
            group_id = str(group.get("id") or "")
            entries: dict[str, list[str]] = {}
            for entry in group.get("entries") or []:
                if not isinstance(entry, dict):
                    continue
                text = _normalise(str(entry.get("text") or ""))
                stat_id = str(entry.get("id") or "")
                if text and stat_id:
                    entries.setdefault(text, []).append(stat_id)
            self._ids[group_id] = entries

    def stat_id_for(self, line_text: str, group: str = "explicit") -> str | None:
        """The stat id whose entry text matches ``line_text``; None if zero or 2+."""
        matches = self._ids.get(group, {}).get(_normalise(line_text), [])
        if len(matches) == 1:
            return matches[0]
        return None


def load_stats(
    path_or_client: Path | httpx.Client,
    *,
    data_dir: Path | None = None,
    ttl_s: float = TTL_S,
    now: float | None = None,
) -> StatIndex:
    """Load the stats map (and make it the module default): a Path is read as-is;
    a client fetches it (through the "stats" rate-limit policy) and caches it in
    the config data dir for 24 h."""
    if isinstance(path_or_client, Path):
        groups = _groups(json.loads(path_or_client.read_text(encoding="utf-8")))
    else:
        groups = _fetch_cached(path_or_client, data_dir=data_dir, ttl_s=ttl_s, now=now)
    index = StatIndex(groups)
    _set_index(index)
    return index


def _groups(data: Any) -> list[Any]:
    """Validate the stats payload shape before it is cached or indexed."""
    if not isinstance(data, dict) or not isinstance(data.get("result"), list):
        raise TradeError("trade stats response has no 'result' list")
    return data["result"]


def _fetch_cached(
    client: httpx.Client, *, data_dir: Path | None, ttl_s: float, now: float | None
) -> list[Any]:
    from poe2gp.config import load_settings

    directory = data_dir if data_dir is not None else load_settings().data_dir
    cache = directory / CACHE_NAME
    clock = time.time if now is None else (lambda: now)
    if cache.is_file() and clock() - cache.stat().st_mtime < ttl_s:
        logger.debug("trade stats cache hit: %s", cache)
        return _groups(json.loads(cache.read_text(encoding="utf-8")))
    data = _throttled_get(client)
    groups = _groups(data)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(data), encoding="utf-8")
    logger.info("fetched and cached trade stats -> %s", cache)
    return groups


def _throttled_get(client: httpx.Client) -> Any:
    """GET the stats through the shared limiter ("stats" policy) with a 0.1 s floor. The
    response's rate-limit state (and a 429's Retry-After) is recorded BEFORE any error is
    raised, so a refusal makes the next request wait."""
    global _last_fetch
    with LIMITER.policy_lock(STATS_POLICY):
        wait = LIMITER.wait_time(STATS_POLICY)
        gap = MIN_FETCH_GAP_S - (time.monotonic() - _last_fetch)
        wait = max(wait, gap)
        if wait > 0:
            time.sleep(wait)
        LIMITER.record_hit(STATS_POLICY)
        try:
            resp = client.get(STATS_URL, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
        except httpx.HTTPError as exc:
            raise TradeError(f"stats download failed: {exc}") from exc
        finally:
            _last_fetch = time.monotonic()
        LIMITER.update(STATS_POLICY, resp.headers)
        if resp.status_code == 429:
            LIMITER.penalize(STATS_POLICY, retry_after_s(resp))
        try:
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise TradeError(f"stats download failed: {exc}") from exc
        return _json(resp)


def _json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError as exc:
        raise TradeError(f"invalid JSON from {STATS_URL}: {exc}") from exc


def stat_id_for(line_text: str, group: str = "explicit") -> str | None:
    """Convenience for the module-level index last loaded by :func:`load_stats`."""
    if _INDEX is None:
        raise RuntimeError("trade stats not loaded; call load_stats first")
    return _INDEX.stat_id_for(line_text, group)


_INDEX: StatIndex | None = None


def _set_index(index: StatIndex | None) -> None:
    global _INDEX
    _INDEX = index
