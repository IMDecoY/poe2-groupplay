"""Conditions in the upgrade advisor (spec 2026-12-23-planner-visuals V-9 / V-10).

PoB switches some Configuration-tab options ON for every build (e.g. "Is a Companion in your
Presence?"), so an item line "while your Companion is in your Presence" is counted whether or
not the player keeps companions around. The advisor therefore evaluates with every such option
that the build's export does not set explicitly forced OFF, unless the plan owner confirmed it,
and tells which options a suggestion needs. This module holds the pure helpers; the finder
(``planner_finder``) does the evaluations. Facts: docs/research-2026-12-23-tags-conditions.md.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .pob_engine import xmlswap
from .pob_engine.types import EngineError, EngineInputError, Swap

log = logging.getLogger(__name__)

# the value U of a condition-on and a condition-off result closer than this: the option does
# not matter for the suggestion (e.g. PoB computes the condition itself) and is not listed
MIN_NEED_DIFF = 1e-4
MAX_NEEDS = 3  # conditions evaluated per suggestion
# the stats compared to tell whether forcing an option off changes the base build
_REL_TOL = 1e-9

# plain words for the options that matter most; others fall back to PoB's label
CONDITION_TEXT: dict[str, str] = {
    "companionInPresence": "a Companion in your Presence",
    "targetBrandedEnemy": "your skill targeting the Branded enemy",
    "inDemonForm": "being in Demon Form",
    "conditionChampionIntimidate": "the enemy being Intimidated by a Champion",
    "ConcPathBypassCD": "Consecrated Path ignoring its cooldown",
    "FlickerStrikeBypassCD": "Flicker Strike ignoring its cooldown",
    "VigilantStrikeBypassCD": "Vigilant Strike ignoring its cooldown",
    "raiseSpectreEnableBuffs": "your Spectre's buffs",
    "raiseSpectreEnableCurses": "your Spectre's curses",
    "summonCompanionEnableBuffs": "your Companion's buffs",
    "summonCompanionEnableCurses": "your Companion's curses",
    "summonElementalRelicEnableAngerAura": "your Elemental Relic's Anger aura",
    "summonElementalRelicEnableHatredAura": "your Elemental Relic's Hatred aura",
    "summonElementalRelicEnableWrathAura": "your Elemental Relic's Wrath aura",
}
# what a lost source is called ("Werewolf Pack (Companion)")
SOURCE_KIND: dict[str, str] = {"companionInPresence": "Companion"}


@dataclass
class ConfigPlan:
    """The config every evaluation of a run uses.

    ``overrides``: {var: bool} given to the engine (forced-off options, confirmed ones on).
    ``defaults``: state of EVERY check option without overrides (the export's explicit value,
    else PoB's default), so an option the player ticked in PoB counts as on.
    ``labels``: var -> PoB label. ``forced``: the vars forced off. ``confirmed``: the plan
    owner's options that apply. ``pob_set``: options the export itself turns ON (the player's own
    assumption, treated like a confirmed one). ``sources``: var -> [{skill, item?, slot?}]
    granting the condition. ``calls``: engine calls spent building the plan.
    """

    overrides: dict[str, bool] = field(default_factory=dict)
    defaults: dict[str, bool] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    forced: list[str] = field(default_factory=list)
    confirmed: list[str] = field(default_factory=list)
    pob_set: list[str] = field(default_factory=list)
    calls: int = 0
    sources: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    base_lines: dict[str, set[tuple[str, float | None]]] | None = None  # None = unknown

    def state(self, var: str) -> bool:
        """Is the option ON in the run's evaluations?"""
        return self.overrides.get(var, self.defaults.get(var, False))

    def origin(self, var: str) -> str:
        """Who switched the option on: "plan" (confirmed by the plan owner), "pob" (set in the
        export), or "" (nobody: it is only assumed or off)."""
        if var in self.confirmed:
            return "plan"
        return "pob" if var in self.pob_set else ""


def build_config(engine: Any, xml: str, confirmed_vars: Sequence[str]) -> ConfigPlan:
    """What to force for this build. An engine without the condition API (a test fake, an old
    child) yields an empty plan: evaluations then run with PoB's own defaults."""
    plan = ConfigPlan()
    listing = getattr(engine, "default_on_config", None)
    if listing is None:
        return plan
    try:
        rows = listing(xml)
        catalog = {o["var"]: o for o in engine.config_options()}
    except (EngineError, EngineInputError, AttributeError):
        log.warning("advisor: could not list PoB config options", exc_info=True)
        return plan
    plan.calls += 2
    plan.labels = {var: str(o.get("label") or var) for var, o in catalog.items()}
    confirmed = [v for v in confirmed_vars if catalog.get(v, {}).get("type") == "check"]
    plan.confirmed = list(dict.fromkeys(confirmed))
    # state of every check option as PoB loads the export: the explicit value, else the default
    explicit = {k: v for k, v in xmlswap.config_inputs(xml).items() if isinstance(v, bool)}
    for var, opt in catalog.items():
        if opt.get("type") == "check":
            plan.defaults[var] = explicit.get(var, bool(opt.get("default")))
    for row in rows:
        var = str(row["var"])
        plan.defaults[var] = bool(row.get("value", True))
        if not row.get("explicit") and var not in plan.confirmed:
            plan.overrides[var] = False
            plan.forced.append(var)
    for var in plan.confirmed:
        plan.overrides[var] = True
    plan.pob_set = [
        v for v, on in explicit.items() if on and v in catalog and v not in plan.confirmed
    ]
    plan.base_lines = _load_lines(engine, xml)
    plan.sources = _load_sources(engine, xml)
    plan.calls += 2
    return plan


