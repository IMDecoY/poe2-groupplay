"""Craft method comparison (spec K-4): several ways to reach one target, each priced.

For a target (base, item level, wanted mods with minimum tier) and optionally a pasted
current item, :func:`plan_methods` builds candidate methods, walks each one step by step on
the simulator (:mod:`poe2gp.craft_sim`, equal tier weights) with effects read from the rules
registry (:mod:`poe2gp.craft_rules`), prices the walk at the live prices passed in and ranks
the methods by expected cost.

Cost model (stated on the page as assumptions):

* a *retry* step (an Exalted Orb, a Chaos Orb ...) is repeated until it hits; every miss
  leaves a junk modifier that is removed with an Orb of Annulment (+ side omen), so a miss
  costs one extra fix. The risk that the fix removes a wanted modifier is not priced in.
* a *burn* step (a start that must hit, Fracturing Orb, Forgemark) ruins the item when it
  misses: the item is replaced and everything before the step is paid again. Forgemark
  allows one reforge per item, so it is a burn step.
* mean cost = expected cost of one item / chance that item comes through (Wald); p90 is
  sampled (seeded, reproducible) from the same step chances.

Ranking: cheapest expected cost first, methods with an unknown price after priced ones. A
method that uses an UNVERIFIED or CONFLICT rule is never recommended over a method with only
GAME / CONFIRMED / LIKELY rules that costs at most 25% more (the clean one moves up).

Pure module: prices are passed in, no I/O.
"""

from __future__ import annotations

import logging
import math
import random
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Protocol

from poe2gp import craft_sim
from poe2gp.craft_data import Base, CraftData
from poe2gp.craft_effects import (
    LABEL_RANK,
    effective_rule,
    find_omen,
    game_text,
    rule_for_currency,
    rule_label,
    side_omen,
    worst_label,
)
from poe2gp.craft_plan import (
    SIDES,
    Ctx,
    Goal,
    PlanState,
    Target,
    desecrated_pool_fn,
    item_family,
    make_ctx,
    sim_inputs,
    step_probability,
    tier_ok,
    validate_targets,
)
from poe2gp.craft_rules import FORGEMARK_RULES, RULE_BY_NAME, Rule
from poe2gp.prices import price_by_name

logger = logging.getLogger(__name__)

ASSUMPTION_TEXTS = (
    "Every eligible modifier tier is equally likely: GGG publishes no modifier weights, so "
    "these chances are estimates, not exact odds.",
    "Quality per currency use is unknown in 1.0 and not modelled.",
    "Forgemark materials have no market price; those methods are ranked after priced ones "
    "and show the gold cost when it is known.",
    "Junk that lands is removed with an Orb of Annulment (+ side omen) at its price. Free "
    "slots are shared across the whole method: junk left by one step is not free for the next.",
    "A step that can remove a wanted modifier (Annulment, Chaos, essences that remove) is "
    "priced for that chance at the full cost of getting the modifier back: after an Annulment "
    "an Exalted add including its own Annulment fixes, after a Chaos or essence replacement "
    "(the side stays full) the Chaos step again, repeated until the count is back "
    "(a walk that can lose again, simulated per level).",
    "A plain desecration bone reveals the item's normal modifiers plus the desecrated ones "
    "for its item class (pool rule label LIKELY); the 3-option reveal is unverified.",
    "Where a method needs an Alchemy hit, the chance is a simulator sample (a few points of "
    "sampling noise).",
)
CHEAPER_BADGE_MARGIN = 1.25  # a clean method within +25% beats a badged cheaper one
# Spec K-4: only labels backed by game text count as clean; LIKELY / UNVERIFIED / CONFLICT
# rules put a badge on the method and lose to a clean one within the margin.
CLEAN_LABELS = frozenset({"GAME", "CONFIRMED"})
_REMOVAL_KINDS = frozenset({"remove", "remove_add", "essence"})
_EXALTS = ("Exalted Orb", "Greater Exalted Orb", "Perfect Exalted Orb")
_SAFE_PREMIUM = 2.0  # Omen of Light is taken unless the side omen costs under half as much
_MAX_LOSS = 0.99  # a repeat-on-loss step is priced as if at most this likely to lose
_MAX_REPEATS = 1000  # cap on sampled repeats of a repeat-on-loss step
_MAX_WALK_USES = 100_000
_UNPRICED_RESTORE_ATTEMPTS = 20.0  # when re-adding a lost modifier cannot be simulated
_JUNK_PREFIX = "junk:"
_MAX_STEPS = 14
_MAX_BRANCHES = 10_000_000


# --------------------------------------------------------------------------- public model


class BuyLike(Protocol):
    """A priced listing from the buy-finished search (batch K-B4)."""

    name: str
    price_div: float | None
    complete: bool


@dataclass(frozen=True)
class BuyOption:
    """A real listing to buy instead of crafting."""

    name: str
    price_div: float | None
    url: str = ""
    note: str = ""
    complete: bool = True  # False: a partial / unmapped listing, shown but never ranked


@dataclass(frozen=True)
class RuleInfo:
    """A rule a step uses, with the label and the game text the data holds for it."""

    name: str
    label: str
    text: str


@dataclass(frozen=True)
class MethodStep:
    """One step: its rules, chance per use, expected uses and price per use."""

    title: str
    rules: tuple[RuleInfo, ...]
    p: float  # chance one use does what the step needs
    attempts: float  # expected uses = 1 / p
    cost_div: float | None  # price of one use (currencies + omens); None = a price is unknown
    label: str  # worst label among its rules
    burn: bool  # a miss ruins the item (replace it) instead of repeating the step
    uses: tuple[tuple[str, int, float | None], ...] = ()  # (currency, qty, unit price) per use
    fix_uses: tuple[tuple[str, int, float | None], ...] = ()  # per miss of a retry step
    missing_prices: tuple[str, ...] = ()
    gold_cost: int | None = None
    result_fractured: bool = False
    note: str = ""
    tolerance: int = 0  # junk modifiers the item can hold before a miss must be fixed
    once: bool = False  # one use, then restore what a miss lost (a lost modifier is no retry)
    p_loss: float = 0.0  # chance one use removes a wanted modifier
    restore: MethodStep | None = None  # the step that gets a lost wanted modifier back
    eff_uses: float = 0.0  # retry steps that can lose progress: expected uses, losses included
    walk: tuple[tuple[float, float], ...] = ()  # per level (p up, q down) of that walk
    repeat_on_loss: bool = False  # the restore refills the slot this step freed: use it again


@dataclass(frozen=True)
class MethodCurrency:
    """Expected use of one currency over the whole method."""

    name: str
    expected_qty: float
    price_div: float | None


@dataclass(frozen=True)
class Method:
    """One way to reach the target, with its chances, cost, labels and notes."""

    key: str
    name: str
    kind: str  # essence_exalt | alchemy_chaos | desecration | perfect_essence | forgemark |
    # fracture | buy
    steps: tuple[MethodStep, ...]
    item_chance: float  # chance one item gets through every burn step
    attempts: float  # expected items used = 1 / item_chance
    cost_mean: float | None  # divines; None while a price is unknown
    cost_p90: float | None
    cost_known: float  # priced part of the mean (a lower bound when a price is unknown)
    price_unknown: bool
    missing_prices: tuple[str, ...]
    currencies: tuple[MethodCurrency, ...]
    labels: tuple[str, ...]  # distinct labels of every rule involved, worst first
    badge: str | None  # "UNVERIFIED" / "CONFLICT" when the worst label is not clean
    result_fractured: bool
    notes: tuple[str, ...]
    buy: BuyOption | None = None
    recommended: bool = False
    cost_mean_ex: float | None = None  # exalted, when exalted_per_divine is known
    cost_p90_ex: float | None = None
    bases: float | None = None  # expected bases used when the base price is not included


