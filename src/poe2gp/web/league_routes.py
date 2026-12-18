"""League overview, selector redirect and admin league management."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from poe2gp import kb, leagues, tracker, trends
from poe2gp.auth import User, csrf_protect, require_admin, require_user
from poe2gp.party import party_label
from poe2gp.research import playstyle
from poe2gp.web import research_view
from poe2gp.web.deps import LEAGUE_COOKIE, get_conn, league_dep, render, set_league_cookie

logger = logging.getLogger(__name__)

router = APIRouter()

_SECTION_RE = re.compile(r"[a-z0-9_-]{1,40}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?Z?)?")
_PATCH_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")
_EDITABLE_FIELDS = ("patch", "start_at", "end_at", "status")
_DATE_ONLY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATETIME_NO_TZ_RE = re.compile(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})(?::(\d{2}))?Z?")


def _normalize_date(value: str) -> str:
    """Normalize a timezone-less date to ``YYYY-MM-DDTHH:MM:SSZ`` (UTC assumed).

    ``2026-12-11`` -> ``2026-12-11T00:00:00Z``; ``2026-12-11T20:00`` ->
    ``2026-12-11T20:00:00Z``; values already carrying ``Z`` or a full
    ``HH:MM:SS`` pass through unchanged.
    """
    text = value.strip()
    if not text:
        return text
    if _DATE_ONLY_RE.fullmatch(text):
        return f"{text}T00:00:00Z"
    m = _DATETIME_NO_TZ_RE.fullmatch(text)
    if m and not text.endswith("Z"):
        return f"{m.group(1)}T{m.group(2)}:{m.group(3) or '00'}Z"
    return text


def _league_url(slug: str, section: str = "") -> str:
    base = f"/l/{quote(slug, safe='')}/"
    return base + section


@router.get("/")
def index(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_user),
) -> Response:
    league = None
    remembered = request.cookies.get(LEAGUE_COOKIE)
    if remembered:
        league = leagues.get_league(conn, remembered)
    if league is None:
        league = leagues.default_league(conn)
    if league is None:
        if user.is_admin:
            return RedirectResponse("/admin/leagues", status_code=303)
        raise HTTPException(status_code=404, detail="No leagues yet - ask an admin to sync them")
    return RedirectResponse(_league_url(league["slug"]), status_code=303)


@router.get("/leagues/select", dependencies=[Depends(require_user)])
def select_league(
    request: Request,
    slug: str = "",
    section: str = "",
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    league = leagues.get_league(conn, slug)
    if league is None:
        raise HTTPException(status_code=404, detail="League not found")
    target = _league_url(league["slug"], section if _SECTION_RE.fullmatch(section) else "")
    response = RedirectResponse(target, status_code=303)
    set_league_cookie(response, request, league["slug"])
    return response


def _count(conn: sqlite3.Connection, table: str, league_id: int) -> int:
    if table not in ("builds", "farm_methods", "mechanics_facts"):
        raise ValueError(table)
    extra = "" if table == "mechanics_facts" else " AND status != 'rejected'"
    if table == "farm_methods":
        # carry services are hidden from the overview by default (spec 2026-12-18)
        extra += " AND (participation IS NULL OR participation != 'service')"
    row = conn.execute(
        f"SELECT COUNT(*) FROM {table} WHERE league_id = ?{extra}", (league_id,)
    ).fetchone()
    return int(row[0])


LIVE_STATUSES = ("active", "carried-over")
HOME_ROLE_ORDER: tuple[str, ...] = ("carry", "aurabot", "culler", "support")
HOME_PANEL_SIZE = 5


def _best_farms(conn: sqlite3.Connection, league_id: int) -> list[dict[str, Any]]:
    """Top group-play farm methods of the league by confidence (live statuses only)."""
    archetypes = playstyle.method_archetypes(conn, league_id)
    methods = [
        m
        for m in kb.list_methods(conn, league_id)
        if m["status"] in LIVE_STATUSES and playstyle.is_group(m, archetypes.get(int(m["id"])))
    ]
    methods.sort(key=lambda m: (-float(m["confidence"] or 0.0), str(m["name"]).casefold()))
    return [
        {
            **m,
            "party_label": party_label(
                m.get("party_size_min"), m.get("party_size_max"), short=True
            ),
        }
        for m in methods[:HOME_PANEL_SIZE]
    ]


def _top_builds_by_role(
    conn: sqlite3.Connection, league_id: int, per_role: int = 2
) -> list[dict[str, Any]]:
    """[{role, builds: [top ``per_role`` by confidence]}] - core roles first, others after."""
    by_role: dict[str, list[dict[str, Any]]] = {}
    for b in kb.list_builds(conn, league_id):  # already confidence-ordered
        if b["status"] in LIVE_STATUSES:
            by_role.setdefault(str(b["role"]), []).append(b)
    order = [r for r in HOME_ROLE_ORDER if r in by_role]
    order += sorted(r for r in by_role if r not in HOME_ROLE_ORDER)
    return [{"role": r, "builds": by_role[r][:per_role]} for r in order]


def _emerging_watch(
    conn: sqlite3.Connection, league: sqlite3.Row, limit: int = HOME_PANEL_SIZE
) -> list[dict[str, Any]]:
    """Top emerging entities, topped up with watch entities (same data as the Emerging page)."""
    now = datetime.now(UTC)
    emerging = trends.emerging_entities(conn, league["id"], now)
    watch = trends.watch_entities(
        conn, league["id"], now, emerging_ids={(e["entity_type"], e["id"]) for e in emerging}
    )
    rows = [{**e, "kind": "emerging"} for e in emerging] + [{**e, "kind": "watch"} for e in watch]
    out = []
    for e in rows[:limit]:
        section = "methods" if e["entity_type"] == "method" else "builds"
        out.append(
            {
                **e,
                "url": f"/l/{league['slug']}/{section}/{e['id']}",
                "trend": f"{e['trend_score']:.1f}",
            }
        )
    return out


def _my_groups(
    conn: sqlite3.Connection, league_id: int, user_id: int, max_groups: int = 2
) -> list[dict[str, Any]]:
    """The user's groups with their characters and the last three farm sessions."""
    out: list[dict[str, Any]] = []
    for g in tracker.groups_for_user(conn, league_id, user_id)[:max_groups]:
        full = tracker.get_group(conn, int(g["id"])) or g
        sessions = conn.execute(
            "SELECT s.id, s.started_at, s.duration_min, s.total_value_div, m.name AS method_name"
            " FROM farm_sessions s LEFT JOIN farm_methods m ON m.id = s.method_id"
            " WHERE s.group_id = ? ORDER BY s.started_at DESC, s.id DESC LIMIT 3",
            (g["id"],),
        ).fetchall()
        out.append(
            {
                "id": g["id"],
                "name": g["name"],
                "member_count": g.get("member_count", len(full.get("members", []))),
                "characters": full.get("characters", []),
                "sessions": [dict(r) for r in sessions],
            }
        )
    return out


