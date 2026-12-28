"""pathofexile.com trade2 client: rate limiting, search/fetch, and a price cache."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from poe2gp import links, prices
from poe2gp.leagues import TIMEOUT, USER_AGENT

logger = logging.getLogger(__name__)

BASE_URL = "https://www.pathofexile.com"
SEARCH_PATH = "/api/trade2/search/poe2/"
FETCH_PATH = "/api/trade2/fetch/"
FETCH_BATCH = 10
DEFAULT_TTL_S = 3600.0

# trade currency ids mapped to the price_cache keys; anything else is looked up as-is.
_CURRENCY_IDS = {"chaos": "chaos", "exalted": "exalted", "divine": "divine"}
_BUYOUT_TYPES = ("~b/o", "~price")
_BUYOUT_METHODS = frozenset({"psapi"})
_RETRY_AFTER_MAX_S = 600.0

_RULE_RE = re.compile(r"^\d+:\d+:\d+$")


class TradeError(Exception):
    """Any non-429 HTTP failure from the trade API."""


class TradeQueryRejected(TradeError):
    """HTTP 400: GGG refused this one query (e.g. "Query is too complex"); others still work."""


class TradeRateLimited(TradeError):
    """Two consecutive 429s despite honouring Retry-After."""


class TradeBudgetExceeded(TradeError):
    """More searches/fetches than the per-run budget allows."""


@dataclass(frozen=True)
class SearchResult:
    id: str
    result: list[str]
    total: int


@dataclass(frozen=True)
class PriceQuote:
    """Cheapest instant-buyout price; ``div`` is None for a cached "no buyout listing" row."""

    div: float | None
    amount: float
    currency: str
    listings_total: int
    fetched_at: str
    trade_url: str


def _parse_rules(value: str | None) -> list[tuple[int, int, int]]:
    """Parse "hits:period:penalty,..." into tuples; malformed entries are skipped."""
    if not value:
        return []
    out: list[tuple[int, int, int]] = []
    for part in value.split(","):
        part = part.strip()
        if not _RULE_RE.match(part):
            logger.debug("skipping malformed rate-limit rule %r", part)
            continue
        hits, period, penalty = (int(x) for x in part.split(":"))
        out.append((hits, period, penalty))
    return out


class RateLimiter:
    """Per-policy rate limiter over the trade API's ``x-rate-limit-ip*`` headers.

    Threads share one limiter. Requests of one policy are SERIALISED by a per-policy lock
    (:meth:`policy_lock`) that the caller holds from the wait through the send and the
    :meth:`update` with the response headers, so every request is judged on the latest server
    state and queued threads cannot fire together. The wait keeps one hit of headroom: when
    the window is too full it lasts until the oldest counted hit leaves (known exactly for our
    own hits), or the rule's whole period when only the server's state header knows the hits
    (other processes). A state row with ``penalty > 0`` means the server is penalising us:
    wait out the penalty. :meth:`reserve` (wait + local hit in one step) remains for callers
    that do not hold the lock across the request.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._policy_locks: dict[str, threading.Lock] = {}
        self._rules: dict[str, list[tuple[int, int, int]]] = {}
        self._state: dict[str, list[tuple[int, int, int]]] = {}
        self._penalty_until: dict[str, float] = {}
        # per-policy timestamps of locally reserved (possibly in-flight) hits
        self._hits: dict[str, list[float]] = {}

    def update(self, policy: str, headers: Mapping[str, str]) -> None:
        """Reconcile with a response's headers: store rules/state, prune stale hits."""
        rules = _parse_rules(headers.get("x-rate-limit-ip"))
        state = _parse_rules(headers.get("x-rate-limit-ip-state"))
        with self._lock:
            now = self._clock()
            if rules:
                self._rules[policy] = rules
            if state:
                self._state[policy] = state
                penalty = max(p for _hits, _period, p in state)
                self._penalty_until[policy] = now + penalty
            # the server counts every request it has seen; drop local hits older
            # than the longest window so they cannot double-count forever.
            horizon = max(
                (period for _limit, period, _p in self._rules.get(policy, [])), default=0.0
            )
            if horizon:
                self._hits[policy] = [t for t in self._hits.get(policy, []) if now - t < horizon]

    def policy_lock(self, policy: str) -> threading.Lock:
        """The lock that serialises the requests of ``policy`` (hold it across wait + send +
        update)."""
        with self._lock:
            return self._policy_locks.setdefault(policy, threading.Lock())

    def record_hit(self, policy: str) -> None:
        """Count a request that is being sent now."""
        with self._lock:
            self._hits.setdefault(policy, []).append(self._clock())

    def penalize(self, policy: str, seconds: float) -> None:
        """Everybody waits ``seconds`` (a 429's Retry-After) before the next request."""
        with self._lock:
            until = self._clock() + max(0.0, seconds)
            self._penalty_until[policy] = max(self._penalty_until.get(policy, 0.0), until)

    def wait_time(self, policy: str) -> float:
        """Seconds to wait before the next ``policy`` request keeps >= 1 hit headroom."""
        with self._lock:
            return self._compute_wait(policy)

    def reserve(self, policy: str) -> float:
        """Like :meth:`wait_time` but also records this request as a local hit."""
        with self._lock:
            wait = self._compute_wait(policy)
            self._hits.setdefault(policy, []).append(self._clock() + wait)
            return wait

    def _compute_wait(self, policy: str) -> float:
        """Caller holds the lock. The server's and our local hit counts, the larger wins."""
        now = self._clock()
        penalty_left = max(0.0, self._penalty_until.get(policy, 0.0) - now)
        wait = 0.0
        rules = self._rules.get(policy, [])
        state = self._state.get(policy, [])
        local = self._hits.get(policy, [])
        for index, (limit, period, _penalty) in enumerate(rules):
            server_hits = state[index][0] if index < len(state) else 0
            window = state[index][1] if index < len(state) and state[index][1] else period
            counted = sorted(t for t in local if now - t < window)
            hits = max(server_hits, len(counted))
            # the next request spends one hit; headroom must stay >= 1, so
            # hits >= limit - 1 means hits have to leave the window first.
            if limit - hits >= 2:
                continue
            excess = hits - (limit - 2)  # hits that must leave before we may send
            if server_hits <= len(counted) and excess <= len(counted):
                # all counted hits are ours: wait until the `excess`-th oldest one leaves
                wait = max(wait, counted[excess - 1] + window - now)
            else:
                wait = max(wait, float(window))  # hits we cannot date: the whole period
        return max(penalty_left, wait, 0.0)


