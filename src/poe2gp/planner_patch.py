"""Patch check and step audit (spec 2026-12-22-upgrade-advisor section 4.6). Pure functions.

An option (or plan step) is **temporary** when a later open plan step puts something else
into the same slot / jewel socket. Its net cost is ``cost * (1 - RESALE)``. A **patch
warning** appears when a temporary option costs >= 25% of the step that replaces it; it
names cheaper non-temporary options closing the same gaps and what saving would mean.

An option that IS what the later step plans (the step has an item text and the option puts an
item of that name into the slot) is not temporary: it "fulfils step N". Titles are never matched.

An **alternative** has to close every gap the patch closes; one that only closes a good part
of them is listed too, labelled "partly".
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import planner_value as pv
from .planner_options import Option
from .pob_engine import xmlswap
from .pob_engine.types import Swap

PATCH_SHARE = 0.25  # a temporary option this big vs the replacing step is a patch
PARTLY_FRACTION = 0.5  # an alternative closing this much of a gap helps "partly"
OPEN_STATUSES = ("planned", "next")  # 'bought' steps are already in the build

_COST_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:div(?:ine)?s?|d)\b", re.IGNORECASE)


class StepLike(Protocol):
    id: int
    position: int
    title: str
    slot: str | None
    status: str
    cost_div: float | None
    est_cost: str | None
    item_text: str | None
    expected: dict[str, float | None] | None
    stale: bool


class StoredOption(Protocol):
    """A stored suggestion as the audit needs it (``gaps`` is optional: without it every
    gap in ``gap_keys`` counts as closed)."""

    id: int
    title: str
    cost_div: float | None
    gap_keys: set[str]
    temporary_step_id: int | None


def step_cost_div(step: StepLike) -> float | None:
    """The owner-set price, else a number parsed from the free note ("58 div", "60 divines",
    "20 divs", "18d")."""
    if step.cost_div is not None:
        return step.cost_div
    if step.est_cost:
        match = _COST_RE.search(step.est_cost)
        if match:
            return float(match.group(1))
    return None


def _slot_key(slot: str | None) -> str:
    return (slot or "").strip().lower()


def replacing_step(
    steps: Sequence[StepLike], slot: str, after_position: int = 0
) -> StepLike | None:
    """The first open step after ``after_position`` that puts something into ``slot``."""
    key = _slot_key(slot)
    if not key:
        return None
    later = [
        s
        for s in steps
        if s.status in OPEN_STATUSES and s.position > after_position and _slot_key(s.slot) == key
    ]
    return min(later, key=lambda s: (s.position, s.id)) if later else None


def _money(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".") if value < 10 else f"{value:.0f}"


# --- gap cover ----------------------------------------------------------------------------


def _fractions(gaps: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for gap in gaps:
        if gap.get("closed"):
            out[str(gap["key"])] = 1.0
        else:
            out[str(gap["key"])] = float(gap.get("fraction") or 0.0)
    return out


def _needed(gaps: Sequence[Mapping[str, Any]]) -> dict[str, bool]:
    """The gaps a patch is about: the ones it closes; if it closes none, the ones it closes
    at least half of."""
    closed = {str(g["key"]): True for g in gaps if g.get("closed")}
    if closed:
        return closed
    return {
        str(g["key"]): False for g in gaps if float(g.get("fraction") or 0.0) >= PARTLY_FRACTION
    }


def cover(patch_gaps: Sequence[Mapping[str, Any]], alt_gaps: Sequence[Mapping[str, Any]]) -> str:
    """How well an alternative replaces a patch: "full" (it closes every gap the patch closes),
    "partly" (it closes a good part of at least one) or "" (it does not help)."""
    need = _needed(patch_gaps)
    if not need:
        return ""
    have = _fractions(alt_gaps)
    if all(have.get(key, 0.0) >= 1.0 for key in need):
        return "full"
    if any(have.get(key, 0.0) >= PARTLY_FRACTION for key in need):
        return "partly"
    return ""


def warning_text(
    cost: float,
    step: StepLike,
    step_cost: float,
    alternatives: Sequence[tuple[str, float | None] | tuple[str, float | None, bool]],
) -> str:
    saved = cost * (1 - pv.RESALE)
    text = (
        f"Temporary until step {step.position} ({step.title}, about {_money(step_cost)} div): "
        f"this spends {_money(cost)} div, {cost / step_cost:.0%} of that step. "
        f"Save instead: step {step.position} needs {_money(step_cost)} div; "
        f"you'd be about {_money(saved)} div closer (resale assumed {pv.RESALE:.0%})."
    )
    if alternatives:
        parts = []
        for alt in alternatives:
            title, price = alt[0], alt[1]
            partly = len(alt) > 2 and bool(alt[2])
            label = title
            if price is not None:
                label += f" ({_money(price)} div{', partly' if partly else ''})"
            elif partly:
                label += " (partly)"
            parts.append(label)
        text += f" Cheaper ways to close the same gap: {', '.join(parts)}."
    return text


def _is_step_item(option: Option, step: StepLike) -> bool:
    """The option puts the very item the step plans into the slot: the step has an item text
    and ``meta["item_name"]`` (a market listing / real copy; rolls, quality, catalysts and
    runes keep the worn item and never set it) equals that item's name. Titles are never
    matched ("Replace Alpha's Howl with a rare helmet" names the item being replaced)."""
    if not step.item_text:
        return False
    name = str(option.variant.meta.get("item_name") or "").strip().lower()
    return bool(name) and name == xmlswap.item_name(step.item_text).strip().lower()


def _swap_is_step_item(swap: Swap, step: StepLike) -> bool:
    """The swap puts the very item the step plans into the slot (compared by the item's name,
    like ``_is_step_item`` does for a single)."""
    if not step.item_text:
        return False
    name = xmlswap.item_name(swap.item_text).strip().lower()
    return bool(name) and name == xmlswap.item_name(step.item_text).strip().lower()


def _dearest(found: Sequence[StepLike]) -> StepLike:
    """The dearest step (unknown prices last, then the earliest)."""
    return min(
        found,
        key=lambda st: (
            -(step_cost_div(st) if step_cost_div(st) is not None else -1.0),
            st.position,
            st.id,
        ),
    )


def _replacing_any(opt: Option, steps: Sequence[StepLike]) -> tuple[StepLike | None, bool]:
    """(the open step that decides, whether the option fulfils it). A single option is judged
    by its own slot. A combination touches several slots: a swap that puts in a step's own
    item fulfils that step; the other swaps are still checked, and the option is temporary
    with the dearest step that replaces any of THEM. Without such a step it fulfils the
    (dearest) step it matched."""
    if opt.lever != "combo":
        step = replacing_step(steps, opt.slot)
        return step, step is not None and _is_step_item(opt, step)
    swaps = list({sw.slot: sw for sw in opt.variant.swaps}.values())
    # a combination without an item change (nodes only) is judged by its own slot like a single
    if not swaps:
        step = replacing_step(steps, opt.slot)
        return step, step is not None and _is_step_item(opt, step)
    rest: list[StepLike] = []
    done: list[StepLike] = []
    for swap in swaps:
        step = replacing_step(steps, swap.slot)
        if step is not None:
            (done if _swap_is_step_item(swap, step) else rest).append(step)
    if rest:
        return _dearest(rest), False
    return (_dearest(done), True) if done else (None, False)


def apply_patch_check(options: Sequence[Option], steps: Sequence[StepLike]) -> None:
    """Flag temporary options (in place): ``temporary_step_id``, ``net_cost_div``,
    ``patch_warning``, ``patch_json`` and ``alternatives`` (cheaper non-temporary options that
    close the patch's gaps; ``alternatives_partly`` marks the ones that only help partly).
    An option naming the later step's own item is ``fulfils_step_id`` instead."""
    for opt in options:
        step, fulfils = _replacing_any(opt, steps)
        if step is None:
            continue
        if fulfils:
            opt.fulfils_step_id = step.id
            opt.patch_json = {
                "fulfils_step_id": step.id,
                "step_position": step.position,
                "step_title": step.title,
                "text": f"fulfils step {step.position} ({step.title})",
            }
            continue
        opt.temporary_step_id = step.id
        cost = opt.cost.div
        opt.net_cost_div = None if cost is None else cost * (1 - pv.RESALE)
        step_cost = step_cost_div(step)
        opt.patch_json = {
            "step_id": step.id,
            "step_position": step.position,
            "step_title": step.title,
            "step_cost_div": step_cost,
            "resale": pv.RESALE,
            "text": (
                f"temporary until step {step.position} ({step.title}"
                + (f", about {_money(step_cost)} div" if step_cost is not None else "")
                + ")"
            ),
        }
    permanent = [o for o in options if o.temporary_step_id is None]
    for opt in options:
        if opt.temporary_step_id is None or opt.cost.div is None or opt.cost.div <= 0:
            continue
        step_cost = opt.patch_json.get("step_cost_div")
        if step_cost is None or step_cost <= 0 or opt.cost.div < PATCH_SHARE * step_cost:
            continue
        found: list[tuple[Option, bool]] = []
        for other in permanent:
            if other.cost.div is None or other.cost.div >= opt.cost.div:
                continue
            how = cover(opt.gaps, other.gaps)
            if how:
                found.append((other, how == "partly"))
        found.sort(key=lambda p: (p[1], p[0].cost.div or 0.0, -p[0].value_u))
        found = found[:3]
        opt.alternatives = [o for o, _p in found]
        opt.alternatives_partly = [p for _o, p in found]
        step = next(s for s in steps if s.id == opt.temporary_step_id)
        opt.patch_warning = warning_text(
            opt.cost.div, step, step_cost, [(o.title, o.cost.div, p) for o, p in found]
        )
        opt.patch_json["share"] = opt.cost.div / step_cost
        opt.patch_json["saved_div"] = opt.cost.div * (1 - pv.RESALE)


@dataclass
class StepAudit:
    """One plan step judged against the advisor's options (read-time, no engine call)."""

    step_id: int
    position: int
    title: str
    status: str
    cost_div: float | None
    u: float | None = None
    value_per_div: float | None = None
    gap_keys: list[str] = field(default_factory=list)
    temporary_until: dict[str, Any] | None = None
    patch_warning: str = ""
    alternative_ids: list[int] = field(default_factory=list)
    alternative_partly: list[int] = field(default_factory=list)  # ids that only help partly
    cheaper_alternative: bool = False


def audit_steps(
    steps: Sequence[StepLike],
    base_stats: Mapping[str, float | None],
    stored: Sequence[StoredOption],
    targets: Sequence[Any] | None = None,
) -> list[StepAudit]:
    """Each step's own U, cost, value per div, patch status and cheaper alternatives.

    U compares the step's cumulative expected stats with the previous step's (damage is the
    build's own, no carry); a stale or never-calculated step has no U, and neither has a bought
    one (it is already in the build). A step is a patch when a later open step touches its
    slot; "cheaper alternative" lists stored options (not temporary themselves) that close the
    gaps the step closes for fewer divines.
    """
    ordered = sorted(steps, key=lambda s: (s.position, s.id))
    out: list[StepAudit] = []
    prev: Mapping[str, float | None] = base_stats
    for step in ordered:
        audit = StepAudit(step.id, step.position, step.title, step.status, step_cost_div(step))
        step_gaps: list[dict[str, Any]] = []
        if step.expected is not None and not step.stale:
            new = step.expected
            step_gaps = pv.gap_changes(prev, new, targets)
            if step.status in OPEN_STATUSES:
                old_dps = prev.get("DamageDPS")
                new_dps = new.get("DamageDPS")
                breakdown = pv.value(
                    pv.measure(prev, old_dps), pv.measure(new, new_dps), prev, new, targets
                )
                audit.u = breakdown.u
                audit.gap_keys = [g["key"] for g in step_gaps]
                if audit.cost_div is not None:
                    audit.value_per_div = breakdown.u / max(audit.cost_div, pv.COST_FLOOR_DIV)
            if step.status in (*OPEN_STATUSES, "bought"):
                prev = new
        if step.status in OPEN_STATUSES:
            later = replacing_step(ordered, step.slot or "", after_position=step.position)
            if later is not None:
                later_cost = step_cost_div(later)
                audit.temporary_until = {
                    "step_id": later.id,
                    "step_position": later.position,
                    "step_title": later.title,
                    "step_cost_div": later_cost,
                }
                cost = audit.cost_div
                if cost and later_cost and cost >= PATCH_SHARE * later_cost:
                    cheaper = _cheaper(stored, audit, step_gaps)
                    audit.patch_warning = warning_text(
                        cost, later, later_cost, [(o.title, o.cost_div, p) for o, p in cheaper]
                    )
                    audit.alternative_ids = [o.id for o, _p in cheaper]
                    audit.alternative_partly = [o.id for o, p in cheaper if p]
        if not audit.alternative_ids and audit.gap_keys and audit.cost_div:
            cheaper = _cheaper(stored, audit, step_gaps)
            audit.alternative_ids = [o.id for o, _p in cheaper]
            audit.alternative_partly = [o.id for o, p in cheaper if p]
        audit.cheaper_alternative = bool(audit.alternative_ids)
        out.append(audit)
    return out


def _stored_gaps(option: StoredOption) -> list[dict[str, Any]]:
    gaps = getattr(option, "gaps", None)
    if gaps:
        return list(gaps)
    return [{"key": k, "closed": True} for k in option.gap_keys]


def _cheaper(
    stored: Sequence[StoredOption], audit: StepAudit, step_gaps: Sequence[Mapping[str, Any]]
) -> list[tuple[StoredOption, bool]]:
    """Stored options closing the gaps this step closes, for less than the step costs; the
    flag says "only partly"."""
    if not step_gaps or audit.cost_div is None:
        return []
    found: list[tuple[StoredOption, bool]] = []
    for option in stored:
        if (
            option.temporary_step_id is not None
            or option.cost_div is None
            or option.cost_div >= audit.cost_div
        ):
            continue
        how = cover(step_gaps, _stored_gaps(option))
        if how:
            found.append((option, how == "partly"))
    found.sort(key=lambda p: (p[1], p[0].cost_div or 0.0, p[0].id))
    return found[:3]
