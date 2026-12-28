"""View models of the upgrade advisor panel and the step audit badges (no routes, no engine).

Everything here reads stored data (``planner_finder`` read functions). State is always shown as
text and a symbol as well as colour (arrows, words for screen readers).
"""

from __future__ import annotations

import html
import json
import logging
import math
import re
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
from typing import Any

from poe2gp import gear_view, planner, planner_checks, planner_finder
from poe2gp import planner_value as pvalue
from poe2gp.web import planner_view as pv
from poe2gp.web import planner_visuals

logger = logging.getLogger(__name__)

TABS = (("best", "Best value"), ("biggest", "Biggest upgrades"), ("gaps", "Fix gaps"))
ROUTE_TAB = ("route", "Route to goal")  # first and default, only when the run made a route

LEVER_LABELS = {
    "rolls": "Roll",
    "quality": "Quality",
    "catalyst": "Catalyst",
    "runes": "Rune",
    "tree": "Tree",
    "replace": "Replace",
    "goal": "From your goal",
    "combo": "Combination",
    "route": "Route",
}
COST_KIND_LABELS = {
    "trade": "instant buyout",
    "estimate": "estimate",
    "ninja": "poe.ninja price",
    "assumed": "assumed",
    "respec": "respec",
    "free": "free",
    "unknown": "price unknown",
}
PHASE_LABELS = {
    "rolls": "roll headroom",
    "quality": "quality",
    "catalyst": "catalysts",
    "runes": "runes",
    "tree": "passive tree",
    "replace": "market",
    "market": "market",
    "goal": "your goal build",
    "combo": "combinations and route",
    "route": "route to your goal",
    "patch": "patch check",
    "store": "saving results",
    "saving": "saving results",
}
STATUS_TEXT = {
    "queued": "Waiting to start",
    "running": "Checking",
    "interrupted": "The last check was interrupted",
    "failed": "The last check failed",
}
FINISHED_STALE = "The last check is out of date: the build or the carry changed since."
NO_RUN = "No upgrade check has run for this build yet."
NO_CURRENT = "Import the character first; the advisor needs a current build."
LINK_CARRY_HINT = "Support build? Link your carry to score damage."


def money(value: float | None) -> str:
    if value is None:
        return "?"
    if value < 10:
        return f"{value:.2f}".rstrip("0").rstrip(".") or "0"
    return f"{value:.0f}"


def pct(value: float | None) -> str:
    """Signed percentage of a relative change (0.123 -> '+12.3%')."""
    if value is None:
        return ""
    shown = value * 100
    if abs(shown) < 0.05:
        return "0%"
    digits = 0 if abs(shown) >= 100 else 1
    return f"{shown:+.{digits}f}%".replace("-", "−")


def _direction(value: float | None) -> tuple[str, str, str]:
    """(css class, arrow, word) of a change; the word is for screen readers."""
    if value is None or abs(value) < 0.0005:
        return "flat", "", "no change"
    if value > 0:
        return "up", "▲", "better"
    return "down", "▼", "worse"


def ago(iso: str | None, now: datetime | None = None) -> str:
    if not iso:
        return ""
    try:
        when = datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return ""
    seconds = max(0, int(((now or datetime.now(UTC)) - when).total_seconds()))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return when.strftime("%Y-%m-%d")


# --------------------------------------------------------------------------- one option row


def chips(delta: dict[str, Any], *, carry: bool) -> list[dict[str, str]]:
    """Breakdown chips of one option: EHP, weakest hit, damage, target progress."""
    out: list[dict[str, str]] = []
    parts = (
        ("EHP", delta.get("ehp")),
        ("Weakest hit", delta.get("hit")),
        ("Carry damage" if carry else "Damage", delta.get("dps")),
        ("Curse strength", delta.get("curse")),
        ("Curse area", delta.get("curse_area")),
    )
    for label, value in parts:
        if value is None or abs(float(value)) < 0.0005:
            continue
        cls, arrow, word = _direction(float(value))
        out.append(
            {"label": label, "text": pct(float(value)), "cls": cls, "arrow": arrow, "word": word}
        )
    for entry in delta.get("targets") or []:
        try:
            label, progress = str(entry[0]), float(entry[1])
        except (IndexError, TypeError, ValueError):
            continue
        if abs(progress) < 0.0005:
            continue
        cls, arrow, word = _direction(progress)
        out.append(
            {
                "label": f"Target {label}",
                "text": f"{progress * 100:+.0f}%".replace("-", "−"),
                "cls": cls,
                "arrow": arrow,
                "word": "closer" if progress > 0 else "further away",
            }
        )
    return out


def _cost_text(div: float | None, kind: str) -> str:
    if div is None:
        return "price unknown"
    if kind in ("free", "respec") or div == 0:
        return "free" if kind != "respec" else "free (respec)"
    return f"{money(div)} div"


def cost_view(sug: planner_finder.Suggestion) -> dict[str, Any]:
    """Price text, the kind label and the value per divine."""
    kind = COST_KIND_LABELS.get(sug.cost_kind, sug.cost_kind)
    per_div = pvalue.value_per_div_known(sug) if sug.cost_div not in (None, 0) else None
    if per_div is not None and per_div <= 0:
        per_div = None
    return {
        "text": _cost_text(sug.cost_div, sug.cost_kind),
        "kind": kind if sug.cost_kind not in ("free", "unknown") else "",
        "note": sug.cost_note,
        "free": sug.cost_div == 0,
        "per_div": None if per_div is None else pvalue.format_per_div(per_div),
        "net": None if sug.net_cost_div is None else money(sug.net_cost_div),
    }


def _http(url: Any) -> str | None:
    """A trade link only when it is http(s): the value comes from stored JSON."""
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        return url
    return None


