"""Lever "goal": ideas taken from the plan's goal build, each measured on the CURRENT build
(spec 2026-12-25-goal-route-advisor §4.2).

Five parts, in this order: attribute nodes, gems, passive tree, items, charms. The goal
snapshot is only a source of ideas: nothing here scores the goal's own build, every variant is
an edit of the current one and goes through ``Runner.score`` like any other lever.

Rules that hold for every part:

- ``BudgetReached`` and ``EngineUnavailable`` always pass through; one variant PoB refuses
  (or an item it cannot read) never ends the lever.
- Everything in a goal build (item and gem names, mod lines) is third-party text: it is
  cleaned of control characters and angle brackets before it lands in a title or a reason,
  and never evaluated or put into markup here.
- Removing a gem or swapping a charm changes what PoB does not score (auras, curses, flask
  charges), so those are "You decide" options (``runner.decide``), never ranked ones.
- The goal's exact item is only a PROBE (the user cannot buy exactly that item): it is
  scored, then removed from ``runner.near``; only real trade listings become options.
- Trade is instant buyout only: ``TradeClient.search`` forces status "securable"
  (trade_api.py), so no query built here carries a status.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeGuard

from . import planner_costs as costs
from . import planner_market
from . import planner_value as pv
from .planner_options import Near, Option, Variant
from .pob_engine import variants as pv_variants
from .pob_engine import xmledit
from .pob_engine.types import (
    EngineError,
    EngineInputError,
    EngineUnavailable,
    EquippedItem,
    Swap,
)
from .trade_api import (
    TradeBudgetExceeded,
    TradeError,
    TradeQueryRejected,
    TradeRateLimited,
)

if TYPE_CHECKING:
    from .planner_finder import Runner

log = logging.getLogger(__name__)

MAX_GEM_EVALS = 40  # gem variants scored per run
MAX_TREE_EVALS = 30  # tree variants scored per run
MAX_TREE_NODES = 60  # more nodes on either side: "differ too much" (spec B3)
TREE_KEEP = 5  # tree options collected
DECIDE_PER_GEM = 2  # replacements per goal gem offered under "You decide"
SEARCH_CAP = 8  # trade searches of this lever; the finder grants the same (GOAL_SEARCHES)
ITEM_LISTINGS = 10  # listings fetched per goal item
MOD_SHARE = 0.7  # a similar rare keeps this share of each goal mod's value ...
COUNT_SHARE = 0.6  # ... and has at least this share of the mods
MAX_TEXT = 80  # characters of a third-party name kept in titles and keys

_SLOT_NAME = "Skill gems"
_TREE_SLOT = "Passive tree"
_FIXED_SOURCES = ("Item:", "Tree:")  # groups whose active skill comes with the item / node
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f<>]")
_TAG_RE = re.compile(r"\{[^{}]*\}")
_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")
_RANGE_RE = re.compile(r"\(-?\d+(?:\.\d+)?-(-?\d+(?:\.\d+)?)\)")
_MOD_GROUPS = ("explicit", "fractured", "crafted", "desecrated")  # tried in this order
_WORSE = "worse on your current build"
_TOO_LITTLE = "helps too little on your current build"
_NOT_MEASURED = "PoB could not measure it"
_NO_TRADE = "trade not available"


def _clean(text: object, limit: int = MAX_TEXT) -> str:
    """Third-party text made safe for a title or reason: no control characters, no angle
    brackets (so it can never read as markup), bounded length."""
    return _CONTROL_RE.sub(" ", str(text)).strip()[:limit]


def _missing(runner: Runner, kind: str, title: str, reason: str) -> None:
    """Tell the route about a goal part the advisor could not turn into an option."""
    entry = {"kind": kind, "title": _clean(title, 120), "reason": _clean(reason, 300)}
    if entry not in runner.goal_missing:
        runner.goal_missing.append(entry)


def _end_if_too_many_errors(runner: Runner) -> None:
    """Re-raise the exception being handled once the runner has had too many engine errors:
    the runner re-raises the one that crossed the limit so that the run ends; swallowing it
    here would keep a run going on a broken engine. Single errors are still skipped."""
    from .planner_finder import ENGINE_ERRORS_MAX

    if runner.engine_errors > ENGINE_ERRORS_MAX:
        raise  # noqa: PLE0704


def _score(runner: Runner, variant: Variant, cost: costs.Cost) -> Option | None:
    """``runner.score`` where one variant PoB cannot handle is just skipped. WHY here and not
    in the runner: the runner re-raises after too many engine errors, which must still stop
    the run; a single refusal must not stop the lever."""
    try:
        return runner.score(variant, cost)
    except EngineUnavailable:
        raise
    except (EngineError, EngineInputError) as exc:
        _end_if_too_many_errors(runner)
        log.warning("goal: variant %s could not be scored: %s", variant.key, exc)
        return None


def _worth(option: Option | None) -> TypeGuard[Option]:
    """An option the lever keeps: it helps (U at least the list threshold, and above 0)."""
    return option is not None and option.value_u > 0 and option.value_u >= pv.MIN_VALUE


class _Allowance:
    """The lever's trade searches: ``SEARCH_CAP`` counted on the client itself, so the
    items and the charms share one allowance whatever each search used."""

    def __init__(self, runner: Runner) -> None:
        trade = runner.env.trade
        self._trade = trade
        self._start = trade.searches if trade is not None else 0
        # set once a trade failure (budget, rate limit, site down) ended the items' searches:
        # the charms must not try the same trade site again
        self.stopped = False

    def left(self) -> int:
        if self._trade is None or self.stopped:
            return 0
        return max(0, SEARCH_CAP - (self._trade.searches - self._start))


def lever_goal(runner: Runner) -> None:
    """Measure the goal's attributes, gems, tree, items and charms on the current build.

    WHY a fixed order and a guard per part: the parts are independent ideas; PoB refusing
    one of them (a goal XML the scanner cannot read, a tree it cannot path) must not take the
    others with it.
    """
    runner.lever = "goal"
    if runner.ctx.goal_xml is None:
        return  # no goal snapshot: nothing to move toward
    allowance = _Allowance(runner)
    _guarded(_attributes, runner)
    _guarded(_gems, runner)
    _guarded(_tree, runner)
    _guarded(_items, runner, allowance)
    _guarded(_charms, runner, allowance)


def _guarded(part: Callable[..., None], *args: Any) -> None:
    try:
        part(*args)
    except EngineUnavailable:
        raise
    except (EngineError, EngineInputError) as exc:
        _end_if_too_many_errors(args[0])
        log.warning("goal: %s skipped: %s", part.__name__, exc)


# --------------------------------------------------------------------------- attributes


def _attributes(runner: Runner) -> None:
    """ONE variant: every attribute node both builds have allocated, set like the goal's.
    WHY one: the nodes only trade str / dex / int for each other (no points move), so they
    are judged together, as the goal's attribute split."""
    ctx = runner.ctx
    now = xmledit.attribute_nodes(ctx.xml)
    goal = xmledit.attribute_nodes(ctx.goal_xml or "")
    changes = {node: goal[node] for node in sorted(now) if node in goal and goal[node] != now[node]}
    if not changes:
        return
    n = len(changes)
    moves = sorted({f"{now[node]} to {target}" for node, target in changes.items()})
    variant = Variant(
        "goal",
        _TREE_SLOT,
        f"Set {n} attribute node{'s' if n != 1 else ''} like the goal",
        "goal:attributes",
        detail="; ".join(moves),
        edits=xmledit.BuildEdits(attributes=changes),
        meta={"attributes": {str(node): target for node, target in changes.items()}},
    )
    option = _score(runner, variant, costs.respec(n))
    if _worth(option):
        runner.collect(option)


