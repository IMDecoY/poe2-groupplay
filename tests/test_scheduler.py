"""Tests for the scheduler core (T10.3)."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from poe2gp import db
from poe2gp.scheduler import Scheduler, next_research_at, research_interval

BASE = datetime(2026, 6, 1, 12, 0, 0)


def make_conn(tmp_path: Path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "sched.sqlite")
    db.migrate(conn)
    return conn


def insert_league(
    conn: sqlite3.Connection,
    slug: str,
    *,
    name: str | None = None,
    status: str = "current",
    start_at: datetime | None = None,
) -> None:
    conn.execute(
        "INSERT INTO leagues (slug, name, status, start_at) VALUES (?, ?, ?, ?)",
        (slug, name or slug, status, None if start_at is None else start_at.isoformat()),
    )


# -- research_interval ---------------------------------------------------------


def test_presets() -> None:
    now = BASE
    start = BASE - timedelta(days=1)

    assert research_interval("off", start, now) is None
    assert research_interval("steady", start, now) == timedelta(hours=72)
    assert research_interval("league-start", start, now) == timedelta(hours=4)  # day 1
    assert research_interval("league-start", start, start + timedelta(days=5)) == timedelta(hours=8)

    # before league start -> idle 24 h
    assert research_interval("league-start", now + timedelta(days=1), now) == timedelta(hours=24)

    # day 13 (inside the 14-day window) -> 12 h
    day13 = start + timedelta(days=13)
    assert research_interval("league-start", start, day13) == timedelta(hours=12)

    # day 15 (outside the window) -> 24 h
    day15 = start + timedelta(days=15)
    assert research_interval("league-start", start, day15) == timedelta(hours=24)

    # exactly on the boundary (league_start + 14 days) -> 24 h
    assert research_interval("league-start", start, start + timedelta(days=14)) == timedelta(
        hours=24
    )

    with pytest.raises(ValueError, match="unknown research preset"):
        research_interval("bogus", start, now)


# -- next_research_at -----------------------------------------------------------


def test_next_research_at() -> None:
    now = BASE
    start = BASE - timedelta(days=1)

    assert next_research_at("off", start, start - timedelta(hours=5), now) is None

    # before league start -> wait for league start
    assert next_research_at("steady", start + timedelta(days=1), None, now) == start + timedelta(
        days=1
    )

    # never run -> now
    assert next_research_at("steady", start, None, now) == now

    # after a run -> last_run + interval
    last = now - timedelta(hours=10)
    assert next_research_at("steady", start, last, now) == last + timedelta(hours=72)
    assert next_research_at("league-start", start, last, now) == last + timedelta(hours=4)


# -- tick_once -------------------------------------------------------------------


class FakeJobs:
    def __init__(self, fail: tuple[str, ...] = ()) -> None:
        self.calls: list[tuple[str, str]] = []
        self._fail = fail

    def __call__(self, name: str) -> list[tuple[str, str]]:
        return self.calls

    def job(self, name: str):
        def run(slug: str) -> None:
            self.calls.append((name, slug))
            if (name, slug) in self._fail or name in self._fail:
                raise RuntimeError(f"{name} boom")

        return run

    def flaky(self, name: str):
        def run(_slug: str) -> None:
            self.calls.append((name, ""))
            if len(self.calls) < 2:
                raise RuntimeError(f"{name} boom")

        return run


def make_scheduler(
    conn: sqlite3.Connection,
    preset: str = "steady",
    *,
    clock: datetime | None = None,
    fail: tuple[str, ...] = (),
    jobs_override: dict[str, object] | None = None,
    db_path: Path | None = None,
) -> tuple[Scheduler, FakeJobs]:
    jobs = FakeJobs(fail)
    now = clock or BASE
    sched = Scheduler(
        (lambda: db.connect(db_path)) if db_path is not None else lambda: conn,
        preset,
        jobs_override
        if jobs_override is not None
        else {
            "research": jobs.job("research"),
            "league_sync": jobs.job("league_sync"),
            "ninja_snapshot": jobs.job("ninja_snapshot"),
        },
        clock=lambda: now,
        sleep=_no_sleep,
        tick_seconds=60,
        close_conn=db_path is not None,  # shared conn: keep it open across ticks
    )
    return sched, jobs


async def _no_sleep(_seconds: float) -> None:
    return None


def test_tick_once_runs_due_jobs(tmp_path: Path) -> None:
    conn = make_conn(tmp_path)
    insert_league(
        conn, "run-a", name="Run A", start_at=(BASE - timedelta(days=1)).replace(tzinfo=UTC)
    )
    insert_league(
        conn,
        "run-b",
        name="Run B",
        status="upcoming",
        start_at=(BASE + timedelta(days=1)).replace(tzinfo=UTC),
    )
    insert_league(conn, "std", name="Standard")
    sched, jobs = make_scheduler(conn, db_path=tmp_path / "sched.sqlite")

    started = sched.tick_once(BASE)
    assert (
        sorted(started)
        == sorted(jobs.calls)
        == [
            ("league_sync", ""),
            ("ninja_snapshot", "run-a"),
            ("research", "run-a"),
        ]
    )

    # second tick at the same time: nothing is due again
    jobs.calls.clear()
    assert sched.tick_once(BASE) == []
    assert jobs.calls == []

    # 25 h later: league_sync + snapshot are due again (research on steady 72 h is not)
    later = BASE + timedelta(hours=25)
    started = sched.tick_once(later)
    assert sorted(started) == [
        ("league_sync", ""),
        ("ninja_snapshot", "run-a"),
        ("research", "run-b"),  # never ran before, so it is due
    ]
    assert ("research", "run-a") not in started


def test_tick_once_research_due_with_steady_preset(tmp_path: Path) -> None:
    conn = make_conn(tmp_path)
    insert_league(
        conn, "run-a", name="Run A", start_at=(BASE - timedelta(days=1)).replace(tzinfo=UTC)
    )
    sched, jobs = make_scheduler(conn)

    assert ("research", "run-a") in sched.tick_once(BASE)

    jobs.calls.clear()
    assert ("research", "run-a") in sched.tick_once(BASE + timedelta(hours=72, seconds=1))
    assert jobs.calls.count(("research", "run-a")) == 1


def test_job_exception_isolated(tmp_path: Path) -> None:
    conn = make_conn(tmp_path)
    insert_league(
        conn, "run-a", name="Run A", start_at=(BASE - timedelta(days=1)).replace(tzinfo=UTC)
    )
    sched, jobs = make_scheduler(conn, fail=("research",), db_path=tmp_path / "sched.sqlite")

    started = sched.tick_once(BASE)
    # research failed but is still recorded; league_sync ran
    assert ("league_sync", "") in started
    assert ("research", "run-a") in started
    assert sorted(jobs.calls) == [
        ("league_sync", ""),
        ("ninja_snapshot", "run-a"),
        ("research", "run-a"),  # failed, but still attempted
    ]

    # failure is recorded, so no hot-loop on the next tick
    jobs.calls.clear()
    assert sched.tick_once(BASE + timedelta(minutes=1)) == []


def test_parse_dt_naive_string_gets_utc() -> None:
    from poe2gp.scheduler import _parse_dt

    dt = _parse_dt("2026-12-11")
    assert dt is not None
    assert dt.tzinfo == UTC

    # naive start_at must not blow up next_research_at comparisons
    start = _parse_dt("2026-12-11")
    assert next_research_at("steady", start, None, start + timedelta(days=1)) is not None


def test_job_exception_does_not_stop_next_tick(tmp_path: Path) -> None:
    conn = make_conn(tmp_path)
    insert_league(
        conn, "run-a", name="Run A", start_at=(BASE - timedelta(days=1)).replace(tzinfo=UTC)
    )
    fake = FakeJobs()
    sched, _jobs = make_scheduler(
        conn,
        jobs_override={"league_sync": fake.flaky("league_sync")},
        db_path=tmp_path / "sched.sqlite",
    )

    # tick 1: league_sync raises inside _run_job (already isolated there)
    sched.tick_once(BASE)
    assert fake.calls == [("league_sync", "")]

    # tick 2: it runs again (recorded as done only after the raise... it was recorded
    # before the call, so nothing is due at BASE+1m) -- advance 25 h instead
    fake.calls.clear()
    sched.tick_once(BASE + timedelta(hours=25))
    assert fake.calls == [("league_sync", "")]

    # now make the whole tick raise: run_forever must survive it
    boom_calls: list[int] = []

    def boom_conn() -> sqlite3.Connection:
        boom_calls.append(1)
        if len(boom_calls) == 1:
            raise RuntimeError("tick boom")
        return db.connect(tmp_path / "sched2.sqlite")

    fake2 = FakeJobs()
    # migrate the database boom_conn will open, not the one the first schedulers use
    db.migrate(db.connect(tmp_path / "sched2.sqlite"))
    sched2 = Scheduler(
        boom_conn,
        "steady",
        {"league_sync": fake2.job("league_sync")},
        clock=lambda: BASE + timedelta(hours=26),
        sleep=_no_sleep,
        tick_seconds=60,
    )
    ticks = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal ticks
        ticks += 1
        if ticks >= 2:
            sched2.stop()

    sched2._sleep = fake_sleep
    asyncio.run(sched2.run_forever())
    assert ticks == 2
    assert fake2.calls == [("league_sync", "")]


def _threaded_scheduler(tmp_path: Path, jobs: dict[str, object]) -> Scheduler:
    """Scheduler that opens its own connection per tick (ticks run in a worker thread)."""
    make_conn(tmp_path).close()
    return Scheduler(
        lambda: db.connect(tmp_path / "sched.sqlite"),
        "steady",
        jobs,  # type: ignore[arg-type]
        clock=lambda: BASE,
        sleep=_no_sleep,
        tick_seconds=60,
    )


def test_run_forever_stops(tmp_path: Path) -> None:
    fake = FakeJobs()
    sched = _threaded_scheduler(tmp_path, {"league_sync": fake.job("league_sync")})
    ticks = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal ticks
        ticks += 1
        if ticks >= 2:
            sched.stop()

    sched._sleep = fake_sleep
    asyncio.run(sched.run_forever())
    assert ticks == 2
    # league_sync ran on the first tick and the clock never advanced, so it is not due again
    assert fake.calls.count(("league_sync", "")) == 1


def test_run_forever_ticks_off_the_event_loop(tmp_path: Path) -> None:
    job_threads: list[int] = []

    def job(_slug: str) -> None:
        job_threads.append(threading.get_ident())

    sched = _threaded_scheduler(tmp_path, {"league_sync": job})

    async def fake_sleep(_seconds: float) -> None:
        sched.stop()

    sched._sleep = fake_sleep
    asyncio.run(sched.run_forever())
    assert len(job_threads) == 1
    assert job_threads[0] != threading.get_ident()


def test_state_persisted_in_settings(tmp_path: Path) -> None:
    conn = make_conn(tmp_path)
    insert_league(
        conn, "run-a", name="Run A", start_at=(BASE - timedelta(days=1)).replace(tzinfo=UTC)
    )
    sched, _jobs = make_scheduler(conn)
    sched.tick_once(BASE)
    verify = db.connect(tmp_path / "sched.sqlite")
    row = verify.execute(
        "SELECT value FROM settings WHERE key = ?", ("sched.research.run-a",)
    ).fetchone()
    verify.close()
    assert row is not None
    assert datetime.fromisoformat(str(row["value"])) == BASE.replace(tzinfo=UTC)
