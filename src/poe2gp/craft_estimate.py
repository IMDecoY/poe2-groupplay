"""Craft step estimates with equal tier odds (spec 4.2).

Pure functions, no DB, no network. For a random add (exalt, regal, augment, desecration)
the chance that one try lands a wanted modifier is::

    p = tiers of still-missing target families that are allowed at this ilvl and meet the
        target's minimum tier / all tiers allowed at this ilvl over all families that can
        roll on the reachable side(s)

Every tier counts once ("equal mod odds"); real spawn weights are not used. The caller
decides which sides are reachable (an omen restricts the add to one side) and passes the
families already filtered for blocked groups. Estimates are labelled "estimate, equal mod
odds" in the UI.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from poe2gp.craft_data import ModFamily


class _TargetLike(Protocol):
    family_type: str
    side: str
    min_tier: int | None


class _ActionLike(Protocol):
    cost_est_div: float | None


@dataclass(frozen=True)
class Estimate:
    tries: int | None  # None = can't be modelled
    note: str = ""  # reason when unknown, short basis when known


# Random action kinds that add one modifier on a known side (handled by add_estimate).
ADD_KINDS = frozenset({"exalt", "regal", "augment", "desecrate"})

_UNKNOWN_REASONS = {
    "start": "starts a new item; the first modifiers are not modelled",
    "start_essence": "starts a new item; the first modifier is not modelled",
    "chaos": "chaos removes a random modifier; not modelled",
    "whittle": "removal of the lowest-level modifier; not modelled",
    "divine": "value reroll; not modelled",
}


def _wanted_tiers(fams: Sequence[ModFamily], missing: Iterable[_TargetLike]) -> int:
    by_type = {f.type: f for f in fams}
    n = 0
    for t in missing:
        fam = by_type.get(t.family_type)
        if fam is None:
            continue
        n += sum(
            1 for x in fam.tiers if x.available and (t.min_tier is None or x.tier <= t.min_tier)
        )
    return n


def add_probability(
    families: Mapping[str, Sequence[ModFamily]],
    missing: Sequence[_TargetLike],
    sides: Sequence[str],
) -> float:
    """p for one random add on ``sides`` (equal tier odds). 0.0 when nothing can roll."""
    good = total = 0
    for side in sides:
        fams = families.get(side, ())
        total += sum(1 for f in fams for x in f.tiers if x.available)
        good += _wanted_tiers(fams, [t for t in missing if t.side == side])
    return good / total if total else 0.0


def tries_from_p(p: float) -> int | None:
    """Expected tries, rounded up; None when p is 0."""
    if p <= 0:
        return None
    return max(1, math.ceil(1 / p - 1e-9))


def add_estimate(
    families: Mapping[str, Sequence[ModFamily]],
    missing: Sequence[_TargetLike],
    sides: Sequence[str],
    *,
    options: int = 1,
) -> Estimate:
    """Estimate for a random add. ``options`` = revealed choices (desecration: 3, pick 1)."""
    p = add_probability(families, missing, sides)
    if p <= 0:
        return Estimate(None, "no wanted modifier can roll here")
    if options > 1:
        p = 1 - (1 - p) ** options
    return Estimate(tries_from_p(p), "")


def multi_add_estimate(
    families: Mapping[str, Sequence[ModFamily]],
    targets: Sequence[_TargetLike],
    sides: Sequence[str],
    *,
    options: int = 1,
) -> Estimate:
    """Tries until ALL ``targets`` (on ``sides``) have landed with repeated random adds.

    Sum over j of 1/p_j: after each hit the hit target leaves the numerator and its whole
    family leaves the denominator, so p_j is recomputed. Targets are hit most-likely first
    (most wanted tiers), which makes the result deterministic. Targets that cannot roll
    at all are ignored; with none left the estimate is unknown. Junk landing on a slot is
    not modelled.
    """
    fams = {s: list(families.get(s, ())) for s in sides}
    remaining = [t for t in targets if t.side in fams and _wanted_tiers(fams[t.side], [t]) > 0]
    if not remaining:
        return Estimate(None, "no wanted modifier can roll here")
    total = 0.0
    while remaining:
        p = add_probability(fams, remaining, sides)
        if options > 1:
            p = 1 - (1 - p) ** options
        total += 1 / p
        pick = max(remaining, key=lambda t: _wanted_tiers(fams[t.side], [t]))
        remaining.remove(pick)
        fams[pick.side] = [f for f in fams[pick.side] if f.type != pick.family_type]
    return Estimate(max(1, math.ceil(total - 1e-9)), "")


def estimate_for(kind: str, certainty: str) -> Estimate:
    """Estimate for an action without an add-model: certain -> 1, anything else unknown."""
    if certainty == "certain":
        return Estimate(1, "")
    reason = _UNKNOWN_REASONS.get(kind)
    if reason is None:
        if kind.startswith("remov") or "annul" in kind:
            reason = "removal; not modelled"
        else:
            reason = "odds can't be modelled for this step"
    return Estimate(None, reason)


def plan_total(actions: Iterable[_ActionLike]) -> tuple[float, bool]:
    """(sum of known step estimates in divines, at_least) - at_least is True when any step's
    estimate is unknown, so the real total is higher."""
    total = 0.0
    at_least = False
    for a in actions:
        if a.cost_est_div is None:
            at_least = True
        else:
            total += a.cost_est_div
    return total, at_least
