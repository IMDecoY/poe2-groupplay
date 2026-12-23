"""Exact-enumeration / Monte Carlo craft simulator (spec 2026-12-23 K-3).

Weight assumption: every eligible tier of a mod family is equally likely. WHY: GGG ships
no per-tier weights and RePoE ``spawn_weights`` are 0/1 (a mod either spawns on a base or
it does not), so any finer assumption would be invented. Every function takes a ``weight``
callable (default :func:`equal_tier_weight`) so real weights can be plugged in later
without touching the enumeration logic.

Pure module: no I/O, no globals. ``data`` is the loaded
:class:`~poe2gp.craft_data.CraftData`. Desecrated mod pools may not exist in the data
yet (spec K-1), so they arrive as a ``desecrated_pool(tag) -> list[Mod]`` callable.
Rules come from ``craft_rules.py`` (parallel worker); this module only requires objects
with ``.kind`` and ``.params`` (the :class:`RuleLike` protocol), never imports them.

Contract notes on the spec §4.1 effect params (what this module really does):

- Adding several mods (``add`` count 2, Alchemy ``add`` 4) is a SEQUENCE of draws: after
  every pick the eligible pool is recomputed (groups already placed are excluded, side
  caps apply) and the next mod is drawn with ``w / W`` of the new pool. Orders that
  reach the same mod set are merged. A step that cannot place its first mod has no
  outcome; a later step with an empty pool simply stops (the item gets fewer mods).
- ``upgrade`` ``max_side`` (Sinistral/Dextral Alchemy) puts as many mods as the rare cap
  allows on ``side`` and the remaining mods on the other side. ``from`` (a rarity or a
  list of rarities) must contain the item's rarity, else there is no outcome.
- ``add``/``upgrade`` ``homogenise`` (Homogenising Exaltation/Coronation): the added mod
  must share at least one mod tag (RePoE ``implicit_tags``) with a mod already on the
  item - "a Modifier of the same type as an existing Modifier". No tags to share, no
  outcome. ``catalyst_bias`` is NOT modelled (the bias is ignored; its rule says so).
- ``remove_add`` (Chaos, Erasure, Whittling): one removable mod is picked uniformly
  (``1 / len(removable)``), THEN the new mod is drawn from the pool that removal frees
  (``w / W_m``). Removal never depends on how large the freed pool is.
- ``desecrate`` shows ``options`` mods drawn independently from the pool (spec §4.1
  formula); the player may reroll the whole set ``reroll_options`` times (Abyssal Echoes)
  but only keeps one set. WITH a ``goal`` the player rerolls only while no offered mod
  satisfies it and picks the best-level goal mod; without a goal the player takes the best
  level of one set. :func:`p_success` and :func:`outcomes`/:func:`sample` agree on this.
  Side caps apply, a full item (no free slot on the allowed side) has no outcome.
- ``essence`` ``fractured`` (Essence of the Breach): the added mod is fractured.
- ``desecrate`` only works on a rare item (``from``, default rare: the bone texts say "Rare").
- ``fracture`` is not allowed on an item that already has a fractured mod.
"""

from __future__ import annotations

import logging
import math
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import combinations
from typing import Protocol, runtime_checkable

from poe2gp.craft_data import Base, CraftData, Mod

logger = logging.getLogger(__name__)

# Above this many outcome branches enumeration stops being exact-enumerable and the
# caller must Monte Carlo instead (pass an ``rng``); keeps outcomes() cheap on wide pools.
MAX_EXACT_BRANCHES = 256
# Hard ceiling on enumerated mod sets per layer, whatever ``max_branches`` a caller asks.
_WORK_LIMIT = 200_000
# p_success enumerates the real outcome states (any target predicate) only while the number
# of possible mod sets stays this small; beyond it the "any drawn mod hits" recursion runs.
_EXACT_SETS = 2000
# Monte Carlo fallback of p_success for a wide pool whose target is not 'one added mod hits'
# (see ``single_hit``); fixed seed, so the number is reproducible.
_MC_FALLBACK_SAMPLES = 4096

Rarity = str  # "normal" | "magic" | "rare"
WeightFn = Callable[[Mod, "ItemState"], float]
PoolFn = Callable[[str], list[Mod]]
TargetFn = Callable[["ItemState"], bool]


class NotModelled(Exception):
    """Raised for effect kinds (or params) this simulator does not model yet."""


class TooManyBranches(Exception):
    """Raised when a rule branches beyond exact enumeration and no ``rng`` was given."""

    def __init__(self, count: int, limit: int) -> None:
        super().__init__(f"{count} outcome branches exceed the exact limit {limit}")
        self.count = count
        self.limit = limit


@runtime_checkable
class RuleLike(Protocol):
    """Structural type for ``craft_rules.Rule`` (and any test double): kind + params."""

    kind: str
    params: Mapping[str, object]


@dataclass(frozen=True)
class PlacedMod:
    """One mod currently on the item. Flags model the locks the game tracks."""

    mod_id: str
    side: str  # "prefix" | "suffix"
    level: int
    groups: tuple[str, ...]
    fractured: bool = False
    desecrated: bool = False
    unrevealed: bool = False


@dataclass(frozen=True)
class ItemState:
    """Everything the simulator needs about an item. Immutable: every outcome is a
    new state, so Monte Carlo runs never mutate shared data."""

    base_id: str
    base_tags: tuple[str, ...]
    item_class: str
    ilvl: int
    rarity: Rarity
    mods: tuple[PlacedMod, ...] = field(default_factory=tuple)


