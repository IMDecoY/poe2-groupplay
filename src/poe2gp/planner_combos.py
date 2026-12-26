"""Lever "combo": combinations of changes and the route to the goal (spec
2026-12-25-goal-route-advisor §4.3 - §4.4).

Three jobs, in this order:

1. ``attribute_fix``: a near miss that only misses Strength, Dexterity or Intelligence is
   repaired by switching allocated attribute nodes (item + a few node switches).
2. ``lever_combo``: pairs and triples of a small pool of options, ranked by the SUM of their
   stat changes and then measured in PoB.
3. ``build_route``: greedy order of the options and combinations the run found; a candidate
   with node switches gets the switches the route state needs (the fixer runs again there).

Rules that hold for everything here:

- A combination is the left fold of ``planner_options.merge`` over its parts, one part at a
  time. WHY: ``merge`` is not associative for a node that is taken, dropped and taken again,
  and the route has to give the same tree as ``planner._recalc`` does for the same steps.
- Every number that is stored or shown is ONE PoB evaluation of exactly the folded change.
  The sum of the parts only decides the order of the candidates.
- Nothing from ``runner.decide`` (charms, removed active gems: effects PoB does not score)
  becomes a part, a combination or a step.
- Combinations are scored with ``record_drops=False``: a combination that fails must not
  show up as a near miss or in ``runner.dropped``.
- ``EngineUnavailable`` always passes through; one variant PoB refuses never ends the lever.
  ``BudgetReached`` is caught at the top (``lever_combo`` / ``build_route``): what was
  measured is kept.
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from itertools import combinations
from typing import TYPE_CHECKING, Any, NamedTuple

from . import planner_checks
from . import planner_conditions as conds
from . import planner_costs as costs
from . import planner_value as pv
from .planner_options import Change, Option, Variant, merge, variant_change
from .pob_engine import xmledit, xmlswap
from .pob_engine.types import (
    MAX_SWAPS,
    EngineError,
    EngineInputError,
    EngineUnavailable,
    EvalResult,
    Swap,
)
from .pob_engine.xmledit import MAX_ATTR_NODES, MAX_GEM_EDITS, BuildEdits

if TYPE_CHECKING:
    from .planner_finder import Context, Runner

log = logging.getLogger(__name__)

MAX_PAIRS = 60  # pairs measured per run
MAX_TRIPLES = 60  # triples measured per run
KEEP = 10  # combinations that go to ``runner.collect``
POOL_SINGLES = 8  # best options in the pool
POOL_PER_GAP = 3  # best options per open gap in the pool
POOL_NEAR = 8  # best near misses in the pool (and near misses the fixer works on)
TRIPLE_BASES = 12  # measured pairs that are extended to triples
FIX_EVALS = 4  # tries the fixer may spend on ONE near miss (plus one final measurement)
GAIN_OVER_PARTS = 0.01  # U a combination needs beyond the sum of its parts (or its pair)
POINTS_PER_NODE = 5  # attribute points of a node before the first measurement says otherwise
MAX_ROUTE_STEPS = 8
MAX_ROUTE_EVALS = 80
ROUTE_ROUND = 5  # candidates measured per route round
ROUTE_KEEP_EVALS = 120  # evaluations the combinations leave for the route (with a goal)
ROUTE_KEEP_SECONDS = 150.0  # seconds the combinations leave for the route (with a goal)
MAX_KEY = 120  # longer combination keys are hashed
MAX_NOT_REACHED = 20  # "price unknown" / "over your budget" entries listed
TREE_SLOT = "Passive tree"

MAX_REASONS = 10  # items listed with the reason they are not on the route

TOO_LITTLE = "adds too little on top of the route"
GAP_LOSS = "gains too little for what it takes from {names}"  # a value already too low
GAP_UNIT = 10.0  # the route: this many points of an open gap weigh like a target (W_TARGET)
NO_POINTS = "needs more passive points than you have unspent"
NO_MEASURE = "PoB could not measure it"
LOST_DAMAGE = "damage lost"
NO_BUDGET = "not measured: budget reached"
CONFLICT = "changes nodes an earlier step already switched"
REFIT_STEP_EVALS = FIX_EVALS + 3  # one step made again in the re-measure: 1 + 1 + tries + final
REFIT_RESERVE_MAX = 40  # evaluations the greedy part keeps back for refits (if that fits)

NOTE_COMBO_BUDGET = "partial: combinations stopped by the budget"
NOTE_ROUTE_BUDGET = "partial: the route stopped by the budget"

_ATTRS = (("Str", "ReqStr", "str"), ("Dex", "ReqDex", "dex"), ("Int", "ReqInt", "int"))
_LIMIT_RE = re.compile(r"^\s*Limited to:\s*(\d+)", re.IGNORECASE | re.MULTILINE)
_ROUTE_STATS = (
    "TotalEHP",
    "Life",
    "Mana",
    "EnergyShield",
    "Armour",
    "Evasion",
    "FireResist",
    "ColdResist",
    "LightningResist",
    "ChaosResist",
    "Str",
    "Dex",
    "Int",
    "ReqStr",
    "ReqDex",
    "ReqInt",
    "Spirit",
    "SpiritReserved",
    "SpiritUnreserved",
)
_GOAL_SHARES = ("TotalEHP", "Armour", "EnergyShield")


def _budget_error() -> type[Exception]:
    """``BudgetReached``, imported late: the finder imports this module at load time."""
    from .planner_finder import BudgetReached

    return BudgetReached


class Part(NamedTuple):
    """One change of a combination with its price."""

    variant: Variant
    cost: costs.Cost


def _part_of(option: Option) -> Part:
    return Part(option.variant, option.cost)


# --------------------------------------------------------------------------- measuring


def _end_if_too_many_errors(runner: Runner) -> None:
    """Re-raise the exception being handled once the runner has had ``ENGINE_ERRORS_MAX``
    engine errors: the runner re-raises the one that crossed the limit so that the run ends,
    and a lever that swallows every ``EngineError`` would keep the run going on a broken
    engine. Single errors below the limit are still skipped."""
    from .planner_finder import ENGINE_ERRORS_MAX

    if runner.engine_errors > ENGINE_ERRORS_MAX:
        raise  # noqa: PLE0704


def _score(runner: Runner, variant: Variant, cost: costs.Cost) -> Option | None:
    """One PoB evaluation of ``variant``; None when it fails or breaks a hard rule.

    WHY ``_score_with(record_drops=False)`` and not ``Runner.score``: a combination that
    fails is no near miss and no entry of ``runner.dropped``. A single variant PoB refuses is
    skipped; the runner re-raises after too many engine errors and ``EngineUnavailable``
    always passes (a dead engine must end the run, not just the lever).
    """
    try:
        scored = runner._score_with(variant, cost, runner.ctx.config.overrides, record_drops=False)
    except EngineUnavailable:
        raise
    except (EngineError, EngineInputError) as exc:
        _end_if_too_many_errors(runner)
        log.warning("combo: %s could not be scored: %s", variant.key, exc)
        return None
    if scored is None:
        return None
    option, result = scored
    variant.cond_vars = conds.new_condition_vars(result.conditions, runner.ctx.config.base_lines)
    return option


def _score_traced(
    runner: Runner, variant: Variant, cost: costs.Cost
) -> tuple[Option | None, EvalResult | None]:
    """``_score`` plus the evaluation it was made from (None when PoB gave none).

    WHY: ``Runner._score_with`` returns nothing but None for a variant that breaks a rule, and
    the route has to say WHY a candidate failed without a second evaluation.
    """
    runner.last_result = None
    option = _score(runner, variant, cost)
    return option, runner.last_result


def _probe(runner: Runner, variant: Variant) -> EvalResult | None:
    """The evaluation alone (stats, also when a rule is broken); None when PoB refuses."""
    try:
        return runner._evaluate(variant)
    except EngineUnavailable:
        raise
    except (EngineError, EngineInputError) as exc:
        _end_if_too_many_errors(runner)
        log.warning("combo: %s could not be evaluated: %s", variant.key, exc)
        return None


def _seconds_left(runner: Runner) -> float:
    env = runner.env
    return env.max_seconds - runner.reserve_s - (env.clock() - runner._started)


def _has_room(runner: Runner) -> bool:
    """True while the combinations may keep measuring. With a goal the route needs
    ``ROUTE_KEEP_EVALS`` evaluations and ``ROUTE_KEEP_SECONDS`` seconds of what is left."""
    if runner.ctx.goal_xml is None:
        return True
    evals_left = runner.env.max_evals - runner.reserve_evals - runner.evals
    return evals_left > ROUTE_KEEP_EVALS and _seconds_left(runner) > ROUTE_KEEP_SECONDS


def _unspent(runner: Runner) -> int:
    """Unspent passive points of the current build (read once per run; 0 when PoB cannot
    tell, so no combination spends points the build may not have)."""
    ctx = runner.ctx
    if ctx.unspent is None:
        runner.spend(1)
        try:
            info = runner.engine.tree_info(ctx.xml, 6)
            ctx.unspent = max(
                0, int(info.get("points_budget", 0)) - int(info.get("points_used", 0))
            )
        except EngineUnavailable:
            raise
        except (EngineError, EngineInputError, TypeError, ValueError) as exc:
            log.info("combo: no passive point count: %s", exc)
            ctx.unspent = 0
    return ctx.unspent


# --------------------------------------------------------------------------- combining


def _fold_rank(variant: Variant) -> int:
    """Items first, then tree / attribute nodes, then the rest (gems, custom mods)."""
    if variant.swaps:
        return 0
    edits = variant.edits
    only_attributes = edits is None or not edits.gems
    if only_attributes and (variant.tree or (edits is not None and edits.attributes)):
        return 1
    return 2


def fold_order(parts: Sequence[Part]) -> list[Part]:
    """The order a combination is folded in (stable inside each group)."""
    return sorted(parts, key=lambda p: _fold_rank(p.variant))


def fold(changes: Iterable[Change]) -> Change:
    """Left fold of ``merge``, one change at a time, starting from an empty change."""
    result = Change()
    for change in changes:
        result = merge(result, change)
    return result


def _variant_from(change: Change, **fields: Any) -> Variant:
    """A variant that does exactly ``change``."""
    return Variant(
        swaps=list(change.swaps),
        custom_mods=list(change.custom_mods),
        tree=change.tree,
        edits=change.edits if change.edits else None,
        **fields,
    )


def _cost_json(cost: costs.Cost) -> dict[str, Any]:
    return {"div": cost.div, "kind": cost.kind, "note": cost.note, "trade_url": cost.trade_url}


def part_json(variant: Variant, cost: costs.Cost) -> dict[str, Any]:
    """The part as stored in ``meta["parts"]`` and in a route step."""
    return {
        "title": variant.title,
        "lever": variant.lever,
        "slot": variant.slot,
        "change": variant.as_json(),
        "cost": _cost_json(cost),
    }


_CERTAINTY = {"trade": 0, "ninja": 1, "estimate": 2, "assumed": 3, "unknown": 4}


def sum_cost(parts: Sequence[Part]) -> costs.Cost:
    """The parts' prices added up; unknown (naming the part) when one has no price. The kind
    is the least certain one among the parts that cost something (a sum is not more certain
    than its weakest price); the trade link is the dearest part's."""
    for part in parts:
        if part.cost.div is None:
            return costs.unknown(f"price of {part.variant.title} is not known")
    total = sum(p.cost.div or 0.0 for p in parts)
    dearest = max(parts, key=lambda p: p.cost.div or 0.0)
    if total > 0:
        paying = [p.cost.kind for p in parts if (p.cost.div or 0.0) > 0]
        kind, url = max(paying, key=lambda k: _CERTAINTY.get(k, 0)), dearest.cost.trade_url
    else:
        kind = "respec" if any(p.cost.kind == "respec" for p in parts) else "free"
        url = None
    note = "; ".join(f"{p.variant.title}: {p.cost.note}" for p in parts if p.cost.note)
    return costs.Cost(total, kind, note, url)


