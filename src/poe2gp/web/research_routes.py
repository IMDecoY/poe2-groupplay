"""Research admin UI (runs list, run-now, run detail with live events) and the backtest page."""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
import threading
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from poe2gp import db, kb
from poe2gp.auth import User, csrf_protect, require_admin, require_user
from poe2gp.config import Settings
from poe2gp.links import ninja_builds_url
from poe2gp.research import backtest as backtest_mod
from poe2gp.research import deps as deps_mod
from poe2gp.research import pipeline
from poe2gp.web import research_view as view
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

router = APIRouter()

EVENT_LIMIT = 200
RUN_LIMIT = 50
MAX_FETCHES_CAP = 500
ACTIVE_STATUSES = ("queued", "running")


def _stats(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _parse_seed_urls(raw: str | None) -> list[str]:
    try:
        data = json.loads(raw or "[]")
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _run_view(row: sqlite3.Row) -> dict[str, Any]:
    stats = _stats(row["stats_json"])
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "mode": row["mode"],
        "backend": row["backend"],
        "trigger": row["trigger"],
        "status": row["status"],
        "seed_urls": _parse_seed_urls(row["seed_urls_json"]),
        "stats": {
            "fetched": stats.get("fetched", 0),
            "relevant": stats.get("docs_relevant", 0),
            "items": stats.get("items", 0),
            "new": stats.get("new_entities", 0),
        },
    }


def _list_runs(conn: sqlite3.Connection, league_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM research_runs WHERE league_id = ? ORDER BY id DESC LIMIT ?",
        (league_id, RUN_LIMIT),
    ).fetchall()
    return [_run_view(r) for r in rows]


def _get_run(conn: sqlite3.Connection, league: sqlite3.Row, run_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM research_runs WHERE id = ? AND league_id = ?", (run_id, league["id"])
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return row


def _events(conn: sqlite3.Connection, run_id: int) -> list[sqlite3.Row]:
    rows = conn.execute(
        "SELECT ts, stage, level, message FROM research_run_events "
        "WHERE run_id = ? ORDER BY id DESC LIMIT ?",
        (run_id, EVENT_LIMIT),
    ).fetchall()
    return list(reversed(rows))


def _index_ctx(
    conn: sqlite3.Connection, league: sqlite3.Row, settings: Settings, **extra: Any
) -> dict[str, Any]:
    runs = _list_runs(conn, league["id"])
    last = conn.execute(
        "SELECT * FROM research_runs WHERE league_id = ? ORDER BY id DESC LIMIT 1", (league["id"],)
    ).fetchone()
    return {
        "runs": runs,
        "backends": pipeline.BACKENDS,
        "modes": pipeline.MODES,
        "default_fetches": settings.research_max_fetches,
        "default_backend": settings.research_backend,
        "go": view.go_ctx(conn, league, settings),
        "last_run": last,
        "last_summary": view.summary_view(conn, league, last) if last is not None else None,
        "sources": view.sources_view(settings),
        **extra,
    }


@router.get("/l/{slug}/research", response_class=HTMLResponse)
def research_index(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_admin),
    league: sqlite3.Row = Depends(league_dep),
) -> Response:
    ctx = _index_ctx(conn, league, request.app.state.settings, error=None)
    return render(request, "research.html", ctx, league=league)


def _make_deps(request: Request, settings: Settings, backend: str) -> pipeline.Deps:
    factory = getattr(request.app.state, "deps_factory", None)
    if factory is not None:
        built: pipeline.Deps = factory(settings, backend)
        return built
    return deps_mod.build_deps(settings, backend, deps_mod.make_http_client(settings))


def _execute_in_thread(settings: Settings, run_id: int, run_deps: pipeline.Deps) -> None:
    conn = db.connect(settings.db_path)
    try:
        pipeline.execute_run(conn, run_id, run_deps, settings)
    except Exception:  # noqa: BLE001 - thread boundary: log, never propagate
        logger.exception("research run %d crashed in worker thread", run_id)
    finally:
        conn.close()