LIMITER = RateLimiter()


class TradeClient:
    """Trade2 client with budget counters, 429 retry and per-policy rate limiting."""

    def __init__(
        self,
        client: httpx.Client,
        limiter: RateLimiter = LIMITER,
        sleep: Callable[[float], None] = time.sleep,
        max_wait_s: float | None = None,
    ) -> None:
        self._client = client
        self._limiter = limiter
        self._sleep = sleep
        self.searches = 0
        self.fetches = 0
        self.max_searches = 20
        self.max_fetches = 40
        # None = sleep as long as needed; otherwise waits above this raise.
        self.max_wait_s = max_wait_s

    def search(self, league: str, query: dict) -> SearchResult:
        """POST a search; status is forced to "securable" (instant buyout only)."""
        body = dict(query)
        inner = dict(body.get("query") or {})
        inner["status"] = {"option": "securable"}
        body["query"] = inner
        self._spend("search")
        resp = self._request("search", "POST", f"{BASE_URL}{SEARCH_PATH}{quote(league)}", json=body)
        data = _json(resp)
        if not isinstance(data, dict):
            raise TradeError(f"search response is not an object: {type(data).__name__}")
        result = data.get("result")
        if not isinstance(result, list) or not all(isinstance(item, str) for item in result):
            raise TradeError("search response 'result' is not a list of strings")
        if not isinstance(data.get("id"), str):
            raise TradeError("search response 'id' is not a string")
        try:
            total = int(data["total"])
        except (KeyError, TypeError, ValueError) as exc:
            raise TradeError(f"search response 'total' is not a number: {exc}") from exc
        return SearchResult(id=data["id"], result=list(result), total=total)

    def fetch(self, ids: list[str], query_id: str) -> list[dict]:
        """GET the first <= 10 listings for ``ids``; returns the result list."""
        if not ids:
            return []
        batch = ",".join(ids[:FETCH_BATCH])
        self._spend("fetch")
        resp = self._request(
            "fetch", "GET", f"{BASE_URL}{FETCH_PATH}{batch}", params={"query": query_id}
        )
        data = _json(resp)
        result = data.get("result") if isinstance(data, dict) else None
        if not isinstance(result, list):
            raise TradeError("fetch response 'result' is not a list")
        return list(result)

    def _spend(self, kind: str) -> None:
        if kind == "search":
            if self.searches >= self.max_searches:
                raise TradeBudgetExceeded(f"search budget {self.max_searches} exceeded")
            self.searches += 1
        else:
            if self.fetches >= self.max_fetches:
                raise TradeBudgetExceeded(f"fetch budget {self.max_fetches} exceeded")
            self.fetches += 1

    def _request(self, policy: str, method: str, url: str, **kwargs: Any) -> httpx.Response:
        resp = self._send(policy, method, url, **kwargs)
        if resp.status_code == 429:
            retry_after = retry_after_s(resp)
            self._guard_wait(policy, retry_after)
            with self._limiter.policy_lock(policy):
                self._sleep(retry_after)
            resp = self._send(policy, method, url, **kwargs)
            if resp.status_code == 429:
                raise TradeRateLimited(f"{method} {url}: rate limited twice")
        if resp.status_code >= 400:
            detail = _error_detail(resp)
            suffix = f" ({detail})" if detail else ""
            error = TradeQueryRejected if resp.status_code == 400 else TradeError
            raise error(f"{method} {url}: HTTP {resp.status_code}{suffix}")
        return resp

    def _guard_wait(self, policy: str, wait: float) -> None:
        if self.max_wait_s is not None and wait > self.max_wait_s:
            raise TradeRateLimited(
                f"{policy} wait {wait:g}s exceeds max_wait_s {self.max_wait_s:g}s"
            )

    def _send(self, policy: str, method: str, url: str, **kwargs: Any) -> httpx.Response:
        # one request per policy at a time: wait, send and the state update happen under the
        # lock, so the next one sees this response's state (and a too-long wait releases it)
        with self._limiter.policy_lock(policy):
            wait = self._limiter.wait_time(policy)
            self._guard_wait(policy, wait)
            if wait > 0:
                self._sleep(wait)
            self._limiter.record_hit(policy)
            try:
                resp = self._client.request(
                    method,
                    url,
                    headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                    timeout=TIMEOUT,
                    **kwargs,
                )
            except httpx.HTTPError as exc:
                raise TradeError(f"{method} {url}: {exc}") from exc
            self._limiter.update(policy, resp.headers)
            if resp.status_code == 429:
                # still under the policy lock: a 429 without a state header must stop the
                # other threads too
                self._limiter.penalize(policy, retry_after_s(resp))
            return resp