def equal_tier_weight(mod: Mod, state: ItemState) -> float:
    """Default weight: every eligible tier counts the same (see module docstring)."""
    return 1.0


def _base_of(state: ItemState, data: CraftData) -> Base:
    """Resolve the state's base. Falls back to a synthetic Base built from the state's
    own tags/class so pasted items without a base row still simulate (spawns_on only
    reads tags)."""
    base = data.base_index.get(state.base_id)
    if base is not None:
        return base
    return Base(
        id=state.base_id,
        name=state.base_id,
        item_class=state.item_class,
        tags=tuple(state.base_tags),
        drop_level=0,
    )


def _side_cap(rarity: Rarity) -> int:
    return {"normal": 0, "magic": 1, "rare": 3}.get(rarity, 3)


def _side_counts(state: ItemState) -> dict[str, int]:
    counts: dict[str, int] = {"prefix": 0, "suffix": 0}
    for pm in state.mods:
        counts[pm.side] = counts.get(pm.side, 0) + 1
    return counts


def _placed(pm: PlacedMod, *, fractured: bool | None = None) -> PlacedMod:
    return replace(pm, fractured=pm.fractured if fractured is None else fractured)


def _without(state: ItemState, pm: PlacedMod) -> ItemState:
    return replace(state, mods=tuple(m for m in state.mods if m is not pm))


def _placed_mod(
    m: Mod, *, desecrated: bool = False, unrevealed: bool = False, fractured: bool = False
) -> PlacedMod:
    return PlacedMod(
        mod_id=m.id,
        side=m.side,
        level=m.level,
        groups=tuple(m.groups),
        fractured=fractured,
        desecrated=desecrated,
        unrevealed=unrevealed,
    )


def _with_added(
    state: ItemState, mods: Sequence[Mod], rarity: Rarity, *, fractured: bool = False
) -> ItemState | None:
    """Add mods honouring the side cap; ``None`` when a side would overflow."""
    counts = _side_counts(state)
    for m in mods:
        counts[m.side] = counts.get(m.side, 0) + 1
        if counts[m.side] > _side_cap(rarity):
            return None
    return replace(
        state,
        rarity=rarity,
        mods=state.mods + tuple(_placed_mod(m, fractured=fractured) for m in mods),
    )


def eligible(
    state: ItemState,
    data: CraftData,
    side: str | None = None,
    min_level: int = 0,
    max_ilvl: int | None = None,
    weight: WeightFn = equal_tier_weight,
) -> list[tuple[Mod, float]]:
    """Mods that may spawn on the item: base spawn (``spawns_on``), level within
    [min_level, min(ilvl, max_ilvl)], free of groups already on the item, side cap
    (magic 1+1, rare 3+3) and the ``side`` filter. Returns ``(mod, weight)`` pairs."""
    base = _base_of(state, data)
    cap = _side_cap(state.rarity)
    counts = _side_counts(state)
    if side is not None and counts.get(side, 0) >= cap:
        return []
    taken_groups = {g for pm in state.mods for g in pm.groups}
    placed_ids = {pm.mod_id for pm in state.mods}
    ilvl_cap = state.ilvl if max_ilvl is None else min(state.ilvl, max_ilvl)
    out: list[tuple[Mod, float]] = []
    for m in data.mods.values():
        if m.essence or m.domain != "item" or m.side not in ("prefix", "suffix"):
            continue
        if m.id in placed_ids:
            continue
        if side is not None and m.side != side:
            continue
        if counts.get(m.side, 0) >= cap:  # a full side is skipped even with side=None
            continue
        if m.level < min_level or m.level > ilvl_cap:
            continue
        if not data.spawns_on(m, base):
            continue
        if taken_groups.intersection(m.groups):
            continue
        out.append((m, float(weight(m, state))))
    return out


def _item_tags(state: ItemState, data: CraftData) -> set[str]:
    """Mod tags of the mods already on the item (for the ``homogenise`` flag)."""
    tags: set[str] = set()
    for pm in state.mods:
        m = data.mods.get(pm.mod_id)
        if m is not None:
            tags.update(m.tags)
    return tags


def _source_ok(state: ItemState, p: Mapping[str, object]) -> bool:
    """The rule's ``from`` (one rarity or several) must contain the item's rarity."""
    src = p.get("from")
    if src is None:
        return True
    allowed = {src} if isinstance(src, str) else {str(x) for x in src}
    return state.rarity in allowed


# --------------------------------------------------------------------------- adding mods


def _weighted_pick(cands: list[tuple[Mod, float]], rng: random.Random) -> Mod:
    total = sum(w for _, w in cands)
    x = rng.random() * total
    acc = 0.0
    for m, w in cands:
        acc += w
        if x <= acc:
            return m
    return cands[-1][0]


@dataclass(frozen=True)
class _AddPlan:
    """A sequence of draws: ``draw_sides[i]`` restricts draw ``i`` to a side (``None`` =
    either). Shared by ``upgrade`` and ``add`` and by the exact / recursion paths."""

    draw_sides: tuple[str | None, ...]
    rarity: Rarity  # the rarity the item has after the step (side caps follow it)
    min_level: int
    homogenise: bool
    data: CraftData
    weight: WeightFn

    def recalc(self, st: ItemState, side: str | None) -> list[tuple[Mod, float]]:
        """The pool for one draw, recomputed from the current state (group-aware, side
        caps of the TARGET rarity: Regal/Alchemy start from items whose own cap is 0)."""
        cands = eligible(
            replace(st, rarity=self.rarity),
            self.data,
            side=side,
            min_level=self.min_level,
            weight=self.weight,
        )
        if self.homogenise:
            tags = _item_tags(st, self.data)
            cands = [(m, w) for m, w in cands if tags.intersection(m.tags)]
        return cands


