"""View models for the build planner pages (pure functions, no DB, no engine).

The routes (``planner_routes``) gather plain data -- snapshots, steps, targets, checks -- and the
functions here turn it into dicts of ready-to-render strings and SVG coordinates, so the templates
only loop and print. Nothing here trusts its input: every string is escaped by Jinja later.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from poe2gp import gear_view
from poe2gp.web import planner_item, planner_visuals

log = logging.getLogger(__name__)

# stats whose bigger value is worse (everything else: bigger is better)
LOWER_IS_BETTER = frozenset(
    {
        "ReqStr",
        "ReqDex",
        "ReqInt",
        "SpiritReserved",
        "MissingFireResist",
        "MissingColdResist",
        "MissingLightningResist",
        "MissingChaosResist",
    }
)
# stats where neither direction is "good" by itself
NEUTRAL_STATS = frozenset(
    {"FireResistOverCap", "ColdResistOverCap", "LightningResistOverCap", "ChaosResistOverCap"}
)

STAT_LABELS: dict[str, str] = {
    "TotalEHP": "Effective HP",
    "PhysicalMaximumHitTaken": "Max hit: physical",
    "FireMaximumHitTaken": "Max hit: fire",
    "ColdMaximumHitTaken": "Max hit: cold",
    "LightningMaximumHitTaken": "Max hit: lightning",
    "ChaosMaximumHitTaken": "Max hit: chaos",
    "Life": "Life",
    "EnergyShield": "Energy shield",
    "Mana": "Mana",
    "Ward": "Ward",
    "Armour": "Armour",
    "Evasion": "Evasion",
    "PhysicalDamageReduction": "Physical damage reduction",
    "BlockChance": "Block chance",
    "EffectiveBlockChance": "Effective block chance",
    "EffectiveSpellBlockChance": "Spell block chance",
    "FireResist": "Fire resistance",
    "ColdResist": "Cold resistance",
    "LightningResist": "Lightning resistance",
    "ChaosResist": "Chaos resistance",
    "FireResistOverCap": "Fire over cap",
    "ColdResistOverCap": "Cold over cap",
    "LightningResistOverCap": "Lightning over cap",
    "ChaosResistOverCap": "Chaos over cap",
    "Str": "Strength",
    "Dex": "Dexterity",
    "Int": "Intelligence",
    "ReqStr": "Strength needed",
    "ReqDex": "Dexterity needed",
    "ReqInt": "Intelligence needed",
    "Spirit": "Spirit",
    "SpiritReserved": "Spirit reserved",
    "SpiritUnreserved": "Spirit free",
    "MovementSpeedMod": "Movement speed",
}
# the table of an evaluated item shows these first; the rest goes under "more stats"
KEY_STATS: tuple[str, ...] = (
    "TotalEHP",
    "PhysicalMaximumHitTaken",
    "FireMaximumHitTaken",
    "ColdMaximumHitTaken",
    "LightningMaximumHitTaken",
    "ChaosMaximumHitTaken",
    "Life",
    "EnergyShield",
    "Armour",
    "Evasion",
    "EffectiveBlockChance",
    "FireResist",
    "ColdResist",
    "LightningResist",
    "ChaosResist",
    "Spirit",
    "SpiritUnreserved",
)
_PERCENT_STATS = frozenset(
    {
        "PhysicalDamageReduction",
        "BlockChance",
        "EffectiveBlockChance",
        "EffectiveSpellBlockChance",
        "FireResist",
        "ColdResist",
        "LightningResist",
        "ChaosResist",
        "FireResistOverCap",
        "ColdResistOverCap",
        "LightningResistOverCap",
        "ChaosResistOverCap",
    }
)
HIT_STATS: tuple[tuple[str, str], ...] = (
    ("PhysicalMaximumHitTaken", "Physical"),
    ("FireMaximumHitTaken", "Fire"),
    ("ColdMaximumHitTaken", "Cold"),
    ("LightningMaximumHitTaken", "Lightning"),
    ("ChaosMaximumHitTaken", "Chaos"),
)
RES_STATS: tuple[tuple[str, str], ...] = (
    ("FireResist", "Fire"),
    ("ColdResist", "Cold"),
    ("LightningResist", "Lightning"),
    ("ChaosResist", "Chaos"),
)
TILE_STATS: tuple[tuple[str, str], ...] = (
    ("Life", "Life"),
    ("EnergyShield", "Energy shield"),
    ("Mana", "Mana"),
    ("Armour", "Armour"),
    ("Evasion", "Evasion"),
    ("EffectiveBlockChance", "Block"),
    ("PhysicalDamageReduction", "Phys. reduction"),
    ("SpiritUnreserved", "Spirit free"),
    ("MovementSpeedMod", "Move speed"),
)

KIND_LABELS = {"gear": "Gear", "jewel": "Jewel", "tree": "Tree", "gem": "Gem", "other": "Other"}
STATUS_LABELS = {
    "planned": "Planned",
    "next": "Next",
    "bought": "Bought",
    "done": "Done",
    "skipped": "Skipped",
}
CHECK_ICONS = {"ok": "✓", "missing": "✗", "warn": "⚠", "info": "ℹ"}
SOURCE_LABELS = {"pobb": "pobb.in", "code": "PoB code", "bought": "bought", "cli": "Claude"}

# Item Class line of a pasted item -> the PoB slot it goes into ("" = the user picks)
CLASS_SLOTS: dict[str, str] = {
    "body armours": "Body Armour",
    "helmets": "Helmet",
    "gloves": "Gloves",
    "boots": "Boots",
    "amulets": "Amulet",
    "rings": "Ring 1",
    "belts": "Belt",
    "charms": "Charm 1",
    "life flasks": "Flask 1",
    "mana flasks": "Flask 2",
    "shields": "Weapon 2",
    "tower shields": "Weapon 2",
    "bucklers": "Weapon 2",
    "foci": "Weapon 2",
    "quivers": "Weapon 2",
    "bows": "Weapon 1",
    "crossbows": "Weapon 1",
    "wands": "Weapon 1",
    "sceptres": "Weapon 1",
    "staves": "Weapon 1",
    "quarterstaves": "Weapon 1",
    "one hand maces": "Weapon 1",
    "two hand maces": "Weapon 1",
    "spears": "Weapon 1",
    "flails": "Weapon 1",
    "talismans": "Weapon 1",
}

EQUIP_ORDER: tuple[str, ...] = (
    "Weapon 1",
    "Weapon 2",
    "Helmet",
    "Body Armour",
    "Gloves",
    "Boots",
    "Amulet",
    "Ring 1",
    "Ring 2",
    "Ring 3",
    "Belt",
    "Charm 1",
    "Charm 2",
    "Charm 3",
    "Flask 1",
    "Flask 2",
    "Weapon 1 Swap",
    "Weapon 2 Swap",
)
OPEN_STEP_STATUSES = ("planned", "next", "bought")


# --------------------------------------------------------------------------- numbers


def fmt(value: float | None, stat: str = "") -> str:
    """Human number: thousands separators, no useless decimals, ``immune`` for None."""
    if value is None:
        return "immune"
    if abs(value) >= 1000:
        text = f"{value:,.0f}"
    elif abs(value - round(value)) < 0.05:
        text = f"{round(value):d}"
    else:
        text = f"{value:.1f}"
    return text + ("%" if stat in _PERCENT_STATS else "")


def fmt_signed(diff: float, stat: str = "") -> str:
    if abs(diff) >= 1000:
        text = f"{diff:+,.0f}"
    elif abs(diff - round(diff)) < 0.05:
        text = f"{round(diff):+d}"
    else:
        text = f"{diff:+.1f}"
    return text + ("%" if stat in _PERCENT_STATS else "")


def label(stat: str) -> str:
    return STAT_LABELS.get(stat, stat)


def _num(stats: Mapping[str, float | None], key: str) -> float | None:
    v = stats.get(key)
    return float(v) if isinstance(v, int | float) else None


def target_dict(t: Any) -> dict[str, Any]:
    """A ``planner.Target`` (or dict) as a plain dict."""
    if isinstance(t, Mapping):
        return {
            "stat": str(t.get("stat")),
            "op": str(t.get("op", ">=")),
            "value": float(t.get("value", 0)),
            "label": str(t.get("label", "")),
        }
    return {"stat": t.stat, "op": t.op, "value": float(t.value), "label": t.label}


def target_for(targets: Sequence[dict[str, Any]], stat: str) -> dict[str, Any] | None:
    for t in targets:
        if t["stat"] == stat:
            return t
    return None


def target_met(t: dict[str, Any], value: float | None) -> bool:
    if value is None:  # immune is +infinity: an "at least" target is met, "at most" is missed
        return t["op"] == ">="
    return value <= t["value"] if t["op"] == "<=" else value >= t["value"]


def target_text(t: dict[str, Any]) -> str:
    return f"{label(t['stat'])} {t['op']} {fmt(t['value'], t['stat'])}"


# --------------------------------------------------------------------------- svg bars


class _Axis:
    """Maps a value to a 0..100 x position inside the bar's viewBox."""

    def __init__(self, lo: float, hi: float) -> None:
        if hi <= lo:
            hi = lo + 1.0
        self.lo, self.hi = lo, hi

    def pos(self, v: float) -> float:
        v = min(max(v, self.lo), self.hi)
        return round((v - self.lo) / (self.hi - self.lo) * 100, 2)