def cost_dict_view(cost: Any) -> dict[str, Any]:
    """``cost_view`` of a stored cost dict ({div, kind, note, trade_url}) of a route step or
    part. The kind keeps its label ("estimate", "assumed", ...), so a made-up price is never
    shown as a real one. Unreadable values become "price unknown"."""
    cost = cost if isinstance(cost, Mapping) else {}
    div = _num(cost.get("div"))
    kind_key = str(cost.get("kind") or "")
    kind = COST_KIND_LABELS.get(kind_key, kind_key)
    return {
        "text": _cost_text(div, kind_key),
        "kind": kind if kind_key not in ("free", "unknown") else "",
        "note": str(cost.get("note") or ""),
        "free": div == 0,
        "per_div": None,
        "net": None,
        "div": div,
        "trade_url": _http(cost.get("trade_url")),
    }


def _num(value: Any) -> float | None:
    """A finite number or None (JSON from the database may hold anything)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def swap_of(sug: planner_finder.Suggestion) -> dict[str, Any] | None:
    """The first item swap of an option (None for changes without an item)."""
    swaps = sug.variant.get("swaps") or []
    if swaps and isinstance(swaps[0], dict) and swaps[0].get("item_text"):
        return swaps[0]
    return None


def swaps_of(variant: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every item swap of a stored change that has an item text."""
    return [s for s in variant.get("swaps") or [] if isinstance(s, dict) and s.get("item_text")]


def _has_edits(edits: Any) -> bool:
    return isinstance(edits, Mapping) and bool(edits.get("gems") or edits.get("attributes"))


def _has_tree(tree: Any) -> bool:
    return isinstance(tree, Mapping) and bool(tree.get("alloc") or tree.get("dealloc"))


def keep_swap(sug: planner_finder.Suggestion) -> dict[str, Any] | None:
    """The swap of an option that may be kept as a candidate: exactly ONE item swap and
    nothing else (no gem/attribute edits, no tree change, no parts), and not a "You decide"
    option. WHY: a candidate holds one item; anything more would be dropped and the stored
    numbers would no longer describe it."""
    variant = sug.variant
    swaps = swaps_of(variant)
    meta = variant.get("meta") or {}
    if (
        len(swaps) != 1
        or len(variant.get("swaps") or []) != 1
        or _has_edits(variant.get("edits"))
        or _has_tree(variant.get("tree"))
        or (isinstance(meta, Mapping) and meta.get("parts"))
        or sug.decide
    ):
        return None
    return swaps[0]


def _tree_text_of(meta: Any) -> str:
    meta = meta if isinstance(meta, Mapping) else {}
    parts = []
    if meta.get("dealloc"):
        parts.append("remove " + ", ".join(str(n) for n in meta["dealloc"]))
    if meta.get("alloc"):
        parts.append("allocate " + ", ".join(str(n) for n in meta["alloc"]))
    text = "; ".join(parts)
    return text[:1].upper() + text[1:]


def tree_text(sug: planner_finder.Suggestion) -> str:
    return _tree_text_of(sug.variant.get("meta"))


def _alternatives(
    conn: sqlite3.Connection | None, sug: planner_finder.Suggestion
) -> list[dict[str, Any]]:
    """The cheaper options a patch warning points at (read from the stored run)."""
    ids = sug.alternative_ids
    partly = set(sug.alternative_partly_ids)
    out: list[dict[str, Any]] = []
    if conn is None:
        return out
    for alt_id in ids[:3]:
        try:
            alt = planner_finder.get_suggestion(conn, sug.plan_id, alt_id)
        except LookupError:
            continue
        price = (
            "price unknown"
            if alt.cost_div is None
            else ("free" if alt.cost_div == 0 else f"{money(alt.cost_div)} div")
        )
        out.append({"title": alt.title, "price": price, "partly": alt_id in partly})
    return out


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


def _value_text(value: Any) -> str:
    """A ranking value (fractional gain) as a signed percentage, or "?"."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return "?" if value in (None, "") else str(value)
    return pct(float(value)) or "0%"


def needs_view(variant: dict[str, Any]) -> list[dict[str, Any]]:
    """The conditions a variant needs (``needs`` of the stored variant, may be absent)."""
    out: list[dict[str, Any]] = []
    for entry in variant.get("needs") or []:
        if not isinstance(entry, dict) or not entry.get("text"):
            continue
        text = str(entry["text"])
        source = str(entry.get("source") or "")
        confirmed = bool(entry.get("confirmed"))
        out.append(
            {
                "var": str(entry.get("config_var") or ""),
                "text": text,
                "source": source,
                "line": f"needs: {text}" + (f" ({source})" if source else ""),
                "on": _value_text(entry.get("value_on")),
                "off": _value_text(entry.get("value_off")),
                "confirmed": confirmed,
                "origin": str(entry.get("origin") or ""),
            }
        )
    return out


def gives_up_view(variant: Mapping[str, Any]) -> list[dict[str, str]]:
    """The lines of the replaced items that go away, each with what it does for the build."""
    rows = variant.get("gives_up")
    return [
        {k: str(r.get(k) or "") for k in ("slot", "line", "effect")}
        for r in (rows if isinstance(rows, list) else [])
        if isinstance(r, Mapping) and r.get("line")
    ]


def loses_view(variant: dict[str, Any]) -> list[str]:
    """What the change takes away (``loses`` of the stored variant, may be absent)."""
    return [str(x) for x in variant.get("loses") or [] if str(x).strip()]


def idea_slots(conn: sqlite3.Connection, plan_id: int, limit: int = 8) -> dict[str, list[dict]]:
    """Slot -> the top suggestions that change it (marks the tiles of the paper doll)."""
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        rows = planner_finder.list_suggestions(conn, plan_id, "best")[:limit]
    except Exception:
        logger.exception("planner advisor: could not read the top options of plan %s", plan_id)
        return out
    for sug in rows:
        if sug.lever == "tree" or not sug.slot:
            continue
        out.setdefault(sug.slot, []).append({"id": sug.id, "title": sug.title})
    return out


def _confirmed(plan: planner.Plan) -> list[str]:
    raw = getattr(plan, "confirmed_conditions", None) or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = []
    return [str(v) for v in raw] if isinstance(raw, list | tuple) else []


def _forced_off(base: dict[str, Any]) -> list[dict[str, str]]:
    """The default-on conditions the base was evaluated without (``forced_off`` of the run)."""
    out: list[dict[str, str]] = []
    for entry in base.get("forced_off") or []:
        if isinstance(entry, dict):
            var = str(entry.get("config_var") or entry.get("var") or "")
            text = str(entry.get("text") or entry.get("label") or var)
        else:
            var = text = str(entry)
        if var:
            out.append({"var": var, "text": text})
    return out


def conditions_context(
    plan: planner.Plan, base: dict[str, Any], rows: list[dict[str, Any]]
) -> dict[str, Any]:
    """Data of the owner's "conditions I keep up" form: every condition the shown options
    need or the base was checked without, with the plan's confirmed ones ticked."""
    confirmed = _confirmed(plan)
    options: dict[str, dict[str, Any]] = {}
    for item in _forced_off(base):
        options[item["var"]] = {"var": item["var"], "text": item["text"], "source": ""}
    for row in rows:
        for need in row["needs"]:
            if need["var"]:
                options[need["var"]] = {
                    "var": need["var"],
                    "text": need["text"],
                    "source": need["source"],
                    "pob": need["origin"] == "pob",  # ticked in the user's PoB: not ours to toggle
                }
    for var in confirmed:
        options.setdefault(var, {"var": var, "text": var, "source": ""})
    for opt in options.values():
        opt["on"] = opt["var"] in confirmed
        opt.setdefault("pob", False)
    return {"options": list(options.values()), "forced": _forced_off(base), "confirmed": confirmed}