def _plan_upgrade(
    state: ItemState, p: Mapping[str, object], data: CraftData, weight: WeightFn
) -> _AddPlan | None:
    if not _source_ok(state, p):
        return None
    rarity: Rarity = "rare" if str(p.get("to", "magic")) == "rare" else "magic"
    add = max(0, int(p.get("add", 1)))
    raw_side = p.get("side")
    side = str(raw_side) if raw_side is not None else None
    sides: list[str | None] = [side] * add
    if p.get("max_side") and side is not None and add > 1:
        # Sinistral/Dextral Alchemy: as many mods on `side` as the cap allows, rest opposite.
        free = _side_cap(rarity) - _side_counts(state).get(side, 0)
        n_main = max(0, min(add, free))
        other = "suffix" if side == "prefix" else "prefix"
        sides = [side] * n_main + [other] * (add - n_main)
    return _AddPlan(
        tuple(sides),
        rarity,
        int(p.get("min_level", 0)),
        bool(p.get("homogenise")),
        data,
        weight,
    )


def _plan_add(
    state: ItemState, p: Mapping[str, object], data: CraftData, weight: WeightFn
) -> _AddPlan | None:
    if not _source_ok(state, p):
        return None
    raw_side = p.get("side")
    side = str(raw_side) if raw_side is not None else None
    count = max(0, int(p.get("count", 1)))
    return _AddPlan(
        (side,) * count,
        state.rarity,
        int(p.get("min_level", 0)),
        bool(p.get("homogenise")),  # catalyst_bias: not modelled (its rule says so)
        data,
        weight,
    )


def _sequential(
    state: ItemState, plan: _AddPlan, max_branches: int
) -> list[tuple[ItemState, float]]:
    """Exact sequential draws. Layer ``i`` maps each reachable mod SET to its probability,
    so orders reaching the same set merge. Raises :class:`TooManyBranches` when a layer
    exceeds the limit."""
    limit = min(max_branches, _WORK_LIMIT)
    layer: dict[frozenset[str], tuple[ItemState, float]] = {frozenset(): (state, 1.0)}
    done: dict[frozenset[str], tuple[ItemState, float]] = {}
    for i, side in enumerate(plan.draw_sides):
        nxt: dict[frozenset[str], tuple[ItemState, float]] = {}
        for key, (st, prob) in layer.items():
            cands = [(m, w) for m, w in plan.recalc(st, side) if w > 0]
            total = sum(w for _, w in cands)
            if total <= 0:
                if i == 0:
                    return []  # the first mod cannot land: no outcome at all
                done[key] = (st, prob)  # a later pool ran dry: the item keeps fewer mods
                continue
            for m, w in cands:
                st2 = _with_added(st, [m], plan.rarity)
                if st2 is None:
                    continue
                k2 = key | {m.id}
                pr = prob * w / total
                old = nxt.get(k2)
                nxt[k2] = (old[0], old[1] + pr) if old else (st2, pr)
        layer = nxt
        if len(layer) + len(done) > limit:
            raise TooManyBranches(len(layer) + len(done), limit)
    out = [(st, pr) for st, pr in layer.values()] + [(st, pr) for st, pr in done.values()]
    return out


def _sample_adds(state: ItemState, plan: _AddPlan, rng: random.Random) -> ItemState | None:
    """One Monte Carlo run of the draws; ``None`` when not even the first mod can land."""
    st = state
    for i, side in enumerate(plan.draw_sides):
        cands = [(m, w) for m, w in plan.recalc(st, side) if w > 0]
        if not cands:
            if i == 0:
                return None
            break
        nxt = _with_added(st, [_weighted_pick(cands, rng)], plan.rarity)
        if nxt is None:
            break
        st = nxt
    return st


def _add_branches(
    state: ItemState,
    plan: _AddPlan,
    rng: random.Random | None,
    max_branches: int,
    direct: bool,
) -> list[tuple[ItemState, float]]:
    if not plan.draw_sides:
        return [(replace(state, rarity=plan.rarity), 1.0)]
    if direct and rng is not None:
        st = _sample_adds(state, plan, rng)
        return [] if st is None else [(st, 1.0)]
    try:
        return _sequential(state, plan, max_branches)
    except TooManyBranches:
        if rng is None:
            raise
        st = _sample_adds(state, plan, rng)  # too wide to enumerate: one sampled outcome
        return [] if st is None else [(st, 1.0)]


