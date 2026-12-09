"""Farm log: parse loot lines, record sessions, aggregate div per hour."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from poe2gp import db, prices

_QTY_RE = re.compile(r"^(?P<qty>\d+(?:\.\d+)?)\s*[xX]\s*(?P<rest>.+)$")
_UNIT_RE = re.compile(r"^(?P<item>.+?)\s*@\s*(?P<value>\d+(?:\.\d+)?)$")


def parse_loot(text: str) -> list[dict[str, Any]]:
    """Parse loot lines.

    Supported: '3 x Divine Orb', '3x Divine Orb', 'Divine Orb' (qty 1),
    '2 x Foo @ 0.5' (manual unit value 0.5). Blank lines are skipped.
    """
    lines: list[dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        qty = 1.0
        unit: float | None = None
        item = line
        m = _QTY_RE.match(line)
        if m is not None:
            qty = float(m.group("qty"))
            item = m.group("rest").strip()
        m2 = _UNIT_RE.match(item)
        if m2 is not None:
            item = m2.group("item").strip()
            unit = float(m2.group("value"))
        lines.append(
            {
                "item": item,
                "qty": qty,
                "unit_value_div": unit,
                "manual": 1 if unit is not None else 0,
            }
        )
    return lines


def add_session(
    conn: sqlite3.Connection,
    *,
    league_id: int,
    group_id: int,
    method_id: int | None,
    started_at: str,
    duration_min: int,
    maps_run: int | None = None,
    party_size: int | None = None,
    notes: str | None = None,
    created_by: int | None = None,
    loot: Iterable[dict[str, Any]] = (),
    total_value_div: float | None = None,
) -> int:
    """Insert a farm session and its loot rows; returns the new session id.

    ``total_value_div`` is a manual override and is stored as given; when None the total is
    computed from the loot rows and the current price cache whenever it is read.
    """
    lines = list(loot)
    # total_value_div is only stored for a manual override; NULL means "value the loot rows
    # against the current price cache at read time" (see session_values).
    with db.transaction(conn):
        cur = conn.execute(
            """INSERT INTO farm_sessions
                   (league_id, group_id, method_id, started_at, duration_min,
                    maps_run, party_size, total_value_div, notes, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                league_id,
                group_id,
                method_id,
                started_at,
                duration_min,
                maps_run,
                party_size,
                total_value_div,
                notes,
                created_by,
            ),
        )
        session_id = int(cur.lastrowid or 0)
        for line in lines:
            item = str(line.get("item") or "").strip()
            if not item:
                continue
            unit = line.get("unit_value_div")
            conn.execute(
                """INSERT INTO farm_session_loot
                       (session_id, item, qty, unit_value_div, manual)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    session_id,
                    item,
                    _qty(line.get("qty")),
                    None if unit is None else float(unit),
                    int(line.get("manual") or 0),
                ),
            )
    return session_id


def _qty(raw: Any) -> float:
    """Loot quantity; a missing qty means 1 but an explicit 0 stays 0."""
    return 1.0 if raw is None else float(raw)


def session_values(
    conn: sqlite3.Connection, league_id: int, group_id: int
) -> dict[int, dict[str, Any]]:
    """Effective value per session: ``{session_id: {"total": float, "unpriced": [item, ...]}}``.

    A stored total (manual override) wins; otherwise loot rows are valued at read time
    (manual unit values first, then the current price cache). Unpriced items count as 0.
    """
    price_map = prices.price_map(conn, league_id)
    loot: dict[int, list[sqlite3.Row]] = {}
    for row in conn.execute(
        """SELECT l.session_id, l.item, l.qty, l.unit_value_div
           FROM farm_session_loot l JOIN farm_sessions s ON s.id = l.session_id
           WHERE s.league_id = ? AND s.group_id = ?""",
        (league_id, group_id),
    ):
        loot.setdefault(int(row["session_id"]), []).append(row)
    out: dict[int, dict[str, Any]] = {}
    for sess in conn.execute(
        "SELECT id, total_value_div FROM farm_sessions WHERE league_id = ? AND group_id = ?",
        (league_id, group_id),
    ):
        total = 0.0
        unpriced: list[str] = []
        for row in loot.get(int(sess["id"]), []):
            unit = row["unit_value_div"]
            if unit is None:
                unit = price_map.get(str(row["item"]).lower())
            if unit is None:
                if row["item"] not in unpriced:
                    unpriced.append(str(row["item"]))
                continue
            total += _qty(row["qty"]) * float(unit)
        if sess["total_value_div"] is not None:  # manual override: loot pricing is irrelevant
            total = float(sess["total_value_div"])
            unpriced = []
        out[int(sess["id"])] = {"total": total, "unpriced": unpriced}
    return out


def _session_rows(
    conn: sqlite3.Connection, league_id: int, group_id: int, key_sql: str, label_sql: str, join: str
) -> list[sqlite3.Row]:
    return conn.execute(
        f"""SELECT fs.id, fs.duration_min, {key_sql} AS key_id, {label_sql} AS label
            FROM farm_sessions fs {join}
            WHERE fs.league_id = ? AND fs.group_id = ?""",  # noqa: S608 - fixed fragments only
        (league_id, group_id),
    ).fetchall()


def profit_per_hour(
    conn: sqlite3.Connection, league_id: int, group_id: int
) -> list[dict[str, Any]]:
    """Sessions, hours and div/hour per farm method, best first."""
    rows = _session_rows(
        conn,
        league_id,
        group_id,
        "fs.method_id",
        "fm.name",
        "LEFT JOIN farm_methods fm ON fm.id = fs.method_id",
    )
    values = session_values(conn, league_id, group_id)
    return _shape(rows, values, lambda label: "Unassigned" if label is None else str(label))


def per_player(conn: sqlite3.Connection, league_id: int, group_id: int) -> list[dict[str, Any]]:
    """Sessions, hours and div/hour per player, best first."""
    rows = _session_rows(
        conn,
        league_id,
        group_id,
        "fs.created_by",
        "u.username",
        "LEFT JOIN users u ON u.id = fs.created_by",
    )
    values = session_values(conn, league_id, group_id)
    return _shape(rows, values, lambda label: "Unknown" if label is None else str(label))


def _shape(
    rows: Sequence[sqlite3.Row],
    values: dict[int, dict[str, Any]],
    label_of: Callable[[Any], str],
) -> list[dict[str, Any]]:
    groups: dict[Any, dict[str, Any]] = {}
    for row in rows:
        g = groups.setdefault(
            row["key_id"],
            {"label": row["label"], "sessions": 0, "minutes": 0, "div_total": 0.0},
        )
        g["sessions"] += 1
        g["minutes"] += int(row["duration_min"] or 0)
        g["div_total"] += float(values.get(int(row["id"]), {}).get("total", 0.0))
    out: list[dict[str, Any]] = []
    for key_id, g in groups.items():
        hours = g["minutes"] / 60.0
        out.append(
            {
                "key_id": key_id,
                "label": label_of(g["label"]),
                "sessions": g["sessions"],
                "hours": hours,
                "div_total": g["div_total"],
                "div_per_hour": (g["div_total"] / hours) if hours else 0.0,
            }
        )
    out.sort(key=lambda d: -d["div_per_hour"])
    return out
