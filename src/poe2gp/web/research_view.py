"""View helpers for the research UI (T34): Go button state, progress, end summary, sources panel."""

from __future__ import annotations

import importlib
import json
import logging
import sqlite3
from collections.abc import Callable
from typing import Any

from poe2gp.config import Settings

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = ("queued", "running")

# (stage key, label). "done" is virtual: reached once the run's status is final.
STEPS: tuple[tuple[str, str], ...] = (
    ("plan", "Plan"),
    ("search", "Search"),
    ("fetch", "Fetch"),
    ("extract", "Extract"),
    ("merge", "Merge"),
    ("score", "Score"),
    ("gear", "Gear"),
    ("done", "Done"),
)
STAGE_ALIAS = {"rank": "fetch", "report": "score"}  # events whose stage is not a step
ORDER = [k for k, _ in STEPS]
FINAL_OK = ("done", "budget_exhausted")
STATUS_LABEL = {
    "queued": "queued",
    "running": "running",
    "done": "done",
    "budget_exhausted": "budget used up",
    "failed": "failed",
    "cancelled": "cancelled",
}


def stats_of(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


# --------------------------------------------------------------------------- Go button


def active_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """The queued/running run (the lock is global), with its league slug."""
    row = conn.execute(
        "SELECT r.id, r.status, r.league_id, l.slug, l.name FROM research_runs r "
        "JOIN leagues l ON l.id = r.league_id WHERE r.status IN ('queued', 'running') "
        "ORDER BY r.id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row is not None else None


def go_ctx(conn: sqlite3.Connection, league: sqlite3.Row, settings: Settings) -> dict[str, Any]:
    act = active_run(conn)
    return {
        "active": act,
        "same_league": bool(act and act["league_id"] == league["id"]),
        "backend": settings.research_backend,
    }


# --------------------------------------------------------------------------- progress


def progress_view(conn: sqlite3.Connection, run: sqlite3.Row, settings: Settings) -> dict[str, Any]:
    """Stage stepper, counters and budget bars for one run."""
    stats = stats_of(run["stats_json"])
    gear = _dict(stats.get("gear"))
    status = run["status"]
    seen: set[str] = set()
    current: str | None = None
    for r in conn.execute(
        "SELECT stage FROM research_run_events WHERE run_id = ? ORDER BY id", (run["id"],)
    ):
        key = STAGE_ALIAS.get(r["stage"], r["stage"])
        if key in ORDER and key != "done":
            seen.add(key)
            current = key
    steps: list[dict[str, str]] = []
    cur_idx = ORDER.index(current) if current else -1
    active = status in ACTIVE_STATUSES
    for idx, (key, label) in enumerate(STEPS):
        if key == "done":
            state = "done" if status in FINAL_OK else "pending"
        elif status in FINAL_OK:
            state = "done" if key in seen else "skipped"
        elif key == current:
            state = "current" if active else "stopped"
        elif key in seen:
            state = "done"
        else:
            state = "skipped" if active and idx < cur_idx else "pending"
        steps.append({"key": key, "label": label, "state": state})
    if active and current is None:
        steps[0]["state"] = "current"
    counters = [
        ("Queries", _int(stats.get("queries"))),
        ("Results", _int(stats.get("results"))),
        ("Pages fetched", _int(stats.get("fetched"))),
        ("Relevant docs", _int(stats.get("docs_relevant"))),
        ("Items", _int(stats.get("items"))),
        ("PoBs matched", _int(gear.get("pobs_matched"))),
    ]
    bars = [
        ("Search", "queries", _int(stats.get("queries")), settings.research_max_queries),
        ("Fetch", "pages", _int(stats.get("fetched")), settings.research_max_fetches),
        ("Videos", "videos", _int(stats.get("videos")), settings.research_max_videos),
        ("Gear", "pages", _int(gear.get("fetched")), settings.research_gear_fetches),
    ]
    bar_views = [
        {"label": lbl, "unit": unit, "value": val, "max": mx,
         "pct": min(100, round(100 * val / mx)) if mx else 0}
        for lbl, unit, val, mx in bars
        if mx and (val or status in ACTIVE_STATUSES)
    ]  # fmt: skip
    return {
        "steps": steps,
        "counters": counters,
        "bars": bar_views,
        "current": current,
        "status_label": STATUS_LABEL.get(status, status),
    }


def announce_text(status: str, progress: dict[str, Any], summary: dict[str, Any] | None) -> str:
    """Short text for the polite live region (status/stage, headline once finished)."""
    text = f"Run {STATUS_LABEL.get(status, status)}"
    if status in ACTIVE_STATUSES and progress.get("current"):
        text += f", stage {progress['current']}"
    if summary:
        text += f". Summary: {summary['headline']}"
    return text


# --------------------------------------------------------------------------- summary

_TABLES = {"method": "farm_methods", "build": "builds"}


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _id_list(value: Any) -> list[int]:
    """Only real SQLite-sized ints from a list; anything else (wrong-shape JSON) is ignored."""
    if not isinstance(value, list):
        return []
    return [i for i in value if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < 2**62]


def _entity_rows(conn: sqlite3.Connection, etype: str, ids: Any) -> list[dict[str, Any]]:
    ids = _id_list(ids)
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT id, name FROM {_TABLES[etype]} WHERE id IN ({marks}) ORDER BY name",  # noqa: S608
        ids,
    )
    return [{"id": r["id"], "name": r["name"]} for r in rows]


def _fallback_summary(conn: sqlite3.Connection, run: sqlite3.Row) -> dict[str, Any]:
    """Same shape as research.summary.run_summary, from the run's own stats (no movers)."""
    stats = stats_of(run["stats_json"])
    gear = _dict(stats.get("gear"))
    new_ids = _dict(stats.get("new_ids"))
    nm = _entity_rows(conn, "method", new_ids.get("method"))
    nb = _entity_rows(conn, "build", new_ids.get("build"))
    views = _entity_rows(conn, "build", gear.get("ref_new_ids"))
    return {
        "new_methods": len(nm),
        "new_builds": len(nb),
        "new_method_items": nm,
        "new_build_items": nb,
        "new_character_views": len(views),
        "character_view_items": views,
        "sources_by_kind": {
            k: _int(stats.get(k)) for k in ("fetched", "videos", "snippets") if stats.get(k)
        },
        "top_movers": [],
        "movers_basis": "",
        "movers_note": "",
    }


def _items(raw: Any, etype: str, slug: str) -> list[dict[str, Any]]:
    seg = "methods" if etype == "method" else "builds"
    out: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and item.get("id") is not None:
            out.append(
                {
                    "id": item["id"],
                    "name": str(item.get("name") or f"#{item['id']}"),
                    "url": f"/l/{slug}/{seg}/{item['id']}",
                }
            )
    return out


def summary_view(
    conn: sqlite3.Connection, league: sqlite3.Row, run: sqlite3.Row
) -> dict[str, Any] | None:
    """End-of-run summary for the page/overview, or None while the run is not finished."""
    if run["status"] in ACTIVE_STATUSES:
        return None
    try:
        return _build_summary(conn, league, run)
    except Exception:  # noqa: BLE001 - decoration only: a bad row must never 500 the page
        logger.exception("summary for run %s failed", run["id"])
        return None


def _build_summary(
    conn: sqlite3.Connection, league: sqlite3.Row, run: sqlite3.Row
) -> dict[str, Any]:
    raw: dict[str, Any] | None = None
    fn = _find_run_summary()
    if fn is not None:
        try:
            raw = fn(conn, int(run["id"]))
        except Exception:  # noqa: BLE001 - fall back to the run's own stats
            logger.exception("run_summary failed for run %s", run["id"])
    if not isinstance(raw, dict):
        raw = _fallback_summary(conn, run)
    summary = normalize_summary(raw, league["slug"])
    # run_summary only counts updated entities; name them from the run's own stats
    upd = _dict(stats_of(run["stats_json"]).get("updated_ids"))
    for etype, key in (("method", "updated_methods"), ("build", "updated_builds")):
        summary[key] = _items(_entity_rows(conn, etype, upd.get(etype)), etype, league["slug"])
    summary["empty"] = summary["empty"] and not (
        summary["updated_methods"] or summary["updated_builds"]
    )
    return summary


def _find_run_summary() -> Callable[[sqlite3.Connection, int], Any] | None:
    """The backend's run_summary(conn, run_id); None if the module is not available."""
    try:
        fn = importlib.import_module("poe2gp.research.summary").run_summary
    except (ImportError, AttributeError):
        return None
    return fn  # type: ignore[no-any-return]


def _plural(n: int, one: str) -> str:
    return f"{n} {one}{'' if n == 1 else 's'}"


def normalize_summary(raw: dict[str, Any], slug: str) -> dict[str, Any]:
    """Template-ready summary from a run_summary() dict."""
    new_methods = _items(raw.get("new_method_items"), "method", slug)
    new_builds = _items(raw.get("new_build_items"), "build", slug)
    views = _items(raw.get("character_view_items"), "build", slug)
    n_methods = max(_int(raw.get("new_methods")), len(new_methods))
    n_builds = max(_int(raw.get("new_builds")), len(new_builds))
    n_views = max(_int(raw.get("new_character_views")), len(views))
    changed = raw.get("movers_basis") == "confidence_change"
    movers = []
    for m in raw.get("top_movers") or []:
        if not isinstance(m, dict) or m.get("name") is None:
            continue
        etype = m.get("type") if m.get("type") in _TABLES else ""
        seg = "methods" if etype == "method" else "builds"
        delta = m.get("delta")
        movers.append(
            {
                "name": str(m["name"]),
                "type": etype,
                "url": f"/l/{slug}/{seg}/{m['id']}" if etype and m.get("id") is not None else "",
                "delta": delta if changed and isinstance(delta, int | float) else None,
                "after": m.get("after") if isinstance(m.get("after"), int | float) else None,
            }
        )
    srcs = raw.get("sources_by_kind") or {}
    return {
        "headline": " · ".join(
            [
                _plural(n_methods, "new method"),
                _plural(n_builds, "new build"),
                _plural(n_views, "new character view"),
            ]
        ),
        "n_methods": n_methods,
        "n_builds": n_builds,
        "n_views": n_views,
        "new_methods": new_methods,
        "new_builds": new_builds,
        "character_views": views,
        "updated_methods": [],
        "updated_builds": [],
        "movers": movers,
        "movers_note": "" if changed else str(raw.get("movers_note") or ""),
        "sources": (
            [{"kind": str(k), "count": _int(v)} for k, v in srcs.items() if _int(v)]
            if isinstance(srcs, dict)
            else []
        ),
        "empty": not (n_methods or n_builds or n_views),
    }


# --------------------------------------------------------------------------- sources


def sources_view(settings: Settings) -> list[dict[str, Any]] | None:
    """Rows for the sources panel, or None when the registry is not available (panel hidden)."""
    try:
        rows = importlib.import_module("poe2gp.research.sources").list_sources(settings)
    except (ImportError, AttributeError):
        return None
    except Exception:  # noqa: BLE001
        logger.exception("list_sources failed")
        return None
    return [
        {
            "id": str(r.get("id", "")),
            "label": str(r.get("label") or r.get("id") or ""),
            "mode": str(r.get("mode") or ""),
            "available": bool(r.get("available")),
            "reason": str(r.get("reason") or ""),
        }
        for r in rows
        if isinstance(r, dict)
    ]
