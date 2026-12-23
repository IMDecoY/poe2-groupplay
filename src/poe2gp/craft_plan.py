"""Craft planner engine: pure functions that turn an item state + targets into ranked
next steps. No DB, no network, no randomness; counts ("3 of 9 prefix families are
targets"), never odds.

Rules encoded (lessons L1-L6 of the 2026-12-13 sceptre craft, see the spec):
  L1 side omens (Exaltation / Coronation / Necromancy) only when both sides have room
  L2 Perfect Essence / Alloy + Crystallisation is "certain" only when the removal is
     certain and the new mod fits (see :func:`_essence_rare_actions`)
  L3 desecration = reveal 3 options, pick 1
  L4 Whittling + Chaos removes the lowest-level modifier: offered only if that is junk
  L5 no Orb of Alteration: a failed Transmute/Augment start burns the base
  L6 with the other side full, an added mod must land on the side that has room

Entry points: :func:`validate_targets`, :func:`next_actions`, :func:`route`,
:func:`from_item_state`.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from poe2gp.craft_data import (
    ARMOUR_CLASSES,
    POE2DB_CLASS_TO_REPOE,
    WEAPON_CLASSES,
    Base,
    CraftData,
    EssenceEffect,
    Mod,
    ModFamily,
)
from poe2gp.craft_effects import (
    LABEL_RANK,
    effective_rule,
    find_omen,
    game_text,
    rule_for_currency,
    rule_label,
    side_omen,
)
from poe2gp.craft_estimate import Estimate, estimate_for, tries_from_p
from poe2gp.craft_rules import RULE_BY_NAME, Rule
from poe2gp.craft_sim import (
    ItemState as SimState,
)
from poe2gp.craft_sim import (
    NotModelled,
    PlacedMod,
    PoolFn,
    TooManyBranches,
    outcomes,
    p_success,
)

if TYPE_CHECKING:  # contract lives in craft_item.py (parallel worker)
    from poe2gp.craft_item import ItemState

logger = logging.getLogger(__name__)

SIDES = ("prefix", "suffix")
_PLURAL = {"prefix": "prefixes", "suffix": "suffixes"}
_OTHER = {"prefix": "suffix", "suffix": "prefix"}
_EXPLICIT_KINDS = ("normal", "desecrated", "crafted", "fractured")
_REMOVABLE_KINDS = ("normal", "desecrated", "crafted")
_CAP = {"normal": 0, "magic": 1, "rare": 3}
_BASIS_GAME = "game data"
_BASIS_OBS = "observed in 1.0"
_BASIS_UNV = "unverified"

# bone families by RePoE item class (Quiver is a jewellery class but takes Jawbones)
_JAWBONE = frozenset(
    c for label in WEAPON_CLASSES for c in POE2DB_CLASS_TO_REPOE.get(label, ())
) | {"Quiver"}
_RIB = frozenset(c for label in ARMOUR_CLASSES for c in POE2DB_CLASS_TO_REPOE.get(label, ()))
_COLLARBONE = frozenset({"Amulet", "Ring", "Belt"})


# --------------------------------------------------------------------------- public model


@dataclass(frozen=True)
class Target:
    family_type: str  # Mod.type, e.g. "AlliesInPresenceAllDamage"
    side: str  # "prefix" | "suffix"
    min_tier: int | None = None  # in-game tier number: T1 best; mod must be <= min_tier


@dataclass(frozen=True)
class CurrencyUse:
    name: str
    qty: int
    price_div: float | None  # unit price in divines (None = no market price)


@dataclass(frozen=True)
class Note:
    text: str
    basis: str  # "game data" | "observed in 1.0" | "unverified"


@dataclass(frozen=True)
class Action:
    kind: str
    title: str
    currencies: tuple[CurrencyUse, ...] = ()
    omen: str | None = None
    omen_reason: str = ""
    certainty: str = "random"  # "certain" | "choice" | "random"
    explanation: str = ""
    pool_count: str | None = None
    removal_target: str | None = None
    notes: tuple[Note, ...] = ()
    cost_div: float | None = None  # per attempt, omen included; None if a price is missing
    cost_ex: float | None = None
    missing_prices: tuple[str, ...] = ()
    omen_price_div: float | None = None
    target_risk: str | None = None  # set when the removal may hit a target
    tries_est: int | None = None  # expected tries, equal mod odds; None = can't be modelled
    cost_est_div: float | None = None  # cost_div * tries_est when both are known
    estimate_note: str = ""  # why tries_est is unknown
    omen_text: str = ""  # the omen's description in the loaded game data (verbatim)
    labels: tuple[str, ...] = ()  # rule labels involved, worst first (GAME ... CONFLICT)
    loss_pct: float | None = None  # removal steps: chance (%) that a wanted modifier is lost


@dataclass(frozen=True)
class PlanMod:
    mod_id: str | None
    side: str  # "prefix" | "suffix" (implicit/rune/enchant keep their kind)
    family_type: str  # Mod.type
    groups: tuple[str, ...]
    level: int | None  # None = unknown (alloy / unreadable); never guessed as 0
    kind: str  # normal | desecrated | crafted | fractured | implicit | rune | enchant
    tier: int | None = None
    text: str = ""
    values: tuple[tuple[float, float, float], ...] = ()  # (value, min, max) per roll


@dataclass(frozen=True)
class PlanState:
    base: Base
    ilvl: int
    rarity: str  # Normal | Magic | Rare | ...
    mods: tuple[PlanMod, ...] = ()
    corrupted: bool = False
    tiers_known: bool = True
    unresolved: int = 0  # mod lines the parser could not match


def from_item_state(state: ItemState) -> PlanState:
    """Adapt a resolved ``craft_item.ItemState`` (duck-typed, no import at runtime)."""
    mods = []
    for m in state.mods:
        raw_values = getattr(m, "values", ()) or ()
        values = tuple(t for v in raw_values for t in _value_triples(v))
        mods.append(
            PlanMod(
                mod_id=getattr(m, "mod_id", None),
                side=str(m.side),
                family_type=str(m.family_type or ""),
                groups=tuple(m.groups or ()),
                level=None if m.level is None else int(m.level),
                kind=str(m.kind),
                tier=m.tier,
                text=str(getattr(m, "text", "") or ""),
                values=values,  # type: ignore[arg-type]
            )
        )
    unresolved = getattr(state, "unresolved", ()) or ()
    return PlanState(
        base=state.base,
        ilvl=int(state.ilvl),
        rarity=str(state.rarity),
        mods=tuple(mods),
        corrupted=bool(state.corrupted),
        tiers_known=bool(getattr(state, "tiers_known", True)),
        unresolved=unresolved if isinstance(unresolved, int) else len(unresolved),
    )


_ROLL_RE = re.compile(r"(-?\d+(?:\.\d+)?)\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)")


def _value_triples(v: object) -> list[tuple[float, float, float]]:
    """(value, min, max) per roll. Accepts the raw item line ("1 to 20(16-22) added ...",
    "+161(150-164) to maximum Mana": one triple per "value(min-max)" pair, so hybrids and
    two-number lines give several) or an already-parsed triple."""
    try:
        if isinstance(v, str):
            return [(float(a), float(b), float(c)) for a, b, c in _ROLL_RE.findall(v)]
        if isinstance(v, (tuple, list)) and len(v) == 3:
            return [(float(v[0]), float(v[1]), float(v[2]))]
        value = getattr(v, "value", None)
        lo = getattr(v, "min", getattr(v, "low", None))
        hi = getattr(v, "max", getattr(v, "high", None))
        if value is not None and lo is not None and hi is not None:
            return [(float(value), float(lo), float(hi))]
    except (TypeError, ValueError):
        pass
    return []


# --------------------------------------------------------------------------- context


SYNTH_PREFIX = "essence:"


def _norm(text: str) -> str:
    """Compare mod texts across RePoE ("(15-20)%") and poe2db ("(15 — 20) %") spellings."""
    return re.sub(r"[^0-9a-z]+", "", text.lower())


def _norm_item_text(text: str) -> str:
    """Like :func:`_norm` for text copied from an item: drop the rolled value that the
    advanced format prints before its range ("16(15-20)%" -> "(15-20)%")."""
    return _norm(re.sub(r"[\d.]+(?=\()", "", text))


# public names (craft_item imports these); the private spellings stay as aliases
normalise_text = _norm
normalise_item_text = _norm_item_text


def synthetic_family(effect: EssenceEffect) -> str:
    """Target family id for an essence/alloy effect that has no RePoE mod."""
    return SYNTH_PREFIX + _norm(effect.text)


@dataclass(frozen=True)
class _EssOpt:
    effect: EssenceEffect
    mod: Mod
    tier: int | None  # tier of the granted mod in its family (T1 best)

    @property
    def family_type(self) -> str:
        return self.mod.type

    @property
    def side(self) -> str:
        return self.effect.side


@dataclass
class _Ctx:
    data: CraftData
    base: Base
    ilvl: int
    normal: dict[tuple[str, str], ModFamily]
    desec: dict[tuple[str, str], ModFamily]
    ess: list[_EssOpt]
    sim_data: CraftData  # data + synthetic essence-only mods, for the simulator

    def groups_of(self, t: Target) -> tuple[str, ...]:
        key = (t.side, t.family_type)
        for pool in (self.normal, self.desec):
            if key in pool:
                return pool[key].groups
        for o in self.ess:
            if (o.side, o.family_type) == key:
                return o.mod.groups
        return ()

    def target_label(self, t: Target) -> str:
        """What you can actually get for target ``t`` at this item level: the best AVAILABLE
        tier's text (never a tier the item level cannot roll)."""
        for pool in (self.normal, self.desec):
            fam = pool.get((t.side, t.family_type))
            avail = [x for x in fam.tiers if x.available] if fam is not None else []
            if fam is not None and avail:
                text = " / ".join(avail[0].mod.text.splitlines())
                if avail[0].tier != 1:
                    text += f" (T1 needs ilvl {fam.tiers[0].mod.level})"
                return text
        return self.label(t.side, t.family_type)

    def mod_text(self, m: PlanMod) -> str:
        """Text of the tier a mod on the item has (its own range, not T1's)."""
        fam = self.normal.get((m.side, m.family_type)) or self.desec.get((m.side, m.family_type))
        if fam is not None and m.tier is not None:
            for x in fam.tiers:
                if x.tier == m.tier:
                    return " / ".join(x.mod.text.splitlines())
        return self.label(m.side, m.family_type, m.text)

    def label(self, side: str, ftype: str, fallback: str = "") -> str:
        for pool in (self.normal, self.desec):
            fam = pool.get((side, ftype))
            if fam is not None and fam.label:
                return " / ".join(fam.label.splitlines())
        for o in self.ess:
            if (o.side, o.family_type) == (side, ftype):
                return o.mod.text
        return fallback or ftype