@router.post("/l/{slug}/research/run", response_model=None)
def research_run(
    request: Request,
    backend: str = Form("local"),
    mode: str = Form("normal"),
    max_fetches: str = Form(""),
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_admin),
    _csrf: None = Depends(csrf_protect),
    league: sqlite3.Row = Depends(league_dep),
) -> Response:
    settings: Settings = request.app.state.settings
    error: str | None = None
    if backend not in pipeline.BACKENDS or mode not in pipeline.MODES:
        error = "Invalid backend or mode."
    fetches: int | None = None
    if error is None and max_fetches.strip():
        try:
            fetches = int(max_fetches)
        except ValueError:
            error = "Max fetches must be a number."
        else:
            if not 1 <= fetches <= MAX_FETCHES_CAP:
                error = f"Max fetches must be between 1 and {MAX_FETCHES_CAP}."
    run_id = 0
    queued = False
    if error is None and backend != "local":
        with db.transaction(conn):  # expire 24 h-old queued runs so they cannot block forever
            pipeline.sweep_stale_runs(conn)
        busy = conn.execute(
            "SELECT id FROM research_runs WHERE league_id = ? AND status IN ('queued', 'running')",
            (league["id"],),
        ).fetchone()
        if busy is not None:
            error = pipeline._in_progress_message(conn)
            status_code = 409
        else:
            cur = conn.execute(
                "INSERT INTO research_runs (league_id, mode, backend, trigger, status) "
                "VALUES (?, ?, ?, 'manual', 'queued')",
                (league["id"], mode, backend),
            )
            run_id = int(cur.lastrowid or 0)
            queued = True
            status_code = 303
            logger.info("research run %d queued for worker (backend %s)", run_id, backend)
    if error is None and not queued:
        try:
            run_id = pipeline.start_run(
                conn, league["slug"], mode=mode, backend=backend, trigger="manual"
            )
        except pipeline.RunInProgress as exc:
            error = str(exc)
            status_code = 409
        else:
            status_code = 200
    elif error is not None and not queued:
        status_code = 400
    if error is not None:
        ctx = _index_ctx(conn, league, settings, error=error)
        return render(request, "research.html", ctx, status_code=status_code, league=league)
    if queued:
        return RedirectResponse(f"/l/{league['slug']}/research", status_code=303)

    run_settings = (
        dataclasses.replace(settings, research_max_fetches=fetches)
        if fetches is not None
        else settings
    )
    return _launch_local_run(request, run_settings, league, run_id)


def _launch_local_run(
    request: Request, settings: Settings, league: sqlite3.Row, run_id: int
) -> Response:
    """Build worker deps for a started local run, start the worker thread, redirect to it."""
    try:
        run_deps = _make_deps(request, settings, "local")
    except Exception as exc:  # noqa: BLE001 - mark the run failed instead of leaving it running
        logger.exception("could not build deps for research run %d", run_id)
        conn = db.connect(settings.db_path)
        try:
            conn.execute(
                "UPDATE research_runs SET status = 'failed', finished_at = strftime("
                "'%Y-%m-%dT%H:%M:%SZ','now'), error = ? WHERE id = ?",
                (f"{type(exc).__name__}: {exc}", run_id),
            )
        finally:
            conn.close()
        raise HTTPException(status_code=500, detail="Could not start the research run") from exc
    thread = threading.Thread(
        target=_execute_in_thread,
        args=(settings, run_id, run_deps),
        name=f"research-run-{run_id}",
        daemon=True,
    )
    threads: list[threading.Thread] | None = getattr(request.app.state, "research_threads", None)
    if threads is None:
        threads = []
        request.app.state.research_threads = threads
    threads.append(thread)
    thread.start()
    return RedirectResponse(f"/l/{league['slug']}/research/runs/{run_id}", status_code=303)


@router.post("/l/{slug}/research/links", response_model=None)
def research_links(
    request: Request,
    urls: str = Form(""),
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_admin),
    _csrf: None = Depends(csrf_protect),
    league: sqlite3.Row = Depends(league_dep),
) -> Response:
    settings: Settings = request.app.state.settings
    seeds = [line.strip() for line in urls.splitlines() if line.strip()]
    status_code = 400
    if not seeds:
        error = "Enter at least one link."
    else:
        try:
            run_id = pipeline.start_run(
                conn,
                league["slug"],
                mode="normal",
                backend="local",
                trigger="manual",
                seed_urls=seeds,
            )
        except pipeline.RunInProgress as exc:
            status_code = 409
            error = str(exc)
            run_id = 0
        except ValueError as exc:
            status_code = 400
            error = str(exc)
            run_id = 0
        else:
            status_code = 200
            error = None
    if error is not None:
        ctx = _index_ctx(conn, league, settings, error=error)
        return render(request, "research.html", ctx, status_code=status_code, league=league)
    logger.info("link run %d queued for worker (%d seed URLs)", run_id, len(seeds))
    return _launch_local_run(request, settings, league, run_id)


