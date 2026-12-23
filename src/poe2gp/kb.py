"""Knowledge-base data layer over the core schema (builds, methods, facts, claims, aliases)."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from poe2gp import db

logger = logging.getLogger(__name__)

ENTITY_TABLES: dict[str, str] = {
    "build": "builds",
    "method": "farm_methods",
    "mechanic": "mechanics_facts",
}

BUILD_FIELDS: tuple[str, ...] = (
    "name",
    "class_name",
    "ascendancy",
    "role",
    "summary",
    "playstyle",
    "budget_tier",
    "party_size_min",
    "party_size_max",
    "pob_url",
    "character_urls_json",
    "status",
    "confidence",
    "evidence_score",
    "trend_score",
    "group_score",
    "first_seen_at",
    "last_seen_at",
    "created_by",
    "origin_id",
    "locked",
)

METHOD_FIELDS: tuple[str, ...] = (
    "name",
    "mechanics_json",
    "facts_json",
    "summary",
    "atlas_setup",
    "party_size_min",
    "party_size_max",
    "profit_claim",
    "est_div_per_hour",
    "status",
    "confidence",
    "evidence_score",
    "trend_score",
    "group_score",
    "first_seen_at",
    "last_seen_at",
    "created_by",
    "origin_id",
    "locked",
    "participation",
)

FACT_FIELDS: tuple[str, ...] = (
    "topic",
    "statement",
    "status",
    "patch",
    "confidence",
    "created_by",
    "locked",
)

ITEM_FIELDS: tuple[str, ...] = (
    "slot",
    "item_name",
    "base_type",
    "kind",
    "priority",
    "note",
    "stat_filters_json",
    "mods_json",
    "source",
    "seen_in",
)

METHOD_ITEM_FIELDS: tuple[str, ...] = (
    "kind",
    "name",
    "note",
    "priority",
    "source",
    "count",
    "mods",
)

SKILL_ORIGINS: tuple[str, ...] = ("text", "pob", "import")

SKILL_FIELDS: tuple[str, ...] = ("skill_name", "supports_json", "note", "origin")

ROLE_FIELDS: tuple[str, ...] = ("role", "count", "build_hint", "build_id", "note")

SCORE_FIELDS: tuple[str, ...] = (
    "last_seen_at",
    "evidence_score",
    "confidence",
    "trend_score",
    "group_score",
)

# Columns present per entity table for update_scores().
SCORE_COLUMNS: dict[str, tuple[str, ...]] = {
    "build": ("evidence_score", "confidence", "trend_score", "group_score", "last_seen_at"),
    "method": ("evidence_score", "confidence", "trend_score", "group_score", "last_seen_at"),
    "mechanic": ("confidence",),
}

# Fields that may still change while an entity is locked.
LOCKED_FIELDS: dict[str, tuple[str, ...]] = {
    "builds": SCORE_FIELDS,
    "farm_methods": SCORE_FIELDS,
    "mechanics_facts": ("confidence",),
}

# Name column used by entity_names() per entity type.
NAME_COLUMN: dict[str, str] = {
    "build": "name",
    "method": "name",
    "mechanic": "topic",
}


def now_iso() -> str:
    """Current UTC time as 'YYYY-MM-DDTHH:MM:SSZ'."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(name: str) -> str:
    """Lowercase name with non-alphanumeric runs collapsed to '-' and stripped."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def normalize_name(name: str) -> str:
    """Lowercase, punctuation replaced by spaces, whitespace collapsed and stripped."""
    collapsed = re.sub(r"[^\w\s]+", " ", name.lower())
    return re.sub(r"\s+", " ", collapsed).strip()


def _check_fields(fields: dict[str, Any], allowed: tuple[str, ...], what: str) -> None:
    unknown = sorted(set(fields) - set(allowed))
    if unknown:
        raise ValueError(f"unknown {what} field(s): {', '.join(unknown)}")


def _jsonify(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


# --- sources ----------------------------------------------------------------


def upsert_source(
    conn: sqlite3.Connection,
    *,
    url: str,
    kind: str = "other",
    title: str | None = None,
    author: str | None = None,
    published_at: str | None = None,
    fetched_at: str | None = None,
    content_hash: str | None = None,
    status: str = "ok",
    text_excerpt: str | None = None,
) -> int:
    """Insert or update a source row keyed by url; returns its id."""
    excerpt = text_excerpt[:2000] if text_excerpt is not None else None
    conn.execute(
        """
        INSERT INTO sources (url, kind, title, author, published_at, fetched_at,
                             content_hash, status, text_excerpt)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET
            kind = excluded.kind,
            title = COALESCE(excluded.title, sources.title),
            author = COALESCE(excluded.author, sources.author),
            published_at = COALESCE(excluded.published_at, sources.published_at),
            fetched_at = COALESCE(excluded.fetched_at, sources.fetched_at),
            content_hash = COALESCE(excluded.content_hash, sources.content_hash),
            status = excluded.status,
            text_excerpt = COALESCE(excluded.text_excerpt, sources.text_excerpt)
        """,
        (
            url,
            kind,
            title,
            author,
            published_at,
            fetched_at or now_iso(),
            content_hash,
            status,
            excerpt,
        ),
    )
    # lastrowid is unreliable after ON CONFLICT ... DO UPDATE, so look the row up by its key
    row = conn.execute("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()
    assert row is not None
    return int(row["id"])


# --- builds -----------------------------------------------------------------


def _unique_slug(conn: sqlite3.Connection, table: str, league_id: int, base: str) -> str:
    slug = base
    n = 2
    while conn.execute(
        f"SELECT 1 FROM {table} WHERE league_id = ? AND slug = ?", (league_id, slug)
    ).fetchone():
        slug = f"{base}-{n}"
        n += 1
    return slug


def create_build(conn: sqlite3.Connection, league_id: int, **fields: Any) -> int:
    """Insert a build; slug is derived from name and made unique per league."""
    _check_fields(fields, BUILD_FIELDS, "build")
    if "name" not in fields:
        raise ValueError("build requires 'name'")
    slug = _unique_slug(conn, "builds", league_id, slugify(str(fields["name"])))
    cols = ["league_id", "slug", *fields]
    vals: list[Any] = [league_id, slug, *fields.values()]
    sql = f"INSERT INTO builds ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
    cur = conn.execute(sql, vals)
    assert cur.lastrowid is not None
    logger.debug("created build %d (%s)", cur.lastrowid, slug)
    return int(cur.lastrowid)


def _update_entity(
    conn: sqlite3.Connection,
    table: str,
    entity_id: int,
    allowed: tuple[str, ...],
    updates: dict[str, Any],
    respect_lock: bool,
) -> None:
    row = conn.execute(f"SELECT locked FROM {table} WHERE id = ?", (entity_id,)).fetchone()
    if row is None:
        raise ValueError(f"{table} {entity_id} not found")
    _check_fields(updates, allowed, table)
    if row["locked"] and respect_lock:
        locked_fields = LOCKED_FIELDS[table]
        updates = {k: v for k, v in updates.items() if k in locked_fields}
    updates["updated_at"] = now_iso()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(
        f"UPDATE {table} SET {set_clause} WHERE id = ?",
        [*updates.values(), entity_id],
    )


def update_build(
    conn: sqlite3.Connection, build_id: int, *, respect_lock: bool = True, **fields: Any
) -> None:
    """Update build columns.

    While locked only score-ish fields apply (unless respect_lock=False).
    """
    _update_entity(conn, "builds", build_id, BUILD_FIELDS, fields, respect_lock)


def get_build(conn: sqlite3.Connection, build_id: int) -> dict[str, Any] | None:
    """Build row dict with nested 'items' and 'skills' lists, or None."""
    row = conn.execute("SELECT * FROM builds WHERE id = ?", (build_id,)).fetchone()
    if row is None:
        return None
    data = _row_to_dict(row)
    data["items"] = [
        _row_to_dict(r)
        for r in conn.execute(
            "SELECT * FROM build_items WHERE build_id = ? ORDER BY id", (build_id,)
        )
    ]
    data["skills"] = [
        _row_to_dict(r)
        for r in conn.execute(
            "SELECT * FROM build_skills WHERE build_id = ? ORDER BY id", (build_id,)
        )
    ]
    data["ref_pob"] = _parse_ref_pob(data.get("ref_pob_json"))
    data["character_urls"] = _parse_url_list(data.get("character_urls_json"))
    return data


def _parse_url_list(raw: Any) -> list[str]:
    """Parsed JSON list of strings ([] when NULL / malformed)."""
    if not isinstance(raw, str) or not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    return [u for u in parsed if isinstance(u, str)] if isinstance(parsed, list) else []


def add_character_urls(conn: sqlite3.Connection, build_id: int, urls: list[str]) -> bool:
    """Union poe.ninja character URLs into builds.character_urls_json; True when written.

    Existing URLs stay first, exact duplicates are skipped, max 6 (oldest kept). Not subject
    to the build lock (derived evidence, like ref_pob).
    """
    row = conn.execute(
        "SELECT character_urls_json FROM builds WHERE id = ?", (build_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"builds {build_id} not found")
    existing = _parse_url_list(row["character_urls_json"])
    merged = list(existing)
    for url in urls:
        if isinstance(url, str) and url.strip() and url not in merged:
            merged.append(url)
    merged = merged[:6]
    if merged == existing:
        return False
    conn.execute(
        "UPDATE builds SET character_urls_json = ?, updated_at = ? WHERE id = ?",
        (json.dumps(merged, ensure_ascii=False), now_iso(), build_id),
    )
    logger.debug("build %d character_urls -> %d", build_id, len(merged))
    return True


def _parse_ref_pob(raw: Any) -> dict[str, Any] | None:
    """Parsed reference-PoB JSON (a dict) or None when empty / malformed."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def set_build_ref_pob(
    conn: sqlite3.Connection, build_id: int, ref: dict[str, Any], *, replace: bool
) -> bool:
    """Store the build's reference PoB snapshot (T33); True when written.

    Writes only when the column is empty or ``replace`` is set. Not subject to the build lock
    (it is derived evidence, like pob_count).
    """
    row = conn.execute("SELECT ref_pob_json FROM builds WHERE id = ?", (build_id,)).fetchone()
    if row is None:
        raise ValueError(f"builds {build_id} not found")
    if row["ref_pob_json"] and not replace:
        return False
    conn.execute(
        "UPDATE builds SET ref_pob_json = ?, updated_at = ? WHERE id = ?",
        (json.dumps(ref, ensure_ascii=False), now_iso(), build_id),
    )
    return True


