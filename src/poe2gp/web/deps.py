"""Shared web helpers.

Contract:
- ``get_conn``: per-request sqlite connection dependency (wraps ``poe2gp.db.get_conn``).
- ``league_dep(slug, conn)``: dependency for ``/l/{slug}/...`` routes -> league row, 404 if
  unknown; the slug is remembered in the ``league`` cookie by ``render``.
- ``render(request, template, ctx, *, status_code=200, league=None)``: TemplateResponse that
  always injects ``user`` (auth.current_user), ``csrf_token``, ``leagues`` (leagues.list_leagues),
  ``league`` (the current league row or None) and ``section`` (first path segment after
  ``/l/{slug}/``) so ``base.html`` can draw the nav + selector. When ``league`` is given the
  ``league`` cookie (1 year, SameSite=Lax) is set.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from poe2gp import auth, db, leagues

__all__ = [
    "LEAGUE_COOKIE",
    "base_context",
    "get_conn",
    "league_dep",
    "render",
    "set_league_cookie",
]

LEAGUE_COOKIE = "league"
_LEAGUE_COOKIE_MAX_AGE = 365 * 86400
_SECTION_RE = re.compile(r"^/l/[^/]+/([a-z0-9_-]+)")


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    yield from db.get_conn(request)


def league_dep(slug: str, request: Request, conn: sqlite3.Connection = Depends(get_conn)) -> Any:
    league = leagues.get_league(conn, slug)
    if league is None:
        raise HTTPException(status_code=404, detail="League not found")
    return league


def set_league_cookie(response: Response, request: Request, slug: str) -> None:
    response.set_cookie(
        LEAGUE_COOKIE,
        slug,
        max_age=_LEAGUE_COOKIE_MAX_AGE,
        samesite="lax",
        secure=auth.is_secure(request),
        path="/",
    )


def base_context(request: Request, league: sqlite3.Row | None = None) -> dict[str, Any]:
    user = auth.current_user(request)
    league_rows: list[sqlite3.Row] = []
    if user is not None:
        conn = db.connect(request.app.state.settings.db_path)
        try:
            league_rows = leagues.list_leagues(conn)
        finally:
            conn.close()
    match = _SECTION_RE.match(request.url.path)
    return {
        "user": user,
        "csrf_token": auth.csrf_token(request),
        "leagues": league_rows,
        "league": league,
        "section": match.group(1) if match else "",
    }


def render(
    request: Request,
    template: str,
    ctx: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    league: sqlite3.Row | None = None,
) -> HTMLResponse:
    context = base_context(request, league)
    context.update(ctx or {})
    response = request.app.state.templates.TemplateResponse(
        request, template, context, status_code=status_code
    )
    if league is not None:
        set_league_cookie(response, request, league["slug"])
    auth.set_anon_csrf_cookie(response, request)
    return response  # type: ignore[no-any-return]
