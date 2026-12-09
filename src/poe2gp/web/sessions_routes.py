"""Farm session log: record sessions, valued loot, div/hour charts per method and player."""

from __future__ import annotations

import logging
import math
import sqlite3
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from poe2gp import charts, farmlog, kb, prices, tracker
from poe2gp.auth import User, csrf_protect, require_user
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_LOOT_CHARS = 8000
MAX_LOOT_LINES = 200
MAX_DURATION_MIN = 7 * 24 * 60
MAX_VALUE = 1e9
SESSION_LIMIT = 100


def _group_or_404(conn: sqlite3.Connection, group_id: int, league: Any) -> dict[str, Any]:
    group = tracker.get_group(conn, group_id)
    if group is None or int(group["league_id"]) != int(league["id"]):
        raise HTTPException(status_code=404, detail="Group not found")
    return group


def _require_member(group: dict[str, Any], user: User) -> None:
    if user.is_admin or user.id in {int(m["user_id"]) for m in group["members"]}:
        return
    raise HTTPException(status_code=403, detail="Not a member of this group")


class _FormError(ValueError):
    """User-facing validation error for the add-session form."""


def _opt_int(raw: str, name: str, lo: int, hi: int) -> int | None:
    text = raw.strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError as exc:
        raise _FormError(f"{name} must be a whole number") from exc
    if not lo <= value <= hi:
        raise _FormError(f"{name} must be between {lo} and {hi}")
    return value


def _opt_float(raw: str, name: str) -> float | None:
    text = raw.strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError as exc:
        raise _FormError(f"{name} must be a number") from exc
    if not math.isfinite(value) or not 0 <= value <= MAX_VALUE:
        raise _FormError(f"{name} must be between 0 and {MAX_VALUE:g}")
    return value


def _started_at(raw: str) -> str:
    text = raw.strip()
    if not text:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _FormError("Start time is not a valid date/time") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _loot(text: str) -> list[dict[str, Any]]:
    if len(text) > MAX_LOOT_CHARS:
        raise _FormError("Loot list is too long")
    lines = farmlog.parse_loot(text)
    if len(lines) > MAX_LOOT_LINES:
        raise _FormError(f"At most {MAX_LOOT_LINES} loot lines")
    for line in lines:
        values = [line["qty"]] + ([line["unit_value_div"]] if line["unit_value_div"] else [])
        if any(not math.isfinite(v) or v > MAX_VALUE for v in values):
            raise _FormError(f"Loot line {line['item']!r} has an unreasonable number")
        if len(line["item"]) > 200:
            raise _FormError("Loot item names are limited to 200 characters")
    return lines


def _page_context(
    conn: sqlite3.Connection,
    league: Any,
    group: dict[str, Any],
    *,
    form: dict[str, str] | None = None,
    error: str | None = None,
    notice: str | None = None,
) -> dict[str, Any]:
    league_id, group_id = int(league["id"]), int(group["id"])
    sessions = [
        dict(r)
        for r in conn.execute(
            """SELECT fs.id, fs.started_at, fs.duration_min, fs.maps_run, fs.party_size,
                      fs.total_value_div, fs.notes, fm.name AS method_name,
                      u.username AS player,
                      (SELECT COUNT(*) FROM farm_session_loot WHERE session_id = fs.id)
                          AS loot_count
               FROM farm_sessions fs
               LEFT JOIN farm_methods fm ON fm.id = fs.method_id
               LEFT JOIN users u ON u.id = fs.created_by
               WHERE fs.league_id = ? AND fs.group_id = ?
               ORDER BY fs.started_at DESC, fs.id DESC LIMIT ?""",
            (league_id, group_id, SESSION_LIMIT),
        )
    ]
    values = farmlog.session_values(conn, league_id, group_id)
    unpriced_names: set[str] = set()
    for sess in sessions:
        value = values.get(int(sess["id"]), {"total": 0.0, "unpriced": []})
        sess["total_value_div"] = value["total"]
        sess["unpriced"] = value["unpriced"]
        unpriced_names.update(value["unpriced"])
    by_method = farmlog.profit_per_hour(conn, league_id, group_id)
    by_player = farmlog.per_player(conn, league_id, group_id)
    method_chart = charts.bar_chart(
        [(str(r["label"]), round(float(r["div_per_hour"]), 3)) for r in by_method],
        title="Div per hour by method",
        y_label="div/h",
    )
    player_chart = charts.bar_chart(
        [(str(r["label"]), round(float(r["div_per_hour"]), 3)) for r in by_player],
        title="Div per hour by player",
        y_label="div/h",
    )
    return {
        "group": group,
        "methods": kb.list_methods(conn, league_id),
        "sessions": sessions,
        "by_method": by_method,
        "by_player": by_player,
        "method_chart": method_chart,
        "player_chart": player_chart,
        "unpriced": sorted(unpriced_names),
        "prices_stale": prices.is_stale(conn, league_id, datetime.now(UTC)),
        "form": form or {},
        "default_start": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M"),
        "error": error,
        "notice": notice,
    }


