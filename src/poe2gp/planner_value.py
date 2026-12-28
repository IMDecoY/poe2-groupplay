"""The advisor's value scale (spec 2026-12-22-upgrade-advisor section 4.0).

Every option is a variant of the current build, measured in PoB and compared with the base by
RELATIVE change, so doubling EHP is worth the same as doubling damage::

    U = 0.30*ln(EHP'/EHP) + 0.20*ln(hit'/hit) + 0.50*ln(DPS'/DPS) + sum(0.05 * target progress)

A support build (a plan with a linked carry) also gets 0.50*ln(curse strength'/curse strength)
+ 0.25*ln(curse area'/curse area); what weakens its curses is no option at all
(``planner_support``).

The constants are fixed (no user setting); changing them needs a spec change. This module is
pure: no DB, no engine.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from . import planner_checks

# --- fixed constants (spec 4.0; R6: a change needs a spec update) -------------------------
W_EHP = 0.30
W_HIT = 0.20
W_DPS = 0.50
W_TARGET = 0.05
W_CURSE = 0.50  # support builds: strength of the own curses
W_CURSE_AREA = 0.25  # support builds: how far they reach
NOISE_FLOOR = 0.005  # a relative change under 0.5% counts as 0 (PoB rounding, config jitter)
SIDE_LOSS_MIN = 0.0005  # smaller relative losses are float noise, not worth a line
MIN_VALUE = 0.005  # "Best value" lists options with U >= this
COST_FLOOR_DIV = 0.02  # value per div divides by max(cost, this)
RESALE = 0.6  # share of a temporary item's price assumed recoverable (R5, assumed)

_HIT_KEYS = (
    "PhysicalMaximumHitTaken",
    "FireMaximumHitTaken",
    "ColdMaximumHitTaken",
    "LightningMaximumHitTaken",
    "ChaosMaximumHitTaken",
)
_ATTRIBUTES = (("Str", "ReqStr"), ("Dex", "ReqDex"), ("Int", "ReqInt"))
# the damage stats the engine returns (a target can be set on any of them)
_DPS_KEYS = ("DamageDPS", "FullDPS", "CombinedDPS", "TotalDPS", "FullDotDPS")
_CAPPED = ("FireResist", "ColdResist", "LightningResist")

# The texts `breaks` appends, one constant each (spec 2026-12-25 §4.1): `fixable` recognises
# them, so the producer and the recogniser cannot drift apart. They are user-facing and must
# not change.
T_EHP = "EHP could not be calculated"
T_SPIRIT = "Spirit no longer covers the reservations"
T_PRESENCE = "Presence radius shrinks"  # prefix: the radii differ per build
T_DAMAGE_LOST = "damage lost"  # appended by the finder for a variant that deals no damage
T_REQ = "{name} requirement no longer met"  # format with stat_name(have_key)
T_CAP = "{name} cap no longer met"  # format with stat_name(res key)
T_TARGET = "target {name} lost"  # format with stat_name(target stat)


@dataclass(frozen=True)
class Measure:
    """What one evaluation contributes to the value: ``dps`` is None when there is no
    damage term (a support plan without a linked carry)."""

    ehp: float
    hit: float | None
    dps: float | None


@dataclass(frozen=True)
class Breakdown:
    """U and its parts. ``d_*`` are relative changes (0.12 = +12%) after the noise floor;
    ``d_dps`` is None without a damage term; ``targets`` holds (label, progress) pairs."""

    u: float
    d_ehp: float
    d_hit: float
    d_dps: float | None
    target_progress: float
    targets: tuple[tuple[str, float], ...] = ()
    d_curse: float = 0.0
    d_area: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "u": self.u,
            "ehp": self.d_ehp,
            "hit": self.d_hit,
            "dps": self.d_dps,
            "target_progress": self.target_progress,
            "targets": [[label, p] for label, p in self.targets],
            "curse": self.d_curse,
            "curse_area": self.d_area,
        }


def weakest_hit(stats: Mapping[str, float | None]) -> float | None:
    """The smallest finite max hit over phys/fire/cold/lightning/chaos (None if none)."""
    hits = [v for k in _HIT_KEYS if (v := _finite(stats.get(k))) is not None and v > 0]
    return min(hits) if hits else None


def _finite(value: object) -> float | None:
    """``value`` as a float if it is a finite number, else None (NaN / inf / non-numbers)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def measure(stats: Mapping[str, float | None], dps: float | None) -> Measure:
    """Measure from PoB stats; ``dps`` is the carry's or the build's own damage (or None).
    Non-finite numbers count as missing."""
    ehp = _finite(stats.get("TotalEHP"))
    dps_f = _finite(dps)
    return Measure(
        ehp=ehp if ehp is not None else 0.0,
        hit=weakest_hit(stats),
        dps=dps_f if dps_f is not None and dps_f > 0 else None,
    )


