"""Craft estimates: tries from the simulator (equal tier odds), plan totals. No network."""

from __future__ import annotations

import math

from poe2gp.craft_data import load_craft_data
from poe2gp.craft_estimate import Estimate, estimate_for, plan_total, tries_from_p
from poe2gp.craft_plan import (
    Action,
    PlanMod,
    PlanState,
    Target,
    _make_ctx,
    _view,
    next_actions,
    route,
    sim_inputs,
    step_probability,
)
from poe2gp.craft_rules import RULE_BY_NAME


def test_estimate_certain() -> None:
    est = estimate_for("essence", "certain")
    assert est == Estimate(1, "")
    assert estimate_for("done", "certain").tries == 1


def test_estimate_unknown() -> None:
    for kind in ("chaos", "whittle", "annul", "start", "mystery"):
        est = estimate_for(kind, "random")
        assert est.tries is None and est.note, kind
    assert tries_from_p(0.0) is None
    # unknown tries -> no total cost estimate on a real action
    a = Action("chaos", "Chaos Orb", cost_div=0.5, tries_est=None, estimate_note="x")
    assert a.cost_est_div is None


def test_plan_total_at_least() -> None:
    a = Action("exalt", "x", cost_div=0.1, tries_est=3, cost_est_div=0.3)
    b = Action("done", "y", cost_div=0.2, tries_est=1, cost_est_div=0.2)
    u = Action("chaos", "z", cost_div=1.0, estimate_note="unknown")
    total, at_least = plan_total([a, b])
    assert round(total, 6) == 0.5 and not at_least
    total, at_least = plan_total([a, u, b])
    assert round(total, 6) == 0.5 and at_least
    assert plan_total([]) == (0.0, False)


_DATA = load_craft_data()


def test_route_estimates_regal_and_multi_target() -> None:
    if _DATA.empty:
        return
    base = _DATA.base_by_name("Clasped Sceptre")
    targets = [
        Target("LocalIncreasedSpiritPercent", "prefix"),
        Target("AlliesInPresenceLifeRegeneration", "suffix"),
        Target("IncreasedMana", "prefix"),
    ]
    by_kind = {a.kind: a for a in route(base, 76, targets, {"Regal Orb": 0.1}, _DATA)}
    regal, exalt = by_kind["route_regal"], by_kind["route_exalt"]
    assert regal.tries_est is not None
    assert regal.cost_est_div == regal.cost_div * regal.tries_est
    # Exalted fills several targets, so it needs more tries than one Regal hit
    assert exalt.tries_est is not None and exalt.tries_est > regal.tries_est


def test_tries_from_p() -> None:
    assert tries_from_p(0.5) == 2
    assert tries_from_p(1.0) == 1
    assert tries_from_p(0.3) == 4  # ceil(3.33)
    assert tries_from_p(0.0) is None


def test_exalt_tries_come_from_the_simulator() -> None:
    """The action's tries equal ceil(1/p) of the same craft_sim call, not a family count."""
    if _DATA.empty:
        return
    base = _DATA.base_by_name("Clasped Sceptre")
    target = Target("AlliesInPresenceAllDamage", "prefix")
    # three suffixes: only a prefix can land, so no side omen and a one-target pool
    fam = next(
        f for f in _DATA.pool(base, 76) if (f.side, f.type) == (target.side, target.family_type)
    )
    suffixes = [f for f in _DATA.pool(base, 76) if f.side == "suffix"][:3]
    mods = tuple(
        PlanMod(None, "suffix", f.type, f.groups, f.tiers[0].mod.level, "normal", 1, f.type)
        for f in suffixes
    )
    state = PlanState(base, 76, "Rare", mods)
    exalt = next(a for a in next_actions(state, [target], {}, _DATA) if a.kind == "exalt")
    ctx = _make_ctx(base, 76, _DATA)
    sim, goal = sim_inputs(ctx, state, [target])
    p = step_probability(ctx, sim, goal, RULE_BY_NAME["Exalted Orb"])
    assert p is not None and 0 < p < 1
    assert exalt.tries_est == math.ceil(1 / p - 1e-9)
    # all tiers of the family that the item level allows are equally likely: k of n prefixes
    avail = sum(1 for t in fam.tiers if t.available)
    prefixes = [x for x in _view(state, [target], ctx).ctx.normal.values() if x.side == "prefix"]
    total = sum(1 for f in prefixes for t in f.tiers if t.available)
    assert abs(p - avail / total) < 0.2  # same order: group exclusion trims the pool a little