def _combo_key(parts: Sequence[Part]) -> str:
    key = "combo:" + "+".join(sorted(p.variant.key for p in parts))
    if len(key) > MAX_KEY:
        key = "combo:" + hashlib.sha256(key.encode()).hexdigest()[:24]
    return key


def _part_line(variant: Variant) -> str:
    return f"{variant.title}: {variant.detail}" if variant.detail else variant.title


def combine(parts: Sequence[Part]) -> Variant:
    """The variant that does all ``parts``: the fold of their changes in ``fold_order``."""
    ordered = fold_order(parts)
    priced = [p for p in ordered if p.cost.div is not None]
    lead = max(priced, key=lambda p: p.cost.div or 0.0) if priced else ordered[0]
    loses: list[str] = []
    for part in ordered:
        loses.extend(x for x in part.variant.loses if x not in loses)
    change = fold(variant_change(p.variant) for p in ordered)
    return _variant_from(
        change,
        lever="combo",
        slot=lead.variant.slot,
        title=" + ".join(p.variant.title for p in ordered),
        key=_combo_key(ordered),
        detail="\n".join(_part_line(p.variant) for p in ordered),
        loses=loses,
        meta={"parts": [part_json(p.variant, p.cost) for p in ordered]},
    )


def _measure(runner: Runner, parts: Sequence[Part]) -> Option | None:
    """One evaluation of the combination of ``parts``."""
    return _score(runner, combine(parts), sum_cost(parts))


# --------------------------------------------------------------------------- compatibility


def _node_ids(variant: Variant) -> set[int]:
    nodes: set[int] = set()
    for tree in (variant.tree, variant.tree_delta):
        for ids in (tree or {}).values():
            if isinstance(ids, list):
                nodes.update(int(i) for i in ids)
    if variant.edits is not None:
        nodes.update(variant.edits.attributes)
    return nodes


def _net_points(variant: Variant) -> int:
    """Passive points the variant spends (added - removed), by what PoB really changed."""
    tree = variant.tree_delta
    if tree is not None:
        return len(tree.get("added", [])) - len(tree.get("removed", []))
    tree = variant.tree or {}
    return len(tree.get("alloc", [])) - len(tree.get("dealloc", []))


def _swap_clash(variants: Sequence[Variant]) -> str:
    slots = Counter(s.slot for v in variants for s in v.swaps)
    for slot, n in slots.items():
        if n > 1:
            return f"two changes to {slot}"
    return ""


def _item_clash(variants: Sequence[Variant], ctx: Context) -> str:
    """ "Limited to" overruns in the build the swaps would make. A unique worn twice is NOT an
    error by itself: two rings of the same name can be worn in PoE; only "Limited to: N" says
    otherwise."""
    swapped = {s.slot: s for v in variants for s in v.swaps}
    result = {slot: item for slot, item in ctx.items.items() if slot not in swapped}
    new_items = [xmlswap.equipped_item(s.slot, "", s.item_text) for s in swapped.values()]
    names = Counter(i.name for i in [*result.values(), *new_items] if i.name)
    for item in new_items:
        match = _LIMIT_RE.search(item.text)
        if match and names[item.name] > int(match.group(1)):
            return f"{item.name} is limited to {match.group(1)}"
    return ""


def _node_clash(variants: Sequence[Variant]) -> str:
    seen: Counter[int] = Counter()
    for variant in variants:
        seen.update(_node_ids(variant))
    shared = sorted(n for n, count in seen.items() if count > 1)
    return f"both use passive node {shared[0]}" if shared else ""


def _limit_clash(variants: Sequence[Variant], ctx: Context) -> str:
    if sum(_net_points(v) for v in variants) > (ctx.unspent or 0):
        return "more passive points than you have unspent"
    if len({s.slot for v in variants for s in v.swaps}) > MAX_SWAPS:
        return "too many item changes"
    if sum(len(v.edits.gems) for v in variants if v.edits is not None) > MAX_GEM_EDITS:
        return "too many gem changes"
    if sum(len(v.edits.attributes) for v in variants if v.edits is not None) > MAX_ATTR_NODES:
        return "too many attribute nodes"
    return ""


def incompatibility(variants: Sequence[Variant], ctx: Context) -> str:
    """Why the variants cannot be done together ("" when they can)."""
    if len({v.key for v in variants}) < len(variants):
        return "the same change twice"
    return (
        _swap_clash(variants)
        or _item_clash(variants, ctx)
        or _node_clash(variants)
        or _limit_clash(variants, ctx)
    )


def compatible(a: Variant, b: Variant, ctx: Context) -> bool:
    """True when ``a`` and ``b`` can be done together: different gear slots, no unique worn
    twice, "Limited to" kept, no shared passive or attribute node, within the unspent points
    and the swap / gem / attribute limits."""
    return not incompatibility([a, b], ctx)


# --------------------------------------------------------------------------- attribute fixer


def _have_req(stats: dict[str, float | None], short: str) -> tuple[float, float] | None:
    for have_key, req_key, name in _ATTRS:
        if name == short:
            have, req = stats.get(have_key), stats.get(req_key)
            if isinstance(have, int | float) and isinstance(req, int | float):
                return float(have), float(req)
    return None


def _stat_name(short: str) -> str:
    return next(planner_checks.stat_name(have) for have, _req, name in _ATTRS if name == short)


def _missing_attributes(runner: Runner, option: Option) -> list[str]:
    """The attributes whose requirement the option breaks (met at base, not met in its own
    stats): the ones the fixer is about. Empty when the option breaks anything a node switch
    cannot repair."""
    near = runner.near.get(option.variant.key)
    if near is not None:
        wanted = {pv.T_REQ.format(name=_stat_name(short)) for _h, _r, short in _ATTRS}
        if any(reason not in wanted for reason in near.reasons):
            return []
    base = runner.ctx.base_stats
    out: list[str] = []
    for _have, _req, short in _ATTRS:
        now, then = _have_req(option.stats, short), _have_req(base, short)
        if now and then and now[0] < now[1] - 1e-9 and then[0] >= then[1] - 1e-9:
            out.append(short)
    return out