def _load_lines(engine: Any, xml: str) -> dict[str, set[tuple[str, float | None]]] | None:
    fetch = getattr(engine, "conditional_lines", None)
    if fetch is None:
        return None
    try:
        return {slot: line_keys(rows) for slot, rows in fetch(xml).items()}
    except (EngineError, EngineInputError):
        log.warning("advisor: could not list conditional lines", exc_info=True)
        return None


def _load_sources(engine: Any, xml: str) -> dict[str, list[dict[str, str]]]:
    fetch = getattr(engine, "condition_sources", None)
    if fetch is None:
        return {}
    try:
        return {str(k): list(v) for k, v in fetch(xml).items()}
    except (EngineError, EngineInputError):
        log.warning("advisor: could not list condition sources", exc_info=True)
        return {}


def line_keys(rows: Sequence[Mapping[str, Any]]) -> set[tuple[str, float | None]]:
    """Identity of conditional lines: the text and its roll (a changed roll is a changed line)."""
    return {(str(r.get("line", "")), r.get("range")) for r in rows}


def new_condition_vars(
    rows: Sequence[Mapping[str, Any]],
    base_lines: Mapping[str, set[tuple[str, float | None]]] | None,
) -> list[str]:
    """Config options the NEW conditional lines of a variant depend on.

    ``rows`` are ``EvalResult.conditions``; lines the item already has at base are not new.
    "While not X" and any-of conditions do not name one option that switches the line on.
    """
    if base_lines is None:
        return []
    out: list[str] = []
    for row in rows:
        key = (str(row.get("line", "")), row.get("range"))
        if key in base_lines.get(str(row.get("slot", "")), ()):
            continue
        for cond in row.get("conditions") or ():
            var = cond.get("config_var")
            if var and not cond.get("neg") and not cond.get("any") and var not in out:
                out.append(str(var))
    return out


def plain_text(var: str, labels: Mapping[str, str]) -> str:
    """The condition in plain words ("a Companion in your Presence")."""
    if var in CONDITION_TEXT:
        return CONDITION_TEXT[var]
    label = re.sub(r"\s+", " ", labels.get(var, var)).strip().rstrip("?:").strip()
    return label or var


def source_text(var: str, sources: Mapping[str, Sequence[Mapping[str, str]]]) -> str:
    """What grants the condition in this build ("Werewolf Pack (from Alpha's Howl)"), or ''."""
    parts: list[str] = []
    for row in sources.get(var, ()):
        skill = row.get("skill", "")
        item = (row.get("item") or "").split(",")[0].strip()
        if skill:
            parts.append(f"{skill} (from {item})" if item else skill)
    return ", ".join(dict.fromkeys(parts))


def lost_sources(
    swaps: Sequence[Swap], sources: Mapping[str, Sequence[Mapping[str, str]]]
) -> list[str]:
    """Skills a variant stops granting: the swapped slot held the granting item and the new
    item text has no "Grants Skill" line for it ("Werewolf Pack (Companion)")."""
    by_slot = {s.slot: s.item_text for s in swaps}
    lost: list[str] = []
    for var, rows in sources.items():
        kind = SOURCE_KIND.get(var, "")
        for row in rows:
            slot, skill = row.get("slot"), row.get("skill")
            if not slot or not skill or slot not in by_slot or not row.get("item"):
                continue  # only an item can be swapped away
            if re.search(r"grants skill:[^\n]*" + re.escape(skill), by_slot[slot], re.I):
                continue
            text = f"{skill} ({kind})" if kind else skill
            if text not in lost:
                lost.append(text)
    return lost


def with_config(xml: str, overrides: Mapping[str, bool]) -> str:
    """The build XML with the run's config options written in, for engine calls that take no
    ``config_overrides`` (trade weights): PoB reads them like saved settings."""
    return xmlswap.prepare(xml, config_overrides=overrides)[0] if overrides else xml


def need_source(source: str, origin: str) -> str:
    """``source`` of a need, with a note when the player set the option in PoB."""
    if origin != "pob":
        return source
    return f"{source}; set in your PoB" if source else "set in your PoB"


def stats_differ(a: Mapping[str, float | None], b: Mapping[str, float | None]) -> bool:
    """Do two engine results differ in any stat (beyond float noise)?"""
    for key in a.keys() | b.keys():
        x, y = a.get(key), b.get(key)
        if x is None or y is None:
            if x is not y:
                return True
            continue
        if abs(x - y) > _REL_TOL * max(1.0, abs(x), abs(y)):
            return True
    return False