def _rel(base: float | None, new: float | None) -> float:
    """Relative change base -> new with the noise floor; 0 when it cannot be formed."""
    if base is None or new is None or base <= 0:
        return 0.0
    change = new / base - 1.0
    return 0.0 if abs(change) < NOISE_FLOOR else change


def _ln1p(change: float) -> float:
    return math.log(max(1.0 + change, 1e-3))


def target_progress(
    base: Mapping[str, float | None],
    new: Mapping[str, float | None],
    targets: Sequence[Any] | None,
) -> list[tuple[str, float]]:
    """Per unmet-at-base target: the fraction of its gap the variant closes (-1..1)."""
    out: list[tuple[str, float]] = []
    for t in planner_checks._norm_targets(targets):
        stat, op, want = t["stat"], t["op"], t["value"]
        b, n = base.get(stat), new.get(stat)
        if not isinstance(b, int | float) or not isinstance(n, int | float):
            continue
        gap = (b - want) if op == "<=" else (want - b)
        if gap <= 0:
            continue  # met at base: a loss is a hard-rule break, not negative progress
        moved = (b - n) if op == "<=" else (n - b)
        out.append((t["label"] or planner_checks.stat_name(stat), max(-1.0, min(1.0, moved / gap))))
    return out


def value(
    base: Measure,
    new: Measure,
    base_stats: Mapping[str, float | None] | None = None,
    new_stats: Mapping[str, float | None] | None = None,
    targets: Sequence[Any] | None = None,
    *,
    support: bool = False,
) -> Breakdown:
    """U of ``new`` relative to ``base`` (see the module docstring)."""
    d_ehp = _rel(base.ehp, new.ehp)
    d_hit = _rel(base.hit, new.hit)
    if base.dps is None:
        d_dps = None  # nothing to compare: no damage at base scores 0
    elif new.dps is None:
        d_dps = -1.0  # damage lost (a hard break for the finder; here the full loss)
    else:
        d_dps = _rel(base.dps, new.dps)
    progress = (
        target_progress(base_stats, new_stats, targets)
        if base_stats is not None and new_stats is not None and targets
        else []
    )
    total = sum(p for _label, p in progress)
    d_curse = d_area = 0.0
    if support and base_stats is not None and new_stats is not None:
        d_curse, d_area = (
            _rel(_finite(base_stats.get(key)), _finite(new_stats.get(key)))
            for key in ("CurseMagnitudeMod", "CurseAreaMod")
        )
    u = (
        W_EHP * _ln1p(d_ehp)
        + W_HIT * _ln1p(d_hit)
        + (W_DPS * _ln1p(d_dps) if d_dps is not None else 0.0)
        + W_TARGET * total
        + W_CURSE * _ln1p(d_curse)
        + W_CURSE_AREA * _ln1p(d_area)
    )
    return Breakdown(u, d_ehp, d_hit, d_dps, total, tuple(progress), d_curse, d_area)


def damage_lost(base: Measure, new: Measure) -> bool:
    """The base deals damage (own, or the linked carry's) and the variant deals none."""
    return base.dps is not None and new.dps is None