def save_character_snapshot(
    conn: sqlite3.Connection, build_id: int, url: str, snapshot: dict[str, Any], now: str
) -> None:
    """Upsert a poe.ninja character snapshot for a build (migration 021).

    When the build's ascendancy is empty and the snapshot has one, fill it in (respecting
    field locks). The snapshot's skills are NOT written to build_skills.
    """
    conn.execute(
        "INSERT INTO build_characters (build_id, url, fetched_at, snapshot_json) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(build_id, url) DO UPDATE SET "
        "snapshot_json = excluded.snapshot_json, fetched_at = excluded.fetched_at",
        (build_id, url, now, json.dumps(snapshot, ensure_ascii=False)),
    )
    build = get_build(conn, build_id)
    if build is not None and not (build.get("ascendancy") or "").strip():
        ascendancy = snapshot.get("ascendancy")
        if ascendancy:
            update_build(conn, build_id, ascendancy=ascendancy, respect_lock=True)
            logger.debug("build %d ascendancy <- %r (character snapshot)", build_id, ascendancy)


def get_build_characters(conn: sqlite3.Connection, build_id: int) -> list[dict[str, Any]]:
    """Stored character snapshots (snapshot keys + 'url' + 'fetched_at'), in character_urls order.

    Snapshots whose URL is no longer in the build's character_urls come last.
    """
    rows = conn.execute(
        "SELECT url, fetched_at, snapshot_json FROM build_characters WHERE build_id = ? "
        "ORDER BY fetched_at DESC, url",
        (build_id,),
    ).fetchall()
    if not rows:
        return []
    by_url = {
        r["url"]: {"url": r["url"], "fetched_at": r["fetched_at"], **json.loads(r["snapshot_json"])}
        for r in rows
    }
    build = get_build(conn, build_id)
    order = build["character_urls"] if build else []
    listed = set(order)
    out = [by_url[u] for u in order if u in by_url]
    out += [data for url, data in by_url.items() if url not in listed]
    return out