def _donors(stats: dict[str, float | None], target: str) -> list[str]:
    """The attributes with spare points (have - requirement), the one with the most first."""
    spare: list[tuple[float, str]] = []
    for _have, _req, short in _ATTRS:
        pair = _have_req(stats, short)
        if short != target and pair is not None and pair[0] - pair[1] > 1e-9:
            spare.append((pair[0] - pair[1], short))
    return [short for _spare, short in sorted(spare, key=lambda s: -s[0])]


def _taken_nodes(variant: Variant) -> set[int]:
    """Nodes the option itself edits, drops or allocates: the fixer leaves them alone."""
    taken = _node_ids(variant)
    taken.update((variant.tree or {}).get("dealloc", []))
    return taken


def _switch_lever(variant: Variant) -> str:
    """Lever "goal" when the item came from the goal lever, else "combo"."""
    return "goal" if variant.lever == "goal" or "goal_item" in variant.meta else "combo"


def _switch_variant(lever: str, donor: str, target: str, nodes: list[int]) -> Variant:
    """The node switches as one change. ``meta["switch"]`` marks them: the route recognises
    them in a stored combination and makes them again on the state it is at."""
    n = len(nodes)
    src, dst = _stat_name(donor), _stat_name(target)
    ids = ",".join(str(i) for i in nodes)
    return Variant(
        lever=lever,
        slot=TREE_SLOT,
        title=f"Switch {n} attribute node{'s' if n != 1 else ''} from {src} to {dst}",
        key=f"combo:attr:{donor}>{target}:{ids}",
        detail=f"{n} allocated {src} node{'s' if n != 1 else ''} become {dst} nodes",
        edits=BuildEdits(attributes={node: target for node in nodes}),
        meta={"attributes": {str(node): target for node in nodes}, "switch": True},
    )


@dataclass
class _Fix:
    """A repaired near miss: the node switches and the measured item + nodes."""

    near: Option
    variants: list[Variant]
    combo: Option

    def parts(self) -> list[Part]:
        """The item and its node switches, in fold order."""
        out = [_part_of(self.near)]
        for variant in self.variants:
            n = len(variant.edits.attributes) if variant.edits is not None else 0
            out.append(Part(variant, costs.respec(n)))
        return out


@dataclass
class _FixState:
    """What the fixer knows while it works on ONE near miss, on the build as it is or on the
    route at some step.

    ``base`` are the parts that stay (the near miss; on the route the candidate's own parts
    without its node switches), ``evaluate`` measures a list of parts in the state's own place
    (the lever: on the build; the route: on top of the kept steps) and ``nodes`` are the
    attribute nodes the fixer may still switch there.
    """

    base: list[Part]
    lever: str
    nodes: dict[int, str]  # allocated attribute nodes the fixer may switch -> their attribute
    stats: dict[str, float | None]
    evaluate: Callable[[list[Part]], EvalResult | None]
    evals_left: int = FIX_EVALS
    switches: list[tuple[str, str, list[int]]] = field(default_factory=list)

    def parts(self, extra: tuple[str, str, list[int]] | None = None) -> list[Part]:
        out = list(self.base)
        for donor, target, nodes in [*self.switches, *([extra] if extra else [])]:
            out.append(
                Part(_switch_variant(self.lever, donor, target, nodes), costs.respec(len(nodes)))
            )
        return out


def _try_nodes(
    state: _FixState, switch: tuple[str, str, list[int]]
) -> dict[str, float | None] | None:
    """Evaluate the base parts + the earlier switches + ``switch``; the measured stats (None:
    PoB refused). Uses one of the state's evaluations."""
    state.evals_left -= 1
    result = state.evaluate(state.parts(switch))
    return dict(result.stats) if result is not None else None


def _solve_from(state: _FixState, target: str, donor: str) -> bool:
    """Make ``target`` meet its requirement with nodes of ONE donor, as few as work.

    The points per node are MEASURED, not assumed: the first try assumes 5 (at most all the
    donor's usable nodes: they may give 10 each), the stats say what a node gave, the next try
    uses that. A try that meets the requirement is followed by one with fewer nodes when the
    measurement says fewer suffice (10 per node); a try that would take the donor below its own
    requirement is followed by one with the number of nodes the measurement says is enough.
    """
    before = _have_req(state.stats, target)
    usable = sorted(n for n, owner in state.nodes.items() if owner == donor)
    if before is None or not usable:
        return False
    need = before[1] - before[0]
    count = min(math.ceil(need / POINTS_PER_NODE), len(usable))
    best: tuple[int, dict[str, float | None]] | None = None
    while state.evals_left > 0 and 0 < count <= len(usable):
        stats = _try_nodes(state, (donor, target, usable[:count]))
        now, spare = (
            (None, None) if stats is None else (_have_req(stats, target), _have_req(stats, donor))
        )
        if stats is None or now is None or spare is None:
            return False
        per = (now[0] - before[0]) / count  # what one node really gave
        met = now[0] >= now[1] - 1e-9
        fewer = math.ceil(need / per) if per > 1e-9 else count
        if met and spare[0] >= spare[1] - 1e-9:
            best = (count, stats)
            if fewer >= count:
                break
            count = fewer
        elif met:  # the donor would fall below its own requirement: fewer nodes may do
            if fewer >= count:
                return False
            count = fewer
        else:
            if best is not None:
                break  # the smaller try failed: the earlier, larger one stays
            more = count + math.ceil((now[1] - now[0]) / per) if per > 1e-9 else count
            if more <= count or count >= len(usable):
                return False
            count = min(more, len(usable))
    if best is None:
        return False
    state.switches.append((donor, target, usable[: best[0]]))
    state.stats = best[1]
    for node in usable[: best[0]]:
        del state.nodes[node]
    return True


def _solve(state: _FixState, target: str) -> bool:
    """Make the attribute ``target`` meet its requirement with as few node switches as work.

    The donors are tried in the order of their spare points; when one cannot do it (too few
    usable nodes, or it would fall below its own requirement) the next one is tried within the
    same evaluations. Nodes of two donors for one attribute are NOT combined: that would need
    a rule for how the requirement is split between them, so such a near miss is left alone.
    """
    before = _have_req(state.stats, target)
    if before is None:
        return False
    if before[0] >= before[1] - 1e-9:
        return True
    for donor in _donors(state.stats, target):
        if state.evals_left <= 0:
            break
        if _solve_from(state, target, donor):
            return True
    return False


def solve_all(state: _FixState, missing: Sequence[str]) -> bool:
    """Repair every attribute of ``missing`` one after another within the state's evaluations."""
    return all(_solve(state, target) for target in missing)


def _fix(runner: Runner, near: Option) -> _Fix | None:
    """Item + node switches for a near miss that only misses attributes; None when it cannot
    be repaired within ``FIX_EVALS`` tries (plus the one final measurement) or the repaired
    build breaks a rule."""
    missing = _missing_attributes(runner, near)
    if not missing:
        return None
    taken = _taken_nodes(near.variant)
    nodes = {n: a for n, a in xmledit.attribute_nodes(runner.ctx.xml).items() if n not in taken}
    state = _FixState(
        [_part_of(near)],
        _switch_lever(near.variant),
        nodes,
        dict(near.stats),
        lambda parts: _probe(runner, combine(parts)),
    )
    if not solve_all(state, missing):
        return None
    parts = state.parts()
    option = _measure(runner, parts)
    if option is None:
        return None
    return _Fix(near, [p.variant for p in parts[len(state.base) :]], option)


def attribute_fix(runner: Runner, option: Option) -> list[Variant]:
    """The node switches that repair ``option`` (a near miss missing Strength, Dexterity or
    Intelligence); [] when none work. Each variant is "Switch N attribute nodes from A to B"."""
    fix = _fix(runner, option)
    return fix.variants if fix is not None else []


# --------------------------------------------------------------------------- the pool


def _usable(runner: Runner, option: Option) -> bool:
    """False for a "You decide" option and for a combination: neither is ever a part."""
    meta = option.variant.meta
    if meta.get("decide") or meta.get("parts"):
        return False
    return all(option.variant.key != d.variant.key for d in runner.decide)


def _best(options: Iterable[Option], n: int) -> list[Option]:
    return sorted(options, key=lambda o: (-o.value_u, o.variant.key))[:n]


