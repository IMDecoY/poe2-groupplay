"""Methods pages: ranked list and detail view for farm methods."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from poe2gp import gear_view, kb, links
from poe2gp.auth import User, require_user
from poe2gp.party import party_label
from poe2gp.research import playstyle
from poe2gp.research.score import recent_verified_sources
from poe2gp.web import kbview
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

router = APIRouter()

#: Sortable list columns: (sort key, header label, default direction, numeric column).
METHOD_SORT_COLUMNS: tuple[tuple[str, str, str, bool], ...] = (
    ("name", "Method", "asc", False),
    ("mechanics", "Mechanics", "asc", False),
    ("party", "Party size", "asc", False),
    ("div", "Div/h", "desc", True),
    ("confidence", "Confidence", "desc", True),
    ("first_seen", "First seen", "desc", False),
)
DEFAULT_SORT = "confidence"
PARTY_SIZES: tuple[int, ...] = (2, 3, 4, 5, 6)
MAX_ROLE_BUILDS = 3  # role-fit builds shown next to a method role


def is_partial_request(request: Request) -> bool:
    """htmx fragment request (but a history restore needs the full page)."""
    return bool(request.headers.get("hx-request")) and not request.headers.get(
        "hx-history-restore-request"
    )


def vary_on_htmx(response: Response) -> Response:
    """Mark a response that branches on HX-Request so caches/Back never serve the wrong variant."""
    response.headers["Vary"] = "HX-Request, HX-History-Restore-Request"
    response.headers["Cache-Control"] = "no-cache"
    return response


def flag_value(value: str) -> bool:
    return value.strip().lower() not in ("", "0", "false", "no", "off")


def aliases_by_entity(
    conn: sqlite3.Connection, league_id: int, entity_type: str
) -> dict[int, list[str]]:
    """Normalized aliases per entity id for a league (text search support)."""
    out: dict[int, list[str]] = {}
    rows = conn.execute(
        "SELECT entity_id, alias_norm FROM entity_aliases WHERE league_id = ? AND entity_type = ?",
        (league_id, entity_type),
    )
    for row in rows:
        out.setdefault(int(row["entity_id"]), []).append(str(row["alias_norm"]))
    return out


def sort_url(request: Request, column: str, direction: str) -> str:
    """Current request URL with ``sort``/``dir`` replaced, keeping every filter."""
    params = dict(request.query_params)
    params["sort"] = column
    params["dir"] = direction
    return f"{request.url.path}?{urlencode(params)}"


def column_headers(
    request: Request,
    specs: tuple[tuple[str, str, str, bool], ...],
    active: str,
    direction: str,
) -> list[dict[str, Any]]:
    """Header descriptors for the template: label, link (filters preserved), arrow, aria-sort."""
    headers: list[dict[str, Any]] = []
    for key, label, default_dir, numeric in specs:
        is_active = key == active
        if is_active:
            next_dir = "desc" if direction == "asc" else "asc"
            arrow = "▲" if direction == "asc" else "▼"
            aria = "ascending" if direction == "asc" else "descending"
        else:
            next_dir = default_dir
            arrow = ""
            aria = "none"
        headers.append(
            {
                "key": key,
                "label": label,
                "href": sort_url(request, key, next_dir),
                "arrow": arrow,
                "aria": aria,
                "num": numeric,
            }
        )
    return headers


def resolve_sort(
    specs: tuple[tuple[str, str, str, bool], ...], sort: str | None, direction: str | None
) -> tuple[str, str]:
    """Whitelist the sort column and direction; anything invalid falls back to the default."""
    defaults = {key: default for key, _, default, _ in specs}
    column = sort if sort in defaults else DEFAULT_SORT
    return column, direction if direction in ("asc", "desc") else defaults[column]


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


def _method_url(league: sqlite3.Row, mechanic: str) -> str:
    return f"/l/{quote(league['slug'], safe='')}/methods?mechanic={quote(mechanic, safe='')}"


def sort_rows(
    rows: list[dict[str, Any]],
    key: Callable[[dict[str, Any]], Any],
    *,
    reverse: bool,
    tiebreak: Callable[[dict[str, Any]], Any],
) -> list[dict[str, Any]]:
    """Sort by ``key`` (ties by ``tiebreak`` ascending); rows whose key is None always go last."""
    ordered = sorted(rows, key=tiebreak)
    present = [r for r in ordered if key(r) is not None]
    missing = [r for r in ordered if key(r) is None]
    present.sort(key=key, reverse=reverse)
    return present + missing


def _method_sort_key(column: str) -> Callable[[dict[str, Any]], Any]:
    """Natural-order key for one whitelisted sort column (None = no value, sorted last)."""
    if column == "name":
        return lambda m: str(m["name"]).casefold()
    if column == "mechanics":
        return lambda m: ", ".join(m["mechanics"]).casefold() or None
    if column == "party":
        return lambda m: (
            None
            if m["party_size_min"] is None and m["party_size_max"] is None
            else (int(m["party_size_min"] or 0), int(m["party_size_max"] or 0))
        )
    if column == "div":
        return lambda m: None if m["est_div_per_hour"] is None else float(m["est_div_per_hour"])
    if column == "first_seen":
        return lambda m: str(m["first_seen_at"] or "") or None
    return lambda m: float(m["confidence"] or 0.0)


def _status_allowed(status: str, *, outdated: bool) -> bool:
    if outdated:
        return status in ("active", "outdated", "carried-over")
    return status in ("active", "carried-over")


@router.get("/l/{slug}/methods", response_class=HTMLResponse)
def methods_list(
    request: Request,
    mechanic: str | None = None,
    party: str | None = None,
    q: str | None = None,
    outdated: str = "",
    services: str = "",
    group: str = "",
    sort: str | None = None,
    dir: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_user),
    league: sqlite3.Row = Depends(league_dep),
) -> Response:
    league_id = int(league["id"])
    show_services = flag_value(services)
    include_outdated = flag_value(outdated)
    group_only = flag_value(group)
    all_methods = kb.list_methods(  # every non-rejected method
        conn, league_id, include_services=show_services
    )
    # the hidden count uses the same status filter as the list below (C-review)
    allowed = (
        ("active", "outdated", "carried-over")
        if include_outdated
        else (
            "active",
            "carried-over",
        )
    )
    archetypes = playstyle.method_archetypes(conn, league_id)
    if group_only:
        # With the group filter on, the "show" link reveals only services that
        # pass it too, so count only group-labelled services (T3 review fix 3).
        n_services = sum(
            1
            for m in kb.list_methods(conn, league_id, include_services=True)
            if m["participation"] == "service"
            and _status_allowed(str(m["status"]), outdated=include_outdated)
            and playstyle.play_label(m, archetypes.get(int(m["id"]))) == "group"
        )
    else:
        n_services = int(
            conn.execute(
                "SELECT COUNT(*) FROM farm_methods WHERE league_id = ? "
                "AND participation = 'service'"
                f" AND status IN ({','.join('?' * len(allowed))})",
                (league_id, *allowed),
            ).fetchone()[0]
        )
    hidden_services = 0 if show_services else n_services
    toggle = dict(request.query_params)
    if show_services:
        toggle.pop("services", None)
    else:
        toggle["services"] = "1"
    services_url = f"/l/{league['slug']}/methods"
    if toggle:
        services_url += "?" + urlencode(toggle)
    mechanics_options = sorted({c for m in all_methods for c in m["mechanics"]})
    methods = list(all_methods)
    methods = [m for m in methods if _status_allowed(str(m["status"]), outdated=include_outdated)]
    if mechanic:
        wanted = mechanic.casefold()
        methods = [m for m in methods if any(wanted == c.casefold() for c in m["mechanics"])]
    if party and party.isdigit():
        wanted = int(party)
        methods = [
            m
            for m in methods
            if (m["party_size_min"] is not None or m["party_size_max"] is not None)
            and (m["party_size_min"] is None or int(m["party_size_min"]) <= wanted)
            and (m["party_size_max"] is None or int(m["party_size_max"]) >= wanted)
        ]
    if q and q.strip():
        needle = q.strip().casefold()
        aliases = aliases_by_entity(conn, league_id, "method")
        methods = [
            m
            for m in methods
            if needle in str(m["name"]).casefold()
            or any(needle in alias.casefold() for alias in aliases.get(int(m["id"]), []))
        ]
    for m in methods:
        m["play"] = playstyle.play_label(m, archetypes.get(int(m["id"])))
    if group_only:
        methods = [m for m in methods if m["play"] == "group"]
    recent = recent_verified_sources(conn, league_id)
    for m in methods:
        m["sources_72h"] = recent.get(("method", int(m["id"])), 0)
    sort_col, direction = resolve_sort(METHOD_SORT_COLUMNS, sort, dir)
    rows = sort_rows(
        methods,
        _method_sort_key(sort_col),
        reverse=direction == "desc",
        tiebreak=lambda m: str(m["name"]).casefold(),
    )
    display = [
        {
            "entity": m,
            "play": m["play"],
            "roles": _roles_summary(conn, m["id"]),
            "party_size": party_label(m.get("party_size_min"), m.get("party_size_max"), short=True),
            "first_seen": (m["first_seen_at"] or "")[:10],
            "emerging": kbview.is_emerging(m),
        }
        for m in rows
    ]
    logger.debug(
        "methods list league=%s sort=%s/%s rows=%d",
        league["slug"],
        sort_col,
        direction,
        len(display),
    )
    ctx: dict[str, Any] = {
        "rows": display,
        "count": len(display),
        "columns": column_headers(request, METHOD_SORT_COLUMNS, sort_col, direction),
        "sort": sort_col,
        "dir": direction,
        "mechanics_options": mechanics_options,
        "mechanic": mechanic or "",
        "party": party or "",
        "party_sizes": PARTY_SIZES,
        "q": q or "",
        "outdated": include_outdated,
        "hidden_services": hidden_services,
        "show_services": show_services,
        "n_services": n_services,
        "services_url": services_url,
        "group_only": group_only,
    }
    ctx["filtered"] = bool(
        mechanic
        or (party and party.isdigit())
        or (q and q.strip())
        or include_outdated
        or group_only
    )
    if is_partial_request(request):
        ctx["oob"] = True
        return vary_on_htmx(render(request, "_methods_results.html", ctx, league=league))
    return vary_on_htmx(render(request, "methods.html", ctx, league=league))


def _party_composition(
    conn: sqlite3.Connection,
    method: dict[str, Any],
    league_builds: list[dict[str, Any]],
    league: sqlite3.Row,
) -> list[dict[str, Any]]:
    """One entry per role: total count, build hints, linked builds first, then role-fit builds."""
    groups: dict[str, dict[str, Any]] = {}
    for role in method["roles"]:
        g = groups.setdefault(
            role["role"],
            {"role": role["role"], "count": 0, "hints": [], "builds": [], "ninja": None},
        )
        g["count"] += int(role["count"] or 0)
        hint = (role["build_hint"] or "").strip()
        if hint and hint not in g["hints"]:
            g["hints"].append(hint)
        linked = kb.get_build(conn, role["build_id"]) if role["build_id"] else None
        if linked is not None and all(b["id"] != linked["id"] for b in g["builds"]):
            g["builds"].append({"id": linked["id"], "name": linked["name"], "linked": True})
            if league["ninja_url"] and g["ninja"] is None:
                uniques = [i for i in linked["items"] if i.get("kind") == "unique"]
                uniques.sort(key=lambda i: 0 if i.get("priority") == "core" else 1)
                g["ninja"] = links.ninja_builds_url(
                    league["ninja_url"],
                    cls=linked["ascendancy"] or linked["class_name"] or None,
                    skills=[s["skill_name"] for s in linked["skills"] if s.get("skill_name")][:3],
                    items=list(dict.fromkeys(i["item_name"] for i in uniques))[:2],
                )
    for g in groups.values():
        if g["ninja"] is None and league["ninja_url"]:
            g["ninja"] = links.ninja_league_url(league["ninja_url"])
        taken = {b["id"] for b in g["builds"]}
        fits = [b for b in league_builds if b["role"] == g["role"] and b["id"] not in taken]
        g["builds"].extend(
            {"id": b["id"], "name": b["name"], "linked": False} for b in fits[:MAX_ROLE_BUILDS]
        )
    return list(groups.values())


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
    league_builds = [
        b
        for b in kb.list_builds(conn, int(league["id"]))
        if b["status"] in ("active", "carried-over")
    ]
    roles = _party_composition(conn, method, league_builds, league)
    claims = kb.claims_for(conn, "method", method_id)
    for claim in claims:
        claim["verified"] = float(claim["quote_verified"] or 0.0) >= 0.99
        claim["party_evidence"] = bool(claim["data"].get("party_evidence_verified"))
    ctx = {
        "method": method,
        "roles": roles,
        "claims": claims,
        "party_size": party_label(method.get("party_size_min"), method.get("party_size_max")),
        "emerging": kbview.is_emerging(method),
        "mechanic_urls": {m: _method_url(league, m) for m in method["mechanics"]},
        "can_edit": user.is_admin,
        "setup": gear_view.setup_groups(
            method["items"], gear_view.get_catalog(), league["trade_id"] or league["name"]
        ),
    }
    logger.debug("method detail league=%s id=%d roles=%d", league["slug"], method_id, len(roles))
    return render(request, "method.html", ctx, league=league)
