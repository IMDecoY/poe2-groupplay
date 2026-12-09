"""Roster routes: groups, members, characters and gear checklists."""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from poe2gp import kb, tracker
from poe2gp.auth import User, csrf_protect, require_user
from poe2gp.links import item_trade_url, poe2db_url
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

router = APIRouter()

MIN_LEVEL = 1
MAX_LEVEL = 100

ROLE_OPTIONS: tuple[str, ...] = (
    "carry",
    "aurabot",
    "culler",
    "curse",
    "banner",
    "support",
    "flex",
    "solo",
)


def _group_or_404(conn: sqlite3.Connection, group_id: int, league: sqlite3.Row) -> dict[str, Any]:
    group = tracker.get_group(conn, group_id)
    if group is None or int(group["league_id"]) != int(league["id"]):
        raise HTTPException(status_code=404, detail="Group not found")
    return group


def _require_group_access(group: dict[str, Any], user: User) -> None:
    member_ids = {int(m["user_id"]) for m in group["members"]}
    if user.is_admin or user.id in member_ids:
        return
    raise HTTPException(status_code=403, detail="Not a member of this group")


def _can_manage(group: dict[str, Any], user: User) -> bool:
    return user.is_admin or any(
        int(m["user_id"]) == user.id and m["role_in_group"] == "owner" for m in group["members"]
    )


def _parse_level(raw: str) -> int | None:
    text = raw.strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError:
        raise HTTPException(status_code=422, detail="Level must be a whole number") from None
    if not MIN_LEVEL <= value <= MAX_LEVEL:
        raise HTTPException(
            status_code=422, detail=f"Level must be between {MIN_LEVEL} and {MAX_LEVEL}"
        )
    return value


def _parse_build(conn: sqlite3.Connection, raw: str, league: sqlite3.Row) -> int | None:
    text = raw.strip()
    if not text:
        return None
    if not text.isdigit():
        raise HTTPException(status_code=422, detail="Invalid build")
    build = kb.get_build(conn, int(text))
    if build is None or int(build["league_id"]) != int(league["id"]):
        raise HTTPException(status_code=404, detail="Build not found")
    return int(text)


def _char_or_404(conn: sqlite3.Connection, char_id: int, league: sqlite3.Row) -> dict[str, Any]:
    char = tracker.get_character(conn, char_id)
    if char is None or int(char["league_id"]) != int(league["id"]):
        raise HTTPException(status_code=404, detail="Character not found")
    return char


def _require_char_access(char: dict[str, Any], user: User) -> None:
    if user.is_admin or int(char["user_id"]) == user.id:
        return
    raise HTTPException(status_code=403, detail="Not your character")


def _role_coverage(group: dict[str, Any], method: dict[str, Any] | None) -> list[dict[str, Any]]:
    if method is None:
        return []
    counts = Counter(str(c["role"]) for c in group["characters"])
    return [
        {"role": str(r["role"]), "have": counts.get(str(r["role"]), 0), "need": int(r["count"])}
        for r in method["roles"]
    ]