def _run_ctx(
    conn: sqlite3.Connection, run: sqlite3.Row, league: sqlite3.Row, settings: Settings
) -> dict[str, Any]:
    progress = view.progress_view(conn, run, settings)
    summary = view.summary_view(conn, league, run)
    return {
        "run": _run_view(run),
        "progress": progress,
        "summary": summary,
        "state_key": f"{run['status']}:{progress['current'] or ''}",
        "announce": view.announce_text(run["status"], progress, summary),
        "run_error": run["error"],
        "cancel_requested": bool(run["cancel_requested"]),
        "active": run["status"] in ACTIVE_STATUSES,
        "events": _events(conn, run["id"]),
        "report_md": run["report_md"],
    }


@router.get("/l/{slug}/research/runs/{run_id}", response_class=HTMLResponse)
def research_run_page(
    run_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_admin),
    league: sqlite3.Row = Depends(league_dep),
) -> Response:
    with db.transaction(conn):  # a dead run must not show "running" forever
        pipeline.sweep_stale_runs(conn)
    run = _get_run(conn, league, run_id)
    ctx = _run_ctx(conn, run, league, request.app.state.settings)
    return render(request, "research_run.html", ctx, league=league)


@router.get("/l/{slug}/research/runs/{run_id}/events", response_class=HTMLResponse)
def research_run_events(
    run_id: int,
    request: Request,
    seen: str = "",
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_admin),
    league: sqlite3.Row = Depends(league_dep),
) -> Response:
    with db.transaction(conn):  # a dead run must not show "running" forever
        pipeline.sweep_stale_runs(conn)
    run = _get_run(conn, league, run_id)
    ctx = _run_ctx(conn, run, league, request.app.state.settings)
    ctx["oob"] = seen != ctx["state_key"]  # re-announce only when status/stage changed
    return render(request, "_research_events.html", ctx, league=league)


@router.post("/l/{slug}/research/runs/{run_id}/cancel", response_model=None)
def research_run_cancel(
    run_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_admin),
    _csrf: None = Depends(csrf_protect),
    league: sqlite3.Row = Depends(league_dep),
) -> Response:
    run = _get_run(conn, league, run_id)
    if run["status"] == "queued":
        cur = conn.execute(
            "UPDATE research_runs SET status = 'cancelled', finished_at = ? "
            "WHERE id = ? AND status = 'queued'",
            (kb.now_iso(), run_id),
        )
        if cur.rowcount:
            logger.info("cancelled queued research run %d", run_id)
    elif run["status"] == "running":
        conn.execute("UPDATE research_runs SET cancel_requested = 1 WHERE id = ?", (run_id,))
        logger.info("cancel requested for research run %d", run_id)
    return RedirectResponse(f"/l/{league['slug']}/research/runs/{run_id}", status_code=303)


@router.get("/l/{slug}/backtest", response_class=HTMLResponse)
def backtest_page(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_user),
    league: sqlite3.Row = Depends(league_dep),
) -> Response:
    try:
        rows = backtest_mod.compute_backtest(conn, league["id"])
        error: str | None = None
    except ValueError as exc:
        rows = []
        error = str(exc)
    tm_links: list[tuple[str, str]] = []
    if league["ninja_url"]:
        tm_links = [
            (w, ninja_builds_url(league["ninja_url"], timemachine=w))
            for w in ("week-1", "week-2", "week-4")
        ]
    logger.debug("backtest league=%s rows=%d error=%s", league["slug"], len(rows), error)
    return render(
        request,
        "backtest.html",
        {"rows": rows, "error": error, "tm_links": tm_links},
        league=league,
    )