# --------------------------------------------------------------------------- gems


def _fixed(group: xmledit.SkillGroup) -> bool:
    """True for a group whose active skill belongs to an item or a passive node."""
    return (group.source or "").startswith(_FIXED_SOURCES)


def _active_names(group: xmledit.SkillGroup) -> set[str]:
    return {g.name for g in group.gems if g.enabled and not g.is_support}


def _match_group(
    goal: xmledit.SkillGroup, current: list[xmledit.SkillGroup]
) -> xmledit.SkillGroup | None:
    """The current group sharing the most active gems with ``goal`` (the first on a tie)."""
    wanted = _active_names(goal)
    best: xmledit.SkillGroup | None = None
    shared = 0
    for group in current:
        n = len(wanted & _active_names(group))
        if n > shared:
            best, shared = group, n
    return best


def _anchor(current: xmledit.SkillGroup, goal: xmledit.SkillGroup) -> str | None:
    """The first active gem both groups share: it finds the group again when gems moved, and
    it is never the gem a variant replaces."""
    wanted = _active_names(goal)
    return next(
        (g.name for g in current.gems if g.enabled and g.name in wanted and not g.is_support), None
    )


def _gem_slots(
    current: xmledit.SkillGroup, goal: xmledit.SkillGroup, gem: xmledit.Gem, anchor: str
) -> list[str | None]:
    """Where ``gem`` could go in ``current``: ``None`` = appended (when the group has fewer
    gems of that kind than the goal's), else the name of a gem it replaces. Gems the goal does
    not have come first; the anchor never; an item's or node's active skill never."""
    if _fixed(current) and not gem.is_support:
        return []
    same = [g for g in current.gems if g.enabled and g.is_support == gem.is_support]
    goal_count = sum(1 for g in goal.gems if g.enabled and g.is_support == gem.is_support)
    goal_names = {g.name for g in goal.gems}
    out: list[str | None] = [None] if len(same) < goal_count else []
    names = list(dict.fromkeys(g.name for g in same if g.name != anchor))
    names.sort(key=lambda name: name in goal_names)  # stable: the goal's own gems last
    return out + names