def _opt_text(opt: _EssOpt) -> str:
    """What an essence/alloy grants, exactly as the data shows it."""
    return " / ".join(opt.mod.text.splitlines())


def item_family(item_class: str) -> str | None:
    """Craft family of an item class as the rules' ``applies_to`` names it: Weapon, Quiver,
    Armour, Belt, Amulet, Ring, Jewel (None = not craftable by these materials)."""
    if item_class == "Quiver":
        return "Quiver"
    if item_class in _JAWBONE:
        return "Weapon"
    if item_class in _RIB:
        return "Armour"
    if item_class in ("Amulet", "Ring", "Belt", "Jewel"):
        return item_class
    return None


def _make_ctx(base: Base, ilvl: int, data: CraftData) -> _Ctx:
    normal = {(f.side, f.type): f for f in data.pool(base, ilvl)}
    desec = {(f.side, f.type): f for f in data.pool(base, ilvl, source="desecration")}
    index: dict[tuple[str, str], list[Mod]] = {}
    for m in data.mods.values():
        index.setdefault((_norm(m.text), m.side), []).append(m)
    ess: list[_EssOpt] = []
    seen: set[tuple[str, str, str]] = set()
    for e in data.essences_for(base.item_class):
        linked = False
        for mod in index.get((_norm(e.text), e.side), ()):
            if not mod.essence and (mod.side, mod.type) not in normal:
                continue
            key = (e.currency, mod.side, mod.type)
            if key in seen:
                continue
            seen.add(key)
            tier: int | None = 1 if mod.essence else None
            fam = normal.get((mod.side, mod.type))
            if fam is not None:
                for t in fam.tiers:
                    if t.mod.id == mod.id:
                        tier = t.tier
            ess.append(_EssOpt(e, mod, tier))
            linked = True
        if not linked and _norm(e.text):
            # no RePoE mod behind this effect: only the essence/alloy itself can add it
            fid = synthetic_family(e)
            if (e.currency, e.side, fid) in seen:
                continue
            seen.add((e.currency, e.side, fid))
            synth = Mod(fid, "", e.side, fid, (fid,), e.req_level, e.text, (), "item", True)
            ess.append(_EssOpt(e, synth, 1))
    ess.sort(key=lambda o: (o.effect.currency, -o.mod.level))
    synth = {o.mod.id: o.mod for o in ess if o.mod.id not in data.mods}
    sim_data = replace(data, mods={**data.mods, **synth}) if synth else data
    return _Ctx(data, base, ilvl, normal, desec, ess, sim_data)


def _best_tier(fam: ModFamily | None) -> int | None:
    if fam is None:
        return None
    avail = [t.tier for t in fam.tiers if t.available]
    return min(avail) if avail else None


def _tier_ok(min_tier: int | None, tier: int | None) -> bool:
    return min_tier is None or tier is None or tier <= min_tier


# --------------------------------------------------------------------------- public helpers


@dataclass(frozen=True)
class EssenceTarget:
    """A modifier family that only essences/alloys can add on a base's item class."""

    family_type: str  # real Mod.type, or "essence:<normalised text>" when RePoE has no mod
    side: str
    text: str  # as the data shows it
    currencies: tuple[str, ...]
    applies_to: str  # "magic" | "rare" | "both"


def essence_targets(base: Base, data: CraftData) -> list[EssenceTarget]:
    """Essence/alloy-only families for ``base``'s item class (not in the normal or
    desecration pool), sorted by side then text."""
    ctx = _make_ctx(base, 999, data)
    groups: dict[tuple[str, str], list[_EssOpt]] = {}
    for o in ctx.ess:
        key = (o.side, o.family_type)
        if key in ctx.normal or key in ctx.desec:
            continue
        groups.setdefault(key, []).append(o)
    out = []
    for (side, ftype), opts in groups.items():
        best = max(opts, key=lambda o: o.mod.level)
        kinds = {o.effect.applies_to for o in opts}
        out.append(
            EssenceTarget(
                family_type=ftype,
                side=side,
                text=_opt_text(best),
                currencies=tuple(sorted({o.effect.currency for o in opts})),
                applies_to=kinds.pop() if len(kinds) == 1 else "both",
            )
        )
    out.sort(key=lambda e: (e.side, e.text))
    return out


def target_label(target: Target, base: Base, ilvl: int, data: CraftData) -> str:
    """The label next_actions shows for a missing target: the best tier available at
    ``ilvl`` ("(T1 needs ilvl N)" when T1 is out of reach), or the essence text."""
    return _make_ctx(base, ilvl, data).target_label(target)


# --------------------------------------------------------------------------- targets


def validate_targets(
    targets: Sequence[Target], base: Base, ilvl: int, data: CraftData
) -> list[str]:
    """Human-readable errors; empty list = the targets can be planned."""
    errors: list[str] = []
    ctx = _make_ctx(base, ilvl, data)
    for side in SIDES:
        n = sum(1 for t in targets if t.side == side)
        if n > 3:
            errors.append(f"Too many {side} targets: {n} (an item holds at most 3 per side).")
    seen: set[tuple[str, str]] = set()
    for t in targets:
        name = ctx.label(t.side, t.family_type)
        if t.side not in SIDES:
            errors.append(f"Target {t.family_type}: side must be prefix or suffix.")
            continue
        if (t.side, t.family_type) in seen:
            errors.append(f"Target {name} ({t.side}) is listed twice.")
            continue
        seen.add((t.side, t.family_type))
        sources = _tiers_by_source(ctx, t)
        if not sources:
            errors.append(
                f"{name} ({t.side}) cannot be crafted on {base.name} at item level {ilvl}."
            )
            continue
        if t.min_tier is not None:
            if t.min_tier < 1:
                errors.append(f"{name}: minimum tier must be 1 or higher.")
            elif not any(tier is None or tier <= t.min_tier for tier in sources.values()):
                best = min(x for x in sources.values() if x is not None)
                errors.append(
                    f"{name}: tier {t.min_tier} is not reachable at item level {ilvl} "
                    f"(best available is T{best})."
                )
    # two targets sharing a group can never coexist
    by_group: dict[str, list[Target]] = {}
    for t in targets:
        for g in ctx.groups_of(t):
            by_group.setdefault(g, []).append(t)
    reported: set[frozenset[str]] = set()
    for g, ts in by_group.items():
        uniq = {(t.side, t.family_type) for t in ts}
        if len(uniq) > 1:
            key = frozenset(f"{s}:{f}" for s, f in uniq)
            if key not in reported:
                reported.add(key)
                names = ", ".join(sorted(ctx.label(s, f) for s, f in uniq))
                errors.append(f"Targets share the modifier group {g} and cannot coexist: {names}.")
    return errors