def _p_any_hit(state: ItemState, plan: _AddPlan, target: TargetFn) -> float:
    """P(at least one drawn mod satisfies ``target`` on its own) after the plan's
    sequential draws - exact, no enumeration of mod sets.

    Mods are grouped into classes by (group bitmask, side); each class has a "hits the
    target" and a "does not" weight. Success = 1 - P(every draw misses), computed by a
    memoised recursion on (placed group mask, draw index, side counts); hit picks end
    the recursion, so only the misses are expanded."""
    pool = [(m, w) for m, w in plan.recalc(state, None) if w > 0]
    if not pool:
        return 0.0
    bits: dict[str, int] = {}

    def mask_of(m: Mod) -> int:
        names = m.groups or (f"#{m.id}",)  # a mod without groups excludes only itself
        out = 0
        for g in names:
            out |= 1 << bits.setdefault(g, len(bits))
        return out

    classes: dict[tuple[int, str], list[float]] = {}
    for m, w in pool:
        probe = replace(state, rarity=plan.rarity, mods=state.mods + (_placed_mod(m),))
        entry = classes.setdefault((mask_of(m), m.side), [0.0, 0.0])
        entry[1 if target(probe) else 0] += w
    items = [(mask, side, wn, wh) for (mask, side), (wn, wh) in classes.items()]
    cap = _side_cap(plan.rarity)
    base = _side_counts(state)
    sides = plan.draw_sides
    k = len(sides)
    memo: dict[tuple[int, int, int, int], float] = {}

    def p_miss(placed: int, i: int, cp: int, cs: int) -> float:
        if i == k:
            return 1.0
        key = (placed, i, cp, cs)
        hit = memo.get(key)
        if hit is not None:
            return hit
        want = sides[i]
        total = 0.0
        acc = 0.0
        for mask, side, wn, wh in items:
            if mask & placed or (want is not None and side != want):
                continue
            if (cp if side == "prefix" else cs) >= cap:
                continue
            total += wn + wh
            if wn:
                acc += wn * p_miss(
                    placed | mask, i + 1, cp + (side == "prefix"), cs + (side == "suffix")
                )
        res = acc / total if total > 0 else 1.0  # a dry pool: nothing more can hit
        memo[key] = res
        return res

    first = sides[0]
    if not any((first is None or side == first) and (base[side] < cap) for _, side, _, _ in items):
        return 0.0
    return 1.0 - p_miss(0, 0, base["prefix"], base["suffix"])


def _mc_added(state: ItemState, plan: _AddPlan, target: TargetFn) -> float:
    """Seeded Monte Carlo share of runs whose final state matches ``target``. The pool is
    computed once and each draw only filters it (groups, side caps, homogenise tags), so
    ``_MC_FALLBACK_SAMPLES`` runs stay cheap on a real mod pool. Runs whose first draw
    cannot land are not counted (same as the exact path)."""
    pool = [(m, w) for m, w in replace(plan, homogenise=False).recalc(state, None) if w > 0]
    cap = _side_cap(plan.rarity)
    base_counts = _side_counts(state)
    base_tags = _item_tags(state, plan.data) if plan.homogenise else set()
    rng = random.Random(0)
    landed = hits = 0
    for _ in range(_MC_FALLBACK_SAMPLES):
        placed: list[Mod] = []
        groups: set[str] = set()
        ids: set[str] = set()
        counts = dict(base_counts)
        tags = set(base_tags)
        for i, want in enumerate(plan.draw_sides):
            cands = [
                (m, w)
                for m, w in pool
                if (want is None or m.side == want)
                and counts.get(m.side, 0) < cap
                and m.id not in ids
                and not groups.intersection(m.groups)
                and (not plan.homogenise or tags.intersection(m.tags))
            ]
            if not cands:
                if i == 0:
                    placed = []
                    break
                break
            pick = _weighted_pick(cands, rng)
            placed.append(pick)
            groups.update(pick.groups)
            ids.add(pick.id)
            counts[pick.side] = counts.get(pick.side, 0) + 1
            tags.update(pick.tags)
        if not placed:
            continue
        landed += 1
        final = replace(
            state, rarity=plan.rarity, mods=state.mods + tuple(_placed_mod(m) for m in placed)
        )
        hits += bool(target(final))
    return hits / landed if landed else 0.0


def _p_added(state: ItemState, plan: _AddPlan, target: TargetFn, single_hit: bool) -> float:
    """p_success of upgrade/add. A small mod-set space enumerates the real outcome states
    (exact for any ``target``). A wide one with ``single_hit`` uses the exact recursion
    (:func:`_p_any_hit`, right ONLY when one added mod can satisfy the target); without
    it a seeded Monte Carlo evaluates the real final states (any target, about +-1%)."""
    k = len(plan.draw_sides)
    if k >= 2:
        n = len(plan.recalc(state, None))
        if math.comb(n, k) > _EXACT_SETS:
            if single_hit and not plan.homogenise:
                return _p_any_hit(state, plan, target)
            return _mc_added(state, plan, target)
    try:
        branches = _add_branches(state, plan, None, _WORK_LIMIT, False)
    except TooManyBranches:
        return _mc_added(state, plan, target)
    return _hit_share(branches, target)


def _hit_share(branches: list[tuple[ItemState, float]], target: TargetFn) -> float:
    total = sum(w for _, w in branches)
    if total <= 0:
        return 0.0
    return sum(w for st, w in branches if target(st)) / total


# --------------------------------------------------------------------------- other branches


def _removable(state: ItemState, p: Mapping[str, object]) -> list[PlacedMod]:
    """Mods a removal may pick, all equally likely. Fractured mods are never removed.
    ``lowest_level`` narrows the candidates to the lowest level present; several mods
    tied on that level stay candidates and ONE of them is removed at random."""
    # Spec §4.1 names the parameter `remove_side` (Erasure/Crystallisation); `side`
    # (the `remove` kind) is kept as a fallback.
    side = p.get("remove_side")
    if side is None:
        side = p.get("side")
    only_desecrated = bool(p.get("only_desecrated"))
    cands = [
        pm
        for pm in state.mods
        if not pm.fractured
        and (pm.desecrated or not only_desecrated)
        and (side is None or pm.side == side)
    ]
    if p.get("lowest_level") and cands:
        lo = min(pm.level for pm in cands)
        cands = [pm for pm in cands if pm.level == lo]
    return cands