def _portable(gem: xmledit.Gem) -> tuple[str, str] | None:
    """(gem XML without what only fits the goal's own build, its level) or None."""
    try:
        xml = xmledit.portable_gem_xml(gem)
        level = ET.fromstring(xml).attrib.get("level", "?")
    except (ET.ParseError, EngineInputError):
        return None
    return xml, _clean(level, 6)


def _lost_reason(old: str) -> str:
    return f"{old} is lost; PoB does not score what it does besides damage and defence"


def _gem_variant(
    current: xmledit.SkillGroup, gem: xmledit.Gem, anchor: str, replace: str | None
) -> tuple[Variant, str] | None:
    """The variant that puts ``gem`` into ``current`` (and the cleaned name it replaces).

    A replacement carries its "You decide" reason from the start: ``Runner.score`` keeps no
    near miss for such a variant, and a near miss would feed the ranked combinations."""
    portable = _portable(gem)
    if portable is None:
        return None
    xml, level = portable
    name, old, where = _clean(gem.name), _clean(replace or ""), _clean(anchor)
    title = f"Use {name} instead of {old} in {where}" if replace else f"Add {name} to {where}"
    edit = xmledit.GemEdit(current.index, anchor, replace, xml)
    variant = Variant(
        "goal",
        _SLOT_NAME,
        title,
        f"goal:gem:{current.index}:{old or '+'}:{name}",
        detail=f"a level {level} gem from your goal build",
        edits=xmledit.BuildEdits(gems=(edit,)),
        meta={"goal_gem": name, "replaces": old or None, "anchor": where},
    )
    if replace:
        variant.meta["decide"] = _lost_reason(old)
    else:
        socket = "gem" if not gem.is_support else "support"
        variant.detail += f"; needs a free {socket} socket" + (
            " on that skill" if gem.is_support else ""
        )
    return variant, level


def _decide_replacements(runner: Runner, found: list[tuple[Option, str]]) -> None:
    """The best ``DECIDE_PER_GEM`` replacements of one goal gem go to "You decide". WHY not
    ranked: the removed gem may be an aura, a curse or a utility PoB does not score. ``loses``
    is set HERE, after scoring, because ``Runner.score`` overwrites it (the "decide" reason
    is set before scoring, see ``_gem_variant``)."""
    found.sort(key=lambda pair: -pair[0].value_u)
    for option, old in found[:DECIDE_PER_GEM]:
        if any(o.variant.key == option.variant.key for o in runner.decide):
            continue  # two goal groups matching one current group offer the same swap once
        option.variant.loses.append(old)
        runner.decide.append(option)


def _try_gem(
    runner: Runner, current: xmledit.SkillGroup, gem: xmledit.Gem, anchor: str, replace: str | None
) -> tuple[Option, str] | None:
    built = _gem_variant(current, gem, anchor, replace)
    if built is None:
        return None
    variant, level = built
    option = _score(runner, variant, costs.unknown(f"a level {level} gem; price not known"))
    return (option, _clean(replace or "")) if _worth(option) else None


def _gem_group(
    runner: Runner,
    current: xmledit.SkillGroup,
    goal: xmledit.SkillGroup,
    left: int,
    tried: set[tuple[int, str]],
    used: set[str],
) -> int:
    """Try the goal group's missing gems in ``current``; returns the evaluations still left.

    ``tried`` holds the (current group, gem name) pairs already offered: two goal groups can
    match one current group. ``used`` are the active gems enabled in the build's own groups:
    PoE2 does not allow the same skill gem twice in the main sockets (supports may repeat).
    """
    anchor = _anchor(current, goal)
    if anchor is None:
        return left
    have = {g.name for g in current.gems}  # a gem of this name only changes level: never offered
    for gem in goal.gems:
        if not gem.enabled or gem.name in have or (current.index, gem.name) in tried:
            continue
        if not gem.is_support and gem.name in used:
            continue
        have.add(gem.name)
        tried.add((current.index, gem.name))
        replaced: list[tuple[Option, str]] = []
        for replace in _gem_slots(current, goal, gem, anchor):
            if left <= 0:
                break
            left -= 1
            hit = _try_gem(runner, current, gem, anchor, replace)
            if hit is None:
                continue
            if replace is None:
                runner.collect(hit[0])
            else:
                replaced.append(hit)
        _decide_replacements(runner, replaced)
    return left


def _gems(runner: Runner) -> None:
    ctx = runner.ctx
    live = [g for g in xmledit.skill_groups(ctx.xml) if g.enabled and not g.removed]
    wanted = [g for g in xmledit.skill_groups(ctx.goal_xml or "") if g.enabled and not g.removed]
    left = MAX_GEM_EVALS
    tried: set[tuple[int, str]] = set()
    used: set[str] = set()
    for group in live:
        if not _fixed(group):
            used |= _active_names(group)
    disabled = _disabled_skills(xmledit.skill_groups(ctx.xml))
    for goal in wanted:
        current = _match_group(goal, live)
        if current is None:
            _skill_missing(runner, goal, disabled)
            continue
        left = _gem_group(runner, current, goal, left, tried, used)