def snapshot_run_scores(conn: sqlite3.Connection, run_id: int, league_id: int, phase: str) -> int:
    """Record the confidence of the league's builds and methods for a run ('before' | 'after').

    Re-taking a phase overwrites it. Returns the number of rows stored.
    """
    if phase not in ("before", "after"):
        raise ValueError(f"phase must be 'before' or 'after', not {phase!r}")
    total = 0
    for etype, table in (("build", "builds"), ("method", "farm_methods")):
        cur = conn.execute(
            "INSERT OR REPLACE INTO run_scores "
            "(run_id, entity_type, entity_id, phase, confidence) "
            f"SELECT ?, ?, id, ?, confidence FROM {table} WHERE league_id = ?",
            (run_id, etype, phase, league_id),
        )
        total += max(0, cur.rowcount)
    return total


def list_builds(
    conn: sqlite3.Connection,
    league_id: int,
    *,
    role: str | None = None,
    class_name: str | None = None,
    status: str | None = None,
    include_rejected: bool = False,
) -> list[dict[str, Any]]:
    """Builds for a league ordered by confidence, evidence_score, name."""
    where = ["league_id = ?"]
    vals: list[Any] = [league_id]
    if role is not None:
        where.append("role = ?")
        vals.append(role)
    if class_name is not None:
        where.append("class_name = ?")
        vals.append(class_name)
    if status is not None:
        where.append("status = ?")
        vals.append(status)
    elif not include_rejected:
        where.append("status != 'rejected'")
    sql = (
        "SELECT * FROM builds WHERE "
        + " AND ".join(where)
        + " ORDER BY confidence DESC, evidence_score DESC, name"
    )
    return [_row_to_dict(r) for r in conn.execute(sql, vals)]


def _replace_children(
    conn: sqlite3.Connection,
    table: str,
    parent_col: str,
    parent_id: int,
    rows: list[dict[str, Any]],
    allowed: tuple[str, ...],
    json_cols: tuple[str, ...],
) -> None:
    conn.execute(f"DELETE FROM {table} WHERE {parent_col} = ?", (parent_id,))
    for row in rows:
        _check_fields(row, allowed, table)
        cols = [parent_col, *row]
        vals: list[Any] = [parent_id]
        for key in row:
            vals.append(_jsonify(row[key]) if key in json_cols else row[key])
        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        conn.execute(sql, vals)