def _tiers_by_source(ctx: _Ctx, t: Target) -> dict[str, int | None]:
    """Where a target can come from -> best tier number that source gives (None unknown)."""
    out: dict[str, int | None] = {}
    key = (t.side, t.family_type)
    best = _best_tier(ctx.normal.get(key))
    if best is not None:
        out["normal"] = best
    best_d = _best_tier(ctx.desec.get(key))
    if best_d is not None and ctx.base.item_class in (_JAWBONE | _RIB | _COLLARBONE):
        out["desecration"] = best_d
    ess = [o for o in ctx.ess if (o.side, o.family_type) == key]
    if ess:
        known = [o.tier for o in ess if o.tier is not None]
        out["essence"] = min(known) if known else None
    return out


# --------------------------------------------------------------------------- item analysis


@dataclass
class _View:
    """Derived facts about a state for one set of targets."""

    state: PlanState
    ctx: _Ctx
    targets: Sequence[Target]
    explicit: list[PlanMod]
    removable: list[PlanMod]
    cap: int
    used: dict[str, int]
    room: dict[str, int]
    missing: list[Target]

    def is_target(self, m: PlanMod) -> bool:
        return any(_matches(t, m) for t in self.targets)

    def side_mods(self, side: str, *, removable_only: bool = False) -> list[PlanMod]:
        src = self.removable if removable_only else self.explicit
        return [m for m in src if m.side == side]

    def groups_on_item(self) -> set[str]:
        return {g for m in self.explicit for g in m.groups}

    def missing_on(self, side: str) -> list[Target]:
        return [t for t in self.missing if t.side == side]


def _matches(t: Target, m: PlanMod) -> bool:
    if t.family_type.startswith(SYNTH_PREFIX):
        return (
            m.side == t.side
            and m.kind in _EXPLICIT_KINDS
            and (
                m.family_type == t.family_type
                or _norm_item_text(m.text) == t.family_type[len(SYNTH_PREFIX) :]
            )
        )
    return (
        m.side == t.side
        and m.family_type == t.family_type
        and m.kind in _EXPLICIT_KINDS
        and _tier_ok(t.min_tier, m.tier)
    )


def _view(state: PlanState, targets: Sequence[Target], ctx: _Ctx) -> _View:
    explicit = [m for m in state.mods if m.kind in _EXPLICIT_KINDS and m.side in SIDES]
    removable = [m for m in explicit if m.kind in _REMOVABLE_KINDS]
    cap = _CAP.get(state.rarity.lower(), 0)
    used = {s: sum(1 for m in explicit if m.side == s) for s in SIDES}
    room = {s: max(0, cap - used[s]) for s in SIDES}
    missing = [t for t in targets if not any(_matches(t, m) for m in explicit)]
    return _View(state, ctx, targets, explicit, removable, cap, used, room, missing)


def _mod_label(ctx: _Ctx, m: PlanMod) -> str:
    tier = f" T{m.tier}" if m.tier is not None else ""
    return f"{ctx.mod_text(m)} ({m.side}{tier})"


def _blocked_by_group(v: _View, t: Target) -> list[PlanMod]:
    """Explicit mods that stop target ``t`` from being added (shared group or same family)."""
    groups = set(v.ctx.groups_of(t))
    return [
        m
        for m in v.explicit
        if (m.side == t.side and m.family_type == t.family_type) or groups & set(m.groups)
    ]


def _available_families(v: _View, side: str, source: str) -> list[ModFamily]:
    pool = v.ctx.normal if source == "normal" else v.ctx.desec
    on_item = {(m.side, m.family_type) for m in v.explicit}
    groups = v.groups_on_item()
    return [
        f
        for (s, ftype), f in pool.items()
        if s == side
        and (s, ftype) not in on_item
        and not groups & set(f.groups)
        and any(t.available for t in f.tiers)
    ]


def _reachable(v: _View, t: Target, source: str) -> bool:
    """Can a random add from ``source`` ("normal"/"desecration") land target ``t``?"""
    fams = {(f.side, f.type): f for f in _available_families(v, t.side, source)}
    fam = fams.get((t.side, t.family_type))
    if fam is None:
        return False
    best = _best_tier(fam)
    return best is not None and (t.min_tier is None or best <= t.min_tier)


def _pool_count(v: _View, sides: Iterable[str], source: str) -> str | None:
    parts = []
    for side in sides:
        fams = _available_families(v, side, source)
        k = sum(1 for t in v.missing_on(side) if _reachable(v, t, source))
        parts.append(f"{k} of {len(fams)} {side} families are targets")
    return " and ".join(parts) if parts else None


# --------------------------------------------------------------------------- simulator bridge


class Goal:
    """Which placed mods satisfy which target; ``count`` = targets currently satisfied."""

    def __init__(self, ids: Sequence[frozenset[str]]) -> None:
        self.ids = list(ids)

    def count(self, st: SimState) -> int:
        placed = {m.mod_id for m in st.mods}
        return sum(1 for ids in self.ids if ids & placed)


def target_ids(ctx: _Ctx, t: Target) -> frozenset[str]:
    """Mod ids that satisfy target ``t``: every tier at or above its minimum tier, from the
    normal pool, the desecration pool and essences."""
    ids: set[str] = set()
    for pool in (ctx.normal, ctx.desec):
        fam = pool.get((t.side, t.family_type))
        if fam is not None:
            ids.update(x.mod.id for x in fam.tiers if _tier_ok(t.min_tier, x.tier))
    for o in ctx.ess:
        if (o.side, o.family_type) == (t.side, t.family_type) and _tier_ok(t.min_tier, o.tier):
            ids.add(o.mod.id)
    return frozenset(ids)


def sim_inputs(ctx: _Ctx, state: PlanState, targets: Sequence[Target]) -> tuple[SimState, Goal]:
    """The simulator's view of ``state``: explicit mods only (implicits/runes never take
    part in craft rolls), plus the goal that tells which of them are targets. Mods the
    parser could not link to a data id get a synthetic id so they still count."""
    ids = [set(target_ids(ctx, t)) for t in targets]
    placed: list[PlacedMod] = []
    for i, m in enumerate(state.mods):
        if m.kind not in _EXPLICIT_KINDS or m.side not in SIDES:
            continue
        mid = m.mod_id or f"plan:{i}"
        for t, bucket in zip(targets, ids, strict=True):
            if _matches(t, m):
                bucket.add(mid)
        placed.append(
            PlacedMod(
                mid,
                m.side,
                m.level or 0,
                tuple(m.groups),
                fractured=m.kind == "fractured",
                desecrated=m.kind == "desecrated",
            )
        )
    rarity = state.rarity.lower()
    sim = SimState(
        state.base.id,
        tuple(state.base.tags),
        state.base.item_class,
        state.ilvl,
        rarity if rarity in _CAP else "rare",
        tuple(placed),
    )
    return sim, Goal([frozenset(b) for b in ids])


def desecrated_pool_fn(data: CraftData) -> PoolFn:
    """``desecrated_pool(tag)`` for the simulator: the desecrated-domain mods that spawn on
    ``tag`` (the pool an omen such as Sovereign / Liege / Blackblooded names). A plain bone
    names no tag; the simulator then reveals the item's normal eligible mods plus the
    desecrated ones for its class."""

    def pool(tag: str) -> list[Mod]:
        return list(data.desecrated.get(tag, ()))

    return pool


def step_probability(
    ctx: _Ctx,
    sim: SimState,
    goal: Goal,
    rule: Rule,
    *,
    mode: str = "gain",
    success: Callable[[SimState], bool] | None = None,
) -> float | None:
    """Chance one use of ``rule`` on ``sim`` satisfies one more target ("gain") or loses
    none ("keep", for removals), or satisfies the custom ``success`` test; ``None`` when
    the simulator does not model the rule."""
    before = goal.count(sim)

    def ok(st: SimState) -> bool:
        if success is not None:
            return success(st)
        return goal.count(st) > before if mode == "gain" else goal.count(st) >= before

    try:
        return p_success(
            sim,
            rule,
            ok,
            ctx.sim_data,
            desecrated_pool=desecrated_pool_fn(ctx.data),
            single_hit=True,  # gain / keep: one added modifier is enough, the fast exact path
        )
    except (NotModelled, TooManyBranches) as exc:
        logger.info("simulator cannot price %s here: %s", rule.name, exc)
        return None


def _est_rule(currency: str, omen: str | None, guaranteed: str | None) -> Rule | None:
    base = rule_for_currency(currency)
    if base is None:
        return None
    omens = (RULE_BY_NAME[omen],) if omen and omen in RULE_BY_NAME else ()
    try:
        return effective_rule(base, omens, guaranteed=guaranteed)
    except ValueError as exc:  # omen does not modify this currency
        logger.info("no effective rule for %s + %s: %s", currency, omen, exc)
        return None


