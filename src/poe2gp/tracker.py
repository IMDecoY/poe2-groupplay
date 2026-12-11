"""Tracker data access: groups, members, characters and gear checklists."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

logger = logging.getLogger(__name__)

CHARACTER_FIELDS: tuple[str, ...] = (
    "name",
    "class_name",
    "ascendancy",
    "level",
    "role",
    "build_id",
    "group_id",
    "source",
    "imported_at",
    "data_json",
)


def _check_fields(fields: dict[str, Any], allowed: tuple[str, ...], what: str) -> None:
    unknown = set(fields) - set(allowed)
    if unknown:
        raise ValueError(f"unknown {what} fields: {sorted(unknown)}")


def create_group(conn: sqlite3.Connection, league_id: int, name: str, owner_id: int) -> int:
    """Insert a group owned by ``owner_id`` (owner becomes a member)."""
    cur = conn.execute(
        "INSERT INTO groups (league_id, name, created_by) VALUES (?, ?, ?)",
        (league_id, name, owner_id),
    )
    assert cur.lastrowid is not None
    group_id = int(cur.lastrowid)
    add_member(conn, group_id, owner_id, role="owner")
    logger.debug("created group %d (%s) in league %d", group_id, name, league_id)
    return group_id


def add_member(
    conn: sqlite3.Connection, group_id: int, user_id: int, *, role: str = "member"
) -> None:
    """Add a user to a group (idempotent)."""
    conn.execute(
        "INSERT OR IGNORE INTO group_members (group_id, user_id, role_in_group) VALUES (?, ?, ?)",
        (group_id, user_id, role),
    )


def groups_for_user(conn: sqlite3.Connection, league_id: int, user_id: int) -> list[dict[str, Any]]:
    """Groups the user belongs to in a league, with member count."""
    rows = conn.execute(
        """
        SELECT g.*, (SELECT COUNT(*) FROM group_members gm WHERE gm.group_id = g.id) AS member_count
        FROM groups g JOIN group_members gm ON gm.group_id = g.id
        WHERE g.league_id = ? AND gm.user_id = ?
        ORDER BY g.name
        """,
        (league_id, user_id),
    )
    return [dict(r) for r in rows]


def get_group(conn: sqlite3.Connection, group_id: int) -> dict[str, Any] | None:
    """Group row dict with 'members' (incl. username) and 'characters' (incl. build_name)."""
    row = conn.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["members"] = [
        dict(r)
        for r in conn.execute(
            """
            SELECT gm.user_id, gm.role_in_group, u.username
            FROM group_members gm JOIN users u ON u.id = gm.user_id
            WHERE gm.group_id = ?
            ORDER BY gm.role_in_group, u.username
            """,
            (group_id,),
        )
    ]
    data["characters"] = [
        dict(r)
        for r in conn.execute(
            """
            SELECT c.*, u.username AS owner_username, b.name AS build_name
            FROM characters c
            JOIN users u ON u.id = c.user_id
            LEFT JOIN builds b ON b.id = c.build_id
            WHERE c.group_id = ?
            ORDER BY c.name
            """,
            (group_id,),
        )
    ]
    return data


def create_character(conn: sqlite3.Connection, user_id: int, league_id: int, **fields: Any) -> int:
    """Insert a character; 'name' is required."""
    _check_fields(fields, CHARACTER_FIELDS, "character")
    if "name" not in fields:
        raise ValueError("character requires 'name'")
    cols = ["user_id", "league_id", *fields]
    vals: list[Any] = [user_id, league_id, *fields.values()]
    sql = f"INSERT INTO characters ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
    cur = conn.execute(sql, vals)
    assert cur.lastrowid is not None
    logger.debug("created character %d (%s)", cur.lastrowid, fields["name"])
    return int(cur.lastrowid)


def update_character(conn: sqlite3.Connection, char_id: int, **fields: Any) -> None:
    """Update whitelisted character columns."""
    _check_fields(fields, CHARACTER_FIELDS, "character")
    if not fields:
        return
    set_clause = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(
        f"UPDATE characters SET {set_clause} WHERE id = ?",
        [*fields.values(), char_id],
    )


def get_character(conn: sqlite3.Connection, char_id: int) -> dict[str, Any] | None:
    """Character row dict with owner username and build name, or None."""
    row = conn.execute(
        """
        SELECT c.*, u.username AS owner_username, b.name AS build_name
        FROM characters c
        JOIN users u ON u.id = c.user_id
        LEFT JOIN builds b ON b.id = c.build_id
        WHERE c.id = ?
        """,
        (char_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def gear_checklist(conn: sqlite3.Connection, char_id: int) -> list[dict[str, Any]]:
    """Build items of the character's build LEFT JOIN character_gear (have/note)."""
    rows = conn.execute(
        """
        SELECT bi.id AS build_item_id, bi.slot, bi.item_name, bi.base_type, bi.kind,
               bi.priority, bi.note AS item_note, bi.mods_json, bi.seen_in, bi.source,
               COALESCE(cg.have, 0) AS have, cg.note AS gear_note
        FROM characters c
        JOIN build_items bi ON bi.build_id = c.build_id
        LEFT JOIN character_gear cg ON cg.build_item_id = bi.id AND cg.character_id = c.id
        WHERE c.id = ?
        ORDER BY bi.priority, bi.id
        """,
        (char_id,),
    )
    return [dict(r) for r in rows]


def set_gear(conn: sqlite3.Connection, char_id: int, build_item_id: int, have: bool) -> None:
    """Mark a build item as owned (or not) for a character."""
    conn.execute(
        """
        INSERT INTO character_gear (character_id, build_item_id, have) VALUES (?, ?, ?)
        ON CONFLICT(character_id, build_item_id) DO UPDATE SET have = excluded.have
        """,
        (char_id, build_item_id, 1 if have else 0),
    )
