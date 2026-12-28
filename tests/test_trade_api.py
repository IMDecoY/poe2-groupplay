from __future__ import annotations

import copy
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from poe2gp import db
from poe2gp.trade_api import (
    RateLimiter,
    TradeBudgetExceeded,
    TradeClient,
    TradeError,
    TradeQueryRejected,
    TradeRateLimited,
    cheapest_div,
    search_url,
)

FIXTURES = Path(__file__).parent / "fixtures" / "trade"
LEAGUE = "Conquerors of Wraeclast"
SEARCH_HEADERS = {
    "x-rate-limit-ip": "5:10:60,15:60:300",
    "x-rate-limit-ip-state": "1:10:0,1:60:0",
}
FETCH_HEADERS = {
    "x-rate-limit-ip": "12:4:10,16:12:300",
    "x-rate-limit-ip-state": "1:4:0,1:12:0",
}


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.calls: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.calls.append(seconds)
        self.t += seconds


def _body(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _trade_handler(sent: list[httpx.Request], *, fetch_body: dict[str, Any] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.path.startswith("/api/trade2/search/"):
            return httpx.Response(200, json=_body("search.sanitized.json"), headers=SEARCH_HEADERS)
        return httpx.Response(
            200, json=fetch_body or _body("fetch.sanitized.json"), headers=FETCH_HEADERS
        )

    return handler


def _conn(tmp_path: Path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "trade.db")
    db.migrate(conn)
    cur = conn.execute(
        "INSERT INTO leagues (slug, name, status, trade_id) VALUES (?, ?, 'current', ?)",
        ("cow", LEAGUE, LEAGUE),
    )
    league_id = int(cur.lastrowid or 0)
    conn.execute(
        """INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at)
           VALUES (?, ?, ?, ?, '2026-12-22T00:00:00Z')""",
        (league_id, "chaos", "Chaos Orb", 0.05),
    )
    conn.execute(
        """INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at)
           VALUES (?, ?, ?, ?, '2026-12-22T00:00:00Z')""",
        (league_id, "divine", "Divine Orb", 1.0),
    )
    return conn


def _query() -> dict[str, Any]:
    return {
        "query": {
            "status": {"option": "online"},  # must be forced to securable
            "name": "Alpha's Howl",
            "type": "Plumed Cap",
            "stats": [
                {
                    "type": "and",
                    "filters": [{"id": "explicit.stat_4220027924", "value": {"min": 70}}],
                }
            ],
        }
    }


def test_limiter_waits() -> None:
    clock = FakeClock()
    limiter = RateLimiter(clock=clock, sleep=clock.sleep)
    # one hit below the limit: the next request would leave 0 headroom -> wait the period
    limiter.update(
        "search",
        {"x-rate-limit-ip": "5:10:60,15:60:300", "x-rate-limit-ip-state": "4:10:0,1:60:0"},
    )
    assert limiter.wait_time("search") == 10.0
    # a hit of headroom left after the request -> no wait
    limiter.update(
        "search",
        {"x-rate-limit-ip": "5:10:60,15:60:300", "x-rate-limit-ip-state": "3:10:0,1:60:0"},
    )
    assert limiter.wait_time("search") == 0.0
    # server penalty -> wait the penalty out
    limiter.update(
        "search",
        {"x-rate-limit-ip": "5:10:60", "x-rate-limit-ip-state": "5:10:30"},
    )
    assert limiter.wait_time("search") == 30.0
    clock.sleep(30.0)
    # penalty gone, but the window is still full (5/5 hits) -> wait the period
    assert limiter.wait_time("search") == 10.0
    limiter.update("search", {"x-rate-limit-ip": "5:10:60", "x-rate-limit-ip-state": "1:10:0"})
    assert limiter.wait_time("search") == 0.0


def test_limiter_reserve_concurrent() -> None:
    """Two threads share the limiter: with the server at 4/5 hits, BOTH must wait
    (the second sees the first thread's reserved in-flight hit)."""
    clock = FakeClock()
    limiter = RateLimiter(clock=clock, sleep=clock.sleep)
    limiter.update("search", {"x-rate-limit-ip": "5:10:60", "x-rate-limit-ip-state": "4:10:0"})
    barrier = threading.Barrier(2)
    waits: list[float] = []
    lock = threading.Lock()

    def reserve() -> None:
        barrier.wait()
        wait = limiter.reserve("search")
        with lock:
            waits.append(wait)

    threads = [threading.Thread(target=reserve) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(waits) == [10.0, 10.0]
    # the reserved hits are counted: a third reservation still waits
    assert limiter.wait_time("search") == 10.0


def test_429_retry_after() -> None:
    clock = FakeClock()
    responses = [
        httpx.Response(429, headers={"Retry-After": "7"}),
        httpx.Response(200, json=_body("search.sanitized.json"), headers=SEARCH_HEADERS),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    client = TradeClient(
        httpx.Client(transport=httpx.MockTransport(handler)),
        limiter=RateLimiter(clock=clock, sleep=clock.sleep),
        sleep=clock.sleep,
    )
    result = client.search(LEAGUE, _query())
    assert result.total == 1082
    assert 7.0 in clock.calls
    assert client.searches == 1

    # a second 429 raises instead of looping
    always = TradeClient(
        httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(429, headers={"Retry-After": "1"})
            )
        ),
        limiter=RateLimiter(clock=FakeClock()),
        sleep=lambda _s: None,
    )
    with pytest.raises(TradeRateLimited):
        always.search(LEAGUE, _query())
    with pytest.raises(TradeError):
        TradeClient(
            httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))),
            limiter=RateLimiter(clock=FakeClock()),
        ).search(LEAGUE, _query())