def _est(
    v: _View,
    currency: str,
    omen: str | None = None,
    *,
    guaranteed: str | None = None,
    mode: str = "gain",
    fill: Sequence[Target] | None = None,
    state: PlanState | None = None,
) -> Estimate:
    """Expected tries (ceil(1/p)) of ``currency`` (+ ``omen``) from the simulator under the
    equal-tier-weight assumption.

    With ``fill`` the goal is exactly those targets (not the whole craft) and the chance is
    chained over them (one hit each, most likely first): the sum of 1/p_j. An empty ``fill``
    or a target that cannot be reached gives an unknown estimate, never a partial one.

    ``mode="keep"`` is for removals: a miss destroys a wanted modifier and cannot be retried,
    so the estimate is one use plus the chance to lose a wanted modifier (``p_loss``)."""
    rule = _est_rule(currency, omen, guaranteed)
    if rule is None:
        return Estimate(None, "no rule for this step; odds not modelled")
    if fill is not None and not fill:
        return Estimate(None, "no target left for this step")
    sim, goal = sim_inputs(v.ctx, state or v.state, list(fill) if fill is not None else v.targets)
    p = step_probability(v.ctx, sim, goal, rule, mode=mode)
    if p is None:
        return Estimate(None, "the simulator does not model this step")
    if mode == "keep":  # p = 0: every removable modifier is wanted, so the removal always hurts
        return Estimate(1, "", p_loss=max(0.0, 1.0 - p))
    if p <= 0:
        return Estimate(None, "no wanted modifier can roll here")
    if fill is None or len(fill) <= 1:
        return Estimate(tries_from_p(p), "")
    total = 1 / p
    remaining = list(fill)
    ids = {id(t): target_ids(v.ctx, t) for t in remaining}
    for _ in range(len(remaining) - 1):
        pick = _best_fill(v.ctx, sim, rule, remaining, ids)
        if pick is None:
            return Estimate(None, "a later target cannot be added after the earlier ones")
        remaining.remove(pick[0])
        sim = pick[1]
        p = step_probability(v.ctx, sim, goal, rule, mode=mode)
        if not p or p <= 0:
            return Estimate(None, "a later target cannot be added after the earlier ones")
        total += 1 / p
    return Estimate(tries_from_p(1 / total), "")


def _best_fill(
    ctx: _Ctx,
    sim: SimState,
    rule: Rule,
    remaining: list[Target],
    ids: dict[int, frozenset[str]],
) -> tuple[Target, SimState] | None:
    """The fill target the rule most likely lands next and the state after it did (its most
    likely outcome). Read from the simulator's outcomes of ``rule`` itself, so a desecration
    bone draws from the desecrated pool and an essence from its own mod."""
    had = {m.mod_id for m in sim.mods}
    best: tuple[float, Target, SimState] | None = None
    for t in remaining:
        wanted = ids[id(t)]

        def lands(st: SimState, wanted: frozenset[str] = wanted) -> bool:
            return bool(wanted & ({m.mod_id for m in st.mods} - had))

        try:
            # ``goal`` makes a desecration show the mod of THIS target, as p_success does
            outs = outcomes(
                sim, rule, ctx.sim_data, desecrated_pool=desecrated_pool_fn(ctx.data), goal=lands
            )
        except (NotModelled, TooManyBranches) as exc:
            logger.info("cannot chain %s over the fill targets: %s", rule.name, exc)
            return None
        hits = [(p, st) for p, st in outs if lands(st)]
        if not hits:
            continue
        weight = sum(p for p, _st in hits)
        if best is None or weight > best[0]:
            best = (weight, t, max(hits, key=lambda h: h[0])[1])
    if best is None:
        return None
    return best[1], best[2]


# public names for craft_methods (the method comparison builds on the same context)
Ctx = _Ctx
make_ctx = _make_ctx
tier_ok = _tier_ok


def _target_names(v: _View, ts: Iterable[Target]) -> str:
    return "; ".join(f"{v.ctx.target_label(t)} ({t.side})" for t in ts)


# --------------------------------------------------------------------------- action builder


class _Mk:
    """Builds Actions with costs, scrubbed text and shared notes."""

    def __init__(
        self,
        prices: Mapping[str, float],
        exalted_per_divine: float | None,
        shared_notes: tuple[Note, ...] = (),
        data: CraftData | None = None,
    ) -> None:
        self.prices = prices
        self.epd = exalted_per_divine
        self.shared = shared_notes
        self.data = data

    def _labels(self, names: Sequence[str], omen: str | None) -> tuple[str, ...]:
        """Distinct rule labels of the currencies + omen used, worst first."""
        if self.data is None:
            return ()
        rules: list[Rule] = []
        for name in (*names, *([omen] if omen else [])):
            rule = rule_for_currency(name)
            if rule is not None:
                rules.append(rule)
        found = {rule_label(self.data, r) for r in rules}
        return tuple(sorted(found, key=lambda lab: -LABEL_RANK[lab]))

    def __call__(
        self,
        kind: str,
        title: str,
        *,
        uses: Sequence[tuple[str, int]] = (),
        omen: str | None = None,
        omen_reason: str = "",
        certainty: str = "random",
        explanation: str = "",
        pool_count: str | None = None,
        removal_target: str | None = None,
        notes: Sequence[Note] = (),
        target_risk: str | None = None,
        est: Estimate | None = None,
    ) -> Action:
        currencies = tuple(CurrencyUse(n, q, self.prices.get(n)) for n, q in uses)
        omen_price = self.prices.get(omen) if omen else None
        missing = [c.name for c in currencies if c.price_div is None]
        if omen and omen_price is None:
            missing.append(omen)
        cost: float | None = None
        if uses and not missing:
            cost = sum(c.qty * (c.price_div or 0.0) for c in currencies) + (omen_price or 0.0)
        cost_ex = cost * self.epd if cost is not None and self.epd else None
        all_notes = tuple(Note(n.text, n.basis) for n in (*notes, *self.shared))
        omen_text = game_text(self.data, omen) if omen and self.data is not None else ""
        est = est or estimate_for(kind, certainty)
        cost_est = cost * est.tries if cost is not None and est.tries is not None else None
        loss_pct = None if est.p_loss is None else round(est.p_loss * 100, 1)
        return Action(
            kind=kind,
            title=title,
            currencies=currencies,
            omen=omen,
            omen_reason=omen_reason,
            certainty=certainty,
            explanation=explanation,
            pool_count=pool_count,
            removal_target=removal_target,
            notes=all_notes,
            cost_div=cost,
            cost_ex=cost_ex,
            missing_prices=tuple(missing),
            omen_price_div=omen_price,
            target_risk=target_risk,
            tries_est=est.tries,
            cost_est_div=cost_est,
            estimate_note=est.note,
            omen_text=omen_text,
            labels=self._labels([n for n, _ in uses], omen),
            loss_pct=loss_pct,
        )


def _shared_notes(state: PlanState) -> tuple[Note, ...]:
    notes = []
    if not state.tiers_known:
        notes.append(
            Note(
                "Plain copy: modifier tiers are unknown, so minimum-tier targets cannot be "
                "checked. Paste with Ctrl+Alt+C for tiers.",
                _BASIS_GAME,
            )
        )
    if state.unresolved:
        notes.append(
            Note(
                f"{state.unresolved} modifier line(s) could not be matched; slot counts may be "
                "off by that many.",
                _BASIS_GAME,
            )
        )
    return tuple(notes)


# --------------------------------------------------------------------------- helpers


def _unread_reason(state: PlanState) -> str:
    n = state.unresolved
    return f"{n} line(s) on the item could not be read; the removal may hit them"


def _omen_for_side(currency: str, side: str) -> str | None:
    """Name of the omen that keeps ``currency`` on ``side``, read from the rules registry
    (``None`` when the registry has no such omen: the caller then offers no omen step)."""
    rule = side_omen(currency, side)
    return rule.name if rule is not None else None


def _side_omen_pair(currency: str) -> str:
    """ "X (prefixes) or Y (suffixes)" from the rules; says so when the rules have none."""
    pre, suf = _omen_for_side(currency, "prefix"), _omen_for_side(currency, "suffix")
    if pre is None and suf is None:
        return f"the rules list no side omen for {currency}"
    parts = [f"{name} ({label})" for name, label in ((pre, "prefixes"), (suf, "suffixes")) if name]
    return "use " + " or ".join(parts)


def _omen_with(currency: str, **params: object) -> str | None:
    """Name of the omen modifying ``currency`` with the given rule params (Light =
    only_desecrated, Whittling = lowest_level, Abyssal Echoes = reroll_options)."""
    rule = find_omen(currency, **params)
    return rule.name if rule is not None else None