def _fixes(runner: Runner, found: dict[str, _Fix] | None = None) -> dict[str, _Fix]:
    """The repaired near misses by key: the best ``POOL_NEAR`` near misses that miss an
    attribute, each worked on once. ``found`` is filled as it goes, so a budget stop in the
    middle keeps the ones repaired so far."""
    fixes = {} if found is None else found
    candidates = [n.option for n in runner.near.values() if _usable(runner, n.option)]
    tried = 0
    for option in _best(candidates, len(candidates)):
        if tried >= POOL_NEAR:
            break
        if not _missing_attributes(runner, option):
            continue
        if not _has_room(runner):
            raise _Stop  # the route needs what is left
        tried += 1
        fix = _fix(runner, option)
        if fix is not None:
            fixes[option.variant.key] = fix
    return fixes


def pool(runner: Runner, fixes: dict[str, _Fix] | None = None) -> list[Option]:
    """The parts combinations are built from: the 8 best options, the 3 best per open gap, the
    8 best near misses and the repaired near misses (item + its node switches, ONE part:
    a switch never comes alone, it only means something with the item it repairs). Deduped by
    variant key; never anything from ``runner.decide``."""
    singles = [o for o in runner.options.values() if _usable(runner, o)]
    chosen = _best(singles, POOL_SINGLES)
    for gap in runner.ctx.gaps:
        closing = (o for o in singles if str(gap["key"]) in o.gap_keys)
        chosen.extend(_best(closing, POOL_PER_GAP))
    chosen.extend(
        _best((n.option for n in runner.near.values() if _usable(runner, n.option)), POOL_NEAR)
    )
    if fixes is None:
        fixes = _fixes(runner)
    chosen.extend(f.combo for f in fixes.values())
    seen: set[str] = set()
    out: list[Option] = []
    for option in chosen:
        if option.variant.key not in seen:
            seen.add(option.variant.key)
            out.append(option)
    return out


# --------------------------------------------------------------------------- ranking by sum


@dataclass(frozen=True)
class _Sum:
    """Stats and carry damage change of a set of parts, ADDED up (no PoB involved)."""

    stats: dict[str, float | None]
    d_dps: float


def _add(runner: Runner, total: _Sum, option: Option) -> _Sum:
    """``total`` plus the change ``option`` makes against the base build."""
    base = runner.ctx.base_stats
    stats = dict(total.stats)
    for key, new in option.stats.items():
        have, was = stats.get(key), base.get(key)
        if all(isinstance(v, int | float) for v in (new, have, was)):
            stats[key] = have + new - was  # type: ignore[operator]
    return _Sum(stats, total.d_dps + (option.breakdown.d_dps or 0.0))


def _sum_u(runner: Runner, total: _Sum) -> float:
    """U of the summed change: the ranking number (never shown)."""
    ctx = runner.ctx
    dps = ctx.base.dps * (1.0 + total.d_dps) if ctx.base.dps is not None else None
    measure = pv.measure(total.stats, dps if dps is not None and dps > 0 else None)
    return pv.value(ctx.base, measure, ctx.base_stats, total.stats, ctx.targets_norm).u


def _start(runner: Runner) -> _Sum:
    return _Sum(dict(runner.ctx.base_stats), 0.0)


# --------------------------------------------------------------------------- the lever


@dataclass
class _Combo:
    """A measured combination: its parts (pool options) and the one evaluation of the fold."""

    parts: list[Option]
    option: Option
    from_near: bool  # a part is a near miss
    pair: _Combo | None = None  # the combination a triple extends


@dataclass
class _Search:
    """State of one ``lever_combo`` run."""

    near_keys: set[str]
    units: dict[str, list[Part]] = field(default_factory=dict)  # repaired item -> its parts
    measured: set[str] = field(default_factory=set)
    kept: list[_Combo] = field(default_factory=list)
    pairs: list[_Combo] = field(default_factory=list)


def _closes_alone(option: Option, key: str) -> bool:
    return any(g["key"] == key and g.get("closed") for g in option.gaps)


def _new_closure(combo: Option, parts: Sequence[Option]) -> bool:
    """The combination fully closes a gap that none of its parts closes alone."""
    return any(
        g.get("closed") and not any(_closes_alone(p, str(g["key"])) for p in parts)
        for g in combo.gaps
    )


def _passes(search: _Search, option: Option, parts: Sequence[Option], from_near: bool) -> bool:
    """The keep rules: U at least the list threshold and (a near miss is in it, or it closes
    a gap no part closes alone, or it beats the sum of its parts by ``GAIN_OVER_PARTS``)."""
    if option.value_u < pv.MIN_VALUE:
        return False
    return (
        from_near
        or _new_closure(option, parts)
        or option.value_u >= sum(p.value_u for p in parts) + GAIN_OVER_PARTS
    )


def _is_near(search: _Search, option: Option) -> bool:
    return option.variant.key in search.near_keys


def _measure_combo(
    runner: Runner, search: _Search, parts: list[Option], pair: _Combo | None = None
) -> _Combo | None:
    """Measure one combination once; None when it was measured before or fails a rule."""
    if not _has_room(runner):
        raise _Stop
    flat = _flat(search, parts)
    key = _combo_key(flat)
    if key in search.measured:
        return None
    search.measured.add(key)
    option = _measure(runner, flat)
    if option is None:
        return None
    return _Combo(parts, option, any(_is_near(search, p) for p in parts), pair)


def _flat(search: _Search, parts: Sequence[Option]) -> list[Part]:
    """The parts of a combination, folded one by one: a repaired near miss in the pool (item +
    its node switches) counts as those parts, never as one merged change."""
    out: list[Part] = []
    for option in parts:
        unit = search.units.get(option.variant.key)
        out.extend(unit if unit is not None else [_part_of(option)])
    return out


class _Stop(Exception):
    """The combinations used the share of the budget the route needs."""


def _compatible_parts(runner: Runner, options: Sequence[Option]) -> bool:
    return not incompatibility([o.variant for o in options], runner.ctx)


def _rank_pairs(runner: Runner, parts: Sequence[Option]) -> list[list[Option]]:
    """Compatible pairs, best summed U first."""
    start = _start(runner)
    scored: list[tuple[float, str, list[Option]]] = []
    for a, b in combinations(parts, 2):
        if not _compatible_parts(runner, (a, b)):
            continue
        u = _sum_u(runner, _add(runner, _add(runner, start, a), b))
        scored.append((u, _combo_key([_part_of(a), _part_of(b)]), [a, b]))
    scored.sort(key=lambda s: (-s[0], s[1]))
    return [s[2] for s in scored]


def _rank_triples(
    runner: Runner, search: _Search, parts: Sequence[Option], bases: Sequence[_Combo]
) -> list[tuple[_Combo, Option]]:
    """(pair, extra part) by the U of the pair's MEASURED stats plus the extra part's change."""
    scored: list[tuple[float, str, _Combo, Option]] = []
    seen: set[str] = set()
    for base in bases:
        anchor = _Sum(dict(base.option.stats), base.option.breakdown.d_dps or 0.0)
        for extra in parts:
            members = [*base.parts, extra]
            key = _combo_key(_flat(search, members))
            if (
                any(extra is p for p in base.parts)
                or key in seen
                or not _compatible_parts(runner, members)
            ):
                continue
            seen.add(key)
            scored.append((_sum_u(runner, _add(runner, anchor, extra)), key, base, extra))
    scored.sort(key=lambda s: (-s[0], s[1]))
    return [(s[2], s[3]) for s in scored]


def _keep(search: _Search, combo: _Combo) -> None:
    if _passes(search, combo.option, combo.parts, combo.from_near):
        search.kept.append(combo)


def _record_fixes(runner: Runner, search: _Search, fixes: dict[str, _Fix]) -> None:
    """Step 1: every repaired near miss is a combination (item + node switches), whatever the
    pair ranking says. Its numbers are the fixer's own evaluation of the fold of the item and
    the switches. Safe to call again: a fix is recorded once."""
    for fix in fixes.values():
        key = fix.combo.variant.key
        if key in search.measured:
            continue
        search.measured.add(key)
        parts = [fix.near, *[_switch_option(v) for v in fix.variants]]
        # a triple extends it as ONE part: an unrelated item must earn its place next to the
        # repaired one, the near miss inside does not count for it
        search.pairs.append(_Combo([fix.combo], fix.combo, False))
        _keep(search, _Combo(parts, fix.combo, True))


def _switch_option(variant: Variant) -> Option:
    """A node switch as an Option for a combination's parts list. Only its variant and cost
    are read (never its numbers): those come from the combination's own evaluation."""
    n = len(variant.edits.attributes) if variant.edits is not None else 0
    return Option(variant, {}, pv.Breakdown(0.0, 0.0, 0.0, None, 0.0), costs.respec(n))


def _search(runner: Runner, search: _Search, fixes: dict[str, _Fix]) -> None:
    search.units.update({f.combo.variant.key: f.parts() for f in fixes.values()})
    parts = pool(runner, fixes)
    for members in _rank_pairs(runner, parts)[:MAX_PAIRS]:
        combo = _measure_combo(runner, search, members)
        if combo is not None:
            search.pairs.append(combo)
            _keep(search, combo)
    pairs = [c for c in search.pairs if len(c.parts) <= 2]
    bases = sorted(pairs, key=lambda c: -c.option.value_u)[:TRIPLE_BASES]
    done = 0
    for base, extra in _rank_triples(runner, search, parts, bases):
        if done >= MAX_TRIPLES:
            break
        combo = _measure_combo(runner, search, [*base.parts, extra], base)
        done += 1
        if combo is None or combo.option.value_u < base.option.value_u + GAIN_OVER_PARTS:
            continue  # nothing beyond its pair: the pair stays
        _keep(search, combo)