def own_part(sug: planner_finder.Suggestion) -> dict[str, Any]:
    """A single option written like a stored part (title, lever, slot, change, cost)."""
    return {
        "title": sug.title,
        "lever": sug.lever,
        "slot": sug.slot,
        "change": sug.variant,
        "cost": {
            "div": sug.cost_div,
            "kind": sug.cost_kind,
            "note": sug.cost_note,
            "trade_url": sug.trade_url,
        },
    }


def sug_steps(sug: planner_finder.Suggestion) -> list[dict[str, Any]]:
    """The plan steps of one option: one per part of a combination (in order), else for the
    option itself; each from its own change, so the recalculated numbers are the option's.

    "You decide" rows may become steps (the user decided); their reason starts the detail and
    their custom mods are left out (see ``part_steps``)."""
    reason = sug.decide
    parts = stored_parts(sug.variant)
    if not parts:
        return part_steps(own_part(sug), reason=reason, detail=sug.detail)
    out: list[dict[str, Any]] = []
    for part in parts:
        detail = part_detail(sug.detail, str(part.get("title") or ""))
        out.extend(part_steps(part, reason=reason, detail=detail))
    return out


def _step_count(sug: planner_finder.Suggestion) -> int:
    try:
        return len(sug_steps(sug))
    except Exception:
        logger.exception("planner advisor: the steps of option %s could not be counted", sug.id)
        return 1


def widened_gaps(sug: planner_finder.Suggestion, base: Mapping[str, Any] | None) -> list[str]:
    """What the option takes from a value that is already too low today (``base["gaps"]`` of
    the run). WHY: a cap that is met is never lost, but one that is not met may get worse, and
    the EHP number alone hides that."""
    after = {g["key"]: g.get("deficit") for g in pvalue.base_gaps(sug.stats)}
    out: list[str] = []
    for gap in (base or {}).get("gaps") or []:
        if not isinstance(gap, dict) or gap.get("kind") not in ("res", "attr", "spirit"):
            continue
        before, now = _num(gap.get("deficit")), _num(after.get(gap.get("key")))
        if before is None or now is None or now < before + 0.5:
            continue
        stat = str(gap.get("stat") or "")
        if gap["kind"] == "res":
            name = planner_checks.stat_name(stat)
            out.append(f"{name}: {now:g}% under its cap instead of {before:g}%")
        else:
            name = stat if stat == "Spirit" else planner_checks.stat_name(stat)
            out.append(f"{name}: {now:g} short instead of {before:g}")
    return out