def _add_plan(
    room: Mapping[str, int], wanted: set[str], noun: str, currency: str
) -> tuple[str | None, str, list[str]] | None:
    """L1: decide the side omen for an add. Returns (omen, reason, sides the add can reach)
    or None when no side with room has a wanted target."""
    rooms = [s for s in SIDES if room[s] > 0]
    cand = [s for s in SIDES if s in rooms and s in wanted]
    if not cand:
        return None
    if len(rooms) == 2:
        if len(cand) == 1:
            side = cand[0]
            omen = _omen_for_side(currency, side)
            if omen is None:  # the rules have no side omen for this currency
                return (
                    None,
                    f"both sides have room and only {side} targets are missing, but no omen "
                    f"for {currency} is known: the modifier can land on either side",
                    list(SIDES),
                )
            return (
                omen,
                f"both sides have room and only {side} targets are missing; the omen keeps "
                f"the new modifier on the {side} side",
                [side],
            )
        return (None, "no omen needed: targets are still missing on both sides", list(SIDES))
    open_side = rooms[0]
    full = _OTHER[open_side]
    return (
        None,
        f"no omen: {_PLURAL[full]} full, {noun} can only add a {open_side}",
        [open_side],
    )


def _omen_for(plan: tuple[str | None, str, list[str]], currency: str) -> str | None:
    omen, _, sides = plan
    return omen if omen is None else _omen_for_side(currency, sides[0])


def _blocked(mk: _Mk, title: str, explanation: str) -> Action:
    return mk("blocked", title, certainty="certain", explanation=explanation)


def _plural_n(n: int, singular: str, plural: str) -> str:
    return singular if n == 1 else plural


def _group_conflict(v: _View, opt_groups: Iterable[str]) -> bool:
    return bool(set(opt_groups) & v.groups_on_item())


def _bone_for(item_class: str) -> str | None:
    if item_class in _JAWBONE:
        return "Preserved Jawbone"
    if item_class in _RIB:
        return "Preserved Rib"
    if item_class in _COLLARBONE:
        return "Preserved Collarbone"
    return None


def _blockers(v: _View) -> list[PlanMod]:
    """Junk (non-target, removable) mods standing between us and a missing target."""
    out: list[PlanMod] = []
    for t in v.missing:
        if v.room[t.side] == 0:
            out += [m for m in v.side_mods(t.side, removable_only=True) if not v.is_target(m)]
        out += [
            m
            for m in _blocked_by_group(v, t)
            if m in v.removable and not v.is_target(m)  # wrong-tier copies count as junk
        ]
    seen: set[PlanMod] = set()
    uniq = []
    for m in out:
        if m not in seen:
            seen.add(m)
            uniq.append(m)
    return uniq


Scored = list[tuple[int, Action]]


# --------------------------------------------------------------------------- normal / magic


def _normal_actions(v: _View, mk: _Mk) -> Scored:
    out: Scored = []
    burn = Note(
        "PoE2 has no Orb of Alteration: a failed start burns the base "
        "(there is no cheap reroll of a bad magic item).",
        _BASIS_OBS,
    )
    ess = _magic_essence_opts(v)
    if ess:
        opt, _t = ess[0]
        out.append(
            (
                10,
                mk(
                    "start_essence",
                    f"Orb of Transmutation, then {opt.effect.currency}",
                    uses=[("Orb of Transmutation", 1), (opt.effect.currency, 1)],
                    certainty="random",
                    explanation=(
                        f"Transmute makes a magic item with 1 random modifier. If that modifier "
                        f"is a target or harmless, apply {opt.effect.currency}: it makes the "
                        f"item rare and adds {_opt_text(opt)} "
                        f"({opt.side}) as a guaranteed modifier. If the random modifier is junk "
                        "it stays on the item, so weigh that against burning the base."
                    ),
                    notes=[
                        burn,
                        Note("Essence mods ignore item level (observed in 1.0).", _BASIS_OBS),
                    ],
                ),
            )
        )
    wanted = {t.side for t in v.missing if _reachable(v, t, "normal")}
    sides = [s for s in SIDES if s in wanted] or list(SIDES)
    out.append(
        (
            20,
            mk(
                "start",
                "Orb of Transmutation + Orb of Augmentation",
                uses=[("Orb of Transmutation", 1), ("Orb of Augmentation", 1)],
                certainty="random",
                explanation=(
                    "Gives a magic item with up to 2 random modifiers. Keep it if at least one "
                    "is a target, then continue with a Regal Orb."
                ),
                pool_count=_pool_count(v, sides, "normal"),
                notes=[burn],
            ),
        )
    )
    return out


def _magic_essence_opts(v: _View) -> list[tuple[_EssOpt, Target]]:
    """Magic-to-rare essences whose guaranteed mod is a missing target (best mod first)."""
    out: list[tuple[_EssOpt, Target]] = []
    for opt in sorted(v.ctx.ess, key=lambda o: -o.mod.level):
        if opt.effect.applies_to != "magic":
            continue
        for t in v.missing:
            if (t.side, t.family_type) != (opt.side, opt.family_type):
                continue
            if not _tier_ok(t.min_tier, opt.tier) or _group_conflict(v, opt.mod.groups):
                continue
            out.append((opt, t))
    # one option per target: the highest-level mod that meets the minimum tier
    best: dict[tuple[str, str], tuple[_EssOpt, Target]] = {}
    for opt, t in out:
        best.setdefault((t.side, t.family_type), (opt, t))
    return list(best.values())


def _magic_actions(v: _View, mk: _Mk) -> Scored:
    out: Scored = []
    for opt, _t in _magic_essence_opts(v):
        out.append(
            (
                10,
                mk(
                    "essence_magic",
                    opt.effect.currency,
                    uses=[(opt.effect.currency, 1)],
                    certainty="certain",
                    explanation=(
                        f"Makes the item rare and adds {_opt_text(opt)} "
                        f"({opt.side}) as a guaranteed modifier"
                        + (f" (T{opt.tier})" if opt.tier is not None else "")
                        + ". The existing modifier stays."
                    ),
                    notes=[Note("Essence mods ignore item level (observed in 1.0).", _BASIS_OBS)],
                ),
            )
        )
    # Regal: the item becomes rare, so both sides have room (L1 uses rare capacity)
    rare_room = {s: 3 - v.used[s] for s in SIDES}
    wanted = {t.side for t in v.missing if _reachable(v, t, "normal")}
    plan = _add_plan(rare_room, wanted, "a Regal", "Regal Orb")
    if plan is not None:
        omen = _omen_for(plan, "Regal Orb")
        notes = [Note("Regal adds one random modifier; the existing modifier stays.", _BASIS_GAME)]
        if omen and mk.prices.get(omen) is None:
            notes.append(Note(f"{omen} has no market price; check the trade site.", _BASIS_GAME))
        junk = [m for m in v.explicit if not v.is_target(m)]
        if junk:
            notes.append(
                Note(
                    "The existing modifier is not a target and will stay on the rare item; "
                    "plan a removal step or accept it.",
                    _BASIS_GAME,
                )
            )
        out.append(
            (
                20,
                mk(
                    "regal",
                    "Regal Orb" + (f" + {omen}" if omen else ""),
                    uses=[("Regal Orb", 1)],
                    omen=omen,
                    omen_reason=plan[1],
                    certainty="random",
                    explanation="Upgrades the magic item to rare, adding one random modifier.",
                    pool_count=_pool_count(v, plan[2], "normal"),
                    notes=notes,
                    est=_est(v, "Regal Orb", omen),
                ),
            )
        )
    open_sides = [s for s in SIDES if v.room[s] > 0 and s in wanted]
    if len(v.explicit) == 1 and open_sides:
        out.append(
            (
                25,
                mk(
                    "augment",
                    "Orb of Augmentation",
                    uses=[("Orb of Augmentation", 1)],
                    certainty="random",
                    explanation=(
                        "Adds a random modifier to the open "
                        f"{open_sides[0]} slot of the magic item."
                    ),
                    pool_count=_pool_count(v, open_sides, "normal"),
                    est=_est(v, "Orb of Augmentation"),
                    notes=[
                        Note(
                            "PoE2 has no Orb of Alteration: a failed start burns the base.",
                            _BASIS_OBS,
                        )
                    ],
                ),
            )
        )
    return out


# --------------------------------------------------------------------------- rare: adds


def _rare_actions(v: _View, mk: _Mk) -> Scored:
    out: Scored = []
    out += _essence_rare_actions(v, mk)
    out += _exalt_actions(v, mk)
    out += _desecration_actions(v, mk)
    blockers = _blockers(v)
    if blockers:
        out += _removal_actions(v, mk, blockers)
    return out


