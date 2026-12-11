"""End-of-run summary for the UI ("N new methods, N new builds, N new character views, ...")."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

TOP_MOVERS = 5
_TABLES = {"build": "builds", "method": "farm_methods"}


def _ids(stats: dict[str, Any], key: str, etype: str) -> list[int]:
    raw = (stats.get(key) or {}).get(etype) or []
    return [int(i) for i in raw if isinstance(i, int)]


def _entities(conn: sqlite3.Connection, etype: str, ids: list[int]) -> list[dict[str, Any]]:
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT id, slug, name FROM {_TABLES[etype]} WHERE id IN ({marks}) ORDER BY id", ids
    ).fetchall()
    return [{"id": r["id"], "slug": r["slug"], "name": r["name"]} for r in rows]


def run_summary(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    """Summary of one research run. Raises ValueError for an unknown run id.

    Keys of the returned dict (all always present):

    - ``run_id``, ``league_id``, ``status`` (the run's status), ``finished`` (bool)
    - ``new_methods`` / ``updated_methods`` / ``new_builds`` / ``updated_builds``: int counts
      (an entity created in this run is "new", never also "updated")
    - ``new_method_items`` / ``new_build_items``: ``[{"id", "slug", "name"}, ...]`` for the new ones
    - ``new_character_views``: int, builds whose reference PoB (the build page's "character view")
      was set for the first time in this run; ``updated_character_views``: replaced by a better one
    - ``character_view_items``: ``[{"id", "slug", "name"}, ...]`` of the new ones
    - ``sources_by_kind``: ``{kind: n}`` of distinct sources that contributed claims in this run
      (kinds as in ``sources.kind``: reddit, youtube, forum, guide, pob, ...); ``sources_total``
    - ``fetched``, ``blocked``, ``snippets``, ``queries``, ``results``, ``docs_relevant``: ints
      copied from the run's stats
    - ``top_movers``: up to 5 of ``{"type": "method"|"build", "id", "slug", "name", "before",
      "after", "delta"}``, biggest confidence increase first
    - ``movers_basis``: ``"confidence_change"`` (before/after snapshots of this run exist) or
      ``"top_confidence"`` (no history for this run: the movers are simply the most confident
      entities, ``before`` is None and ``delta`` is 0.0); ``movers_note``: a sentence saying so
    - ``headline``: ready-made one-liner, e.g. "2 new methods, 1 new build, 3 new character views"
    """
    run = conn.execute("SELECT * FROM research_runs WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        raise ValueError(f"research run {run_id} not found")
    try:
        stats: dict[str, Any] = json.loads(run["stats_json"] or "{}")
    except ValueError:
        stats = {}
    gear = stats.get("gear") if isinstance(stats.get("gear"), dict) else {}

    new_m, new_b = _ids(stats, "new_ids", "method"), _ids(stats, "new_ids", "build")
    upd_m, upd_b = _ids(stats, "updated_ids", "method"), _ids(stats, "updated_ids", "build")
    view_new = [int(i) for i in gear.get("ref_new_ids", []) if isinstance(i, int)]
    view_upd = [int(i) for i in gear.get("ref_updated_ids", []) if isinstance(i, int)]

    kinds = {
        r["kind"]: r["n"]
        for r in conn.execute(
            "SELECT s.kind, COUNT(DISTINCT s.id) AS n FROM claims c "
            "JOIN sources s ON s.id = c.source_id WHERE c.run_id = ? GROUP BY s.kind "
            "ORDER BY n DESC, s.kind",
            (run_id,),
        )
    }
    movers, basis, note = _movers(conn, run_id, int(run["league_id"]))

    out: dict[str, Any] = {
        "run_id": run_id,
        "league_id": int(run["league_id"]),
        "status": run["status"],
        "finished": run["finished_at"] is not None,
        "new_methods": len(new_m),
        "updated_methods": len(upd_m),
        "new_builds": len(new_b),
        "updated_builds": len(upd_b),
        "new_method_items": _entities(conn, "method", new_m),
        "new_build_items": _entities(conn, "build", new_b),
        "new_character_views": len(view_new),
        "updated_character_views": len(view_upd),
        "character_view_items": _entities(conn, "build", view_new),
        "sources_by_kind": kinds,
        "sources_total": sum(kinds.values()),
        "top_movers": movers,
        "movers_basis": basis,
        "movers_note": note,
    }
    for key in ("fetched", "blocked", "snippets", "queries", "results", "docs_relevant"):
        out[key] = int(stats.get(key) or 0)
    out["headline"] = _headline(out)
    return out


def _headline(s: dict[str, Any]) -> str:
    def part(n: int, one: str, many: str) -> str:
        return f"{n} {one if n == 1 else many}"

    return ", ".join(
        [
            part(s["new_methods"], "new method", "new methods"),
            part(s["new_builds"], "new build", "new builds"),
            part(s["new_character_views"], "new character view", "new character views"),
        ]
    )


def _movers(
    conn: sqlite3.Connection, run_id: int, league_id: int
) -> tuple[list[dict[str, Any]], str, str]:
    rows: list[dict[str, Any]] = []
    # a run that started with no entities stores no 'before' rows, but its 'after' rows prove
    # that snapshots were taken (everything it created rose from 0)
    have_before = conn.execute(
        "SELECT 1 FROM run_scores WHERE run_id = ? LIMIT 1", (run_id,)
    ).fetchone()
    # Once the run has 'after' rows they are the whole truth: entities without one were created
    # later (by another run) and must not show up here. Until then (run still going) the current
    # confidence stands in for 'after'.
    have_after = conn.execute(
        "SELECT 1 FROM run_scores WHERE run_id = ? AND phase = 'after' LIMIT 1", (run_id,)
    ).fetchone()
    for etype, table in _TABLES.items():
        for r in conn.execute(
            f"SELECT e.id, e.slug, e.name, e.confidence AS now_conf, "
            f"b.confidence AS before_conf, a.confidence AS after_conf "
            f"FROM {table} e "
            f"LEFT JOIN run_scores b ON b.run_id = ? AND b.entity_type = ? "
            f"AND b.entity_id = e.id AND b.phase = 'before' "
            f"LEFT JOIN run_scores a ON a.run_id = ? AND a.entity_type = ? "
            f"AND a.entity_id = e.id AND a.phase = 'after' "
            f"WHERE e.league_id = ? AND e.status != 'rejected'",
            (run_id, etype, run_id, etype, league_id),
        ):
            if have_after is not None and r["after_conf"] is None:
                continue
            after = r["after_conf"] if r["after_conf"] is not None else r["now_conf"]
            rows.append(
                {
                    "type": etype,
                    "id": r["id"],
                    "slug": r["slug"],
                    "name": r["name"],
                    "before": r["before_conf"],
                    "after": float(after or 0.0),
                    "has_before": have_before is not None,
                }
            )
    if have_before is not None:
        for row in rows:
            # an entity created during the run has no 'before': it rose from 0
            row["delta"] = row["after"] - float(row["before"] or 0.0)
            row["before"] = float(row["before"] or 0.0)
        ranked = sorted((r for r in rows if r["delta"] > 0), key=lambda r: -r["delta"])
        basis, note = "confidence_change", "Biggest confidence increase during this run."
    else:
        for row in rows:
            row["delta"] = 0.0
        ranked = sorted(rows, key=lambda r: -r["after"])
        basis = "top_confidence"
        note = "No score history for this run: showing the most confident entries instead."
    out = []
    for row in ranked[:TOP_MOVERS]:
        row.pop("has_before", None)
        out.append(row)
    return out, basis, note
