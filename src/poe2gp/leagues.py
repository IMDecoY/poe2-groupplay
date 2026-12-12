"""League model: parsing poe.ninja index state, trade2 leagues, and syncing the DB."""

from __future__ import annotations

import logging
import re
import sqlite3
from typing import Any

import httpx

from poe2gp import db

logger = logging.getLogger(__name__)

NINJA_INDEX_URL = "https://poe.ninja/poe2/api/data/index-state"
TRADE_LEAGUES_URL = "https://www.pathofexile.com/api/trade2/data/leagues"
# permanent leagues; at 1.0 GGG moved early-access characters into "Early Access"
PERMANENT = {"Standard", "Hardcore", "Early Access", "HC Early Access"}

USER_AGENT = "poe2-groupplay/0.1"
TIMEOUT = 20.0

UPCOMING_LEAGUE_NAME = "Conquerors of Wraeclast"
UPCOMING_PATCH = "1.0.0"
UPCOMING_START_AT = "2026-12-11T20:00:00Z"

VALID_STATUS = ("current", "upcoming", "legacy")

_PERMANENT_SORT = 100
_HARDCORE_SORT = 101

_SSF_RE = re.compile(r"(?<![A-Za-z0-9])SSF(?![A-Za-z0-9])")
_SLUG_STRIP_RE = re.compile(r"[^a-z0-9]+")

_CURRENT_KEYS = ("economyLeagues", "buildLeagues")
_LEGACY_KEYS = ("oldEconomyLeagues", "oldBuildLeagues")


def slugify(name: str) -> str:
    """Lowercase and drop every non-alphanumeric character."""
    return _SLUG_STRIP_RE.sub("", name.lower())


def _is_skipped(name: str) -> bool:
    return name.startswith("Exilecon") or bool(_SSF_RE.search(name))


def parse_index_state(data: dict) -> list[dict]:
    """Turn a poe.ninja index-state payload into league dicts (current wins on duplicates)."""
    by_name: dict[str, dict] = {}
    for status, keys in (("current", _CURRENT_KEYS), ("legacy", _LEGACY_KEYS)):
        for key in keys:
            for position, entry in enumerate(data.get(key) or []):
                name = entry.get("name")
                if not name or entry.get("isPrivate") or _is_skipped(name):
                    continue
                if name in by_name:
                    continue
                by_name[name] = {
                    "name": name,
                    "slug": slugify(name),
                    "ninja_url": entry.get("url"),
                    "hardcore": bool(entry.get("hardcore")),
                    "status": status,
                    "ninja_index": position,
                }
    return list(by_name.values())


def _get_json(client: httpx.Client, url: str) -> dict:
    response = client.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError(f"{url}: expected a JSON object, got {type(data).__name__}")
    return data


def _trade_league_names(data: dict) -> set[str]:
    names: set[str] = set()
    for entry in data.get("result") or []:
        if entry.get("realm") != "poe2":
            continue
        name = entry.get("id") or entry.get("text")
        if name:
            names.add(str(name))
    return names


def _sort_for(name: str) -> int:
    if name == "Hardcore":
        return _HARDCORE_SORT
    return _PERMANENT_SORT if name in PERMANENT else 0


def sync_leagues(conn: sqlite3.Connection, client: httpx.Client) -> dict:
    """Fetch ninja + trade2 league data and upsert it. Returns counts and an optional error."""
    try:
        index_data = _get_json(client, NINJA_INDEX_URL)
        trade_data = _get_json(client, TRADE_LEAGUES_URL)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("league sync failed: %s", exc)
        return {"added": 0, "updated": 0, "error": str(exc)}

    leagues = parse_index_state(index_data)
    trade_names = _trade_league_names(trade_data)
    for league in leagues:
        if league["name"] in trade_names:
            league["status"] = "current"

    added = 0
    updated = 0
    with db.transaction(conn):
        for league in leagues:
            row = conn.execute(
                "SELECT id, status, admin_edited FROM leagues WHERE name = ?", (league["name"],)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO leagues"
                    " (slug, name, ninja_url, trade_id, status, hardcore, sort, ninja_index)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        league["slug"],
                        league["name"],
                        league["ninja_url"],
                        league["name"],
                        league["status"],
                        int(league["hardcore"]),
                        _sort_for(league["name"]),
                        league["ninja_index"],
                    ),
                )
                added += 1
                continue
            if row["admin_edited"]:
                conn.execute(
                    "UPDATE leagues SET ninja_url = ?, hardcore = ?, status = ?,"
                    " ninja_index = ? WHERE id = ?",
                    (
                        league["ninja_url"],
                        int(league["hardcore"]),
                        league["status"],
                        league["ninja_index"],
                        row["id"],
                    ),
                )
                updated += 1
                continue
            status = league["status"]
            if row["status"] == "upcoming" and status == "current":
                logger.info("league %s started: upcoming -> current", league["name"])
            conn.execute(
                "UPDATE leagues SET status = ?, ninja_url = ?, hardcore = ?, sort = ?,"
                " ninja_index = ? WHERE id = ?",
                (
                    status,
                    league["ninja_url"],
                    int(league["hardcore"]),
                    _sort_for(league["name"]),
                    league["ninja_index"],
                    row["id"],
                ),
            )
            updated += 1
    logger.info("league sync: %d added, %d updated", added, updated)
    return {"added": added, "updated": updated, "error": None}