def _json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError as exc:
        raise TradeError(f"invalid JSON from {resp.request.url}: {exc}") from exc


def _error_detail(resp: httpx.Response) -> str:
    """GGG's error message from a 4xx/5xx body ({"error": {"message": ...}}), max 200 chars."""
    try:
        data = resp.json()
    except ValueError:
        return ""
    error = data.get("error") if isinstance(data, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return str(message)[:200] if message else ""


def retry_after_s(resp: httpx.Response) -> float:
    """Retry-After seconds clamped to [1, 600]; non-finite/negative/unparseable -> 1."""
    try:
        value = float(resp.headers.get("Retry-After", 1.0))
    except ValueError:
        value = 1.0
    if not math.isfinite(value) or value < 0:
        value = 1.0
    return min(max(value, 1.0), _RETRY_AFTER_MAX_S)


def _iso(now: datetime) -> str:
    # microseconds keep TTL comparisons deterministic (a same-second row is already "old")
    return now.isoformat()


def _query_hash(league_id: int, query: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        {"league_id": league_id, "query": query}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def listing_divine(
    conn: sqlite3.Connection, league_id: int, listing: Mapping[str, Any]
) -> tuple[float, float, str] | None:
    """(div, amount, currency) for an instant-buyout listing in a known currency.

    In-person listings (method not psapi and no gold ``fee`` field) never count.
    """
    if listing.get("method") not in _BUYOUT_METHODS and "fee" not in listing:
        return None
    price = listing.get("price")
    if not isinstance(price, Mapping):
        return None
    if price.get("type") not in _BUYOUT_TYPES:
        return None
    amount = price.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, int | float):
        return None
    amount = float(amount)
    if not math.isfinite(amount) or amount <= 0:
        return None
    currency = str(price.get("currency") or "")
    if not currency:
        return None
    key = _CURRENCY_IDS.get(currency, currency)
    unit = prices.price_of(conn, league_id, key)
    if unit is None:
        return None
    return amount * unit, amount, currency


def _best_listing(
    conn: sqlite3.Connection, league_id: int, listings: list[Mapping[str, Any]]
) -> tuple[float, float, str] | None:
    best: tuple[float, float, str] | None = None
    for item in listings:
        entry = item.get("listing") if isinstance(item, Mapping) else None
        if not isinstance(entry, Mapping):
            continue
        found = listing_divine(conn, league_id, entry)
        if found is not None and (best is None or found[0] < best[0]):
            best = found
    return best


def _link_kwargs(query: Mapping[str, Any]) -> dict[str, Any] | None:
    """Rebuild links.trade_query kwargs from a raw trade query, or None if it doesn't fit."""
    inner = query.get("query")
    if not isinstance(inner, Mapping):
        return None
    if inner.get("filters"):
        return None  # e.g. the level cap: a rebuilt link would show more than was searched
    kwargs: dict[str, Any] = {}
    for src, dst in (("name", "name"), ("type", "type_"), ("term", "term")):
        if src in inner:
            kwargs[dst] = inner[src]
    filters: list[tuple[str, float | None, float | None]] = []
    for group in inner.get("stats") or []:
        if not isinstance(group, Mapping) or group.get("type") != "and":
            return None
        for filt in group.get("filters") or []:
            if not isinstance(filt, Mapping):
                return None
            value = filt.get("value")
            if not isinstance(value, Mapping) or set(value) - {"min", "max"}:
                return None
            filters.append((str(filt["id"]), value.get("min"), value.get("max")))
    if filters:
        kwargs["stats"] = filters
    return kwargs


def _trade_url(league_name: str, search_id: str, query: Mapping[str, Any]) -> str:
    kwargs = _link_kwargs(query)
    if kwargs is not None:
        return links.trade_url(league_name, **kwargs)
    return f"{links.TRADE_BASE}{quote(league_name, safe='')}/{search_id}"


def search_url(league_name: str, search_id: str, query: Mapping[str, Any]) -> str:
    """Link to a search on the trade site (a rebuilt query link when it fits, else the id)."""
    return _trade_url(league_name, search_id, query)


def _read_cache(
    conn: sqlite3.Connection, query_hash: str, league_id: int, ttl_s: float, now: datetime
) -> PriceQuote | None:
    row = conn.execute(
        "SELECT div, amount, currency, listings_total, trade_url, fetched_at"
        " FROM trade_price_cache WHERE query_hash = ? AND league_id = ?",
        (query_hash, league_id),
    ).fetchone()
    if row is None:
        return None
    fetched_at = datetime.fromisoformat(str(row["fetched_at"]).replace("Z", "+00:00"))
    if (now - fetched_at).total_seconds() > ttl_s:
        return None
    return PriceQuote(
        div=None if row["div"] is None else float(row["div"]),
        amount=float(row["amount"] or 0.0),
        currency=str(row["currency"] or ""),
        listings_total=int(row["listings_total"]),
        fetched_at=str(row["fetched_at"]),
        trade_url=str(row["trade_url"]),
    )


def _write_cache(
    conn: sqlite3.Connection, query_hash: str, league_id: int, quote: PriceQuote
) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO trade_price_cache
           (query_hash, league_id, div, amount, currency, listings_total, trade_url, fetched_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            query_hash,
            league_id,
            quote.div,
            quote.amount,
            quote.currency,
            quote.listings_total,
            quote.trade_url,
            quote.fetched_at,
        ),
    )