def row_view(
    sug: planner_finder.Suggestion,
    *,
    carry: bool,
    conn: sqlite3.Connection | None = None,
    catalog: Any = None,
    base: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    patch = sug.patch or {}
    return {
        "sug": sug,
        "lever": LEVER_LABELS.get(sug.lever, sug.lever),
        "chips": chips(sug.delta, carry=carry),
        "cost": cost_view(sug),
        "temporary": _sentence(str(patch.get("text") or ""))
        if sug.temporary_step_id is not None
        else "",
        "alternatives": _alternatives(conn, sug) if sug.patch_warning else [],
        "fulfils": str(patch.get("text") or "") if patch.get("fulfils_step_id") else "",
        "warning": sug.patch_warning,
        "fixes": [str(g.get("label", g.get("key", ""))) for g in sug.gaps],
        "can_keep": keep_swap(sug) is not None,
        "tree": tree_text(sug),
        "needs": needs_view(sug.variant),
        "loses": loses_view(sug.variant),
        "worse": widened_gaps(sug, base),
        "gives_up": gives_up_view(sug.variant),
        "parts": [part_view(p, catalog) for p in stored_parts(sug.variant)],
        "reason": sug.decide,
        "step_count": _step_count(sug),
    }


# --------------------------------------------------------------------------- parts and steps


def stored_parts(variant: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The stored parts of a combination ([] for a single option or unreadable data)."""
    meta = variant.get("meta")
    listed = meta.get("parts") if isinstance(meta, Mapping) else None
    if not isinstance(listed, list):
        return []
    return [p for p in listed if isinstance(p, dict) and isinstance(p.get("change"), dict)]


_NAME_SPEC = re.compile(r'nameSpec="([^"]*)"')


def _gem_name(gem_xml: Any) -> str:
    found = _NAME_SPEC.search(gem_xml) if isinstance(gem_xml, str) else None
    return html.unescape(found.group(1)) if found else "a gem"


def _gem_text(edits: Mapping[str, Any]) -> str:
    lines = []
    for edit in edits.get("gems") or []:
        if not isinstance(edit, Mapping):
            continue
        new, old = _gem_name(edit.get("gem_xml")), edit.get("replace")
        lines.append(f"Use {new} instead of {old}" if old else f"Add {new}")
    return "; ".join(lines)


def _attribute_text(edits: Mapping[str, Any]) -> str:
    raw = edits.get("attributes")
    targets = [t for t in (raw.values() if isinstance(raw, Mapping) else ()) if isinstance(t, str)]
    if not targets:
        return ""
    names = {"str": "Strength", "dex": "Dexterity", "int": "Intelligence"}
    where = sorted({names.get(t, t) for t in targets})
    n = len(targets)
    return f"Switch {n} attribute node{'s' if n != 1 else ''} to {', '.join(where)}"


def _tree_summary(tree: Any) -> str:
    if not _has_tree(tree):
        return ""
    add, drop = len(tree.get("alloc") or []), len(tree.get("dealloc") or [])
    bits = [f"allocate {add}" if add else "", f"remove {drop}" if drop else ""]
    return "Passive tree: " + ", ".join(b for b in bits if b)


def part_kind(change: Mapping[str, Any]) -> str:
    """ "item", "gem", "attribute", "tree" or "other": what the part mostly does."""
    edits = change.get("edits")
    if swaps_of(change):
        return "item"
    if isinstance(edits, Mapping) and edits.get("gems"):
        return "gem"
    if isinstance(edits, Mapping) and edits.get("attributes"):
        return "attribute"
    return "tree" if _has_tree(change.get("tree")) else "other"


def part_view(part: Mapping[str, Any], catalog: Any = None) -> dict[str, Any]:
    """One part of a combination or route step for the page: title, lever label, slot, what
    it changes as short text and, for items, the card(s) with icon (``catalog`` None = none).
    Never raises: a part that cannot be read still shows its title."""
    change = part.get("change") if isinstance(part.get("change"), Mapping) else {}
    edits = change.get("edits") if isinstance(change.get("edits"), Mapping) else {}
    cards = []
    if catalog is not None:
        for swap in swaps_of(change):
            card = planner_visuals.item_view(str(swap["item_text"]), catalog)
            if card is not None:
                cards.append(card)
    texts = [_gem_text(edits), _attribute_text(edits), _tree_summary(change.get("tree"))]
    lever = str(part.get("lever") or change.get("lever") or "")
    return {
        "title": str(part.get("title") or ""),
        "lever": LEVER_LABELS.get(lever, lever),
        "slot": str(part.get("slot") or ""),
        "kind": part_kind(change),
        "card": cards[0] if cards else None,
        "cards": cards,
        "text": "; ".join(t for t in texts if t),
        "cost": cost_dict_view(part.get("cost")),
    }


def part_detail(detail: str, title: str) -> str:
    """The detail line of one part inside a combination's detail (``"<title>: <detail>"`` per
    line, see ``planner_combos._part_line``); "" when there is none."""
    prefix = f"{title}: "
    for line in detail.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return ""


def _step_edits(change: Mapping[str, Any]) -> dict[str, Any] | None:
    """The edits a step stores: the change's gem/attribute edits plus its REQUESTED tree (not
    ``tree_delta``: the step is recalculated by PoB, which finds the path itself)."""
    out: dict[str, Any] = {}
    edits = change.get("edits")
    if isinstance(edits, Mapping):
        out.update({k: edits[k] for k in ("gems", "attributes") if edits.get(k)})
    if _has_tree(change.get("tree")):
        out["tree"] = change["tree"]
    return out or None


def _step_kind_of(change: Mapping[str, Any], slot: str | None) -> str:
    if slot is not None:
        return "jewel" if slot.startswith("Jewel") else "gear"
    edits = change.get("edits")
    if isinstance(edits, Mapping) and edits.get("gems"):
        return "gem"
    return "tree" if _step_edits(change) else "other"


def _detail_text(
    reason: str, detail: str, change: Mapping[str, Any], cost: Mapping[str, Any]
) -> str:
    bits = [reason.strip(), detail.strip()]
    tree = _tree_text_of(change.get("meta"))
    bits.append(tree + "." if tree else "")
    if cost.get("note") and cost.get("kind") in ("estimate", "assumed"):
        bits.append(f"Price: {cost['note']}.")
    return " ".join(b for b in bits if b)[: planner.MAX_DETAIL]


def part_steps(
    part: Mapping[str, Any], *, reason: str = "", detail: str = ""
) -> list[dict[str, Any]]:
    """The step dicts (for ``planner.validate_steps`` / ``add_steps``) of one stored part.

    One step per item swap; the part's edits (gems, attributes, requested tree), custom mods,
    price and trade link sit on the FIRST step, so nothing is applied or paid twice. Without
    an item swap the part is one step without slot. ``reason`` ("You decide" rows) starts the
    detail and drops the custom mods: what only holds for a moment must not become lasting.
    """
    change = part.get("change") if isinstance(part.get("change"), Mapping) else {}
    cost = part.get("cost") if isinstance(part.get("cost"), Mapping) else {}
    title = str(part.get("title") or "Change")
    div = _num(cost.get("div"))
    mods = [] if reason else [str(m) for m in change.get("custom_mods") or []]
    base = {
        "detail": _detail_text(reason, detail, change, cost),
        "est_cost": (money(div) + " div")[: planner.MAX_EST_COST] if div else None,
        "cost_div": div,
        "trade_url": _http(cost.get("trade_url")),
        "custom_mods": mods,
        "edits": _step_edits(change),
    }
    swaps = swaps_of(change)
    if not swaps:
        return [
            {
                **base,
                "title": title[: planner.MAX_TITLE],
                "kind": _step_kind_of(change, None),
                "slot": None,
                "item_text": None,
                "keep_runes": False,
            }
        ]
    out = []
    for n, swap in enumerate(swaps):
        slot = str(swap.get("slot") or part.get("slot") or "")[: planner.MAX_SLOT] or None
        step = {
            "title": (title if n == 0 else f"{title} ({slot})")[: planner.MAX_TITLE],
            "kind": _step_kind_of(change, slot or ""),
            "slot": slot,
            "item_text": str(swap["item_text"]),
            "keep_runes": bool(swap.get("keep_runes")),
        }
        if n == 0:
            out.append({**base, **step})
        else:
            out.append(
                {
                    **base,
                    **step,
                    "detail": "",
                    "est_cost": None,
                    "cost_div": None,
                    "trade_url": None,
                    "custom_mods": [],
                    "edits": None,
                }
            )
    return out


def _same_step(step: planner.Step, wanted: Mapping[str, Any]) -> bool:
    """An open plan step that already does what ``wanted`` (a validated step) does: same slot,
    item and edits; the title only matters for a step with neither item nor edits."""
    same = (
        step.slot == wanted["slot"]
        and step.item_text == wanted["item_text"]
        and step.edits == wanted["edits"]
    )
    if wanted["item_text"] is not None:
        # the worn runes are part of what the step does: another flag is another step
        same = same and step.keep_runes == bool(wanted.get("keep_runes"))
    if wanted["item_text"] is None and wanted["edits"] is None:
        same = same and step.title == wanted["title"]
    return same


def missing_steps(
    existing: Sequence[planner.Step], wanted: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The raw step dicts of ``wanted`` that no OPEN plan step does yet (validated first, so
    the comparison sees the canonical item text and edits; ValueError of the validation
    passes through)."""
    checked = planner.validate_steps(list(wanted))
    open_steps = [s for s in existing if s.status in pv.OPEN_STEP_STATUSES]
    return [
        raw
        for raw, v in zip(wanted, checked, strict=True)
        if not any(_same_step(s, v) for s in open_steps)
    ]


