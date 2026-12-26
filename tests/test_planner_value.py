"""Advisor value scale, costs, gaps and the patch check (pure; spec upgrade-advisor T4.1, T4.4)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import pytest

from poe2gp import planner_costs as costs
from poe2gp import planner_patch as patch
from poe2gp import planner_value as pv
from poe2gp.planner_options import Option, Variant
from poe2gp.pob_engine.types import Swap

BASE_STATS: dict[str, float | None] = {
    "TotalEHP": 60_000.0,
    "PhysicalMaximumHitTaken": 7_500.0,
    "FireMaximumHitTaken": 25_000.0,
    "ColdMaximumHitTaken": 14_000.0,
    "LightningMaximumHitTaken": 8_300.0,
    "ChaosMaximumHitTaken": None,
    "FireResist": 75.0,
    "FireResistMax": 75.0,
    "ColdResist": 54.0,
    "ColdResistMax": 75.0,
    "LightningResist": -170.0,
    "LightningResistMax": 75.0,
    "Str": 212.0,
    "ReqStr": 147.0,
    "Spirit": 257.0,
    "SpiritReserved": 228.0,
}


def _m(stats: dict[str, float | None], dps: float | None = None) -> pv.Measure:
    return pv.measure(stats, dps)


def test_weakest_hit_ignores_infinite() -> None:
    assert pv.weakest_hit(BASE_STATS) == 7_500.0
    assert pv.weakest_hit({"ChaosMaximumHitTaken": None}) is None


def test_value_orderings() -> None:
    base = _m(BASE_STATS, 100_000.0)
    # 2x EHP vs a res-cap fix worth +10% EHP (and its max-hit gain, and a target step)
    double_ehp = pv.value(base, pv.Measure(base.ehp * 2, base.hit, base.dps))
    res_fix = pv.value(base, pv.Measure(base.ehp * 1.10, base.hit * 1.2, base.dps), targets=None)
    assert double_ehp.u > res_fix.u
    # 3x carry DPS vs +10% EHP
    triple_dps = pv.value(base, pv.Measure(base.ehp, base.hit, base.dps * 3))
    ehp_10 = pv.value(base, pv.Measure(base.ehp * 1.10, base.hit * 1.1, base.dps))
    assert triple_dps.u > ehp_10.u
    assert triple_dps.u == pytest.approx(0.5 * math.log(3))
    # defence and damage weigh the same: 2x EHP == 0.6 of 2x DPS in U
    assert double_ehp.u == pytest.approx(0.30 * math.log(2))


def test_noise_floor_and_missing_damage() -> None:
    base = _m(BASE_STATS, 1000.0)
    same = pv.value(base, pv.Measure(base.ehp * 1.004, base.hit, base.dps * 0.996))
    assert same.u == 0.0 and same.d_ehp == 0.0 and same.d_dps == 0.0
    no_dps = pv.value(_m(BASE_STATS), _m(BASE_STATS))
    assert no_dps.d_dps is None
    # a support plan without a carry: damage changes are not scored
    scored = pv.value(_m(BASE_STATS), pv.Measure(base.ehp, base.hit, 5000.0))
    assert scored.d_dps is None and scored.u == 0.0


@dataclass
class Opt:
    value_u: float
    cost_div: float | None
    net_cost_div: float | None = None
    name: str = ""
    gaps: list = field(default_factory=list)


def test_free_option_before_paid_with_equal_u() -> None:
    free = Opt(0.05, 0.0, name="free")
    paid = Opt(0.05, 0.5, name="paid")
    cheap = Opt(0.05, 0.01, name="cheap")  # floor 0.02 makes cheap == a 0.02 option
    ranked = pv.rank_best_value([paid, cheap, free])
    assert [o.name for o in ranked] == ["free", "cheap", "paid"]
    # below the floor U is not listed
    assert pv.rank_best_value([Opt(0.001, 0.0)]) == []


def test_unknown_cost_is_a_separate_bucket_after_the_priced() -> None:
    unknown_big = Opt(0.9, None, name="unknown-big")
    unknown_small = Opt(0.1, None, name="unknown-small")
    pricey = Opt(0.02, 40.0, name="pricey")
    free = Opt(0.01, 0.0, name="free")
    ranked = pv.rank_best_value([unknown_small, pricey, unknown_big, free])
    # priced ones first (free, then by U per div), the unpriced after them by U
    assert [o.name for o in ranked] == ["free", "pricey", "unknown-big", "unknown-small"]
    assert pv.value_per_div_known(unknown_big) is None and not pv.has_price(unknown_big)
    assert pv.value_per_div_known(pricey) == pytest.approx(0.02 / 40.0)
    assert pv.effective_cost(unknown_big) is None
    # a budget leaves out what has no price; without a budget it is listed
    assert [o.name for o in pv.rank_biggest([unknown_big, pricey], budget_div=50)] == ["pricey"]
    assert [o.name for o in pv.rank_biggest([unknown_big, pricey])] == ["unknown-big", "pricey"]


def test_damage_lost_is_a_hard_break_and_no_base_damage_scores_zero() -> None:
    base = pv.Measure(10_000.0, 5000.0, 1000.0)
    lost = pv.Measure(20_000.0, 5000.0, None)  # twice the EHP, no damage left
    assert pv.damage_lost(base, lost)
    assert not pv.damage_lost(base, pv.Measure(10_000.0, 5000.0, 900.0))
    assert not pv.damage_lost(pv.Measure(10_000.0, 5000.0, None), lost)  # nothing to lose
    assert pv.value(base, lost).u < 0  # the full loss is never a gain
    assert pv.value(pv.Measure(1.0, 1.0, None), pv.Measure(1.0, 1.0, 50.0)).d_dps is None


def test_non_finite_numbers_are_missing() -> None:
    nan = float("nan")
    assert pv.measure({"TotalEHP": nan, "PhysicalMaximumHitTaken": nan}, nan) == pv.Measure(
        0.0, None, None
    )
    assert pv.weakest_hit({"PhysicalMaximumHitTaken": float("inf")}) is None
    # a variant whose EHP could not be calculated is dropped
    assert pv.breaks(BASE_STATS, {**BASE_STATS, "TotalEHP": None})
    assert pv.breaks(BASE_STATS, {**BASE_STATS, "TotalEHP": nan})
    assert pv.breaks(BASE_STATS, {**BASE_STATS, "TotalEHP": 1.0}) == []


def test_net_cost_decides_ranking_for_temporary_options() -> None:
    temp = Opt(0.05, 10.0, net_cost_div=4.0, name="temp")
    perm = Opt(0.05, 5.0, name="perm")
    assert [o.name for o in pv.rank_best_value([perm, temp])] == ["temp", "perm"]


def test_biggest_upgrades_respects_budget() -> None:
    big = Opt(0.5, 30.0, name="big")
    small = Opt(0.1, 2.0, name="small")
    assert [o.name for o in pv.rank_biggest([small, big])] == ["big", "small"]
    assert [o.name for o in pv.rank_biggest([small, big], budget_div=5)] == ["small"]


def test_breaks_hard_rules() -> None:
    def new(**kw: float | None) -> dict[str, float | None]:
        return {**BASE_STATS, **kw}

    assert pv.breaks(BASE_STATS, new()) == []
    assert pv.breaks(BASE_STATS, new(Str=100.0))  # attribute requirement lost
    assert pv.breaks(BASE_STATS, new(SpiritReserved=300.0))  # spirit no longer covers
    # as PoB reports it: a helmet without Alpha's Howl's +60 Spirit, reserved capped at the total
    short = new(Spirit=197.0, SpiritReserved=197.0, SpiritUnreserved=-31.0)
    assert "Spirit no longer covers the reservations" in pv.breaks(BASE_STATS, short)
    # losing "Presence Radius is doubled" is never an upgrade, however much EHP it brings
    wide = {**BASE_STATS, "PresenceRadius": 101.0}
    assert pv.breaks(wide, {**wide, "PresenceRadius": 50.0, "TotalEHP": 1e6}) == [
        "Presence radius shrinks from 101 to 50"
    ]
    assert pv.breaks(wide, {**wide, "PresenceRadius": 110.0}) == []
    assert pv.breaks(BASE_STATS, new(FireResist=60.0))  # cap met at base, no longer
    # an undercap res (cold 54 < 75) may drop further without a "break"
    assert pv.breaks(BASE_STATS, new(ColdResist=40.0)) == []
    # a res with a target is judged by the target, not by the cap
    target = [{"stat": "LightningResist", "op": "<=", "value": -150.0}]
    assert pv.breaks(BASE_STATS, new(LightningResist=-100.0), target)
    assert pv.breaks(BASE_STATS, new(LightningResist=-180.0), target) == []


def test_target_progress_and_gaps() -> None:
    targets = [{"stat": "LightningResist", "op": "<=", "value": -200.0}]
    after = {**BASE_STATS, "LightningResist": -185.0}
    progress = pv.target_progress(BASE_STATS, after, targets)
    assert progress[0][1] == pytest.approx(0.5)  # 15 of the 30 gap
    gaps = pv.base_gaps(BASE_STATS, targets)
    assert {g["key"] for g in gaps} == {"res:ColdResist", "target:LightningResist"}
    better = {**BASE_STATS, "ColdResist": 74.0, "LightningResist": -200.0}
    changes = {c["key"]: c for c in pv.gap_changes(BASE_STATS, better, targets)}
    assert changes["target:LightningResist"]["closed"] is True
    assert changes["res:ColdResist"]["closed"] is False  # 1% still missing
    assert pv.gap_changes(BASE_STATS, BASE_STATS, targets) == []


# --- costs -------------------------------------------------------------------------------


def test_divine_estimate() -> None:
    cost = costs.divine_estimate(50, 75, 75)
    assert cost.kind == "estimate" and cost.div == pytest.approx(26.0)
    assert "estimate" in cost.note
    assert costs.divine_estimate(10, 20, 15).div == pytest.approx(11 / 6)
    assert costs.divine_estimate(10, 20, 25).div is None  # outside the range


def test_assumed_costs_say_assumed() -> None:
    book = {"Esh's Catalyst": 0.5, "Armourer's Scrap": 0.1}
    cat = costs.catalyst_cost(book, "Esh's")
    assert cat.div == pytest.approx(costs.CATALYST_USES_TO_MAX * 0.5)
    assert "assumed" in cat.note
    assert costs.catalyst_cost(book, "Flesh").div is None
    quality = costs.quality_cost(book, "Helmet", "Plumed Cap", 10, 20)
    assert quality.div == pytest.approx(0.2) and "assumed" in quality.note
    assert costs.quality_currency("Weapon 1", "Shrine Sceptre") == "Arcanist's Etcher"
    assert costs.respec(3).div == 0.0 and "3 points" in costs.respec(3).note


# --- patch check -------------------------------------------------------------------------


@dataclass
class FakeStep:
    id: int
    position: int
    title: str
    slot: str | None
    status: str = "planned"
    cost_div: float | None = None
    est_cost: str | None = None
    item_text: str | None = None
    expected: dict | None = None
    stale: bool = False


def _opt(slot: str, cost: float | None, u: float = 0.05, gaps: tuple[str, ...] = ()) -> Option:
    stats = dict(BASE_STATS)
    breakdown = pv.Breakdown(u, 0.0, 0.0, None, 0.0)
    return Option(
        Variant("replace", slot, f"opt {slot} {cost}", f"k:{slot}:{cost}"),
        stats,
        breakdown,
        costs.Cost(cost, "trade", "x"),
        [{"key": g, "label": g, "closed": True} for g in gaps],
    )


def test_step_cost_parses_note() -> None:
    assert patch.step_cost_div(FakeStep(1, 1, "a", "S", cost_div=12.0)) == 12.0
    assert patch.step_cost_div(FakeStep(1, 1, "a", "S", est_cost="58 div")) == 58.0
    assert patch.step_cost_div(FakeStep(1, 1, "a", "S", est_cost="about 18d")) == 18.0
    assert patch.step_cost_div(FakeStep(1, 1, "a", "S", est_cost="60 divines")) == 60.0
    assert patch.step_cost_div(FakeStep(1, 1, "a", "S", est_cost="20 divs, maybe")) == 20.0
    assert patch.step_cost_div(FakeStep(1, 1, "a", "S", est_cost="2.5 Divine")) == 2.5
    assert patch.step_cost_div(FakeStep(1, 1, "a", "S", est_cost="5 chaos")) is None
    assert patch.step_cost_div(FakeStep(1, 1, "a", "S", est_cost="cheap")) is None


def test_patch_check_flags_temporary_option() -> None:
    steps = [FakeStep(7, 2, "Greater Aegis", "Jewel 5", cost_div=58.0)]
    patchy = _opt("Jewel 5", 18.0, gaps=("res:ColdResist",))
    alt = _opt("Helmet", 0.25, gaps=("res:ColdResist",))
    other = _opt("Gloves", 0.1, gaps=("attr:Str",))
    patch.apply_patch_check([patchy, alt, other], steps)
    assert patchy.temporary_step_id == 7
    assert patchy.net_cost_div == pytest.approx(18.0 * (1 - pv.RESALE))
    assert "Temporary until step 2" in patchy.patch_warning
    assert "Save instead" in patchy.patch_warning
    assert patchy.alternatives == [alt]
    assert alt.temporary_step_id is None and alt.patch_warning == ""
    assert other.alternatives == []


def test_small_temporary_option_has_no_warning() -> None:
    steps = [FakeStep(7, 2, "Greater Aegis", "Jewel 5", cost_div=58.0)]
    cheap = _opt("Jewel 5", 5.0)  # 5 < 25% of 58
    patch.apply_patch_check([cheap], steps)
    assert cheap.temporary_step_id == 7 and cheap.patch_warning == ""
    assert "temporary until step 2" in cheap.patch_json["text"]
    # unknown step cost: temporary, but no warning
    unknown = [FakeStep(7, 2, "Greater Aegis", "Jewel 5")]
    other = _opt("Jewel 5", 30.0)
    patch.apply_patch_check([other], unknown)
    assert other.temporary_step_id == 7 and other.patch_warning == ""
    # bought / done steps are not "later plans"
    done = [FakeStep(7, 2, "x", "Jewel 5", status="bought", cost_div=58.0)]
    third = _opt("Jewel 5", 30.0)
    patch.apply_patch_check([third], done)
    assert third.temporary_step_id is None


@dataclass
class Stored:
    id: int
    title: str
    cost_div: float | None
    gap_keys: set[str]
    temporary_step_id: int | None = None


def test_step_audit_patch_and_alternative() -> None:
    cold_fixed = {**BASE_STATS, "ColdResist": 75.0, "TotalEHP": 66_000.0}
    steps = [
        FakeStep(1, 1, "Pale Sovereign", "Jewel 5", cost_div=18.0, expected=cold_fixed),
        FakeStep(2, 2, "Greater Aegis", "Jewel 5", cost_div=58.0, expected=cold_fixed),
        FakeStep(3, 3, "Boots", "Boots", cost_div=1.0, expected=None),
    ]
    helmet_roll = Stored(11, "Alpha's Howl roll", 0.25, {"res:ColdResist"})
    temp_option = Stored(12, "jewel", 0.1, {"res:ColdResist"}, temporary_step_id=2)
    audits = patch.audit_steps(steps, BASE_STATS, [helmet_roll, temp_option])
    first, second, third = audits
    assert first.gap_keys == ["res:ColdResist"]
    assert first.temporary_until is not None and first.temporary_until["step_id"] == 2
    assert "Temporary until step 2" in first.patch_warning
    assert first.alternative_ids == [11]  # the temporary option is never an alternative
    assert first.cheaper_alternative is True
    assert first.value_per_div is not None and first.u is not None and first.u > 0
    assert second.temporary_until is None and second.patch_warning == ""
    assert second.gap_keys == []  # step 2 adds nothing over step 1
    assert third.u is None and third.cheaper_alternative is False


def test_step_audit_skips_stale_steps() -> None:
    steps = [FakeStep(1, 1, "a", "Helmet", cost_div=5.0, expected=dict(BASE_STATS), stale=True)]
    audit = patch.audit_steps(steps, BASE_STATS, [])
    assert audit[0].u is None


def _gapped(slot: str, cost: float, closes: dict[str, float], item: str = "") -> Option:
    """An option whose gaps have the given closed fractions (1.0 = closed)."""
    opt = _opt(slot, cost)
    opt.gaps = [
        {"key": k, "label": k, "closed": f >= 1.0, "fraction": f, "before": 20.0}
        for k, f in closes.items()
    ]
    if item:
        opt.variant.meta["item_name"] = item
    return opt


def test_alternative_must_close_what_the_patch_closes() -> None:
    steps = [FakeStep(7, 2, "Greater Aegis", "Jewel 5", cost_div=58.0)]
    patchy = _gapped("Jewel 5", 18.0, {"res:ColdResist": 1.0})
    tiny = _gapped("Helmet", 0.1, {"res:ColdResist": 0.05})  # +1% of a 21% hole
    half = _gapped("Gloves", 0.2, {"res:ColdResist": 0.6})
    full = _gapped("Boots", 0.3, {"res:ColdResist": 1.0})
    patch.apply_patch_check([patchy, tiny, half, full], steps)
    assert patchy.alternatives == [full, half]  # whole first, then "partly"; tiny is no one
    assert patchy.alternatives_partly == [False, True]
    assert "partly" in patchy.patch_warning and tiny.title not in patchy.patch_warning
    assert patch.cover(patchy.gaps, tiny.gaps) == ""
    assert patch.cover(patchy.gaps, half.gaps) == "partly"
    # two gaps closed by the patch: closing only one of them is partly
    two = _gapped("Jewel 5", 18.0, {"res:ColdResist": 1.0, "attr:Str": 1.0})
    one = _gapped("Boots", 0.3, {"res:ColdResist": 1.0})
    assert patch.cover(two.gaps, one.gaps) == "partly"
    assert patch.cover(two.gaps, two.gaps) == "full"


def test_option_that_is_the_planned_item_fulfils_the_step() -> None:
    aegis = "Rarity: UNIQUE\nGreater Aegis\nCobalt Jewel\n"
    steps = [FakeStep(7, 2, "Greater Aegis (buy)", "Jewel 5", cost_div=58.0, item_text=aegis)]
    own = _gapped("Jewel 5", 58.0, {"res:ColdResist": 1.0}, item="Greater Aegis")
    other = _gapped("Jewel 5", 18.0, {"res:ColdResist": 1.0}, item="Pale Sovereign")
    patch.apply_patch_check([own, other], steps)
    assert own.temporary_step_id is None and own.net_cost_div is None
    assert own.fulfils_step_id == 7 and "fulfils step 2" in own.patch_json["text"]
    assert own.patch_warning == ""
    assert other.temporary_step_id == 7 and other.fulfils_step_id is None
    # a step without an item text is never fulfilled, whatever its title says
    bare = [FakeStep(7, 2, "Greater Aegis (buy)", "Jewel 5", cost_div=58.0)]
    again = _gapped("Jewel 5", 58.0, {"res:ColdResist": 1.0}, item="Greater Aegis")
    patch.apply_patch_check([again], bare)
    assert again.fulfils_step_id is None and again.temporary_step_id == 7


def test_bought_steps_show_no_u() -> None:
    better = {**BASE_STATS, "ColdResist": 75.0, "TotalEHP": 66_000.0}
    steps = [
        FakeStep(1, 1, "Bought helm", "Helmet", status="bought", cost_div=5.0, expected=better),
        FakeStep(2, 2, "Gloves", "Gloves", cost_div=1.0, expected={**better, "TotalEHP": 70_000.0}),
    ]
    first, second = patch.audit_steps(steps, BASE_STATS, [])
    assert first.u is None and first.value_per_div is None
    # the bought step still moves the baseline: step 2 is judged against it
    assert second.u is not None and 0 < second.u < 0.3 * math.log(70_000 / 60_000)


def test_divine_estimate_lower_direction_and_joint_odds() -> None:
    # the r = 0 direction: a line that has to roll AT MOST 12 on 10..20 (3 of 11 values)
    low = costs.divine_estimate(10, 20, 12, upper=True)
    assert low.kind == "estimate" and low.div == pytest.approx(11 / 3)
    assert costs.divine_estimate(10, 20, 5, upper=True).div is None  # below the range
    # a unique's Divine Orb rerolls every line: the odds multiply
    joint = costs.joint_divine_estimate([costs.Bound(10, 20, 15), costs.Bound(0, 9, 4, upper=True)])
    assert joint.div == pytest.approx(1 / ((6 / 11) * (5 / 10)))
    assert "rerolls every line" in joint.note
    assert costs.joint_divine_estimate([costs.Bound(10, 20, 25)]).div is None


def test_unique_listing_query_filters() -> None:
    query = costs.unique_listing_query(
        "Ventor's Gamble",
        "Ruby Ring",
        [("explicit.cold", "min", 40), ("explicit.lightning", "max", 0)],
    )
    filters = query["query"]["stats"][0]["filters"]
    assert filters == [
        {"id": "explicit.cold", "value": {"min": 40}},
        {"id": "explicit.lightning", "value": {"max": 0}},
    ]
    assert query["sort"] == {"price": "asc"}


def test_roll_on_the_worn_item_does_not_fulfil_a_replacing_step() -> None:
    """A roll on Alpha's Howl keeps the Howl: a step "Replace Alpha's Howl with a rare helmet"
    still makes it temporary (and a patch when it is expensive). The title names the item
    being REPLACED, so even a real copy of the Howl does not fulfil it."""
    rare = "Rarity: RARE\nDoom Crown\nPlumed Cap\n"
    steps = [
        FakeStep(
            7,
            2,
            "Replace Alpha's Howl with a rare helmet",
            "Helmet",
            cost_div=40.0,
            item_text=rare,
        )
    ]
    roll = _gapped("Helmet", 20.0, {"res:ColdResist": 1.0})
    roll.variant.meta["item"] = "Alpha's Howl"  # the worn item (rolls / quality / catalyst / runes)
    cheap = _gapped("Boots", 0.3, {"res:ColdResist": 1.0})
    patch.apply_patch_check([roll, cheap], steps)
    assert roll.temporary_step_id == 7 and roll.fulfils_step_id is None
    assert "Temporary until step 2" in roll.patch_warning and roll.alternatives == [cheap]
    # a real copy of the Howl (meta item_name) is not the planned rare helmet either
    copy_of_howl = _gapped("Helmet", 20.0, {"res:ColdResist": 1.0}, item="Alpha's Howl")
    patch.apply_patch_check([copy_of_howl], steps)
    assert copy_of_howl.fulfils_step_id is None and copy_of_howl.temporary_step_id == 7
    # the planned item itself does fulfil it
    planned = _gapped("Helmet", 40.0, {"res:ColdResist": 1.0}, item="Doom Crown")
    patch.apply_patch_check([planned], steps)
    assert planned.fulfils_step_id == 7 and planned.temporary_step_id is None
    # positive case: the step plans Alpha's Howl (item text), a real copy of it fulfils the step
    howl_steps = [
        FakeStep(
            7,
            2,
            "Buy a better helmet",
            "Helmet",
            cost_div=40.0,
            item_text="Rarity: UNIQUE\nAlpha's Howl\nPlumed Cap\n",
        )
    ]
    real_copy = _gapped("Helmet", 20.0, {"res:ColdResist": 1.0}, item="Alpha's Howl")
    patch.apply_patch_check([real_copy], howl_steps)
    assert real_copy.fulfils_step_id == 7 and real_copy.temporary_step_id is None
    assert "fulfils step 2" in real_copy.patch_json["text"]


def test_format_per_div_keeps_small_values_readable() -> None:
    assert pv.format_per_div(1.356) == "1.36"
    assert pv.format_per_div(0.0101) == "0.0101"
    assert pv.format_per_div(0.0017) == "0.00170"
    assert pv.format_per_div(12.34) == "12.3"
    assert pv.format_per_div(250.0) == "250"
    assert pv.format_per_div(0.0) == "0"
    assert pv.format_per_div(float("inf")) == "0"


# --- fixable (spec 2026-12-25 §4.1) -----------------------------------------------------------


def _breaks_one(new: dict[str, float | None], targets: list[dict] | None = None) -> list[str]:
    """The reasons a real `breaks` call gives for one change; the tests feed exactly these
    texts to `fixable` so the producer and the recogniser cannot drift apart."""
    return pv.breaks(BASE_STATS, {**BASE_STATS, **new}, targets)


def test_fixable_recognises_each_kind_alone() -> None:
    found = _breaks_one({"Str": 100.0})  # attribute requirement
    assert found == [pv.T_REQ.format(name="Strength")]
    assert pv.fixable(found)
    found = _breaks_one({"SpiritReserved": 300.0})  # spirit no longer covers
    assert found == [pv.T_SPIRIT]
    assert pv.fixable(found)
    found = _breaks_one({"FireResist": 60.0})  # a cap met at base, no longer
    assert found == [pv.T_CAP.format(name="Fire resistance")]
    assert pv.fixable(found)
    # a lost target, on a capped resistance ...
    found = _breaks_one(
        {"LightningResist": -100.0}, [{"stat": "LightningResist", "op": "<=", "value": -150.0}]
    )
    assert found == [pv.T_TARGET.format(name="Lightning resistance")]
    assert pv.fixable(found)
    # ... and on EHP: any stat a target can be set on is recognised by the same template
    found = _breaks_one(
        {"TotalEHP": 30_000.0}, [{"stat": "TotalEHP", "op": ">=", "value": 50_000.0}]
    )
    assert found == [pv.T_TARGET.format(name="Effective HP")]
    assert pv.fixable(found)


def test_fixable_rejects_the_rest() -> None:
    wide = {**BASE_STATS, "PresenceRadius": 101.0}
    presence = pv.breaks(wide, {**wide, "PresenceRadius": 50.0, "TotalEHP": 1e6})
    assert presence == ["Presence radius shrinks from 101 to 50"]
    assert not pv.fixable(presence)
    assert _breaks_one({"TotalEHP": None}) == [pv.T_EHP]
    assert not pv.fixable([pv.T_EHP])
    for key in ("DamageDPS", "FullDPS", "TotalDPS"):  # a damage target: never fixable
        lost = pv.T_TARGET.format(name=pv.planner_checks.stat_name(key))
        assert not pv.fixable([lost]), key
    assert not pv.fixable([pv.T_DAMAGE_LOST])  # the finder's text for a variant without damage
    assert not pv.fixable(["something else entirely"])  # unknown text: never a near miss
    assert not pv.fixable([pv.T_REQ.format(name="Strength"), pv.T_EHP])  # one of each: all()
    assert not pv.fixable([])  # nothing broken is not "fixable"


def _combo(slots: tuple[str, ...], cost: float | None = 12.0) -> Option:
    """A combination that swaps an item into every slot of ``slots``."""
    option = _opt(slots[0], cost)
    option.variant = Variant(
        "combo",
        slots[0],
        "combo",
        "combo:x",
        swaps=[Swap(s, f"Rarity: RARE\nI\nB\n{s}") for s in slots],
    )
    return option


def test_a_combination_is_temporary_with_a_step_that_replaces_any_of_its_slots() -> None:
    steps = [FakeStep(7, 2, "Gloves upgrade", "Gloves", cost_div=40.0)]
    combo = _combo(("Belt", "Gloves"))  # the part with the highest price is the belt
    patch.apply_patch_check([combo], steps)
    assert combo.temporary_step_id == 7  # the later step replaces the gloves
    assert combo.net_cost_div == pytest.approx(12.0 * (1 - pv.RESALE))
    assert "Temporary until step 2" in combo.patch_warning
    single = _opt("Belt", 12.0)  # a single in the belt slot is not touched by that step
    patch.apply_patch_check([single], steps)
    assert single.temporary_step_id is None


def test_a_combination_takes_the_dearest_replacing_step() -> None:
    steps = [
        FakeStep(1, 1, "Boots upgrade", "Boots", cost_div=20.0),
        FakeStep(2, 2, "Gloves upgrade", "Gloves", cost_div=50.0),
        FakeStep(3, 3, "Belt upgrade", "Belt"),  # price unknown: last
    ]
    combo = _combo(("Boots", "Gloves", "Belt"))
    patch.apply_patch_check([combo], steps)
    assert combo.temporary_step_id == 2
    cheap = [FakeStep(4, 4, "Belt", "Belt"), FakeStep(5, 3, "Boots", "Boots")]
    other = _combo(("Boots", "Belt"))
    patch.apply_patch_check([other], cheap)
    assert other.temporary_step_id == 5  # both unknown: the earlier step


def test_a_combination_without_item_changes_is_judged_by_its_own_slot() -> None:
    steps = [FakeStep(7, 2, "Tree step", "Passive tree", cost_div=10.0)]
    combo = _opt("Passive tree", 3.0)
    combo.variant = Variant("combo", "Passive tree", "nodes", "combo:n")
    patch.apply_patch_check([combo], steps)
    assert combo.temporary_step_id == 7


def _combo_of(swaps: list[tuple[str, str]], cost: float | None = 12.0) -> Option:
    """A combination that swaps the given (slot, item text) in (and a node switch)."""
    option = _opt(swaps[0][0], cost)
    option.variant = Variant(
        "combo",
        swaps[0][0],
        "combo",
        "combo:x",
        swaps=[Swap(slot, text) for slot, text in swaps],
    )
    return option


MAGEBLOOD = "Rarity: UNIQUE\nMageblood\nHeavy Belt\nItem Level: 80\n"


def test_a_combination_with_a_steps_own_item_fulfils_that_step() -> None:
    """R3: Mageblood + nodes puts in what the open step plans: no patch, no resale cost."""
    steps = [FakeStep(7, 2, "Buy Mageblood", "Belt", cost_div=40.0, item_text=MAGEBLOOD)]
    combo = _combo_of([("Belt", MAGEBLOOD + "Implicits: 0\n+(380-420) to maximum Energy Shield")])
    patch.apply_patch_check([combo], steps)
    assert combo.fulfils_step_id == 7 and combo.temporary_step_id is None
    assert combo.patch_warning == "" and combo.net_cost_div is None
    assert "fulfils step 2" in combo.patch_json["text"]
    # another belt is temporary with that step, as before
    other = _combo_of([("Belt", "Rarity: RARE\nBelt\nHeavy Belt\n")])
    patch.apply_patch_check([other], steps)
    assert other.temporary_step_id == 7 and other.fulfils_step_id is None


def test_a_combination_with_several_items_checks_the_remaining_swaps() -> None:
    steps = [
        FakeStep(7, 2, "Buy Mageblood", "Belt", cost_div=40.0, item_text=MAGEBLOOD),
        FakeStep(8, 3, "Gloves upgrade", "Gloves", cost_div=15.0),
    ]
    both = _combo_of([("Belt", MAGEBLOOD), ("Boots", "Rarity: RARE\nBoots\nB\n")])
    patch.apply_patch_check([both], steps)
    assert both.fulfils_step_id == 7 and both.temporary_step_id is None  # no step for the boots
    mixed = _combo_of([("Belt", MAGEBLOOD), ("Gloves", "Rarity: RARE\nMitts\nB\n")])
    patch.apply_patch_check([mixed], steps)
    assert mixed.temporary_step_id == 8 and mixed.fulfils_step_id is None  # the gloves decide


def test_side_losses_names_what_the_percentages_hide() -> None:
    curses: dict[str, float | None] = {"CurseMagnitudeMod": 2.0, "CurseAreaMod": 2.0}
    weaker: dict[str, float | None] = {"CurseMagnitudeMod": 1.95, "CurseAreaMod": 1.9}
    before, after = _m(BASE_STATS, 1000.0), _m(BASE_STATS, 996.0)
    assert pv.value(before, after).d_dps == 0.0  # below the noise floor: shown as +0.0%
    assert pv.side_losses(before, after, curses, weaker, carry=True) == [
        "0.4% of the carry's damage",
        "2.5% curse strength",
        "5.0% curse area",
    ]
    assert pv.side_losses(before, after, {}, {}, carry=False) == ["0.4% of your damage"]
    # gains, unchanged values, float noise and a loss the value already shows add nothing
    assert pv.side_losses(after, before, weaker, curses, carry=True) == []
    assert pv.side_losses(before, before, curses, curses, carry=True) == []
    assert pv.side_losses(before, _m(BASE_STATS, 999.9), {}, {}, carry=True) == []
    assert pv.side_losses(before, _m(BASE_STATS, 900.0), {}, {}, carry=True) == []
    # a build without curses, or an older result without the keys
    assert pv.side_losses(_m(BASE_STATS), _m(BASE_STATS), curses, {}, carry=False) == []


def test_side_losses_are_stored_with_the_other_losses() -> None:
    variant = Variant("replace", "Jewel 1", "New jewel", "k")
    assert "loses" not in variant.as_json()
    variant.side_losses = ["1.8% curse area"]
    assert variant.as_json()["loses"] == ["1.8% curse area"]
    variant.loses = ["Unleash"]
    assert variant.as_json()["loses"] == ["Unleash", "1.8% curse area"]