def _fill(axis: _Axis, v: float) -> tuple[float, float]:
    """(x, width) of a bar drawn from zero to ``v``."""
    zero, end = axis.pos(0.0), axis.pos(v)
    return min(zero, end), round(abs(end - zero), 2)


def _marker(axis: _Axis, kind: str, value: float, text: str) -> dict[str, Any]:
    return {"kind": kind, "x": axis.pos(value), "text": text}


def res_bars(
    stats: Mapping[str, float | None],
    goal_stats: Mapping[str, float | None] | None,
    targets: Sequence[dict[str, Any]],
    overcap_warn: int,
) -> list[dict[str, Any]]:
    """One bar per resistance: cap line, over-cap segment, warn zone, or a target zone."""
    ci = stats.get("Life") == 1 and stats.get("ChaosMaximumHitTaken") is None
    # the shared axis of the capped bars keeps them comparable; targeted bars get their own
    caps = [_num(stats, f"{k}Max") or 75.0 for k, _ in RES_STATS]
    over_max = max([_num(stats, f"{k}OverCap") or 0.0 for k, _ in RES_STATS] + [0.0])
    goal_vals = [_num(goal_stats, k) or 0.0 for k, _ in RES_STATS] if goal_stats else []
    shared_lo = min([0.0] + [_num(stats, k) or 0.0 for k, _ in RES_STATS] + goal_vals)
    shared_hi = max(
        max(caps) + overcap_warn + 8, max(caps) + over_max + 4, max([0.0, *goal_vals]) + 4
    )
    bars: list[dict[str, Any]] = []
    for key, name in RES_STATS:
        if key == "ChaosResist" and (ci or stats.get(key) is None):
            continue
        value = _num(stats, key)
        if value is None:
            continue
        goal = _num(goal_stats or {}, key) if goal_stats else None
        cap = _num(stats, f"{key}Max") or 75.0
        over = _num(stats, f"{key}OverCap") or 0.0
        t = target_for(targets, key)
        bar: dict[str, Any] = {
            "key": key,
            "label": name,
            "value_text": fmt(value, key),
            "markers": [],
            "legend": [],
            "note": "",
            "status": "info",
            "target": t,
            "target_text": "",
        }
        if t is not None:
            tv = t["value"]
            lo = min(0.0, value, tv, goal if goal is not None else 0.0) - 12
            hi = max(0.0, value, tv, goal if goal is not None else 0.0) + 12
            if t["op"] == ">=":
                hi = max(hi, cap + 8)
            axis = _Axis(lo, hi)
            met = target_met(t, value)
            bar["status"] = "ok" if met else "target"
            x, w = _fill(axis, value)
            bar["fill"] = {"x": x, "w": w}
            zone_x = axis.pos(tv) if t["op"] == ">=" else 0.0
            zone_w = 100 - zone_x if t["op"] == ">=" else axis.pos(tv)
            bar["zones"] = [{"kind": "target", "x": zone_x, "w": round(zone_w, 2)}]
            bar["zero"] = axis.pos(0.0)
            bar["markers"].append(_marker(axis, "target", tv, f"target {t['op']} {fmt(tv, key)}"))
            bar["legend"].append({"kind": "target", "text": f"target {t['op']} {fmt(tv, key)}"})
            gap = abs(value - tv)
            if met:
                bar["note"] = "target reached"
            else:
                direction = "lower" if t["op"] == "<=" else "higher"
                bar["note"] = f"{fmt(gap)} points {direction} to go"
            bar["target_text"] = f"{t['op']} {fmt(tv, key)}"
        else:
            axis = _Axis(shared_lo - 4 if shared_lo < 0 else 0.0, shared_hi)
            if key == "ChaosResist":
                bar["status"] = "info"
            elif value >= cap:
                bar["status"] = "ok"
            else:
                bar["status"] = "missing"
            x, w = _fill(axis, min(value, cap))
            bar["fill"] = {"x": x, "w": w}
            zones = [
                {
                    "kind": "warn",
                    "x": axis.pos(cap + overcap_warn),
                    "w": round(100 - axis.pos(cap + overcap_warn), 2),
                }
            ]
            bar["zones"] = zones
            bar["zero"] = axis.pos(0.0)
            if over > 0 and key != "ChaosResist":
                bar["over"] = {
                    "x": axis.pos(cap),
                    "w": round(axis.pos(cap + over) - axis.pos(cap), 2),
                    "warn": over > overcap_warn,
                }
                bar["value_text"] = f"{fmt(value, key)} (+{fmt(over)} over)"
                if over > overcap_warn:
                    bar["status"] = "warn"
                    bar["note"] = f"{fmt(over)} over the cap: could free an affix or node"
                else:
                    bar["note"] = f"{fmt(over)} over the cap"
            elif value < cap and key != "ChaosResist":
                bar["note"] = f"{fmt(cap - value)} short of the cap"
            if key != "ChaosResist":
                bar["markers"].append(_marker(axis, "cap", cap, f"cap {fmt(cap, key)}"))
                bar["legend"].append({"kind": "cap", "text": f"cap {fmt(cap, key)}"})
                bar["legend"].append(
                    {"kind": "warn", "text": f"over {fmt(cap + overcap_warn, key)}: warning"}
                )
        if goal is not None:
            bar["markers"].append(_marker(axis, "goal", goal, f"goal {fmt(goal, key)}"))
            bar["legend"].append({"kind": "goal", "text": f"goal {fmt(goal, key)}"})
        bars.append(bar)
    return bars