def _disabled_skills(groups: list[xmledit.SkillGroup]) -> set[str]:
    """Active gems the build has but switched off (the gem or its whole group)."""
    return {
        g.name
        for group in groups
        if not group.removed
        for g in group.gems
        if not g.is_support and not (group.enabled and g.enabled)
    }


def _skill_missing(runner: Runner, goal: xmledit.SkillGroup, disabled: set[str]) -> None:
    first = next((g.name for g in goal.gems if g.enabled and not g.is_support), None)
    if first is None or _fixed(goal):
        return  # a skill that comes with an item or a node is the item's / tree's business
    if first in disabled:
        reason = "disabled in your build"
    else:
        reason = "not in your build; needs its own gem socket and Spirit check"
    _missing(runner, "gem", f"Skill: {first}", reason)


# --------------------------------------------------------------------------- tree


def _fixed_nodes(info: dict[str, Any]) -> set[int]:
    """Allocated nodes that cost no point or belong to the ascendancy: neither can be moved
    like an ordinary passive point, so they are no part of the comparison."""
    return {int(n["id"]) for n in info.get("allocated", []) if n.get("free") or n.get("ascendancy")}


def _node_names(*infos: dict[str, Any]) -> dict[int, str]:
    names: dict[int, str] = {}
    for info in infos:
        for node in [*info.get("allocated", []), *info.get("candidates", [])]:
            if node.get("name"):
                names.setdefault(int(node["id"]), _clean(node["name"]))
    return names


def _tree_choices(
    goal_only: list[int], current_only: list[int]
) -> list[tuple[list[int], list[int]]]:
    """(allocate, drop) pairs, the most telling first: every goal node together (with nothing
    / all of the current-only nodes dropped), each alone, then single drops. WHY ordered: the
    evaluations are capped, and the whole-goal pair answers the most."""
    whole = [goal_only] if len(goal_only) > 1 else []
    singles = [[n] for n in goal_only]
    drop_all = [current_only] if current_only else []
    drop_each = [[n] for n in current_only] if len(current_only) > 1 else []
    tiers = [
        [(a, d) for a in whole for d in [[], *drop_all]],
        [(a, []) for a in singles],
        [(a, d) for a in singles for d in drop_all],
        [(a, d) for a in whole for d in drop_each],
        [(a, d) for a in singles for d in drop_each],
    ]
    return [pair for tier in tiers for pair in tier]


def _id_key(ids: list[int]) -> str:
    """Node ids for a variant key; a long list is hashed (keys are stored and compared)."""
    if len(ids) <= 4:
        return ",".join(str(i) for i in ids)
    return hashlib.sha1(",".join(str(i) for i in ids).encode()).hexdigest()[:10]


def _names_of(ids: list[int], names: dict[int, str]) -> list[str]:
    return [names.get(i, f"node {i}") for i in ids]


def _short(names: list[str], limit: int = 3) -> str:
    if len(names) <= limit:
        return ", ".join(names)
    return f"{', '.join(names[:limit])} and {len(names) - limit} more"


def _tree_variant(alloc: list[int], drop: list[int], names: dict[int, str]) -> Variant:
    tree: dict[str, list[int]] = {"alloc": list(alloc)}
    title = f"Take {_short(_names_of(alloc, names))} from the goal's tree"
    if drop:
        tree["dealloc"] = list(drop)
        title += f", drop {_short(_names_of(drop, names))}"
    return Variant(
        "goal",
        _TREE_SLOT,
        title,
        f"goal:tree:{_id_key(alloc)}:{_id_key(drop)}",
        detail="passive nodes of your goal build",
        tree=tree,
        meta={"alloc": _names_of(alloc, names), "dealloc": _names_of(drop, names)},
    )


def _tree_cost(variant: Variant, unspent: int) -> costs.Cost | None:
    """The price of what PoB really changed, or None when it used more points than the build
    has unspent (spec: kept only when added - removed <= the really unspent points)."""
    delta = variant.tree_delta
    if not delta:
        return None
    added, removed = len(delta.get("added", [])), len(delta.get("removed", []))
    if added - removed > unspent:
        return None
    variant.meta["points"] = added + removed
    if removed == 0:
        return costs.free_points(added, unspent)
    return costs.respec(added + removed)


def _tidy_tree_near(
    runner: Runner, variant: Variant, unspent: int, before: dict[str, Near]
) -> None:
    """A tree near miss is judged like a tree option: PoB's real path must fit the unspent
    points, else ``runner.near`` goes back to ``before`` (it may have pushed a real near miss
    out of the slot's top 5); a valid one gets the cost of what PoB changed."""
    near = runner.near.get(variant.key)
    if near is None:
        return
    cost = _tree_cost(variant, unspent)
    if cost is None:
        runner.near.clear()
        runner.near.update(before)
    else:
        near.option.cost = cost


