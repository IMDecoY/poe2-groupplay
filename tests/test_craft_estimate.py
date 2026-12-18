"""Craft estimates (spec 4.2): equal tier odds, no network, hand-built families."""

from __future__ import annotations

from typing import Any, cast

from poe2gp.craft_data import ModFamily, Tier, load_craft_data
from poe2gp.craft_estimate import (
    Estimate,
    add_estimate,
    estimate_for,
    multi_add_estimate,
    plan_total,
    tries_from_p,
)
from poe2gp.craft_plan import Action, Target, route


def _fam(side: str, ftype: str, avail: list[bool]) -> ModFamily:
    tiers = tuple(Tier(cast(Any, None), i + 1, a) for i, a in enumerate(avail))
    return ModFamily(side, ftype, (ftype,), tiers)


# prefix: A has 3 allowed tiers, B 1 allowed + 1 too high ilvl; suffix: C has 2 allowed tiers
PREFIX = [_fam("prefix", "A", [True, True, True]), _fam("prefix", "B", [False, True])]
SUFFIX = [_fam("suffix", "C", [True, True])]
FAMS = {"prefix": PREFIX, "suffix": SUFFIX}


def test_estimate_certain() -> None:
    est = estimate_for("essence", "certain")
    assert est == Estimate(1, "")
    assert estimate_for("done", "certain").tries == 1


def test_estimate_exalt_side() -> None:
    # missing A on prefix: 3 of 4 allowed prefix tiers -> p = 3/4 -> 2 tries
    assert add_estimate(FAMS, [Target("A", "prefix")], ["prefix"]).tries == 2
    # missing B: 1 of 4 -> 4 tries (the ilvl-blocked tier counts nowhere)
    assert add_estimate(FAMS, [Target("B", "prefix")], ["prefix"]).tries == 4
    # no omen, both sides open: numerator and denominator are summed over both sides
    miss = [Target("B", "prefix"), Target("C", "suffix")]
    assert add_estimate(FAMS, miss, ["prefix", "suffix"]).tries == 2  # 3 of 6


def test_estimate_min_tier() -> None:
    # A min tier 1: only T1 counts -> 1 of 4 -> 4 tries; min tier 2 -> 2 of 4 -> 2 tries
    assert add_estimate(FAMS, [Target("A", "prefix", 1)], ["prefix"]).tries == 4
    assert add_estimate(FAMS, [Target("A", "prefix", 2)], ["prefix"]).tries == 2
    # target only reachable at a tier that is not allowed at this ilvl -> unknown
    est = add_estimate(FAMS, [Target("B", "prefix", 1)], ["prefix"])
    assert est.tries is None and est.note


def test_estimate_omen_side() -> None:
    miss = [Target("C", "suffix")]
    # a suffix omen restricts the add to suffix: 2 of 2 -> 1 try
    assert add_estimate(FAMS, miss, ["suffix"]).tries == 1
    # without the omen both sides are in the denominator: 2 of 6 -> 3 tries
    assert add_estimate(FAMS, miss, ["prefix", "suffix"]).tries == 3
    # a family on the item or blocked by a group is absent from the available list
    assert (
        add_estimate(
            {"prefix": [PREFIX[0]], "suffix": []}, [Target("A", "prefix")], ["prefix"]
        ).tries
        == 1
    )
    # desecration reveals 3 options: at least one wanted among 3 (p=1/2 -> 7/8)
    miss2 = [Target("B", "prefix"), Target("C", "suffix")]
    assert add_estimate(FAMS, miss2, ["prefix", "suffix"], options=3).tries == 2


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


def test_multi_add_estimate_sum_formula() -> None:
    miss = [Target("A", "prefix"), Target("C", "suffix")]
    sides = ["prefix", "suffix"]
    # first hit: p = (3 + 2) / 6 = 5/6; A (most tiers) lands, family A leaves the pool:
    # second hit: p = 2 / (1 + 2) = 2/3  ->  1.2 + 1.5 = 2.7 -> 3 tries
    multi = multi_add_estimate(FAMS, miss, sides)
    assert multi.tries == 3
    single = add_estimate(FAMS, miss, sides)
    assert single.tries == 2
    assert multi.tries > single.tries
    # one target: identical to the single-hit estimate
    one = [Target("C", "suffix")]
    assert multi_add_estimate(FAMS, one, sides).tries == add_estimate(FAMS, one, sides).tries
    # nothing can roll -> unknown
    assert multi_add_estimate(FAMS, [Target("Z", "prefix")], sides).tries is None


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