def test_400_is_a_rejected_query_with_ggg_message() -> None:
    body = {
        "error": {
            "code": 2,
            "message": "Query is too complex. Please reduce the amount of filters used.",
        }
    }
    client = TradeClient(
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(400, json=body))),
        limiter=RateLimiter(clock=FakeClock()),
    )
    with pytest.raises(TradeQueryRejected, match="Query is too complex"):
        client.search(LEAGUE, _query())
    plain = TradeClient(
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500, text="oops"))),
        limiter=RateLimiter(clock=FakeClock()),
    )
    with pytest.raises(TradeError) as info:
        plain.search(LEAGUE, _query())
    assert not isinstance(info.value, TradeQueryRejected) and str(info.value).endswith("HTTP 500")


def test_search_cheapest_fixture(tmp_path: Path) -> None:
    sent: list[httpx.Request] = []
    conn = _conn(tmp_path)
    client = TradeClient(
        httpx.Client(transport=httpx.MockTransport(_trade_handler(sent))),
        limiter=RateLimiter(clock=FakeClock()),
    )
    quote = cheapest_div(conn, 1, client, LEAGUE, _query())
    assert quote is not None
    assert quote.div == pytest.approx(5 * 0.05)  # 5 chaos at 0.05 div each
    assert quote.amount == 5.0
    assert quote.currency == "chaos"
    assert quote.listings_total == 1082
    assert quote.trade_url.startswith("https://www.pathofexile.com/trade2/search/poe2/")
    # the search POST forces status securable and price-asc sort
    search_request = sent[0]
    assert search_request.method == "POST"
    assert search_request.url.path == f"/api/trade2/search/poe2/{LEAGUE}"
    body = json.loads(search_request.content)
    assert body["query"]["status"] == {"option": "securable"}
    assert body["sort"] == {"price": "asc"}
    assert sent[1].url.path.startswith("/api/trade2/fetch/")
    # cached: a second call serves from the DB without HTTP
    again = cheapest_div(conn, 1, client, LEAGUE, _query())
    assert again is not None and again.div == quote.div
    assert len(sent) == 2


