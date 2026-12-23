"""Builds listing and detail pages for a league."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from poe2gp import build_view, gear_view, kb
from poe2gp.auth import User, require_user
from poe2gp.links import item_trade_url, ninja_builds_url, pob_link, poe2db_url
from poe2gp.party import party_label
from poe2gp.research.score import recent_verified_sources
from poe2gp.web.deps import get_conn, league_dep, render
from poe2gp.web.methods_routes import (
    aliases_by_entity,
    column_headers,
    flag_value,
    is_partial_request,
    resolve_sort,
    sort_rows,
    vary_on_htmx,
)

logger = logging.getLogger(__name__)


def _char_links(urls: Any) -> list[dict[str, str]]:
    """Character links + display names (URL-decoded last path segment) for build.html."""
    links: list[dict[str, str]] = []
    for url in urls if isinstance(urls, list) else []:
        if not isinstance(url, str) or not url.startswith("https://poe.ninja/"):
            continue  # extraction only keeps poe.ninja links; never render anything else
        path = urlsplit(url).path  # drop "#i=5&search=..." fragments and queries
        name = unquote(path.rstrip("/").rsplit("/", 1)[-1])
        if name:
            links.append({"url": url, "name": name})
    return links


router = APIRouter()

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

#: Sortable list columns: (sort key, header label, default direction, numeric column).
BUILD_SORT_COLUMNS: tuple[tuple[str, str, str, bool], ...] = (
    ("name", "Build", "asc", False),
    ("class", "Class / Ascendancy", "asc", False),
    ("role", "Role", "asc", False),
    ("skill", "Main skill", "asc", False),
    ("budget", "Budget", "asc", False),
    ("pob", "PoBs", "desc", True),
    ("confidence", "Confidence", "desc", True),
)
BUDGET_ORDER: dict[str, int] = {"low": 0, "mid": 1, "high": 2}
BUDGET_OPTIONS: tuple[str, ...] = ("low", "mid", "high")


def _first_skill(conn: sqlite3.Connection, league_id: int) -> dict[int, str]:
    """First text/import skill name per build of a league (PoB-copied skills never count)."""
    out: dict[int, str] = {}
    rows = conn.execute(
        "SELECT bs.build_id, bs.skill_name FROM build_skills bs"
        " JOIN builds b ON b.id = bs.build_id"
        " WHERE b.league_id = ? AND bs.origin IN ('text', 'import') ORDER BY bs.id",
        (league_id,),
    )
    for row in rows:
        out.setdefault(int(row["build_id"]), str(row["skill_name"]))
    return out


def _build_sort_key(column: str, first_skills: dict[int, str]) -> Callable[[dict[str, Any]], Any]:
    """Natural-order key for one whitelisted sort column (None = no value, sorted last)."""
    if column == "name":
        return lambda b: str(b["name"]).casefold()
    if column == "class":
        return lambda b: (
            (str(b.get("class_name") or "").casefold(), str(b.get("ascendancy") or "").casefold())
            if b.get("class_name") or b.get("ascendancy")
            else None
        )
    if column == "role":
        return lambda b: str(b["role"])
    if column == "skill":
        return lambda b: first_skills.get(int(b["id"])) or None
    if column == "budget":
        return lambda b: BUDGET_ORDER.get(str(b.get("budget_tier") or ""))
    if column == "pob":
        return lambda b: int(b.get("pob_count") or 0)
    return lambda b: float(b.get("confidence") or 0.0)


@router.get("/l/{slug}/builds")
def builds_page(
    request: Request,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    role: str | None = Query(None),
    class_name: str | None = Query(None),
    ascendancy: str | None = Query(None),
    budget: str | None = Query(None),
    solo: str = Query(""),
    q: str | None = Query(None),
    outdated: str = Query(""),
    sort: str | None = Query(None),
    dir: str | None = Query(None),
) -> HTMLResponse:
    league_id = int(league["id"])
    all_builds = kb.list_builds(conn, league_id)  # every non-rejected build
    role_options = sorted({b["role"] for b in all_builds if b.get("role")})
    ascendancy_options = sorted({b["ascendancy"] for b in all_builds if b.get("ascendancy")})
    builds = list(all_builds)
    include_outdated = flag_value(outdated)
    builds = [
        b
        for b in builds
        if b["status"] in ("active", "carried-over")
        or (include_outdated and b["status"] == "outdated")
    ]
    if role:
        builds = [b for b in builds if b["role"] == role]
    if class_name:
        builds = [b for b in builds if (b.get("class_name") or "") == class_name]
    if ascendancy:
        builds = [b for b in builds if (b.get("ascendancy") or "") == ascendancy]
    if budget in BUDGET_ORDER:
        builds = [b for b in builds if b.get("budget_tier") == budget]
    if flag_value(solo):
        builds = [
            b for b in builds if b["role"] in ("carry", "solo") or b.get("party_size_min") == 1
        ]
    if q and q.strip():
        needle = q.strip().casefold()
        aliases = aliases_by_entity(conn, league_id, "build")
        builds = [
            b
            for b in builds
            if needle in str(b["name"]).casefold()
            or any(needle in alias.casefold() for alias in aliases.get(int(b["id"]), []))
        ]
    recent = recent_verified_sources(conn, league_id)
    for build in builds:
        build["sources_72h"] = recent.get(("build", int(build["id"])), 0)
    first_skills = _first_skill(conn, league_id)
    sort_col, direction = resolve_sort(BUILD_SORT_COLUMNS, sort, dir)
    rows = sort_rows(
        builds,
        _build_sort_key(sort_col, first_skills),
        reverse=direction == "desc",
        tiebreak=lambda b: str(b["name"]).casefold(),
    )
    display = [{"build": b, "main_skill": first_skills.get(int(b["id"]), "")} for b in rows]
    logger.debug(
        "builds page league=%s sort=%s/%s rows=%d",
        league["slug"],
        sort_col,
        direction,
        len(display),
    )
    ctx: dict[str, Any] = {
        "rows": display,
        "count": len(display),
        "columns": column_headers(request, BUILD_SORT_COLUMNS, sort_col, direction),
        "sort": sort_col,
        "dir": direction,
        "role_options": role_options,
        "role": role or "",
        "ascendancy_options": ascendancy_options,
        "ascendancy": ascendancy or "",
        "budget_options": BUDGET_OPTIONS,
        "budget": budget or "",
        "class_name": class_name or "",
        "q": q or "",
        "solo": flag_value(solo),
        "outdated": include_outdated,
    }
    ctx["filtered"] = bool(
        role
        or class_name
        or ascendancy
        or budget in BUDGET_ORDER
        or ctx["solo"]
        or (q and q.strip())
        or include_outdated
    )
    if is_partial_request(request):
        ctx["oob"] = True
        return vary_on_htmx(render(request, "_builds_results.html", ctx, league=league))
    return vary_on_htmx(render(request, "builds.html", ctx, league=league))


@router.get("/l/{slug}/builds/{build_id}")
def build_page(
    request: Request,
    build_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    imp_items: int | None = Query(None, ge=0, le=1000),
    imp_skills: int | None = Query(None, ge=0, le=1000),
) -> HTMLResponse:
    build = kb.get_build(conn, build_id)
    if build is None or build["league_id"] != int(league["id"]):
        raise HTTPException(status_code=404, detail="Build not found")
    trade_id = league["trade_id"] or league["name"]
    catalog = gear_view.get_catalog()
    items = []
    for item in gear_view.collapse_rare_items(
        gear_view.sort_items(build["items"]), pob_count=int(build.get("pob_count") or 0)
    ):
        if item.get("origin") == "rare_summary_row":
            card = gear_view.rare_row_card(item)
            trade = item_trade_url(
                trade_id, item.get("base_type") or item["item_name"], kind="other"
            )
            db_url = poe2db_url(item.get("base_type") or item["item_name"])
        else:
            card = gear_view.build_item_card(item, catalog)
            trade = item_trade_url(
                trade_id, item["item_name"], kind=item["kind"], base_type=item.get("base_type")
            )
            db_url = poe2db_url(item["item_name"])
        items.append(
            {
                **item,
                "card": card,
                "trade_url": trade,
                "poe2db_url": db_url,
            }
        )
    # poe.ninja ANDs every listed skill, so cap it like the method page does
    skills = [s["skill_name"] for s in build["skills"] if s.get("skill_name")][:3]
    uniques = [i for i in build["items"] if i.get("kind") == "unique"]
    uniques.sort(key=lambda i: 0 if i.get("priority") == "core" else 1)
    item_names = list(dict.fromkeys(i["item_name"] for i in uniques))[:2]
    cls = build.get("ascendancy") or build.get("class_name")
    ninja_url: str | None = None
    time_machine: list[dict[str, str]] = []
    if league["ninja_url"]:
        ninja_url = ninja_builds_url(league["ninja_url"], cls=cls, skills=skills, items=item_names)
        if league["status"] == "legacy":
            for week in ("week-1", "week-4"):
                time_machine.append(
                    {
                        "label": f"poe.ninja {week}",
                        "url": ninja_builds_url(
                            league["ninja_url"],
                            cls=cls,
                            skills=skills,
                            items=item_names,
                            timemachine=week,
                        ),
                    }
                )
    pob = pob_link(build["pob_url"]) if build.get("pob_url") else None
    ref_pob = build.get("ref_pob")
    doll = build_view.build_doll(ref_pob, build["items"], catalog)
    if ref_pob and ref_pob.get("skill_groups"):
        groups = build_view.ref_gem_groups(ref_pob)
    else:
        groups = build_view.plain_gem_groups(build["skills"])
    trade_url = next(
        (i["trade_url"] for i in items if i.get("kind") == "unique" and i.get("trade_url")), None
    )
    claims = kb.claims_for(conn, "build", build_id)
    char_links = _char_links(build.get("character_urls"))
    get_chars = getattr(kb, "get_build_characters", None)  # lands in E2; page works without it
    raw_characters = get_chars(conn, build_id) if get_chars else []
    characters = [
        c
        for c in raw_characters
        if isinstance(c, dict)
        and isinstance(c.get("url"), str)
        and c["url"].startswith("https://poe.ninja/")
    ]
    snap_urls = {c["url"] for c in characters}
    char_links = [cl for cl in char_links if cl["url"] not in snap_urls]
    logger.debug(
        "build page league=%s build=%d items=%d claims=%d",
        league["slug"],
        build_id,
        len(items),
        len(claims),
    )
    return render(
        request,
        "build.html",
        {
            "build": build,
            "items": items,
            "skills": skills,
            "gem_groups": groups,
            "doll": doll,
            "tree": build_view.tree_context(ref_pob),
            "roles": [r.strip() for r in re.split(r"[,/]", build.get("role") or "") if r.strip()],
            "party_label": party_label(build.get("party_size_min"), build.get("party_size_max")),
            "trade_url": trade_url,
            "ninja_url": ninja_url,
            "time_machine": time_machine,
            "pob": pob,
            "char_links": char_links,
            "characters": characters,
            "claims": claims,
            "import_notice": (
                f"PoB imported: {imp_items or 0} item(s) and {imp_skills or 0} skill(s) "
                "added or filled in."
                if imp_items is not None or imp_skills is not None
                else None
            ),
        },
        league=league,
    )
