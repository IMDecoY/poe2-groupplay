"""Estimate value type and plan totals for craft steps.

The odds themselves come from :mod:`poe2gp.craft_sim` (spec K-3: every eligible tier
equally likely, because GGG ships no mod weights); this module only turns a per-try chance
into "expected tries" and sums the step costs. It used to hold its own family-count
formula; that duplicate was retired with the rules/simulator rebuild (K-6).

Pure functions, no DB, no network. Estimates are labelled "estimate, equal mod odds" in the
UI.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol


class _ActionLike(Protocol):
    cost_est_div: float | None


@dataclass(frozen=True)
class Estimate:
    tries: int | None  # None = can't be modelled
    note: str = ""  # reason when unknown, short basis when known
    p_loss: float | None = None  # removals: chance a use takes away a wanted modifier


_UNKNOWN_REASONS = {
    "start": "starts a new item; the first modifiers are not modelled",
    "start_essence": "starts a new item; the first modifier is not modelled",
    "divine": "value reroll; not modelled",
}


def tries_from_p(p: float) -> int | None:
    """Expected tries, rounded up; None when p is 0."""
    if p <= 0:
        return None
    return max(1, math.ceil(1 / p - 1e-9))


def estimate_for(kind: str, certainty: str) -> Estimate:
    """Fallback for an action the simulator gave no chance for: certain -> 1, else unknown."""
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
