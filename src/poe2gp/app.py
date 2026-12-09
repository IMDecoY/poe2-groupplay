from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from poe2gp import auth, checklists, db
from poe2gp.config import Settings, load_settings
from poe2gp.db import init_db
from poe2gp.jobs import make_jobs
from poe2gp.scheduler import Scheduler

logger = logging.getLogger(__name__)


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
        finally:
            seed_conn.close()
        cfg: Settings = app.state.settings
        scheduler: Scheduler | None = None
        task: asyncio.Task[None] | None = None
        if cfg.schedule != "off":

            def conn_factory() -> sqlite3.Connection:
                return db.connect(cfg.db_path)

            scheduler = Scheduler(
                conn_factory=conn_factory,
                preset=cfg.schedule,
                jobs=make_jobs(cfg, conn_factory, lambda: httpx.Client(timeout=20)),
                clock=lambda: datetime.now(UTC),
                sleep=asyncio.sleep,
            )
            task = asyncio.create_task(scheduler.run_forever())
            logger.info("scheduler started (preset %s)", cfg.schedule)
        app.state.scheduler = scheduler
        try:
            yield
        finally:
            if scheduler is not None and task is not None:
                scheduler.stop()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(
        title="poe2gp",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings

    templates_dir = Path(__file__).parent / "templates"
    from fastapi.templating import Jinja2Templates

    app.state.templates = Jinja2Templates(directory=str(templates_dir))

    def _safe_href(value: object) -> str:
        text = str(value or "")
        return text if text.lower().startswith(("http://", "https://")) else "#"

    app.state.templates.env.filters["safe_href"] = _safe_href

    static_dir = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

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
        edit_routes,
        league_routes,
        mechanics_routes,
        methods_routes,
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
    app.include_router(mechanics_routes.router)
    app.include_router(edit_routes.router)
    for extra in (
        research_routes,
        worker_routes,
        roster_routes,
        sessions_routes,
        checklists_routes,
        trends_routes,
    ):
        app.include_router(extra.router)

    logger.info("poe2gp app created")
    return app