@router.get("/l/{slug}/group/{group_id}/sessions", response_class=HTMLResponse)
def sessions_page(
    request: Request,
    group_id: int,
    refreshed: int | None = Query(None, ge=0, le=100000),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    group = _group_or_404(conn, group_id, league)
    _require_member(group, user)
    notice = None
    if refreshed is not None:
        notice = (
            f"Refreshed {refreshed} prices."
            if refreshed
            else "Price refresh failed; cached prices were kept."
        )
    return render(
        request, "sessions.html", _page_context(conn, league, group, notice=notice), league=league
    )


@router.post("/l/{slug}/group/{group_id}/sessions", response_class=HTMLResponse)
def add_session_route(
    request: Request,
    group_id: int,
    method_id: str = Form(""),
    started_at: str = Form(""),
    duration_min: str = Form(""),
    maps_run: str = Form(""),
    party_size: str = Form(""),
    loot: str = Form(""),
    total_value_div: str = Form(""),
    notes: str = Form(""),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    group = _group_or_404(conn, group_id, league)
    _require_member(group, user)
    league_id = int(league["id"])
    raw = {
        "method_id": method_id,
        "started_at": started_at,
        "duration_min": duration_min,
        "maps_run": maps_run,
        "party_size": party_size,
        "loot": loot,
        "total_value_div": total_value_div,
        "notes": notes,
    }
    try:
        minutes = _opt_int(duration_min, "Duration", 1, MAX_DURATION_MIN)
        if minutes is None:
            raise _FormError("Duration (minutes) is required")
        method = _opt_int(method_id, "Method", 1, 2**62)
        if method is not None and (
            conn.execute(
                "SELECT 1 FROM farm_methods WHERE id = ? AND league_id = ?", (method, league_id)
            ).fetchone()
            is None
        ):
            raise _FormError("Unknown method")
        if len(notes) > 500:
            raise _FormError("Notes are limited to 500 characters")
        session_id = farmlog.add_session(
            conn,
            league_id=league_id,
            group_id=group_id,
            method_id=method,
            started_at=_started_at(started_at),
            duration_min=minutes,
            maps_run=_opt_int(maps_run, "Maps", 0, 10000),
            party_size=_opt_int(party_size, "Party size", 1, 6),
            notes=notes.strip() or None,
            created_by=user.id,
            loot=_loot(loot),
            total_value_div=_opt_float(total_value_div, "Total value"),
        )
    except _FormError as exc:
        return render(
            request,
            "sessions.html",
            _page_context(conn, league, group, form=raw, error=str(exc)),
            status_code=422,
            league=league,
        )
    logger.info("farm session %d added to group %d by user %d", session_id, group_id, user.id)
    return RedirectResponse(f"/l/{league['slug']}/group/{group_id}/sessions", status_code=303)


@router.post("/l/{slug}/group/{group_id}/sessions/prices")
def refresh_prices_route(
    request: Request,
    group_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    group = _group_or_404(conn, group_id, league)
    _require_member(group, user)
    factory = getattr(request.app.state, "http_client_factory", None)
    client: httpx.Client = factory() if factory is not None else httpx.Client(timeout=20)
    try:
        count = prices.refresh_prices(conn, client, dict(league), datetime.now(UTC))
    finally:
        client.close()
    logger.info("price refresh for league %s stored %d prices", league["slug"], count)
    return RedirectResponse(
        f"/l/{league['slug']}/group/{group_id}/sessions?refreshed={count}", status_code=303
    )
