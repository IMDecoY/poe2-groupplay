"""Periodic background scheduler for research / league sync / ninja snapshots."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from poe2gp import prices

logger = logging.getLogger(__name__)

_LEAGUE_START_WINDOW = timedelta(days=14)
# (league age below, research every): days 0-3 every 4 h, days 3-7 every 8 h, then 12 h
_LEAGUE_START_CADENCE: tuple[tuple[timedelta, timedelta], ...] = (
    (timedelta(days=3), timedelta(hours=4)),
    (timedelta(days=7), timedelta(hours=8)),
    (_LEAGUE_START_WINDOW, timedelta(hours=12)),
)
_INTERVALS: dict[str, timedelta] = {
    "steady": timedelta(hours=72),
    "league-start": timedelta(hours=12),
}
_INTERVAL_IDLE = timedelta(hours=24)
_LEAGUE_SYNC_INTERVAL = timedelta(hours=24)
_NINJA_SNAPSHOT_INTERVAL = timedelta(hours=24)
# Prices: due when the newest cached price for a league is older than this (or none).
_PRICE_INTERVAL = timedelta(hours=1)
# A failed fetch keeps the old rows (fetched_at never moves), so retry at most this often.
_PRICE_RETRY = timedelta(minutes=15)


def research_interval(
    preset: str, league_start: datetime | None, now: datetime
) -> timedelta | None:
    """Return the research cadence for a preset, or None when off."""
    if preset == "off":
        return None
    if preset == "steady":
        return _INTERVALS["steady"]
    if preset == "league-start":
        if league_start is not None and league_start <= now < league_start + _LEAGUE_START_WINDOW:
            # Group-play metas show up first in the opening days: research densest then.
            age = now - league_start
            for until, every in _LEAGUE_START_CADENCE:
                if age < until:
                    return every
        return _INTERVAL_IDLE
    msg = f"unknown research preset: {preset!r}"
    raise ValueError(msg)


def next_research_at(
    preset: str,
    league_start: datetime | None,
    last_run: datetime | None,
    now: datetime,
) -> datetime | None:
    """When the next research run is due; None when research is off."""
    interval = research_interval(preset, league_start, now)
    if interval is None:
        return None
    if league_start is not None and now < league_start:
        return league_start
    if last_run is None:
        return now
    return last_run + interval


def _parse_dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def _set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


class Scheduler:
    """Runs due jobs on a fixed tick; state lives in the `settings` table."""

    def __init__(
        self,
        conn_factory: Callable[[], sqlite3.Connection],
        preset: str,
        jobs: dict[str, Callable[[str], None]],
        *,
        clock: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]],
        tick_seconds: float = 60,
        close_conn: bool = True,
    ) -> None:
        self._conn_factory = conn_factory
        self._close_conn = close_conn
        self._preset = preset
        self._jobs = jobs
        self._clock = clock
        self._sleep = sleep
        self._tick_seconds = tick_seconds
        self._stopping = False

    def stop(self) -> None:
        """Ask `run_forever` to exit after the current tick."""
        self._stopping = True

    # -- helpers --------------------------------------------------------------

    def _last_run(self, conn: sqlite3.Connection, job: str, slug: str) -> datetime | None:
        return _parse_dt(_get_setting(conn, f"sched.{job}.{slug or '_'}"))

    def _record(self, conn: sqlite3.Connection, job: str, slug: str, now: datetime) -> None:
        _set_setting(conn, f"sched.{job}.{slug or '_'}", now.isoformat())

    def _run_job(self, conn: sqlite3.Connection, job: str, slug: str, now: datetime) -> None:
        if job not in self._jobs:  # e.g. schedule=off registers only the price job
            return
        self._record(conn, job, slug, now)
        try:
            self._jobs[job](slug)
        except Exception:
            logger.exception("scheduled job %s(%r) failed", job, slug)

    # -- tick ------------------------------------------------------------------

    def tick_once(self, now: datetime) -> list[tuple[str, str]]:
        """Start every job that is due; return the (job, slug) pairs started."""
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        started: list[tuple[str, str]] = []
        conn = self._conn_factory()
        try:
            leagues = conn.execute(
                "SELECT id, slug, name, start_at, status, hardcore FROM leagues"
            ).fetchall()
            for league in leagues:
                slug = str(league["slug"])
                name = str(league["name"])
                status = str(league["status"])
                start_at = _parse_dt(league["start_at"])

                if status in ("current", "upcoming") and name not in (
                    "Standard",
                    "Hardcore",
                ):
                    if status == "current":
                        last = self._last_run(conn, "ninja_snapshot", slug)
                        if last is None or now - last >= _NINJA_SNAPSHOT_INTERVAL:
                            self._run_job(conn, "ninja_snapshot", slug, now)
                            started.append(("ninja_snapshot", slug))

                        # Prices run when the newest cache is stale (or missing); the job
                        # logs failures and keeps the old rows, so a stale cache just retries.
                        if "prices" in self._jobs:
                            newest = prices.prices_fetched_at(conn, int(league["id"]))
                            newest_dt = None if newest is None else _parse_dt(newest)
                            last_try = self._last_run(conn, "prices", slug)
                            retry_ok = last_try is None or now - last_try >= _PRICE_RETRY
                            if (newest_dt is None or now - newest_dt >= _PRICE_INTERVAL) and (
                                retry_ok
                            ):
                                self._run_job(conn, "prices", slug, now)
                                started.append(("prices", slug))

                    last = self._last_run(conn, "research", slug)
                    due = next_research_at(self._preset, start_at, last, now)
                    if due is not None and due <= now:
                        self._run_job(conn, "research", slug, now)
                        started.append(("research", slug))

            last = self._last_run(conn, "league_sync", "_")
            if last is None or now - last >= _LEAGUE_SYNC_INTERVAL:
                self._run_job(conn, "league_sync", "", now)
                started.append(("league_sync", ""))
        finally:
            if self._close_conn:
                conn.close()

        return started

    # -- loop --------------------------------------------------------------------

    async def run_forever(self) -> None:
        """Loop tick + sleep until `stop()` is called."""
        while not self._stopping:
            now = self._clock()
            try:
                await asyncio.to_thread(self.tick_once, now)
            except Exception:
                logger.exception("scheduler tick failed")
            await self._sleep(self._tick_seconds)
