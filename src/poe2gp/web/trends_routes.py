"""Emerging-trends board: hot builds/methods and poe.ninja class risers."""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from poe2gp import trends
from poe2gp.auth import User, require_user
from poe2gp.web.deps import get_conn, league_dep, render
from poe2gp.web.kbview import WATCH_NOTE

logger = logging.getLogger(__name__)

router = APIRouter()

EMERGING_NOTE = "Emerging = trend >= 2 and >= 2 independent verified sources in 72 h."


def _entity_url(league: sqlite3.Row, entity: dict[str, Any]) -> str:
    section = "methods" if entity["entity_type"] == "method" else "builds"
    return f"/l/{league['slug']}/{section}/{entity['id']}"


@router.get("/l/{slug}/emerging", response_class=HTMLResponse)
def emerging_board(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_user),
    league: sqlite3.Row = Depends(league_dep),
) -> HTMLResponse:
    now = datetime.now(UTC)
    entities = trends.emerging_entities(conn, league["id"], now)
    watch = trends.watch_entities(
        conn, league["id"], now, emerging_ids={(e["entity_type"], e["id"]) for e in entities}
    )
    risers = trends.class_risers(conn, league["id"], now)
    ctx = {
        "entities": [
            {**e, "url": _entity_url(league, e), "trend": f"{e['trend_score']:.1f}"}
            for e in entities
        ],
        "watch": [
            {**e, "url": _entity_url(league, e), "trend": f"{e['trend_score']:.1f}"} for e in watch
        ],
        "watch_note": WATCH_NOTE,
        "risers": [
            {
                **r,
                "before": f"{r['before']:.1f}",
                "after": f"{r['after']:.1f}",
                "delta": f"+{r['delta']:.1f}",
            }
            for r in risers
        ],
        "note": EMERGING_NOTE,
    }
    logger.debug(
        "emerging board league=%s entities=%d risers=%d", league["slug"], len(entities), len(risers)
    )
    return render(request, "emerging.html", ctx, league=league)