def _note_attributes(variant: Variant, goal_attrs: dict[int, str], names: dict[int, str]) -> None:
    """Say which allocated nodes are attribute nodes only the goal has. WHY: PoB allocates them
    with its default attribute; the build edit that sets one needs the node allocated in the
    XML already (``xmledit`` refuses otherwise), so the choice cannot be made here."""
    added = {*(variant.tree or {}).get("alloc", []), *(variant.tree_delta or {}).get("added", [])}
    nodes = sorted(n for n in added if n in goal_attrs)
    if nodes:
        label = _short(_names_of(nodes, names))
        variant.detail += f"; attribute not chosen yet ({label}: PoB picks its default)"


def _tree(runner: Runner) -> None:
    ctx = runner.ctx
    runner.spend(1)
    info = runner.engine.tree_info(ctx.xml, 6)
    goal_info = _goal_tree_info(runner)
    unspent = int(info.get("points_budget", 0)) - int(info.get("points_used", 0))
    now, goal = xmledit.allocated_nodes(ctx.xml), xmledit.allocated_nodes(ctx.goal_xml or "")
    goal_only = sorted(goal - now - _fixed_nodes(goal_info))
    current_only = sorted(now - goal - _fixed_nodes(info))
    if len(goal_only) > MAX_TREE_NODES or len(current_only) > MAX_TREE_NODES:
        _missing(
            runner, "tree", "Passive tree", "the trees differ too much to compare node by node"
        )
        return
    if not goal_only:
        return
    names = _node_names(info, goal_info)
    goal_attrs = xmledit.attribute_nodes(ctx.goal_xml or "")
    kept: list[Option] = []
    for alloc, drop in _tree_choices(goal_only, current_only)[:MAX_TREE_EVALS]:
        variant = _tree_variant(alloc, drop, names)
        before = dict(runner.near)
        option = _score(runner, variant, costs.respec(len(alloc) + len(drop)))
        cost = _tree_cost(variant, unspent) if option is not None else None
        _tidy_tree_near(runner, variant, unspent, before)
        _note_attributes(variant, goal_attrs, names)
        if _worth(option) and cost is not None:
            option.cost = cost
            kept.append(option)
    kept.sort(key=lambda o: -o.value_u)
    for option in kept[:TREE_KEEP]:
        runner.collect(option)


def _goal_tree_info(runner: Runner) -> dict[str, Any]:
    """The goal's tree facts (which allocated nodes are free / ascendancy, node names); {}
    when PoB cannot read them: the comparison then simply has fewer exclusions."""
    runner.spend(1)
    try:
        return runner.engine.tree_info(runner.ctx.goal_xml, 6)
    except EngineUnavailable:
        raise
    except (EngineError, EngineInputError) as exc:
        log.info("goal: no tree facts for the goal build: %s", exc)
        return {}


# --------------------------------------------------------------------------- trade filters


def _line_value(line: pv_variants.RolledLine) -> float | None:
    """The number a modifier line stands for: its rolled value for one "(a-b)" range, the
    plain number of a fixed line; None for lines with several numbers (damage ranges)."""
    if line.ranges:
        shown = pv_variants.displayed_value(line)
        return float(shown) if shown is not None else None
    numbers = _NUMBER_RE.findall(line.text)
    return float(numbers[0]) if len(numbers) == 1 else None


def _filled(line: pv_variants.RolledLine, value: float | None) -> str:
    """The line as the trade site writes it: the range replaced by its rolled value, tags gone."""
    text = _TAG_RE.sub("", line.text).strip()
    if value is None or not line.ranges:
        return text
    return _RANGE_RE.sub(lambda _m: f"{value:g}", text, count=1)


def mod_filters(
    item: EquippedItem, stat_id: Callable[[str, str], str | None]
) -> list[tuple[str, float | None]]:
    """(trade stat id, value) of the item's own modifier lines (explicit, fractured, crafted,
    desecrated; no implicit, rune or enchant lines). A line without a trade id is left out.

    WHY a pure function of the item and the id lookup: the searches built from it are then
    testable without a trade client, and the lookup is the one the finder already has.
    """
    try:
        lines = pv_variants.rolled_lines(item.text)
    except EngineInputError:
        return []  # game text without "Implicits:" has no lines to read
    out: list[tuple[str, float | None]] = []
    for line in lines:
        if line.kind != "explicit":
            continue
        value = _line_value(line)
        text = _filled(line, value)
        sid = next((s for group in _MOD_GROUPS if (s := stat_id(text, group))), None)
        if sid:
            out.append((sid, value))
    return out


def _stat_filter(sid: str, value: float | None) -> dict[str, Any]:
    """One filter at ``MOD_SHARE`` of the goal's value (``max`` for a negative value)."""
    if value is None:
        return {"id": sid}
    scaled = round(MOD_SHARE * value, 6)
    if value < 0:
        return {"id": sid, "value": {"max": math.ceil(scaled)}}
    return {"id": sid, "value": {"min": math.floor(scaled)}}