def _b_remove(
    state: ItemState, p: Mapping[str, object], data: CraftData, weight: WeightFn
) -> list[tuple[ItemState, float]]:
    cands = _removable(state, p)
    if int(p.get("count", 1)) <= 1:
        return [(_without(state, pm), 1.0) for pm in cands]
    return [(_without(_without(state, a), b), 1.0) for a, b in combinations(cands, 2)]


def _b_remove_add(
    state: ItemState, p: Mapping[str, object], data: CraftData, weight: WeightFn
) -> list[tuple[ItemState, float]]:
    """P(remove m) = 1 / len(removable); the new mod then has w / W_m of the pool that
    removal frees. A removal after which nothing can be added is dropped (no outcome)."""
    removable = _removable(state, p)
    out: list[tuple[ItemState, float]] = []
    for pm in removable:
        st2 = _without(state, pm)  # freed groups let the new mod land
        cands = [
            (m, w)
            for m, w in eligible(
                st2,
                data,
                side=p.get("add_side"),
                min_level=int(p.get("min_level", 0)),
                weight=weight,
            )
            if w > 0
        ]
        total = sum(w for _, w in cands)
        if total <= 0:
            continue
        for m, w in cands:
            st = _with_added(st2, [m], st2.rarity)
            if st is not None:
                out.append((st, w / (total * len(removable))))
    return out


def _resolve_guaranteed(g: object, state: ItemState, data: CraftData, level: int | None) -> Mod:
    """Essence guaranteed mod: a mod id, else game text matched (case-insensitive
    equality or containment) against mods that spawn on the item's base and whose level
    the item level reaches. ``level`` (an essence tier's required level) picks that exact
    tier; without it the highest level the item can hold wins."""
    if not isinstance(g, str) or not g:
        raise NotModelled("essence without a guaranteed mod")
    if g in data.mods:
        return data.mods[g]
    needle = g.strip().casefold()
    base = _base_of(state, data)
    hits = [
        m
        for m in data.mods.values()
        if not m.essence
        and m.side in ("prefix", "suffix")
        and m.level <= state.ilvl
        and (level is None or m.level == level)
        and data.spawns_on(m, base)
        and (needle == m.text.strip().casefold() or needle in m.text.strip().casefold())
    ]
    if not hits:
        raise NotModelled(f"guaranteed mod {g!r} not found for {state.item_class}")
    return max(hits, key=lambda m: (m.level, m.id))


def _b_essence(
    state: ItemState, p: Mapping[str, object], data: CraftData, weight: WeightFn
) -> list[tuple[ItemState, float]]:
    raw_level = p.get("guaranteed_level")
    g = _resolve_guaranteed(
        p.get("guaranteed"),
        state,
        data,
        int(raw_level) if raw_level is not None else None,
    )
    mode = str(p.get("mode", "upgrade"))
    fractured = bool(p.get("fractured"))  # Essence of the Breach: the added mod is fractured
    if g.level > state.ilvl:
        return []  # the item level does not reach the guaranteed mod

    def landed(base: ItemState, rarity: Rarity) -> ItemState | None:
        if {x for pm in base.mods for x in pm.groups} & set(g.groups):
            return None  # same family already there: the guaranteed mod cannot land
        if any(pm.mod_id == g.id for pm in base.mods):
            return None
        return _with_added(base, [g], rarity, fractured=fractured)

    if mode == "upgrade":
        st = landed(state, "rare")  # an essence upgrade always finishes the item as rare
        return [(st, 1.0)] if st is not None else []
    if mode == "remove_add":
        out = []
        for pm in _removable(state, p):  # reads remove_side
            st2 = _without(state, pm)
            st = landed(st2, st2.rarity)
            if st is not None:
                out.append((st, 1.0))
        return out
    raise NotModelled(f"essence mode {mode!r}")


# --------------------------------------------------------------------------- desecration


def _desecrated_pool(
    state: ItemState, p: Mapping[str, object], data: CraftData, desecrated_pool: PoolFn | None
) -> list[Mod]:
    pool_tags = p.get("pool_tags") or []
    guaranteed_pool = p.get("guaranteed_pool")
    side = p.get("side")
    min_level = int(p.get("min_level", 0))
    max_ilvl = p.get("max_ilvl")
    cap = state.ilvl if max_ilvl is None else min(state.ilvl, int(max_ilvl))
    mods: list[Mod] = []
    tagged = False
    if guaranteed_pool and desecrated_pool is not None:
        mods = desecrated_pool(str(guaranteed_pool))
        tagged = True
    elif pool_tags and desecrated_pool is not None:
        mods = [m for t in pool_tags for m in desecrated_pool(str(t))]
        tagged = True
    base = _base_of(state, data)
    taken_groups = {g for pm in state.mods for g in pm.groups}
    placed_ids = {pm.mod_id for pm in state.mods}
    counts = _side_counts(state)
    side_cap = _side_cap(state.rarity)

    def usable(m: Mod) -> bool:
        return (
            m.side in ("prefix", "suffix")
            and (side is None or m.side == side)
            and counts.get(m.side, 0) < side_cap  # a full side cannot take another mod
            and m.level >= min_level
            and m.level <= cap
            and m.id not in placed_ids
            and not taken_groups.intersection(m.groups)
            and data.spawns_on(m, base)
        )

    normal = [m for m, _ in eligible(state, data, side=side, min_level=min_level, max_ilvl=cap)]
    if not tagged:
        # Plain bone (LIKELY): the reveal offers the item's normal eligible mods AND the
        # desecrated-domain mods that spawn on this item class (a sceptre shows normal-type
        # lines tagged "(desecrated)"; Abyss mods exist for jewellery/armour/weapons).
        seen = {m.id for m in normal}
        extra = [
            m
            for m in data.mods.values()
            if m.domain == "desecrated" and m.id not in seen and usable(m)
        ]
        return normal + extra
    filtered = [m for m in mods if usable(m)]
    if not filtered:
        # a tag pool with nothing that spawns here: fall back to the normal mods
        return normal
    return filtered