def test_search_filters_non_buyout_and_unknown_currency(tmp_path: Path) -> None:
    fetch_body = copy.deepcopy(_body("fetch.sanitized.json"))
    # listing 2: cheaper but price type "exact" (not a buyout) -> must be skipped
    fetch_body["result"][1]["listing"]["price"] = {
        "type": "exact",
        "amount": 1,
        "currency": "chaos",
    }
    sent: list[httpx.Request] = []
    conn = _conn(tmp_path)
    client = TradeClient(
        httpx.Client(transport=httpx.MockTransport(_trade_handler(sent, fetch_body=fetch_body))),
        limiter=RateLimiter(clock=FakeClock()),
    )
    quote = cheapest_div(conn, 1, client, LEAGUE, _query())
    assert quote is not None
    assert quote.amount == 5.0  # the "exact" 1-chaos listing did not win
    assert quote.div == pytest.approx(0.25)


def test_max_wait_s_raises() -> None:
    clock = FakeClock()
    # Retry-After above max_wait_s -> TradeRateLimited without sleeping
    client = TradeClient(
        httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(429, headers={"Retry-After": "900"})
            )
        ),
        limiter=RateLimiter(clock=clock),
        sleep=clock.sleep,
        max_wait_s=60.0,
    )
    with pytest.raises(TradeRateLimited):
        client.search(LEAGUE, _query())
    assert clock.calls == []  # neither the 600 s clamp nor anything else was slept
    # a limiter wait above max_wait_s raises before the request is sent
    limiter = RateLimiter(clock=clock)
    limiter.update("search", {"x-rate-limit-ip": "5:10:60", "x-rate-limit-ip-state": "5:10:120"})
    slow = TradeClient(
        httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json=_body("search.sanitized.json"))
            )
        ),
        limiter=limiter,
        sleep=clock.sleep,
        max_wait_s=60.0,
    )
    with pytest.raises(TradeRateLimited):
        slow.search(LEAGUE, _query())
    assert slow.searches == 1  # the budget was spent on the failed attempt


def test_retry_after_clamped() -> None:
    clock = FakeClock()
    responses = [
        httpx.Response(429, headers={"Retry-After": "0"}),  # below 1 -> clamped up
        httpx.Response(200, json=_body("search.sanitized.json"), headers=SEARCH_HEADERS),
    ]
    client = TradeClient(
        httpx.Client(transport=httpx.MockTransport(lambda r: responses.pop(0))),
        limiter=RateLimiter(clock=clock),
        sleep=clock.sleep,
    )
    client.search(LEAGUE, _query())
    assert clock.calls == [1.0]  # "0" clamped up to 1


def test_in_person_listing_skipped(tmp_path: Path) -> None:
    fetch_body = copy.deepcopy(_body("fetch.sanitized.json"))
    # listing 0: cheaper (1 chaos) but in-person style: no method, no fee -> skipped
    listing0 = fetch_body["result"][0]["listing"]
    listing0.pop("method")
    listing0.pop("fee")
    listing0["price"] = {"type": "~b/o", "amount": 1, "currency": "chaos"}
    sent: list[httpx.Request] = []
    conn = _conn(tmp_path)
    client = TradeClient(
        httpx.Client(transport=httpx.MockTransport(_trade_handler(sent, fetch_body=fetch_body))),
        limiter=RateLimiter(clock=FakeClock()),
    )
    quote = cheapest_div(conn, 1, client, LEAGUE, _query())
    assert quote is not None
    assert quote.amount == 5.0  # the psapi listing won; the in-person one never counted
    assert quote.div == pytest.approx(0.25)