@router.get("/l/{slug}/", response_class=HTMLResponse, dependencies=[Depends(require_user)])
def league_home(
    request: Request,
    league: sqlite3.Row = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_user),
):
    league_id = int(league["id"])
    run = None
    if user.is_admin:
        run = conn.execute(
            "SELECT * FROM research_runs WHERE league_id = ? ORDER BY id DESC LIMIT 1",
            (league_id,),
        ).fetchone()
    ctx = {
        "counts": {
            "methods": _count(conn, "farm_methods", league_id),
            "builds": _count(conn, "builds", league_id),
        },
        "run": run,
        "go": research_view.go_ctx(conn, league, request.app.state.settings)
        if user.is_admin
        else None,
        "run_summary": research_view.summary_view(conn, league, run) if run is not None else None,
        "farms": _best_farms(conn, league_id),
        "role_builds": _top_builds_by_role(conn, league_id),
        "hot": _emerging_watch(conn, league),
        "groups": _my_groups(conn, league_id, user.id),
    }
    return render(request, "league_home.html", ctx, league=league)


# --------------------------------------------------------------------------- admin


def _http_client(request: Request) -> httpx.Client:
    factory: Callable[[], httpx.Client] | None = getattr(
        request.app.state, "http_client_factory", None
    )
    if factory is not None:
        return factory()
    return httpx.Client(
        headers={"User-Agent": leagues.USER_AGENT},
        timeout=leagues.TIMEOUT,
        follow_redirects=True,
    )