def _essence_rare_actions(v: _View, mk: _Mk) -> Scored:
    """Perfect Essence / Alloy (+ Crystallisation) that grant a missing target (L2)."""
    out: Scored = []
    ctx = v.ctx
    for opt in ctx.ess:
        e = opt.effect
        if e.applies_to != "rare":
            continue
        t = next(
            (
                t
                for t in v.missing
                if (t.side, t.family_type) == (opt.side, opt.family_type)
                and _tier_ok(t.min_tier, opt.tier)
            ),
            None,
        )
        if t is None:
            continue
        added = opt.side
        conflicts = [m for m in v.explicit if set(m.groups) & set(opt.mod.groups)]
        label = f"{_opt_text(opt)} ({added})"
        notes = [Note("Essence mods ignore item level (observed in 1.0).", _BASIS_OBS)]
        if not e.removes_random:
            if v.room[added] > 0 and not conflicts:
                out.append(
                    (
                        10,
                        mk(
                            "essence",
                            e.currency,
                            uses=[(e.currency, 1)],
                            certainty="certain",
                            explanation=f"Adds {label} as a guaranteed modifier.",
                            notes=notes,
                        ),
                    )
                )
            continue
        cands = []
        for side in SIDES:
            rem = v.side_mods(side, removable_only=True)
            if not rem:
                continue
            free_after = v.room[added] + (1 if side == added else 0)
            if free_after <= 0:
                continue  # the new mod has no slot: impossible, not offered
            conflict_here = [m for m in conflicts if m in rem]
            if conflicts and not conflict_here:
                continue  # the group stays on the item, the add would fail
            targets_in = [m for m in rem if v.is_target(m)]
            if len(targets_in) == len(rem):
                continue  # every removable mod on this side is a target
            fractured = any(m.kind == "fractured" and m.side == side for m in v.explicit)
            certain = (
                not v.state.corrupted
                and len(rem) == 1
                and not targets_in
                and not fractured
                and not conflicts
                and not v.state.unresolved
            )
            cands.append((not certain, len(targets_in), len(rem), side, rem, targets_in, certain))
        if not cands:
            continue
        cands.sort(key=lambda c: c[:4])
        _, _, _, side, rem, targets_in, certain = cands[0]
        omen = _omen_for_side(e.currency, side)
        if omen is None:
            continue  # the registry has no omen for this essence: no removal-side step
        if len(rem) == 1:
            removal = _mod_label(ctx, rem[0])
        else:
            removal = f"one of {len(rem)} {_PLURAL[side]}: " + ", ".join(
                _mod_label(ctx, m) for m in rem
            )
        if certain:
            reason = (
                f"the {side} side holds exactly one removable modifier and it is not a target, "
                "so the removal is certain"
            )
            risk = "The only removable modifier on that side goes; nothing else is touched."
        else:
            n = len(rem)
            k = len(targets_in)
            risk = f"removes 1 of {n} {_PLURAL[side] if n != 1 else side}; " + (
                f"{k} {_plural_n(k, 'is a target', 'are targets')} "
                f"({', '.join(_mod_label(ctx, m) for m in targets_in)})"
                if k
                else "none is a target"
            )
            if any(m.kind == "fractured" and m.side == side for m in v.explicit):
                risk += "; the side also holds a fractured modifier (not assumed to be skipped)"
            if conflicts:
                risk += (
                    "; the group of the new modifier is already on the item "
                    f"({conflicts[0].family_type})"
                )
            reason = "restricts the removal to the side with the fewest target mods"
            if v.state.unresolved:
                reason += "; " + _unread_reason(v.state)
                risk += "; " + _unread_reason(v.state)
        out.append(
            (
                10 if certain else 40,
                mk(
                    "essence",
                    f"{e.currency} + {omen}",
                    uses=[(e.currency, 1)],
                    omen=omen,
                    omen_reason=reason,
                    certainty="certain" if certain else "random",
                    explanation=f"Adds {label} as a guaranteed modifier. {risk}",
                    removal_target=removal,
                    notes=notes,
                    est=None if certain else _est(v, e.currency, omen, guaranteed=opt.mod.id),
                    target_risk=(
                        f"removes 1 of {len(rem)} {_PLURAL[side] if len(rem) != 1 else side}; "
                        f"{len(targets_in)} "
                        f"{_plural_n(len(targets_in), 'is a target', 'are targets')}"
                        if targets_in
                        else None
                    ),
                ),
            )
        )
    return out


_GE = RULE_BY_NAME["Greater Exalted Orb"]
_PE = RULE_BY_NAME["Perfect Exalted Orb"]


def _exalt_actions(v: _View, mk: _Mk, fill: Sequence[Target] | None = None) -> Scored:
    wanted = {t.side for t in v.missing if _reachable(v, t, "normal")}
    plan = _add_plan(v.room, wanted, "an Exalted", "Exalted Orb")
    if plan is None:
        return []
    omen = _omen_for(plan, "Exalted Orb")
    sides = plan[2]
    targets_here = [t for t in v.missing if t.side in sides and _reachable(v, t, "normal")]
    notes = [
        Note(
            "Greater / Perfect Exalted Orbs raise the minimum modifier level to "
            f"{_GE.params['min_level']} / {_PE.params['min_level']} "
            f"(rule label {_GE.label}: poe2db).",
            _BASIS_UNV,
        )
    ]
    if any(t.min_tier is not None for t in targets_here):
        notes.append(
            Note(
                "The tier is rolled too: a target modifier below your minimum tier counts as "
                "junk and needs a removal step.",
                _BASIS_GAME,
            )
        )
    last = sum(v.room[s] for s in sides) == 1
    return [
        (
            30 if last else 20,
            mk(
                "exalt",
                "Exalted Orb" + (f" + {omen}" if omen else ""),
                uses=[("Exalted Orb", 1)],
                omen=omen,
                omen_reason=plan[1],
                certainty="random",
                explanation=(
                    "Adds one random modifier. Still missing: " + _target_names(v, targets_here)
                ),
                pool_count=_pool_count(v, sides, "normal"),
                notes=notes,
                est=_est(v, "Exalted Orb", omen, fill=fill),
            ),
        )
    ]


def _desecration_actions(v: _View, mk: _Mk, fill: Sequence[Target] | None = None) -> Scored:
    bone = _bone_for(v.ctx.base.item_class)
    if bone is None:
        return []
    wanted = {t.side for t in v.missing if _reachable(v, t, "desecration")}
    plan = _add_plan(v.room, wanted, "a Desecration", bone)
    if plan is None:
        return []
    omen = _omen_for(plan, bone)
    sides = plan[2]
    targets_here = [t for t in v.missing if t.side in sides and _reachable(v, t, "desecration")]
    notes = [
        Note("Revealing offers 3 modifiers and you pick 1.", _BASIS_OBS),
        Note(
            "A plain bone reveals the item's normal modifiers plus the desecrated ones for "
            "this item class (pool rule label LIKELY).",
            _BASIS_UNV,
        ),
        Note("Preserved Jawbone gave the lowest tier (T7) in one observation.", _BASIS_OBS),
        Note("Ancient bones = higher tiers.", _BASIS_UNV),
    ]
    echoes = _omen_with(bone, reroll_options=1)
    if echoes is not None:
        notes.append(
            Note(f"{echoes} (optional) lets you reroll the revealed options once.", _BASIS_GAME)
        )
    last = sum(v.room[s] for s in sides) == 1
    return [
        (
            20 if last else 30,
            mk(
                "desecrate",
                f"{bone}" + (f" + {omen}" if omen else ""),
                uses=[(bone, 1)],
                omen=omen,
                omen_reason=plan[1],
                certainty="choice",
                explanation=(
                    "Adds an unrevealed desecrated modifier; reveal it and pick 1 of 3 options. "
                    "Still missing: " + _target_names(v, targets_here)
                ),
                pool_count=_pool_count(v, sides, "desecration"),
                notes=notes,
                est=_est(v, bone, omen, fill=fill),
            ),
        )
    ]


# --------------------------------------------------------------------------- rare: removals


