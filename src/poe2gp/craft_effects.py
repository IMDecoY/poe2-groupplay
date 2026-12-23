"""Rule lookup for the planner: data currency name -> :class:`~poe2gp.craft_rules.Rule`,
side omens found by their params, effective (combined) rules and their trust labels.

WHY: the planner (``craft_plan``) and the method comparison (``craft_methods``) must read
omen and currency effects from the rules registry instead of hard-coded name tables
(spec K-2 / K-6). A rule whose game text in the loaded data differs from the text it was
written for is shown as UNVERIFIED rather than applied silently (``check_rules``).

Pure module; the only input besides the registry is the :class:`CraftData` passed in.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from types import MappingProxyType

from poe2gp.craft_data import CraftData
from poe2gp.craft_rules import (
    CHANGED,
    RULE_BY_NAME,
    RULES,
    UNVERIFIED,
    Rule,
    check_rules,
    combine,
    normalize_text,
)

logger = logging.getLogger(__name__)

# worst-first order of the labels, for "which label does this step carry"
LABEL_RANK = {"GAME": 0, "CONFIRMED": 1, "LIKELY": 2, "UNVERIFIED": 3, "CONFLICT": 4}
# labels a method may carry and still be recommended without a badge (spec K-4)
CLEAN_LABELS = frozenset({"GAME", "CONFIRMED", "LIKELY"})

_PATTERNS: list[tuple[re.Pattern[str], Rule]] = [
    (re.compile(rule.data_pattern), rule) for rule in RULES if rule.data_pattern
]
_STATUS_CACHE: dict[int, tuple[CraftData, dict[str, str]]] = {}


def rule_for_currency(name: str) -> Rule | None:
    """The rule behind a data currency/omen/bone name: exact name first, then the rule
    families that share one rule by name pattern (essences, alloys)."""
    rule = RULE_BY_NAME.get(name)
    if rule is not None:
        return rule
    for pattern, rule in _PATTERNS:
        if pattern.match(name):
            return rule
    return None


def find_omen(currency: str, **params: object) -> Rule | None:
    """The omen rule that modifies ``currency`` and carries every given param value, e.g.
    ``find_omen("Exalted Orb", side="prefix")``; ``None`` when the registry has none."""
    base = rule_for_currency(currency)
    name = base.name if base is not None else currency
    for rule in RULES:
        if not rule.modifies or name not in rule.modifies:
            continue
        if all(rule.params.get(k) == v for k, v in params.items()):
            return rule
    return None


def side_omen(currency: str, side: str) -> Rule | None:
    """The omen that keeps ``currency`` on one side: a ``side`` (add/remove/desecrate) or
    ``remove_side`` (Erasure, Crystallisation) param equal to ``side``."""
    return find_omen(currency, side=side) or find_omen(currency, remove_side=side)


def rule_statuses(data: CraftData) -> dict[str, str]:
    """Rule name -> check_rules status for ``data`` (memoised per loaded data object)."""
    hit = _STATUS_CACHE.get(id(data))
    if hit is not None and hit[0] is data:
        return hit[1]
    status = {s.name: s.status for s in check_rules(data)}
    if len(_STATUS_CACHE) > 8:
        _STATUS_CACHE.clear()
    _STATUS_CACHE[id(data)] = (data, status)
    return status


def rule_label(data: CraftData, rule: Rule) -> str:
    """Confidence label of ``rule`` against ``data``: UNVERIFIED when the data's
    description of it no longer matches the text it was written for."""
    constituents = rule.name.split("+")
    status = rule_statuses(data)
    if any(status.get(n) == CHANGED for n in constituents):
        return UNVERIFIED
    return rule.label


def game_text(data: CraftData, name: str) -> str:
    """The description the loaded data holds for ``name`` (markup stripped); falls back
    to the rule's own ``game_text`` when the data has none."""
    desc = data.currency_description(name)
    if desc is not None:
        return normalize_text(desc)
    rule = rule_for_currency(name)
    return normalize_text(rule.game_text) if rule is not None else ""


def worst_label(labels: list[str] | tuple[str, ...]) -> str:
    """The least trustworthy label of a set (GAME when empty)."""
    return max(labels, key=lambda lab: LABEL_RANK[lab]) if labels else "GAME"


def effective_rule(
    currency: Rule, omens: tuple[Rule, ...] = (), *, guaranteed: str | None = None
) -> Rule:
    """The rule that applies when ``omens`` are active: :func:`combine`, plus the per-class
    ``guaranteed`` mod (a mod id) for essence rules."""
    rule = combine(currency, *omens) if omens else currency
    if guaranteed is None:
        return rule
    return replace(rule, params=MappingProxyType({**rule.params, "guaranteed": guaranteed}))