def similar_query(
    item: EquippedItem, stat_id: Callable[[str, str], str | None]
) -> dict[str, Any] | None:
    """A trade search for rares like ``item``: its mods at 70 % of their value, at least 60 %
    of them present (a count group). None with fewer than two mods the trade site knows.
    WHY a count group: no real copy has all the goal's mods; PoB ranks what the search finds."""
    mods = mod_filters(item, stat_id)
    if len(mods) < 2:
        return None
    filters = [_stat_filter(sid, value) for sid, value in mods]
    need = math.ceil(round(COUNT_SHARE * len(filters), 6))
    group = {"type": "count", "filters": filters, "value": {"min": need}}
    return {"query": {"type": item.base, "stats": [group]}, "sort": {"price": "asc"}}


def _unique_query(item: EquippedItem, stat_id: Callable[[str, str], str | None]) -> dict[str, Any]:
    """A unique by name plus its own explicit lines (its legacies, etc.), cheapest first."""
    inner: dict[str, Any] = {"name": item.name, "type": item.base}
    ids = list(dict.fromkeys(sid for sid, _ in mod_filters(item, stat_id)))
    if ids:
        inner["stats"] = [{"type": "and", "filters": [{"id": sid} for sid in ids]}]
    return {"query": inner, "sort": {"price": "asc"}}


def _with_level(runner: Runner, query: dict[str, Any]) -> dict[str, Any]:
    """The character level as the item's level requirement cap (the shape of
    ``planner_market.build_query``): a listing the character cannot wear is no idea."""
    level = runner.ctx.level
    if level:
        filters = query["query"].setdefault("filters", {})
        req = filters.setdefault("req_filters", {"filters": {}})
        req.setdefault("filters", {})["lvl"] = {"max": level}
    return query


def _without_stats(query: dict[str, Any]) -> dict[str, Any]:
    inner = {k: v for k, v in query["query"].items() if k != "stats"}
    return {**query, "query": inner}


def _item_query(runner: Runner, slot: str, item: EquippedItem) -> dict[str, Any] | None:
    """The search for a goal item; None for items the trade site cannot find by their text."""
    stat_id = runner.env.stat_id
    rarity = item.rarity.upper()
    if rarity == "UNIQUE" and item.name and item.base:
        return _with_level(runner, _unique_query(item, stat_id))
    if rarity != "RARE" or not item.base:
        return None  # magic / normal: the base name is no trade type
    query = similar_query(item, stat_id)
    if query is None:
        return None
    worn = runner.ctx.items[slot]
    safety = planner_market.res_requirements(runner.ctx, slot, worn.name, stat_id)
    if safety:
        query["query"]["stats"].append({"type": "and", "filters": safety})
    return _with_level(runner, query)


# --------------------------------------------------------------------------- items


@dataclass
class _Candidate:
    """A goal item that helps the current build (or nearly does), by its probe's U."""

    slot: str
    item: EquippedItem
    value_u: float


def _item_pairs(runner: Runner) -> list[tuple[str, EquippedItem]]:
    """Goal items worth probing: gear and jewels both builds have, not identical, not a unique
    the build wears already. A goal jewel whose socket the current tree lacks is reported."""
    ctx = runner.ctx
    worn_uniques = {i.name for i in ctx.items.values() if i.rarity.upper() == "UNIQUE"}
    allocated = xmledit.allocated_nodes(ctx.xml)
    out: list[tuple[str, EquippedItem]] = []
    for slot in planner_market.market_slots(list(ctx.goal_items)):
        goal = ctx.goal_items[slot]
        worn = ctx.items.get(slot)
        if worn is None:
            node = slot.removeprefix("Jewel ")
            if slot.startswith("Jewel ") and node.isdigit() and int(node) not in allocated:
                reason = "your tree has no jewel socket there"
            else:
                reason = "this slot is empty on your build; not checked"
            _missing(runner, "item", f"{goal.name} ({slot})", reason)
            continue
        if goal.text.strip() == worn.text.strip():
            continue
        if goal.rarity.upper() == "UNIQUE" and goal.name in worn_uniques:
            continue
        out.append((slot, goal))
    return out


def _last_break(runner: Runner, key: str) -> str | None:
    """The break texts of the last drop recorded for ``key``; None when PoB gave no number
    (it refused the variant: nothing was recorded)."""
    for dropped_key, reasons in reversed(runner.dropped):
        if dropped_key == key and reasons:
            return "; ".join(reasons)
    return None


def _probe_reason(runner: Runner, key: str, option: Option | None) -> str:
    """Why a goal item is not worth a search: PoB refused it, it helps too little, or not."""
    if option is None:
        return _last_break(runner, key) or _NOT_MEASURED
    return _TOO_LITTLE if option.value_u > 0 else _WORSE