def _removal_actions(v: _View, mk: _Mk, blockers: list[PlanMod]) -> Scored:
    out: Scored = []
    ctx = v.ctx
    skip_notes: list[Note] = []
    if any(v.room[m.side] == 0 for m in blockers):  # Whittling would otherwise be considered
        if v.state.unresolved:
            skip_notes.append(
                Note(
                    f"Whittling skipped: {v.state.unresolved} line(s) on the item could not be "
                    "read and may be the lowest-level modifier.",
                    _BASIS_GAME,
                )
            )
        if not v.state.tiers_known:
            skip_notes.append(Note("Whittling skipped: it needs tiers.", _BASIS_GAME))
        if any(m.level is None for m in v.explicit):
            skip_notes.append(
                Note(
                    "Whittling skipped: a modifier's level is unknown (alloy/unreadable); "
                    "Whittling needs every level.",
                    _BASIS_GAME,
                )
            )
    sides = [s for s in SIDES if any(m.side == s for m in blockers)]
    for side in sides:
        rem = v.side_mods(side, removable_only=True)
        other_rem = v.side_mods(_OTHER[side], removable_only=True)
        need_omen = bool(other_rem)
        pool = rem if need_omen else v.removable
        targets_in = [m for m in pool if v.is_target(m)]
        fractured = any(m.kind == "fractured" and m.side == side for m in v.explicit)
        n, k = len(pool), len(targets_in)
        unread = v.state.unresolved > 0
        if n == 1 and not targets_in and not fractured and not unread:
            risk, certain = "the only removable modifier on that side; certain.", True
        elif k:
            verb = _plural_n(k, "is a target", "are targets")
            risk = f"removes 1 of {n} {_PLURAL[side]}; {k} {verb}."
            certain = False
        else:
            risk = f"removes 1 of {n} {_PLURAL[side]}; none is a target, any removal is fine."
            if n == 1 and unread and not fractured:
                risk = (
                    f"removes the only readable modifier on that side; {_unread_reason(v.state)}."
                )
            certain = False
        removal = (
            _mod_label(ctx, pool[0])
            if n == 1
            else f"one of {n}: " + ", ".join(_mod_label(ctx, m) for m in pool)
        )
        reason_omen = (
            f"keeps the removal on the {side} side; the {_OTHER[side]} side holds removable "
            "modifiers"
            if need_omen
            else f"no omen: only {_PLURAL[side]} can be removed"
        )
        if unread:
            reason_omen += "; " + _unread_reason(v.state)
        omen = _omen_for_side("Orb of Annulment", side) if need_omen else None
        out.append(
            (
                45 if certain else 50,
                mk(
                    "annul",
                    "Orb of Annulment" + (f" + {omen}" if omen else ""),
                    uses=[("Orb of Annulment", 1)],
                    omen=omen,
                    omen_reason=reason_omen,
                    certainty="certain" if certain else "random",
                    explanation=f"Removes a {side} to free the slot: {risk}",
                    removal_target=removal,
                    target_risk=risk.rstrip(".") if k else None,
                    notes=skip_notes,
                    est=_est(v, "Orb of Annulment", omen, mode="keep"),
                ),
            )
        )
        chaos = _chaos_action(
            v, mk, side, pool, targets_in, need_omen, rem_label=removal, notes=skip_notes
        )
        if chaos is not None:
            out.append((55, chaos))
    if not skip_notes:
        out += _whittling_action(v, mk, blockers)
    desec_junk = [m for m in blockers if m.kind == "desecrated"]
    light = _omen_with("Orb of Annulment", only_desecrated=True)
    if desec_junk and light is not None:
        all_des = [m for m in v.explicit if m.kind == "desecrated"]
        tgt = [m for m in all_des if v.is_target(m)]
        certain = len(all_des) == 1 and not tgt and not v.state.unresolved
        label = (
            _mod_label(ctx, all_des[0])
            if len(all_des) == 1
            else f"one of {len(all_des)} desecrated modifiers: "
            + ", ".join(_mod_label(ctx, m) for m in all_des)
        )
        risk = (
            "the only desecrated modifier; certain."
            if certain
            else f"removes 1 of {len(all_des)} desecrated modifiers; {len(tgt)} "
            f"{_plural_n(len(tgt), 'is a target', 'are targets')}."
        )
        if tgt:
            light_reason = (
                "removes only desecrated modifiers, but "
                f"{len(tgt)} of {len(all_des)} desecrated modifiers "
                f"{_plural_n(len(tgt), 'is a target', 'are targets')}"
            )
        else:
            light_reason = "removes only desecrated modifiers, so targets stay safe"
        if v.state.unresolved:
            light_reason += "; " + _unread_reason(v.state)
        out.append(
            (
                44 if certain else 52,
                mk(
                    "light_annul",
                    f"Orb of Annulment + {light}",
                    uses=[("Orb of Annulment", 1)],
                    omen=light,
                    omen_reason=light_reason,
                    certainty="certain" if certain else "random",
                    explanation=f"Removes a desecrated junk modifier: {risk}",
                    removal_target=label,
                    target_risk=risk.rstrip(".") if tgt else None,
                    notes=skip_notes,
                    est=_est(v, "Orb of Annulment", light, mode="keep"),
                ),
            )
        )
    return out


def _landing(v: _View, removed_sides: Iterable[str]) -> tuple[list[str], str]:
    """L6: sides a Chaos replacement can land on, plus a sentence explaining it."""
    removed = set(removed_sides)
    room = dict(v.room)
    for s in removed:
        room[s] += 1
    sides = [s for s in SIDES if room[s] > 0]
    if len(removed) == 1:
        (r,) = removed
        other = _OTHER[r]
        if v.room[other] == 0 and v.room[r] == 0:
            return [r], (
                f"The {_PLURAL[other]} are full, so the new modifier must be a {r}: it "
                f"lands on the {r} side."
            )
    return sides, "The new modifier is random and can land on any side with room."


def _chaos_action(
    v: _View,
    mk: _Mk,
    side: str,
    pool: list[PlanMod],
    targets_in: list[PlanMod],
    need_omen: bool,
    *,
    rem_label: str,
    notes: Sequence[Note] = (),
) -> Action | None:
    landing, sentence = _landing(v, {side})
    if not any(t.side in landing and _reachable(v, t, "normal") for t in v.missing):
        return None
    n, k = len(pool), len(targets_in)
    omen = _omen_for_side("Chaos Orb", side) if need_omen else None
    risk = f"removes 1 of {n} {_PLURAL[side]}; " + (
        f"{k} {_plural_n(k, 'is a target', 'are targets')}" if k else "none is a target"
    )
    return mk(
        "chaos",
        "Chaos Orb" + (f" + {omen}" if omen else ""),
        uses=[("Chaos Orb", 1)],
        omen=omen,
        omen_reason=(
            f"keeps the removal on the {side} side"
            if need_omen
            else f"no omen: only {_PLURAL[side]} can be removed"
        ),
        certainty="random",
        explanation=f"Replaces a {side}: {risk}, then adds a random modifier. {sentence}",
        pool_count=_pool_count(v, landing, "normal"),
        removal_target=rem_label,
        target_risk=risk if k else None,
        notes=notes,
        est=_est(v, "Chaos Orb", omen),
    )


def _whittling_action(v: _View, mk: _Mk, blockers: list[PlanMod]) -> Scored:
    """L4: Whittling + Chaos removes the lowest-level modifier; only when that is junk."""
    if not v.explicit or any(m.level is None for m in v.explicit):
        return []
    lowest = min(m.level for m in v.explicit if m.level is not None)
    tied = [m for m in v.explicit if m.level == lowest]
    if any(m.kind not in _REMOVABLE_KINDS or v.is_target(m) for m in tied):
        return []
    if not any(m in blockers for m in tied):
        return []
    whittling = _omen_with("Chaos Orb", lowest_level=True)
    if whittling is None:
        return []
    landing, sentence = _landing(v, {m.side for m in tied})
    if not any(t.side in landing and _reachable(v, t, "normal") for t in v.missing):
        return []
    names = ", ".join(_mod_label(v.ctx, m) for m in tied)
    return [
        (
            53,
            mk(
                "whittle",
                f"Chaos Orb + {whittling}",
                uses=[("Chaos Orb", 1)],
                omen=whittling,
                omen_reason=f"removes the lowest-level modifier (level {lowest}): {names}",
                certainty="random",
                explanation=(
                    f"The lowest-level modifier is {names} (level {lowest}) and it is not a "
                    f"target, so the removal is safe; the replacement is random. {sentence}"
                ),
                pool_count=_pool_count(v, landing, "normal"),
                removal_target=names,
                est=_est(v, "Chaos Orb", whittling),
            ),
        )
    ]


# --------------------------------------------------------------------------- done / entry


def _done_actions(v: _View, mk: _Mk) -> list[Action]:
    acts = [
        mk(
            "done",
            "Done: every target is on the item",
            certainty="certain",
            explanation="All targets are present; no further step is needed.",
        )
    ]
    below = []
    for m in v.explicit:
        if v.is_target(m) and any(val < hi for val, _lo, hi in m.values):
            below.append(_mod_label(v.ctx, m))
    if below:
        acts.append(
            mk(
                "divine",
                "Divine Orb (optional)",
                uses=[("Divine Orb", 1)],
                certainty="random",
                explanation=(
                    "Re-rolls the values of all modifiers; these target rolls are below their "
                    "maximum: " + ", ".join(below) + ". A reroll can also lower them."
                ),
            )
        )
    return acts