def side_losses(
    base: Measure,
    new: Measure,
    base_stats: Mapping[str, float | None],
    new_stats: Mapping[str, float | None],
    *,
    carry: bool,
) -> list[str]:
    """Losses the value does not show, as text for the "loses" list: damage below the noise
    floor (it counts as 0 there) and weaker or smaller curses."""

    def loss(before: float | None, after: float | None) -> float:
        if before is None or after is None or before <= 0:
            return 0.0
        return max(0.0, 1.0 - after / before)

    out: list[str] = []
    damage = loss(base.dps, new.dps)
    if SIDE_LOSS_MIN <= damage < NOISE_FLOOR:
        out.append(f"{damage:.1%} of {"the carry's" if carry else 'your'} damage")
    for key, label in (("CurseMagnitudeMod", "curse strength"), ("CurseAreaMod", "curse area")):
        lost = loss(_finite(base_stats.get(key)), _finite(new_stats.get(key)))
        if lost >= SIDE_LOSS_MIN:
            out.append(f"{lost:.1%} {label}")
    return out


def effect_text(
    base: Measure,
    without: Measure,
    base_stats: Mapping[str, float | None],
    without_stats: Mapping[str, float | None],
    damage: str,
) -> str:
    """What a modifier does for the build, from the build measured without it: "+2.6% curse
    strength, +0.4% the carry's damage"; says so when PoB sees no effect at all."""
    pairs = [
        ("EHP", base.ehp, without.ehp),
        (damage, base.dps, without.dps),
        (
            "curse strength",
            *(_finite(x.get("CurseMagnitudeMod")) for x in (base_stats, without_stats)),
        ),
        ("curse area", *(_finite(x.get("CurseAreaMod")) for x in (base_stats, without_stats))),
    ]
    out: list[str] = []
    for name, have, left in pairs:
        if not have or not left:
            continue
        change = have / left - 1.0
        if abs(change) >= SIDE_LOSS_MIN:
            out.append(f"{change:+.1%} {name}")
    flat = [
        (planner_checks.stat_name(key), key)
        for key in (*_CAPPED, "ChaosResist", "Str", "Dex", "Int", "Spirit")
    ]
    for name, key in flat:
        have, left = _finite(base_stats.get(key)), _finite(without_stats.get(key))
        if have is not None and left is not None and abs(have - left) >= 0.5:
            out.append(f"{have - left:+g} {name}")
    return ", ".join(out) if out else "PoB measures no effect"


def _target_met(target: Mapping[str, Any], have: float) -> bool:
    if target["op"] == ">=":
        return have >= target["value"] - 1e-9
    return have <= target["value"] + 1e-9


def breaks(
    base: Mapping[str, float | None],
    new: Mapping[str, float | None],
    targets: Sequence[Any] | None = None,
) -> list[str]:
    """Hard rules (the "breaks" of the planner's checks); a non-empty list drops the variant.

    An attribute or spirit requirement that passes at base fails; a resistance cap met at
    base is no longer met (a res with a target is judged by its target instead); a met target
    is lost; the Presence radius shrinks ("in your Presence" effects reach less far, which no
    damage or EHP number shows). Curses, also through Blasphemy, scale with area of effect
    instead: see ``side_losses``.
    """
    found: list[str] = []
    base_ehp, new_ehp = _finite(base.get("TotalEHP")), _finite(new.get("TotalEHP"))
    if base_ehp is not None and base_ehp > 0 and (new_ehp is None or new_ehp <= 0):
        found.append(T_EHP)
    for have_key, req_key in _ATTRIBUTES:
        b_have, b_req = base.get(have_key), base.get(req_key)
        n_have, n_req = new.get(have_key), new.get(req_key)
        if None in (b_have, b_req, n_have, n_req):
            continue
        if b_have >= b_req - 1e-9 and n_have < n_req - 1e-9:  # type: ignore[operator]
            found.append(T_REQ.format(name=planner_checks.stat_name(have_key)))
    b_sp, b_res, n_sp, n_res = (
        base.get("Spirit"),
        planner_checks.spirit_needed(base),
        new.get("Spirit"),
        planner_checks.spirit_needed(new),
    )
    if None not in (b_sp, b_res, n_sp, n_res):
        if b_res <= b_sp + 1e-9 and n_res > n_sp + 1e-9:  # type: ignore[operator]
            found.append(T_SPIRIT)
    b_pres, n_pres = _finite(base.get("PresenceRadius")), _finite(new.get("PresenceRadius"))
    if b_pres is not None and n_pres is not None and n_pres < b_pres - 1e-9:
        found.append(f"{T_PRESENCE} from {b_pres:g} to {n_pres:g}")
    normed = planner_checks._norm_targets(targets)
    targeted = {t["stat"] for t in normed}
    for key in _CAPPED:
        if key in targeted:
            continue
        b_val, n_val = base.get(key), new.get(key)
        b_max, n_max = planner_checks.max_res(base, key), planner_checks.max_res(new, key)
        if None in (b_val, n_val, b_max, n_max):
            continue
        if b_val >= b_max - 1e-9 and n_val < n_max - 1e-9:  # type: ignore[operator]
            found.append(T_CAP.format(name=planner_checks.stat_name(key)))
    for t in normed:
        b_val, n_val = base.get(t["stat"]), new.get(t["stat"])
        if not isinstance(b_val, int | float) or not isinstance(n_val, int | float):
            continue
        if _target_met(t, b_val) and not _target_met(t, n_val):
            found.append(T_TARGET.format(name=planner_checks.stat_name(t["stat"])))
    return found


def fixable(found: Sequence[str]) -> bool:
    """True when every reason of ``found`` is one another change can repair: an attribute
    requirement, Spirit, a resistance cap or a lost target. Presence, "EHP could not be
    calculated" and lost damage never are (spec 2026-12-25 §4.1). Empty is not fixable."""
    if not found:
        return False

    def one(reason: str) -> bool:
        if reason == T_SPIRIT:
            return True
        if any(reason == T_TARGET.format(name=planner_checks.stat_name(k)) for k in _DPS_KEYS):
            return False  # lost damage is never repaired by another change
        for template in (T_REQ, T_CAP, T_TARGET):  # any name: a target can be on any stat
            head, tail = template.split("{name}")
            if reason.startswith(head) and reason.endswith(tail):
                return True
        return False

    return all(one(r) for r in found)


# --- ranking -------------------------------------------------------------------------------


class Rankable(Protocol):
    value_u: float
    cost_div: float | None
    net_cost_div: float | None


def has_price(option: Rankable) -> bool:
    """True when the option's cost is known (an unknown price is never guessed)."""
    return option.cost_div is not None


def effective_cost(option: Rankable) -> float | None:
    """The cost ranking uses: net of resale for a temporary option; None when unknown."""
    if not has_price(option):
        return None
    cost = option.net_cost_div if option.net_cost_div is not None else option.cost_div
    return None if cost is None else max(0.0, cost)


def format_per_div(value: float) -> str:
    """Value per divine for display: 3 significant digits, so small values (an 18-div step,
    0.0017) don't round to 0.00; plain decimals, never scientific notation."""
    if value == 0 or not math.isfinite(value):
        return "0"
    digits = max(0, 2 - math.floor(math.log10(abs(value))))
    return f"{value:.{digits}f}"


def value_per_div_known(option: Rankable) -> float | None:
    """U per divine; None for an option without a price (shown as "price unknown")."""
    cost = effective_cost(option)
    return None if cost is None else option.value_u / max(cost, COST_FLOOR_DIV)


def value_per_div(option: Rankable) -> float:
    """``value_per_div_known`` as a float: 0.0 when the price is unknown. Use
    ``value_per_div_known`` / ``has_price`` to tell "worthless" from "no price"."""
    known = value_per_div_known(option)
    return 0.0 if known is None else known


def rank_best_value[R: Rankable](options: Sequence[R]) -> list[R]:
    """ "Best value": options with U >= MIN_VALUE. Priced ones first (free by U, then by U per
    div), then the ones without a price by U (no value per div is shown for them)."""
    worth = [o for o in options if o.value_u >= MIN_VALUE]
    priced = [o for o in worth if has_price(o)]
    free = sorted((o for o in priced if (effective_cost(o) or 0.0) <= 0), key=lambda o: -o.value_u)
    paid = sorted(
        (o for o in priced if (effective_cost(o) or 0.0) > 0), key=lambda o: -value_per_div(o)
    )
    unknown = sorted((o for o in worth if not has_price(o)), key=lambda o: -o.value_u)
    return [*free, *paid, *unknown]


def rank_biggest[R: Rankable](options: Sequence[R], budget_div: float | None = None) -> list[R]:
    """ "Biggest upgrades": price within the budget, sorted by U. Without a budget every option
    counts; with one, options without a price are left out (they cannot be shown to fit)."""
    pool = [
        o
        for o in options
        if o.value_u >= MIN_VALUE
        and (budget_div is None or (o.cost_div is not None and o.cost_div <= budget_div))
    ]
    return sorted(pool, key=lambda o: -o.value_u)


# --- gaps (failing checks) -----------------------------------------------------------------


def base_gaps(
    stats: Mapping[str, float | None], targets: Sequence[Any] | None = None
) -> list[dict[str, Any]]:
    """The failing checks of a build as gaps: [{key, label, kind, stat, deficit}].

    Keys: ``res:<Stat>`` (under cap), ``attr:<Stat>`` (requirement missing), ``spirit``,
    ``target:<Stat>`` (unmet target). Overcaps are not gaps.
    """
    gaps: list[dict[str, Any]] = []
    for check in planner_checks.res_checks(stats, targets):
        if check["status"] == "missing":
            gaps.append(
                {
                    "key": f"res:{check['stat']}",
                    "label": check["message"],
                    "kind": "res",
                    "stat": check["stat"],
                    "deficit": check.get("deficit"),
                }
            )
    for check in planner_checks.attribute_checks(stats):
        if check["status"] == "missing":
            gaps.append(
                {
                    "key": f"attr:{check['stat']}",
                    "label": check["message"],
                    "kind": "attr",
                    "stat": check["stat"],
                    "deficit": check.get("deficit"),
                }
            )
    for check in planner_checks.spirit_check(stats):
        if check["status"] == "missing":
            gaps.append(
                {
                    "key": "spirit",
                    "label": check["message"],
                    "kind": "spirit",
                    "stat": "Spirit",
                    "deficit": check.get("deficit"),
                }
            )
    for check in planner_checks.target_checks(stats, targets):
        if check["status"] == "missing":
            gaps.append(
                {
                    "key": f"target:{check['stat']}",
                    "label": check["message"],
                    "kind": "target",
                    "stat": check["stat"],
                    "deficit": abs(check["distance"])
                    if check.get("distance") is not None
                    else None,
                }
            )
    return gaps


def gap_changes(
    base: Mapping[str, float | None],
    new: Mapping[str, float | None],
    targets: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    """For every gap of ``base`` that ``new`` improves: {key, label, kind, before, after, closed,
    fraction}; ``fraction`` is the share of the gap closed (1.0 when closed)."""
    after_keys = {g["key"]: g for g in base_gaps(new, targets)}
    out: list[dict[str, Any]] = []
    for gap in base_gaps(base, targets):
        key, stat = gap["key"], gap["stat"]
        still = after_keys.get(key)
        before_def = gap.get("deficit")
        after_def = 0.0 if still is None else still.get("deficit")
        if still is None:
            improved = True
        elif before_def is not None and after_def is not None:
            improved = after_def < before_def - 0.5
        else:
            improved = False
        if not improved:
            continue
        if still is None:
            fraction = 1.0
        elif before_def and after_def is not None:
            fraction = max(0.0, min(1.0, 1.0 - after_def / before_def))
        else:
            fraction = 0.0
        out.append(
            {
                "key": key,
                "label": planner_checks.stat_name(stat) if stat != "Spirit" else "Spirit",
                "kind": gap["kind"],
                "before": before_def,
                "after": after_def,
                "closed": still is None,
                "fraction": round(fraction, 4),  # share of the gap this variant closes
            }
        )
    return out