def test_removal_steps_get_odds_too() -> None:
    """Chaos / Annulment used to be "not modelled"; the simulator prices them now."""
    if _DATA.empty:
        return
    base = _DATA.base_by_name("Clasped Sceptre")
    pool = _DATA.pool(base, 76)
    pre = [f for f in pool if f.side == "prefix"][:3]
    suf = [f for f in pool if f.side == "suffix"][:3]
    mods = tuple(
        PlanMod(None, f.side, f.type, f.groups, f.tiers[0].mod.level, "normal", 1, f.type)
        for f in (*pre, *suf)
    )
    state = PlanState(base, 76, "Rare", mods)
    wanted = Target(suf[0].type, "suffix")
    missing = Target([f for f in pool if f.side == "suffix"][5].type, "suffix")
    acts = next_actions(state, [wanted, missing], {"Chaos Orb": 0.1}, _DATA)
    removals = [a for a in acts if a.kind in {"annul", "chaos", "whittle"}]
    assert removals
    assert all(a.tries_est is not None for a in removals), [
        (a.kind, a.estimate_note) for a in removals
    ]
    # an Annulment that hits a wanted mod cannot be retried: one use + the chance to lose one
    annuls = [a for a in removals if a.kind == "annul"]
    assert annuls and all(a.tries_est == 1 and a.loss_pct is not None for a in annuls)
    assert all(0 <= a.loss_pct <= 100 for a in annuls)
    assert all(a.loss_pct is None for a in removals if a.kind == "chaos")


def _routes_view():
    base = _DATA.base_by_name("Clasped Sceptre")
    targets = [
        Target("AlliesInPresenceAllDamage", "prefix"),
        Target("LocalIncreasedSpiritPercent", "prefix"),
        Target("AlliesInPresenceIncreasedAttackSpeed", "suffix"),
    ]
    ctx = _make_ctx(base, 76, _DATA)
    return base, targets, ctx, _view(PlanState(base, 76, "Rare", ()), targets, ctx)


def test_fill_estimate_builds_its_goal_from_the_fill_targets_only() -> None:
    """route_exalt 27 vs 44 tries (final review R4 #11): a one-target fill is the chance of
    that target, not of any craft target."""
    if _DATA.empty:
        return
    from poe2gp.craft_plan import _est

    base, targets, ctx, view = _routes_view()
    state = PlanState(base, 76, "Rare", ())
    sim, goal_one = sim_inputs(ctx, state, [targets[0]])
    p_one = step_probability(ctx, sim, goal_one, RULE_BY_NAME["Exalted Orb"])
    sim, goal_all = sim_inputs(ctx, state, targets)
    p_all = step_probability(ctx, sim, goal_all, RULE_BY_NAME["Exalted Orb"])
    assert p_one < p_all  # the bug counted a hit on ANY target
    est = _est(view, "Exalted Orb", fill=[targets[0]])
    assert est.tries == tries_from_p(p_one) and est.tries != tries_from_p(p_all)
    chain = _est(view, "Exalted Orb", fill=targets)
    assert chain.tries is not None and chain.tries >= est.tries


def test_fill_estimate_is_unknown_not_optimistic() -> None:
    if _DATA.empty:
        return
    from poe2gp.craft_plan import _est

    _base, targets, _ctx, view = _routes_view()
    assert _est(view, "Exalted Orb", fill=[]).tries is None  # nothing to fill
    never = Target("AlliesInPresenceAllDamage", "suffix")  # wrong side: cannot roll
    unreachable = _est(view, "Exalted Orb", fill=[targets[0], never])
    assert unreachable.tries is None and unreachable.note


def test_missing_omens_never_print_none(monkeypatch) -> None:
    if _DATA.empty:
        return
    import poe2gp.craft_plan as cp

    monkeypatch.setattr(cp, "side_omen", lambda *_a, **_k: None)
    monkeypatch.setattr(cp, "find_omen", lambda *_a, **_k: None)
    base = _DATA.base_by_name("Clasped Sceptre")
    targets = [
        Target("AlliesInPresenceAllDamage", "prefix"),
        Target("AlliesInPresenceIncreasedAttackSpeed", "suffix"),
    ]
    steps = route(base, 76, targets, {}, _DATA)
    assert steps
    for a in steps:
        for text in (a.title, a.omen_reason, a.explanation, *(n.text for n in a.notes)):
            assert "None" not in text, (a.kind, text)
    kinds = {a.kind for a in steps}
    assert "route_fix_whittling" not in kinds and "route_fix_light" not in kinds


def test_keep_estimate_with_every_removable_mod_wanted_is_certain_loss() -> None:
    """p = 0 for "keep" means the removal always takes a wanted modifier: one use, 100% loss
    (not "no wanted modifier can roll")."""
    if _DATA.empty:
        return
    from poe2gp.craft_plan import _est

    base = _DATA.base_by_name("Clasped Sceptre")
    pool = _DATA.pool(base, 76)
    suf = [f for f in pool if f.side == "suffix"][:3]
    mods = tuple(
        PlanMod(None, "suffix", f.type, f.groups, f.tiers[0].mod.level, "normal", 1, f.type)
        for f in suf
    )
    state = PlanState(base, 76, "Rare", mods)
    targets = [Target(f.type, "suffix") for f in suf] + [Target("EssenceAuraEffect", "suffix")]
    view = _view(state, targets, _make_ctx(base, 76, _DATA))
    omen = RULE_BY_NAME["Omen of Dextral Annulment"].name
    est = _est(view, "Orb of Annulment", omen, mode="keep")
    assert est.tries == 1 and est.p_loss == 1.0