def test_cache_empty_result(tmp_path: Path) -> None:
    fetch_body = copy.deepcopy(_body("fetch.sanitized.json"))
    for entry in fetch_body["result"]:
        listing = entry["listing"]
        listing.pop("method", None)
        listing.pop("fee", None)
    sent: list[httpx.Request] = []
    conn = _conn(tmp_path)
    client = TradeClient(
        httpx.Client(transport=httpx.MockTransport(_trade_handler(sent, fetch_body=fetch_body))),
        limiter=RateLimiter(clock=FakeClock()),
    )
    assert cheapest_div(conn, 1, client, LEAGUE, _query()) is None
    row = conn.execute("SELECT div, amount, currency FROM trade_price_cache").fetchone()
    assert row is not None and row["div"] is None and row["amount"] == 0.0
    # the empty result is cached: no second search, still None
    assert cheapest_div(conn, 1, client, LEAGUE, _query()) is None
    assert len(sent) == 2


def test_error_mapping() -> None:
    limiter = RateLimiter(clock=FakeClock())

    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{not json")

    def missing_fields(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": []})

    def bad_result(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "q", "result": "nope", "total": 1})

    def connect_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nope", request=request)

    broken = TradeClient(httpx.Client(transport=httpx.MockTransport(bad_json)), limiter=limiter)
    with pytest.raises(TradeError):
        broken.search(LEAGUE, _query())
    sparse = TradeClient(
        httpx.Client(transport=httpx.MockTransport(missing_fields)), limiter=limiter
    )
    with pytest.raises(TradeError):
        sparse.search(LEAGUE, _query())
    with pytest.raises(TradeError):
        TradeClient(httpx.Client(transport=httpx.MockTransport(bad_result)), limiter=limiter).fetch(
            ["abc"], "qid"
        )
    offline = TradeClient(
        httpx.Client(transport=httpx.MockTransport(connect_error)), limiter=limiter
    )
    with pytest.raises(TradeError):
        offline.search(LEAGUE, _query())


def test_budget_exceeded() -> None:
    sent: list[httpx.Request] = []
    client = TradeClient(
        httpx.Client(transport=httpx.MockTransport(_trade_handler(sent))),
        limiter=RateLimiter(clock=FakeClock()),
    )
    client.max_searches = 1
    client.search(LEAGUE, _query())
    with pytest.raises(TradeBudgetExceeded):
        client.search(LEAGUE, _query())
    client.max_fetches = 0
    with pytest.raises(TradeBudgetExceeded):
        client.fetch(["abc"], "qid")
    assert client.searches == 1 and client.fetches == 0


def test_cache_ttl(tmp_path: Path) -> None:
    sent: list[httpx.Request] = []
    conn = _conn(tmp_path)
    client = TradeClient(
        httpx.Client(transport=httpx.MockTransport(_trade_handler(sent))),
        limiter=RateLimiter(clock=FakeClock()),
    )
    assert cheapest_div(conn, 1, client, LEAGUE, _query()) is not None
    assert len(sent) == 2
    # age the cached row past the TTL -> refetch
    conn.execute("UPDATE trade_price_cache SET fetched_at = '2020-01-01T00:00:00Z'")
    assert cheapest_div(conn, 1, client, LEAGUE, _query(), ttl_s=3600.0) is not None
    assert len(sent) == 4
    # ttl_s=0 expires immediately even for a fresh row
    conn.execute("DELETE FROM trade_price_cache")
    assert cheapest_div(conn, 1, client, LEAGUE, _query(), ttl_s=0.0) is not None
    assert cheapest_div(conn, 1, client, LEAGUE, _query(), ttl_s=0.0) is not None
    assert len(sent) == 8


class SharedClock:
    """A clock the threads share: sleeping advances it (safe because sleeps happen while the
    policy lock serialises the requests)."""

    def __init__(self) -> None:
        self.t = 1000.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.t

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.t += seconds


def _simulated_server(clock: SharedClock, foreign_hits: int, hits: list[float]):
    """A trade server with rules 5:10:60 whose window already holds ``foreign_hits`` requests of
    another process; every request is logged in ``hits`` and answered with the state header."""
    seen = [clock()] * foreign_hits

    def handler(request: httpx.Request) -> httpx.Response:
        now = clock()
        seen.append(now)
        hits.append(now)
        in_window = sum(1 for t in seen if now - t < 10)
        return httpx.Response(
            200,
            json={"id": "q", "result": [], "total": 0},
            headers={
                "x-rate-limit-ip": "5:10:60",
                "x-rate-limit-ip-state": f"{in_window}:10:0",
            },
        )

    return handler, seen


@pytest.mark.parametrize("foreign_hits", [0, 2])
def test_concurrent_requests_never_exceed_the_limit(foreign_hits: int) -> None:
    """Eight threads on one limiter, the server already counting another process's hits: no
    10 s window ever holds more than limit - 1 = 4 requests (one hit of headroom)."""
    clock = SharedClock()
    limiter = RateLimiter(clock=clock, sleep=clock.sleep)
    hits: list[float] = []
    handler, seen = _simulated_server(clock, foreign_hits, hits)
    client = TradeClient(
        httpx.Client(transport=httpx.MockTransport(handler)), limiter=limiter, sleep=clock.sleep
    )
    errors: list[BaseException] = []

    def work() -> None:
        try:
            client.search(LEAGUE, {"query": {}})
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not errors and len(hits) == 8
    worst = max(sum(1 for u in seen if 0 <= t - u < 10) for t in hits)
    assert worst <= 4, f"a 10 s window held {worst} hits"
    # the threads were queued, not released together: the requests are spread over time
    assert max(hits) - min(hits) >= 10


def test_wait_over_max_wait_s_releases_the_lock() -> None:
    clock = SharedClock()
    limiter = RateLimiter(clock=clock, sleep=clock.sleep)
    limiter.update("search", {"x-rate-limit-ip": "5:10:60", "x-rate-limit-ip-state": "4:10:0"})
    client = TradeClient(
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))),
        limiter=limiter,
        sleep=clock.sleep,
        max_wait_s=3.0,
    )
    with pytest.raises(TradeRateLimited):
        client.search(LEAGUE, {"query": {}})
    lock = limiter.policy_lock("search")
    assert lock.acquire(blocking=False)  # not left locked
    lock.release()
    assert clock() == 1000.0  # it did not sleep


