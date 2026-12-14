"""Craft log: save planned crafts, log steps with costs, list group crafts."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from poe2gp import db, kb

log = logging.getLogger(__name__)

MAX_TITLE = 120
MAX_ACTION = 200
MAX_ITEM_TEXT = 8192
MAX_QTY = 10000
VALID_STATUSES = ("open", "done", "abandoned")


@dataclass(frozen=True)
class Craft:
    id: int
    league_id: int
    user_id: int
    title: str
    base_name: str
    item_class: str
    ilvl: int
    targets: list[dict[str, Any]] = field(default_factory=list)
    status: str = "open"
    created_at: str = ""
    updated_at: str = ""
    owner_name: str = ""


@dataclass(frozen=True)
class CraftStep:
    id: int
    craft_id: int
    action: str
    currencies: list[dict[str, Any]] = field(default_factory=list)
    cost_div: float | None = None
    item_text: str | None = None
    created_at: str = ""


def _row_to_craft(row: sqlite3.Row) -> Craft:
    targets: list[dict[str, Any]] = json.loads(row["targets_json"])
    return Craft(
        id=int(row["id"]),
        league_id=int(row["league_id"]),
        user_id=int(row["user_id"]),
        title=str(row["title"]),
        base_name=str(row["base_name"]),
        item_class=str(row["item_class"]),
        ilvl=int(row["ilvl"]),
        targets=targets,
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        owner_name=str(row["owner_name"]) if "owner_name" in row.keys() else "",
    )


def _row_to_step(row: sqlite3.Row) -> CraftStep:
    currencies: list[dict[str, Any]] = json.loads(row["currencies_json"])
    return CraftStep(
        id=int(row["id"]),
        craft_id=int(row["craft_id"]),
        action=str(row["action"]),
        currencies=currencies,
        cost_div=None if row["cost_div"] is None else float(row["cost_div"]),
        item_text=None if row["item_text"] is None else str(row["item_text"]),
        created_at=str(row["created_at"]),
    )


def create_craft(
    conn: sqlite3.Connection,
    *,
    league_id: int,
    user_id: int,
    title: str,
    base_name: str,
    item_class: str,
    ilvl: int,
    targets: list[dict[str, Any]],
) -> int:
    """Insert a new craft; returns the new craft id."""
    title = title.strip()
    if not 1 <= len(title) <= MAX_TITLE:
        raise ValueError(f"title must be 1..{MAX_TITLE} characters")
    if not 1 <= ilvl <= 100:
        raise ValueError("ilvl must be between 1 and 100")
    now = kb.now_iso()
    with db.transaction(conn):
        cur = conn.execute(
            """INSERT INTO crafts
                   (league_id, user_id, title, base_name, item_class, ilvl,
                    targets_json, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)""",
            (
                league_id,
                user_id,
                title,
                base_name,
                item_class,
                ilvl,
                json.dumps(targets, ensure_ascii=False),
                now,
                now,
            ),
        )
        craft_id = int(cur.lastrowid or 0)
    log.info("craft %s created by user %s in league %s", craft_id, user_id, league_id)
    return craft_id


def _require_owner(
    conn: sqlite3.Connection, craft_id: int, *, user_id: int, is_admin: bool
) -> sqlite3.Row:
    row = conn.execute("SELECT c.* FROM crafts c WHERE c.id = ?", (craft_id,)).fetchone()
    if row is None:
        raise KeyError(f"craft {craft_id} not found")
    if not is_admin and int(row["user_id"]) != user_id:
        raise PermissionError(f"user {user_id} does not own craft {craft_id}")
    return row


def add_step(
    conn: sqlite3.Connection,
    craft_id: int,
    *,
    user_id: int,
    is_admin: bool,
    action: str,
    currencies: list[tuple[str, int]],
    cost_div: float | None = None,
    item_text: str | None = None,
) -> int:
    """Append a step to a craft (owner or admin only); returns the step id."""
    action = action.strip()
    if not 1 <= len(action) <= MAX_ACTION:
        raise ValueError(f"action must be 1..{MAX_ACTION} characters")
    if item_text is not None and len(item_text) > MAX_ITEM_TEXT:
        raise ValueError(f"item_text must be at most {MAX_ITEM_TEXT} characters")
    payload = []
    for name, qty in currencies:
        q = int(qty)
        if not 1 <= q <= MAX_QTY:
            raise ValueError(f"currency qty must be 1..{MAX_QTY}")
        payload.append({"name": name, "qty": q})
    cost = None if cost_div is None else float(cost_div)
    if cost is not None and (math.isnan(cost) or math.isinf(cost) or cost < 0):
        raise ValueError("cost_div must be a finite number >= 0")
    _require_owner(conn, craft_id, user_id=user_id, is_admin=is_admin)
    now = kb.now_iso()
    with db.transaction(conn):
        cur = conn.execute(
            """INSERT INTO craft_steps
                   (craft_id, action, currencies_json, cost_div, item_text, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                craft_id,
                action,
                json.dumps(payload, ensure_ascii=False),
                cost,
                item_text,
                now,
            ),
        )
        step_id = int(cur.lastrowid or 0)
        conn.execute("UPDATE crafts SET updated_at = ? WHERE id = ?", (now, craft_id))
    log.info("step %s added to craft %s by user %s", step_id, craft_id, user_id)
    return step_id


