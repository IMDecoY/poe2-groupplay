"""Scheduler `prices` job tests (P1/P2): startup fetch, 60-min interval, failures keep old rows.

No network: every HTTP call goes through httpx.MockTransport.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from poe2gp import db, prices
from poe2gp.config import Settings
from poe2gp.jobs import make_jobs
from poe2gp.scheduler import Scheduler

SLUG = "pricely"
NAME = "Price League"


def _payload(item_type: str) -> dict[str, Any]:
    item_id = f"{item_type.lower()}-orb"
    return {
        "core": {
            "items": [{"id": "divine", "name": "Divine Orb"}],
            "rates": {"divine": 1.0},
            "primary": "divine",
        },
        "items": [{"id": item_id, "name": f"{item_type} Orb"}],
        "lines": [{"id": item_id, "primaryValue": 1.5}],
    }


def _client_factory(*, fail: bool = False) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if "economy" not in request.url.path:
            return httpx.Response(404)  # league sync / ninja / research endpoints
        if fail:
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json=_payload(request.url.params["type"]))

    return lambda: httpx.Client(transport=httpx.MockTransport(handler))


async def _no_sleep(_seconds: float) -> None:
    return None


def _scheduler(settings: Settings, *, fail: bool = False) -> Scheduler:
    conn_factory = lambda: db.connect(settings.db_path)  # noqa: E731
    jobs = make_jobs(settings, conn_factory, _client_factory(fail=fail))
    jobs.pop("research")  # the research pipeline runs for real elsewhere; keep these tests fast
    return Scheduler(
        conn_factory,
        "steady",
        jobs,
        clock=lambda: datetime.now(UTC),
        sleep=_no_sleep,
        tick_seconds=60,
    )


def _league_id(settings: Settings) -> int:
    conn = db.connect(settings.db_path)
    try:
        row = conn.execute("SELECT id FROM leagues WHERE slug = ?", (SLUG,)).fetchone()
        assert row is not None
        return int(row["id"])
    finally:
        conn.close()


@pytest.fixture
def env(settings: Settings) -> Settings:
    db.init_db(settings)
    conn = db.connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES (?, ?, 'current')", (SLUG, NAME)
        )
    finally:
        conn.close()
    return settings


def test_prices_job_startup(env: Settings) -> None:
    """P1: empty cache -> the first tick fetches without user action; fresh cache -> not due."""
    sched = _scheduler(env)
    now = datetime.now(UTC)

    started = sched.tick_once(now)
    assert ("prices", SLUG) in started
    conn = db.connect(env.db_path)
    try:
        newest = prices.prices_fetched_at(conn, _league_id(env))
        assert newest is not None
        assert prices.is_stale(conn, _league_id(env), now + timedelta(minutes=1)) is False
    finally:
        conn.close()

    # a second tick a minute later: the cache is fresh, so prices are not due again
    # (league_sync may have added an upcoming league, making *its* research due)
    assert ("prices", SLUG) not in sched.tick_once(now + timedelta(minutes=1))

    # backdate the cache past 60 min: the next tick fetches again
    conn = db.connect(env.db_path)
    try:
        old = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute("UPDATE price_cache SET fetched_at = ?", (old,))
    finally:
        conn.close()
    assert ("prices", SLUG) in sched.tick_once(now + timedelta(hours=2, minutes=1))


def test_prices_job_interval(env: Settings) -> None:
    """P2: the job runs at most every 60 minutes while the app runs."""
    sched = _scheduler(env)
    t0 = datetime.now(UTC)

    assert ("prices", SLUG) in sched.tick_once(t0)
    assert ("prices", SLUG) not in sched.tick_once(t0 + timedelta(minutes=59))
    assert ("prices", SLUG) in sched.tick_once(t0 + timedelta(minutes=61))


def test_prices_job_failure_retries_every_15_min(env: Settings) -> None:
    """A failed fetch never moves fetched_at, so the retry gate must stop the every-tick loop."""
    sched = _scheduler(env, fail=True)
    t0 = datetime.now(UTC)

    assert ("prices", SLUG) in sched.tick_once(t0)  # due: no cache at all
    assert ("prices", SLUG) not in sched.tick_once(t0 + timedelta(minutes=1))  # retried too soon
    assert ("prices", SLUG) in sched.tick_once(t0 + timedelta(minutes=16))


def test_prices_job_failure_keeps_old(env: Settings) -> None:
    """P2: a failing fetch is logged and leaves the old rows untouched (nothing deleted)."""
    conn = db.connect(env.db_path)
    try:
        lid = _league_id(env)
        old_stamp = (datetime.now(UTC) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            "INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at)"
            " VALUES (?, 'old-orb', 'Old Orb', 2.5, ?)",
            (lid, old_stamp),
        )
    finally:
        conn.close()

    sched = _scheduler(env, fail=True)
    started = sched.tick_once(datetime.now(UTC))
    assert ("prices", SLUG) in started  # due (cache is 2 h old); the job itself must not raise

    conn = db.connect(env.db_path)
    try:
        row = conn.execute(
            "SELECT value_div, fetched_at FROM price_cache WHERE item_id = 'old-orb'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None  # old rows stay
    assert row["value_div"] == pytest.approx(2.5)
    assert row["fetched_at"] == old_stamp
