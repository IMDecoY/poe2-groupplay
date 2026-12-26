"""K-4 method comparison: ranking on fixture prices, the 25% badge rule, Forgemark as a
fractured result, unknown prices, merged buy options, the 2026-12-12 sceptre regression."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from poe2gp import craft_sim
from poe2gp.craft_data import load_craft_data
from poe2gp.craft_methods import (
    BuyOption,
    Method,
    MethodPlan,
    MethodStep,
    RuleInfo,
    _cost_model,
    _expected_step,
    _Path,
    _walk_uses,
    plan_methods,
    rank,
)
from poe2gp.craft_plan import PlanState, Target, from_item_state, make_ctx, sim_inputs
from poe2gp.craft_rules import RULE_BY_NAME, normalize_text

DATA = load_craft_data()
pytestmark = pytest.mark.skipif(DATA.empty, reason="craft seed missing")

BASE = DATA.base_by_name("Clasped Sceptre")
ILVL = 76
FX = Path(__file__).parent / "fixtures" / "craft" / "items"

ALL_DMG = Target("AlliesInPresenceAllDamage", "prefix")
REGEN = Target("AlliesInPresenceLifeRegeneration", "suffix")
ATK_SPEED = Target("AlliesInPresenceIncreasedAttackSpeed", "suffix")
AURA = Target("EssenceAuraEffect", "suffix")
TARGETS = [ALL_DMG, REGEN, ATK_SPEED]
SCEPTRE_TARGETS = [
    ALL_DMG,
    Target("LocalIncreasedSpiritPercent", "prefix"),
    Target("LocalIncreasedSpiritAndMana", "prefix"),
    AURA,
    ATK_SPEED,
    REGEN,
]

# fixture prices in divines: cheap basics, expensive omens/annulment, no Forgemark materials
PRICES = {
    "Orb of Transmutation": 0.001,
    "Orb of Alchemy": 0.003,
    "Regal Orb": 0.01,
    "Exalted Orb": 0.01,
    "Chaos Orb": 0.02,
    "Orb of Annulment": 0.5,
    "Fracturing Orb": 2.6,
    "Preserved Jawbone": 0.05,
    "Perfect Essence of Command": 1.0,
    "Omen of Sinistral Exaltation": 0.5,
    "Omen of Dextral Exaltation": 0.5,
    "Omen of Sinistral Annulment": 1.0,
    "Omen of Dextral Annulment": 1.0,
    "Omen of Sinistral Erasure": 0.3,
    "Omen of Dextral Erasure": 0.3,
    "Omen of Whittling": 0.3,
    "Omen of Abyssal Echoes": 2.0,
    "Omen of Sinistral Necromancy": 0.5,
    "Omen of Dextral Necromancy": 0.5,
    "Omen of Sinistral Alchemy": 0.1,
    "Omen of Dextral Alchemy": 0.1,
    "Omen of Sinistral Crystallisation": 0.5,
    "Omen of Dextral Crystallisation": 0.5,
}


def _plan(targets=TARGETS, prices=PRICES, **kw) -> MethodPlan:
    return plan_methods(BASE, ILVL, targets, prices, DATA, **kw)


def _by_key(plan: MethodPlan) -> dict[str, Method]:
    return {m.key: m for m in plan.methods}


def _fixture_state(name: str) -> PlanState:
    from poe2gp.craft_item import parse_item, resolve

    parsed = parse_item((FX / name).read_text(encoding="utf-8"))
    assert not isinstance(parsed, str), parsed
    item = resolve(parsed, DATA)
    assert not isinstance(item, str), item
    return from_item_state(item)


def _method(key: str, cost: float | None, *, badge: str | None = None) -> Method:
    return Method(
        key=key,
        name=key,
        kind="x",
        steps=(),
        item_chance=1.0,
        attempts=1.0,
        cost_mean=cost,
        cost_p90=cost,
        cost_known=cost or 0.0,
        price_unknown=cost is None,
        missing_prices=("x",) if cost is None else (),
        currencies=(),
        labels=(badge,) if badge else ("GAME",),
        badge=badge,
        result_fractured=False,
        notes=(),
    )


def _step(p: float, price: float, *, burn: bool = False, fix: float = 0.0, tol: int = 0):
    return MethodStep(
        "s",
        (RuleInfo("Exalted Orb", "GAME", ""),),
        p,
        1 / p,
        price,
        "GAME",
        burn,
        uses=(("a", 1, price),),
        fix_uses=(("fix", 1, fix),) if fix else (),
        tolerance=tol,
    )


# --------------------------------------------------------------------------- cost model


def test_cost_model_closed_forms() -> None:
    # a retry step with p=0.5 and price 1 takes 2 uses on average
    assert _cost_model([_step(0.5, 1.0)], 0.0).mean == pytest.approx(2.0)
    # a burn step with p=0.25: 4 items, each pays the step once
    c = _cost_model([_step(0.25, 1.0, burn=True)], 0.0)
    assert c.mean == pytest.approx(4.0) and c.item_chance == pytest.approx(0.25)
    # item price counts per item: (1 + 1) / 0.25
    assert _cost_model([_step(0.25, 1.0, burn=True)], 1.0).mean == pytest.approx(8.0)
    # a miss costs a fix beyond the tolerance: p=0.5, tol 0 -> 1 miss on average x fix 3
    assert _cost_model([_step(0.5, 1.0, fix=3.0)], 0.0).mean == pytest.approx(2.0 + 3.0)
    # tolerance 1 -> (1-p)^2 / p = 0.5 fixes
    assert _cost_model([_step(0.5, 1.0, fix=3.0, tol=1)], 0.0).mean == pytest.approx(2.0 + 1.5)
    # p90 is reproducible and above the mean for a geometric cost
    a = _cost_model([_step(0.1, 1.0)], 0.0, seed=7)
    b = _cost_model([_step(0.1, 1.0)], 0.0, seed=7)
    assert a.p90 == b.p90 and a.p90 > a.mean


# --------------------------------------------------------------------------- ranking


def test_methods_ranked_by_cost_on_fixture_prices() -> None:
    plan = _plan()
    assert not plan.errors and plan.methods
    priced = [m for m in plan.methods if not m.price_unknown]
    assert priced
    costs = [m.cost_mean for m in priced if m.badge is None or m is plan.methods[0]]
    assert all(c is not None and c > 0 for c in costs)
    # every priced method has a p90 at least about its mean (right-skewed costs)
    assert all(m.cost_p90 is not None and m.cost_p90 >= 0.7 * m.cost_mean for m in priced)
    # unpriced methods come after every priced one
    first_unknown = next((i for i, m in enumerate(plan.methods) if m.price_unknown), None)
    if first_unknown is not None:
        assert all(m.price_unknown for m in plan.methods[first_unknown:])
    # the recommendation is the first, flagged once, and is the cheapest clean/near method
    assert plan.recommended is plan.methods[0]
    assert [m.recommended for m in plan.methods].count(True) == 1
    cheapest = min(priced, key=lambda m: m.cost_mean)
    assert plan.recommended.cost_mean <= cheapest.cost_mean * 1.25 + 1e-9
    # same inputs, same answer (seeded)
    again = _plan()
    assert [(m.key, m.cost_mean, m.cost_p90) for m in again.methods] == [
        (m.key, m.cost_mean, m.cost_p90) for m in plan.methods
    ]


def test_every_step_carries_rule_labels_and_game_text() -> None:
    plan = _plan()
    for m in plan.methods:
        assert m.labels and m.steps
        for st in m.steps:
            assert st.rules and st.label
            assert 0 < st.p <= 1
            assert st.attempts == pytest.approx(1.0 if st.once else (st.eff_uses or 1 / st.p))
            for info in st.rules:
                if info.name.startswith("Omen of"):
                    assert info.text == normalize_text(DATA.currencies[info.name])
        assert m.badge in (None, "LIKELY", "UNVERIFIED", "CONFLICT")
        assert (m.badge is None) == (set(m.labels) <= {"GAME", "CONFIRMED"})  # spec K-4


def test_badge_rule_clean_method_within_25_percent_wins() -> None:
    badged = _method("badged", 10.0, badge="UNVERIFIED")
    clean_close = _method("clean_close", 12.4)
    clean_far = _method("clean_far", 12.6)
    out = rank([badged, clean_far, clean_close])
    assert [m.key for m in out][0] == "clean_close" and out[0].recommended
    assert [m.key for m in out] == ["clean_close", "badged", "clean_far"]
    # beyond +25% the cheaper badged method stays first (it keeps its badge)
    out = rank([badged, clean_far])
    assert out[0].key == "badged" and out[0].recommended and out[0].badge == "UNVERIFIED"
    # a CONFLICT method is treated the same
    out = rank([_method("c", 5.0, badge="CONFLICT"), _method("ok", 6.0)])
    assert out[0].key == "ok"
    # a clean method that is cheaper than the badged one simply wins
    out = rank([badged, _method("cheap", 9.0)])
    assert out[0].key == "cheap"
    # an unpriced clean method never displaces a priced badged one
    out = rank([badged, _method("unpriced", None)])
    assert out[0].key == "badged"


def test_real_plan_never_recommends_badged_over_close_clean() -> None:
    plan = _plan()
    top = plan.methods[0]
    if top.badge is not None:
        clean = [m for m in plan.methods if m.badge is None and not m.price_unknown]
        assert all(m.cost_mean > top.cost_mean * 1.25 for m in clean)
    desec = _by_key(plan).get("desecration")
    assert desec is not None and desec.badge == "UNVERIFIED"  # the 3-option reveal is assumed


# --------------------------------------------------------------------------- Forgemark


def test_forgemark_is_a_fractured_result_with_unknown_price() -> None:
    plan = _plan()
    fm = _by_key(plan)["forgemark"]
    assert fm.result_fractured
    marks = [st for st in fm.steps if st.result_fractured]
    assert len(marks) == 1 and marks[0].burn  # one reforge per item: a miss ruins the item
    assert fm.price_unknown and fm.cost_mean is None and fm.cost_known > 0
    assert any("fractured" in n for n in fm.notes)
    assert fm.key in {m.key for m in plan.methods[-2:]} or all(
        m.price_unknown for m in plan.methods[plan.methods.index(fm) :]
    )
    # the step's rule is a Forgemark rule with its label from the registry
    rule = RULE_BY_NAME[marks[0].rules[0].name]
    assert rule.kind == "reforge" and marks[0].rules[0].label == rule.label
    # the chance is the simulator's: the result must be a wanted modifier of that side
    assert 0 < marks[0].p < 1


def test_basic_forgemark_above_item_level_64_is_a_conflict() -> None:
    from poe2gp.craft_methods import _m_forgemark, _Path

    basic = RULE_BY_NAME["Crimson Iron"]
    ctx = make_ctx(BASE, ILVL, DATA)
    path = _m_forgemark(
        ctx, PlanState(BASE, ILVL, "Normal", ()), TARGETS, PRICES, target_idx=1, rule=basic
    )
    assert isinstance(path, _Path) and path.ok
    step = next(s for s in path.steps if s.result_fractured)
    assert step.label == "CONFLICT"  # the item-level cap of 64 is disputed (spec §3)


# --------------------------------------------------------------------------- prices


def test_unknown_prices_mark_methods_and_rank_last() -> None:
    plan = _plan(prices={})
    assert plan.methods
    assert all(m.price_unknown and m.cost_mean is None and m.cost_p90 is None for m in plan.methods)
    assert all(m.missing_prices for m in plan.methods)
    # partial prices: the method whose prices are all known ranks before the others
    partial = {**PRICES}
    partial.pop("Preserved Jawbone")
    plan = _plan(prices=partial)
    by = _by_key(plan)
    assert (
        by["desecration"].price_unknown and "Preserved Jawbone" in by["desecration"].missing_prices
    )
    assert not by["alchemy_chaos"].price_unknown
    order = [m.key for m in plan.methods]
    assert order.index("alchemy_chaos") < order.index("desecration")


def test_exalted_conversion() -> None:
    plan = _plan(exalted_per_divine=100.0)
    for m in plan.methods:
        if m.cost_mean is not None:
            assert m.cost_mean_ex == pytest.approx(m.cost_mean * 100.0)


# --------------------------------------------------------------------------- buy options


def test_buy_options_join_the_ranking() -> None:
    cheap = BuyOption("finished, 4 div", 4.0, url="https://example.invalid/a")
    pricey = BuyOption("finished, 900 div", 900.0)
    nameless = BuyOption("no price", None)
    partial = BuyOption("2 of 3 mods, 0.1 div", 0.1, complete=False)
    base = _plan()
    cheapest_craft = min(m.cost_mean for m in base.methods if m.cost_mean is not None)
    plan = _plan(buy_options=[pricey, cheap, nameless, partial])
    keys = [m.key for m in plan.methods]
    assert {"buy:finished, 4 div", "buy:finished, 900 div", "buy:no price"} <= set(keys)
    # a partial listing is a base needing more crafting: it is never a method nor a pick
    assert "buy:2 of 3 mods, 0.1 div" not in keys
    buy = {m.key: m for m in plan.methods if m.kind == "buy"}
    assert buy["buy:finished, 4 div"].cost_mean == 4.0 and not buy["buy:no price"].cost_mean
    assert buy["buy:no price"].price_unknown
    assert buy["buy:finished, 4 div"].buy.url == "https://example.invalid/a"
    # priced methods sorted by cost; the unpriced listing after them
    priced = [m for m in plan.methods if not m.price_unknown]
    assert plan.methods.index(buy["buy:no price"]) > plan.methods.index(priced[-1])
    # a complete listing below every craft becomes the recommendation
    if 4.0 < cheapest_craft:
        assert plan.recommended.key == "buy:finished, 4 div"
    # a listing is never badged and has no steps
    assert buy["buy:finished, 4 div"].badge is None and not buy["buy:finished, 4 div"].steps


def test_buy_option_below_cost_is_recommended() -> None:
    plan = _plan(buy_options=[BuyOption("bargain", 0.0001)])
    assert plan.recommended.key == "buy:bargain"


def test_incomplete_listing_is_never_recommended_even_when_merged_directly() -> None:
    cheap_partial = _method("buy:p", 0.1)
    cheap_partial = replace(cheap_partial, kind="buy", buy=BuyOption("p", 0.1, complete=False))
    craft = _method("craft", 5.0)
    ranked = rank([cheap_partial, craft])
    assert [m.key for m in ranked if m.recommended] == ["craft"]


def test_nothing_is_recommended_when_every_method_is_unpriced() -> None:
    plan = _plan(prices={})
    assert plan.methods and all(m.price_unknown for m in plan.methods)
    assert plan.recommended is None and not any(m.recommended for m in plan.methods)
    assert [m.key for m in rank([_method("a", None), _method("b", None)]) if m.recommended] == []


def test_unpriced_method_is_not_recommended_ahead_of_a_priced_one() -> None:
    ranked = rank([_method("unpriced", None), _method("priced", 50.0)])
    assert ranked[0].key == "priced" and ranked[0].recommended


def test_likely_rules_count_as_badged() -> None:
    # item level 64: above it the basic Forgemark is labelled CONFLICT, not LIKELY
    plan = plan_methods(BASE, 64, TARGETS, PRICES, DATA)
    likely = [m for m in plan.methods if m.kind != "buy" and "LIKELY" in m.labels]
    assert likely and all(m.badge in ("LIKELY", "UNVERIFIED", "CONFLICT") for m in likely)
    clean = _method("clean", 12.0)
    badged = _method("badged", 10.0, badge="LIKELY")
    assert rank([badged, clean])[0].key == "clean"  # within 25%
    assert rank([badged, _method("far", 13.0)])[0].key == "badged"  # 30% more: no


def test_base_price_unknown_is_shown_as_bases_not_free() -> None:
    plan = _plan()
    craft = [m for m in plan.methods if m.kind != "buy"]
    assert craft and all(m.bases is not None and m.bases >= 1 for m in craft)
    priced = _plan(base_price_div=2.0)
    assert all(m.bases is None for m in priced.methods)
    assert priced.methods[0].cost_mean > 0


# --------------------------------------------------------------------------- inputs


def test_invalid_targets_and_corrupted_items_give_errors() -> None:
    bad = plan_methods(BASE, ILVL, [Target("NoSuchFamily", "prefix")], PRICES, DATA)
    assert bad.errors and not bad.methods
    assert plan_methods(BASE, ILVL, [], PRICES, DATA).errors
    corrupted = PlanState(BASE, ILVL, "Rare", (), corrupted=True)
    assert plan_methods(BASE, ILVL, TARGETS, PRICES, DATA, state=corrupted).errors


def test_assumptions_are_stated() -> None:
    text = " ".join(_plan().assumptions).lower()
    assert "equally likely" in text and "quality" in text and "forgemark" in text


def test_first_step_chance_is_the_simulator_chance() -> None:
    """A pasted rare with every suffix slot taken: one Exalted Orb can only add a prefix, so
    its chance is (wanted prefix mods) / (prefix mods that can roll)."""
    state = _fixture_state("entropy_3_exalt.txt")
    plan = plan_methods(BASE, ILVL, [ALL_DMG], PRICES, DATA, state=state)
    method = _by_key(plan)["alchemy_chaos"]
    step = method.steps[0]
    assert step.title == "Exalted Orb"  # no omen: the suffix side is full
    ctx = make_ctx(BASE, ILVL, DATA)
    sim, goal = sim_inputs(ctx, state, [ALL_DMG])
    outs = craft_sim.outcomes(sim, RULE_BY_NAME["Exalted Orb"], DATA)
    assert outs and all(st.mods[-1].side == "prefix" for _p, st in outs)
    wanted = sum(1 for _p, st in outs if st.mods[-1].mod_id in goal.ids[0])
    assert wanted and step.p == pytest.approx(wanted / len(outs))


# --------------------------------------------------------------------------- 2026-12-12 sceptre


def test_pasted_sceptre_with_only_prefixes_open_uses_prefix_only_effects() -> None:
    """Clasped Sceptre ilvl 76: suffixes Regen T2, Attack Speed T2 and the crafted essence
    Aura suffix (all full), one T7 lightning prefix, two open prefixes."""
    state = _fixture_state("entropy_3_exalt.txt")
    assert [m.side for m in state.mods].count("suffix") == 3
    targets = [ALL_DMG, Target("LocalIncreasedSpiritPercent", "prefix"), REGEN, ATK_SPEED, AURA]
    plan = plan_methods(BASE, ILVL, targets, PRICES, DATA, state=state)
    assert plan.methods
    omens_seen: set[str] = set()
    for method in plan.methods:
        for step in method.steps:
            for info in step.rules:
                if not info.name.startswith("Omen of"):
                    continue
                omens_seen.add(info.name)
                assert "Dextral" not in info.name, (method.key, step.title)
                assert info.text == normalize_text(DATA.currencies[info.name])
                assert normalize_text(RULE_BY_NAME[info.name].game_text) == info.text
    assert not any("Dextral" in o for o in omens_seen)  # never a suffix-only effect
    # every add the methods make lands a prefix (the suffix side is full)
    ctx = make_ctx(BASE, ILVL, DATA)
    sim, _goal = sim_inputs(ctx, state, targets)
    outs = craft_sim.outcomes(sim, RULE_BY_NAME["Exalted Orb"], DATA)
    assert outs and all(st.mods[-1].side == "prefix" for _p, st in outs)
    # the plan names the real cost drivers: omen steps are priced from the fixture book
    assert plan.recommended is not None and plan.recommended.cost_mean is not None


def test_normal_base_methods_cover_the_k4_list() -> None:
    plan = _plan(SCEPTRE_TARGETS)
    keys = {m.key for m in plan.methods} | {name for name, _why in plan.skipped}
    # essence start / alchemy+chaos / desecration / perfect essence / forgemark / fracture
    by = _by_key(plan)
    assert "perfect_essence" in by  # Aura only comes from a Perfect essence
    assert "forgemark" in by or any("Forgemark" in n for n in keys)
    assert any(k.startswith("desecration") for k in by) or any("Desecration" in n for n in keys)
    for m in plan.methods:
        assert m.steps and all(0 < st.p <= 1 for st in m.steps)


def test_prefix_targets_with_both_sides_open_use_sinistral_omens() -> None:
    """Same sceptre without its crafted Aura suffix: both sides have room but only prefixes
    are wanted, so the omens must keep the new modifier on the prefix side."""
    state = _fixture_state("entropy_3_exalt.txt")
    state = PlanState(
        state.base, state.ilvl, state.rarity, tuple(m for m in state.mods if m.kind != "crafted")
    )
    targets = [ALL_DMG, Target("LocalIncreasedSpiritPercent", "prefix")]
    plan = plan_methods(BASE, ILVL, targets, PRICES, DATA, state=state)
    by = _by_key(plan)
    exalt_steps = [st for st in by["alchemy_chaos"].steps if st.rules[0].name == "Exalted Orb"]
    assert exalt_steps and exalt_steps[0].rules[1].name == "Omen of Sinistral Exaltation"
    necro = [
        info.name
        for m in plan.methods
        for st in m.steps
        for info in st.rules
        if "Necromancy" in info.name
    ]
    assert necro and set(necro) == {"Omen of Sinistral Necromancy"}
    for m in plan.methods:
        for st in m.steps:
            for info in st.rules:
                assert "Dextral" not in info.name, (m.key, st.title)


# --------------------------------------------------------------------------- final review (R3)


def _mstep(p, price, **kw):
    fix = kw.pop("fix", 0.0)
    step = _step(p, price, fix=fix, tol=kw.pop("tol", 0))
    return replace(step, **kw)


def test_junk_slots_are_shared_across_steps() -> None:
    """Free slots are one budget for the whole item: junk step A leaves is not free for B."""
    a = _step(0.5, 1.0, fix=10.0, tol=1)
    b = _step(0.5, 1.0, fix=10.0, tol=1)
    cost = _cost_model((a, b), 0.0)
    # A: 2 uses + 0.5 fixes; B has 0.5 slots left: 0.75 fixes (independent slots: 0.5)
    assert cost.mean == pytest.approx(2 + 2 + 10 * (0.5 + 0.75))


def test_annulment_that_can_hit_a_wanted_mod_is_priced_not_retried() -> None:
    restore = _step(0.25, 0.5)  # re-adding costs 0.5 / 0.25 = 2 div, fixes included
    once = _mstep(0.8, 2.0, once=True, p_loss=0.2, restore=restore)
    assert _cost_model((once,), 0.0).mean == pytest.approx(2.0 + 0.2 * 2.0)
    # a retry step that can lose progress walks the loss back: its uses are eff_uses
    walk = _mstep(0.5, 1.0, p_loss=0.25, eff_uses=8.0)
    assert _cost_model((walk,), 0.0).mean == pytest.approx(8.0)
    assert _cost_model((walk,), 0.0).quantities["a"] == pytest.approx(8.0)


def test_restore_is_priced_in_full_including_its_fix_uses() -> None:
    fixed = _step(0.5, 1.0, fix=10.0, tol=0)  # 2 uses + 1 expected miss fixed at 10
    once = _mstep(0.9, 1.0, once=True, p_loss=0.1, restore=fixed)
    assert _cost_model((once,), 0.0).mean == pytest.approx(1.0 + 0.1 * (2.0 + 1.0 * 10.0))


def test_p90_samples_failed_items() -> None:
    burn = _step(0.1, 1.0, burn=True)
    cost = _cost_model((burn,), 0.0, n=4000)
    assert cost.mean == pytest.approx(10.0)
    assert cost.p90 > cost.mean  # an unlucky run needs many ruined items


def test_real_plan_prices_the_risk_of_removing_a_wanted_modifier() -> None:
    plan = _plan(prices={**PRICES, "Ancient Jawbone": 0.01, "Preserved Jawbone": 5.0})
    lossy = [(m, st) for m in plan.methods for st in m.steps if st.p_loss > 0]
    assert lossy
    for _m, st in lossy:
        assert "Chance to remove a wanted modifier" in st.note
        if st.once:  # Annulment: the full re-add (an Exalt incl. its own Annulment fixes)
            assert st.attempts == 1.0 and st.restore is not None
            assert st.restore.fix_uses and st.restore.title.startswith("Exalted")
        else:  # Chaos: the side stays full, so the loss is walked back with the same step
            assert st.eff_uses > 1 / st.p and st.restore is None
    assert any("full cost of getting the modifier back" in a for a in plan.assumptions)


def test_chaos_method_pays_for_losing_a_wanted_modifier_and_is_not_recommended() -> None:
    plan = _plan()
    chaos = _by_key(plan)["alchemy_chaos"]
    step = next(st for st in chaos.steps if st.p_loss > 0 and not st.once)
    use = sum(price or 0.0 for _n, _q, price in step.uses)
    naive = use / step.p  # the old price: every miss a plain retry
    walked = use * step.eff_uses
    assert walked > 2 * naive  # q = 33% against p = 4%: the walk back dominates
    assert chaos.cost_mean >= walked  # the method includes it
    cheaper = [m for m in plan.methods if m.cost_mean is not None and m.cost_mean < chaos.cost_mean]
    assert cheaper and plan.recommended.key != "alchemy_chaos"


def test_ensure_room_removes_one_junk_modifier_only() -> None:
    from poe2gp.craft_plan import PlanMod

    pool = DATA.pool(BASE, ILVL)
    suffixes = [f for f in pool if f.side == "suffix"]
    wanted = next(f for f in suffixes if f.type == REGEN.family_type)
    junk = [f for f in suffixes if f.type != REGEN.family_type][:2]
    mods = tuple(
        PlanMod(None, "suffix", f.type, f.groups, f.tiers[0].mod.level, "normal", 1, f.type)
        for f in (wanted, *junk)
    )
    state = PlanState(BASE, ILVL, "Rare", mods)
    ctx = make_ctx(BASE, ILVL, DATA)
    path = _Path(ctx, state, [REGEN, ALL_DMG], PRICES)
    before = path.count("suffix")
    assert before == 3 and path.ensure_room("suffix")
    assert path.count("suffix") == 2  # one removal frees one slot (was two)
    assert path.steps[-1].once and path.steps[-1].p_loss > 0


def test_cheapest_priced_essence_that_meets_the_tier_wins() -> None:
    prices = {**PRICES, "Lesser Essence of Command": 0.5, "Essence of Command": 0.1}
    prices["Greater Essence of Command"] = 0.3
    plan = _plan(targets=[ALL_DMG], prices=prices)
    titles = [st.title for st in plan.methods[0].steps] if plan.methods else []
    essence = _by_key(plan)["essence_exalt"]
    assert any(st.title == "Essence of Command" for st in essence.steps), titles
    # a tier floor excludes the cheap lesser ones
    tight = _plan(targets=[Target(ALL_DMG.family_type, "prefix", 4)], prices=prices)
    steps = [st.title for st in _by_key(tight)["essence_exalt"].steps]
    assert "Greater Essence of Command" in steps


def test_bone_is_picked_by_price() -> None:
    cheap_ancient = _plan(prices={**PRICES, "Ancient Jawbone": 0.01, "Preserved Jawbone": 5.0})
    assert "Ancient Jawbone" in _by_key(cheap_ancient)["desecration"].name
    cheap_preserved = _plan(prices={**PRICES, "Ancient Jawbone": 5.0, "Preserved Jawbone": 0.01})
    assert "Preserved Jawbone" in _by_key(cheap_preserved)["desecration"].name


def test_desecration_miss_uses_omen_of_light_unless_the_side_omen_is_much_cheaper() -> None:
    def fix_names(prices):
        method = _by_key(_plan(prices=prices))["desecration"]
        step = next(st for st in method.steps if "Jawbone" in st.title)
        return [u[0] for u in step.fix_uses]

    assert "Omen of Light" in fix_names({**PRICES, "Omen of Light": 0.3})
    assert "Omen of Light" not in fix_names({**PRICES, "Omen of Light": 50.0})
    assert "Omen of Light" not in fix_names(PRICES)  # no price for it: the priced fix wins


def test_method_names_match_their_steps() -> None:
    plan = _plan()
    for m in plan.methods:
        titles = " ".join(st.title for st in m.steps)
        if m.kind == "perfect_essence":
            assert ("Crystallisation" in m.name) == ("Crystallisation" in titles)
        if m.kind == "fracture":
            assert "then Chaos" not in m.name or "Chaos Orb" in titles


def test_fracture_is_skipped_on_a_magic_item() -> None:
    magic = PlanState(BASE, ILVL, "Magic", ())
    plan = _plan(state=magic)
    why = dict(plan.skipped).get("Fracturing Orb lock", "")
    assert "magic" in why and "fracture" not in _by_key(plan)


def test_cleanup_with_every_mod_fractured_does_not_crash() -> None:
    from poe2gp.craft_plan import PlanMod

    pool = DATA.pool(BASE, ILVL)
    fam = [f for f in pool if f.side == "suffix"][:3]
    mods = tuple(
        PlanMod(None, "suffix", f.type, f.groups, f.tiers[0].mod.level, "fractured", 1, f.type)
        for f in fam
    )
    ctx = make_ctx(BASE, ILVL, DATA)
    path = _Path(ctx, PlanState(BASE, ILVL, "Rare", mods), [ALL_DMG, REGEN], PRICES)
    path.levels_known = True
    assert path.cleanup({"suffix"}) is False  # no crash on min() of nothing


def test_greater_and_perfect_exalted_orbs_are_compared_for_high_tier_targets() -> None:
    """The add step takes the cheapest of Exalted / Greater / Perfect Exalted per hit chance."""
    targets = [
        Target(ALL_DMG.family_type, "prefix", 2),
        Target(REGEN.family_type, "suffix", 1),
        Target(ATK_SPEED.family_type, "suffix", 1),
    ]

    def adds(extra):
        plan = _plan(targets=targets, prices={**PRICES, **extra})
        method = _by_key(plan)["alchemy_chaos"]
        return method, [st.title.split(" + ")[0] for st in method.steps if "Exalted" in st.title]

    base_m, base_titles = adds({})
    cheap_m, cheap_titles = adds({"Greater Exalted Orb": 0.02, "Perfect Exalted Orb": 0.02})
    dear_m, dear_titles = adds({"Greater Exalted Orb": 9.0, "Perfect Exalted Orb": 9.0})
    assert set(base_titles) == {"Exalted Orb"} and set(dear_titles) == {"Exalted Orb"}
    assert any(t != "Exalted Orb" for t in cheap_titles)
    assert cheap_m.cost_mean < base_m.cost_mean  # a cheap higher-tier orb pays off
    assert dear_m.cost_mean == pytest.approx(base_m.cost_mean)  # an expensive one is ignored


def test_add_currency_is_chosen_by_full_cost_not_price_per_hit() -> None:
    """Annulment fixes for misses dominate: a dearer Greater Exalted Orb with twice the hit
    chance beats plain Exalted although price / p says otherwise."""
    targets = [
        Target(ALL_DMG.family_type, "prefix", 2),
        Target(REGEN.family_type, "suffix", 1),
        Target(ATK_SPEED.family_type, "suffix", 1),
    ]
    prices = {**PRICES, "Greater Exalted Orb": 0.3, "Perfect Exalted Orb": 1.0}
    method = _by_key(_plan(targets=targets, prices=prices))["alchemy_chaos"]
    adds = [st for st in method.steps if "Exalted" in st.title]
    plain = _by_key(_plan(targets=targets))["alchemy_chaos"]
    plain_adds = [st for st in plain.steps if "Exalted" in st.title]
    assert {st.title.split(" + ")[0] for st in adds} == {"Greater Exalted Orb"}
    first = adds[0]
    plain_first = plain_adds[0]
    assert first.cost_div / first.p > plain_first.cost_div / plain_first.p  # per-hit says plain
    assert method.cost_mean < plain.cost_mean  # the full cost says Greater


def test_annulment_that_refills_its_slot_is_repeated() -> None:
    """A lost wanted mod is re-added into the slot the Annulment freed, so the Annulment is
    used again: E = (A + p R) / (1 - p)."""
    restore = _step(0.5, 1.0)  # R = 2
    once = _mstep(0.67, 1.0, once=True, p_loss=1 / 3, restore=restore, repeat_on_loss=True)
    assert _cost_model((once,), 0.0).mean == pytest.approx((1.0 + 2 / 3) / (2 / 3))  # factor 1.5
    single = _mstep(0.67, 1.0, once=True, p_loss=1 / 3, restore=restore)  # essence: no repeat
    assert _cost_model((single,), 0.0).mean == pytest.approx(1.0 + 2 / 3)
    nearly = _mstep(0.01, 1.0, once=True, p_loss=1.0, restore=restore, repeat_on_loss=True)
    assert _cost_model((nearly,), 0.0).mean == pytest.approx((1.0 + 0.99 * 2) / 0.01)  # capped


def test_ensure_room_annulment_factor_follows_the_wanted_share() -> None:
    from poe2gp.craft_plan import PlanMod

    pool = DATA.pool(BASE, ILVL)
    suffixes = {f.type: f for f in pool if f.side == "suffix"}
    junk = next(
        f for t, f in suffixes.items() if t not in (REGEN.family_type, ATK_SPEED.family_type)
    )
    fams = (suffixes[REGEN.family_type], suffixes[ATK_SPEED.family_type], junk)
    mods = tuple(
        PlanMod(None, "suffix", f.type, f.groups, f.tiers[0].mod.level, "normal", 1, f.type)
        for f in fams
    )
    ctx = make_ctx(BASE, ILVL, DATA)
    path = _Path(ctx, PlanState(BASE, ILVL, "Rare", mods), [REGEN, ATK_SPEED, ALL_DMG], PRICES)
    assert path.ensure_room("suffix")
    step = path.steps[-1]
    assert step.once and step.repeat_on_loss and step.p_loss == pytest.approx(2 / 3, abs=0.02)
    a = sum(price or 0.0 for _n, _q, price in step.uses)
    r = _expected_step(step.restore, 0.0)[0]
    cost = _expected_step(step, 0.0)[0]
    assert cost == pytest.approx((a + step.p_loss * r) / (1 - step.p_loss))
    assert cost / (a + step.p_loss * r) == pytest.approx(3.0, abs=0.2)  # two wanted + one junk


def test_restore_counts_only_a_hit_on_the_lost_target() -> None:
    from poe2gp.craft_plan import PlanMod, step_probability

    pool = DATA.pool(BASE, ILVL)
    suffixes = {f.type: f for f in pool if f.side == "suffix"}
    others = [f for t, f in suffixes.items() if t not in (REGEN.family_type, ATK_SPEED.family_type)]
    fams = (suffixes[REGEN.family_type], others[0], others[1])
    mods = tuple(
        PlanMod(None, "suffix", f.type, f.groups, f.tiers[0].mod.level, "normal", 1, f.type)
        for f in fams
    )
    ctx = make_ctx(BASE, ILVL, DATA)
    # ATK_SPEED (same side) is still missing: counting it would price a restore too cheaply
    path = _Path(ctx, PlanState(BASE, ILVL, "Rare", mods), [REGEN, ATK_SPEED], PRICES)
    assert path.ensure_room("suffix")
    restore = path.steps[-1].restore
    assert restore is not None
    names = restore.title.split(" + ")
    rule = path._rule(names[0], names[1:])
    gone = replace(
        path.sim, mods=tuple(m for m in path.sim.mods if m.mod_id not in path.goal.ids[0])
    )
    loose = step_probability(ctx, gone, path.goal, rule)  # a hit on ATK_SPEED counts too
    assert loose is not None and restore.p < loose


def test_walk_sampling_has_the_walks_mean() -> None:
    import random

    walk = ((0.5, 0.0), (0.4, 0.3))  # D0 = 2, D1 = (1 + 0.3 * 2) / 0.4 = 4
    rng = random.Random(7)
    uses = [_walk_uses(walk, rng) for _ in range(20000)]
    assert sum(uses) / len(uses) == pytest.approx(4.0, rel=0.05)
