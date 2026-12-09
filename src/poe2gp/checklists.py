"""Checklist templates, items and per-user ticks for groups."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from poe2gp.db import transaction

logger = logging.getLogger(__name__)

__all__ = [
    "create_template",
    "add_item",
    "list_templates",
    "toggle",
    "group_grid",
    "seed_default_templates",
]

_DEFAULT_TEMPLATES: tuple[tuple[str, str, tuple[tuple[str, str | None], ...]], ...] = (
    (
        "Campaign",
        "player",
        (
            ("Act 1", "campaign"),
            ("Act 2", "campaign"),
            ("Act 3", "campaign"),
            ("Act 4", "campaign"),
            ("Interlude 1", "campaign"),
            ("Interlude 2", "campaign"),
            ("Interlude 3", "campaign"),
        ),
    ),
    (
        "Endgame / Atlas",
        "player",
        (
            ("First map", "atlas"),
            ("Tier 15 maps", "atlas"),
            ("Pinnacle boss 1", "atlas"),
            ("Pinnacle boss 2", "atlas"),
            ("Pinnacle boss 3", "atlas"),
            ("Pinnacle boss 4", "atlas"),
        ),
    ),
    (
        "Group-play setup",
        "group",
        (
            ("Pick farm method", "setup"),
            ("Assign roles", "setup"),
            ("Check presence/aura non-stacking", "setup"),
            ("Culler rarity gear", "setup"),
            ("Agree loot allocation", "setup"),
        ),
    ),
)


def create_template(conn: sqlite3.Connection, name: str, scope: str = "player") -> int:
    """Insert a checklist template; returns its id. Raises sqlite3.IntegrityError on dup name."""
    if scope not in ("player", "group"):
        raise ValueError(f"invalid scope: {scope!r}")
    cur = conn.execute("INSERT INTO checklist_templates (name, scope) VALUES (?, ?)", (name, scope))
    template_id = int(cur.lastrowid)  # type: ignore[arg-type]
    logger.info("checklist template %r created (id=%d)", name, template_id)
    return template_id


def add_item(
    conn: sqlite3.Connection,
    template_id: int,
    label: str,
    *,
    category: str | None = None,
    ord: int | None = None,
) -> int:
    """Append a checklist item (ord defaults to one past the last); returns its id."""
    if ord is None:
        row = conn.execute(
            "SELECT COALESCE(MAX(ord), -1) + 1 AS next_ord"
            " FROM checklist_items WHERE template_id = ?",
            (template_id,),
        ).fetchone()
        ord = int(row["next_ord"])
    cur = conn.execute(
        "INSERT INTO checklist_items (template_id, ord, label, category) VALUES (?, ?, ?, ?)",
        (template_id, ord, label, category),
    )
    item_id = int(cur.lastrowid)  # type: ignore[arg-type]
    logger.debug("checklist item %r added (template=%d id=%d)", label, template_id, item_id)
    return item_id


def list_templates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """All templates with their items (ordered by ord, id)."""
    templates = [
        dict(r) for r in conn.execute("SELECT * FROM checklist_templates ORDER BY name").fetchall()
    ]
    items = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM checklist_items ORDER BY template_id, ord, id"
        ).fetchall()
    ]
    by_template: dict[int, list[dict[str, Any]]] = {}
    for item in items:
        by_template.setdefault(int(item["template_id"]), []).append(item)
    for template in templates:
        template["items"] = by_template.get(int(template["id"]), [])
    return templates


def toggle(
    conn: sqlite3.Connection,
    item_id: int,
    user_id: int,
    group_id: int,
    done: bool,
    now: str,
) -> None:
    """Set or clear one user's tick for an item within a group."""
    if done:
        conn.execute(
            """
            INSERT INTO checklist_ticks (item_id, user_id, group_id, done_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(item_id, user_id, group_id) DO UPDATE SET done_at = excluded.done_at
            """,
            (item_id, user_id, group_id, now),
        )
    else:
        conn.execute(
            "DELETE FROM checklist_ticks WHERE item_id = ? AND user_id = ? AND group_id = ?",
            (item_id, user_id, group_id),
        )


def group_grid(
    conn: sqlite3.Connection, template_id: int, group_id: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[tuple[int, int]]]:
    """Return (items, members, done) for a template in a group.

    ``members`` rows have ``user_id`` and ``username``; ``done`` holds
    ``(item_id, user_id)`` pairs that are ticked.
    """
    items = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM checklist_items WHERE template_id = ? ORDER BY ord, id",
            (template_id,),
        ).fetchall()
    ]
    members = [
        dict(r)
        for r in conn.execute(
            """
            SELECT gm.user_id, u.username
            FROM group_members gm JOIN users u ON u.id = gm.user_id
            WHERE gm.group_id = ?
            ORDER BY u.username
            """,
            (group_id,),
        ).fetchall()
    ]
    done = {
        (int(r["item_id"]), int(r["user_id"]))
        for r in conn.execute(
            """
            SELECT item_id, user_id FROM checklist_ticks
            WHERE group_id = ? AND item_id IN (
                SELECT id FROM checklist_items WHERE template_id = ?
            )
            """,
            (group_id, template_id),
        ).fetchall()
    }
    return items, members, done


def seed_default_templates(conn: sqlite3.Connection) -> list[str]:
    """Insert the default templates if missing (idempotent); returns names created."""
    created: list[str] = []
    with transaction(conn):
        existing = {r["name"] for r in conn.execute("SELECT name FROM checklist_templates")}
        for name, scope, items in _DEFAULT_TEMPLATES:
            if name in existing:
                continue
            template_id = create_template(conn, name, scope)
            for label, category in items:
                add_item(conn, template_id, label, category=category)
            created.append(name)
    if created:
        logger.info("seeded %d default checklist templates: %s", len(created), ", ".join(created))
    return created