def _desecrate_sets(p: Mapping[str, object]) -> tuple[int, int]:
    """``(options per set, rerolls)`` of a desecration (Abyssal Echoes rerolls = 1)."""
    return max(1, int(p.get("options", 1))), max(0, int(p.get("reroll_options", 0)))


def _revealed(state: ItemState, m: Mod) -> ItemState:
    return replace(state, mods=state.mods + (_placed_mod(m, desecrated=True, unrevealed=True),))


def _desecrate_allowed(state: ItemState, p: Mapping[str, object]) -> bool:
    """Bones only work on rare items (every bone's game text: "Desecrates a Rare ...").
    A rule may widen it with ``from``."""
    return _source_ok(state, {"from": p.get("from", "rare")})


def _b_desecrate(
    state: ItemState,
    p: Mapping[str, object],
    data: CraftData,
    weight: WeightFn,
    desecrated_pool: PoolFn | None,
    goal: TargetFn | None,
) -> list[tuple[ItemState, float]]:
    """The mod the player ends up with, consistent with :func:`p_success`.

    A set is ``options`` independent draws (spec §4.1). Sets are ordered best level first
    (ties by id). With a ``goal`` the player keeps a set that offers a goal mod (taking the
    best-level one) and otherwise rerolls up to ``reroll_options`` times; the last set's
    best-level mod stays when nothing hit. Without a goal one set is shown and its best
    level is taken (the player has no reason to reroll)."""
    if not _desecrate_allowed(state, p):
        return []
    pool = _desecrated_pool(state, p, data, desecrated_pool)
    options, rerolls = _desecrate_sets(p)
    ordered = sorted(pool, key=lambda m: (-m.level, m.id))
    ws = [max(0.0, float(weight(m, state))) for m in ordered]
    total = sum(ws)
    if not ordered or total <= 0:
        return []
    probs = [w / total for w in ws]
    out: list[tuple[ItemState, float]] = []
    if goal is None:
        tail = 1.0  # probability mass of this mod and everything below it
        for m, pr in zip(ordered, probs, strict=True):
            prob = tail**options - max(0.0, tail - pr) ** options
            tail -= pr
            if prob > 0:
                out.append((_revealed(state, m), prob))
        return out
    hit = [bool(goal(_revealed(state, m))) for m in ordered]
    miss_mass = sum(pr for pr, h in zip(probs, hit, strict=True) if not h)
    miss_set = miss_mass**options  # one whole set without a goal mod
    sets_missed = sum(miss_set**j for j in range(rerolls + 1))  # the sets a hit can come from
    better = 0.0  # mass of goal mods better than the current one
    tail = miss_mass  # mass of non-goal mods at or below the current one
    for m, pr, h in zip(ordered, probs, hit, strict=True):
        if h:
            # best goal mod of the set is m: no better goal mod drawn, m drawn at least once
            prob = ((1 - better) ** options - max(0.0, 1 - better - pr) ** options) * sets_missed
            better += pr
        else:
            # every set missed and the last one's best mod is m
            prob = (tail**options - max(0.0, tail - pr) ** options) * miss_set**rerolls
            tail -= pr
        if prob > 0:
            out.append((_revealed(state, m), prob))
    return out


def _p_desecrate(
    state: ItemState,
    p: Mapping[str, object],
    data: CraftData,
    weight: WeightFn,
    desecrated_pool: PoolFn | None,
    target: TargetFn,
) -> float:
    """Spec §4.1: ``p_set = 1 - (1 - p_hit)^options``; Abyssal Echoes rerolls the whole
    revealed set, so ``p = 1 - (1 - p_set)^(1 + rerolls)``."""
    if not _desecrate_allowed(state, p):
        return 0.0
    pool = _desecrated_pool(state, p, data, desecrated_pool)
    options, rerolls = _desecrate_sets(p)
    ws = [max(0.0, float(weight(m, state))) for m in pool]
    total = sum(ws)
    if not pool or total <= 0:
        return 0.0
    p_hit = sum(w for m, w in zip(pool, ws, strict=True) if target(_revealed(state, m))) / total
    p_set = 1.0 - (1.0 - p_hit) ** options
    return 1.0 - (1.0 - p_set) ** (1 + rerolls)


