"""Builds listing and detail pages for a league."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from poe2gp import kb
from poe2gp.auth import User, require_user
from poe2gp.links import item_trade_url, ninja_builds_url, pob_link, poe2db_url
from poe2gp.research.score import recent_verified_sources
from poe2gp.web import kbview
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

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
STATUS_OPTIONS: tuple[str, ...] = ("active", "outdated", "carried-over", "rejected")


def _group_only(value: str) -> bool:
    return value.strip().lower() not in ("0", "false", "no", "off", "")


@router.get("/l/{slug}/builds")
def builds_page(
    request: Request,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    group_only: str = Query("1"),
    role: str | None = Query(None),
    class_name: str | None = Query(None),
    status: str | None = Query(None),
) -> HTMLResponse:
    league_id = int(league["id"])
    builds = kb.list_builds(
        conn, league_id, role=role or None, class_name=class_name or None, status=status or None
    )
    recent = recent_verified_sources(conn, league_id)
    for build in builds:
        build["sources_72h"] = recent.get(("build", int(build["id"])), 0)
    ranked = kbview.ranked(builds, group_only=_group_only(group_only))
    for build in ranked:
        build["emerging"] = kbview.is_emerging(build)
        build["group_play"] = float(build.get("group_score") or 0) >= kbview.GROUP_ONLY_MIN
    class_options = sorted(
        {b["class_name"] for b in kb.list_builds(conn, league_id) if b.get("class_name")}
    )
    logger.debug(
        "builds page league=%s group_only=%s role=%s class=%s status=%s -> %d of %d",
        league["slug"],
        group_only,
        role,
        class_name,
        status,
        len(ranked),
        len(builds),
    )
    return render(
        request,
        "builds.html",
        {
            "builds": ranked,
            "showing": len(ranked),
            "total": len(builds),
            "group_only": group_only,
            "role": role or "",
            "class_name": class_name or "",
            "status": status or "",
            "role_options": ROLE_OPTIONS,
            "status_options": STATUS_OPTIONS,
            "class_options": class_options,
        },
        league=league,
    )


@router.get("/l/{slug}/builds/{build_id}")
def build_page(
    request: Request,
    build_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    build = kb.get_build(conn, build_id)
    if build is None or build["league_id"] != int(league["id"]):
        raise HTTPException(status_code=404, detail="Build not found")
    trade_id = league["trade_id"] or league["name"]
    items = [
        {
            **item,
            "trade_url": item_trade_url(
                trade_id, item["item_name"], kind=item["kind"], base_type=item.get("base_type")
            ),
            "poe2db_url": poe2db_url(item["item_name"]),
        }
        for item in build["items"]
    ]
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
    claims = kb.claims_for(conn, "build", build_id)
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
            "ninja_url": ninja_url,
            "time_machine": time_machine,
            "pob": pob,
            "claims": claims,
        },
        league=league,
    )
