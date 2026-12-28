"""Visual view models of the planner: the paper doll of the current build, item before/after
diffs for the Show box and the passive-tree change view.

Pure reads of stored data (the snapshot's PoB code, a stored suggestion): no engine call and no
DB write. Every function degrades to "nothing to draw" instead of raising, because a picture is
decoration and must never break the page.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

from poe2gp import gear_view
from poe2gp import tree as tree_data
from poe2gp.pob_engine import xmlswap
from poe2gp.pob_engine.codec import code_to_xml
from poe2gp.pob_engine.xmledit import attribute_nodes
from poe2gp.web import planner_item

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- item views

_NUM = re.compile(r"[+-]?\d+(?:\.\d+)?")
_RANGE = re.compile(r"\(\s*[+-]?\d+(?:\.\d+)?\s*[-\u2013]\s*[+-]?\d+(?:\.\d+)?\s*\)")
_SPACES = re.compile(r"\s+")


def _icon(card: Mapping[str, Any], catalog: Any) -> str | None:
    """``/icons/...`` of an item card: the unique's own picture, else its base type's."""
    if catalog is None:
        return None
    try:
        unique = card.get("rarity") == "unique"
        return gear_view.item_icon(
            str(card.get("name") or ""),
            base_type=card.get("base_type") or card.get("name"),
            kind="unique" if unique else "rare",
            catalog=catalog,
        )
    except Exception:
        logger.exception("planner visuals: icon lookup failed")
        return None


def _props(text: str) -> list[str]:
    """Quality, catalyst and rune lines of PoB item text (the card parser drops them)."""
    if not planner_item.is_pob_text(text):
        return []
    try:
        item = xmlswap.equipped_item("", "", text)
    except Exception:
        return []
    out: list[str] = []
    if item.quality:
        out.append(f"Quality: {item.quality}%")
    if item.catalyst:
        quality = f" {item.catalyst_quality}%" if item.catalyst_quality else ""
        out.append(f"Catalyst: {item.catalyst}{quality}")
    for i, rune in enumerate(item.runes, start=1):
        out.append(f"Rune {i}: {'empty' if rune == 'None' else rune}")
    return out


def item_view(text: str | None, catalog: Any) -> dict[str, Any] | None:
    """Card data of item text (PoB or game text) with its icon and quality/catalyst/rune lines."""
    if not text or not text.strip():
        return None
    card = planner_item.item_card(text)
    if card is None:
        return None
    card = dict(card)
    card["icon"] = _icon(card, catalog)
    card["props"] = _props(text)
    if planner_item.is_pob_text(text):
        card["origin"] = "pob"  # real rolls, not a pasted listing
    return card


def with_icon(card: dict[str, Any] | None, catalog: Any) -> dict[str, Any] | None:
    """A card (pasted item text) with its icon set."""
    if card is None:
        return None
    card = dict(card)
    card["icon"] = _icon(card, catalog)
    return card


# --------------------------------------------------------------------------- diff


def _mod_key(line: str) -> str:
    return _SPACES.sub(" ", _NUM.sub("#", _RANGE.sub("#", line))).strip().lower()


def _prop_key(line: str) -> str:
    return line.split(":", 1)[0].strip().lower()


def _numbers(line: str) -> list[float]:
    return [float(n) for n in _NUM.findall(line)]


def _direction(before: str, after: str) -> str:
    """ "up" / "down" when the first differing number grew / shrank, else "" (a wording change)."""
    for old, new in zip(_numbers(before), _numbers(after), strict=False):
        if new > old:
            return "up"
        if new < old:
            return "down"
    return ""


def diff_lines(
    before: Sequence[str], after: Sequence[str], *, prop: bool = False
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Line views of one section for the "now" and the "after" card.

    A line is ``same``, ``chg`` (same modifier, other value; the after line carries the arrow
    and the old text), ``add`` (only after) or ``rem`` (only now). Matching is by the text with
    its numbers removed, so "+12 to Strength" and "+15 to Strength" are one modifier.
    """
    key = _prop_key if prop else _mod_key
    pair_after: dict[int, int] = {}  # after index -> before index
    used: set[int] = set()
    for i, line in enumerate(after):  # exact text first
        for j, old in enumerate(before):
            if j not in used and old == line:
                pair_after[i] = j
                used.add(j)
                break
    for i, line in enumerate(after):
        if i in pair_after:
            continue
        for j, old in enumerate(before):
            if j not in used and key(old) == key(line):
                pair_after[i] = j
                used.add(j)
                break
    now_state: dict[int, str] = {j: "rem" for j in range(len(before))}
    after_view: list[dict[str, Any]] = []
    for i, line in enumerate(after):
        j = pair_after.get(i)
        if j is None:
            after_view.append({"text": line, "state": "add", "mark": "+", "word": "added"})
        elif before[j] == line:
            now_state[j] = "same"
            after_view.append({"text": line, "state": "same", "mark": "", "word": ""})
        else:
            now_state[j] = "chg"
            way = _direction(before[j], line)
            mark = {"up": "↑", "down": "↓"}.get(way, "~")
            word = {"up": "raised", "down": "lowered"}.get(way, "changed")
            after_view.append(
                {
                    "text": line,
                    "state": "chg",
                    "mark": mark,
                    "word": f"{word}, was {before[j]}",
                    "was": before[j],
                }
            )
    now_view = [
        {
            "text": line,
            "state": now_state[j],
            "mark": {"rem": "−", "chg": "~"}.get(now_state[j], ""),
            "word": {"rem": "removed", "chg": "changes"}.get(now_state[j], ""),
        }
        for j, line in enumerate(before)
    ]
    return now_view, after_view