def _b_fracture(
    state: ItemState, p: Mapping[str, object], data: CraftData, weight: WeightFn
) -> list[tuple[ItemState, float]]:
    min_mods = int(p.get("min_mods", 4))
    exclude_des = bool(p.get("exclude_desecrated", True))
    if any(pm.fractured for pm in state.mods):
        return []  # an item that already holds a fractured mod cannot be fractured again
    unlocked = list(state.mods)
    # min_mods gates the ITEM (Fracturing Orb needs 4 mods); exclude_desecrated only
    # filters which mods are pickable. Fewer mods than min -> empty outcome list.
    if len(unlocked) < min_mods:
        return []
    cands = [pm for pm in unlocked if not exclude_des or not pm.desecrated]
    out = []
    for pm in cands:
        new_mods = tuple(_placed(x, fractured=True) if x is pm else x for x in state.mods)
        out.append((replace(state, mods=new_mods), 1.0))
    return out


def _b_reforge(
    state: ItemState,
    p: Mapping[str, object],
    data: CraftData,
    weight: WeightFn,
    rng: random.Random | None,
    max_branches: int,
    direct: bool,
) -> list[tuple[ItemState, float]]:
    """Every marked mod becomes a new random fractured mod of its side. All marks are
    removed first, then the new mods are drawn one after the other from the pool that is
    left (a family already re-rolled in is excluded for the next mark, side caps apply)."""
    tier_min = int(p.get("tier_min_level", 0))
    same_side = bool(p.get("same_side", True))
    marked_ids = p.get("marked")
    if marked_ids is not None:
        # Callers (Forgemark rules) mark specific mods; only those are re-rolled.
        ids = {str(x) for x in marked_ids}
        marked = [pm for pm in state.mods if pm.mod_id in ids and not pm.fractured]
    else:  # backward compat: every non-fractured, non-desecrated mod
        marked = [pm for pm in state.mods if not pm.fractured and not pm.desecrated]
    if not marked:
        return []
    start = state
    for pm in marked:
        start = _without(start, pm)
    limit = min(max_branches, _WORK_LIMIT)

    def draw(st: ItemState, pm: PlacedMod) -> list[tuple[Mod, float]]:
        cands = eligible(
            st, data, side=pm.side if same_side else None, min_level=tier_min, weight=weight
        )
        return [(m, w) for m, w in cands if w > 0]

    def sampled(r: random.Random) -> list[tuple[ItemState, float]]:
        st = start
        for pm in marked:
            cands = draw(st, pm)
            if not cands:
                return []
            st = replace(
                st, mods=st.mods + (_placed_mod(_weighted_pick(cands, r), fractured=True),)
            )
        return [(st, 1.0)]

    if direct and rng is not None:
        return sampled(rng)
    layer: dict[frozenset[str], tuple[ItemState, float]] = {frozenset(): (start, 1.0)}
    for pm in marked:
        nxt: dict[frozenset[str], tuple[ItemState, float]] = {}
        for key, (st, prob) in layer.items():
            cands = draw(st, pm)
            total = sum(w for _, w in cands)
            if total <= 0:
                continue  # one mark has nothing to become: this path fails
            for m, w in cands:
                st2 = replace(st, mods=st.mods + (_placed_mod(m, fractured=True),))
                k2 = key | {m.id}
                old = nxt.get(k2)
                pr = prob * w / total
                nxt[k2] = (old[0], old[1] + pr) if old else (st2, pr)
        layer = nxt
        if not layer:
            return []
        if len(layer) > limit:
            if rng is None:
                raise TooManyBranches(len(layer), limit)
            return sampled(rng)
    return list(layer.values())


def _b_upgrade_tier(
    state: ItemState, p: Mapping[str, object], data: CraftData, weight: WeightFn
) -> list[tuple[ItemState, float]]:
    """Upgrading Forgemark: one mod per use moves to the best tier of its family
    (same side+type, spawns on the base) available at min(ilvl, max_ilvl)."""
    max_ilvl = p.get("max_ilvl")
    cap = state.ilvl if max_ilvl is None else min(state.ilvl, int(max_ilvl))
    base = _base_of(state, data)
    out = []
    for pm in state.mods:
        if pm.fractured:
            continue
        orig = data.mods.get(pm.mod_id)
        if orig is None:
            continue
        higher = [
            m
            for m in data.mods.values()
            if m.side == orig.side
            and m.type == orig.type
            and not m.essence
            and m.domain == "item"
            and m.level <= cap
            and m.level > orig.level
            and data.spawns_on(m, base)
        ]
        if not higher:
            continue
        best = max(higher, key=lambda m: m.level)
        new_pm = _placed_mod(
            best, fractured=pm.fractured, desecrated=pm.desecrated, unrevealed=pm.unrevealed
        )
        st = replace(state, mods=tuple(new_pm if x is pm else x for x in state.mods))
        out.append((st, 1.0))
    return out


def _branches(
    state: ItemState,
    rule: RuleLike,
    data: CraftData,
    *,
    desecrated_pool: PoolFn | None,
    weight: WeightFn,
    rng: random.Random | None = None,
    goal: TargetFn | None = None,
    max_branches: int = MAX_EXACT_BRANCHES,
    direct: bool = False,
) -> list[tuple[ItemState, float]]:
    """``(state, weight)`` branches of one rule use. ``direct`` (Monte Carlo callers with
    an ``rng``) samples add/reforge draws instead of enumerating them first."""
    kind, p = rule.kind, rule.params
    if kind in ("upgrade", "add"):
        plan = (_plan_upgrade if kind == "upgrade" else _plan_add)(state, p, data, weight)
        if plan is None:
            return []
        return _add_branches(state, plan, rng, max_branches, direct)
    if kind == "remove":
        return _b_remove(state, p, data, weight)
    if kind == "remove_add":
        return _b_remove_add(state, p, data, weight)
    if kind == "essence":
        return _b_essence(state, p, data, weight)
    if kind == "desecrate":
        return _b_desecrate(state, p, data, weight, desecrated_pool, goal)
    if kind == "fracture":
        return _b_fracture(state, p, data, weight)
    if kind == "reforge":
        return _b_reforge(state, p, data, weight, rng, max_branches, direct)
    if kind == "upgrade_tier":
        return _b_upgrade_tier(state, p, data, weight)
    if kind == "reroll_values":
        return [(state, 1.0)]  # Divine / the Blessed: values only, mods unchanged
    raise NotModelled(f"effect kind {kind!r} is not modelled")