def test_own_hits_wait_until_the_oldest_leaves() -> None:
    clock = FakeClock()
    limiter = RateLimiter(clock=clock, sleep=clock.sleep)
    limiter.update("p", {"x-rate-limit-ip": "5:10:60"})
    for step in (0, 2, 4):
        clock.t = float(step)
        limiter.record_hit("p")
    clock.t = 5.0
    assert limiter.wait_time("p") == 0.0  # 3 hits of 5: headroom stays 2
    limiter.record_hit("p")  # 4 hits: the next needs the oldest (t=0) to leave
    assert limiter.wait_time("p") == 5.0
    clock.t = 10.0
    assert limiter.wait_time("p") == 0.0


def test_429_without_state_header_penalizes_under_the_lock() -> None:
    clock = FakeClock()
    limiter = RateLimiter(clock=clock, sleep=clock.sleep)
    client = TradeClient(
        httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(429, headers={"Retry-After": "7"})
            )
        ),
        limiter=limiter,
        sleep=clock.sleep,
    )
    resp = client._send("search", "GET", "https://example.test/x")
    assert resp.status_code == 429
    # no x-rate-limit-ip-state header came back, yet every other thread now waits it out
    assert limiter.wait_time("search") == 7.0
    # and the policy lock was released again
    lock = limiter.policy_lock("search")
    assert lock.acquire(blocking=False)
    lock.release()


def test_link_for_a_filtered_search_opens_the_trade_site() -> None:
    query = _query()
    query["query"]["filters"] = {"req_filters": {"filters": {"lvl": {"max": 95}}}}
    url = search_url("Conquerors of Wraeclast", "abc", query)
    assert url == ("https://www.pathofexile.com/trade2/search/poe2/Conquerors%20of%20Wraeclast/abc")