def _changed_nodes(combo: _Combo) -> int:
    return len(_node_ids(combo.option.variant))


def _item_swaps(combo: _Combo) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((s.slot, s.item_text) for s in combo.option.variant.swaps))


def _simplicity(combo: _Combo) -> tuple[int, float, int, int, float, str]:
    """Which of two combinations that say the same is the better answer: priced before
    unpriced, cheaper, fewer parts, fewer changed nodes, higher U."""
    cost = combo.option.cost.div
    return (
        0 if cost is not None else 1,
        cost or 0.0,
        len(combo.parts),
        _changed_nodes(combo),
        -combo.option.value_u,
        combo.option.variant.key,
    )


def _dedupe(kept: Sequence[_Combo]) -> list[_Combo]:
    """Drop near-identical combinations: those with the same item swaps (slot + item text; the
    same item name with another text is another listing and stays apart).

    WHY: "Mageblood + 4 nodes", "+ 5 nodes" and "+ 14 nodes" are one answer. U values within
    ``MIN_VALUE`` of each other are the same answer. Inside a group the best answer comes
    first (see ``_simplicity``); another one stays only when its U is higher than every one
    kept so far by at least ``MIN_VALUE``. Combinations without item swaps are not grouped.
    """
    groups: dict[tuple[tuple[str, str], ...], list[_Combo]] = {}
    out: list[_Combo] = []
    for combo in kept:
        swaps = _item_swaps(combo)
        if swaps:
            groups.setdefault(swaps, []).append(combo)
        else:
            out.append(combo)
    for members in groups.values():
        chosen: list[_Combo] = []
        for combo in sorted(members, key=_simplicity):
            best = max((c.option.value_u for c in chosen), default=None)
            if best is None or combo.option.value_u >= best + pv.MIN_VALUE:
                chosen.append(combo)
        out.extend(chosen)
    return out


def lever_combo(runner: Runner) -> None:
    """Combinations of the pool (spec §4.3): repaired near misses first, then the best pairs
    by summed U, then triples of the best pairs; every one measured in PoB. The best ``KEEP``
    that pass every rule and are not near-identical to a simpler one (same item swaps, see
    ``_dedupe``) go to ``runner.collect``. A budget stop keeps what was found."""
    runner.lever = "combo"
    near = {k for k, n in runner.near.items() if _usable(runner, n.option)}
    search = _Search(near)
    fixes: dict[str, _Fix] = {}
    try:
        _fixes(runner, fixes)
        _record_fixes(runner, search, fixes)
        _unspent(runner)
        _search(runner, search, fixes)
    except (_Stop, _budget_error()):
        runner.note(NOTE_COMBO_BUDGET)
    _record_fixes(runner, search, fixes)  # the ones repaired before a stop
    for combo in _best((c.option for c in _dedupe(search.kept)), KEEP):
        runner.collect(combo)


# --------------------------------------------------------------------------- the route


class _OutOfRoom(Exception):
    """The route's own evaluation limit is reached: no further measurement fits."""


@dataclass
class _Cand:
    """An option or combination the route may take as a step. ``changes`` are its parts, one
    ``Change`` each in fold order: the route folds them onto its state one at a time.
    ``switches`` flags the parts that are fixer node switches (parallel to ``changes``);
    ``exact`` is False for a candidate the route had to make again on its own state."""

    option: Option
    changes: list[Change]
    parts: list[dict[str, Any]]
    slots: frozenset[str]
    switches: tuple[bool, ...] = ()
    exact: bool = True

    @property
    def key(self) -> str:
        return self.option.variant.key

    @property
    def free(self) -> bool:
        cost = self.option.cost
        return cost.div is not None and (cost.div == 0 or cost.kind in ("respec", "free"))

    @property
    def refittable(self) -> bool:
        """True when it has node switches AND other parts: the switches are made again."""
        return any(self.switches) and not all(self.switches)

    @property
    def own_changes(self) -> list[Change]:
        """The changes of the parts that are no node switches."""
        flags = self.switches or (False,) * len(self.changes)
        return [c for c, sw in zip(self.changes, flags, strict=False) if not sw]

    @property
    def item_title(self) -> str:
        return _item_title(self.option)

    @property
    def item_names(self) -> set[str]:
        """The names (lower case) of the items the candidate puts in."""
        return {
            xmlswap.item_name(s.item_text).strip().lower() for c in self.changes for s in c.swaps
        }

    @property
    def item_key(self) -> str:
        """What "the same item" means for the list of what was not reached: the name of the
        first item part's item, else the title."""
        for change in self.changes:
            if change.swaps:
                return xmlswap.item_name(change.swaps[0].item_text).strip().lower()
        return self.item_title.strip().lower()


def _item_title(option: Option) -> str:
    """The title of the first item part of an option (its own title without item parts)."""
    for part in option.variant.meta.get("parts") or []:
        if (part.get("change") or {}).get("swaps"):
            return str(part.get("title") or option.title)
    return option.title


@dataclass
class _Step:
    """A step of the route. ``option`` is the measurement of the route up to and including it;
    None when an earlier step was replaced since (it must be measured again)."""

    cand: _Cand
    option: Option | None
    uid: int = field(default_factory=lambda: next(_STEP_IDS))  # a new step, a new number


_STEP_IDS = itertools.count(1)


@dataclass
class _Note:
    """A reason for the list of what was not reached; per item the best one is listed."""

    title: str
    reason: str
    key: str  # the item (lower case name), what two notes about the same item share
    slots: frozenset[str]
    rank: tuple[int, float, float]  # tried before listed before unknown; cheaper; higher U
    seq: int = 0


@dataclass
class _Try:
    """A candidate measured on top of the route: the evaluation of ALL steps it would leave."""

    cand: _Cand
    option: Option
    gain: float
    replaces: list[int]  # indexes of earlier steps that use one of its slots


@dataclass
class _Assessed:
    """One route evaluation and what it says: ``why`` is "" when the state is valid (holds
    against the build and against the state before it, within the unspent points)."""

    option: Option | None
    stats: dict[str, float | None] | None
    reasons: list[str]  # the break texts (attribute requirements, caps, ...)
    why: str


@dataclass
class _Refit:
    """A candidate made again on the route state: the candidate and its measurement, or why
    it cannot be."""

    cand: _Cand | None
    option: Option | None
    why: str


def _change_of(data: dict[str, Any]) -> Change:
    """A part's ``change`` (``Variant.as_json``) as a ``Change`` again."""
    swaps = tuple(
        Swap(str(s["slot"]), str(s["item_text"]), bool(s.get("keep_runes", False)))
        for s in data.get("swaps", [])
    )
    edits = BuildEdits.from_json(data["edits"]) if data.get("edits") else BuildEdits()
    mods = tuple(str(m) for m in data.get("custom_mods", []))
    return Change(swaps=swaps, custom_mods=mods, edits=edits, tree=data.get("tree"))


def _part_from_json(data: dict[str, Any]) -> Part:
    """A stored part (``part_json``) as a ``Part`` again: what the fixer needs of it."""
    raw = data["change"]
    change = _change_of(raw)
    title = str(data.get("title", ""))
    variant = Variant(
        lever=str(data.get("lever", "")),
        slot=str(data.get("slot", "")),
        title=title,
        key=f"part:{title}",
        swaps=list(change.swaps),
        custom_mods=list(change.custom_mods),
        tree=change.tree,
        edits=change.edits if change.edits else None,
        tree_delta=raw.get("tree_delta"),
        meta=dict(raw.get("meta") or {}),
    )
    cost = data.get("cost") or {}
    return Part(
        variant,
        costs.Cost(cost.get("div"), str(cost.get("kind", "")), str(cost.get("note", "")), None),
    )


def _cand_of(option: Option) -> _Cand | None:
    """The route candidate for an option; None when its stored parts cannot be read."""
    variant = option.variant
    try:
        listed = variant.meta.get("parts")
        if listed:
            changes = [_change_of(p["change"]) for p in listed]
            parts = [dict(p) for p in listed]
            switches = tuple(bool((p["change"].get("meta") or {}).get("switch")) for p in listed)
        else:
            changes = [variant_change(variant)]
            parts = [part_json(variant, option.cost)]
            switches = (bool(variant.meta.get("switch")),)
    except (EngineInputError, KeyError, TypeError, ValueError) as exc:
        log.warning("route: %s skipped, its parts cannot be read: %s", variant.key, exc)
        return None
    slots = frozenset(s.slot for change in changes for s in change.swaps)
    return _Cand(option, changes, parts, slots, switches)