def _normalised(branches: list[tuple[ItemState, float]]) -> list[tuple[float, ItemState]]:
    total = sum(w for _, w in branches)
    if total <= 0:
        return []
    return [(w / total, st) for st, w in branches]


def _pick(
    branches: list[tuple[ItemState, float]],
    rng: random.Random,
) -> tuple[ItemState, float]:
    total = sum(w for _, w in branches)
    x = rng.random() * total
    acc = 0.0
    for st, w in branches:
        acc += w
        if x <= acc:
            return st, w / total
    st, w = branches[-1]
    return st, w / total


def outcomes(
    state: ItemState,
    rule: RuleLike,
    data: CraftData,
    *,
    desecrated_pool: PoolFn | None = None,
    weight: WeightFn = equal_tier_weight,
    rng: random.Random | None = None,
    max_branches: int = MAX_EXACT_BRANCHES,
    goal: TargetFn | None = None,
) -> list[tuple[float, ItemState]]:
    """``(probability, resulting state)`` pairs summing to 1 (empty: the rule cannot be
    used on this state). Exact while the branch count is at most ``max_branches``; beyond
    that ONE sampled outcome with probability 1.0 is returned when ``rng`` is given (the
    probability then means "this run", not a distribution), else :class:`TooManyBranches`
    is raised. ``goal`` tells a desecration which mods the player is after (the player
    keeps a set offering one, see :func:`_b_desecrate`); other kinds ignore it."""
    branches = _branches(
        state,
        rule,
        data,
        desecrated_pool=desecrated_pool,
        weight=weight,
        rng=rng,
        goal=goal,
        max_branches=max_branches,
    )
    if len(branches) > max_branches:
        if rng is None:
            raise TooManyBranches(len(branches), max_branches)
        st, _ = _pick(branches, rng)
        return [(1.0, st)]
    return _normalised(branches)


def p_success(
    state: ItemState,
    rule: RuleLike,
    target: TargetFn,
    data: CraftData,
    *,
    desecrated_pool: PoolFn | None = None,
    weight: WeightFn = equal_tier_weight,
    single_hit: bool = False,
) -> float:
    """Probability that one use of ``rule`` lands on a state matching ``target``.

    ``single_hit=True`` promises that ONE added mod can satisfy ``target`` on its own
    (a "gain a wanted mod" / "keep every wanted mod" goal). Wide multi-draw adds (Alchemy)
    then use the exact recursion; without it they fall back to a seeded Monte Carlo, because
    the recursion silently returns 0.0 for targets needing several added mods.

    - ``desecrate`` follows spec 4.1: success if ANY offered mod matches;
      ``p_set = 1 - (1 - p_hit) ** options`` and Abyssal Echoes rerolls the whole set,
      ``p = 1 - (1 - p_set) ** (1 + reroll_options)``.
    - ``upgrade``/``add`` with several draws (Alchemy, Greater Exaltation): a small set
      space enumerates the real outcome states (exact, any ``target``); a wide one uses
      the exact recursion "at least one drawn mod matches ``target`` on its own" when
      ``single_hit`` is set, else a 4096-run seeded Monte Carlo.
    - everything else: share of the outcome weight that matches. 0.0 when nothing can
      happen (no outcome, zero total weight)."""
    kind, p = rule.kind, rule.params
    if kind == "desecrate":
        return _p_desecrate(state, p, data, weight, desecrated_pool, target)
    if kind in ("upgrade", "add"):
        plan = (_plan_upgrade if kind == "upgrade" else _plan_add)(state, p, data, weight)
        if plan is None:
            return 0.0
        if not plan.draw_sides:
            return 1.0 if target(replace(state, rarity=plan.rarity)) else 0.0
        return _p_added(state, plan, target, single_hit)
    branches = _branches(state, rule, data, desecrated_pool=desecrated_pool, weight=weight)
    return _hit_share(branches, target)


def expected_attempts(p: float) -> float:
    """Geometric expectation; ``inf`` for an impossible step."""
    return 1.0 / p if p > 0 else math.inf


def sample(
    state: ItemState,
    rule: RuleLike,
    rng: random.Random,
    data: CraftData,
    *,
    desecrated_pool: PoolFn | None = None,
    weight: WeightFn = equal_tier_weight,
    goal: TargetFn | None = None,
) -> ItemState:
    """One Monte Carlo draw of the rule's outcome (for pools too wide to enumerate); the
    same distribution as :func:`outcomes` (``goal`` as there)."""
    branches = _branches(
        state,
        rule,
        data,
        desecrated_pool=desecrated_pool,
        weight=weight,
        rng=rng,
        goal=goal,
        direct=True,
    )
    if not branches or sum(w for _, w in branches) <= 0:
        raise ValueError(f"rule {rule.kind!r} has no outcome on this state")
    st, _ = _pick(branches, rng)
    return st
