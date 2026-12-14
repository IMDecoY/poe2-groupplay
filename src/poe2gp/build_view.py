"""View helpers for the build page's character panel (T33 / U5).

Pure functions: slot normalisation, the paperdoll model (reference PoB items, or the build's
unique items as a fallback), gem groups of the reference PoB and passive-tree version fallback.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from poe2gp import gear_view, tree
from poe2gp.icons import icon_url
from poe2gp.links import poe2db_url

logger = logging.getLogger(__name__)

#: Fixed doll slots: (key, label, width, height) in grid units, in display order.
MAIN_SLOTS: tuple[tuple[str, str, int, int], ...] = (
    ("w1", "Weapon 1", 2, 4),
    ("helm", "Helmet", 2, 2),
    ("w2", "Weapon 2 / Offhand", 2, 4),
    ("body", "Body Armour", 2, 3),
    ("amulet", "Amulet", 1, 1),
    ("gloves", "Gloves", 2, 2),
    ("belt", "Belt", 2, 1),
    ("boots", "Boots", 2, 2),
    ("ring1", "Ring 1", 1, 1),
    ("ring2", "Ring 2", 1, 1),
    ("ring3", "Ring 3", 1, 1),
)
_RARITIES = ("unique", "rare", "magic", "normal")
_UNIT_PX = 48  # nominal image size per grid unit (the CSS scales it)


def slot_key(slot: str | None) -> tuple[str, bool, int | None] | None:
    """``(group, is_swap, index)`` of a free-text slot name, or None when it is not a doll slot.

    ``group`` is one of w1, w2, helm, body, gloves, boots, belt, amulet, ring, charm, flask, jewel.
    ``index`` is the trailing number ("Ring 2" -> 2, "Flask 1" -> 1) when there is one.
    """
    if not slot:
        return None
    low = slot.strip().lower()
    swap = "swap" in low
    low = low.replace("swap", "").strip()
    num = re.search(r"(\d+)\s*$", low)
    index = int(num.group(1)) if num else None
    if re.search(r"weapon\s*2|off\s*-?hand|shield|quiver|focus", low):
        return "w2", swap, None
    if re.search(r"weapon|main\s*-?hand|two\s*-?hand|bow|staff|sceptre|wand|spear|mace", low):
        return "w1", swap, None
    for needle, group in (
        ("helm", "helm"),
        ("body", "body"),
        ("glove", "gloves"),
        ("boot", "boots"),
        ("belt", "belt"),
        ("amulet", "amulet"),
        ("ring", "ring"),
        ("charm", "charm"),
        ("flask", "flask"),
        ("jewel", "jewel"),
    ):
        if needle in low:
            return group, swap, index
    return None


def _dicts(value: Any) -> list[dict[str, Any]]:
    """The dict entries of a list; anything else (malformed stored JSON) gives an empty list."""
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _strs(value: Any) -> list[str]:
    """Non-empty stripped strings of a list (non-list gives an empty list)."""
    if not isinstance(value, list):
        return []
    return [str(v).strip() for v in value if v is not None and str(v).strip()]


def _rarity(value: Any) -> str:
    low = str(value or "").lower()
    return low if low in _RARITIES else "normal"


class _BaseIcons:
    """Longest-base-name lookup for magic items whose "base type" is the whole magic name."""

    def __init__(self, catalog: Any) -> None:
        self._catalog = catalog
        self._bases: list[Any] | None = None

    def find(self, name: str) -> str | None:
        if self._catalog is None or not name:
            return None
        if self._bases is None:
            try:
                entries = [e for e in self._catalog.by_kind("base") if getattr(e, "icon", None)]
            except Exception:  # catalog stand-ins without by_kind
                entries = []
            self._bases = sorted(entries, key=lambda e: -len(e.name))
        low = name.lower()
        for entry in self._bases:
            if entry.name.lower() in low:
                return icon_url(entry.icon)
        return None


def _make_item(
    uid: str,
    *,
    name: str,
    base_type: str | None,
    rarity: str,
    implicits: list[str],
    explicits: list[str],
    catalog: Any,
    bases: _BaseIcons,
    mods_json: Any = None,
) -> dict[str, Any]:
    kind = _rarity(rarity)
    mods = mods_json if mods_json is not None else {"implicits": implicits, "explicits": explicits}
    card = gear_view.item_card(
        name,
        base_type=base_type,
        kind=kind,
        mods=mods,
        catalog=catalog,
        catalog_kind="unique" if kind == "unique" else None,
    )
    if card is None:
        card = {
            "name": name,
            "base_type": base_type,
            "rarity": kind,
            "requirements": None,
            "implicits": [],
            "explicits": [],
            "notes": [],
            "origin": "pob",
            "url": None,
            "icon": gear_view.item_icon(name, base_type=base_type, kind=kind, catalog=catalog),
        }
    if not card.get("icon"):
        card["icon"] = bases.find(base_type or name) or bases.find(name)
    return {
        "uid": uid,
        "name": name,
        "base_type": base_type,
        "rarity": kind,
        "icon": card.get("icon"),
        "card": card,
        "poe2db_url": poe2db_url(name if kind == "unique" else (base_type or name)),
    }


def _pack_slot(key: str, label: str, w: int, h: int, item: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "w": w,
        "h": h,
        "img_w": w * _UNIT_PX,
        "img_h": h * _UNIT_PX,
        "item": item,
    }


def build_doll(
    ref_pob: dict[str, Any] | None, build_items: list[dict[str, Any]], catalog: Any
) -> dict[str, Any]:
    """Paperdoll model.

    ``slots``: the fixed doll slots (main weapon set); ``swap_slots``: the two weapon slots of the
    swap set (empty list when the PoB has no swap items); ``charms`` / ``flasks`` / ``jewels``:
    the filled slots of those rows. ``from_ref`` says where the items came from.
    """
    bases = _BaseIcons(catalog)
    # (group, swap) -> {index: item}
    found: dict[tuple[str, bool], dict[int, dict[str, Any]]] = {}
    uid = 0

    def put(group: str, swap: bool, index: int | None, item: dict[str, Any]) -> None:
        bucket = found.setdefault((group, swap), {})
        slot_no = index if index is not None else len(bucket) + 1
        while slot_no in bucket and index is None:
            slot_no += 1
        bucket.setdefault(slot_no, item)

    ref_items = _dicts(ref_pob.get("items")) if isinstance(ref_pob, dict) else []
    from_ref = bool(ref_items)
    if from_ref:
        for raw in ref_items:
            parsed = slot_key(str(raw.get("slot") or ""))
            name = str(raw.get("name") or "").strip()
            if parsed is None or not name:
                continue
            group, swap, index = parsed
            uid += 1
            put(
                group,
                swap,
                index,
                _make_item(
                    f"d{uid}",
                    name=name,
                    base_type=raw.get("base_type") or None,
                    rarity=raw.get("rarity") or "normal",
                    implicits=_strs(raw.get("implicits")),
                    explicits=_strs(raw.get("explicits")),
                    catalog=catalog,
                    bases=bases,
                ),
            )
    else:
        for row in build_items:
            if row.get("kind") != "unique":
                continue
            parsed = slot_key(row.get("slot"))
            if parsed is None or parsed[0] in ("flask", "jewel"):
                continue
            group, swap, index = parsed
            uid += 1
            put(
                group,
                swap,
                index,
                _make_item(
                    f"d{uid}",
                    name=row["item_name"],
                    base_type=row.get("base_type") or None,
                    rarity="unique",
                    implicits=[],
                    explicits=[],
                    catalog=catalog,
                    bases=bases,
                    mods_json=row.get("mods_json"),
                ),
            )

    def single(group: str, swap: bool = False) -> dict[str, Any] | None:
        bucket = found.get((group, swap)) or {}
        return bucket[min(bucket)] if bucket else None

    rings = found.get(("ring", False)) or {}
    ring_items = [rings[k] for k in sorted(rings)]
    items_by_key: dict[str, dict[str, Any] | None] = {
        "w1": single("w1"),
        "w2": single("w2"),
        "helm": single("helm"),
        "body": single("body"),
        "gloves": single("gloves"),
        "boots": single("boots"),
        "belt": single("belt"),
        "amulet": single("amulet"),
        "ring1": ring_items[0] if len(ring_items) > 0 else None,
        "ring2": ring_items[1] if len(ring_items) > 1 else None,
        "ring3": ring_items[2] if len(ring_items) > 2 else None,
    }
    slots = [
        _pack_slot(key, label, w, h, items_by_key[key])
        for key, label, w, h in MAIN_SLOTS
        if key != "ring3" or items_by_key["ring3"] is not None
    ]
    swap_w1, swap_w2 = single("w1", True), single("w2", True)
    swap_slots: list[dict[str, Any]] = []
    if swap_w1 or swap_w2:
        swap_slots = [
            _pack_slot("w1", "Weapon 1 (swap)", 2, 4, swap_w1),
            _pack_slot("w2", "Weapon 2 / Offhand (swap)", 2, 4, swap_w2),
        ]

    def row(group: str, label: str, w: int, h: int) -> list[dict[str, Any]]:
        bucket = found.get((group, False)) or {}
        return [_pack_slot(group, f"{label} {n}", w, h, bucket[n]) for n in sorted(bucket)]

    return {
        "from_ref": from_ref,
        "slots": slots,
        "swap_slots": swap_slots,
        "charms": row("charm", "Charm", 1, 1),
        "flasks": row("flask", "Flask", 1, 2),
        "jewels": row("jewel", "Jewel", 1, 1),
        "filled": sum(1 for s in slots if s["item"]) + sum(1 for s in swap_slots if s["item"]),
    }


def ref_gem_groups(ref_pob: dict[str, Any]) -> list[dict[str, Any]]:
    """Gem groups of the reference PoB: main skill group first, disabled groups last.

    The first gem of a group is its skill, the rest are supports.
    """
    main = str(ref_pob.get("main_skill") or "").strip().lower()
    groups: list[dict[str, Any]] = []
    for raw in _dicts(ref_pob.get("skill_groups")):
        gems = _strs(raw.get("gems"))
        if not gems:
            continue
        slot = str(raw.get("slot") or "")
        groups.append(
            {
                "skill": gems[0],
                "skill_url": poe2db_url(gems[0]),
                "supports": [{"name": g, "url": poe2db_url(g)} for g in gems[1:]],
                "enabled": raw.get("enabled", True) is not False,
                "swap": "swap" in slot.lower(),
                "main": False,
            }
        )
    if main:
        for group in groups:
            if group["skill"].lower() == main and group["enabled"] and not group["swap"]:
                group["main"] = True
                break
        else:
            for group in groups:
                names = [group["skill"]] + [s["name"] for s in group["supports"]]
                if group["enabled"] and any(n.lower() == main for n in names):
                    group["main"] = True
                    break
    groups.sort(key=lambda g: (not g["enabled"], not g["main"], g["swap"]))
    return groups


def plain_gem_groups(skills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Same shape as :func:`ref_gem_groups`, from the build_skills rows (no PoB yet)."""
    out: list[dict[str, Any]] = []
    # main = first text/import row (same rule as the builds list), never a PoB-copied skill
    main_name = next(
        (
            (s["skill_name"] or "").strip()
            for s in skills
            if s.get("origin", "text") in ("text", "import")
        ),
        None,
    )
    for group in gear_view.gem_groups(skills):
        out.append(
            {
                "skill": group["skill"],
                "skill_url": group["skill_url"],
                "supports": group["supports"],
                "enabled": True,
                "swap": False,
                "main": main_name is not None and group["skill"] == main_name,
            }
        )
    return out


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", version))