def _estimate_key(cand: _Cand) -> tuple[int, float, str]:
    """Order of the candidates to measure: free ones first by their own U, then by own U per
    div. An estimate only; the route takes the REAL gain."""
    u, div = cand.option.value_u, cand.option.cost.div or 0.0
    if cand.free:
        return 0, -u, cand.key
    return 1, -u / max(div, pv.COST_FLOOR_DIV), cand.key


def _rank_try(found: _Try) -> tuple[int, float, str]:
    """Best real gain: free steps first by gain, then by gain per div."""
    div = found.cand.option.cost.div or 0.0
    if found.cand.free:
        return 0, -found.gain, found.cand.key
    return 1, -found.gain / max(div, pv.COST_FLOOR_DIV), found.cand.key


def _choose(tries: Sequence[_Try]) -> _Try:
    """The best real gain (free steps first, then gain per div). A try is as good as the best
    one only when it is as good BOTH ways: its gain within ``MIN_VALUE`` of the best gain AND
    (paid steps) not dearer, in the same kind of price. Among those the one with the fewest
    parts, then the cheapest. WHY: "item + a few switched nodes" is the answer to take, not the
    same item with more edits that add nothing; a try that gains more per div must not be
    traded for one that is dearer."""
    best = min(tries, key=_rank_try)
    level = [
        t
        for t in tries
        if t.cand.free == best.cand.free
        and abs(t.gain - best.gain) <= pv.MIN_VALUE
        and (t.cand.free or (t.cand.option.cost.div or 0.0) <= (best.cand.option.cost.div or 0.0))
    ]
    return min(level, key=lambda t: (len(t.cand.parts), t.cand.option.cost.div or 0.0, t.cand.key))


def _routable(runner: Runner, option: Option) -> bool:
    """Never an option from ``runner.decide`` or one marked "You decide"."""
    if option.variant.meta.get("decide"):
        return False
    return all(option.variant.key != d.variant.key for d in runner.decide)


def _attribute_targets(reasons: Sequence[str]) -> list[str]:
    """The attributes (``str`` / ``dex`` / ``int``) whose requirement the reasons say is not
    met; [] when there is no reason or one of them is anything else (a node switch cannot
    repair that)."""
    names = {pv.T_REQ.format(name=_stat_name(short)): short for _have, _req, short in _ATTRS}
    if not reasons or any(r not in names for r in reasons):
        return []
    found = {names[r] for r in reasons}
    return [short for _have, _req, short in _ATTRS if short in found]


def _step_changes(steps: Sequence[_Step]) -> list[Change]:
    return [c for s in steps for c in s.cand.changes]


def _gap_name(stat: str) -> str:
    return stat if stat == "Spirit" else planner_checks.stat_name(stat)