def _admin_page(
    request: Request,
    conn: sqlite3.Connection,
    *,
    message: str | None = None,
    error: str | None = None,
    result: dict[str, Any] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "admin_leagues.html",
        {
            "all_leagues": leagues.list_leagues(conn),
            "message": message,
            "error": error,
            "result": result,
        },
        status_code=status_code,
    )


@router.get("/admin/leagues", response_class=HTMLResponse)
def admin_leagues(
    request: Request,
    _: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
):
    return _admin_page(request, conn)


@router.post("/admin/leagues", dependencies=[Depends(csrf_protect)])
def admin_edit_league(
    request: Request,
    _: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
    slug: str = Form(""),
    patch: str = Form(""),
    start_at: str = Form(""),
    end_at: str = Form(""),
    status: str = Form(""),
):
    league = leagues.get_league(conn, slug)
    if league is None:
        raise HTTPException(status_code=404, detail="League not found")
    form = {"patch": patch, "start_at": start_at, "end_at": end_at, "status": status}
    form = {name: (value or "").strip() for name, value in form.items()}
    problem = None
    if form["patch"] and not _PATCH_RE.fullmatch(form["patch"]):
        problem = "Invalid patch value."
    elif form["start_at"] and not _DATE_RE.fullmatch(form["start_at"]):
        problem = "Start must look like 2026-12-11 or 2026-12-11T20:00:00Z."
    elif form["end_at"] and not _DATE_RE.fullmatch(form["end_at"]):
        problem = "End must look like 2026-12-11 or 2026-12-11T20:00:00Z."
    elif form["status"] not in leagues.VALID_STATUS:
        problem = "Status is required (current, upcoming, or legacy)."
    if problem:
        return _admin_page(request, conn, error=problem, status_code=400)
    # An explicit empty form field clears the column (set NULL); values are
    # normalized to YYYY-MM-DDTHH:MM:SSZ UTC before storing. ``status`` is a
    # NOT NULL column, so it is never cleared.
    clear = frozenset(name for name, value in form.items() if not value and name != "status")
    values = {name: (_normalize_date(value) or None) for name, value in form.items()}
    leagues.update_league(conn, slug, clear=clear, **values)
    return _admin_page(request, conn, message=f"Updated {league['name']}.")


@router.post("/admin/leagues/sync", dependencies=[Depends(csrf_protect)])
def admin_sync_leagues(
    request: Request,
    _: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
):
    with _http_client(request) as client:
        result = leagues.sync_leagues(conn, client)
    leagues.seed_upcoming(conn)
    if result.get("error"):
        return _admin_page(
            request, conn, error=f"Sync failed (existing leagues kept): {result['error']}"
        )
    return _admin_page(
        request,
        conn,
        message=f"Sync done: {result['added']} added, {result['updated']} updated.",
    )


@router.post("/admin/leagues/copy-forward", dependencies=[Depends(csrf_protect)])
def admin_copy_forward(
    request: Request,
    _: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
    from_slug: str = Form(""),
    to_slug: str = Form(""),
):
    src = leagues.get_league(conn, from_slug)
    dst = leagues.get_league(conn, to_slug)
    if src is None or dst is None:
        return _admin_page(request, conn, error="Pick both leagues.", status_code=400)
    if src["id"] == dst["id"]:
        return _admin_page(
            request, conn, error="Source and target league must differ.", status_code=400
        )
    counts = kb.copy_forward(conn, src["id"], dst["id"])
    logger.info("Copy-forward %s -> %s: %s", src["slug"], dst["slug"], counts)
    return _admin_page(
        request,
        conn,
        message=f"Copied {src['name']} to {dst['name']}.",
        result={"from": src["name"], "to": dst["name"], **counts},
    )