def cheapest_div(
    conn: sqlite3.Connection,
    league_id: int,
    client: TradeClient,
    league_name: str,
    query: dict,
    *,
    ttl_s: float = DEFAULT_TTL_S,
) -> PriceQuote | None:
    """Cheapest instant-buyout price in divines for ``query``, cached for ``ttl_s``."""
    query_hash = _query_hash(league_id, query)
    now = datetime.now(UTC)
    cached = _read_cache(conn, query_hash, league_id, ttl_s, now)
    if cached is not None:
        return cached if cached.div is not None else None  # cached "no listing" row
    search_query = dict(query)
    search_query["sort"] = {"price": "asc"}
    result = client.search(league_name, search_query)
    listings = client.fetch(result.result[:FETCH_BATCH], result.id)
    best = _best_listing(conn, league_id, listings)
    trade_url = _trade_url(league_name, result.id, query)
    if best is None:
        # cache the empty result too, so repeated runs don't re-search
        _write_cache(
            conn,
            query_hash,
            league_id,
            PriceQuote(
                div=None,
                amount=0.0,
                currency="",
                listings_total=result.total,
                fetched_at=_iso(now),
                trade_url=trade_url,
            ),
        )
        return None
    div, amount, currency = best
    quote = PriceQuote(
        div=div,
        amount=amount,
        currency=currency,
        listings_total=result.total,
        fetched_at=_iso(now),
        trade_url=trade_url,
    )
    _write_cache(conn, query_hash, league_id, quote)
    return quote