class _RouteBuilder:
    """Greedy route: ``MAX_ROUTE_STEPS`` steps, ``MAX_ROUTE_EVALS`` evaluations."""

    def __init__(self, runner: Runner) -> None:
        self.runner = runner
        self.ctx = runner.ctx
        self.steps: list[_Step] = []
        self.used = 0
        self.partial = False
        self.cut = False  # the evaluations ended before every candidate was tried (this round)
        self.cands: list[_Cand] = []
        self.not_reached: list[dict[str, str]] = []  # built by ``finish``
        self.notes: list[_Note] = []
        self.failed: dict[str, tuple[_Cand, str]] = {}  # tried in the CURRENT state, and why not
        self.cache: dict[tuple[str, tuple[int, ...], tuple[int, ...]], str] = {}
        self._after: int | None = None  # steps still to be measured again (in the re-measure)
        self.stats: dict[str, float | None] = dict(self.ctx.base_stats)
        self.u = 0.0  # ``_worth`` of the route so far
        self.raw_u = 0.0  # its U alone
        self.targets = self.ctx.targets_norm
        # targets count in U already (``pv.value``)
        self.open_gaps = [
            {**g, "label": _gap_name(str(g["stat"]))}
            for g in pv.base_gaps(self.stats, self.targets)
            if g["kind"] in ("res", "attr", "spirit") and g.get("deficit")
        ]

    # candidates ---------------------------------------------------------------------------

    def candidates(self) -> list[_Cand]:
        """Options and kept combinations that have a price within the budget; the others are
        noted as not reached."""
        budget = self.ctx.plan.budget_div
        out: list[_Cand] = []
        unpriced: list[Option] = []
        over: list[Option] = []
        options = sorted(self.runner.options.values(), key=lambda o: (-o.value_u, o.variant.key))
        for option in options:
            # one that takes from an open gap stays in: an earlier step may bring enough of it
            if (
                not _routable(self.runner, option)
                or max(option.value_u, self._worth(option)) < pv.MIN_VALUE
            ):
                continue
            div = option.cost.div
            if div is None:
                unpriced.append(option)
            elif budget is not None and div > budget:
                over.append(option)
            elif (cand := _cand_of(option)) is not None:
                out.append(cand)
        self._note_options(unpriced, "price unknown", 2)
        self._note_options(over, "over your budget", 1)
        return out

    def _gap_moves(self, stats: dict[str, float | None]) -> dict[str, float]:
        """Per value the build is short of today (resistance under its cap, Spirit, attribute
        requirement): the points ``stats`` are closer to it than today (negative: further)."""
        after = {g["key"]: g.get("deficit") or 0.0 for g in pv.base_gaps(stats, self.targets)}
        for gap in self.open_gaps:  # a value PoB did not give says nothing (no resistance: immune)
            if gap["kind"] != "res" and stats.get(gap["stat"]) is None:
                after[gap["key"]] = float(gap["deficit"])
        return {
            str(g["label"]): float(g["deficit"]) - after.get(g["key"], 0.0) for g in self.open_gaps
        }

    def _worth(self, option: Option) -> float:
        """What the route compares: U plus the way toward (or away from) the values the build
        is short of. WHY: ``pv.breaks`` only protects what is met today, and U only sees the
        EHP. Without this a route takes 3 % EHP for 11 % of a resistance that is already under
        its cap, although the finished build needs that cap. A big gain may still pay for it."""
        moves = self._gap_moves(option.stats)
        return option.value_u + sum(pv.W_TARGET * m / GAP_UNIT for m in moves.values())

    def _too_little(self, option: Option) -> str:
        """Why a valid candidate is not worth a step: the gap it widens, if that is the cause."""
        if option.value_u - self.raw_u < pv.MIN_VALUE:
            return TOO_LITTLE
        now, then = self._gap_moves(option.stats), self._gap_moves(self.stats)
        names = [name for name, m in now.items() if m < then[name] - 0.5]
        return GAP_LOSS.format(names=" and ".join(names)) if names else TOO_LITTLE

    def _note_options(self, options: Sequence[Option], reason: str, priority: int) -> None:
        """Note the options' items; the limit counts items, because ten listings of one item
        must not push the next item out of the list."""
        seen: set[str] = set()
        for option in options:
            cand = _cand_of(option)
            key = option.title.lower() if cand is None else cand.item_key
            if key not in seen and len(seen) >= MAX_NOT_REACHED:
                continue
            seen.add(key)
            if cand is None:
                self._note(
                    option.title, reason, option.title.lower(), frozenset(), (priority, 0.0, 0.0)
                )
            else:
                self._note_cand(cand, reason, priority)

    def _note(
        self,
        title: str,
        reason: str,
        key: str,
        slots: frozenset[str],
        rank: tuple[int, float, float],
    ) -> None:
        self.notes.append(_Note(title, reason, key, slots, rank, len(self.notes)))

    def _note_cand(self, cand: _Cand, reason: str, priority: int = 0) -> None:
        """A candidate that was tried (priority 0), is too dear or has no price."""
        div = cand.option.cost.div
        rank = (priority, math.inf if div is None else div, -cand.option.value_u)
        self._note(cand.item_title, reason, cand.item_key, cand.slots, rank)

    # measuring ----------------------------------------------------------------------------

    def _reserve(self) -> int:
        """Evaluations the route keeps back for the final re-measure: one for each step and the
        one that is being measured, and, when that leaves room in the 80, what a step with node
        switches needs to be made again (``REFIT_STEP_EVALS``)."""
        simple = len(self.steps) + 1
        big = 1 + sum(REFIT_STEP_EVALS if s.cand.refittable else 1 for s in self.steps)
        return big if big <= REFIT_RESERVE_MAX else simple

    def _room(self) -> bool:
        """Another measurement fits: in the greedy part with the re-measure kept back, in the
        re-measure with one evaluation for each step that still has to be measured."""
        if self._after is not None:
            return self.used + 1 + self._after <= MAX_ROUTE_EVALS
        return self.used + 1 + self._reserve() <= MAX_ROUTE_EVALS

    def _route_variant(self, change: Change, guard: bool) -> Variant:
        """The variant of one route evaluation; counts it (``_room`` must hold before it)."""
        if guard and not self._room():
            raise _OutOfRoom
        self.used += 1
        return _variant_from(
            change, lever="combo", slot="Route", title="Route", key=f"route:{self.used}"
        )

    def _assess(
        self, change: Change, before: dict[str, float | None], guard: bool = True
    ) -> _Assessed:
        """ONE evaluation of ``change`` and what it says: it is valid when it holds against the
        build AND against the route before it (a cap or requirement an earlier step won is not
        lost again), and uses no more passive points than are unspent. The reason comes from
        the same evaluation, never from another one. "damage lost" is said only when the
        carry's damage really fell; a failed carry evaluation is "PoB could not measure it"."""
        variant = self._route_variant(change, guard)
        errors = self.runner.engine_errors
        option, result = _score_traced(self.runner, variant, costs.free())
        if result is None:
            return _Assessed(None, None, [], NO_MEASURE)
        stats, targets = dict(result.stats), self.ctx.targets_norm
        reasons = list(
            dict.fromkeys(
                [
                    *pv.breaks(self.ctx.base_stats, stats, targets),
                    *pv.breaks(before, stats, targets),
                ]
            )
        )
        if reasons:
            why = "; ".join(reasons)
        elif option is None:
            why = NO_MEASURE if self.runner.engine_errors > errors else LOST_DAMAGE
        elif _net_points(option.variant) > (self.ctx.unspent or 0):
            why = NO_POINTS
        else:
            why = ""
        return _Assessed(option, stats, reasons, why)

    def _conflict(self, changes: Sequence[Change], kept: Sequence[_Step]) -> str:
        """CONFLICT when ``changes`` edit an attribute node a kept step already switched: the
        later edit would win and the earlier step's numbers would no longer be true."""
        used = {n for c in _step_changes(kept) for n in c.edits.attributes}
        mine = {n for c in changes for n in c.edits.attributes}
        return CONFLICT if used & mine else ""

    def _probe_parts(self, prefix: Sequence[Change], parts: Sequence[Part]) -> EvalResult | None:
        """The fixer's evaluation on the route: the kept steps, then ``parts`` one by one."""
        change = fold([*prefix, *(variant_change(p.variant) for p in parts)])
        return _probe(self.runner, self._route_variant(change, True))

    # making a candidate again on the route's state ------------------------------------------

    def _route_nodes(self, kept: Sequence[_Step], base: Sequence[Part]) -> dict[int, str]:
        """The attribute nodes the fixer may switch on this state: the build's, as the kept
        steps' attribute edits left them, without nodes a kept step switched or changed and
        without nodes the candidate's own parts touch."""
        nodes = dict(xmledit.attribute_nodes(self.ctx.xml))
        taken: set[int] = set()
        for step in kept:
            for change in step.cand.changes:
                nodes.update({n: a for n, a in change.edits.attributes.items() if n in nodes})
            for data in step.cand.parts:
                taken |= _taken_nodes(_part_from_json(data).variant)
        for part in base:
            taken |= _taken_nodes(part.variant)
        return {n: a for n, a in nodes.items() if n not in taken}

    def _refit(self, cand: _Cand, kept: Sequence[_Step], before: dict[str, float | None]) -> _Refit:
        """``cand`` without its node switches, on top of ``kept``: valid as it is (the switches
        are not needed any more), or when it only misses attribute requirements, with node
        switches the fixer finds on THIS state; anything else is not valid."""
        prefix = _step_changes(kept)
        base = [
            _part_from_json(p) for p, sw in zip(cand.parts, cand.switches, strict=True) if not sw
        ]
        first = self._assess(fold([*prefix, *(variant_change(p.variant) for p in base)]), before)
        if not first.why:
            return self._refitted(cand, base, first)
        missing = _attribute_targets(first.reasons)
        if not missing or first.stats is None:
            return _Refit(None, None, first.why)
        lever = next(
            (p["lever"] for p, sw in zip(cand.parts, cand.switches, strict=True) if sw), "combo"
        )
        state = _FixState(
            base,
            str(lever),
            self._route_nodes(kept, base),
            first.stats,
            lambda parts: self._probe_parts(prefix, parts),
        )
        if not solve_all(state, missing):
            return _Refit(None, None, first.why)
        parts = state.parts()
        final = self._assess(fold([*prefix, *(variant_change(p.variant) for p in parts)]), before)
        return _Refit(None, None, final.why) if final.why else self._refitted(cand, parts, final)

    def _refitted(self, cand: _Cand, parts: list[Part], found: _Assessed) -> _Refit:
        """The candidate that was really taken: its own parts and the switches that were made
        (or none). Its title, price and slots describe exactly that; it keeps the stored
        suggestion only when its parts are the stored ones."""
        own = [p for p, sw in zip(cand.parts, cand.switches, strict=True) if not sw]
        listed = own + [part_json(p.variant, p.cost) for p in parts[len(own) :]]
        if found.option is None:
            return _Refit(None, None, found.why)
        if listed == cand.parts:
            return _Refit(cand, found.option, "")
        changes = [variant_change(p.variant) for p in parts]
        old = cand.option
        variant = _variant_from(
            fold(changes),
            lever="combo",
            slot=old.variant.slot,
            title=" + ".join(str(p["title"]) for p in listed),
            key=old.variant.key,
            detail="\n".join(_part_line(p.variant) for p in parts),
            loses=list(old.variant.loses),
            side_losses=list(old.variant.side_losses),
            meta={"parts": listed},
        )
        flags = (False,) * len(own) + (True,) * (len(parts) - len(own))
        option = replace(old, variant=variant, cost=sum_cost(parts))
        return _Refit(
            _Cand(option, changes, listed, cand.slots, flags, exact=False), found.option, ""
        )

    # one candidate on top of the route ----------------------------------------------------------

    def _try(self, cand: _Cand) -> _Try | None:
        """The route with ``cand`` on top (and without the steps it replaces), measured once
        (a candidate with node switches: made again on that state first). A failure is
        remembered with its reason; the same candidate on the same route is not measured
        again (the cache knows the steps by their number, not by their key: a step made
        again is another step)."""
        replaces = [i for i, s in enumerate(self.steps) if s.cand.slots & cand.slots]
        kept = [s for i, s in enumerate(self.steps) if i not in replaces]
        ckey = (cand.key, tuple(s.uid for s in kept), tuple(s.uid for s in self.steps))
        if ckey in self.cache:  # failed before on this very route: no evaluation again
            self.failed[cand.key] = (cand, self.cache[ckey])
            return None
        try:
            found, why = self._attempt(cand, kept, replaces)
        except _OutOfRoom:
            self.cut = self.partial = True
            return None
        if found is None:
            self.cache[ckey] = why
            self.failed[cand.key] = (cand, why)
        return found

    def _attempt(
        self, cand: _Cand, kept: Sequence[_Step], replaces: list[int]
    ) -> tuple[_Try | None, str]:
        if why := self._conflict(cand.own_changes if cand.refittable else cand.changes, kept):
            return None, why
        if cand.refittable:
            fit = self._refit(cand, kept, self.stats)
            if fit.cand is None or fit.option is None:
                return None, fit.why
            cand, option = fit.cand, fit.option
        else:
            found = self._assess(fold([*_step_changes(kept), *cand.changes]), self.stats)
            if found.why or found.option is None:
                return None, found.why
            option = found.option
        gain = self._worth(option) - self.u
        if gain < pv.MIN_VALUE:
            return None, self._too_little(option)
        return _Try(cand, option, gain, replaces), ""

    # the loop -----------------------------------------------------------------------------

    def _covered(self, cand: _Cand) -> bool:
        """True when every part of ``cand`` that is no node switch is a step's part already:
        the same item again, which cannot gain anything."""
        own, have = cand.own_changes, _step_changes(self.steps)
        return bool(own) and all(change in have for change in own)

    def _open(self, cands: Sequence[_Cand]) -> list[_Cand]:
        taken = {s.cand.key for s in self.steps}
        full = len(self.steps) >= MAX_ROUTE_STEPS
        return [
            c
            for c in cands
            if c.key not in taken
            and (not full or any(s.cand.slots & c.slots for s in self.steps))
            and not self._covered(c)
        ]

    def _accept(self, found: _Try) -> None:
        keep = [s for i, s in enumerate(self.steps) if i not in found.replaces]
        for step in keep[min(found.replaces, default=len(keep)) :]:
            step.option = None  # its numbers no longer describe "all steps so far"
        self.steps = [*keep, _Step(found.cand, found.option)]
        self.stats, self.u = dict(found.option.stats), self._worth(found.option)
        self.raw_u = found.option.value_u
        self.failed = {}  # what was tried before belongs to the route before

    def _round(self, cands: Sequence[_Cand]) -> list[_Try]:
        """The valid candidates of the first ``ROUTE_ROUND`` that has one: the best
        ``ROUTE_ROUND`` by estimate are measured; when none of them is valid the next
        ``ROUTE_ROUND`` are, until one is valid, none is left or the evaluations end (then the
        route is partial: something open was left unmeasured)."""
        self.cut = False
        ordered = sorted(self._open(cands), key=_estimate_key)
        tries: list[_Try] = []
        for start in range(0, len(ordered), ROUTE_ROUND):
            for cand in ordered[start : start + ROUTE_ROUND]:
                if not self._room():
                    self.cut = self.partial = True
                    return tries
                found = self._try(cand)
                if self.cut:
                    return tries
                if found is not None:
                    tries.append(found)
            if tries:
                break
        return tries

    def greedy(self, cands: Sequence[_Cand]) -> None:
        while True:
            tries = self._round(cands)
            if not tries:
                return
            self._accept(_choose(tries))

    # the final re-measure -----------------------------------------------------------------

    def remeasure(self) -> None:
        """Measure the route again from the start, one step at a time, so every stored number
        is one evaluation of all steps so far. A step that no longer holds is made again on the
        state it now has (its node switches may be too many or too few) and dropped, with its
        reason, only when that does not work either; the steps after it are measured without
        it. A budget stop keeps the steps measured so far, plus later ones whose earlier
        measurement is still true."""
        good: list[_Step] = []
        before = dict(self.ctx.base_stats)
        todo = list(self.steps)
        try:
            for i, step in enumerate(todo):
                self._after = len(todo) - i - 1
                try:
                    done, why = self._again(step, good, before)
                except _budget_error():
                    self.partial = True
                    good.extend(self._salvage(good, todo, i))
                    break
                if done is None or done.option is None:
                    self._drop(step, why)
                    continue
                good.append(done)
                before = dict(done.option.stats)
        finally:
            self._after = None
        self.steps = good

    def _again(
        self, step: _Step, good: list[_Step], before: dict[str, float | None]
    ) -> tuple[_Step | None, str]:
        """The step measured on top of ``good``; made again once when that fails. A refit that
        has no evaluation left is "not measured" and makes the route partial: never a break
        text the step was not measured for."""
        why = self._conflict(step.cand.changes, good)
        if not why:
            found = self._assess(fold([*_step_changes(good), *step.cand.changes]), before, False)
            if not found.why and found.option is not None:
                return _Step(step.cand, found.option), ""
            why = found.why
        if not step.cand.refittable:
            return None, why
        try:
            fit = self._refit(step.cand, good, before)
        except _OutOfRoom:
            self.partial = True
            return None, NO_BUDGET
        if fit.cand is None or fit.option is None:
            return None, fit.why or why
        return _Step(fit.cand, fit.option), ""

    def _drop(self, step: _Step, why: str) -> None:
        self._note_cand(step.cand, why)

    def _salvage(self, good: list[_Step], todo: list[_Step], i: int) -> list[_Step]:
        """After a budget stop at ``todo[i]``: the following steps whose old measurement still
        describes the route. That holds only while every step before them is the SAME candidate
        as when they were measured (none made again, none dropped) and every step from ``i`` on
        has a measurement."""
        kept: list[_Step] = []
        intact = len(good) == i and all(g.cand is t.cand for g, t in zip(good, todo, strict=False))
        for step in todo[i:]:
            intact = intact and step.option is not None
            if intact:
                kept.append(step)
            else:
                self._note_cand(step.cand, NO_BUDGET)
        return kept

    # what was not reached -------------------------------------------------------------------

    def _failed_notes(self) -> list[tuple[_Cand, str]]:
        """What failed in the LAST state and, when the evaluations ended, what was never tried:
        best own U first, at most ``MAX_REASONS`` items."""
        pending = list(self.failed.values())
        if self.cut:
            pending += [(c, NO_BUDGET) for c in self._open(self.cands) if c.key not in self.failed]
        return sorted(pending, key=lambda p: (-p[0].option.value_u, p[0].key))

    def finish(self) -> None:
        """The ONE list of what was not reached, built from every source (no price, over the
        budget, dropped, not measured, failed in the last state, goal parts without a listing).

        One entry per item, and none for an item or slot that is a step of the route (the step
        is the better answer). A goal part is only hidden by its own item: other gloves on
        the route do not reach the goal's gloves. Several reasons for one item: the one of the
        cheapest, then best try. At most ``MAX_NOT_REACHED`` items per price list and
        ``MAX_REASONS`` failed items.
        """
        slots = {slot for s in self.steps for slot in s.cand.slots}
        names = {n for s in self.steps for n in s.cand.item_names}
        shown: set[str] = set()
        for cand, reason in self._failed_notes():
            if cand.slots & slots or cand.item_key in names:
                continue
            if cand.item_key in shown or len(shown) < MAX_REASONS:
                shown.add(cand.item_key)
                self._note_cand(cand, reason)
        notes = [*self.notes, *self._goal_notes()]
        best: dict[str, _Note] = {}
        for note in notes:
            if note.slots & slots or note.key in names:
                continue
            if note.key not in best or note.rank < best[note.key].rank:
                best[note.key] = note
        self.not_reached = [
            {"title": n.title, "reason": n.reason}
            for n in sorted(best.values(), key=lambda n: n.seq)
        ]

    def _goal_notes(self) -> list[_Note]:
        """The goal's parts the advisor could not turn into an option ("Name (Slot)")."""
        out: list[_Note] = []
        for m in self.runner.goal_missing:
            title, reason = str(m.get("title", "")), str(m.get("reason", ""))
            name = title
            if title.endswith(")") and " (" in title:
                name = title[:-1].rpartition(" (")[0]
            key, rank = name.strip().lower(), (3, 0.0, 0.0)
            out.append(_Note(title, reason, key, frozenset(), rank, len(self.notes)))
        return out

    # the result ---------------------------------------------------------------------------

    def _shares(self, stats: dict[str, float | None]) -> dict[str, float | None]:
        """How much of the goal's EHP / armour / energy shield the build has (1.0 = all of it);
        None when the goal has no such value."""
        out: dict[str, float | None] = {}
        for key in _GOAL_SHARES:
            goal, have = self.ctx.goal_stats.get(key), stats.get(key)
            ok = isinstance(goal, int | float) and goal > 0 and isinstance(have, int | float)
            out[key] = float(have) / float(goal) if ok else None  # type: ignore[arg-type]
        return out

    def _carry_dps(self, option: Option | None) -> float | None:
        base = self.ctx.base.dps
        if base is None:
            return None
        if option is None or option.breakdown.d_dps is None:
            return base
        return base * (1.0 + option.breakdown.d_dps)

    def _stats_json(self, stats: dict[str, float | None]) -> dict[str, float | None]:
        return {k: stats[k] for k in _ROUTE_STATS if k in stats}

    def _step_json(self, step: _Step, total: float) -> dict[str, Any]:
        option, cand = step.option, step.cand
        assert option is not None  # remeasure() leaves only measured steps
        return {
            "title": cand.option.title,
            # only a step that is the stored suggestion has one to point to
            "suggestion_key": cand.key if cand.exact else None,
            "parts": cand.parts,
            "cost": _cost_json(cand.option.cost),
            "total_cost_div": total,
            "stats": self._stats_json(option.stats),
            "value_u": option.value_u,
            "carry_dps": self._carry_dps(option),
            "goal": self._shares(option.stats),
        }

    def result(self) -> dict[str, Any]:
        steps: list[dict[str, Any]] = []
        total = 0.0
        for step in self.steps:
            total += step.cand.option.cost.div or 0.0
            steps.append(self._step_json(step, total))
        start = self._stats_json(self.ctx.base_stats)
        start["carry_dps"] = self._carry_dps(None)
        return {
            "steps": steps,
            "goal": self._shares(self.ctx.base_stats),
            "start": start,
            "not_reached": self.not_reached,
            "partial": self.partial,
        }


def build_route(runner: Runner) -> dict[str, Any] | None:
    """The route from the current build toward the goal (spec §4.4); None without a goal.

    Greedy: each round measures the best ``ROUTE_ROUND`` candidates on top of the route so
    far (the next ``ROUTE_ROUND`` when none of them is valid) and takes the best real gain
    (free steps first, then gain per div), until nothing gains ``MIN_VALUE`` or the limits
    (8 steps, 80 evaluations) are reached. A candidate with node switches gets the switches
    its state needs. A better item for a slot replaces the earlier step of that slot. The
    finished route is measured again step by step, so every stored number is one evaluation
    of all steps so far. A budget stop keeps the steps that were measured and marks the route
    partial. What was tried in the last state and did not work is listed with its reason.
    """
    if runner.ctx.goal_xml is None:
        return None
    builder = _RouteBuilder(runner)
    try:
        _unspent(runner)
        builder.cands = builder.candidates()
        builder.greedy(builder.cands)
    except _budget_error():
        builder.partial = True
        builder.cut = True
    builder.remeasure()
    builder.finish()
    if builder.partial:
        runner.note(NOTE_ROUTE_BUDGET)
    return builder.result()