# --------------------------------------------------------------------------- the route

RES_STATS = (
    ("FireResist", "Fire"),
    ("ColdResist", "Cold"),
    ("LightningResist", "Lightning"),
    ("ChaosResist", "Chaos"),
)
SHARES = (("ehp", "TotalEHP"), ("armour", "Armour"), ("es", "EnergyShield"))
SHARE_LABELS = {"ehp": "Effective HP", "armour": "Armour", "es": "Energy shield"}
RES_CAP = 75.0  # the usual resistance cap: above it a change gives no more safety


def metric(before: Any, after: Any, stat: str = "") -> dict[str, Any]:
    """Before -> after of one number: texts ("?" when unknown), the signed difference, the
    relative change and the direction (class, arrow, word). Higher is better."""
    b, a = _num(before), _num(after)
    out: dict[str, Any] = {
        "before": "?" if b is None else pv.fmt(b, stat),
        "after": "?" if a is None else pv.fmt(a, stat),
        "diff": "",
        "pct": "",
        "cls": "flat",
        "arrow": "",
        "word": "no change",
        "value": a,
    }
    if b is None or a is None:
        out["word"] = "unknown"
        return out
    diff = a - b
    if abs(diff) < (0.05 if stat.endswith("Resist") else 0.5):
        return out
    out["diff"] = pv.fmt_signed(diff, stat)
    out["pct"] = pct(diff / b) if b else ""
    out["cls"], out["arrow"], out["word"] = _direction(diff)
    return out


def res_metric(key: str, before: Any, after: Any) -> dict[str, Any]:
    """``metric`` of one resistance, with a direction that does not judge: lightning is wanted
    very low by some builds, and what lies above the cap is worth nothing. In both cases the
    class is "neutral" and the word says "higher" or "lower" (the arrow keeps the direction)."""
    out = metric(before, after, key)
    b, a = _num(before), _num(after)
    if not out["diff"] or b is None or a is None:
        return out
    capped = min(a, RES_CAP) - min(b, RES_CAP)
    if key == "LightningResist" or abs(capped) < 0.05:
        out["cls"] = "neutral"
        out["word"] = "higher" if a > b else "lower"
    return out


def share_view(value: Any) -> dict[str, Any] | None:
    """Share of the goal's value as a progress line: ``value`` in percent (may pass 100),
    ``text``, ``bar`` capped to 0..100 and ``over`` when the build is past the goal."""
    share = _num(value)
    if share is None:
        return None
    percent = share * 100
    return {
        "value": round(percent, 1),
        "text": f"{percent:.0f}%",
        "bar": round(min(100.0, max(0.0, percent)), 1),
        "over": percent > 100,
    }


def _stats(raw: Any) -> dict[str, Any]:
    return raw if isinstance(raw, dict) else {}


def _goal_pair(before: Any, after: Any) -> dict[str, Any]:
    b, a = _stats(before), _stats(after)
    return {
        key: {"before": share_view(b.get(stat)), "after": share_view(a.get(stat))}
        for key, stat in SHARES
    }