@dataclass(frozen=True)
class MethodPlan:
    """Ranked methods; the first one is the recommendation."""

    methods: tuple[Method, ...]
    skipped: tuple[tuple[str, str], ...]  # (method, why it does not apply)
    assumptions: tuple[str, ...]
    errors: tuple[str, ...]
    data_version: str

    @property
    def recommended(self) -> Method | None:
        return self.methods[0] if self.methods and self.methods[0].recommended else None


# --------------------------------------------------------------------------- path builder


def _unit_price(prices: Mapping[str, float], name: str) -> float | None:
    return price_by_name(prices, name)


def _info(data: CraftData, name: str) -> RuleInfo | None:
    rule = rule_for_currency(name)
    if rule is None:
        return None
    return RuleInfo(name, rule_label(data, rule), game_text(data, name))


class _Path:
    """One method under construction: the simulator state, the goal and the steps taken.

    ``ok`` turns False (with ``why``) as soon as a step cannot be taken, e.g. no wanted mod
    can roll or no slot can be freed; the method is then reported as not applicable."""

    def __init__(
        self,
        ctx: Ctx,
        state: PlanState,
        targets: Sequence[Target],
        prices: Mapping[str, float],
    ) -> None:
        self.ctx = ctx
        self.targets = list(targets)
        self.prices = prices
        self.sim, self.goal = sim_inputs(ctx, state, targets)
        self.steps: list[MethodStep] = []
        self.notes: list[str] = []
        self.ok = True
        self.why = ""
        self.junk = 0
        # Whittling needs every modifier's level: only a pasted item with known levels
        self.levels_known = (
            state.tiers_known
            and not state.unresolved
            and all(m.level is not None for m in state.mods if m.kind in ("normal", "crafted"))
        )
        self.pool = desecrated_pool_fn(ctx.data)

    # ---- state helpers

    def fail(self, why: str) -> bool:
        if self.ok:
            self.ok = False
            self.why = why
        return False

    def missing(self, sim: craft_sim.ItemState | None = None) -> list[int]:
        placed = {m.mod_id for m in (sim or self.sim).mods}
        return [i for i, ids in enumerate(self.goal.ids) if not ids & placed]

    def count(self, side: str, sim: craft_sim.ItemState | None = None) -> int:
        return sum(1 for m in (sim or self.sim).mods if m.side == side)

    def room(self, side: str, sim: craft_sim.ItemState | None = None) -> int:
        return 3 - self.count(side, sim)

    def junk_mods(
        self, side: str, sim: craft_sim.ItemState | None = None
    ) -> list[craft_sim.PlacedMod]:
        wanted = set().union(*self.goal.ids) if self.goal.ids else set()
        return [
            m
            for m in (sim or self.sim).mods
            if m.side == side and not m.fractured and m.mod_id not in wanted
        ]

    def add_junk(self, side: str, n: int = 1) -> None:
        mods = list(self.sim.mods)
        for _ in range(n):
            self.junk += 1
            mods.append(
                craft_sim.PlacedMod(
                    f"{_JUNK_PREFIX}{self.junk}",
                    side,
                    max(1, self.sim.ilvl // 2),
                    (f"{_JUNK_PREFIX}{self.junk}",),
                )
            )
        self.sim = replace(self.sim, mods=tuple(mods))

    # ---- step recording

    def _rule(
        self, currency: str, omens: Sequence[str], guaranteed: str | None = None
    ) -> Rule | None:
        base = rule_for_currency(currency)
        if base is None:
            return None
        try:
            return effective_rule(
                base, tuple(RULE_BY_NAME[o] for o in omens), guaranteed=guaranteed
            )
        except (KeyError, ValueError) as exc:
            logger.info("no effective rule for %s + %s: %s", currency, omens, exc)
            return None

    def _make_step(
        self,
        currency: str,
        omens: Sequence[str],
        p: float,
        *,
        burn: bool = False,
        fix: Sequence[str] = (),
        result_fractured: bool = False,
        note: str = "",
        extra_labels: Sequence[str] = (),
        tolerance: int = 0,
        once: bool = False,
        p_loss: float = 0.0,
        restore: MethodStep | None = None,
        eff_uses: float = 0.0,
        walk: tuple[tuple[float, float], ...] = (),
        repeat_on_loss: bool = False,
    ) -> MethodStep:
        names = [currency, *omens]
        infos = [i for i in (_info(self.ctx.data, n) for n in names) if i is not None]
        uses = tuple((n, 1, _unit_price(self.prices, n)) for n in names)
        fix_uses = tuple((n, 1, _unit_price(self.prices, n)) for n in fix)
        priced = (*uses, *fix_uses)
        missing = [n for n, _q, price in priced if price is None]
        if restore is not None and p_loss > 0:
            missing += list(restore.missing_prices)
        step_missing = tuple(n for n, _q, price in uses if price is None)
        cost = None if step_missing else sum(price or 0.0 for _n, _q, price in uses)
        rule = rule_for_currency(currency)
        gold = rule.params.get("gold_cost") if rule is not None else None
        label = worst_label([i.label for i in infos] + list(extra_labels))
        if p_loss > 0.0005:
            if restore is not None:
                how = f"priced at the full cost of getting it back with {restore.title}"
            else:
                how = (
                    f"the loss is walked back with this same step: ~{eff_uses:.1f} uses in all"
                    if eff_uses
                    else "priced as re-adding it"
                )
            if repeat_on_loss:
                how += "; the re-add refills the freed slot, so the Annulment is repeated"
                if p_loss >= _MAX_LOSS:
                    how += " (nearly every removal hits a wanted modifier: cost capped)"
            note = (
                f"{note} Chance to remove a wanted modifier: {p_loss * 100:.1f}% ({how}).".strip()
            )
        attempts = 1.0 if once else (eff_uses or (1 / p if p > 0 else math.inf))
        return MethodStep(
            title=" + ".join(names),
            rules=tuple(infos),
            p=p,
            attempts=attempts,
            cost_div=cost,
            label=label,
            burn=burn,
            uses=uses,
            fix_uses=fix_uses,
            missing_prices=tuple(dict.fromkeys(missing)),
            gold_cost=int(gold) if isinstance(gold, (int, float)) else None,
            result_fractured=result_fractured,
            note=note,
            tolerance=tolerance,
            once=once,
            p_loss=p_loss,
            restore=restore if p_loss > 0 else None,
            eff_uses=eff_uses,
            walk=walk,
            repeat_on_loss=repeat_on_loss and p_loss > 0,
        )

    def _record(self, currency: str, omens: Sequence[str], p: float, **kw) -> None:  # type: ignore[no-untyped-def]
        self.steps.append(self._make_step(currency, omens, p, **kw))

    def _wanted_placed(self, sim: craft_sim.ItemState) -> list[craft_sim.PlacedMod]:
        wanted = set().union(*self.goal.ids) if self.goal.ids else set()
        return [m for m in sim.mods if m.mod_id in wanted and not m.fractured]

    def _p_loss(self, view: craft_sim.ItemState, rule: Rule) -> float:
        """Chance one use of a removing rule takes away a wanted modifier already on the item."""
        if rule.kind not in _REMOVAL_KINDS:
            return 0.0
        placed = {m.mod_id for m in self._wanted_placed(view)}
        if not placed:
            return 0.0

        def lost(st: craft_sim.ItemState) -> bool:
            return not placed <= {m.mod_id for m in st.mods}

        try:
            return float(
                craft_sim.p_success(view, rule, lost, self.ctx.sim_data, desecrated_pool=self.pool)
            )
        except (craft_sim.NotModelled, craft_sim.TooManyBranches) as exc:
            logger.info("loss chance of %s not modelled: %s", rule.name, exc)
            return 0.0

    def _junked(
        self, sim: craft_sim.ItemState, lost: Sequence[craft_sim.PlacedMod], tag: str
    ) -> craft_sim.ItemState:
        """``sim`` with the ``lost`` modifiers swapped for junk of the same side (what a Chaos
        loss leaves behind: the side stays full)."""
        gone = {id(m) for m in lost}
        mods = [m for m in sim.mods if id(m) not in gone]
        for i, m in enumerate(lost):
            jid = f"{_JUNK_PREFIX}{tag}{i}"
            mods.append(craft_sim.PlacedMod(jid, m.side, max(1, sim.ilvl // 2), (jid,)))
        return replace(sim, mods=tuple(mods))

    def _p_down(self, view: craft_sim.ItemState, rule: Rule, goal: Goal | None = None) -> float:
        """Chance one use leaves fewer wanted targets than before."""
        goal = goal or self.goal
        before = goal.count(view)

        def fewer(st: craft_sim.ItemState) -> bool:
            return goal.count(st) < before

        try:
            return float(
                craft_sim.p_success(view, rule, fewer, self.ctx.sim_data, desecrated_pool=self.pool)
            )
        except (craft_sim.NotModelled, craft_sim.TooManyBranches) as exc:
            logger.info("down-chance of %s not modelled: %s", rule.name, exc)
            return 0.0

    def _lossable(self, view: craft_sim.ItemState, rule: Rule) -> list[craft_sim.PlacedMod]:
        side = rule.params.get("remove_side") or rule.params.get("side")
        return [m for m in self._wanted_placed(view) if side is None or m.side == side]

    def _chain_uses(
        self, view: craft_sim.ItemState, rule: Rule, goal: Goal | None = None
    ) -> tuple[float, tuple[tuple[float, float], ...]]:
        """Expected uses of a retry step that can also lose progress, to net one more wanted
        modifier, and the walk's per-level (p up, q down). A walk over the number of wanted
        mods on the item: at each level the use goes up with ``p``, down with ``q`` (a wanted
        mod swapped for junk) and otherwise stays; ``D_j = (1 + q_j D_{j-1}) / p_j`` is the
        expected uses from level j to j+1, with the lower levels simulated by swapping wanted
        mods for junk. ``inf`` when a level cannot go up."""
        goal = goal or self.goal
        lossable = self._lossable(view, rule)
        top = len(lossable)
        depth = 0.0
        levels: list[tuple[float, float]] = []
        for level in range(top + 1):
            state = self._junked(view, lossable[: top - level], "walk") if top > level else view
            p = step_probability(self.ctx, state, goal, rule, mode="gain")
            if not p:
                return math.inf, ()
            q = self._p_down(state, rule, goal) if level > 0 else 0.0
            levels.append((p, q))
            depth = (1 + q * depth) / p
        return depth, tuple(levels)

    def _loss_data(
        self, view: craft_sim.ItemState, rule: Rule, *, once: bool
    ) -> tuple[float, float, MethodStep | None, tuple[tuple[float, float], ...]]:
        """(chance to remove a wanted mod, expected uses incl. walking losses back, the step
        that restores a lost mod, the walk's levels). A once-step restores; a retry step
        walks back itself."""
        p_loss = self._p_loss(view, rule)
        if not p_loss:
            return 0.0, 0.0, None, ()
        if once:
            return p_loss, 0.0, self._restore_step(view, rule), ()
        uses, walk = self._chain_uses(view, rule)
        return p_loss, uses, None, walk

    def _restore_step(self, view: craft_sim.ItemState, rule: Rule) -> MethodStep:
        """The step that gets a lost wanted modifier back, priced in full (its own fixes too).
        After an Annulment the side has a free slot: an Exalted add. After a Chaos / essence
        replacement the side is still full: a Chaos step (with its own walk)."""
        lost = next(iter(self._lossable(view, rule)), None)
        cands: list[MethodStep] = []
        if lost is not None:
            # only a hit on the lost target counts: landing a still-missing one is no restore
            only = Goal([ids for ids in self.goal.ids if lost.mod_id in ids])
            if rule.kind == "remove":
                gone = replace(view, mods=tuple(m for m in view.mods if m is not lost))
                cands = [c[3] for c in self._exalt_cands(gone, {lost.side}, only)]
            else:
                gone = self._junked(view, [lost], "lost")
                cands = [step for _o, step in self._chaos_cands(gone, {lost.side}, only)]
        if not cands:
            logger.info("cannot simulate re-adding a lost modifier; using a rough guess")
            return self._make_step("Exalted Orb", (), 1 / _UNPRICED_RESTORE_ATTEMPTS)
        return min(cands, key=lambda st: (bool(st.missing_prices), _expected_step(st, 0.0)[0]))

    def _exalt_cands(
        self, view: craft_sim.ItemState, wanted_sides: set[str], goal: Goal | None = None
    ) -> list[tuple[str, list[str], list[str], MethodStep]]:
        """Exalted / Greater / Perfect Exalted add steps on ``view`` as full steps (uses, the
        Annulment fixes for misses, junk tolerance) so they compare by real expected cost."""
        both = all(self.room(s, view) > 0 for s in SIDES)
        out = []
        for currency in _EXALTS:
            if rule_for_currency(currency) is None:
                continue
            omens: list[str] = []
            if both and len(wanted_sides) == 1:
                omen = side_omen(currency, next(iter(wanted_sides)))
                if omen is not None:
                    omens.append(omen.name)
            reach = [
                s for s in SIDES if self.room(s, view) > 0 and (not omens or s in wanted_sides)
            ]
            rule = self._rule(currency, omens)
            p = step_probability(self.ctx, view, goal or self.goal, rule) if rule else None
            if not p:
                continue
            step = self._make_step(
                currency,
                omens,
                p,
                fix=self._fix_for(reach if omens else SIDES),
                tolerance=self.tolerance(reach, view),
            )
            out.append((currency, omens, reach, step))
        return out

    def _chaos_cands(
        self, view: craft_sim.ItemState, sides: Iterable[str], goal: Goal | None = None
    ) -> list[tuple[list[str], MethodStep]]:
        """Chaos steps (with Erasure on a side, or Whittling) that can free a slot on one of
        ``sides`` of ``view``; each carries its loss walk."""
        chaos = "Chaos Orb"
        omen_sets: list[list[str]] = []
        for side in sides:
            if not self.junk_mods(side, view):
                continue
            other_removable = any(not m.fractured for m in view.mods if m.side != side)
            omen = side_omen(chaos, side) if other_removable else None
            omen_sets.append([omen.name] if omen is not None else [])
        loose = [m for m in view.mods if not m.fractured]
        if self.levels_known and loose:
            lowest = min(m.level for m in loose)
            low = [m for m in loose if m.level == lowest]
            wanted = set().union(*self.goal.ids)
            if low and all(m.mod_id not in wanted for m in low):
                whittle = find_omen(chaos, lowest_level=True)
                if whittle is not None:
                    omen_sets.append([whittle.name])
        out = []
        for omens in omen_sets:
            rule = self._rule(chaos, omens)
            p = step_probability(self.ctx, view, goal or self.goal, rule) if rule else None
            if not p:
                continue
            p_loss = self._p_loss(view, rule)
            eff, walk = 0.0, ()
            if p_loss:
                eff, walk = self._chain_uses(view, rule, goal)
                if math.isinf(eff):
                    continue
            out.append(
                (omens, self._make_step(chaos, omens, p, p_loss=p_loss, eff_uses=eff, walk=walk))
            )
        return out

    def _absorbed(self) -> float:
        """Junk the steps taken so far leave on the item (expected), for comparing candidates
        the way the cost model will price them."""
        absorbed = 0.0
        for st in self.steps:
            _cost, _qty, absorbed = _expected_step(st, absorbed)
        return absorbed

    def _fix_for(self, sides: Iterable[str]) -> tuple[str, ...]:
        """Annulment (+ side omen when the miss can only land on one side)."""
        sides = list(sides)
        names = ["Orb of Annulment"]
        if len(sides) == 1:
            omen = side_omen("Orb of Annulment", sides[0])
            if omen is not None:
                names.append(omen.name)
        return tuple(names)

    def _best_outcome(self, sim: craft_sim.ItemState, rule: Rule, ok) -> craft_sim.ItemState | None:
        try:
            outs = craft_sim.outcomes(
                sim,
                rule,
                self.ctx.sim_data,
                desecrated_pool=self.pool,
                max_branches=_MAX_BRANCHES,
                goal=ok,  # a desecration then shows the goal mod the player would pick
            )
        except craft_sim.NotModelled:
            return None
        except craft_sim.TooManyBranches:
            # a wide add (Alchemy on a real pool) is not enumerable: one seeded sample
            outs = craft_sim.outcomes(
                sim,
                rule,
                self.ctx.sim_data,
                desecrated_pool=self.pool,
                goal=ok,
                rng=random.Random(1),
            )
        good = [(p, st) for p, st in outs if ok(st)]
        if not good:
            return None
        return max(good, key=lambda c: c[0])[1]

    # ---- steps

    def apply(
        self,
        currency: str,
        omens: Sequence[str] = (),
        *,
        guaranteed: str | None = None,
        mode: str = "gain",
        burn: bool = False,
        fix: Sequence[str] = (),
        success=None,
        params: Mapping[str, object] | None = None,
        result_fractured: bool = False,
        note: str = "",
        extra_labels: Sequence[str] = (),
        tolerance: int = 0,
        dry: bool = False,
        once: bool = False,
    ) -> float | None:
        """Take one step: chance from the simulator, state advanced to its most likely
        successful outcome. Returns the chance (None and ``fail`` when it cannot be taken).
        With ``dry`` only the chance is computed."""
        if not self.ok:
            return None
        rule = self._rule(currency, omens, guaranteed)
        if rule is None:
            if not dry:
                self.fail(f"no rule for {currency}")
            return None
        if params:  # e.g. the mods a Forgemark marks
            rule = replace(rule, params=MappingProxyType({**rule.params, **params}))
        view = self.sim
        p = step_probability(self.ctx, view, self.goal, rule, mode=mode, success=success)
        if p is None or p <= 0:
            if not dry:
                self.fail(f"{currency} cannot land a wanted modifier here")
            return None
        if dry:
            return p
        before = self.goal.count(view)

        def good(st: craft_sim.ItemState) -> bool:
            if success is not None:
                return bool(success(st))
            n = self.goal.count(st)
            return n > before if mode == "gain" else n >= before

        new = self._best_outcome(view, rule, good)
        if new is None:
            self.fail(f"{currency}: no matching outcome")
            return None
        p_loss, eff_uses, restore, walk = self._loss_data(view, rule, once=once)
        if math.isinf(eff_uses):
            self.fail(f"{currency}: losing a wanted modifier cannot be walked back")
            return None
        self.sim = new
        self._record(
            currency,
            omens,
            p,
            burn=burn,
            fix=fix,
            result_fractured=result_fractured,
            note=note,
            extra_labels=extra_labels,
            tolerance=tolerance,
            once=once,
            p_loss=p_loss,
            restore=restore,
            eff_uses=eff_uses,
            walk=walk,
            repeat_on_loss=once and rule.kind == "remove",
        )
        return p

    def manual(self, currency: str, omens: Sequence[str], note: str, *, burn: bool = False) -> None:
        """A step that always works (Transmutation/Alchemy start): no chance to simulate."""
        self._record(currency, omens, 1.0, burn=burn, note=note)

    # ---- composite moves

    def exalt(self, wanted_sides: set[str]) -> bool:
        """One add step: the cheapest of Exalted / Greater / Perfect Exalted Orb by FULL
        expected cost per hit (uses plus the Annulment fixes its misses need, which dominate
        at real prices), with a side omen when one side is wanted and both have room."""
        cands = self._exalt_cands(self.sim, wanted_sides)
        if not cands:
            return self.fail("no add currency can land a wanted modifier here")
        absorbed = self._absorbed()
        currency, omens, reach, step = min(
            cands, key=lambda c: (bool(c[3].missing_prices), _expected_step(c[3], absorbed)[0])
        )
        return (
            self.apply(
                currency,
                omens,
                fix=self._fix_for(reach if omens else SIDES),
                tolerance=self.tolerance(reach),
            )
            is not None
        )

    def tolerance(self, reach: Sequence[str], sim: craft_sim.ItemState | None = None) -> int:
        """Junk mods the sides an add can land on may take without blocking a missing target:
        free slots there minus the targets still missing there."""
        free = sum(self.room(s, sim) for s in reach)
        need = sum(1 for i in self.missing(sim) if self.targets[i].side in reach)
        return max(0, free - need)

    def cleanup(self, sides: set[str]) -> bool:
        """Free a slot on a wanted side by replacing junk: Chaos + Erasure, or Chaos +
        Whittling when the lowest-level modifier is junk. The cheaper of the two by full
        expected cost (a Chaos that can swap out a wanted modifier pays for walking back)."""
        cands = self._chaos_cands(self.sim, sides)
        if not cands:
            return self.fail("no junk modifier to replace on the side that needs room")
        absorbed = self._absorbed()
        omens, _step = min(
            cands,
            key=lambda c: (bool(c[1].missing_prices), _expected_step(c[1], absorbed)[0], -c[1].p),
        )
        return self.apply("Chaos Orb", omens) is not None

    def fill(self, skip: frozenset[int] = frozenset(), *, allow_chaos: bool = True) -> bool:
        """Add every missing target (except ``skip``) with Exalted Orbs and, when a wanted
        side is full, replace junk with Chaos steps."""
        for _ in range(_MAX_STEPS):
            if not self.ok:
                return False
            miss = [i for i in self.missing() if i not in skip]
            if not miss:
                return True
            sides = {self.targets[i].side for i in miss}
            if any(self.room(s) > 0 for s in sides):
                self.exalt({s for s in sides if self.room(s) > 0})
            elif not allow_chaos:
                return self.fail("no free slot on the side that still needs a modifier")
            else:
                self.cleanup(sides)
        return self.fail("more steps than the planner follows")

    def ensure_room(self, side: str) -> bool:
        """Free one slot on ``side`` with an Annulment (+ omen) when it is full."""
        if self.room(side) > 0:
            return True
        if not self.junk_mods(side):
            return self.fail(f"the {side} side is full of wanted or locked modifiers")
        omen = side_omen("Orb of Annulment", side)
        other = any(not m.fractured for m in self.sim.mods if m.side != side)
        omens = [omen.name] if omen is not None and other else []
        # the simulated outcome already removed one junk modifier: that is the freed slot
        return self.apply("Orb of Annulment", omens, mode="keep", once=True) is not None

    # ---- preludes (start of the item)

    def start_alchemy(self) -> bool:
        """Normal item -> rare with 4 random mods (treated as junk). When every missing
        target is on one side the omen puts the maximum number of mods on the other side."""
        rarity = self.sim.rarity
        if rarity == "rare":
            return True
        if rarity == "magic":
            self.manual(
                "Regal Orb",
                (),
                "The random modifier the Regal adds is treated as junk.",
            )
            self.sim = replace(self.sim, rarity="rare")
            self.add_junk(self._junk_side(), 1)
            return True
        wanted = {self.targets[i].side for i in self.missing()}
        omens: list[str] = []
        split = {"prefix": 2, "suffix": 2}
        if len(wanted) == 1:
            side = next(iter(wanted))
            other = "suffix" if side == "prefix" else "prefix"
            omen = find_omen("Orb of Alchemy", side=other, max_side=True)
            if omen is not None:
                omens.append(omen.name)
                split = {other: 3, side: 1}
        self.manual(
            "Orb of Alchemy",
            omens,
            "Its 4 random modifiers are treated as junk (a lucky target is a bonus).",
        )
        self.sim = replace(self.sim, rarity="rare")
        for side, n in split.items():
            self.add_junk(side, n)
        return True

    def _junk_side(self) -> str:
        """Side a random start modifier is assumed to land on: the side with fewer wanted
        targets (least harmful), the side with more room on a tie."""
        wanted = [self.targets[i].side for i in self.missing()]
        return min(SIDES, key=lambda s: (wanted.count(s), -self.room(s)))

    def start_essence(self) -> bool:
        """Normal/magic item + a magic-item essence that grants a missing target."""
        if self.sim.rarity == "rare":
            return self.fail("the item is already rare: an essence start does not apply")
        opts = []
        for opt in self.ctx.ess:
            if opt.effect.applies_to != "magic":
                continue
            for i in self.missing():
                t = self.targets[i]
                if (t.side, t.family_type) == (opt.side, opt.family_type) and tier_ok(
                    t.min_tier, opt.tier
                ):
                    opts.append(opt)
        if not opts:
            return self.fail("no essence grants a wanted modifier on a magic item")

        # the cheapest essence that still meets the tier asked for; unpriced ones last
        def essence_key(o):  # type: ignore[no-untyped-def]
            price = _unit_price(self.prices, o.effect.currency)
            return (price is None, price or 0.0, -o.mod.level)

        opt = min(opts, key=essence_key)
        if self.sim.rarity == "normal":
            self.manual(
                "Orb of Transmutation",
                (),
                "The random first modifier stays as junk if it is not a target; a bad start "
                "burns the base (there is no Orb of Alteration).",
            )
            self.sim = replace(self.sim, rarity="magic")
            self.add_junk(self._junk_side(), 1)
        return self.apply(opt.effect.currency, (), guaranteed=opt.mod.id) is not None


# --------------------------------------------------------------------------- cost model


def _geom(p: float, rng: random.Random) -> int:
    """Uses until the first success of a step with chance ``p``."""
    if p >= 1.0:
        return 1
    if p <= 0.0:
        return 10_000
    u = max(rng.random(), 1e-12)
    return max(1, math.floor(math.log(u) / math.log1p(-p)) + 1)


@dataclass(frozen=True)
class _Cost:
    item_chance: float
    mean: float
    p90: float
    known: float
    unknown: bool
    quantities: dict[str, float]


def _use_cost(uses: Sequence[tuple[str, int, float | None]]) -> float:
    return sum(q * (price or 0.0) for _n, q, price in uses)


def _misses_beyond(p: float, free: float) -> float:
    """Expected misses (before the first success, chance ``p`` per use) that do not fit into
    ``free`` junk slots: E[max(0, M - free)], interpolated between whole slots."""
    q = 1.0 - p
    lo = math.floor(free)
    frac = free - lo

    def at(n: int) -> float:
        return q ** (n + 1) / p

    return at(lo) * (1 - frac) + at(lo + 1) * frac


def _expected_step(st: MethodStep, absorbed: float) -> tuple[float, dict[str, float], float]:
    """(expected cost, expected currency uses, new junk absorbed) of one pass over a step.

    ``absorbed`` is the junk earlier steps already left on the item: it shrinks the free
    slots this step may fill with misses before a fix is needed. A step that can lose a
    wanted modifier pays the FULL expected cost of the step that gets it back (its own
    fixes included); a retry step that can lose progress counts the uses of its walk."""
    qty: dict[str, float] = {}

    def add(uses: Sequence[tuple[str, int, float | None]], times: float) -> None:
        for name, q, _pr in uses:
            qty[name] = qty.get(name, 0.0) + times * q

    if st.burn:
        add(st.uses, 1.0)
        return _use_cost(st.uses), qty, absorbed
    if st.once:
        # one use; a loss pays the full restore. When the restore refills the slot this step
        # freed (Annulment then Exalt) the use is repeated: E = (A + p R) / (1 - p).
        p_loss = min(st.p_loss, _MAX_LOSS) if st.repeat_on_loss else st.p_loss
        scale = 1 / (1 - p_loss) if st.repeat_on_loss else 1.0
        add(st.uses, scale)
        cost = _use_cost(st.uses) * scale
        if st.restore is not None and p_loss:
            r_cost, r_qty, _ = _expected_step(st.restore, 0.0)
            cost += p_loss * r_cost * scale
            for name, q in r_qty.items():
                qty[name] = qty.get(name, 0.0) + p_loss * q * scale
        return cost, qty, absorbed
    uses_n = st.eff_uses or 1 / st.p
    p_eff = 1 / uses_n
    free = max(0.0, st.tolerance - absorbed)
    beyond = _misses_beyond(p_eff, free)
    add(st.uses, uses_n)
    add(st.fix_uses, beyond)
    cost = _use_cost(st.uses) * uses_n + _use_cost(st.fix_uses) * beyond
    return cost, qty, absorbed + max(0.0, uses_n - 1 - beyond)


def _walk_uses(walk: Sequence[tuple[float, float]], rng: random.Random) -> int:
    """Uses of one sampled pass of the birth-death walk (``walk[j]`` = (p up, q down) at level
    j, start at the top level, done when it steps above it): the real tail, not a geometric
    with the same mean."""
    top = len(walk) - 1
    level = top
    uses = 0
    while uses < _MAX_WALK_USES:
        uses += 1
        p, q = walk[level]
        r = rng.random()
        if r < p:
            level += 1
            if level > top:
                return uses
        elif r < p + q and level > 0:
            level -= 1
    return uses


def _sample_step(st: MethodStep, rng: random.Random, junk: int) -> tuple[float, bool, int]:
    """One sampled pass over a step: (cost, item survived, junk left on the item)."""
    use = _use_cost(st.uses)
    if st.burn:
        return use, rng.random() < st.p, junk
    if st.once:
        p_loss = min(st.p_loss, _MAX_LOSS) if st.repeat_on_loss else st.p_loss
        total = 0.0
        for _ in range(_MAX_REPEATS):
            total += use
            if st.restore is None or rng.random() >= p_loss:
                break
            total += _sample_step(st.restore, rng, 0)[0]
            if not st.repeat_on_loss:
                break
        return total, True, junk
    k = _walk_uses(st.walk, rng) if st.walk else _geom(1 / (st.eff_uses or 1 / st.p), rng)
    misses = k - 1
    room = max(0, st.tolerance - junk)
    fixes = max(0, misses - room)
    kept = min(misses, room)
    return k * use + fixes * _use_cost(st.fix_uses), True, junk + kept


def _cost_model(
    steps: Sequence[MethodStep],
    item_price: float,
    *,
    n: int = 2000,
    seed: int = 1,
) -> _Cost:
    """Mean and p90 cost of a method from its step chances and per-use prices.

    A missing price counts as 0 here (``known`` = priced part, a lower bound); the caller
    reports the method as "price unknown". The mean is analytic (Wald: expected cost of an
    item / chance it comes through); the p90 samples whole items, failed ones included."""
    reach = 1.0
    absorbed = 0.0
    e_att = item_price
    item_chance = 1.0
    qty: dict[str, float] = {}
    for st in steps:
        cost, uses, absorbed = _expected_step(st, absorbed)
        e_att += reach * cost
        for name, q in uses.items():
            qty[name] = qty.get(name, 0.0) + reach * q
        if st.burn:
            reach *= st.p
            item_chance *= st.p
    mean = e_att / item_chance
    qty = {k: v / item_chance for k, v in qty.items()}
    rng = random.Random(seed)
    totals: list[float] = []
    for _ in range(n):
        total = 0.0
        for _attempt in range(10_000):
            total += item_price
            junk = 0
            alive = True
            for st in steps:
                cost, alive, junk = _sample_step(st, rng, junk)
                total += cost
                if not alive:
                    break
            if alive:
                break
        totals.append(total)
    totals.sort()
    p90 = totals[min(n - 1, int(0.9 * (n - 1)))]
    unknown = any(st.missing_prices for st in steps)
    return _Cost(item_chance, mean, p90, mean, unknown, qty)


def _finish(
    key: str,
    name: str,
    kind: str,
    path: _Path,
    prices: Mapping[str, float],
    item_price: float | None,
    epd: float | None,
    notes: Sequence[str],
    *,
    n: int,
    seed: int,
    show_bases: bool = False,
) -> Method:
    steps = tuple(path.steps)
    cost = _cost_model(steps, item_price or 0.0, n=n, seed=seed)
    missing = tuple(dict.fromkeys(m for st in steps for m in st.missing_prices))
    unknown = bool(missing)
    labels = tuple(
        sorted(
            {st.label for st in steps} | ({"GAME"} if not steps else set()),
            key=lambda lab: -LABEL_RANK[lab],
        )
    )
    worst = labels[0] if labels else "GAME"
    currencies = tuple(
        MethodCurrency(cname, q, _unit_price(prices, cname))
        for cname, q in sorted(cost.quantities.items())
    )
    mean = None if unknown else cost.mean
    p90 = None if unknown else cost.p90
    return Method(
        key=key,
        name=name,
        kind=kind,
        steps=steps,
        item_chance=cost.item_chance,
        attempts=1 / cost.item_chance,
        cost_mean=mean,
        cost_p90=p90,
        cost_known=cost.mean,
        price_unknown=unknown,
        missing_prices=missing,
        currencies=currencies,
        labels=labels,
        badge=None if worst in CLEAN_LABELS else worst,
        result_fractured=any(st.result_fractured for st in steps),
        notes=tuple(dict.fromkeys([*path.notes, *notes, *(s.note for s in steps if s.note)])),
        cost_mean_ex=mean * epd if mean is not None and epd else None,
        cost_p90_ex=p90 * epd if p90 is not None and epd else None,
        bases=1 / cost.item_chance if show_bases and item_price is None else None,
    )


# --------------------------------------------------------------------------- builders


def _m_essence_exalt(ctx, state, targets, prices):
    path = _Path(ctx, state, targets, prices)
    if state.rarity.lower() != "rare" and not path.start_essence():
        return path
    path.fill(allow_chaos=False)
    return path


def _m_alchemy_chaos(ctx, state, targets, prices):
    path = _Path(ctx, state, targets, prices)
    path.start_alchemy()
    path.fill(allow_chaos=True)
    return path


def _bone_rules(base: Base, ilvl: int) -> list[str]:
    """Every bone rule that fits the item class and level, for the planner to price: Gnawed
    caps the item level at 64 (cheap for low items), Ancient only reveals mods of level 40+
    (better odds for a high minimum tier), Preserved / Altered have no tier fact."""
    family = item_family(base.item_class)
    if family is None:
        return []
    labels = {"Weapon": "Jawbone", "Quiver": "Jawbone", "Armour": "Rib", "Jewel": "Cranium"}
    bone = labels.get(family, "Collarbone")
    out = []
    for tier in ("Gnawed", "Preserved", "Altered", "Ancient"):
        rule = RULE_BY_NAME.get(f"{tier} {bone}")
        if rule is None:
            continue
        cap = rule.params.get("max_ilvl")
        if cap is None or ilvl <= int(cap):
            out.append(rule.name)
    return out


def _m_desecration(ctx, state, targets, prices, *, echoes: bool, reserve: int, bone: str):
    path = _Path(ctx, state, targets, prices)
    path.start_alchemy()
    if reserve not in path.missing():
        path.fail("the reserved target is already on the item")
        return path
    path.fill(frozenset({reserve}), allow_chaos=True)
    if not path.ok:
        return path
    side = targets[reserve].side
    if not path.ensure_room(side):
        return path
    omens: list[str] = []
    both = all(path.room(s) > 0 for s in SIDES)
    if both:
        omen = side_omen(bone, side)
        if omen is not None:
            omens.append(omen.name)
    if echoes:
        echo = find_omen(bone, reroll_options=1)
        if echo is None:
            path.fail("no Abyssal Echoes omen in the rules")
            return path
        omens.append(echo.name)
    fix = path._fix_for([side])
    light = find_omen("Orb of Annulment", only_desecrated=True)
    if light is not None:
        # a desecration miss is a desecrated modifier: Omen of Light removes only those, so it
        # cannot hit a wanted modifier; take it unless the side omen is clearly cheaper
        with_light = ("Orb of Annulment", light.name)
        price_light = [_unit_price(path.prices, n) for n in with_light]
        price_side = [_unit_price(path.prices, n) for n in fix]
        if None not in price_side and None not in price_light:
            take_light = sum(price_light) <= _SAFE_PREMIUM * sum(price_side)  # type: ignore[arg-type]
        else:
            take_light = None not in price_light or None in price_side
        if take_light:
            fix = with_light
            path.notes.append(
                "A desecration miss is removed with an Annulment + Omen of Light (removes only "
                "desecrated modifiers)."
            )
    path.apply(bone, omens, fix=fix, tolerance=path.tolerance([side]))
    return path


def _m_perfect_essence(ctx, state, targets, prices, *, opt, sides: tuple[str | None, ...]):
    path = _Path(ctx, state, targets, prices)
    path.start_alchemy()
    i = next(
        (
            i
            for i in path.missing()
            if (targets[i].side, targets[i].family_type) == (opt.side, opt.family_type)
        ),
        None,
    )
    if i is None:
        path.fail("the essence's modifier is already on the item")
        return path
    best: tuple[float, str | None] | None = None
    for rem_side in sides:
        omens = []
        if rem_side is not None:
            om = side_omen(opt.effect.currency, rem_side)
            if om is None:
                continue
            omens = [om.name]
        p = path.apply(opt.effect.currency, omens, guaranteed=opt.mod.id, dry=True)
        if p and (best is None or p > best[0]):
            best = (p, rem_side)
    if best is None:
        path.fail("the essence cannot be added here (no free slot or the group is taken)")
        return path
    omens = []
    if best[1] is not None:
        om = side_omen(opt.effect.currency, best[1])
        omens = [om.name] if om is not None else []
    path.apply(opt.effect.currency, omens, guaranteed=opt.mod.id, once=opt.effect.removes_random)
    path.fill(allow_chaos=True)
    return path


def _m_forgemark(ctx, state, targets, prices, *, target_idx: int, rule: Rule):
    path = _Path(ctx, state, targets, prices)
    path.start_alchemy()
    side = targets[target_idx].side
    junk = path.junk_mods(side)
    if not junk:
        path.fail(f"no junk {side} modifier to mark")
        return path
    extra = ["CONFLICT"] if rule.params.get("tier_min_level") == 0 and state.ilvl > 64 else []
    path.apply(
        rule.name,
        (),
        params={"marked": [junk[0].mod_id]},
        burn=True,
        result_fractured=True,
        extra_labels=extra,
        note=(
            "Forgemark replaces the marked junk modifier with a new random fractured "
            "modifier of the same side (one reforge per item)."
            + (" Whether basic Forgemarks cap at item level 64 is disputed." if extra else "")
        ),
    )
    path.fill(allow_chaos=True)
    return path


def _forgemark_rules(base: Base) -> list[Rule]:
    family = item_family(base.item_class)
    return [r for r in FORGEMARK_RULES if family is not None and family in r.applies_to]


def _m_fracture(ctx, state, targets, prices, *, target_idx: int):
    path = _Path(ctx, state, targets, prices)
    ids = path.goal.ids[target_idx]
    if state.rarity.lower() == "magic":
        path.fail("a magic item has at most 2 modifiers; a Fracturing Orb needs 4")
        return path
    if state.rarity.lower() != "rare":
        # an Alchemy start must land the wanted modifier among its 4 (burn on a miss)
        sim = replace(path.sim, rarity="rare")
        p_hit = step_probability(ctx, path.sim, Goal([ids]), RULE_BY_NAME["Orb of Alchemy"])
        if not p_hit:
            path.fail("the wanted modifier cannot roll on this base")
            return path
        path.manual("Orb of Alchemy", (), "", burn=False)
        info = path.steps.pop()
        path.steps.append(
            replace(
                info,
                p=p_hit,
                attempts=1 / p_hit,
                burn=True,
                note=(
                    "The item is kept only if one of the 4 random modifiers is the wanted one "
                    "(simulator estimate over 4 draws, a few points of sampling noise)."
                ),
            )
        )
        eligible_mods = craft_sim.eligible(sim, ctx.sim_data)
        hits = [m for m, _w in eligible_mods if m.id in ids]
        pick = max(hits, key=lambda m: m.level)
        path.sim = replace(
            sim,
            mods=(craft_sim.PlacedMod(pick.id, pick.side, pick.level, tuple(pick.groups)),),
        )
        side = targets[target_idx].side
        other = "suffix" if side == "prefix" else "prefix"
        path.add_junk(side, 1)
        path.add_junk(other, 2)
    n_mods = sum(1 for m in path.sim.mods if not m.fractured and not m.desecrated)
    if n_mods < 4:
        path.fail("a Fracturing Orb needs at least 4 modifiers on the item")
        return path

    def hit(st: craft_sim.ItemState) -> bool:
        return any(m.fractured and m.mod_id in ids for m in st.mods)

    path.apply(
        "Fracturing Orb",
        (),
        success=hit,
        burn=True,
        result_fractured=True,
        note="Fracturing locks one random modifier: 1 in n that it is the wanted one.",
    )
    path.fill(allow_chaos=True)
    return path


# --------------------------------------------------------------------------- ranking


def _sort_key(m: Method) -> tuple[int, float]:
    return (1 if m.price_unknown else 0, m.cost_mean if m.cost_mean is not None else m.cost_known)


def _recommendable(m: Method) -> bool:
    """A priced method; a listing only when it is a complete item (a partial one needs more
    crafting, so its price alone says nothing)."""
    if m.price_unknown or m.cost_mean is None:
        return False
    return m.kind != "buy" or (m.buy is not None and m.buy.complete)


def rank(methods: Sequence[Method]) -> list[Method]:
    """Cheapest expected cost first, unknown prices last. The recommendation is the cheapest
    priced, complete method, except that one with a badge (any rule that is not GAME or
    CONFIRMED) gives way to a clean method costing at most 25% more. No priced method: no
    recommendation."""
    ordered = [replace(m, recommended=False) for m in sorted(methods, key=_sort_key)]
    pick = next((i for i, m in enumerate(ordered) if _recommendable(m)), None)
    if pick is None:
        return ordered
    top = ordered[pick]
    if top.badge is not None:
        limit = (top.cost_mean or 0.0) * CHEAPER_BADGE_MARGIN
        clean = next(
            (
                i
                for i, m in enumerate(ordered)
                if i != pick
                and m.badge is None
                and _recommendable(m)
                and m.cost_mean is not None
                and m.cost_mean <= limit
            ),
            None,
        )
        if clean is not None:
            pick = clean
    chosen = replace(ordered.pop(pick), recommended=True)
    ordered.insert(0, chosen)
    return ordered


def merge_buy_options(
    plan: MethodPlan, options: Sequence[BuyLike], exalted_per_divine: float | None = None
) -> MethodPlan:
    """``plan`` with the complete priced listings ranked in as methods (the crafted methods
    keep their numbers; the recommendation is recomputed over the merged list). A listing
    that is not a complete item (partial, or some wanted mods could not be searched) is left
    out: it belongs in the buy panel, not in the comparison."""
    crafted = [m for m in plan.methods if m.kind != "buy"]
    complete = [o for o in options if getattr(o, "complete", True)]
    merged = [*crafted, *(buy_method(o, exalted_per_divine) for o in complete)]
    return replace(plan, methods=tuple(rank(merged)))


def buy_method(option: BuyLike, epd: float | None = None) -> Method:
    """A buy-finished listing as a method: one step, the listing price, no chance involved."""
    price = option.price_div
    return Method(
        key=f"buy:{option.name}",
        name=f"Buy: {option.name}",
        kind="buy",
        steps=(),
        item_chance=1.0,
        attempts=1.0,
        cost_mean=price,
        cost_p90=price,
        cost_known=price or 0.0,
        price_unknown=price is None,
        missing_prices=() if price is not None else (option.name,),
        currencies=(),
        labels=(),
        badge=None,
        result_fractured=False,
        notes=tuple(n for n in (getattr(option, "note", ""),) if n),
        buy=BuyOption(
            option.name,
            price,
            str(getattr(option, "url", "") or ""),
            str(getattr(option, "note", "") or ""),
            bool(getattr(option, "complete", True)),
        ),
        cost_mean_ex=price * epd if price is not None and epd else None,
        cost_p90_ex=price * epd if price is not None and epd else None,
    )


# --------------------------------------------------------------------------- entry point


def plan_methods(
    base: Base,
    ilvl: int,
    targets: Sequence[Target],
    prices: Mapping[str, float],
    data: CraftData,
    *,
    state: PlanState | None = None,
    buy_options: Sequence[BuyLike] = (),
    base_price_div: float | None = None,
    exalted_per_divine: float | None = None,
    n: int = 2000,
    seed: int = 1,
) -> MethodPlan:
    """Compare the ways to reach ``targets`` on ``base``.

    ``state`` is a pasted current item (default: a white base). ``prices`` maps currency
    names to divines (``prices.price_book``). ``buy_options`` are priced listings from the
    buy-finished search; they join the ranking as methods. ``base_price_div`` is what a
    fresh base costs (added to every restart; 0 when unknown, which the notes say)."""
    errors = validate_targets(targets, base, ilvl, data)
    if errors or not targets:
        return MethodPlan((), (), ASSUMPTION_TEXTS, tuple(errors) or ("No targets",), data.version)
    ctx = make_ctx(base, ilvl, data)
    st0 = state or PlanState(base, ilvl, "Normal", ())
    if st0.corrupted:
        return MethodPlan((), (), ASSUMPTION_TEXTS, ("Item is corrupted",), data.version)
    start_notes = (
        []
        if base_price_div is not None or st0.rarity.lower() == "rare"
        else ["The price of the base item is not included."]
    )
    built: list[Method] = []
    skipped: list[tuple[str, str]] = []

    def add(key: str, name: str, kind: str, path: _Path, notes: Sequence[str] = ()) -> None:
        if not path.ok or path.missing():
            skipped.append((name, path.why or "the targets do not all fit"))
            return
        extra = list(notes)
        if state is not None and any(st.burn for st in path.steps):
            extra.append(
                "A miss on a step that ruins the item loses the pasted item: the cost repeats "
                "the step on an identical item; rebuilding that item is not included."
            )
        built.append(
            _finish(
                key,
                name,
                kind,
                path,
                prices,
                base_price_div,
                exalted_per_divine,
                [*start_notes, *extra],
                n=n,
                seed=seed,
                show_bases=bool(start_notes),
            )
        )

    add(
        "essence_exalt",
        "Essence start + Exalted Orbs with side omens",
        "essence_exalt",
        _m_essence_exalt(ctx, st0, targets, prices),
    )
    add(
        "alchemy_chaos",
        "Alchemy, then Chaos Orbs with Erasure / Whittling",
        "alchemy_chaos",
        _m_alchemy_chaos(ctx, st0, targets, prices),
    )
    bones = _bone_rules(base, ilvl)
    if not bones:
        skipped.append(("Desecration", "this item class has no desecration bone"))
    else:
        for echoes in (False, True):
            name = "Desecration" + (" with Abyssal Echoes" if echoes else "")
            best: tuple[tuple[bool, float], _Path, str] | None = None
            last = ""
            for bone in bones:
                for reserve in range(len(targets)):
                    p = _m_desecration(
                        ctx, st0, targets, prices, echoes=echoes, reserve=reserve, bone=bone
                    )
                    if not p.ok or p.missing():
                        last = p.why or last
                        continue
                    cost = _path_cost(p, n, seed)
                    if best is None or cost < best[0]:
                        best = (cost, p, bone)
            if best is None:
                skipped.append((name, last or "no target can be revealed"))
            else:
                add(
                    f"desecration{'_echoes' if echoes else ''}",
                    f"{name} ({best[2]})",
                    "desecration",
                    best[1],
                    [
                        "The reveal shows 3 options (unverified) and you pick one.",
                        "A plain bone reveals the item's normal modifiers plus the desecrated "
                        "ones for this item class (pool rule label LIKELY).",
                    ],
                )
    ess = [
        o
        for o in ctx.ess
        if o.effect.applies_to == "rare"
        and any(
            (t.side, t.family_type) == (o.side, o.family_type) and tier_ok(t.min_tier, o.tier)
            for t in targets
        )
    ]
    best_p: tuple[tuple[bool, float], _Path, str] | None = None
    for opt in ess:
        removes = opt.effect.removes_random
        sides: tuple[str | None, ...] = (*SIDES,) if removes else (None,)
        p = _m_perfect_essence(ctx, st0, targets, prices, opt=opt, sides=sides)
        if p.ok and not p.missing():
            cost = _path_cost(p, n, seed)
            if best_p is None or cost < best_p[0]:
                best_p = (cost, p, opt.effect.currency)
    if best_p is None:
        skipped.append(("Perfect essence", "no Perfect essence or Alloy grants a wanted modifier"))
    else:
        used_omen = any("Crystallisation" in st.title for st in best_p[1].steps)
        add(
            "perfect_essence",
            f"{best_p[2]}" + (" + Crystallisation" if used_omen else ""),
            "perfect_essence",
            best_p[1],
        )
    fm = _forgemark_rules(base)
    if not fm:
        skipped.append(("Forgemark reforge", "no Forgemark material for this item class"))
    else:
        best_f: tuple[tuple[bool, float], _Path] | None = None
        for rule in fm:
            for idx in range(len(targets)):
                p = _m_forgemark(ctx, st0, targets, prices, target_idx=idx, rule=rule)
                if p.ok and not p.missing():
                    cost = _path_cost(p, n, seed)
                    if best_f is None or cost < best_f[0]:
                        best_f = (cost, p)
        if best_f is None:
            skipped.append(("Forgemark reforge", "no wanted modifier can be rolled by a reforge"))
        else:
            add(
                "forgemark",
                "Forgemark reforge to a fractured modifier",
                "forgemark",
                best_f[1],
                [
                    "The reforge is random: it gives a new random fractured modifier of the "
                    "same side, not the one you pick."
                ],
            )
    best_x: tuple[tuple[bool, float], _Path] | None = None
    why_x = ""
    for idx in range(len(targets)):
        p = _m_fracture(ctx, st0, targets, prices, target_idx=idx)
        if p.ok and not p.missing():
            cost = _path_cost(p, n, seed)
            if best_x is None or cost < best_x[0]:
                best_x = (cost, p)
        elif p.why:
            why_x = p.why
    if best_x is None:
        skipped.append(("Fracturing Orb lock", why_x or "needs 4 modifiers including a wanted one"))
    else:
        add("fracture", _fracture_name(best_x[1]), "fracture", best_x[1])
    for option in buy_options:
        if getattr(option, "complete", True):  # partial listings stay in the buy panel
            built.append(buy_method(option, exalted_per_divine))
    return MethodPlan(tuple(rank(built)), tuple(skipped), ASSUMPTION_TEXTS, (), data.version)


def _path_cost(path: _Path, n: int, seed: int) -> tuple[bool, float]:
    """Comparable cost of a candidate path for picking variants: (a price is unknown, known
    part of the mean), so an unpriced variant never beats a priced one by looking free."""
    steps = tuple(path.steps)
    unknown = any(st.missing_prices for st in steps)
    return unknown, _cost_model(steps, 0.0, n=1, seed=seed).mean


def _fracture_name(path: _Path) -> str:
    """Title that matches the steps after the lock (Exalted / Chaos), not a fixed phrase."""
    after = [st.title.split(" + ")[0] for st in path.steps if st.title != "Fracturing Orb"]
    names = list(dict.fromkeys(a for a in after if a != "Orb of Alchemy"))
    return "Fracturing Orb lock" + (f", then {', '.join(names)}" if names else "")


def method_summary(method: Method) -> str:
    """One plain line for logs and tests: key, chance per item, mean cost."""
    cost = "price unknown" if method.price_unknown else f"{method.cost_mean:.2f} div"
    return f"{method.key}: items {method.attempts:.1f}, {cost}, labels {','.join(method.labels)}"


__all__ = [
    "BuyOption",
    "Method",
    "MethodCurrency",
    "MethodPlan",
    "MethodStep",
    "RuleInfo",
    "buy_method",
    "merge_buy_options",
    "method_summary",
    "plan_methods",
    "rank",
]