def _probe(runner: Runner, slot: str, item: EquippedItem) -> _Candidate | None:
    """Score the goal's exact item in ``slot``. It leaves nothing in ``runner.options`` and
    ``runner.near``. The slot's near misses are taken out while it is scored (else five better
    ones would push the probe's own near miss out before it is read) and the whole map is
    put back afterwards, so no real near miss is lost either."""
    key = f"goal:probe:{slot}"
    name = _clean(item.name)
    variant = Variant(
        "goal",
        slot,
        f"{name} in {slot}",
        key,
        swaps=[Swap(slot, item.text, keep_runes=False)],
        meta={"goal_item": name},
    )
    saved = dict(runner.near)
    for other in [k for k, n in saved.items() if n.option.slot == slot]:
        del runner.near[other]
    try:
        option = _score(runner, variant, costs.unknown("the goal's own item; not for sale as is"))
        near = runner.near.get(key)
    finally:
        runner.near.clear()
        runner.near.update(saved)
    if option is not None and option.value_u >= pv.MIN_VALUE:
        return _Candidate(slot, item, option.value_u)
    if option is None and near is not None and near.option.value_u >= pv.MIN_VALUE:
        return _Candidate(slot, item, near.option.value_u)
    _missing(runner, "item", f"{name} ({slot})", _probe_reason(runner, key, option))
    return None


def _trade_note(runner: Runner, exc: TradeError) -> bool:
    """Note a trade failure like ``planner_market.sweep``; True when the trade part must stop
    (everything but one refused query)."""
    if isinstance(exc, TradeQueryRejected):
        log.warning("goal: search refused: %s", exc)
        runner.note(planner_market.NOTE_TRADE_REJECTED)
        return False
    if isinstance(exc, TradeBudgetExceeded):
        runner.note(planner_market.NOTE_TRADE_BUDGET)
    elif isinstance(exc, TradeRateLimited):
        runner.note(planner_market.NOTE_TRADE_LIMIT)
    else:
        log.warning("goal: trade stopped: %s", exc)
        runner.note(planner_market.NOTE_TRADE_DOWN)
    return True


def _tag(runner: Runner, variant: Variant, goal_name: str, worn: EquippedItem) -> None:
    """Mark a listing variant as coming from the goal's item. Replacing a worn unique says so
    when the goal does without it (it may wear the same unique in another slot)."""
    variant.meta["goal_item"] = goal_name
    if (
        worn.rarity.upper() == "UNIQUE"
        and worn.name
        and all(i.name != worn.name for i in runner.ctx.goal_items.values())
        and "goal build does not use" not in variant.detail
    ):
        variant.detail += f" (your goal build does not use {_clean(worn.name)})"


def _search(
    runner: Runner, allowance: _Allowance, query: dict[str, Any], *, unique: bool
) -> tuple[Any, dict[str, Any]]:
    """Search; a UNIQUE that finds nothing is searched once more by name alone. WHY not a
    rare: without its stats a rare search is just its base type, which lists random rares."""
    trade = runner.trade_client()
    found = trade.search(runner.env.league_name, query)
    if unique and found.total == 0 and "stats" in query["query"] and allowance.left() > 0:
        query = _without_stats(query)
        found = trade.search(runner.env.league_name, query)
    return found, query


def _measure_listings(
    runner: Runner, cand: _Candidate, listings: list[dict[str, Any]], name: str
) -> list[Option]:
    try:
        return planner_market.evaluate_listings(
            runner, cand.slot, listings, note=f"like the goal's {name}", lever="goal"
        )
    except EngineUnavailable:
        raise
    except (EngineError, EngineInputError) as exc:
        _end_if_too_many_errors(runner)
        log.warning("goal: listings for %s could not be measured: %s", name, exc)
        return []


def _offer_listings(
    runner: Runner, cand: _Candidate, found: Any, query: dict[str, Any]
) -> str | None:
    """Fetch and score the listings; collect what helps. Returns why nothing was offered."""
    name, slot = _clean(cand.item.name), cand.slot
    listings = planner_market.fetch_listings(runner, found, ITEM_LISTINGS)
    if not listings:
        return "no listing found"
    before = set(runner.near)
    options = _measure_listings(runner, cand, listings, name)
    worn = runner.ctx.items[slot]
    fresh = [n for k, n in runner.near.items() if k not in before and n.option.slot == slot]
    for option in [*options, *(n.option for n in fresh)]:
        _tag(runner, option.variant, name, worn)
    picks = planner_market._pick(options)
    if not picks and not fresh:
        return "no listing helps your current build"
    url = planner_market.search_page_url(runner.env.league_name, found.id, query)
    for option in picks:
        _with_url(option, url)
        runner.collect(option)
    for near in fresh:  # only the near misses THIS search produced, not other levers'
        _with_url(near.option, url)
    return None


def _with_url(option: Option, url: str) -> None:
    if option.cost.trade_url is None:
        c = option.cost
        option.cost = costs.Cost(c.div, c.kind, c.note, url)