def size_bars(
    stats: Mapping[str, float | None],
    goal_stats: Mapping[str, float | None] | None,
    targets: Sequence[dict[str, Any]],
    keys: Sequence[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Horizontal bars for EHP / max hits on one shared scale (0 .. the biggest number)."""
    values: list[float] = []
    for key, _ in keys:
        for source in (stats, goal_stats or {}):
            v = _num(source, key)
            if v is not None:
                values.append(v)
        t = target_for(targets, key)
        if t is not None:
            values.append(t["value"])
    axis = _Axis(0.0, (max(values) if values else 1.0) * 1.06)
    bars: list[dict[str, Any]] = []
    for key, name in keys:
        if key not in stats:
            continue
        value = _num(stats, key)
        goal = _num(goal_stats or {}, key) if goal_stats else None
        t = target_for(targets, key)
        bar: dict[str, Any] = {
            "key": key,
            "label": name,
            "value_text": fmt(value),
            "markers": [],
            "legend": [],
            "note": "",
            "status": "info",
            "zones": [],
            "zero": 0,
            "immune": value is None,
        }
        if value is None:
            bar["fill"] = {"x": 0, "w": 100}
            bar["note"] = "cannot be hit for this type"
        else:
            bar["fill"] = {"x": 0, "w": axis.pos(value)}
        if t is not None:
            met = target_met(t, value)
            bar["status"] = "ok" if met else "missing"
            bar["markers"].append(_marker(axis, "target", t["value"], f"target {t['op']}"))
            bar["legend"].append({"kind": "target", "text": f"target {t['op']} {fmt(t['value'])}"})
            if value is not None and not met:
                bar["note"] = f"{fmt(abs(t['value'] - value))} to the target"
            elif met:
                bar["note"] = "target reached"
            else:
                bar["note"] = "immune is above an at-most target"
        if goal is not None:
            bar["markers"].append(_marker(axis, "goal", goal, f"goal {fmt(goal)}"))
            bar["legend"].append({"kind": "goal", "text": f"goal {fmt(goal)}"})
            if value is not None and not bar["note"]:
                diff = goal - value
                bar["note"] = (
                    f"{fmt(diff)} below the goal" if diff > 0 else f"{fmt(-diff)} above the goal"
                )
        bars.append(bar)
    return bars


def stat_tiles(
    stats: Mapping[str, float | None], goal_stats: Mapping[str, float | None] | None
) -> list[dict[str, Any]]:
    tiles: list[dict[str, Any]] = []
    for key, name in TILE_STATS:
        if key not in stats:
            continue
        value = _num(stats, key)
        shown = fmt(value)
        if key == "MovementSpeedMod" and value:
            shown = f"{value * 100 - 100:+.0f}%"
        tile = {"label": name, "value": shown, "goal": "", "cls": ""}
        goal = _num(goal_stats or {}, key) if goal_stats else None
        if goal is not None and value is not None and key != "MovementSpeedMod":
            diff = goal - value
            if abs(diff) >= 0.05:
                tile["goal"] = f"goal {fmt(goal, key)}"
                tile["cls"] = "behind" if diff > 0 else "ahead"
        tiles.append(tile)
    return tiles


def check_rows(checks: Sequence[Mapping[str, Any]], kinds: Sequence[str]) -> list[dict[str, Any]]:
    """Checks of the given kinds, worst first, with their icon."""
    rank = {"missing": 0, "warn": 1, "ok": 2, "info": 3}
    picked = [c for c in checks if c.get("kind") in kinds]
    picked.sort(key=lambda c: rank.get(str(c.get("status")), 4))
    return [
        {
            "status": str(c.get("status")),
            "icon": CHECK_ICONS.get(str(c.get("status")), ""),
            "message": str(c.get("message", "")),
            "kind": str(c.get("kind")),
        }
        for c in picked
    ]


# --------------------------------------------------------------------------- items


def class_slot_map() -> dict[str, str]:
    return dict(CLASS_SLOTS)


def slot_from_text(item_text: str, slots: Sequence[str]) -> str:
    """The PoB slot an item belongs into, from its ``Item Class:`` line ("" when unsure)."""
    for line in (item_text or "")[:20_000].splitlines()[:40]:
        stripped = line.strip()
        if stripped[:11].lower() == "item class:":
            slot = CLASS_SLOTS.get(stripped[11:].strip().lower(), "")
            return slot if slot in slots else ""
    return ""


def paste_card(item_text: str) -> dict[str, Any] | None:
    """Item-card data for pasted item text (game or PoB format), or None."""
    return planner_item.item_card(item_text)


def equipment(
    current_slots: Mapping[str, str],
    goal_slots: Mapping[str, str] | None,
    step_slots: Mapping[str, list[int]],
    catalog: Any,
) -> dict[str, list[dict[str, Any]]]:
    """Grid tiles: ``{"gear": [...], "jewels": [...]}`` (slot, item, goal item, step marks)."""
    names = list(current_slots) + [s for s in (goal_slots or {}) if s not in current_slots]
    ordered = [s for s in EQUIP_ORDER if s in names]
    rest = [s for s in names if s not in ordered and not s.startswith("Jewel ")]
    jewels = sorted((s for s in names if s.startswith("Jewel ")), key=lambda s: (len(s), s))
    out: dict[str, list[dict[str, Any]]] = {"gear": [], "jewels": []}
    for group, slot_names in (("gear", ordered + rest), ("jewels", jewels)):
        for slot in slot_names:
            name = current_slots.get(slot, "")
            goal_name = (goal_slots or {}).get(slot) if goal_slots is not None else None
            card = gear_view.item_card(name, catalog=catalog) if name else None
            goal_card = gear_view.item_card(goal_name, catalog=catalog) if goal_name else None
            if goal_slots is None:
                goal_state = ""
            elif goal_name == name:
                goal_state = "match"
            else:
                goal_state = "differs"
            text = slot.replace("Jewel ", "Jewel socket ") if group == "jewels" else slot
            out[group].append(
                {
                    "slot": slot,
                    "label": text,
                    "name": name,
                    "card": card,
                    "goal_name": goal_name or "",
                    "goal_card": goal_card,
                    "goal_state": goal_state,
                    "steps": step_slots.get(slot, []),
                }
            )
    return out


# --------------------------------------------------------------------------- steps


def _weakest_hit(stats: Mapping[str, float | None]) -> float | None:
    hits = [v for k, _ in HIT_STATS if (v := _num(stats, k)) is not None]
    return min(hits) if hits else None


def _gain(before: float | None, after: float | None, name: str) -> dict[str, str] | None:
    if before is None or after is None:
        return None
    diff = after - before
    if abs(diff) < 0.5:
        return {"label": name, "text": "no change", "cls": "same"}
    return {"label": name, "text": fmt_signed(diff), "cls": "up" if diff > 0 else "down"}


def step_cards(
    steps: Sequence[Any], current_stats: Mapping[str, float | None], catalog: Any = None
) -> list[dict[str, Any]]:
    """One dict per step with the expected gain against the step before it (and the step's
    item as a card with its icon when it has item text)."""
    cards: list[dict[str, Any]] = []
    prev: Mapping[str, float | None] = current_stats
    for num, step in enumerate(steps, start=1):
        expected = step.expected
        gains: list[dict[str, str]] = []
        calculable = bool(step.item_text) or bool(step.custom_mods)
        if expected is not None and calculable and step.status in OPEN_STEP_STATUSES:
            for g in (
                _gain(_num(prev, "TotalEHP"), _num(expected, "TotalEHP"), "EHP"),
                _gain(_weakest_hit(prev), _weakest_hit(expected), "Weakest hit"),
            ):
                if g is not None:
                    gains.append(g)
        if expected is not None:
            prev = expected
        cards.append(
            {
                "step": step,
                "num": num,
                "kind_label": KIND_LABELS.get(step.kind, step.kind),
                "status_label": STATUS_LABELS.get(step.status, step.status),
                "gains": gains,
                "ehp_after": fmt(_num(expected, "TotalEHP")) if expected and calculable else "",
                "no_numbers": not calculable and step.status in OPEN_STEP_STATUSES,
                "wants_item": step.kind in ("gear", "jewel"),
                "open": step.status in OPEN_STEP_STATUSES,
                "mods_text": "\n".join(step.custom_mods),
                "item_card": planner_visuals.with_icon(paste_card(step.item_text or ""), catalog),
            }
        )
    return cards


def step_slot_marks(steps: Sequence[Any]) -> dict[str, list[int]]:
    """Slot -> positions (1-based, over all steps) of the open steps that target it."""
    marks: dict[str, list[int]] = {}
    for index, step in enumerate(steps, start=1):
        if step.slot and step.status in OPEN_STEP_STATUSES:
            marks.setdefault(step.slot, []).append(index)
    return marks


# --------------------------------------------------------------------------- results


def _shown(source: Mapping[str, float | None], stat: str, value: float | None) -> str:
    """A cell: a dash when the stat is not in the result at all, "immune" only for a real None."""
    return "\u2014" if stat not in source else fmt(value, stat)


def result_rows(
    before: Mapping[str, float | None],
    after: Mapping[str, float | None],
    targets: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Before -> after rows (key stats, other stats); only changed stats, colour by direction."""
    lower = LOWER_IS_BETTER | {t["stat"] for t in targets if t["op"] == "<="}
    rows: dict[str, dict[str, Any]] = {}
    for stat in set(before) | set(after):
        b, a = _num(before, stat), _num(after, stat)
        if b is None and a is None:
            continue  # unknown or immune on both sides
        if b is not None and a is not None and abs(a - b) < 1e-9:
            continue
        if b is None or a is None:
            rows[stat] = {
                "stat": stat,
                "label": label(stat),
                "before": _shown(before, stat, b),
                "after": _shown(after, stat, a),
                "diff": "",
                "cls": "neutral",
                "word": "",
                "arrow": "",
            }
            continue
        diff = a - b
        if stat in NEUTRAL_STATS:
            cls = "neutral"
        else:
            better = diff < 0 if stat in lower else diff > 0
            cls = "good" if better else "bad"
        rows[stat] = {
            "stat": stat,
            "label": label(stat),
            "before": _shown(before, stat, b),
            "after": _shown(after, stat, a),
            "diff": fmt_signed(diff, stat),
            "cls": cls,
            "word": {"good": "better", "bad": "worse"}.get(cls, ""),
            "arrow": "▲" if diff > 0 else "▼",
        }
    key_rows = [rows[s] for s in KEY_STATS if s in rows]
    other = [rows[s] for s in sorted(rows, key=label) if s not in KEY_STATS]
    return key_rows, other


def ehp_headline(before: Mapping[str, float | None], after: Mapping[str, float | None]) -> dict:
    b, a = _num(before, "TotalEHP"), _num(after, "TotalEHP")
    if b is None or a is None:
        return {"before": fmt(b), "after": fmt(a), "diff": "", "cls": "neutral", "pct": ""}
    diff = a - b
    pct = f"{diff / b * 100:+.1f}%" if b else ""
    cls = "good" if diff > 0.5 else ("bad" if diff < -0.5 else "neutral")
    return {"before": fmt(b), "after": fmt(a), "diff": fmt_signed(diff), "cls": cls, "pct": pct}


# --------------------------------------------------------------------------- history


def sparkline(values: Sequence[float], width: int = 220, height: int = 44) -> dict[str, Any] | None:
    """SVG polyline data for a small trend line; None with fewer than two points."""
    if len(values) < 2:
        return None
    lo, hi = min(values), max(values)
    span = hi - lo or 1.0
    pad = 5
    pts = []
    for i, v in enumerate(values):
        x = pad + (width - 2 * pad) * i / (len(values) - 1)
        y = height - pad - (height - 2 * pad) * (v - lo) / span
        pts.append((round(x, 1), round(y, 1)))
    return {
        "width": width,
        "height": height,
        "points": " ".join(f"{x},{y}" for x, y in pts),
        "last_x": pts[-1][0],
        "last_y": pts[-1][1],
        "lo": fmt(lo),
        "hi": fmt(hi),
    }


def history(snapshots: Sequence[Any], current_id: int | None, goal_id: int | None) -> dict:
    """Timeline entries (newest first) with the EHP delta to the snapshot before, plus the spark."""
    line = [s for s in snapshots if s.id != goal_id and s.role != "goal"]
    entries: list[dict[str, Any]] = []
    prev_ehp: float | None = None
    series: list[float] = []
    for snap in line:
        ehp = _num(snap.stats, "TotalEHP")
        diff_text, cls = "", "neutral"
        if ehp is not None and prev_ehp is not None:
            diff = ehp - prev_ehp
            if abs(diff) >= 0.5:
                diff_text = fmt_signed(diff)
                cls = "good" if diff > 0 else "bad"
        if ehp is not None:
            series.append(ehp)
            prev_ehp = ehp
        entries.append(
            {
                "snap": snap,
                "source": SOURCE_LABELS.get(snap.source, snap.source),
                "ehp": fmt(ehp) if ehp is not None else "",
                "diff": diff_text,
                "cls": cls,
                "is_current": snap.id == current_id,
                "date": snap.created_at[:10],
            }
        )
    entries.reverse()
    return {"entries": entries, "spark": sparkline(series)}