def set_build_items(conn: sqlite3.Connection, build_id: int, items: list[dict[str, Any]]) -> None:
    """Replace all items of a build (keys = build_items columns)."""
    _replace_children(
        conn,
        "build_items",
        "build_id",
        build_id,
        items,
        ITEM_FIELDS,
        ("stat_filters_json", "mods_json"),
    )


def set_build_skills(conn: sqlite3.Connection, build_id: int, skills: list[dict[str, Any]]) -> None:
    """Replace all skills of a build (keys = build_skills columns)."""
    _replace_children(
        conn, "build_skills", "build_id", build_id, skills, SKILL_FIELDS, ("supports_json",)
    )


def _append_children(
    conn: sqlite3.Connection,
    table: str,
    parent_id: int,
    rows: list[dict[str, Any]],
    allowed: tuple[str, ...],
) -> None:
    for row in rows:
        _check_fields(row, allowed, table)
        cols = ["build_id", *row]
        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        vals = [v if not isinstance(v, (dict, list)) else json.dumps(v) for v in row.values()]
        conn.execute(sql, [parent_id, *vals])


def add_build_items(conn: sqlite3.Connection, build_id: int, items: list[dict[str, Any]]) -> None:
    """Append items to a build without touching existing rows (keeps character_gear links)."""
    _append_children(conn, "build_items", build_id, items, ITEM_FIELDS)


def add_build_skills(
    conn: sqlite3.Connection,
    build_id: int,
    skills: list[dict[str, Any]],
    origin: str = "text",
) -> None:
    """Append skills to a build without touching existing rows.

    `origin` is 'text' | 'pob' | 'import'. A text/import skill whose normalised name already
    exists as a 'pob' row replaces it: the pob row is deleted and a fresh row appended, so id
    order stays "text order" (an old PoB row can't become the main skill). The new row keeps the
    pob row's supports/note when the caller gives none.
    """
    if origin not in SKILL_ORIGINS:
        raise ValueError(f"unknown skill origin: {origin!r}")
    fresh: list[dict[str, Any]] = []
    pob_rows: dict[str, list[sqlite3.Row]] = {}
    if origin != "pob":
        for r in conn.execute(
            "SELECT * FROM build_skills WHERE build_id = ? AND origin = 'pob' ORDER BY id",
            (build_id,),
        ):
            pob_rows.setdefault(normalize_name(r["skill_name"]), []).append(r)
    for skill in skills:
        _check_fields(skill, SKILL_FIELDS, "build_skills")
        olds = pob_rows.pop(normalize_name(str(skill.get("skill_name", ""))), [])
        new = {"origin": origin, **skill}
        for old in olds:  # several pob rows of one name collapse into the one fresh row
            conn.execute("DELETE FROM build_skills WHERE id = ?", (old["id"],))
            for col in ("supports_json", "note"):
                if not new.get(col) and old[col]:
                    new[col] = old[col]
        fresh.append(new)
    _append_children(conn, "build_skills", build_id, fresh, SKILL_FIELDS)


# --- methods ----------------------------------------------------------------


def create_method(conn: sqlite3.Connection, league_id: int, **fields: Any) -> int:
    """Insert a farm method; slug derived from name, unique per league."""
    _check_fields(fields, METHOD_FIELDS, "method")
    if "name" not in fields:
        raise ValueError("method requires 'name'")
    for key in ("mechanics_json", "facts_json"):
        if isinstance(fields.get(key), list):
            fields[key] = json.dumps(fields[key])
    slug = _unique_slug(conn, "farm_methods", league_id, slugify(str(fields["name"])))
    cols = ["league_id", "slug", *fields]
    vals: list[Any] = [league_id, slug, *fields.values()]
    sql = f"INSERT INTO farm_methods ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
    cur = conn.execute(sql, vals)
    assert cur.lastrowid is not None
    logger.debug("created method %d (%s)", cur.lastrowid, slug)
    return int(cur.lastrowid)


def update_method(
    conn: sqlite3.Connection, method_id: int, *, respect_lock: bool = True, **fields: Any
) -> None:
    """Update method columns; while locked only score-ish fields apply."""
    for key in ("mechanics_json", "facts_json"):
        if isinstance(fields.get(key), list):
            fields[key] = json.dumps(fields[key])
    _update_entity(conn, "farm_methods", method_id, METHOD_FIELDS, fields, respect_lock)


def _method_item_dict(row: sqlite3.Row) -> dict[str, Any]:
    """A method_items row with ``mods`` parsed from mods_json ([] when NULL or invalid)."""
    out = _row_to_dict(row)
    try:
        mods = json.loads(out.get("mods_json") or "[]")
    except ValueError:
        mods = []
    out["mods"] = [m for m in mods if isinstance(m, str)] if isinstance(mods, list) else []
    return out


