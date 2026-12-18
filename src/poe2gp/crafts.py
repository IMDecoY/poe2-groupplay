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
VALID_STATUSES = ("planned", "crafting", "done", "abandoned")
# Old callers and templates still post 'open'; it means "being worked on".
STATUS_ALIASES = {"open": "crafting"}
VALID_SOURCES = ("user", "build")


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
    status: str = "planned"
    source: str = "user"
    build_item_id: int | None = None
    build_id: int | None = None
    build_slot: str | None = None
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
    attempts: int = 1
    step_index: int | None = None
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
        source=str(row["source"]) if "source" in row.keys() else "user",
        build_item_id=(
            int(row["build_item_id"])
            if "build_item_id" in row.keys() and row["build_item_id"] is not None
            else None
        ),
        build_id=(
            int(row["build_id"])
            if "build_id" in row.keys() and row["build_id"] is not None
            else None
        ),
        build_slot=(
            str(row["build_slot"])
            if "build_slot" in row.keys() and row["build_slot"] is not None
            else None
        ),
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
        attempts=int(row["attempts"]) if "attempts" in row.keys() else 1,
        step_index=(
            int(row["step_index"])
            if "step_index" in row.keys() and row["step_index"] is not None
            else None
        ),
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
    source: str = "user",
    build_item_id: int | None = None,
    build_id: int | None = None,
    build_slot: str | None = None,
    status: str = "planned",
) -> int:
    """Insert a new craft; returns the new craft id."""
    title = title.strip()
    if not 1 <= len(title) <= MAX_TITLE:
        raise ValueError(f"title must be 1..{MAX_TITLE} characters")
    if not 1 <= ilvl <= 100:
        raise ValueError("ilvl must be between 1 and 100")
    if source not in VALID_SOURCES:
        raise ValueError(f"source must be one of {VALID_SOURCES}")
    status = STATUS_ALIASES.get(status, status)
    if status not in VALID_STATUSES:
        raise ValueError(f"status must be one of {VALID_STATUSES}")
    now = kb.now_iso()
    with db.transaction(conn):
        cur = conn.execute(
            """INSERT INTO crafts
                   (league_id, user_id, title, base_name, item_class, ilvl,
                    targets_json, status, source, build_item_id, build_id, build_slot,
                    created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                league_id,
                user_id,
                title,
                base_name,
                item_class,
                ilvl,
                json.dumps(targets, ensure_ascii=False),
                status,
                source,
                build_item_id,
                build_id,
                build_slot,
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


def _insert_step(
    conn: sqlite3.Connection,
    craft: sqlite3.Row,
    *,
    action: str,
    payload: list[dict[str, Any]],
    cost: float | None,
    item_text: str | None,
    attempts: int,
    step_index: int | None,
    user_id: int,
) -> int:
    """Insert one step row, touch the craft, and flip planned -> crafting (L4)."""
    craft_id = int(craft["id"])
    now = kb.now_iso()
    with db.transaction(conn):
        cur = conn.execute(
            """INSERT INTO craft_steps
                   (craft_id, action, currencies_json, cost_div, item_text,
                    attempts, step_index, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                craft_id,
                action,
                json.dumps(payload, ensure_ascii=False),
                cost,
                item_text,
                attempts,
                step_index,
                now,
            ),
        )
        step_id = int(cur.lastrowid or 0)
        if craft["status"] == "planned":
            conn.execute(
                "UPDATE crafts SET status = 'crafting', updated_at = ? WHERE id = ?",
                (now, craft_id),
            )
        else:
            conn.execute("UPDATE crafts SET updated_at = ? WHERE id = ?", (now, craft_id))
    log.info("step %s added to craft %s by user %s", step_id, craft_id, user_id)
    return step_id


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
    attempts: int = 1,
    step_index: int | None = None,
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
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    craft = _require_owner(conn, craft_id, user_id=user_id, is_admin=is_admin)
    return _insert_step(
        conn,
        craft,
        action=action,
        payload=payload,
        cost=cost,
        item_text=item_text,
        attempts=attempts,
        step_index=step_index,
        user_id=user_id,
    )


def log_path_step(
    conn: sqlite3.Connection,
    craft_id: int,
    user_id: int,
    *,
    action_title: str,
    currencies: list[tuple[str, float]],
    attempts: int,
    step_index: int | None,
    item_text: str | None = None,
    prices: dict[str, float],
    is_admin: bool = False,
) -> int:
    """Log one path step (L5): cost = sum(qty x live price) x attempts (owner or admin).

    ``currencies`` are ``(name, qty per attempt)`` and ``prices`` maps currency
    names to their live div prices -- no user-entered prices anywhere. A missing
    (or unusable) price makes the step's cost unknown (None). Returns the step id.
    """
    action = action_title.strip()
    if not 1 <= len(action) <= MAX_ACTION:
        raise ValueError(f"action must be 1..{MAX_ACTION} characters")
    if item_text is not None and len(item_text) > MAX_ITEM_TEXT:
        raise ValueError(f"item_text must be at most {MAX_ITEM_TEXT} characters")
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    payload: list[dict[str, Any]] = []
    per_try = 0.0
    known = True
    for name, qty in currencies:
        q = float(qty)
        if math.isnan(q) or math.isinf(q) or q < 0:
            raise ValueError("currency qty must be a finite number >= 0")
        payload.append({"name": name, "qty": qty})
        price = prices.get(name)
        if price is None or math.isnan(price) or math.isinf(price) or price < 0:
            known = False
        else:
            per_try += q * float(price)
    cost = per_try * attempts if known else None
    craft = _require_owner(conn, craft_id, user_id=user_id, is_admin=is_admin)
    return _insert_step(
        conn,
        craft,
        action=action,
        payload=payload,
        cost=cost,
        item_text=item_text,
        attempts=attempts,
        step_index=step_index,
        user_id=user_id,
    )


def set_status(
    conn: sqlite3.Connection,
    craft_id: int,
    status: str,
    *,
    user_id: int,
    is_admin: bool,
) -> None:
    """Set a craft's status (owner or admin only)."""
    status = STATUS_ALIASES.get(status, status)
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


def list_crafts(
    conn: sqlite3.Connection,
    league_id: int,
    *,
    limit: int = 100,
    user_id: int | None = None,
    status: str | None = None,
) -> list[Craft]:
    """All users' crafts in the league, newest updated first (optionally filtered)."""
    sql = """SELECT c.*, u.username AS owner_name
               FROM crafts c JOIN users u ON u.id = c.user_id
              WHERE c.league_id = ?"""
    args: list[Any] = [league_id]
    if user_id is not None:
        sql += " AND c.user_id = ?"
        args.append(user_id)
    if status is not None:
        status = STATUS_ALIASES.get(status, status)
        if status not in VALID_STATUSES:
            raise ValueError(f"status must be one of {VALID_STATUSES}")
        sql += " AND c.status = ?"
        args.append(status)
    sql += " ORDER BY c.updated_at DESC, c.id DESC LIMIT ?"
    args.append(limit)
    rows = conn.execute(sql, tuple(args)).fetchall()
    return [_row_to_craft(r) for r in rows]