def _start_view(start: Mapping[str, Any], goal: Any, carry: bool) -> dict[str, Any]:
    stats = _stats(start)
    out: dict[str, Any] = {
        "ehp": metric(stats.get("TotalEHP"), stats.get("TotalEHP"))["after"],
        "armour": metric(stats.get("Armour"), stats.get("Armour"))["after"],
        "es": metric(stats.get("EnergyShield"), stats.get("EnergyShield"))["after"],
        "res": [
            {"key": k, "label": label, "text": metric(stats.get(k), stats.get(k), k)["after"]}
            for k, label in RES_STATS
        ],
        "carry": metric(stats.get("carry_dps"), stats.get("carry_dps"))["after"] if carry else None,
        "goal": {key: share_view(_stats(goal).get(stat)) for key, stat in SHARES},
    }
    return out


def _step_view(
    number: int,
    step: Mapping[str, Any],
    prev: Mapping[str, Any],
    prev_goal: Any,
    prev_dps: Any,
    *,
    carry: bool,
    catalog: Any,
) -> dict[str, Any]:
    stats = _stats(step.get("stats"))
    parts = [part_view(p, catalog) for p in step.get("parts") or [] if isinstance(p, dict)]
    total = _num(step.get("total_cost_div"))
    sid = step.get("suggestion_id")
    goal = _goal_pair(prev_goal, step.get("goal"))
    return {
        "number": number,
        "index": number,
        "title": str(step.get("title") or ""),
        "parts": parts,
        "cost": cost_dict_view(step.get("cost")),
        "total": {"div": total, "text": "?" if total is None else _cost_text(total, "")},
        "ehp": metric(prev.get("TotalEHP"), stats.get("TotalEHP")),
        "armour": metric(prev.get("Armour"), stats.get("Armour")),
        "es": metric(prev.get("EnergyShield"), stats.get("EnergyShield")),
        "res": [
            {"key": k, "label": label, **res_metric(k, prev.get(k), stats.get(k))}
            for k, label in RES_STATS
        ],
        "carry": metric(prev_dps, step.get("carry_dps")) if carry else None,
        "goal": goal,
        "shares": [
            {"label": SHARE_LABELS[k], "text": goal[k]["after"]["text"]}
            for k, _stat in SHARES
            if goal[k]["after"]
        ],
        "in_plan": False,
        "addable": False,
        "add_label": "Add to my plan",
        "suggestion_id": sid if isinstance(sid, int) and not isinstance(sid, bool) else None,
    }