def get_method_items(conn: sqlite3.Connection, method_id: int) -> list[dict[str, Any]]:
    """Setup items (tablets, maps, waystone mods, ...) of a method, core first."""
    return [
        _method_item_dict(r)
        for r in conn.execute(
            "SELECT * FROM method_items WHERE method_id = ? "
            "ORDER BY CASE priority WHEN 'core' THEN 0 ELSE 1 END, "
            "CASE kind WHEN 'map' THEN 0 WHEN 'tablet' THEN 1 WHEN 'waystone_mod' THEN 2 "
            "WHEN 'fragment' THEN 3 WHEN 'currency' THEN 4 ELSE 5 END, id",
            (method_id,),
        )
    ]


def add_method_items(conn: sqlite3.Connection, method_id: int, items: list[dict[str, Any]]) -> int:
    """Add setup items without touching existing rows; (kind, name) duplicates are ignored.

    Returns the number of rows actually inserted.
    """
    added = 0
    for item in items:
        _check_fields(item, METHOD_ITEM_FIELDS, "method_items")
        if "kind" not in item or not str(item.get("name") or "").strip():
            raise ValueError("method item requires 'kind' and 'name'")
        row = _method_item_columns(item)
        cols = ["method_id", *row]
        sql = (
            f"INSERT OR IGNORE INTO method_items ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))})"
        )
        added += conn.execute(sql, [method_id, *row.values()]).rowcount
    return added


def _method_item_columns(item: dict[str, Any]) -> dict[str, Any]:
    """Column -> value of an item dict: ``mods`` (list) is stored as mods_json (NULL if empty)."""
    row = {k: v for k, v in item.items() if k != "mods"}
    if item.get("mods"):
        row["mods_json"] = json.dumps(list(item["mods"]), ensure_ascii=False)
    return row


def update_method_item_details(
    conn: sqlite3.Connection,
    item_id: int,
    *,
    count: int | None = None,
    mods: list[str] | None = None,
    note: str | None = None,
) -> None:
    """Overwrite count / mods / note of one item; an argument left at None is not touched."""
    sets: dict[str, Any] = {}
    if count is not None:
        sets["count"] = count
    if mods is not None:
        sets["mods_json"] = json.dumps(mods, ensure_ascii=False) if mods else None
    if note is not None:
        sets["note"] = note
    if sets:
        assign = ", ".join(f"{col} = ?" for col in sets)
        conn.execute(f"UPDATE method_items SET {assign} WHERE id = ?", [*sets.values(), item_id])


MAX_ITEM_MODS = 12


def union_mods(have: list[str], extra: list[str], limit: int = MAX_ITEM_MODS) -> list[str]:
    """``have`` plus the ``extra`` mods not in it (case-insensitive), at most ``limit`` in all."""
    out = list(have)
    seen = {m.casefold() for m in out}
    for mod in extra:
        if len(out) >= limit:
            break
        if mod.casefold() not in seen:
            seen.add(mod.casefold())
            out.append(mod)
    return out


