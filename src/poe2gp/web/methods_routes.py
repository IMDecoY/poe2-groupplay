"""Methods pages: ranked list and detail view for farm methods."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from poe2gp import kb, links
from poe2gp.auth import User, require_user
from poe2gp.research.score import recent_verified_sources
from poe2gp.web import kbview
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

router = APIRouter()

STATUSES: tuple[str, ...] = ("active", "outdated", "carried-over", "rejected")


def _roles_summary(conn: sqlite3.Connection, method_id: int) -> str:
    """e.g. 'carry×1, aurabot×2' in insertion order (empty string when no roles)."""
    rows = conn.execute(
        "SELECT role, count FROM method_roles WHERE method_id = ? ORDER BY id",
        (method_id,),
    ).fetchall()
    totals: dict[str, int] = {}
    for r in rows:
        totals[r["role"]] = totals.get(r["role"], 0) + int(r["count"] or 0)
    return ", ".join(f"{role}×{n}" for role, n in totals.items())


def _party_size(method: dict[str, Any]) -> str:
    lo, hi = method.get("party_size_min"), method.get("party_size_max")
    if lo is None and hi is None:
        return "—"
    if lo is not None and hi is not None and lo != hi:
        return f"{lo}–{hi}"
    return str(hi if hi is not None else lo)


def _method_url(league: sqlite3.Row, mechanic: str) -> str:
    return f"/l/{quote(league['slug'], safe='')}/methods?mechanic={quote(mechanic, safe='')}"


def _group_only(value: str) -> bool:
    return value.strip().lower() not in ("0", "false", "no", "off", "")


@router.get("/l/{slug}/methods", response_class=HTMLResponse)
def methods_list(
    request: Request,
    group_only: str = "1",
    status: str | None = None,
    mechanic: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_user),
    league: sqlite3.Row = Depends(league_dep),
) -> Response:
    methods = kb.list_methods(conn, league["id"], status=status or None)
    if mechanic:
        wanted = mechanic.casefold()
        methods = [m for m in methods if any(wanted == c.casefold() for c in m["mechanics"])]
    recent = recent_verified_sources(conn, league["id"])
    for m in methods:
        m["sources_72h"] = recent.get(("method", int(m["id"])), 0)
    rows = kbview.ranked(methods, group_only=_group_only(group_only))
    display = [
        {
            "rank": rank,
            "entity": m,
            "roles": _roles_summary(conn, m["id"]),
            "party_size": _party_size(m),
            "first_seen": (m["first_seen_at"] or "")[:10],
            "emerging": kbview.is_emerging(m),
        }
        for rank, m in enumerate(rows, start=1)
    ]
    logger.debug("methods list league=%s rows=%d", league["slug"], len(display))
    return render(
        request,
        "methods.html",
        {
            "rows": display,
            "group_only": _group_only(group_only),
            "status": status,
            "mechanic": mechanic or "",
            "statuses": STATUSES,
        },
        league=league,
    )


@router.get("/l/{slug}/methods/{method_id}", response_class=HTMLResponse)
def method_detail(
    request: Request,
    method_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_user),
    league: sqlite3.Row = Depends(league_dep),
) -> Response:
    method = kb.get_method(conn, method_id)
    if method is None or method["league_id"] != league["id"]:
        raise HTTPException(status_code=404, detail="Method not found")
    recent = recent_verified_sources(conn, league["id"])
    method["sources_72h"] = recent.get(("method", int(method["id"])), 0)
    roles: list[dict[str, Any]] = []
    for role in method["roles"]:
        build = kb.get_build(conn, role["build_id"]) if role["build_id"] else None
        ninja: str | None = None
        if league["ninja_url"]:
            if build is not None:
                cls = build["ascendancy"] or build["class_name"] or None
                skills = [s["skill_name"] for s in build["skills"] if s.get("skill_name")][:3]
                uniques = [i for i in build["items"] if i.get("kind") == "unique"]
                uniques.sort(key=lambda i: 0 if i.get("priority") == "core" else 1)
                items = list(dict.fromkeys(i["item_name"] for i in uniques))[:2]
                ninja = links.ninja_builds_url(
                    league["ninja_url"],
                    cls=cls,
                    skills=skills,
                    items=items,
                )
            else:
                ninja = links.ninja_league_url(league["ninja_url"])
        roles.append({"role": role, "build": build, "ninja": ninja})
    claims = kb.claims_for(conn, "method", method_id)
    for claim in claims:
        claim["verified"] = float(claim["quote_verified"] or 0.0) >= 0.99
        claim["party_evidence"] = bool(claim["data"].get("party_evidence_verified"))
    ctx = {
        "method": method,
        "roles": roles,
        "claims": claims,
        "party_size": _party_size(method),
        "emerging": kbview.is_emerging(method),
        "mechanic_urls": {m: _method_url(league, m) for m in method["mechanics"]},
        "can_edit": user.is_admin,
    }
    logger.debug("method detail league=%s id=%d roles=%d", league["slug"], method_id, len(roles))
    return render(request, "method.html", ctx, league=league)