def seed_upcoming(conn: sqlite3.Connection) -> None:
    """Idempotently insert the announced Conquerors of Wraeclast league."""
    exists = conn.execute(
        "SELECT 1 FROM leagues WHERE name = ?", (UPCOMING_LEAGUE_NAME,)
    ).fetchone()
    if exists is not None:
        return
    conn.execute(
        "INSERT INTO leagues (slug, name, ninja_url, trade_id, patch, start_at, status, hardcore)"
        " VALUES (?, ?, NULL, ?, ?, ?, 'upcoming', 0)",
        (
            slugify(UPCOMING_LEAGUE_NAME),
            UPCOMING_LEAGUE_NAME,
            UPCOMING_LEAGUE_NAME,
            UPCOMING_PATCH,
            UPCOMING_START_AT,
        ),
    )
    logger.info("seeded upcoming league %s", UPCOMING_LEAGUE_NAME)


_PERM_SQL = ", ".join(f"'{n}'" for n in sorted(PERMANENT))
_LIST_ORDER_SQL = f"""
SELECT * FROM leagues
ORDER BY
    CASE
        WHEN status IN ('current', 'upcoming') AND name NOT IN ({_PERM_SQL}) THEN 0
        WHEN status = 'legacy' THEN 1
        ELSE 2
    END,
    CASE WHEN status IN ('current', 'upcoming') AND name NOT IN ({_PERM_SQL})
         THEN start_at END DESC,
    CASE WHEN status IN ('current', 'upcoming') AND name NOT IN ({_PERM_SQL})
         THEN name END,
    CASE WHEN status = 'legacy' THEN hardcore ELSE 1 END,
    CASE WHEN status = 'legacy' THEN COALESCE(end_at, start_at) END DESC,
    CASE WHEN status = 'legacy' THEN COALESCE(ninja_index, sort) ELSE 0 END,
    CASE WHEN status = 'legacy' THEN -id ELSE 0 END,
    sort
"""


def list_leagues(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Active/upcoming leagues first (start_at desc, then name), then legacy, then permanent."""
    return list(conn.execute(_LIST_ORDER_SQL).fetchall())


def get_league(conn: sqlite3.Connection, slug: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM leagues WHERE slug = ?", (slug,)).fetchone()


def default_league(conn: sqlite3.Connection) -> sqlite3.Row | None:
    rows = list_leagues(conn)
    return rows[0] if rows else None


def update_league(
    conn: sqlite3.Connection,
    slug: str,
    *,
    patch: str | None = None,
    start_at: str | None = None,
    end_at: str | None = None,
    status: str | None = None,
    clear: frozenset[str] = frozenset(),
) -> None:
    """Admin edit: set the given fields and mark the row admin-edited.

    ``None`` fields are ignored; names in ``clear`` are set to NULL even though
    their value is None (explicit "empty input clears the field" semantics).
    """
    if status is not None and status not in VALID_STATUS:
        raise ValueError(f"invalid status {status!r}; expected one of {VALID_STATUS}")
    fields: dict[str, Any] = {
        "patch": patch,
        "start_at": start_at,
        "end_at": end_at,
        "status": status,
    }
    sets = {key: value for key, value in fields.items() if value is not None or key in clear}
    assignments = ", ".join(f"{key} = ?" for key in sets)
    sql = (
        f"UPDATE leagues SET {assignments}, admin_edited = 1 WHERE slug = ?"
        if assignments
        else ("UPDATE leagues SET admin_edited = 1 WHERE slug = ?")
    )
    conn.execute(sql, (*sets.values(), slug))
