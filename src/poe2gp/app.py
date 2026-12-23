from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from poe2gp import auth, checklists, db, planner_finder
from poe2gp.config import Settings, load_settings
from poe2gp.db import init_db
from poe2gp.jobs import make_jobs
from poe2gp.research import pipeline
from poe2gp.scheduler import Scheduler

logger = logging.getLogger(__name__)


class _NoSniff:
    """Pure-ASGI middleware: ``X-Content-Type-Options: nosniff`` on every HTTP response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"x-content-type-options"
                ]
                headers.append((b"x-content-type-options", b"nosniff"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_header)


class _Static(StaticFiles):
    """StaticFiles + a day of browser caching for the big per-version passive tree files."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if path.startswith("tree/") and response.status_code in (200, 304):
            response.headers["Cache-Control"] = "public, max-age=86400"
        return response


def create_app(settings: Settings | None = None) -> FastAPI:
    if settings is None:
        settings = load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        init_db(app.state.settings)
        auth.seed_admin(app.state.settings)
        seed_conn = db.connect(app.state.settings.db_path)
        try:
            checklists.seed_default_templates(seed_conn)
            with db.transaction(seed_conn):
                pipeline.sweep_interrupted_runs(seed_conn)
                planner_finder.sweep_stale_runs(seed_conn, startup=True)
        finally:
            seed_conn.close()
        cfg: Settings = app.state.settings
        scheduler: Scheduler | None = None
        task: asyncio.Task[None] | None = None
        if cfg.schedule != "off" or cfg.price_refresh:

            def conn_factory() -> sqlite3.Connection:
                return db.connect(cfg.db_path)

            jobs = make_jobs(cfg, conn_factory, lambda: httpx.Client(timeout=20))
            if cfg.schedule == "off":
                # Research and snapshots stay off, but prices still refresh by themselves.
                jobs = {name: fn for name, fn in jobs.items() if name == "prices"}
            if not cfg.price_refresh:
                jobs.pop("prices", None)
            scheduler = Scheduler(
                conn_factory=conn_factory,
                preset=cfg.schedule,
                jobs=jobs,
                clock=lambda: datetime.now(UTC),
                sleep=asyncio.sleep,
            )
            task = asyncio.create_task(scheduler.run_forever())
            logger.info("scheduler started (preset %s, jobs %s)", cfg.schedule, sorted(jobs))
        app.state.scheduler = scheduler
        try:
            yield
        finally:
            if scheduler is not None and task is not None:
                scheduler.stop()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            from poe2gp import pob_engine

            pob_engine.close_default()  # stop the PoB child process (no-op when never started)

    app = FastAPI(
        title="poe2gp",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    # compress anything >= 1 KB (pages, the ~540 KB passive-tree JSON); Starlette skips already
    # compressed types (webp, ...) and text/event-stream, so streaming and htmx swaps are unaffected
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(_NoSniff)

    templates_dir = Path(__file__).parent / "templates"
    from fastapi.templating import Jinja2Templates

    app.state.templates = Jinja2Templates(directory=str(templates_dir))

    def _safe_href(value: object) -> str:
        text = str(value or "")
        return text if text.lower().startswith(("http://", "https://")) else "#"

    app.state.templates.env.filters["safe_href"] = _safe_href

    def _trade_href(value: object) -> str:
        """Only https://www.pathofexile.com/ links (the trade site); anything else gives no link."""
        text = str(value or "").strip()
        parts = urlsplit(text)
        ok = (
            parts.scheme == "https"
            and parts.hostname == "www.pathofexile.com"
            and parts.port is None
            and "@" not in parts.netloc
            and parts.path.startswith("/")
            and text.isprintable()
        )
        return text if ok else ""

    app.state.templates.env.filters["trade_href"] = _trade_href
    from poe2gp import tree as passive_tree_data

    # cache-buster of the bundled passive-tree JSON (used by templates/_tree.html)
    app.state.templates.env.globals["tree_rev"] = passive_tree_data.compact_rev

    static_dir = Path(__file__).parent / "static"
    app.mount("/static", _Static(directory=str(static_dir)), name="static")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.exception_handler(auth.LoginRequired)
    async def login_required_handler(request: Request, exc: auth.LoginRequired) -> RedirectResponse:
        target = "/login"
        if request.method == "GET":
            path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            if auth.safe_next(path, "") not in ("", "/"):
                target = f"/login?next={quote(path, safe='')}"
        return RedirectResponse(target, status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ) -> HTMLResponse | JSONResponse:
        from poe2gp.web.deps import render

        message = "Page not found" if exc.status_code == 404 else str(exc.detail)
        return render(
            request,
            "error.html",
            {"status_code": exc.status_code, "message": message},
            status_code=exc.status_code,
        )

    from poe2gp.web import (
        auth_routes,
        builds_routes,
        checklists_routes,
        craft_routes,
        edit_routes,
        icons_routes,
        league_routes,
        mechanics_routes,
        methods_routes,
        planner_advisor_routes,
        planner_routes,
        pob_import_routes,
        research_routes,
        roster_routes,
        sessions_routes,
        trends_routes,
        worker_routes,
    )

    app.include_router(auth_routes.router)
    app.include_router(league_routes.router)
    app.include_router(methods_routes.router)
    app.include_router(builds_routes.router)
    app.include_router(pob_import_routes.router)
    app.include_router(mechanics_routes.router)
    app.include_router(edit_routes.router)
    app.include_router(icons_routes.router)
    for extra in (
        research_routes,
        worker_routes,
        roster_routes,
        sessions_routes,
        checklists_routes,
        trends_routes,
        craft_routes,
        planner_routes,
        planner_advisor_routes,
    ):
        app.include_router(extra.router)

    logger.info("poe2gp app created")
    return app