def set_status(
    conn: sqlite3.Connection,
    craft_id: int,
    status: str,
    *,
    user_id: int,
    is_admin: bool,
) -> None:
    """Set a craft's status (owner or admin only)."""
    if status not in VALID_STATUSES:
        raise ValueError(f"status must be one of {VALID_STATUSES}")
    _require_owner(conn, craft_id, user_id=user_id, is_admin=is_admin)
    with db.transaction(conn):
        conn.execute(
            "UPDATE crafts SET status = ?, updated_at = ? WHERE id = ?",
            (status, kb.now_iso(), craft_id),
        )
    log.info("craft %s set to %s by user %s", craft_id, status, user_id)


def delete_step(
    conn: sqlite3.Connection,
    step_id: int,
    *,
    user_id: int,
    is_admin: bool,
) -> None:
    """Delete a step (owner of its craft or admin only)."""
    row = conn.execute("SELECT craft_id FROM craft_steps WHERE id = ?", (step_id,)).fetchone()
    if row is None:
        raise KeyError(f"step {step_id} not found")
    _require_owner(conn, int(row["craft_id"]), user_id=user_id, is_admin=is_admin)
    with db.transaction(conn):
        conn.execute("DELETE FROM craft_steps WHERE id = ?", (step_id,))
        conn.execute(
            "UPDATE crafts SET updated_at = ? WHERE id = ?",
            (kb.now_iso(), int(row["craft_id"])),
        )
    log.info("step %s deleted by user %s", step_id, user_id)


def get_craft(conn: sqlite3.Connection, craft_id: int) -> Craft | None:
    """Fetch one craft (with owner display name) or None."""
    row = conn.execute(
        """SELECT c.*, u.username AS owner_name
             FROM crafts c JOIN users u ON u.id = c.user_id
            WHERE c.id = ?""",
        (craft_id,),
    ).fetchone()
    return None if row is None else _row_to_craft(row)


def list_steps(conn: sqlite3.Connection, craft_id: int) -> list[CraftStep]:
    """All steps of a craft in log order."""
    rows = conn.execute(
        "SELECT * FROM craft_steps WHERE craft_id = ? ORDER BY id", (craft_id,)
    ).fetchall()
    return [_row_to_step(r) for r in rows]


def total_cost(steps: list[CraftStep]) -> tuple[float, int]:
    """(known div total, count of steps with unknown cost)."""
    known = sum(s.cost_div for s in steps if s.cost_div is not None)
    unknown = sum(1 for s in steps if s.cost_div is None)
    return known, unknown


def list_crafts(conn: sqlite3.Connection, league_id: int, *, limit: int = 100) -> list[Craft]:
    """All users' crafts in the league, newest updated first."""
    rows = conn.execute(
        """SELECT c.*, u.username AS owner_name
             FROM crafts c JOIN users u ON u.id = c.user_id
            WHERE c.league_id = ?
            ORDER BY c.updated_at DESC, c.id DESC
            LIMIT ?""",
        (league_id, limit),
    ).fetchall()
    return [_row_to_craft(r) for r in rows]