def item_detail_changes(row: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
    """What ``other`` (count / mods / note of a later claim or a dropped duplicate) adds to the
    item ``row``, add-only: the count when unset, the new mods (union, max 12), the note when
    unset. A different count is not stored; it goes to the note as "also seen with xN"
    (followed by the other's own note in parentheses) when the row has no note."""
    changes: dict[str, Any] = {}
    count, stored = other.get("count"), row.get("count")
    if count is not None and stored is None:
        changes["count"] = count
    have = list(row.get("mods") or [])
    mods = union_mods(have, list(other.get("mods") or []))
    if mods != have:
        changes["mods"] = mods
    if not row.get("note"):
        note = other.get("note")
        if count is not None and stored is not None and count != stored:
            note = f"also seen with x{count}" + (f" ({note})" if note else "")
        if note:
            changes["note"] = note
    return changes


def merge_method_item_details(conn: sqlite3.Connection, keep_id: int, drop_id: int) -> None:
    """Fold count / mods / note of the dropped method's items into the kept method's items of
    the same (kind, normalized name), so a duplicate row cascading away loses nothing. Folded
    rows are deleted, so a spelling variant ("breach tablet") is not moved over as a second row."""
    keep = {(r["kind"], normalize_name(r["name"])): r for r in get_method_items(conn, keep_id)}
    for row in get_method_items(conn, drop_id):
        target = keep.get((row["kind"], normalize_name(row["name"])))
        if target is None:
            continue
        changes = item_detail_changes(target, row)
        if changes:
            update_method_item_details(conn, target["id"], **changes)
            target.update(changes)
        conn.execute("DELETE FROM method_items WHERE id = ?", (row["id"],))


def tidy_method_items(
    conn: sqlite3.Connection, classify: Callable[[str, str], tuple[str, str] | None]
) -> int:
    """Re-classify every method_items row with ``classify(kind, name)``.

    A row whose classification changed is UPDATEd; when the target
    (method_id, kind, name) already exists the row is DELETEd instead (nothing
    references method_items rows, so both are safe). Returns rows changed.
    """
    changed = 0
    rows = conn.execute("SELECT id, method_id, kind, name FROM method_items ORDER BY id").fetchall()
    for row in rows:
        result = classify(row["kind"], row["name"])
        if result is None:
            conn.execute("DELETE FROM method_items WHERE id = ?", (row["id"],))
            changed += 1
            continue
        kind, name = result
        if kind == row["kind"] and name == row["name"]:
            continue
        duplicate = conn.execute(
            "SELECT 1 FROM method_items WHERE method_id = ? AND kind = ? AND name = ? AND id != ?",
            (row["method_id"], kind, name, row["id"]),
        ).fetchone()
        if duplicate is not None:
            conn.execute("DELETE FROM method_items WHERE id = ?", (row["id"],))
        else:
            conn.execute(
                "UPDATE method_items SET kind = ?, name = ? WHERE id = ?", (kind, name, row["id"])
            )
        changed += 1
        logger.debug("method_items row %d -> %s/%s", row["id"], kind, name)
    return changed


def get_method(conn: sqlite3.Connection, method_id: int) -> dict[str, Any] | None:
    """Method row dict with parsed 'mechanics' list and 'roles' (incl. build_name), or None."""
    row = conn.execute("SELECT * FROM farm_methods WHERE id = ?", (method_id,)).fetchone()
    if row is None:
        return None
    data = _row_to_dict(row)
    data["mechanics"] = json.loads(data.pop("mechanics_json"))
    data["facts"] = json.loads(data.pop("facts_json", None) or "[]")
    data["items"] = get_method_items(conn, method_id)
    data["roles"] = [
        _row_to_dict(r)
        for r in conn.execute(
            """
            SELECT r.*, b.name AS build_name
            FROM method_roles r
            LEFT JOIN builds b ON b.id = r.build_id
            WHERE r.method_id = ?
            ORDER BY r.id
            """,
            (method_id,),
        )
    ]
    return data


def list_methods(
    conn: sqlite3.Connection,
    league_id: int,
    *,
    status: str | None = None,
    include_rejected: bool = False,
    include_services: bool = False,
) -> list[dict[str, Any]]:
    """Methods for a league ordered by confidence, evidence_score, name; mechanics parsed.

    ``participation='service'`` methods (one active player, everyone else passive)
    are excluded unless ``include_services`` is set; NULL participation counts as party.
    """
    where = ["league_id = ?"]
    vals: list[Any] = [league_id]
    if status is not None:
        where.append("status = ?")
        vals.append(status)
    elif not include_rejected:
        where.append("status != 'rejected'")
    if not include_services:
        where.append("(participation IS NULL OR participation != 'service')")
    sql = (
        "SELECT * FROM farm_methods WHERE "
        + " AND ".join(where)
        + " ORDER BY confidence DESC, evidence_score DESC, name"
    )
    out: list[dict[str, Any]] = []
    for r in conn.execute(sql, vals):
        data = _row_to_dict(r)
        data["mechanics"] = json.loads(data.pop("mechanics_json"))
        data["facts"] = json.loads(data.pop("facts_json", None) or "[]")
        out.append(data)
    return out


def set_method_roles(conn: sqlite3.Connection, method_id: int, roles: list[dict[str, Any]]) -> None:
    """Replace all roles of a method (keys = method_roles columns)."""
    _replace_children(conn, "method_roles", "method_id", method_id, roles, ROLE_FIELDS, ())


# --- facts ------------------------------------------------------------------


def create_fact(
    conn: sqlite3.Connection,
    league_id: int,
    *,
    topic: str,
    statement: str,
    status: str = "unverified",
    patch: str | None = None,
    confidence: float = 0.0,
    created_by: str = "research",
) -> int:
    """Insert a mechanics fact and return its id."""
    cur = conn.execute(
        """
        INSERT INTO mechanics_facts (league_id, topic, statement, status, patch,
                                     confidence, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (league_id, topic, statement, status, patch, confidence, created_by),
    )
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def update_fact(
    conn: sqlite3.Connection, fact_id: int, *, respect_lock: bool = True, **fields: Any
) -> None:
    """Update fact columns; while locked only confidence may change (unless respect_lock=False)."""
    _update_entity(conn, "mechanics_facts", fact_id, FACT_FIELDS, fields, respect_lock)


def list_facts(conn: sqlite3.Connection, league_id: int) -> list[dict[str, Any]]:
    """All facts for a league ordered by topic, id."""
    return [
        _row_to_dict(r)
        for r in conn.execute(
            "SELECT * FROM mechanics_facts WHERE league_id = ? ORDER BY topic, id",
            (league_id,),
        )
    ]


# --- claims -----------------------------------------------------------------


def add_claim(
    conn: sqlite3.Connection,
    *,
    source_id: int,
    league_id: int,
    entity_type: str,
    entity_id: int,
    kind: str = "mention",
    quote: str | None = None,
    quote_verified: float = 0.0,
    data: dict[str, Any] | None = None,
    run_id: int | None = None,
    published_at: str | None = None,
) -> int:
    """Attach a claim to a source/entity; returns the claim id."""
    cur = conn.execute(
        """
        INSERT INTO claims (source_id, run_id, league_id, entity_type, entity_id,
                            kind, quote, quote_verified, data_json, published_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source_id,
            run_id,
            league_id,
            entity_type,
            entity_id,
            kind,
            quote[:500] if quote is not None else None,
            quote_verified,
            json.dumps(data or {}),
            published_at,
        ),
    )
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def claims_for(conn: sqlite3.Connection, entity_type: str, entity_id: int) -> list[dict[str, Any]]:
    """Claims for an entity joined with their source, newest published first."""
    rows = conn.execute(
        """
        SELECT c.id, c.entity_type, c.entity_id, c.kind, c.quote, c.quote_verified,
               c.data_json, c.published_at AS claim_published_at, c.created_at,
               c.run_id,
               s.id AS source_id, s.url, s.title, s.kind AS source_kind,
               s.published_at, s.status AS source_status
        FROM claims c
        JOIN sources s ON s.id = c.source_id
        WHERE c.entity_type = ? AND c.entity_id = ?
        ORDER BY s.published_at IS NULL, s.published_at DESC, c.id DESC
        """,
        (entity_type, entity_id),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        data = _row_to_dict(r)
        data["data"] = json.loads(data.pop("data_json"))
        out.append(data)
    return out


# --- aliases ----------------------------------------------------------------


def add_alias(
    conn: sqlite3.Connection, league_id: int, entity_type: str, entity_id: int, alias: str
) -> None:
    """Record a normalized alias for an entity (ignored if already present)."""
    conn.execute(
        """
        INSERT OR IGNORE INTO entity_aliases (league_id, entity_type, entity_id, alias_norm)
        VALUES (?, ?, ?, ?)
        """,
        (league_id, entity_type, entity_id, normalize_name(alias)),
    )


def find_by_alias(
    conn: sqlite3.Connection, league_id: int, entity_type: str, name: str
) -> int | None:
    """Entity id matching a normalized alias, or None."""
    row = conn.execute(
        """
        SELECT entity_id FROM entity_aliases
        WHERE league_id = ? AND entity_type = ? AND alias_norm = ?
        """,
        (league_id, entity_type, normalize_name(name)),
    ).fetchone()
    return int(row["entity_id"]) if row is not None else None


def entity_names(
    conn: sqlite3.Connection, league_id: int, entity_type: str
) -> list[tuple[int, str, list[str]]]:
    """(id, name, aliases) for non-rejected entities of a type."""
    table = ENTITY_TABLES[entity_type]
    name_col = NAME_COLUMN[entity_type]
    rows = conn.execute(
        f"""
        SELECT e.id AS id, e.{name_col} AS name, a.alias_norm AS alias
        FROM {table} e
        LEFT JOIN entity_aliases a
            ON a.league_id = e.league_id AND a.entity_type = ? AND a.entity_id = e.id
        WHERE e.league_id = ? AND e.status != 'rejected'
        ORDER BY e.id
        """,
        (entity_type, league_id),
    ).fetchall()
    out: dict[int, tuple[int, str, list[str]]] = {}
    for r in rows:
        entry = out.setdefault(int(r["id"]), (int(r["id"]), str(r["name"]), []))
        if r["alias"] is not None and r["alias"] not in entry[2]:
            entry[2].append(r["alias"])
    return list(out.values())


# --- scores -----------------------------------------------------------------


def update_scores(
    conn: sqlite3.Connection,
    entity_type: str,
    entity_id: int,
    *,
    evidence_score: float,
    confidence: float,
    trend_score: float,
    last_seen_at: str | None = None,
    group_score: float | None = None,
) -> None:
    """Set scoring columns on a build/method/mechanic (only columns the table has)."""
    table = ENTITY_TABLES[entity_type]
    values: dict[str, Any] = {
        "evidence_score": evidence_score,
        "confidence": confidence,
        "trend_score": trend_score,
        "last_seen_at": last_seen_at,
        "group_score": group_score,
    }
    updates = {c: values[c] for c in SCORE_COLUMNS[entity_type]}
    for optional in ("last_seen_at", "group_score"):
        if optional in updates and updates[optional] is None:
            del updates[optional]
    if not updates:
        return
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(
        f"UPDATE {table} SET {set_clause} WHERE id = ?",
        [*updates.values(), entity_id],
    )


# --- copy forward -------------------------------------------------------------


def _clone_entity(
    conn: sqlite3.Connection, table: str, row: dict[str, Any], to_league_id: int
) -> int | None:
    """Clone a build/method row into the target league; None if its slug is taken."""
    taken = conn.execute(
        f"SELECT 1 FROM {table} WHERE league_id = ? AND slug = ?",
        (to_league_id, row["slug"]),
    ).fetchone()
    if taken is not None:
        return None
    values: dict[str, Any] = dict(row)
    values.pop("id")
    values["league_id"] = to_league_id
    values["status"] = "carried-over"
    values["confidence"] = (row["confidence"] or 0.0) * 0.5
    values["evidence_score"] = 0.0
    values["trend_score"] = 0.0
    values["created_by"] = "carry"
    values["origin_id"] = row["id"]
    values["locked"] = 0
    if "gear_checked_at" in values:  # the carried build gets its own gear pass in the new league
        values["gear_checked_at"] = None
    cols = list(values)
    sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
    cur = conn.execute(sql, [values[c] for c in cols])
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _copy_children(
    conn: sqlite3.Connection,
    table: str,
    parent_col: str,
    src_id: int,
    dst_id: int,
    remap_build_ids: dict[int, int] | None = None,
) -> None:
    for r in conn.execute(
        f"SELECT * FROM {table} WHERE {parent_col} = ? ORDER BY id", (src_id,)
    ).fetchall():
        child = _row_to_dict(r)
        child.pop("id")
        child[parent_col] = dst_id
        if remap_build_ids is not None and "build_id" in child:
            # no cross-league link: a build that was not cloned leaves the role unlinked
            child["build_id"] = remap_build_ids.get(child["build_id"])
        cols = list(child)
        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        conn.execute(sql, [child[c] for c in cols])


def _copy_aliases_and_clusters(
    conn: sqlite3.Connection,
    entity_type: str,
    id_map: dict[int, int],
    *,
    from_league_id: int,
    to_league_id: int,
) -> None:
    """Carry aliases and canonical-cluster keys of cloned entities over (new league/ids)."""
    for old_id, new_id in id_map.items():
        conn.execute(
            "INSERT OR IGNORE INTO entity_aliases (league_id, entity_type, entity_id, alias_norm) "
            "SELECT ?, entity_type, ?, alias_norm FROM entity_aliases "
            "WHERE league_id = ? AND entity_type = ? AND entity_id = ?",
            (to_league_id, new_id, from_league_id, entity_type, old_id),
        )
        conn.execute(
            "INSERT OR IGNORE INTO entity_clusters "
            "(league_id, entity_type, cluster_key, entity_id) "
            "SELECT ?, entity_type, cluster_key, ? FROM entity_clusters "
            "WHERE league_id = ? AND entity_type = ? AND entity_id = ?",
            (to_league_id, new_id, from_league_id, entity_type, old_id),
        )


def copy_forward(
    conn: sqlite3.Connection, from_league_id: int, to_league_id: int
) -> dict[str, int]:
    """Clone non-rejected builds/methods/facts into another league as 'carried-over'."""
    counts = {"builds": 0, "methods": 0, "facts": 0, "skipped": 0}
    build_map: dict[int, int] = {}
    method_map: dict[int, int] = {}
    with db.transaction(conn):
        for r in conn.execute(
            "SELECT * FROM builds WHERE league_id = ? AND status != 'rejected' ORDER BY id",
            (from_league_id,),
        ).fetchall():
            new_id = _clone_entity(conn, "builds", _row_to_dict(r), to_league_id)
            if new_id is None:
                counts["skipped"] += 1
                continue
            counts["builds"] += 1
            build_map[int(r["id"])] = new_id
            _copy_children(conn, "build_items", "build_id", int(r["id"]), new_id)
            _copy_children(conn, "build_skills", "build_id", int(r["id"]), new_id)
        for r in conn.execute(
            "SELECT * FROM farm_methods WHERE league_id = ? AND status != 'rejected' ORDER BY id",
            (from_league_id,),
        ).fetchall():
            new_id = _clone_entity(conn, "farm_methods", _row_to_dict(r), to_league_id)
            if new_id is None:
                counts["skipped"] += 1
                continue
            counts["methods"] += 1
            method_map[int(r["id"])] = new_id
            _copy_children(
                conn, "method_roles", "method_id", int(r["id"]), new_id, remap_build_ids=build_map
            )
            _copy_children(conn, "method_items", "method_id", int(r["id"]), new_id)
        for entity_type, id_map in (("build", build_map), ("method", method_map)):
            _copy_aliases_and_clusters(
                conn, entity_type, id_map, from_league_id=from_league_id, to_league_id=to_league_id
            )
        for r in conn.execute(
            "SELECT * FROM mechanics_facts WHERE league_id = ? ORDER BY id",
            (from_league_id,),
        ).fetchall():
            dup = conn.execute(
                "SELECT 1 FROM mechanics_facts WHERE league_id = ? AND topic = ? AND statement = ?",
                (to_league_id, r["topic"], r["statement"]),
            ).fetchone()
            if dup is not None:
                counts["skipped"] += 1
                continue
            now = now_iso()
            conn.execute(
                """
                INSERT INTO mechanics_facts (league_id, topic, statement, status, patch,
                                             confidence, locked, created_by,
                                             created_at, updated_at)
                VALUES (?, ?, ?, 'unverified', ?, ?, 0, 'carry', ?, ?)
                """,
                (
                    to_league_id,
                    r["topic"],
                    r["statement"],
                    r["patch"],
                    (r["confidence"] or 0.0) * 0.5,
                    now,
                    now,
                ),
            )
            counts["facts"] += 1
    logger.info("copy_forward %d -> %d: %s", from_league_id, to_league_id, counts)
    return counts