def available_tree_versions() -> list[str]:
    """Versions with a bundled compact tree, newest first."""
    try:
        names = [p.stem for p in tree.TREE_DIR.glob("*.json") if tree.valid_version(p.stem)]
    except OSError:
        return []
    return sorted(names, key=_version_key, reverse=True)


def tree_context(ref_pob: dict[str, Any] | None) -> dict[str, Any] | None:
    """Template data for the passive-tree section, or None when there is nothing to show.

    Falls back to the newest bundled tree when the PoB's tree version has no data, and then
    carries a ``note`` ("tree shown with 0.5 data").
    """
    if not ref_pob:
        return None
    raw_nodes = ref_pob.get("tree_nodes")
    nodes = (
        [n for n in raw_nodes if isinstance(n, int) and not isinstance(n, bool)]
        if isinstance(raw_nodes, list)
        else []
    )
    if not nodes:
        return None
    wanted = str(ref_pob.get("tree_version") or "")
    version = wanted
    compact = tree.load_compact(wanted) if wanted else None
    note = None
    if compact is None:
        for candidate in available_tree_versions():
            compact = tree.load_compact(candidate)
            if compact is not None:
                version = candidate
                note = f"tree shown with {version.replace('_', '.')} data"
                if wanted:
                    note += f" (the PoB uses {wanted.replace('_', '.')})"
                break
    if compact is None:
        return None
    return {
        "version": version,
        "nodes": nodes,
        "note": note,
        "notables": tree.allocated_notables(compact, nodes),
        "ascendancy": ref_pob.get("ascendancy"),
        "class_name": ref_pob.get("class_name"),
    }
