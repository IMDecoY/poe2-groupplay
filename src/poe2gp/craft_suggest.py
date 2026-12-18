"""PoB build items -> craft targets, and craft-list suggestions (spec T4: L2/L3).

:func:`pob_item_to_targets` reuses :mod:`poe2gp.craft_item` to turn a PoB
``build_items`` row (rare, source ``pob``) into wanted :class:`~poe2gp.craft_plan.Target`
mods; :func:`suggestions` collects those conversions for the league's party builds
(or, when no party build exists, the league's top builds by confidence).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from poe2gp.craft_data import Base, CraftData
from poe2gp.craft_item import StateMod, _matches, parse_item, resolve
from poe2gp.craft_plan import Target

logger = logging.getLogger(__name__)

DEFAULT_ILVL = 82
FALLBACK_BUILD_LIMIT = 10


@dataclass(frozen=True)
class PobConversion:
    base_name: str
    item_class: str
    ilvl: int
    targets: tuple[Target, ...] = ()
    unmatched: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class Suggestion:
    build_item_id: int
    build_id: int
    build_name: str
    slot: str | None
    item_name: str
    base_name: str
    conversion: PobConversion
    on_list: bool = False


# --------------------------------------------------------------------------- conversion


def _row_str(item: Mapping[str, Any], key: str) -> str:
    value = item.get(key)
    return str(value).strip() if value is not None else ""


def _mods_of(item: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    raw = item.get("mods_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            logger.warning("build item %r has unreadable mods_json", item.get("item_name"))
            raw = {}
    if not isinstance(raw, dict):
        raw = {}

    def lines(key: str) -> list[str]:
        value = raw.get(key)
        if not isinstance(value, list):
            return []
        return [str(ln).strip() for ln in value if str(ln).strip()]

    return lines("implicits"), lines("explicits")


def _pob_text(item: Mapping[str, Any], base: Base, ilvl: int) -> str:
    """A Ctrl+Alt+C-like item text from the row: header, name/base, ilvl, implicits,
    explicits. Implicit lines get the " (implicit)" marker so the resolver skips them."""
    implicits, explicits = _mods_of(item)
    item_class = _row_str(item, "item_class") or base.item_class
    out = [
        f"Item Class: {item_class}",
        "Rarity: Rare",
        _row_str(item, "item_name") or base.name,
        base.name,
        "--------",
        f"Item Level: {ilvl}",
        "--------",
    ]
    for line in implicits:
        out.append(line if line.endswith(" (implicit)") else f"{line} (implicit)")
    out.append("--------")
    out.extend(explicits)
    return "\n".join(out)


def _derive_tier(sm: StateMod, base: Base, ilvl: int, data: CraftData) -> int | None:
    """Tier of a plain-text mod: the best (lowest-numbered) family tier that is available
    at ``ilvl`` and whose ranges contain the item's value lines; None when not derivable.
    Tiers above the item level are ignored: a value that only fits such tiers is clamped
    to the best available tier, so the result is never better than what can roll."""
    if sm.family_type is None:
        return None
    for family in data.pool(base, ilvl):
        if family.type != sm.family_type:
            continue
        available = [t.tier for t in family.tiers if t.available]
        hits = [t.tier for t in family.tiers if _matches(t.mod, sm.values)]
        if not hits:
            return None
        usable = [t for t in hits if t in available]
        if usable:
            return min(usable)
        # the value only fits tiers above the item level: clamp to the best reachable tier
        return min(available) if available else None
    return None


def pob_item_to_targets(
    item: Mapping[str, Any], data: CraftData, ilvl: int = DEFAULT_ILVL
) -> PobConversion:
    """Convert one PoB ``build_items`` row into wanted targets (spec 4.3).

    Accepts a dict or a ``sqlite3.Row`` (converted to a dict first).
    """
    if isinstance(item, sqlite3.Row):
        item = dict(item)
    base_name = _row_str(item, "base_type")
    base = data.base_by_name(base_name) if base_name else None
    if base is None:
        return PobConversion(
            base_name=base_name, item_class="", ilvl=ilvl, error="base not craftable"
        )
    parsed = parse_item(_pob_text(item, base, ilvl))
    if isinstance(parsed, str):
        return PobConversion(base.name, base.item_class, ilvl, error=parsed)
    state = resolve(parsed, data)
    if isinstance(state, str):
        error = "base not craftable" if state.startswith("unknown base") else state
        return PobConversion(base.name, base.item_class, ilvl, error=error)
    targets: dict[tuple[str, str], Target] = {}
    for sm in state.mods:
        if sm.family_type is None or sm.side is None:
            continue  # synthetic (essence/alloy) effects have no wanted target
        key = (sm.family_type, sm.side)
        tier = _derive_tier(sm, base, ilvl, data)
        existing = targets.get(key)
        if existing is None:
            targets[key] = Target(sm.family_type, sm.side, tier)
        elif tier is not None and (existing.min_tier is None or tier < existing.min_tier):
            targets[key] = Target(sm.family_type, sm.side, tier)
    return PobConversion(
        base_name=base.name,
        item_class=base.item_class,
        ilvl=ilvl,
        targets=tuple(targets.values()),
        unmatched=tuple(state.unresolved),
    )


# --------------------------------------------------------------------------- suggestions

# One conversion costs ~6 ms and suggestions() runs on every list render, so conversions
# are cached. Key: build item id + hash of its mods + base + craft data identity/version
# (the value keeps the data object alive, so its id cannot be reused). Reads are a single
# dict.get; writes take a lock and evict the oldest entry when full.
_CACHE_MAX = 512
_CACHE: dict[tuple[Any, ...], tuple[CraftData, PobConversion]] = {}
_CACHE_LOCK = threading.Lock()


def _convert_cached(
    build_item_id: int, item: Mapping[str, Any], data: CraftData, ilvl: int = DEFAULT_ILVL
) -> PobConversion:
    key = (
        build_item_id,
        hash(str(item.get("mods_json"))),
        item.get("base_type"),
        ilvl,
        id(data),
        data.version,
    )
    hit = _CACHE.get(key)
    if hit is not None:
        return hit[1]
    conversion = pob_item_to_targets(item, data, ilvl)
    with _CACHE_LOCK:
        while len(_CACHE) >= _CACHE_MAX:
            _CACHE.pop(next(iter(_CACHE)), None)
        _CACHE[key] = (data, conversion)
    return conversion


def _party_build_ids(conn: sqlite3.Connection, league_id: int) -> list[int]:
    rows = conn.execute(
        """SELECT DISTINCT b.id
             FROM characters ch JOIN builds b ON b.id = ch.build_id
            WHERE ch.league_id = ? AND b.league_id = ? AND ch.build_id IS NOT NULL
            ORDER BY b.confidence DESC, b.id""",
        (league_id, league_id),
    ).fetchall()
    return [int(r[0]) for r in rows]


def _top_build_ids(conn: sqlite3.Connection, league_id: int) -> list[int]:
    rows = conn.execute(
        """SELECT id FROM builds WHERE league_id = ?
            ORDER BY confidence DESC, id LIMIT ?""",
        (league_id, FALLBACK_BUILD_LIMIT),
    ).fetchall()
    return [int(r[0]) for r in rows]


def _build_items(conn: sqlite3.Connection, build_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT id, slot, item_name, base_type, mods_json
             FROM build_items
            WHERE build_id = ? AND kind = 'rare' AND source = 'pob'
            ORDER BY id""",
        (build_id,),
    ).fetchall()