@router.get("/l/{slug}/group")
def group_list_page(
    request: Request,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    groups = tracker.groups_for_user(conn, int(league["id"]), user.id)
    logger.debug("group list league=%s user=%d -> %d groups", league["slug"], user.id, len(groups))
    return render(request, "group.html", {"groups": groups}, league=league)


@router.get("/l/{slug}/group/{group_id}")
def group_page(
    request: Request,
    group_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    method: int | None = Query(None),
) -> HTMLResponse:
    group = _group_or_404(conn, group_id, league)
    _require_group_access(group, user)
    farm_method = None
    coverage: list[dict[str, Any]] = []
    if method is not None:
        farm_method = kb.get_method(conn, method)
        if farm_method is None or int(farm_method["league_id"]) != int(league["id"]):
            farm_method = None
        else:
            coverage = _role_coverage(group, farm_method)
    methods = kb.list_methods(conn, int(league["id"]))
    builds = kb.list_builds(conn, int(league["id"]))
    logger.debug("group page league=%s group=%d coverage=%s", league["slug"], group_id, coverage)
    return render(
        request,
        "group.html",
        {
            "group": group,
            "methods_builds": builds,
            "coverage": coverage,
            "coverage_text": ", ".join(f"{c['role']} {c['have']}/{c['need']}" for c in coverage),
            "methods": methods,
            "method": method,
            "can_manage": _can_manage(group, user),
        },
        league=league,
    )


@router.post("/l/{slug}/group", dependencies=[Depends(csrf_protect)])
def create_group(
    request: Request,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    name: str = Form(""),
    member_username: str = Form(""),
) -> RedirectResponse:
    name = name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Group name is required")
    try:
        group_id = tracker.create_group(conn, int(league["id"]), name, user.id)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Group name already exists") from None
    if member_username.strip() and user.is_admin:
        target = conn.execute(
            "SELECT id FROM users WHERE username = ?", (member_username.strip(),)
        ).fetchone()
        if target is not None:
            tracker.add_member(conn, group_id, int(target["id"]))
    logger.debug("group created league=%s group=%d by user=%d", league["slug"], group_id, user.id)
    return RedirectResponse(f"/l/{league['slug']}/group/{group_id}", status_code=303)


@router.post("/l/{slug}/group/{group_id}/members", dependencies=[Depends(csrf_protect)])
def add_member(
    request: Request,
    group_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    username: str = Form(""),
) -> RedirectResponse:
    group = _group_or_404(conn, group_id, league)
    if not _can_manage(group, user):  # before any user lookup: no username enumeration
        raise HTTPException(status_code=403, detail="Only the group owner or an admin can do this")
    target = conn.execute("SELECT id FROM users WHERE username = ?", (username.strip(),)).fetchone()
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    tracker.add_member(conn, group_id, int(target["id"]))
    logger.debug("user %s added to group %d", username, group_id)
    return RedirectResponse(f"/l/{league['slug']}/group/{group_id}", status_code=303)


@router.post("/l/{slug}/group/{group_id}/characters", dependencies=[Depends(csrf_protect)])
def add_character(
    request: Request,
    group_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    name: str = Form(""),
    class_name: str = Form(""),
    ascendancy: str = Form(""),
    level: str = Form(""),
    role: str = Form("flex"),
    build_id: str = Form(""),
) -> RedirectResponse:
    group = _group_or_404(conn, group_id, league)
    _require_group_access(group, user)
    name = name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Character name is required")
    build_pk = _parse_build(conn, build_id, league)
    level_val = _parse_level(level)
    try:
        char_id = tracker.create_character(
            conn,
            user.id,
            int(league["id"]),
            name=name,
            class_name=class_name.strip() or None,
            ascendancy=ascendancy.strip() or None,
            level=level_val,
            role=role if role in ROLE_OPTIONS else "flex",
            build_id=build_pk,
            group_id=group_id,
        )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Character name already exists") from None
    logger.debug("character %d added to group %d", char_id, group_id)
    return RedirectResponse(f"/l/{league['slug']}/group/{group_id}", status_code=303)


@router.get("/l/{slug}/characters/{char_id}")
def character_page(
    request: Request,
    char_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    char = _char_or_404(conn, char_id, league)
    _require_char_access(char, user)
    trade_id = league["trade_id"] or league["name"]
    items = [
        {
            **item,
            "trade_url": item_trade_url(
                trade_id, item["item_name"], kind=item["kind"], base_type=item.get("base_type")
            ),
            "poe2db_url": poe2db_url(item["item_name"]),
        }
        for item in tracker.gear_checklist(conn, char_id)
    ]
    logger.debug("character page league=%s char=%d items=%d", league["slug"], char_id, len(items))
    return render(
        request,
        "character.html",
        {
            "char": char,
            "items": items,
            "roles": ROLE_OPTIONS,
            "builds": kb.list_builds(conn, int(league["id"])),
        },
        league=league,
    )


@router.post("/l/{slug}/characters/{char_id}", dependencies=[Depends(csrf_protect)])
def edit_character(
    request: Request,
    char_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    name: str = Form(""),
    class_name: str = Form(""),
    ascendancy: str = Form(""),
    level: str = Form(""),
    role: str = Form("flex"),
    build_id: str = Form(""),
) -> RedirectResponse:
    char = _char_or_404(conn, char_id, league)
    _require_char_access(char, user)
    name = name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Character name is required")
    if role not in ROLE_OPTIONS:
        raise HTTPException(status_code=422, detail="Unknown role")
    level_val = _parse_level(level)
    build_pk = _parse_build(conn, build_id, league)
    try:
        tracker.update_character(
            conn,
            char_id,
            name=name,
            class_name=class_name.strip() or None,
            ascendancy=ascendancy.strip() or None,
            level=level_val,
            role=role,
            build_id=build_pk,
        )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Character name already exists") from None
    logger.debug("character %d edited by user %d", char_id, user.id)
    return RedirectResponse(f"/l/{league['slug']}/characters/{char_id}", status_code=303)


def _gear_checkbox_html(slug: str, char_id: int, item_id: int, have: bool) -> str:
    target = "0" if have else "1"
    checked = " checked" if have else ""
    return (
        f'<input type="checkbox" name="have" value="{target}"{checked}'
        f' hx-post="/l/{slug}/characters/{char_id}/gear/{item_id}"'
        f' hx-swap="outerHTML" hx-vals=\'{{"have": "{target}"}}\'>'
    )


@router.post("/l/{slug}/characters/{char_id}/gear/{item_id}", dependencies=[Depends(csrf_protect)])
def toggle_gear(
    request: Request,
    char_id: int,
    item_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    have: str = Form(""),
) -> Response:
    char = _char_or_404(conn, char_id, league)
    _require_char_access(char, user)
    owned = conn.execute(
        "SELECT 1 FROM build_items WHERE id = ? AND build_id = ?", (item_id, char["build_id"])
    ).fetchone()
    if char["build_id"] is None or owned is None:
        raise HTTPException(status_code=404, detail="Item not found for this character's build")
    row = conn.execute(
        "SELECT have FROM character_gear WHERE character_id = ? AND build_item_id = ?",
        (char_id, item_id),
    ).fetchone()
    current = bool(row and row["have"])
    new_have = (have == "1") if have in ("0", "1") else not current
    tracker.set_gear(conn, char_id, item_id, new_have)
    logger.debug("gear toggle char=%d item=%d -> %s", char_id, item_id, new_have)
    if request.headers.get("hx-request"):
        return HTMLResponse(
            _gear_checkbox_html(league["slug"], char_id, item_id, new_have), status_code=200
        )
    return RedirectResponse(f"/l/{league['slug']}/characters/{char_id}", status_code=303)