def next_actions(
    state: PlanState,
    targets: Sequence[Target],
    prices: Mapping[str, float],
    data: CraftData,
    *,
    exalted_per_divine: float | None = None,
) -> list[Action]:
    """Ranked next steps (best first) for ``state`` towards ``targets``.

    A corrupted item (T4.11), an unsupported rarity, invalid targets or a dead end yield a
    single ``blocked`` action with no currencies that says why."""
    mk = _Mk(prices, exalted_per_divine, _shared_notes(state), data)
    if state.corrupted:
        return [
            _blocked(
                mk,
                "Item is corrupted",
                "Corrupted items cannot be modified any further, so there is nothing to plan.",
            )
        ]
    rarity = state.rarity.lower()
    if rarity not in _CAP:
        return [
            _blocked(
                mk,
                f"{state.rarity} items cannot be crafted",
                "Only Normal, Magic and Rare items are planned.",
            )
        ]
    errors = validate_targets(targets, state.base, state.ilvl, data)
    if errors:
        return [_blocked(mk, "Targets cannot be planned", " ".join(errors))]
    if not targets:
        return [_blocked(mk, "No targets", "Pick at least one modifier you want.")]
    ctx = _make_ctx(state.base, state.ilvl, data)
    v = _view(state, targets, ctx)
    if not v.missing:
        return _done_actions(v, mk)
    if rarity == "normal":
        scored = _normal_actions(v, mk)
    elif rarity == "magic":
        scored = _magic_actions(v, mk)
    else:
        scored = _rare_actions(v, mk)
    scored.sort(key=lambda p: p[0])  # stable: equal priority keeps generation order
    if not scored:
        return [
            _blocked(
                mk,
                "No safe step found",
                "Every slot that blocks the missing targets holds a target, a fractured or "
                "enchanted modifier, or the missing modifiers cannot be added with the "
                "currencies this planner knows: " + _target_names(v, v.missing),
            )
        ]
    acts = [a for _, a in scored]
    if all(r == 0 for r in v.room.values()) and all(a.target_risk for a in acts):
        first = acts[0]
        acts.append(
            mk(
                "stop",
                "Stop here",
                certainty="certain",
                explanation=(
                    "Item is full. Every remaining step can remove a target: e.g. "
                    f"{first.currencies[0].name if first.currencies else first.title} "
                    f"{first.target_risk}. Stopping here is a valid choice."
                ),
            )
        )
    return acts


# --------------------------------------------------------------------------- route


def route(
    base: Base,
    ilvl: int,
    targets: Sequence[Target],
    prices: Mapping[str, float],
    data: CraftData,
    *,
    exalted_per_divine: float | None = None,
) -> list[Action]:
    """A fixed sequence of decision points from a white base. Every step says what to hope
    for and what to do if it misses; nothing is promised. Each step's odds come from the
    simulator over the targets that step fills (equal tier weights: an estimate), and a
    step the simulator cannot model says so instead of guessing."""
    mk = _Mk(prices, exalted_per_divine, (), data)
    errors = validate_targets(targets, base, ilvl, data)
    if errors:
        return [_blocked(mk, "Targets cannot be planned", " ".join(errors))]
    if not targets:
        return [_blocked(mk, "No targets", "Pick at least one modifier you want.")]
    ctx = _make_ctx(base, ilvl, data)
    white = PlanState(base, ilvl, "Normal", ())
    vn = _view(white, targets, ctx)
    vr = _view(replace(white, rarity="Rare"), targets, ctx)  # every slot open
    normal_t = [t for t in targets if _reachable(vr, t, "normal")]
    steps: list[Action] = []

    # 1. start (L5)
    starts = sorted(_normal_actions(vn, mk), key=lambda p: p[0])
    start = starts[0][1]
    steps.append(
        replace(
            start,
            kind="route_start",
            explanation=start.explanation + " Hope for: a target modifier. If it misses, the "
            "base is burnt and you start again with a new base.",
        )
    )
    # 2. Regal (not needed when an essence upgrades the magic item)
    if start.kind != "start_essence" and normal_t:
        wanted = {t.side for t in normal_t}
        plan = _add_plan({s: 3 for s in SIDES}, wanted, "a Regal", "Regal Orb")
        if plan is not None:
            omen = _omen_for(plan, "Regal Orb")
            steps.append(
                mk(
                    "route_regal",
                    "Regal Orb" + (f" + {omen}" if omen else ""),
                    uses=[("Regal Orb", 1)],
                    omen=omen,
                    omen_reason=plan[1],
                    explanation=(
                        "Upgrades to rare with one more random modifier. Hope for a target. If "
                        "the magic item holds no target at all, a failed start is cheaper to "
                        "redo than to repair."
                    ),
                    pool_count=_pool_count(vr, plan[2], "normal"),
                    # a Regal upgrades a MAGIC item: estimate it on an empty magic one
                    est=_est(vr, "Regal Orb", omen, state=replace(white, rarity="Magic")),
                )
            )
    # 3. guaranteed adds: Perfect Essence / Alloy + Crystallisation (L2)
    best: dict[tuple[str, str], _EssOpt] = {}
    for opt in sorted(ctx.ess, key=lambda o: -o.mod.level):
        if opt.effect.applies_to != "rare":
            continue
        for t in targets:
            if (t.side, t.family_type) == (opt.side, opt.family_type) and _tier_ok(
                t.min_tier, opt.tier
            ):
                best.setdefault((t.side, t.family_type), opt)
    for (side, _ftype), opt in best.items():
        removes = opt.effect.removes_random
        steps.append(
            mk(
                "route_essence",
                opt.effect.currency,
                uses=[(opt.effect.currency, 1)],
                omen=_omen_for_side(opt.effect.currency, side) if removes else None,
                omen_reason=(
                    (
                        f"priced for the {side} side (the removal frees the slot the new "
                        f"modifier needs); "
                        + _side_omen_pair(opt.effect.currency)
                        + " for the side whose modifiers are all junk; the removal is "
                        "certain only when exactly one removable modifier sits there and the "
                        "new modifier still fits"
                    )
                    if removes
                    else ""
                ),
                explanation=(
                    f"Guaranteed {_opt_text(opt)} ({side}). "
                    + (
                        "It removes a random modifier, so use it when one side holds a single "
                        "junk modifier (paste the item to check that the step is certain)."
                        if removes
                        else "It removes nothing; the item needs a free slot."
                    )
                ),
                notes=[Note("Essence mods ignore item level (observed in 1.0).", _BASIS_OBS)],
            )
        )
    # 4. fill sides with Exalted (L1). The essence step fills its targets and the last slot
    # goes to desecration, so the Exalted estimate covers the remaining normal targets.
    ess_keys = set(best)
    desec_c = [
        t
        for t in targets
        if (t.side, t.family_type) not in ess_keys and _reachable(vr, t, "desecration")
    ]
    desec_pick = next((t for t in desec_c if t not in normal_t), desec_c[-1] if desec_c else None)
    if _bone_for(base.item_class) is None:  # no desecration for this class: Exalts cover it
        desec_pick = None
    desec_fill = [desec_pick] if desec_pick is not None else []
    exalt_fill = [
        t for t in normal_t if (t.side, t.family_type) not in ess_keys and t is not desec_pick
    ]
    for _, a in _exalt_actions(vr, mk, exalt_fill):
        steps.append(
            replace(
                a,
                kind="route_exalt",
                explanation=a.explanation + " Repeat while slots stay open. Hope for a target; "
                "when a side fills up, stop using the side omen (L1). Junk that lands goes to "
                "the fix step.",
            )
        )
    # 5. last open slot by desecration (L3)
    for _, a in _desecration_actions(vr, mk, desec_fill):
        steps.append(
            replace(
                a,
                kind="route_desecrate",
                explanation=a.explanation + " Keep the last open slot for this: you choose "
                "from 3 revealed options.",
            )
        )
    # 6. fix junk (removals)
    heavy = max(SIDES, key=lambda sd: (sum(1 for t in targets if t.side == sd), sd == "prefix"))
    steps.append(
        mk(
            "route_fix_annul",
            "Orb of Annulment + side Annulment omen",
            uses=[("Orb of Annulment", 1)],
            omen=_omen_for_side("Orb of Annulment", heavy),
            omen_reason=(
                f"priced for the {heavy} side (the side with the most targets fills first); "
                + _side_omen_pair("Orb of Annulment")
                + " for the side that holds the junk"
            ),
            explanation=(
                "If a junk modifier blocks a full side, remove it. Certain only when it is the "
                "only removable modifier on that side."
            ),
        )
    )
    whittling = _omen_with("Chaos Orb", lowest_level=True)
    if whittling is not None:
        steps.append(
            mk(
                "route_fix_whittling",
                f"Chaos Orb + {whittling}",
                uses=[("Chaos Orb", 1)],
                omen=whittling,
                omen_reason="removes the lowest-level modifier",
                explanation=(
                    "Only when the lowest-level modifier is junk (paste the item and the "
                    "planner names it). The replacement is random."
                ),
            )
        )
    light = _omen_with("Orb of Annulment", only_desecrated=True)
    if light is not None and any(_reachable(vr, t, "desecration") for t in targets):
        steps.append(
            mk(
                "route_fix_light",
                f"Orb of Annulment + {light}",
                uses=[("Orb of Annulment", 1)],
                omen=light,
                omen_reason="removes only desecrated modifiers",
                explanation="If the desecrated modifier you picked turns out to be junk.",
            )
        )
    return steps