_SECTIONS = (
    ("implicits", "Implicit", False),
    ("runes", "Runes and enchants", False),
    ("explicits", "Modifiers", False),
    ("notes", "Properties", True),
    ("props", "Quality and sockets", True),
)


def _sections(
    now: Mapping[str, Any] | None, after: Mapping[str, Any] | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    now_sections: list[dict[str, Any]] = []
    after_sections: list[dict[str, Any]] = []
    for field, title, prop in _SECTIONS:
        old = list((now or {}).get(field) or [])
        new = list((after or {}).get(field) or [])
        if not old and not new:
            continue
        a, b = diff_lines(old, new, prop=prop)
        now_sections.append({"key": field, "title": title, "lines": a})
        after_sections.append({"key": field, "title": title, "lines": b})
    return now_sections, after_sections


def diff_pair(
    now_text: str | None,
    after_text: str | None,
    catalog: Any,
    *,
    now_fallback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """ "Now" and "after" item cards of a suggestion with their changed lines marked.

    ``now_fallback``: a catalog card used when the build XML has no text for the slot.
    """
    now = item_view(now_text, catalog) or now_fallback
    after = item_view(after_text, catalog)
    now_sections, after_sections = _sections(now, after)
    return {
        "now": None if now is None else {"card": now, "sections": now_sections},
        "after": None if after is None else {"card": after, "sections": after_sections},
    }


# --------------------------------------------------------------------------- paper doll

MAIN_SLOTS: dict[str, str] = {
    "Weapon 1": "w1",
    "Weapon 2": "w2",
    "Helmet": "helm",
    "Body Armour": "body",
    "Gloves": "gloves",
    "Boots": "boots",
    "Amulet": "amulet",
    "Ring 1": "ring1",
    "Ring 2": "ring2",
    "Ring 3": "ring3",
    "Belt": "belt",
}
_ROWS = (
    ("swap", "Weapon swap"),
    ("charms", "Charms"),
    ("flasks", "Flasks"),
    ("jewels", "Jewels"),
    ("other", "Other"),
)


def equipped_texts(pob_code: str) -> dict[str, str]:
    """Slot -> PoB item text of everything equipped in a stored PoB code ({} when unreadable)."""
    try:
        xml = code_to_xml(pob_code)
        return {slot: item.text for slot, item in xmlswap.item_texts(xml).items()}
    except Exception:
        logger.warning("planner visuals: the build has no readable items", exc_info=True)
        return {}


def _row_of(slot: str) -> str:
    if slot.endswith(" Swap"):
        return "swap"
    if slot.startswith("Charm"):
        return "charms"
    if slot.startswith("Flask"):
        return "flasks"
    if slot.startswith("Jewel "):
        return "jewels"
    return "other"


def _tile(
    slot: str,
    label: str,
    name: str,
    card: dict[str, Any] | None,
    steps: Sequence[int],
    ideas: Sequence[Mapping[str, Any]],
    uid: str,
) -> dict[str, Any]:
    return {
        "slot": slot,
        "label": label,
        "name": (card or {}).get("name") or name,
        "base": (card or {}).get("base_type") or "",
        "rarity": (card or {}).get("rarity") or "normal",
        "icon": (card or {}).get("icon"),
        "card": card,
        "steps": list(steps),
        "ideas": list(ideas),
        "uid": uid,
        "filled": True,
    }


def paper_doll(
    pob_code: str,
    slot_names: Mapping[str, str],
    catalog: Any,
    step_marks: Mapping[str, list[int]],
    ideas: Mapping[str, list[dict[str, Any]]],
    *,
    uid_prefix: str = "doll",
) -> dict[str, Any]:
    """The current build's gear as tiles: ``main`` (paper-doll cells, empty ones as placeholders)
    and ``rows`` of weapon swap, charms, flasks, jewels and other slots.

    ``slot_names``: the snapshot's slot -> item name (used for slots the XML has no text for).
    ``ideas``: slot -> top suggestions that change it (marks the tile).
    ``uid_prefix``: keeps the tooltip ids unique when a page shows two dolls.
    """
    texts = equipped_texts(pob_code)
    names = {**dict.fromkeys(texts, ""), **slot_names}
    tiles: dict[str, dict[str, Any]] = {}
    for slot, name in names.items():
        card = item_view(texts.get(slot), catalog)
        if card is None and name:
            fallback = gear_view.item_card(name, catalog=catalog)
            card = dict(fallback) if fallback else None
        if card is None and not name:
            continue
        label = slot
        tiles[slot] = _tile(
            slot,
            label,
            name,
            card,
            step_marks.get(slot, []),
            ideas.get(slot, []),
            f"{uid_prefix}-{len(tiles)}",
        )
    main: list[dict[str, Any]] = []
    for slot, area in MAIN_SLOTS.items():
        tile = tiles.pop(slot, None)
        if tile is None:
            if slot == "Ring 3":
                continue  # only builds with a third ring show it
            tile = {"slot": slot, "label": slot, "filled": False}
        tile["area"] = area
        main.append(tile)
    grouped: dict[str, list[dict[str, Any]]] = {key: [] for key, _ in _ROWS}
    jewels = sorted((s for s in tiles if s.startswith("Jewel ")), key=lambda s: (len(s), s))
    for slot in [s for s in tiles if not s.startswith("Jewel ")] + jewels:
        grouped[_row_of(slot)].append(tiles[slot])
    for number, tile in enumerate(grouped["jewels"], start=1):
        tile["label"] = f"Jewel {number}"
    rows = [
        {"key": key, "label": label, "tiles": grouped[key]} for key, label in _ROWS if grouped[key]
    ]
    return {
        "main": main,
        "rows": rows,
        "count": sum(1 for t in main if t["filled"]) + sum(len(r["tiles"]) for r in rows),
    }


# --------------------------------------------------------------------------- tree change view

_KIND = {
    tree_data.T_SMALL: "Small passive",
    tree_data.T_NOTABLE: "Notable passive",
    tree_data.T_KEYSTONE: "Keystone",
    tree_data.T_JEWEL: "Jewel socket",
    tree_data.T_START: "Class start",
    tree_data.T_ASC_START: "Ascendancy start",
}


def tree_ids(variant: Mapping[str, Any]) -> tuple[list[int], list[int], bool]:
    """(added, removed, exact) node ids of a stored tree change.

    ``exact``: PoB's real path (``tree_delta``). Older rows only know the target nodes of the
    lever (``tree``), so the path in between is missing there. A combination without a delta
    of its own is the merge of its parts' trees, in order.
    """
    delta = variant.get("tree_delta")
    if isinstance(delta, Mapping) and (delta.get("added") or delta.get("removed")):
        return _ints(delta.get("added")), _ints(delta.get("removed")), True
    parts = _parts(variant)
    if parts:
        return _merged_ids([tree_ids(p) for p in parts])
    tree = variant.get("tree")
    if isinstance(tree, Mapping):
        return _ints(tree.get("alloc")), _ints(tree.get("dealloc")), False
    return [], [], False


def _parts(variant: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The ``change`` dicts of a combination's parts ([] for anything else)."""
    meta = variant.get("meta")
    listed = meta.get("parts") if isinstance(meta, Mapping) else None
    if not isinstance(listed, list):
        return []
    return [p["change"] for p in listed if isinstance(p, Mapping) and _is_map(p.get("change"))]


def _is_map(value: Any) -> bool:
    return isinstance(value, Mapping)


def _merged_ids(
    seen: Sequence[tuple[list[int], list[int], bool]],
) -> tuple[list[int], list[int], bool]:
    """Fold parts like ``planner_options.merge``: a later opposite edit cancels the earlier."""
    added: list[int] = []
    removed: list[int] = []
    for add, drop, _exact in seen:
        prev_added, prev_removed = added, removed
        added = [n for n in prev_added if n not in drop] + [n for n in add if n not in prev_removed]
        removed = [n for n in prev_removed if n not in add] + [
            n for n in drop if n not in prev_added
        ]
    exact = bool(seen) and all(e for _a, _d, e in seen)
    return list(dict.fromkeys(added)), list(dict.fromkeys(removed)), exact


def attribute_switches(variant: Mapping[str, Any]) -> dict[int, str]:
    """Node id -> the attribute it is switched to (``edits.attributes``), parts merged in order
    (a later switch of the same node wins). Unreadable entries are left out."""
    out: dict[int, str] = {}
    for source in [*_parts(variant), variant]:
        edits = source.get("edits")
        raw = edits.get("attributes") if isinstance(edits, Mapping) else None
        for key, target in raw.items() if isinstance(raw, Mapping) else ():
            if isinstance(target, str) and target in ("str", "dex", "int"):
                try:
                    out[int(key)] = target
                except (TypeError, ValueError):
                    continue
    return out


def has_tree_change(variant: Mapping[str, Any]) -> bool:
    """True when the option or any of its parts changes passive nodes or attribute nodes."""
    added, removed, _exact = tree_ids(variant)
    return bool(added or removed or attribute_switches(variant))


def _ints(values: Any) -> list[int]:
    out: list[int] = []
    for v in values or []:
        if isinstance(v, int) and not isinstance(v, bool) and v not in out:
            out.append(v)
    return out


def _row(node: Sequence[Any]) -> dict[str, Any]:
    extra = node[7] if len(node) > 7 and isinstance(node[7], dict) else {}
    return {
        "id": int(node[0]),
        "name": str(node[4] or "(unnamed)"),
        "kind": _KIND.get(node[3], "Passive"),
        "stats": [str(s) for s in node[5]] if isinstance(node[5], list) else [],
        "keystone": node[3] == tree_data.T_KEYSTONE,
        "quest": bool(extra.get("q")),
        "rank": 0
        if node[3] == tree_data.T_KEYSTONE
        else 1
        if node[3] == tree_data.T_NOTABLE
        else 2,
    }


def _current_attributes(pob_code: str) -> dict[int, str]:
    """Allocated attribute node -> attribute in the stored build ({} when unreadable)."""
    try:
        return attribute_nodes(code_to_xml(pob_code))
    except Exception:
        logger.warning("planner visuals: the attribute nodes could not be read", exc_info=True)
        return {}


def _switched_rows(
    pob_code: str, wanted: Mapping[int, str], by_id: Mapping[int, Sequence[Any]]
) -> list[dict[str, Any]]:
    """Rows {id, name, from, to} of the attribute nodes the option switches; ``from`` is the
    attribute the node has in the build ("" when the build does not say)."""
    have = _current_attributes(pob_code)
    rows = [
        {
            "id": node,
            "name": str(by_id[node][4] or "(unnamed)"),
            "from": have.get(node, ""),
            "to": to,
        }
        for node, to in wanted.items()
        if node in by_id
    ]
    return sorted(rows, key=lambda r: (r["name"], r["id"]))


def tree_view(pob_code: str, variant: Mapping[str, Any]) -> dict[str, Any] | None:
    """Arguments of ``passive_tree(...)`` for a stored option on the current build, or None
    (no readable tree, no data for its version, or nothing to change).

    Works for every option or part with passive-node changes and for attribute switches
    (``changes["switched"]``, also part of ``focus``); a combination is its parts merged."""
    added, removed, exact = tree_ids(variant)
    return _changes_view(pob_code, added, removed, attribute_switches(variant), exact)


def _changes_view(
    pob_code: str,
    added: list[int],
    removed: list[int],
    switches: Mapping[int, str],
    exact: bool,
) -> dict[str, Any] | None:
    """The tree of ``pob_code`` with these changes marked, or None (see :func:`tree_view`)."""
    from poe2gp import build_view
    from poe2gp.research import pob as research_pob

    if not added and not removed and not switches:
        return None
    try:
        ref = research_pob.decode(pob_code).to_ref(None)
        ctx = build_view.tree_context(ref)
        compact = tree_data.load_compact(ctx["version"]) if ctx else None
    except Exception:
        logger.warning("planner visuals: the passive tree could not be read", exc_info=True)
        return None
    if ctx is None or compact is None:
        return None
    by_id = {int(n[0]): n for n in compact["nodes"]}
    added = [i for i in added if i in by_id]
    removed = [i for i in removed if i in by_id]
    switched_all = _switched_rows(pob_code, switches, by_id) if switches else []
    if not added and not removed and not switched_all:
        return None
    # a node is listed once: removed wins over switched; an added node keeps its attribute in
    # the added line (``attribute``), so it is not listed as switched as well
    taken = set(added) | set(removed)
    switched = [r for r in switched_all if r["id"] not in taken]
    to_attr = {r["id"]: r["to"] for r in switched_all if r["id"] in added}

    def rows(ids: list[int]) -> list[dict[str, Any]]:
        listed = [{**_row(by_id[i]), "attribute": to_attr.get(i, "")} for i in ids]
        return sorted(listed, key=lambda r: (r["rank"], r["name"]))

    return {
        "version": ctx["version"],
        "nodes": ctx["nodes"],
        "ascendancy": ctx["ascendancy"],
        "class_name": ctx["class_name"],
        "notables": ctx["notables"],
        "note": ctx.get("note"),
        "changes": {
            "added": added,
            "removed": removed,
            "focus": added + removed + [r["id"] for r in switched],
            "added_rows": rows(added),
            "removed_rows": rows(removed),
            "switched": switched,
            "exact": exact,
        },
    }


# --------------------------------------------------------------------------- goal build

_GOAL_MARKS = {
    "same": "You wear this",
    "roll": "You wear it, other mods",
    "new": "You don't wear this",
}


def _family(slot: str) -> str:
    """Slots that hold the same kind of item: "Ring 1" and "Ring 2", all jewel sockets, ..."""
    if slot.startswith("Weapon"):
        return "Weapon"  # either hand, either weapon set
    return re.sub(r"\s*\d+$", "", slot)


def _card_lines(card: Mapping[str, Any]) -> tuple[Any, ...]:
    """What makes two copies of an item equal: base and all lines (order does not matter)."""
    keys = ("implicits", "runes", "explicits", "notes", "props")
    return (card.get("base_type"), *(tuple(sorted(card.get(k) or ())) for k in keys))


def _mark_goal_tiles(doll: dict[str, Any], own: dict[str, Any]) -> dict[str, int]:
    """Set ``goal_state``/``goal_note`` on the goal's tiles; returns the number per state."""

    def tiles(source: dict[str, Any]) -> list[dict[str, Any]]:
        found = [*source["main"], *(t for row in source["rows"] for t in row["tiles"])]
        return [t for t in found if t["filled"]]

    worn: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for tile in tiles(own):
        worn.setdefault((_family(tile["slot"]), tile["name"]), []).append(tile)
    counts = dict.fromkeys(_GOAL_MARKS, 0)
    for tile in tiles(doll):
        copies = worn.get((_family(tile["slot"]), tile["name"]), [])
        lines = _card_lines(tile["card"] or {})
        if any(_card_lines(c["card"] or {}) == lines for c in copies):
            state = "same"
        elif copies and tile["rarity"] == "unique":
            state = "roll"
        else:
            state = "new"
        tile["goal_state"], tile["goal_note"] = state, _GOAL_MARKS[state]
        counts[state] += 1
    return counts


def _goal_gems(goal: Mapping[str, Any], own: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The goal's gem groups, each skill and support marked when the current build lacks it."""
    from poe2gp import build_view

    mine = [g for g in build_view.ref_gem_groups(dict(own)) if g["enabled"]]
    groups = build_view.ref_gem_groups(dict(goal))
    for group in groups:
        # Blasphemy, Cast on Block, ... may exist twice: compare with the closest group
        same = [g for g in mine if g["skill"] == group["skill"]]
        names = {s["name"] for s in group["supports"]}
        have = max(
            ({s["name"] for s in g["supports"]} for g in same),
            key=lambda n: len(n & names),
            default=set(),
        )
        group["missing"] = not same
        for support in group["supports"]:
            support["missing"] = support["name"] not in have
        group["extra"] = sorted(have - names)
    return groups


def _goal_tree(goal_code: str, own_code: str, goal: Mapping[str, Any], own: Mapping[str, Any]):
    """(tree to draw, whether it is marked with the changes from the current tree)."""
    from poe2gp import build_view

    plain = build_view.tree_context(dict(goal))
    wanted, have = goal.get("tree_nodes") or [], own.get("tree_nodes") or []
    # node ids are only comparable within one version of the tree
    if not plain or not have or goal.get("tree_version") != own.get("tree_version"):
        return plain, False
    had, now = set(have), set(wanted)
    mine = _current_attributes(own_code)
    switches = {
        node: attr
        for node, attr in _current_attributes(goal_code).items()
        if mine.get(node) != attr
    }
    added = [n for n in wanted if n not in had]
    removed = [n for n in have if n not in now]
    marked = _changes_view(own_code, added, removed, switches, True)
    return (marked, True) if marked else (plain, False)


def goal_view(
    goal_code: str,
    goal_slots: Mapping[str, str],
    own_code: str,
    own_slots: Mapping[str, str],
    catalog: Any,
) -> dict[str, Any]:
    """The whole goal build for the plan page: ``doll``, ``counts``, ``gems``, ``tree`` and
    ``tree_marked``. With a current build (``own_code``) everything is marked against it."""
    from poe2gp.research import pob as research_pob

    def ref(code: str) -> dict[str, Any]:
        try:
            return research_pob.decode(code).to_ref(None) if code else {}
        except Exception:
            logger.warning("planner visuals: a build could not be read", exc_info=True)
            return {}

    doll = paper_doll(goal_code, goal_slots, catalog, {}, {}, uid_prefix="goaldoll")
    goal, own = ref(goal_code), ref(own_code)
    compared = bool(own_code)
    counts = (
        _mark_goal_tiles(doll, paper_doll(own_code, own_slots, catalog, {}, {}))
        if compared
        else None
    )
    tree, marked = _goal_tree(goal_code, own_code, goal, own)
    return {
        "doll": doll,
        "compared": compared,
        "counts": counts,
        "gems": _goal_gems(goal, own),
        "gems_compared": bool(own.get("skill_groups")),
        "tree": tree,
        "tree_marked": marked,
    }