def _progress(start: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The progress lines to the goal: share today -> share after the last step. A line whose
    share is unknown (the goal has no such value) is left out."""
    if not steps:
        return []
    out: list[dict[str, Any]] = []
    for key, _stat in SHARES:
        now = (start.get("goal") or {}).get(key)
        end = steps[-1]["goal"][key]["after"]
        if now is None or end is None:
            continue
        out.append({"key": key, "label": SHARE_LABELS[key], "now": now, "end": end})
    return out


def route_shape_ok(route: Any) -> bool:
    """A stored route has the shape the view reads: ``steps`` a list of objects and ``start``
    an object (anything inside may be missing or null)."""
    return (
        isinstance(route, dict)
        and isinstance(route.get("steps"), list)
        and all(isinstance(s, dict) for s in route["steps"])
        and isinstance(route.get("start"), dict)
    )


def build_route(
    route: Any,
    *,
    carry: bool = False,
    catalog: Any = None,
    open_steps: Sequence[planner.Step] = (),
) -> dict[str, Any] | None:
    """The route view model, or None when ``route`` has no valid shape. Never raises.

    ``start``: texts of the build before step 1 and its goal shares. Per step (see
    ``_step_view``): number, title, parts, cost, running total, EHP / armour / energy shield /
    four resistances / carry damage as before -> after (the previous step, or the start),
    goal shares before/after (0..100 bar, text may pass 100%), ``in_plan`` (every step of the
    route step is an open plan step) and ``suggestion_id``. ``not_reached``, ``partial``.
    """
    if not route_shape_ok(route):
        return None
    try:
        start = route["start"]
        prev: Mapping[str, Any] = _stats(start)
        prev_goal, prev_dps = route.get("goal"), start.get("carry_dps")
        steps = []
        for number, raw in enumerate(route["steps"], start=1):
            view = _step_view(number, raw, prev, prev_goal, prev_dps, carry=carry, catalog=catalog)
            try:
                wanted = _route_step_steps(number, raw)
                view["in_plan"] = bool(wanted) and not missing_steps(open_steps, wanted)
            except Exception:
                logger.warning("planner advisor: route step %s cannot be added", number)
                wanted, view["in_plan"] = [], False
            addable = bool(wanted) and all(v["addable"] for v in steps)
            view["addable"] = addable
            view["add_label"] = (
                f"Add steps 1-{number} to my plan"
                if number > 1 and not all(v["in_plan"] for v in steps)
                else "Add to my plan"
            )
            steps.append(view)
            prev, prev_goal, prev_dps = (
                _stats(raw.get("stats")),
                raw.get("goal"),
                raw.get("carry_dps"),
            )
        reached = [
            {"title": str(n.get("title") or ""), "reason": str(n.get("reason") or "")}
            for n in route.get("not_reached") or []
            if isinstance(n, dict)
        ]
        start_view = _start_view(start, route.get("goal"), carry)
        return {
            "start": start_view,
            "progress": _progress(start_view, steps),
            "steps": steps,
            "not_reached": reached,
            "partial": bool(route.get("partial")),
            "carry": carry,
        }
    except Exception:
        logger.exception("planner advisor: a stored route could not be shown")
        return None


def _route_step_steps(number: int, step: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The plan steps one route step stands for (parts in order); [] when unreadable."""
    out: list[dict[str, Any]] = []
    parts = [p for p in step.get("parts") or [] if isinstance(p, dict)]
    for part in parts:
        if not isinstance(part.get("change"), dict):
            return []
        out.extend(part_steps(part, detail=f"Step {number} of the route to your goal."))
    return out


def _readable_steps(number: int, step: Any) -> list[dict[str, Any]]:
    """``_route_step_steps`` that also passes the plan's own checks; [] when damaged."""
    try:
        wanted = _route_step_steps(number, step)
        planner.validate_steps(wanted)
    except (ValueError, TypeError, KeyError, AttributeError):
        return []
    return wanted


def route_plan_steps(route: Any, upto: int) -> list[dict[str, Any]]:
    """The wanted plan steps of route steps 1..``upto`` in order (the route is a chain: a
    later step is only right after the earlier ones)."""
    if not route_shape_ok(route):
        return []
    out: list[dict[str, Any]] = []
    for number, raw in enumerate(route["steps"][:upto], start=1):
        wanted = _readable_steps(number, raw)
        if not wanted:  # a damaged step: the later ones are only right after it
            return []
        out.extend(wanted)
    return out


def route_places(
    route: Any, upto: int, existing: Sequence[planner.Step], wanted: Sequence[dict[str, Any]]
) -> list[int | None]:
    """For every step ``missing_steps(existing, wanted)`` returns: the id of the plan step it
    goes before, which is the next step of the route that is already open in the plan (None:
    the end). WHY per step: the plan can hold step 2 while 1 and 3 are missing."""
    if not route_shape_ok(route):
        return [None] * len(missing_steps(existing, wanted))
    chain = list(wanted)
    for number, raw in enumerate(route["steps"][upto:], start=upto + 1):
        chain.extend(_readable_steps(number, raw))
    open_steps = sorted(
        (s for s in existing if s.status in pv.OPEN_STEP_STATUSES), key=lambda s: s.position
    )
    held = [
        next((s.id for s in open_steps if _same_step(s, v)), None)
        for v in planner.validate_steps(chain)
    ]
    return [
        next((h for h in held[n + 1 :] if h is not None), None)
        for n in range(len(wanted))
        if held[n] is None
    ]


def _fresh_carry(plan: planner.Plan, run: planner_finder.FinderRun) -> bool:
    return bool(plan.has_carry and (run.base or {}).get("has_damage"))


def route_view(
    conn: sqlite3.Connection, plan: planner.Plan, run: planner_finder.FinderRun | None
) -> dict[str, Any] | None:
    """The route of a finished run for the page (None without a stored route or with one of
    no valid shape; never raises)."""
    if run is None or not route_shape_ok(run.route):
        return None
    catalog = _catalog()
    try:
        open_steps = planner.get_steps(conn, plan.id)
    except Exception:
        logger.exception("planner advisor: the steps of plan %s could not be read", plan.id)
        open_steps = []
    view = build_route(
        run.route, carry=_fresh_carry(plan, run), catalog=catalog, open_steps=open_steps
    )
    if view is not None:
        view["run_id"] = run.id
    return view


def _catalog() -> Any:
    """The item catalog for small item pictures (None when it cannot be read)."""
    try:
        return gear_view.get_catalog()
    except Exception:
        logger.exception("planner advisor: the item catalog could not be read")
        return None


def decide_rows(
    conn: sqlite3.Connection, plan: planner.Plan, catalog: Any = None
) -> list[dict[str, Any]]:
    """The "You decide" options of the fresh run as rows (``row_view`` plus ``reason``)."""
    try:
        run = planner_finder.current_run(conn, plan.id)
        if run is None:
            return []
        carry = _fresh_carry(plan, run)
        return [
            {
                **row_view(s, carry=carry, conn=conn, catalog=catalog, base=run.base),
                "reason": s.decide,
            }
            for s in planner_finder.decide_view(conn, plan.id)
        ]
    except Exception:
        logger.exception("planner advisor: could not read the 'You decide' options")
        return []


# --------------------------------------------------------------------------- the panel


def run_view(
    run: planner_finder.FinderRun | None,
    fresh: bool,
    has_current: bool,
    position: int | None = None,
) -> dict[str, Any]:
    """The status line of the panel."""
    if not has_current:
        return {"state": "none", "text": NO_CURRENT, "active": False}
    if run is None:
        return {"state": "none", "text": NO_RUN, "active": False}
    if run.waiting:
        text = "Waiting for a free slot"
        if position is not None:
            text += f" (position {position})"
        if run.rerun:
            text += " · will check again after this run"
        return {"state": "queued", "text": text, "active": True}
    if run.status == "queued":  # taken by a worker, not started yet
        return {"state": "running", "text": "Starting\u2026", "active": True}
    if run.active:
        phase = PHASE_LABELS.get(run.phase, run.phase)
        text = f"{STATUS_TEXT.get(run.status, 'Checking')}: {run.evals}/{run.max_evals} evaluations"
        if phase:
            text += f" · {phase}"
        if run.market_total:
            text += f" · market {run.market_done}/{run.market_total} slots"
        if run.rerun:
            text += " · will check again after this run"
        return {
            "state": "running",
            "text": text,
            "active": True,
            "evals": run.evals,
            "max": run.max_evals,
        }
    if run.status == "done":
        when = ago(run.finished_at or run.created_at)
        if not fresh:
            return {"state": "stale", "text": FINISHED_STALE, "active": False}
        text = f"Checked {when}" if when else "Checked"
        if run.partial:
            text += f" · {run.budget_note}"
        return {"state": "partial" if run.partial else "done", "text": text, "active": False}
    text = STATUS_TEXT.get(run.status, "The last check did not finish")
    if run.error:
        text += f": {run.error}"
    return {"state": run.status, "text": text, "active": False}


def _pick_tab(tab: str, has_route: bool) -> str:
    """The shown tab: an explicit, existing one wins; else "route" when the run made a route,
    else "best" (a tab the plan does not have falls back without an error)."""
    valid = dict(((ROUTE_TAB,) if has_route else ()) + TABS)
    if tab in valid:
        return tab
    return "route" if has_route else "best"


def advisor_context(conn: sqlite3.Connection, plan: planner.Plan, tab: str = "") -> dict[str, Any]:
    """Everything ``_planner_advisor.html`` shows; never raises (the page must still render).

    ``tab`` "" = no choice: "Route to goal" when the fresh run has a route, else "best".
    ``route`` is ``route_view`` (None without one), ``decide`` the "You decide" rows."""
    has_current = plan.current_snapshot_id is not None
    ctx: dict[str, Any] = {
        "tab": _pick_tab(tab, False),
        # the tab the user picked ("" = none): only that one is written into refresh and poll
        # addresses, so a panel opened before the first check still lands on the route later
        "tab_param": tab if tab in {k for k, _ in (ROUTE_TAB, *TABS)} else "",
        "tabs": TABS,
        "route": None,
        "decide": [],
        "run": run_view(None, False, has_current),
        "carry_line": "",
        "rows": [],
        "gaps": [],
        "counts": {},
        "budget": plan.budget_div,
        "budget_text": "" if plan.budget_div is None else money(plan.budget_div),
        "has_carry": plan.has_carry,
        "carry_label": plan.carry_label or "",
        "carry_when": (plan.carry_imported_at or "")[:10],
        "link_hint": LINK_CARRY_HINT,
        "has_current": has_current,
        "active": False,
        "conditions": {"options": [], "forced": [], "confirmed": []},
    }
    if not has_current:
        return ctx
    try:
        latest = planner_finder.latest_run(conn, plan.id)
        fresh = planner_finder.current_run(conn, plan.id)
        position = None
        if latest is not None and latest.waiting:
            position = planner_finder.queue_position(conn, latest.id)
        ctx["run"] = run_view(
            latest,
            fresh is not None and latest is not None and fresh.id == latest.id,
            True,
            position,
        )
        if latest is not None and latest.active:
            ctx["active"] = True
        shown = fresh
        if shown is None:
            return ctx
        base = shown.base or {}
        carry = bool(plan.has_carry and base.get("has_damage"))
        ctx["route"] = route_view(conn, plan, shown)
        catalog = _catalog()
        ctx["decide"] = decide_rows(conn, plan, catalog)
        ctx["tabs"] = ((ROUTE_TAB,) if ctx["route"] else ()) + TABS
        tab = ctx["tab"] = _pick_tab(tab, ctx["route"] is not None)
        gain = base.get("buff_gain")
        if plan.has_carry:
            label = plan.carry_label or "Carry"
            if isinstance(gain, int | float) and base.get("dps_without_buffs"):
                ctx["carry_line"] = f"Carry: {label} · your buffs add {pct(float(gain))} damage"
            elif base.get("has_damage"):
                ctx["carry_line"] = f"Carry: {label}"
            else:
                ctx["carry_line"] = f"Carry: {label} · it shows no damage in PoB"
        best = planner_finder.list_suggestions(conn, plan.id, "best")
        biggest = planner_finder.list_suggestions(conn, plan.id, "biggest")
        groups = planner_finder.gap_view(conn, plan.id)
        ctx["counts"] = {"best": len(best), "biggest": len(biggest), "gaps": len(groups)}
        if ctx["route"]:
            ctx["counts"]["route"] = len(ctx["route"]["steps"])
        as_row = partial(row_view, carry=carry, conn=conn, catalog=catalog, base=base)
        if tab == "best":
            ctx["rows"] = [as_row(s) for s in best]
        elif tab == "biggest":
            ctx["rows"] = [as_row(s) for s in biggest]
        elif tab == "gaps":
            ctx["gaps"] = [
                {
                    "key": g.key,
                    "label": g.label,
                    "rows": [as_row(s) for s in g.options],
                }
                for g in groups
            ]
        ctx["base"] = {
            "dps": base.get("dps"),
            "has_damage": bool(base.get("has_damage")),
        }
        shown_rows = ctx["rows"] or [r for g in ctx["gaps"] for r in g["rows"]]
        ctx["conditions"] = conditions_context(plan, base, shown_rows)
    except Exception:
        logger.exception("planner advisor: could not read the stored results of plan %s", plan.id)
        ctx["rows"] = []
        ctx["gaps"] = []
    return ctx


def step_audits(conn: sqlite3.Connection, plan_id: int) -> dict[int, dict[str, Any]]:
    """Audit badge data per step id (value per div, patch, cheaper alternative)."""
    try:
        audits = planner_finder.audit(conn, plan_id)
    except Exception:
        logger.exception("planner advisor: step audit of plan %s failed", plan_id)
        return {}
    out: dict[int, dict[str, Any]] = {}
    best_ids: set[int] = set()
    biggest_ids: set[int] = set()
    if any(a.alternative_ids for a in audits):
        try:
            best_ids = {s.id for s in planner_finder.list_suggestions(conn, plan_id, "best")}
            biggest_ids = {s.id for s in planner_finder.list_suggestions(conn, plan_id, "biggest")}
        except Exception:
            logger.exception("planner advisor: could not list options for the step links")
    for a in audits:
        until = a.temporary_until or {}
        out[a.step_id] = {
            "value_per_div": (
                None if a.value_per_div is None else pvalue.format_per_div(a.value_per_div)
            ),
            "cheaper": a.cheaper_alternative,
            "alternative_id": a.alternative_ids[0] if a.alternative_ids else None,
            "alternative_partly": bool(
                a.alternative_ids and a.alternative_ids[0] in a.alternative_partly
            ),
            "alternative_tab": "best"
            if a.alternative_ids and a.alternative_ids[0] in best_ids
            else "biggest"
            if a.alternative_ids and a.alternative_ids[0] in biggest_ids
            else "gaps",
            "patch_until": until.get("step_position"),
            "patch_title": until.get("step_title", ""),
            "warning": a.patch_warning,
        }
    return out