def _on_list(
    conn: sqlite3.Connection,
    build_item_id: int,
    build_id: int,
    slot: str | None,
    base_name: str,
    league_id: int,
    user_id: int | None,
) -> bool:
    """Is the item already a craft? build_item_id goes NULL when research re-imports the
    build's items, so a build-sourced craft also matches by build + slot + base."""
    sql = (
        "SELECT 1 FROM crafts WHERE league_id = ? AND (build_item_id = ? OR "
        "(source = 'build' AND build_id = ? AND build_slot IS ? AND base_name = ?))"
    )
    args: tuple[object, ...] = (league_id, build_item_id, build_id, slot, base_name)
    if user_id is not None:
        sql += " AND user_id = ?"
        args += (user_id,)
    row = conn.execute(sql + " LIMIT 1", args).fetchone()
    return row is not None


def suggestions(
    conn: sqlite3.Connection,
    league_id: int,
    data: CraftData,
    *,
    user_id: int | None = None,
    limit: int = 40,
) -> list[Suggestion]:
    """Rare PoB items to seed the craft list with: party builds first, else the
    league's top builds by confidence (spec L2/L3). Items whose base is not in the
    craft data are skipped."""
    build_ids = _party_build_ids(conn, league_id)
    if not build_ids:
        build_ids = _top_build_ids(conn, league_id)
    out: list[Suggestion] = []
    for build_id in build_ids:
        build = conn.execute("SELECT name FROM builds WHERE id = ?", (build_id,)).fetchone()
        if build is None:  # pragma: no cover - FK guarantees a row
            continue
        build_name = str(build[0])
        for row in _build_items(conn, build_id):
            item = {"item_name": row[2], "base_type": row[3], "mods_json": row[4]}
            conversion = _convert_cached(int(row[0]), item, data)
            if conversion.error is not None:
                logger.debug("skipping build item %r: %s", item["item_name"], conversion.error)
                continue
            out.append(
                Suggestion(
                    build_item_id=int(row[0]),
                    build_id=build_id,
                    build_name=build_name,
                    slot=row[1],
                    item_name=str(row[2]),
                    base_name=conversion.base_name,
                    conversion=conversion,
                    on_list=_on_list(
                        conn,
                        int(row[0]),
                        build_id,
                        row[1],
                        conversion.base_name,
                        league_id,
                        user_id,
                    ),
                )
            )
            if len(out) >= limit:
                return out
    return out
