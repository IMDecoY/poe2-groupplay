"""View helpers for gear sheets: item-card data, slot order, gem groups (T32).

Pure functions: the web routes call these and the ``_item_card.html`` macro renders the result.
A *card* is a plain dict (name, base_type, rarity, requirements, implicits, explicits, notes,
origin, url, icon) or ``None`` when nothing is known about the item (the template then shows the
plain name).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from poe2gp.icons import icon_url
from poe2gp.links import poe2db_url

logger = logging.getLogger(__name__)

_CARD_RARITIES = ("unique", "rare", "magic", "normal")
_CATALOG_RARITY = {"unique": "unique", "tablet": "tablet", "tablet_mod": "tablet", "map": "map"}


def get_catalog() -> Any:
    """The bundled game-data catalog; an empty one when it is missing or unreadable."""
    from poe2gp.research import catalog as catalog_mod

    loader = getattr(catalog_mod, "load_catalog", None)
    try:
        if loader is not None:
            return loader()
    except Exception:  # a broken seed file must never break a page
        logger.exception("catalog could not be loaded")
    return catalog_mod.Catalog([])


def parse_mods(raw: Any) -> dict[str, list[str]]:
    """``{"implicits": [...], "explicits": [...]}`` from a mods_json value (tolerant)."""
    data: Any = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            return {"implicits": [], "explicits": []}
    if not isinstance(data, dict):
        return {"implicits": [], "explicits": []}
    out: dict[str, list[str]] = {}
    for key in ("implicits", "explicits"):
        lines = data.get(key)
        out[key] = [str(x) for x in lines if str(x).strip()] if isinstance(lines, list) else []
    return out


def _from_catalog(entry: Any) -> dict[str, Any]:
    return {
        "name": entry.name,
        "base_type": entry.base_type,
        "rarity": _CATALOG_RARITY.get(entry.kind, "normal"),
        "requirements": entry.requirements,
        "implicits": list(entry.implicits),
        "explicits": list(entry.explicits),
        "notes": list(entry.notes),
        "origin": "catalog",
        "url": entry.url,
    }


def _has_content(card: dict[str, Any]) -> bool:
    return bool(card["implicits"] or card["explicits"] or card["notes"] or card["requirements"])


def item_icon(
    name: str,
    *,
    base_type: str | None = None,
    kind: str | None = None,
    catalog: Any = None,
) -> str | None:
    """``/icons/<path>`` of the item's picture, or None.

    The catalog entry of the item itself (unique / tablet by name) wins, else the base type's
    icon (a rare's "Vile Robe", or the base of a unique without its own picture).
    """
    if catalog is None:
        return None
    candidates: list[tuple[str, str]] = []
    if name and kind in (None, "unique"):
        candidates.append((name, "unique"))
    if name and kind in (None, "tablet"):
        candidates.append((name, "tablet"))
    for key, entry_kind in candidates:
        entry = catalog.lookup(key, entry_kind)
        if entry is not None and getattr(entry, "icon", None):
            return icon_url(entry.icon)
    bases = [base_type] if base_type else []
    for key, entry_kind in candidates:
        entry = catalog.lookup(key, entry_kind)
        if entry is not None and entry.base_type:
            bases.append(entry.base_type)
    for base in bases:
        entry = catalog.lookup(base, "base")
        if entry is not None and getattr(entry, "icon", None):
            return icon_url(entry.icon)
    return None


def item_card(
    name: str,
    *,
    base_type: str | None = None,
    kind: str | None = None,
    mods: Any = None,
    catalog: Any = None,
    catalog_kind: str | None = None,
) -> dict[str, Any] | None:
    """Card data for an item (with its ``icon`` url or None), or None.

    Real rolls (``mods``: a PoB item's mods_json) win and are marked ``origin='pob'``; without
    them the catalog entry with this name supplies the ranges. Nothing known -> None.
    """
    card = _item_card(
        name, base_type=base_type, kind=kind, mods=mods, catalog=catalog, catalog_kind=catalog_kind
    )
    if card is not None:
        card["icon"] = item_icon(
            name, base_type=card.get("base_type") or base_type, kind=kind, catalog=catalog
        )
    return card


def _item_card(
    name: str,
    *,
    base_type: str | None,
    kind: str | None,
    mods: Any,
    catalog: Any,
    catalog_kind: str | None,
) -> dict[str, Any] | None:
    entry = None
    if catalog is not None and name:
        entry = catalog.lookup(name, catalog_kind)
    parsed = parse_mods(mods)
    if parsed["implicits"] or parsed["explicits"]:
        card: dict[str, Any] = {
            "name": name,
            "base_type": base_type or (entry.base_type if entry else None),
            "rarity": kind if kind in _CARD_RARITIES else "normal",
            "requirements": entry.requirements if entry else None,
            "implicits": parsed["implicits"],
            "explicits": parsed["explicits"],
            "notes": [],
            "origin": "pob",
            "url": entry.url if entry else None,
        }
        return card
    if entry is None:
        return None
    card = _from_catalog(entry)
    if base_type and not card["base_type"]:
        card["base_type"] = base_type
    return card if _has_content(card) else None


def build_item_card(item: dict[str, Any], catalog: Any) -> dict[str, Any] | None:
    """Card for a build_items row."""
    kind = item.get("kind")
    return item_card(
        item["item_name"],
        base_type=item.get("base_type"),
        kind=kind,
        mods=item.get("mods_json"),
        catalog=catalog,
        # rares are not in the catalog; uniques are looked up among uniques only
        catalog_kind="unique" if kind == "unique" else None,
    )


# (needle, rank): the first needle contained in the lowercased slot wins
_SLOT_RANKS: tuple[tuple[str, int], ...] = (
    ("off", 1),
    ("shield", 1),
    ("weapon 2", 1),
    ("weapon", 0),
    ("helm", 2),
    ("body", 3),
    ("glove", 4),
    ("boot", 5),
    ("belt", 6),
    ("amulet", 7),
    ("ring", 8),
    ("charm", 9),
    ("flask", 10),
    ("tincture", 10),
    ("jewel", 11),
)


def slot_rank(slot: str | None) -> int:
    """Display order: weapons, offhand, helmet, body, gloves, boots, belt, amulet, rings, charms,
    flasks, jewels, then the rest (items without a slot last)."""
    if not slot:
        return 13
    low = slot.lower()
    for needle, rank in _SLOT_RANKS:
        if needle in low:
            return rank
    return 12


def sort_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Items in gear-sheet order (stable for equal slots)."""
    return sorted(
        items,
        key=lambda i: (
            slot_rank(i.get("slot")),
            "swap" in (i.get("slot") or "").lower(),
            (i.get("slot") or "").lower(),
            0 if i.get("priority") == "core" else 1,
        ),
    )


def normalise_mod(mod: str) -> str:
    """A mod line with every number (decimals, ranges) replaced by ``#``."""
    return re.sub(r"\d+(?:\.\d+)?", "#", mod)


def _mod_summary(members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Explicit mod patterns counted across members, most frequent first (at most 8),
    each with the number of members it appears in."""
    counts: dict[str, int] = {}
    for m in members:
        for pattern in {normalise_mod(mod) for mod in parse_mods(m.get("mods_json"))["explicits"]}:
            counts[pattern] = counts.get(pattern, 0) + 1
    return [
        {"mod": pattern, "count": n}
        for pattern, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
    ]


def _rare_member_priority(members: list[dict[str, Any]]) -> str:
    """Best priority among members: core first, else the first member's priority."""
    for m in members:
        if m.get("priority") == "core":
            return "core"
    return str(members[0].get("priority") or "optional")


def collapse_rare_items(items: list[dict[str, Any]], *, pob_count: int = 0) -> list[dict[str, Any]]:
    """Display-only collapse: rares become ONE row per (slot, base_type) named
    ``Rare <base_type>`` (or ``Rare item`` without a base type), kind ``rare``, seen_in summed,
    priority ``core`` when seen_in * 2 >= pob_count (pob_count 0: the best member priority).

    Non-rare items pass through untouched, in the incoming order (call after sort_items).
    Each collapsed row also gets ``common_mods`` (see _mod_summary) and ``member_count``.
    """
    out: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    order: list[tuple[str, str]] = []
    for item in items:
        if item.get("kind") != "rare":
            out.append(item)
            continue
        base = (item.get("base_type") or "").strip()
        key = (item.get("slot") or "", base.lower())
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(item)
    for key in order:
        members = groups[key]
        base = (members[0].get("base_type") or "").strip()
        seen_in = sum(int(m.get("seen_in") or 0) for m in members)
        if pob_count > 0:
            priority = "core" if seen_in * 2 >= pob_count else "optional"
        else:
            priority = _rare_member_priority(members)
        row: dict[str, Any] = {
            **members[0],
            "item_name": f"Rare {base}" if base else "Rare item",
            "kind": "rare",
            "priority": priority,
            "seen_in": seen_in,
            "member_count": len(members),
            "common_mods": _mod_summary(members),
            "origin": "rare_summary_row",
        }
        out.append(row)
    return out


def rare_row_card(row: dict[str, Any]) -> dict[str, Any]:
    """Card for a collapsed rare row: the "Common mods" summary (most frequent first, at most
    8 lines) as explicits and ``"from M PoB rare(s)"`` as the muted footer."""
    mods = [f"{m['mod']} (in {m['count']} of {row['member_count']})" for m in row["common_mods"]]
    logger.debug("rare summary %s: %d mod line(s)", row["item_name"], len(mods))
    n = row["member_count"]
    return {
        "name": row["item_name"],
        "base_type": row.get("base_type") or None,
        "rarity": "rare",
        "requirements": None,
        "implicits": [],
        "explicits": mods,
        "notes": [],
        "origin": "rare_summary",
        "foot": f"from {n} PoB rare{'' if n == 1 else 's'}",
        "url": None,
    }


def gem_groups(skills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Skill + supports groups with poe2db links, from build_skills rows."""
    groups: list[dict[str, Any]] = []
    for row in skills:
        name = (row.get("skill_name") or "").strip()
        if not name:
            continue
        supports: list[str] = []
        raw = row.get("supports_json")
        if raw:
            try:
                data = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                data = []
            if isinstance(data, list):
                supports = [str(s).strip() for s in data if str(s).strip()]
        groups.append(
            {
                "skill": name,
                "skill_url": poe2db_url(name),
                "supports": [{"name": s, "url": poe2db_url(s)} for s in supports],
                "note": row.get("note"),
            }
        )
    return groups


SETUP_KINDS: tuple[tuple[str, str], ...] = (
    ("map", "Map types"),
    ("waystone_tier", "Waystone tiers"),
    ("tablet", "Tablets"),
    ("waystone_mod", "Waystone mods"),
    ("fragment", "Fragments"),
    ("currency", "Currency"),
    ("other", "Other"),
)

# catalog kinds tried per method_items kind (None entry = any kind)
_SETUP_LOOKUP: dict[str, tuple[str | None, ...]] = {
    "map": ("map",),
    "waystone_tier": (),
    "tablet": ("tablet", "unique"),
    "waystone_mod": (),
    "fragment": (None,),
    "currency": (None,),
    "other": (None,),
}


def setup_card(row: dict[str, Any], catalog: Any) -> tuple[dict[str, Any] | None, Any]:
    """(card, catalog entry) for a method_items row; (None, None) when the catalog lacks it."""
    for catalog_kind in _SETUP_LOOKUP.get(row.get("kind") or "other", (None,)):
        entry = catalog.lookup(row["name"], catalog_kind)
        if entry is not None:
            return item_card(row["name"], catalog=catalog, catalog_kind=catalog_kind), entry
    return None, None


_MOD_RANGE_RE = re.compile(r"\d+(?:\.\d+)?(?:\s*[—–-]\s*\d+(?:\.\d+)?)?")


def _mod_key(mod: str) -> str:
    """Comparison key of a mod line: lowercase, number ranges collapsed to ``#``,
    everything else non-alphanumeric dropped ("(10—20)% increased Pack Size in Map" and
    "15% increased Pack Size in Map" share a key)."""
    return re.sub(r"[^a-z0-9#]+", "", _MOD_RANGE_RE.sub("#", mod.lower()))


def _tablet_mod_categories(catalog: Any) -> dict[str, str]:
    """``{_mod_key(mod): category}`` over the catalog's tablet_mod entries (Prefix/Suffix)."""
    try:
        entries = catalog.by_kind("tablet_mod")
    except AttributeError:
        return {}
    return {_mod_key(str(entry.name)): str(entry.category) for entry in entries if entry.category}


def setup_groups(
    rows: list[dict[str, Any]], catalog: Any, trade_id: str | None = None
) -> list[dict[str, Any]]:
    """method_items grouped by kind (map, tablet, waystone mod, ...) with cards and links.

    The tablet group carries ``show_count_mods`` and each tablet row a ``mods_view`` list
    (``{"text", "category"}``, category from the catalog when the mod text matches one)."""
    from poe2gp.links import item_trade_url

    mod_categories = _tablet_mod_categories(catalog)
    groups: list[dict[str, Any]] = []
    for kind, label in SETUP_KINDS:
        members = []
        for row in rows:
            if row.get("kind") != kind:
                continue
            card, entry = setup_card(row, catalog)
            member = {
                **row,
                "card": card,
                "info_url": entry.url if entry is not None else None,
                "trade_url": (
                    item_trade_url(trade_id, row["name"], kind="other")
                    if kind == "tablet" and trade_id
                    else None
                ),
            }
            if kind == "tablet":
                member["mods_view"] = [
                    {"text": m, "category": mod_categories.get(_mod_key(m))}
                    for m in row.get("mods") or []
                ]
            members.append(member)
        if members:
            groups.append(
                {"kind": kind, "label": label, "rows": members, "show_count_mods": kind == "tablet"}
            )
    return groups
