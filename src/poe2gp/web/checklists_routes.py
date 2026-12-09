"""Checklist routes: per-group grids for members and template admin pages."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from poe2gp import checklists, tracker
from poe2gp.auth import User, csrf_protect, iso, require_admin, require_user, utcnow
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

router = APIRouter()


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


@router.get("/l/{slug}/group/{group_id}/checklists")
def group_checklists_page(
    request: Request,
    group_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    group = _group_or_404(conn, group_id, league)
    _require_group_access(group, user)
    grids: list[dict[str, Any]] = []
    for template in checklists.list_templates(conn):
        items, members, done = checklists.group_grid(conn, int(template["id"]), group_id)
        grids.append(
            {
                "template": template,
                "items": items,
                "members": members,
                "done": done,
                "my_id": user.id,
            }
        )
    logger.debug(
        "checklists page league=%s group=%d user=%d -> %d templates",
        league["slug"],
        group_id,
        user.id,
        len(grids),
    )
    return render(request, "checklists.html", {"group": group, "grids": grids}, league=league)


def _checkbox_html(slug: str, group_id: int, item_id: int, done: bool) -> str:
    """Checkbox HTML for htmx outerHTML swaps (target state = opposite of current)."""
    target = "0" if done else "1"
    checked = " checked" if done else ""
    return (
        f'<input type="checkbox" name="done" value="{target}"{checked}'
        f' hx-post="/l/{slug}/group/{group_id}/checklists/{item_id}/toggle"'
        f' hx-swap="outerHTML" hx-trigger="change"'
        f' hx-vals=\'{{"done": "{target}"}}\'>'
    )


@router.post(
    "/l/{slug}/group/{group_id}/checklists/{item_id}/toggle",
    dependencies=[Depends(csrf_protect)],
)
def toggle_checklist_item(
    request: Request,
    group_id: int,
    item_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    done: str = Form(""),
) -> Response:
    group = _group_or_404(conn, group_id, league)
    _require_group_access(group, user)
    item = conn.execute("SELECT id FROM checklist_items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        raise HTTPException(status_code=404, detail="Checklist item not found")
    row = conn.execute(
        "SELECT 1 AS ticked FROM checklist_ticks"
        " WHERE item_id = ? AND user_id = ? AND group_id = ?",
        (item_id, user.id, group_id),
    ).fetchone()
    current = row is not None
    new_done = (done == "1") if done in ("0", "1") else not current
    checklists.toggle(conn, item_id, user.id, group_id, new_done, iso(utcnow()))
    logger.debug(
        "checklist toggle group=%d item=%d user=%d -> %s", group_id, item_id, user.id, new_done
    )
    if request.headers.get("hx-request"):
        return HTMLResponse(
            _checkbox_html(league["slug"], group_id, item_id, new_done), status_code=200
        )
    return RedirectResponse(f"/l/{league['slug']}/group/{group_id}/checklists", status_code=303)


@router.get("/admin/checklists")
def admin_checklists_page(
    request: Request,
    user: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    templates = checklists.list_templates(conn)
    logger.debug("admin checklists page user=%d -> %d templates", user.id, len(templates))
    return render(request, "admin_checklists.html", {"templates": templates})


@router.post("/admin/checklists/templates", dependencies=[Depends(csrf_protect)])
def admin_create_template(
    request: Request,
    user: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
    name: str = Form(""),
    scope: str = Form("player"),
) -> RedirectResponse:
    name = name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Template name is required")
    try:
        checklists.create_template(conn, name, scope if scope in ("player", "group") else "player")
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Template name already exists") from None
    logger.info("admin %r created checklist template %r", user.username, name)
    return RedirectResponse("/admin/checklists", status_code=303)


@router.post(
    "/admin/checklists/templates/{template_id}/items", dependencies=[Depends(csrf_protect)]
)
def admin_add_item(
    request: Request,
    template_id: int,
    user: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
    label: str = Form(""),
    category: str = Form(""),
) -> RedirectResponse:
    label = label.strip()
    if not label:
        raise HTTPException(status_code=422, detail="Item label is required")
    row = conn.execute("SELECT id FROM checklist_templates WHERE id = ?", (template_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Template not found")
    checklists.add_item(conn, template_id, label, category=category.strip() or None)
    logger.info(
        "admin %r added checklist item %r to template %d", user.username, label, template_id
    )
    return RedirectResponse("/admin/checklists", status_code=303)


@router.post("/admin/checklists/seed", dependencies=[Depends(csrf_protect)])
def admin_seed_templates(
    request: Request,
    user: User = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RedirectResponse:
    created = checklists.seed_default_templates(conn)
    logger.info("admin %r seeded %d default templates", user.username, len(created))
    return RedirectResponse("/admin/checklists", status_code=303)
