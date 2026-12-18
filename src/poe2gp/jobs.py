"""Scheduled jobs for the Scheduler: league sync, ninja snapshots, research runs.

Each job receives the league slug (empty string for the global league_sync job).
Local research runs execute in this thread; agent backends only enqueue a
``queued`` run for the external worker.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx

from poe2gp import db, leagues, notify, prices, trends
from poe2gp.auth import iso
from poe2gp.config import Settings
from poe2gp.research import plan as plan_mod
from poe2gp.research.pipeline import (
    Deps,
    LeagueNotFound,
    RunInProgress,
    execute_run,
    start_run,
    sweep_stale_runs,
)

logger = logging.getLogger(__name__)

ConnFactory = Callable[[], sqlite3.Connection]
ClientFactory = Callable[[], httpx.Client]
DepsFactory = Callable[[Settings, str], Deps]


def _client(settings: Settings, factory: ClientFactory | None) -> httpx.Client:
    from poe2gp.research.deps import make_http_client

    return factory() if factory is not None else make_http_client(settings)


def make_jobs(
    settings: Settings,
    conn_factory: ConnFactory,
    client_factory: ClientFactory | None = None,
    deps_factory: DepsFactory | None = None,
) -> dict[str, Callable[[str], None]]:
    """Build the job map handed to the Scheduler (jobs take a league slug)."""
    from poe2gp.research.deps import build_deps

    def league_sync_job(slug: str) -> None:
        conn = conn_factory()
        client = _client(settings, client_factory)
        try:
            result = leagues.sync_leagues(conn, client)
            leagues.seed_upcoming(conn)
        finally:
            client.close()
            conn.close()
        logger.info("league_sync job: %s (slug %r)", result, slug)

    def _alert(conn: sqlite3.Connection, client: httpx.Client, league: sqlite3.Row) -> None:
        """Announce newly emerging entities; never lets an alert problem fail the job."""
        try:
            alerted = notify.alert_emerging(
                conn, settings, client, league, datetime.now(UTC), base_url=settings.public_url
            )
        except Exception:  # noqa: BLE001 - alerts are best effort
            logger.exception("emerging alerts failed for %s", league["slug"])
            return
        if alerted:
            logger.info("%d emerging alerts sent for %s", alerted, league["slug"])

    def ninja_snapshot_job(slug: str) -> None:
        conn = conn_factory()
        client = _client(settings, client_factory)
        try:
            league = leagues.get_league(conn, slug)
            if league is None:
                logger.warning("ninja_snapshot job: unknown league %r, skipped", slug)
                return
            now = datetime.now(UTC)
            try:
                inserted = trends.snapshot_ninja_classes(conn, client, league, now)
                logger.debug("ninja snapshot for %s inserted %d rows", league["slug"], inserted)
            except Exception:  # noqa: BLE001 - snapshot problems must not block alerts
                logger.exception("ninja snapshot failed for %s", league["slug"])
            _alert(conn, client, league)
        finally:
            client.close()
            conn.close()

    def prices_job(slug: str) -> None:
        """Cache poe.ninja prices for one league; a failed fetch keeps the old rows."""
        conn = conn_factory()
        client = _client(settings, client_factory)
        try:
            league = leagues.get_league(conn, slug)
            if league is None:
                logger.warning("prices job: unknown league %r, skipped", slug)
                return
            stored = prices.refresh_prices(conn, client, league, datetime.now(UTC))
            logger.info("prices job: league %s cached %d items", slug, stored)
        finally:
            client.close()
            conn.close()

    def _enqueue_for_worker(conn: sqlite3.Connection, slug: str, backend: str) -> None:
        if not settings.worker_token:
            logger.warning("no worker token configured; not queueing %s run", backend)
            return
        league = leagues.get_league(conn, slug)
        if league is None:
            logger.warning("research job: unknown league %r, skipped", slug)
            return
        with db.transaction(conn):  # expire 24 h-old queued runs even when no worker is online
            sweep_stale_runs(conn)
        busy = conn.execute(
            "SELECT id FROM research_runs WHERE league_id = ? AND status IN ('queued', 'running')",
            (league["id"],),
        ).fetchone()
        if busy is not None:
            logger.info("research job for %s: run %d already pending, skipped", slug, busy["id"])
            return
        cur = conn.execute(
            "INSERT INTO research_runs (league_id, mode, backend, trigger, status) "
            "VALUES (?, 'normal', ?, 'schedule', 'queued')",
            (league["id"], backend),
        )
        logger.info(
            "research job for %s: queued run %s for the worker (backend %s)",
            slug,
            cur.lastrowid,
            backend,
        )

    def _unclaimed_fallback(conn: sqlite3.Connection, slug: str) -> bool:
        """Fail this league's scheduled agent run nobody claimed in time; True = run locally.

        The worker only claims claude-code runs while the Claude usage file is fresh and under
        its limits, so during long idle stretches scheduled runs would otherwise just wait.
        """
        hours = settings.research_agent_fallback_hours
        league = leagues.get_league(conn, slug)
        if hours <= 0 or league is None:
            return False
        cutoff = iso(datetime.now(UTC) - timedelta(hours=hours))
        latest = conn.execute(
            "SELECT id, status, error FROM research_runs WHERE league_id = ? "
            "AND trigger = 'schedule' "
            # local supplement runs (dated sources only) must not hide an expired agent run
            "AND (stats_json IS NULL OR stats_json NOT LIKE '%\"sources_only\"%') "
            "ORDER BY id DESC LIMIT 1",
            (league["id"],),
        ).fetchone()
        if (
            latest is not None
            and latest["status"] == "failed"
            and str(latest["error"] or "").startswith("queued run expired")
        ):
            # A worker claim's 24 h sweep already expired the last scheduled agent run (long
            # cadences, worker online but refusing claude-code): fall back without waiting.
            logger.warning(
                "research job for %s: run %d expired unclaimed, falling back to local",
                slug,
                latest["id"],
            )
            return True
        with db.transaction(conn):
            rows = conn.execute(
                "SELECT id FROM research_runs WHERE league_id = ? AND status = 'queued' "
                "AND trigger = 'schedule' AND created_at < ?",
                (league["id"], cutoff),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE research_runs SET status = 'failed', error = ?, finished_at = ? "
                    "WHERE id = ? AND status = 'queued'",
                    (
                        f"not claimed by a worker within {hours} h; ran locally instead",
                        iso(datetime.now(UTC)),
                        row["id"],
                    ),
                )
        for row in rows:
            logger.warning(
                "research job for %s: run %d unclaimed for %d h, falling back to local",
                slug,
                row["id"],
                hours,
            )
        return bool(rows)

    def _supplement(conn: sqlite3.Connection, slug: str) -> None:
        """Local run of the dated sources only (YouTube, Reddit API), before an agent run is
        queued: the agent runs on another machine and has neither. Never raises."""
        fetches = settings.research_supplement_fetches
        if fetches <= 0 or not settings.worker_token:
            return
        sources = {plan_mod.YOUTUBE}
        if settings.reddit_configured:
            sources.add(plan_mod.REDDIT)
        only = frozenset(sources)
        try:
            run_id = start_run(conn, slug, backend="local", trigger="schedule")
        except LeagueNotFound:
            return  # the enqueue step logs the unknown league
        except RunInProgress as exc:
            logger.info("research job for %s: %s, supplement skipped", slug, exc)
            return
        # Marker first, so a crashed supplement is still ignored by _unclaimed_fallback.
        conn.execute(
            "UPDATE research_runs SET stats_json = ? WHERE id = ?",
            (json.dumps({"sources_only": sorted(only)}), run_id),
        )
        run_settings = replace(settings, research_max_fetches=fetches)
        try:
            client = _client(settings, client_factory)
            try:
                deps = (
                    deps_factory(run_settings, "local")
                    if deps_factory is not None
                    else build_deps(run_settings, "local", client)
                )
                status = execute_run(conn, run_id, deps, run_settings, sources_only=only)
            finally:
                client.close()
        except Exception as exc:  # noqa: BLE001 - a failed supplement must not block the enqueue
            logger.exception("research job for %s: supplement run %d failed", slug, run_id)
            conn.execute(
                "UPDATE research_runs SET status='failed', error=?, finished_at=? "
                "WHERE id=? AND status='running'",
                (f"{type(exc).__name__}: {exc}"[:500], iso(datetime.now(UTC)), run_id),
            )
            return
        logger.info("research job for %s: supplement run %d finished (%s)", slug, run_id, status)

    def research_job(slug: str) -> None:
        backend = settings.research_backend
        conn = conn_factory()
        try:
            if backend != "local":
                if not _unclaimed_fallback(conn, slug):
                    _supplement(conn, slug)
                    _enqueue_for_worker(conn, slug, backend)
                    return
                backend = "local"
            try:
                run_id = start_run(conn, slug, backend=backend, trigger="schedule")
            except LeagueNotFound:
                logger.warning("research job: unknown league %r, skipped", slug)
                return
            except RunInProgress as exc:
                logger.info("research job for %s: %s, skipped", slug, exc)
                return
            try:
                client = _client(settings, client_factory)
                try:
                    deps = (
                        deps_factory(settings, backend)
                        if deps_factory is not None
                        else build_deps(settings, backend, client)
                    )
                    status = execute_run(conn, run_id, deps, settings)
                finally:
                    client.close()
            except Exception as exc:  # noqa: BLE001 - a failed run must not kill the job
                logger.exception("research job for %s: run %d failed", slug, run_id)
                error = f"{type(exc).__name__}: {exc}"
                conn.execute(
                    "UPDATE research_runs SET status='failed', error=?, finished_at=? "
                    "WHERE id=? AND status='running'",
                    (error[:500], iso(datetime.now(UTC)), run_id),
                )
                return
            logger.info("research job for %s: run %d finished (%s)", slug, run_id, status)
            league = leagues.get_league(conn, slug)
            if league is not None:
                client = _client(settings, client_factory)
                try:
                    _alert(conn, client, league)
                except Exception:  # noqa: BLE001 - alerts must not mark a good run failed
                    logger.exception("research job for %s: alert failed", slug)
                finally:
                    client.close()
        finally:
            conn.close()

    return {
        "league_sync": league_sync_job,
        "ninja_snapshot": ninja_snapshot_job,
        "prices": prices_job,
        "research": research_job,
    }