def _search_item(runner: Runner, allowance: _Allowance, cand: _Candidate) -> str | None:
    """Search trade for one candidate; returns the reason it produced no option, else None."""
    if allowance.left() <= 0:
        return "not searched: the goal searches are used up"
    query = _item_query(runner, cand.slot, cand.item)
    if query is None:
        return "cannot be searched on trade"
    unique = cand.item.rarity.upper() == "UNIQUE"
    found, query = _search(runner, allowance, query, unique=unique)
    if found.total == 0 or not found.result:
        return "no listing found"
    return _offer_listings(runner, cand, found, query)


def _items(runner: Runner, allowance: _Allowance) -> None:
    pairs = _item_pairs(runner)
    cands = [c for slot, item in pairs if (c := _probe(runner, slot, item)) is not None]
    cands.sort(key=lambda c: -c.value_u)
    if runner.env.trade is None:
        if cands:
            runner.note("market skipped: trade not available")
        for cand in cands:
            _missing(runner, "item", f"{cand.item.name} ({cand.slot})", _NO_TRADE)
        return
    stopped = ""
    for cand in cands:
        title = f"{cand.item.name} ({cand.slot})"
        if stopped:
            _missing(runner, "item", title, stopped)
            continue
        try:
            reason = _search_item(runner, allowance, cand)
        except TradeError as exc:
            if _trade_note(runner, exc):
                allowance.stopped = True
                stopped = "not searched: the trade search stopped early"
            reason = stopped or "the trade site refused this search"
        if reason:
            _missing(runner, "item", title, reason)


# --------------------------------------------------------------------------- charms

_CHARM_REASON = "only works while the charm is active; PoB counts it as always active"


def _charm_option(
    runner: Runner, slot: str, item: EquippedItem, worn: EquippedItem
) -> Option | None:
    name = _clean(item.name)
    variant = Variant(
        "goal",
        slot,
        f"{name} in {slot}",
        f"goal:charm:{slot}:{name}",
        detail="a charm from your goal build",
        swaps=[Swap(slot, item.text, keep_runes=False)],
        meta={
            "goal_item": name,
            "item_name": name,
            "replaces": _clean(worn.name),
            "decide": _CHARM_REASON,  # before scoring: a "You decide" variant keeps no near miss
        },
    )
    return _score(runner, variant, costs.unknown("price not searched"))


def _best_charm(
    runner: Runner, item: EquippedItem, slots: list[str]
) -> tuple[Option, EquippedItem] | None:
    """The best current charm slot for the goal's charm (by U), and the charm it replaces."""
    best: tuple[Option, EquippedItem] | None = None
    for slot in slots:
        worn = runner.ctx.items[slot]
        option = _charm_option(runner, slot, item, worn)
        if _worth(option) and (best is None or option.value_u > best[0].value_u):
            best = (option, worn)
    return best


def _charm_price(runner: Runner, allowance: _Allowance, item: EquippedItem, option: Option) -> None:
    """Price a unique charm by the cheapest instant buyout of its name, when a goal search is
    left; any other charm keeps the "price not searched" cost."""
    if item.rarity.upper() != "UNIQUE" or not (item.name and item.base):
        return
    if runner.env.trade is None or allowance.left() <= 0:
        return
    query = _with_level(
        runner, {"query": {"name": item.name, "type": item.base}, "sort": {"price": "asc"}}
    )
    try:
        found = runner.trade_client().search(runner.env.league_name, query)
        listings = planner_market.fetch_listings(runner, found, ITEM_LISTINGS)
    except TradeError as exc:
        if _trade_note(runner, exc):
            allowance.stopped = True
        return
    ctx = runner.ctx
    priced = [
        costs.listing_cost(ctx.conn, ctx.plan.league_id, x.get("listing") or {}) for x in listings
    ]
    cheapest = min(
        (c for c in priced if c is not None and c.div is not None),
        key=lambda c: c.div or 0.0,
        default=None,
    )
    if cheapest is not None:
        url = planner_market.search_page_url(runner.env.league_name, found.id, query)
        option.cost = costs.Cost(cheapest.div, cheapest.kind, cheapest.note, url)


def _charms(runner: Runner, allowance: _Allowance) -> None:
    """Goal charms the build does not wear, scored in each current charm slot; the best slot
    is a "You decide" option (PoB counts a charm as always active, which it is not)."""
    ctx = runner.ctx
    slots = [s for s in ctx.items if s.startswith("Charm")]
    worn_names = {ctx.items[s].name for s in slots}
    for slot, item in ctx.goal_items.items():
        if not slot.startswith("Charm") or not item.name or item.name in worn_names or not slots:
            continue
        worn_names.add(item.name)  # the same charm in two goal slots is offered once
        best = _best_charm(runner, item, slots)
        if best is None:
            continue
        option, worn = best
        option.variant.loses.append(_clean(worn.name))  # after scoring: score() overwrites it
        _charm_price(runner, allowance, item, option)
        runner.decide.append(option)
