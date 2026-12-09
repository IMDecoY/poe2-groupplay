"""Mechanics facts and research sources pages (K3)."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from poe2gp import kb
from poe2gp.auth import User, require_user
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

router = APIRouter()

_BADGES: dict[str, str] = {
    "verified": "badge-verified",
    "unverified": "badge-unverified",
    "contradicted": "badge-contradicted",
}

_SOURCES_SQL = """
    SELECT s.id, s.url, s.title, s.kind, s.published_at, s.status,
           COUNT(c.id) AS n_claims,
           SUM(c.quote_verified >= 0.99) AS n_verified
    FROM sources s
    JOIN claims c ON c.source_id = s.id
    WHERE c.league_id = ?
"""

_SUMMARY_SQL = """
    SELECT s.kind AS kind, COUNT(DISTINCT s.id) AS n
    FROM sources s
    JOIN claims c ON c.source_id = s.id
    WHERE c.league_id = ?
    GROUP BY s.kind
    ORDER BY s.kind
"""


@router.get("/l/{slug}/mechanics", response_class=HTMLResponse)
def mechanics_page(
    request: Request,
    league: sqlite3.Row = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_user),
) -> HTMLResponse:
    facts = kb.list_facts(conn, league["id"])
    grouped: dict[str, list[dict[str, Any]]] = {}
    for fact in facts:
        fact["badge"] = _BADGES.get(str(fact["status"]), "badge-unverified")
        fact["sources"] = kb.claims_for(conn, "mechanic", fact["id"])
        grouped.setdefault(str(fact["topic"]), []).append(fact)
    topics = [(topic, grouped[topic]) for topic in sorted(grouped)]
    logger.debug("mechanics page: league=%s facts=%d", league["slug"], len(facts))
    return render(
        request,
        "mechanics.html",
        {"topics": topics, "is_admin": user.is_admin},
        league=league,
    )


@router.get("/l/{slug}/sources", response_class=HTMLResponse)
def sources_page(
    request: Request,
    kind: str = "",
    league: sqlite3.Row = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_user),
) -> HTMLResponse:
    league_id = league["id"]
    sql = _SOURCES_SQL
    params: list[Any] = [league_id]
    if kind:
        sql += " AND s.kind = ?"
        params.append(kind)
    sql += " GROUP BY s.id ORDER BY n_claims DESC, s.published_at DESC"
    rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
    summary = conn.execute(_SUMMARY_SQL, (league_id,)).fetchall()
    kinds = [str(row["kind"]) for row in summary]
    kind_counts = [(str(row["kind"]), int(row["n"])) for row in summary]
    logger.debug("sources page: league=%s kind=%r rows=%d", league["slug"], kind, len(rows))
    return render(
        request,
        "sources.html",
        {
            "rows": rows,
            "kind": kind,
            "kinds": kinds,
            "kind_counts": kind_counts,
        },
        league=league,
    )
