"""Planner engine (T4): rules L1-L6, certainty conditions, no-odds output. Real seed."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest

from poe2gp.craft_data import CraftData, Mod, load_craft_data
from poe2gp.craft_plan import (
    Action,
    PlanMod,
    PlanState,
    Target,
    next_actions,
    route,
    validate_targets,
)

DATA = load_craft_data()
pytestmark = pytest.mark.skipif(DATA.empty, reason="craft seed missing")

BASE = DATA.base_by_name("Clasped Sceptre")
ILVL = 76

ALL_DMG = Target("AlliesInPresenceAllDamage", "prefix")
SPIRIT = Target("LocalIncreasedSpiritPercent", "prefix")
SPIRIT_MANA = Target("LocalIncreasedSpiritAndMana", "prefix")
AURA = Target("EssenceAuraEffect", "suffix")
ATK_SPEED = Target("AlliesInPresenceIncreasedAttackSpeed", "suffix")
REGEN = Target("AlliesInPresenceLifeRegeneration", "suffix")
SCEPTRE_TARGETS = [ALL_DMG, SPIRIT, SPIRIT_MANA, AURA, ATK_SPEED, REGEN]

COLD = ("AlliesInPresenceAddedColdDamage", "prefix")
FIRE = ("AlliesInPresenceAddedFireDamage", "prefix")
MANA = ("IncreasedMana", "prefix")
CRIT = ("AlliesInPresenceCriticalStrikeChance", "suffix")
INT = ("Intelligence", "suffix")


def _mod(
    ref: tuple[str, str] | Target,
    *,
    kind: str = "normal",
    level: int | None = None,
    tier: int | None = 1,
    groups: tuple[str, ...] | None = None,
) -> PlanMod:
    ftype, side = (ref.family_type, ref.side) if isinstance(ref, Target) else ref
    fam = next((f for f in DATA.pool(BASE, ILVL) if (f.type, f.side) == (ftype, side)), None)
    if groups is None:
        if fam is not None:
            groups = fam.groups
        else:  # essence-only family
            groups = next(m.groups for m in DATA.mods.values() if m.type == ftype)
    if level is None:
        level = fam.tiers[0].mod.level if fam is not None else 60
    return PlanMod(None, side, ftype, groups, level, kind, tier, ftype)


def _state(
    *mods: PlanMod, rarity: str = "Rare", corrupted: bool = False, tiers_known: bool = True
) -> PlanState:
    return PlanState(BASE, ILVL, rarity, tuple(mods), corrupted, tiers_known)


def _acts(
    state: PlanState, targets: list[Target], prices: dict[str, float] | None = None, **kw
) -> list[Action]:
    return next_actions(state, targets, prices or {}, DATA, **kw)


def _kinds(acts: list[Action]) -> list[str]:
    return [a.kind for a in acts]


def _essence(acts: list[Action]) -> Action | None:
    return next((a for a in acts if a.kind == "essence"), None)


# entropy_1_start: junk prefix + two target suffixes (the real craft of 2026-12-13)
def _entropy_1() -> PlanState:
    return _state(_mod(COLD), _mod(REGEN, tier=2), _mod(ATK_SPEED, tier=2))


def _entropy_2() -> PlanState:
    aura = _mod(AURA, kind="crafted")
    return _state(_mod(REGEN, tier=2), _mod(ATK_SPEED, tier=2), aura)


# --------------------------------------------------------------------------- T4.1 / T4.2 (L1)


def test_no_omen_when_side_full() -> None:
    state = _state(_mod(REGEN), _mod(ATK_SPEED), _mod(CRIT))
    acts = _acts(state, [ALL_DMG, REGEN, ATK_SPEED])
    top = acts[0]
    assert top.kind == "exalt"
    assert top.omen is None
    assert "no omen: suffixes full" in top.omen_reason
    assert "can only add a prefix" in top.omen_reason
    # mirror: prefixes full -> only a suffix can be added
    full_prefix = _state(_mod(ALL_DMG), _mod(SPIRIT), _mod(COLD))
    top = _acts(full_prefix, [ALL_DMG, SPIRIT, ATK_SPEED])[0]
    assert top.kind == "exalt" and top.omen is None
    assert "prefixes full" in top.omen_reason and "can only add a suffix" in top.omen_reason
    # Desecration obeys L1 as well
    des = next(a for a in _acts(state, [ALL_DMG, REGEN, ATK_SPEED]) if a.kind == "desecrate")
    assert des.omen is None and "suffixes full" in des.omen_reason


def test_side_omen_both_open() -> None:
    state = _state(_mod(COLD), _mod(REGEN))
    top = _acts(state, [ALL_DMG, REGEN])[0]
    assert top.kind == "exalt"
    assert top.omen == "Omen of Sinistral Exaltation"
    # mirror: only a suffix missing -> Dextral
    top = _acts(_state(_mod(ALL_DMG), _mod(CRIT)), [ALL_DMG, REGEN])[0]
    assert top.omen == "Omen of Dextral Exaltation"
    # targets missing on both sides -> no side omen needed
    top = _acts(_state(_mod(COLD)), [ALL_DMG, REGEN])[0]
    assert top.kind == "exalt" and top.omen is None
    assert "both sides" in top.omen_reason


# --------------------------------------------------------------------------- T4.3 / T4.4 (L2)


def test_crystallisation_certain() -> None:
    top = _acts(_entropy_1(), SCEPTRE_TARGETS)[0]
    assert top.kind == "essence"
    assert top.currencies[0].name == "Perfect Essence of Command"
    assert top.omen == "Omen of Sinistral Crystallisation"
    assert top.certainty == "certain"
    assert top.removal_target and "AlliesInPresenceAddedColdDamage" not in top.removal_target
    assert "prefix" in top.removal_target
    assert any(n.basis == "observed in 1.0" and "item level" in n.text for n in top.notes)


def test_crystallisation_risk() -> None:
    # prefix side mixes junk and a target; the suffix side holds only targets
    state = _state(_mod(COLD), _mod(ALL_DMG), _mod(REGEN), _mod(ATK_SPEED))
    ess = _essence(_acts(state, SCEPTRE_TARGETS))
    assert ess is not None
    assert ess.certainty == "random"
    assert ess.omen == "Omen of Sinistral Crystallisation"
    assert "1 of 2 prefixes" in ess.explanation
    assert "1 is a target" in ess.explanation
    assert ess.removal_target and ess.removal_target.startswith("one of 2 prefixes")
    # every removable mod is a target -> the step is not offered at all
    all_targets = _state(_mod(ALL_DMG), _mod(SPIRIT), _mod(REGEN), _mod(ATK_SPEED))
    assert _essence(_acts(all_targets, SCEPTRE_TARGETS)) is None


def test_crystallisation_prefers_all_junk_side() -> None:
    # prefixes: 2 junk; suffixes: junk + target. Both removals random; fewest targets wins.
    state = _state(_mod(COLD), _mod(FIRE), _mod(REGEN), _mod(CRIT))
    ess = _essence(_acts(state, SCEPTRE_TARGETS))
    assert ess is not None and ess.omen == "Omen of Sinistral Crystallisation"
    assert ess.certainty == "random" and "none is a target" in ess.explanation


# --------------------------------------------------------------------------- T4.5 (L3)


def test_desecration_offer() -> None:
    state = _state(_mod(REGEN), _mod(ATK_SPEED))
    acts = _acts(state, [ALL_DMG, SPIRIT, REGEN, ATK_SPEED])
    des = next(a for a in acts if a.kind == "desecrate")
    assert des.currencies[0].name == "Preserved Jawbone"
    assert des.certainty == "choice"
    assert des.omen == "Omen of Sinistral Necromancy"
    texts = {n.text: n.basis for n in des.notes}
    assert texts["Preserved Jawbone gave the lowest tier (T7) in one observation."] == (
        "observed in 1.0"
    )
    assert texts["Ancient bones = higher tiers."] == "unverified"
    assert any("pick 1" in n.text and n.basis == "observed in 1.0" for n in des.notes)
    assert des.pool_count and re.fullmatch(
        r"\d+ of \d+ prefix families are targets", des.pool_count
    )


def test_desecration_bone_by_class() -> None:
    for name, bone in (("Gold Ring", "Preserved Collarbone"), ("Vile Robe", "Preserved Rib")):
        base = DATA.base_by_name(name)
        if base is None:
            pytest.skip(f"{name} not in seed")
        fams = [f for f in DATA.pool(base, 82, source="desecration") if f.side == "prefix"]
        targets = [Target(fams[0].type, "prefix")]
        st = PlanState(base, 82, "Rare", ())
        acts = next_actions(st, targets, {}, DATA)
        des = [a for a in acts if a.kind == "desecrate"]
        assert des and des[0].currencies[0].name == bone


# --------------------------------------------------------------------------- T4.6 (L4)


def _full_prefix_state(lowest: PlanMod, others: tuple[PlanMod, PlanMod]) -> PlanState:
    return _state(lowest, *others, _mod(REGEN), _mod(ATK_SPEED), _mod(CRIT))


def test_whittling_target() -> None:
    junk_low = _mod(COLD, level=10)
    state = _full_prefix_state(junk_low, (_mod(ALL_DMG, level=82), _mod(SPIRIT, level=82)))
    acts = _acts(state, [ALL_DMG, SPIRIT, SPIRIT_MANA, REGEN, ATK_SPEED])
    w = next(a for a in acts if a.kind == "whittle")
    assert w.omen == "Omen of Whittling"
    assert "level 10" in w.explanation and "Cold Damage" in w.removal_target
    assert w.currencies[0].name == "Chaos Orb"
    # lowest-level mod is a target -> Whittling must not be suggested
    low_target = _full_prefix_state(
        _mod(ALL_DMG, level=5), (_mod(COLD, level=40), _mod(SPIRIT, level=82))
    )
    acts = _acts(low_target, [ALL_DMG, SPIRIT, SPIRIT_MANA, REGEN, ATK_SPEED])
    assert "whittle" not in _kinds(acts)
    # ... and a fractured lowest-level mod is never assumed to be skipped
    frac = _full_prefix_state(
        _mod(COLD, level=5, kind="fractured"), (_mod(ALL_DMG), _mod(MANA, level=40))
    )
    assert "whittle" not in _kinds(_acts(frac, [ALL_DMG, SPIRIT, REGEN, ATK_SPEED]))


# --------------------------------------------------------------------------- T4.7 (L5)


def test_route_burns_base() -> None:
    steps = route(BASE, ILVL, [SPIRIT, REGEN], {}, DATA)  # no essence grants these
    assert (
        steps[0].kind == "route_start" and "Transmutation + Orb of Augmentation" in steps[0].title
    )
    assert any("burns the base" in n.text for n in steps[0].notes)
    assert {a.kind for a in steps} >= {"route_start", "route_regal", "route_exalt"}
    # normal item state: same start options through next_actions
    normal = _acts(_state(rarity="Normal"), [ALL_DMG, REGEN])
    assert any("burns the base" in n.text for a in normal for n in a.notes)


def test_route_uses_essence_start_and_guaranteed_step() -> None:
    steps = route(BASE, ILVL, SCEPTRE_TARGETS, {}, DATA)
    assert steps[0].kind == "route_start" and "Essence of Command" in steps[0].title
    assert "route_regal" not in _kinds(steps)
    ess = next(a for a in steps if a.kind == "route_essence")
    assert ess.currencies[0].name == "Perfect Essence of Command"
    assert "Crystallisation" in ess.omen_reason
    # nothing in a route is a promise
    assert all(a.certainty != "certain" for a in steps)
    assert "route_fix_annul" in _kinds(steps)


def test_route_rejects_invalid_targets() -> None:
    steps = route(BASE, ILVL, [ALL_DMG, SPIRIT, SPIRIT_MANA, Target(*MANA[::-1])], {}, DATA)
    assert _kinds(steps) == ["blocked"]


# --------------------------------------------------------------------------- T4.8


def test_invalid_targets() -> None:
    four = [ALL_DMG, SPIRIT, SPIRIT_MANA, Target("IncreasedMana", "prefix")]
    errs = validate_targets(four, BASE, ILVL, DATA)
    assert any("Too many prefix targets" in e for e in errs)
    assert validate_targets(SCEPTRE_TARGETS, BASE, ILVL, DATA) == []
    # a family that does not exist on this base
    errs = validate_targets([Target("NoSuchFamily", "prefix")], BASE, ILVL, DATA)
    assert errs and "cannot be crafted" in errs[0]
    # wrong side
    assert validate_targets([Target("AlliesInPresenceAllDamage", "suffix")], BASE, ILVL, DATA)
    # min tier above what the item level allows (T1 needs level 82)
    errs = validate_targets([Target("AlliesInPresenceAllDamage", "prefix", 1)], BASE, 60, DATA)
    assert errs and "not reachable" in errs[0]
    assert (
        validate_targets([Target("AlliesInPresenceAllDamage", "prefix", 1)], BASE, 82, DATA) == []
    )
    # duplicate target
    assert validate_targets([ALL_DMG, ALL_DMG], BASE, ILVL, DATA)
    # next_actions refuses invalid targets with a single blocked action
    acts = _acts(_state(), four)
    assert _kinds(acts) == ["blocked"] and "Too many" in acts[0].explanation


def test_targets_sharing_a_group_rejected() -> None:
    twin = Mod(
        "FakeAllDamage", "x", "prefix", "FakeAllDamageType", ("AllDamage",), 1, "Fake", (), "item"
    )
    data = CraftData(
        version=DATA.version,
        base_index=DATA.base_index,
        mods={**DATA.mods, twin.id: twin},
        spawns={**DATA.spawns, twin.id: (("sceptre", 1),)},
        essences=DATA.essences,
        currencies=DATA.currencies,
    )
    errs = validate_targets([ALL_DMG, Target("FakeAllDamageType", "prefix")], BASE, ILVL, data)
    assert any("share the modifier group AllDamage" in e for e in errs)


# --------------------------------------------------------------------------- T4.9

_PROB_WORDS = re.compile(
    r"\b(probab\w*|odds|likely|expected attempts?|on average)\b", re.IGNORECASE
)
_PROB_PCT = re.compile(r"\d+(\.\d+)?\s*%\s*(chance|of the time)", re.IGNORECASE)


def _prose(a: Action) -> list[str]:
    """Our own advice text. Mod labels/text stay verbatim and may contain '%' or 'Chance'."""
    return [a.omen_reason, a.explanation, a.pool_count or "", *(n.text for n in a.notes)]


def test_no_probabilities() -> None:
    states = [
        _entropy_1(),
        _entropy_2(),
        _state(rarity="Normal"),
        _state(_mod(COLD), rarity="Magic"),
        _state(_mod(COLD), _mod(FIRE), _mod(MANA), _mod(REGEN), _mod(ATK_SPEED), _mod(CRIT)),
        _state(
            _mod(COLD, kind="desecrated"),
            _mod(ALL_DMG),
            _mod(SPIRIT),
            _mod(REGEN),
            _mod(ATK_SPEED),
            _mod(CRIT),
        ),
        _state(corrupted=True),
        _state(tiers_known=False),
    ]
    acts = [a for s in states for a in _acts(s, SCEPTRE_TARGETS, {"Exalted Orb": 0.01})]
    acts += route(BASE, ILVL, SCEPTRE_TARGETS, {"Exalted Orb": 0.01}, DATA)
    # a done state, and the alloy / chaos-heavy paths
    acts += _acts(_state(*(_mod(t) for t in [ALL_DMG, REGEN])), [ALL_DMG, REGEN])
    assert len(acts) > 20
    for a in acts:
        for s in _prose(a):
            # "LIKELY" is the rules registry's confidence label (K-2), not a probability
            s = s.replace("rule label LIKELY", "rule label")
            assert not _PROB_WORDS.search(s) and not _PROB_PCT.search(s), (a.kind, s)
        if a.pool_count:
            assert re.fullmatch(
                r"\d+ of \d+ \w+ families are targets"
                r"( and \d+ of \d+ \w+ families are targets)?",
                a.pool_count,
            )
        assert a.certainty in {"certain", "choice", "random"}
        assert all(n.basis in {"game data", "observed in 1.0", "unverified"} for n in a.notes)


# --------------------------------------------------------------------------- T4.10


def test_replay_sceptre_craft() -> None:
    from pathlib import Path

    from poe2gp.craft_item import parse_item, resolve
    from poe2gp.craft_plan import from_item_state

    fx = Path(__file__).parent / "fixtures" / "craft" / "items"

    def plan(name: str) -> PlanState:
        parsed = parse_item((fx / name).read_text(encoding="utf-8"))
        assert not isinstance(parsed, str), parsed
        item = resolve(parsed, DATA)
        assert not isinstance(item, str), item
        return from_item_state(item)

    s1 = next_actions(plan("entropy_1_start.txt"), SCEPTRE_TARGETS, {}, DATA)[0]
    assert (s1.currencies[0].name, s1.omen, s1.certainty) == (
        "Perfect Essence of Command",
        "Omen of Sinistral Crystallisation",
        "certain",
    )
    s2 = next_actions(plan("entropy_2_essence.txt"), SCEPTRE_TARGETS, {}, DATA)[0]
    assert s2.kind == "exalt" and s2.omen is None and "suffixes full" in s2.omen_reason
    step3 = next_actions(plan("entropy_3_exalt.txt"), SCEPTRE_TARGETS, {}, DATA)
    assert step3[0].kind in {"exalt", "desecrate"} and step3[0].omen is None
    assert all(a.omen is None for a in step3 if a.kind in {"exalt", "desecrate"})
    # the junk Snapping prefix blocks nothing (prefix room is left): no removal yet
    assert not {"annul", "chaos", "whittle"} & set(_kinds(step3))


def test_divine_values_from_entropy_4_final() -> None:
    from pathlib import Path

    from poe2gp.craft_item import parse_item, resolve
    from poe2gp.craft_plan import from_item_state

    fx = Path(__file__).parent / "fixtures" / "craft" / "items" / "entropy_4_final.txt"
    parsed = parse_item(fx.read_text(encoding="utf-8"))
    assert not isinstance(parsed, str), parsed
    item = resolve(parsed, DATA)
    assert not isinstance(item, str), item
    state = from_item_state(item)
    triples = {t for m in state.mods for t in m.values}
    assert (16.0, 15.0, 20.0) in triples and (13.0, 11.0, 13.0) in triples
    assert (22.0, 21.0, 24.0) not in triples  # not on this item
    # the aura roll (16 of 15-20) is below its max -> Divine is suggested when it is a target
    acts = next_actions(state, [AURA], {"Divine Orb": 1.0}, DATA)
    assert _kinds(acts) == ["done", "divine"]
    assert "Aura Skills have (15-20)% increased Magnitudes" in acts[1].explanation
    assert acts[1].cost_div == 1.0
    # attack speed 13 of 11-13 sits at its maximum -> no Divine
    assert _kinds(next_actions(state, [ATK_SPEED], {}, DATA)) == ["done"]


def test_value_triples_parsing() -> None:
    from poe2gp.craft_plan import _value_triples

    assert _value_triples("16(15-20)% increased Magnitudes") == [(16.0, 15.0, 20.0)]
    assert _value_triples("+161(150-164) to maximum Mana") == [(161.0, 150.0, 164.0)]
    assert _value_triples("1 to 20(16-22) added Attack Lightning Damage") == [(20.0, 16.0, 22.0)]
    assert _value_triples("22(21-24) to 35(32-37) added Cold") == [
        (22.0, 21.0, 24.0),
        (35.0, 32.0, 37.0),
    ]
    assert _value_triples("25.6(23.1-29) Life per second") == [(25.6, 23.1, 29.0)]
    assert _value_triples("Grants nothing") == []


# --------------------------------------------------------------------------- T4.11


def test_corrupted_no_actions() -> None:
    acts = _acts(_state(_mod(COLD), corrupted=True), SCEPTRE_TARGETS)
    assert len(acts) == 1
    assert acts[0].kind == "blocked" and not acts[0].currencies and acts[0].omen is None
    assert "corrupted" in acts[0].explanation.lower()
    assert acts[0].cost_div is None


# --------------------------------------------------------------------------- T4.12


def test_certainty_conditions() -> None:
    base_state = _entropy_1()
    assert _essence(_acts(base_state, SCEPTRE_TARGETS)).certainty == "certain"

    # (a) fractured mod on the removal side: never "certain"
    frac = _state(_mod(COLD), _mod(FIRE, kind="fractured"), _mod(REGEN), _mod(ATK_SPEED))
    ess = _essence(_acts(frac, SCEPTRE_TARGETS))
    assert ess is not None and ess.certainty != "certain"
    assert "fractured" in ess.explanation
    # a side holding only a fractured mod has nothing removable -> not offered
    only_frac = _state(_mod(COLD, kind="fractured"), _mod(REGEN), _mod(ATK_SPEED))
    assert _essence(_acts(only_frac, SCEPTRE_TARGETS)) is None

    # (b) two removable mods on the side: not certain
    two = _state(_mod(COLD), _mod(FIRE), _mod(REGEN), _mod(ATK_SPEED))
    assert _essence(_acts(two, SCEPTRE_TARGETS)).certainty == "random"

    # (c) the group of the new mod is already on the item (a junk prefix carrying AuraEffect)
    dup = _state(_mod(COLD, groups=("AuraEffect",)), _mod(REGEN), _mod(ATK_SPEED))
    ess = _essence(_acts(dup, SCEPTRE_TARGETS))
    assert ess is None or ess.certainty != "certain"
    # ... and when the conflicting mod cannot be removed the step is impossible
    dup_frac = _state(
        _mod(FIRE, kind="fractured", groups=("AuraEffect",)),
        _mod(COLD),
        _mod(REGEN),
        _mod(ATK_SPEED),
    )
    assert _essence(_acts(dup_frac, SCEPTRE_TARGETS)) is None

    # (d) no room for the new suffix after removing a prefix: impossible, not offered
    full_suffix = _state(_mod(COLD), _mod(REGEN), _mod(ATK_SPEED), _mod(CRIT))
    ess = _essence(_acts(full_suffix, SCEPTRE_TARGETS))
    assert ess is not None and ess.omen == "Omen of Dextral Crystallisation"  # frees a suffix
    assert "1 of 3 suffixes" in ess.explanation and ess.certainty == "random"
    no_junk_suffix = _state(_mod(COLD), _mod(REGEN), _mod(ATK_SPEED), _mod(AURA, kind="crafted"))
    assert _essence(_acts(no_junk_suffix, SCEPTRE_TARGETS)) is None  # aura already present

    # (e) the removal side equals the added side: the removal frees the slot -> certain
    one_junk_suffix = _state(_mod(ALL_DMG), _mod(REGEN), _mod(ATK_SPEED), _mod(CRIT))
    ess = _essence(_acts(one_junk_suffix, [ALL_DMG, REGEN, ATK_SPEED, AURA]))
    # suffix side holds 2 targets + 1 junk -> random, never certain
    assert ess is not None and ess.certainty == "random"
    lone = _state(_mod(ALL_DMG), _mod(REGEN), _mod(CRIT))
    ess = _essence(_acts(lone, [ALL_DMG, REGEN, AURA]))
    assert ess is not None  # prefix side has a target only; suffix side mixes
    assert ess.omen == "Omen of Dextral Crystallisation" and ess.certainty == "random"
    junk_only_suffix = _state(
        _mod(ALL_DMG), _mod(CRIT), _mod(INT), _mod(("PresenceRadius", "suffix"))
    )
    ess = _essence(_acts(junk_only_suffix, [ALL_DMG, AURA]))
    assert ess is not None and ess.certainty == "random" and "none is a target" in ess.explanation
    single = _state(_mod(ALL_DMG), _mod(CRIT), _mod(SPIRIT), _mod(COLD))
    ess = _essence(_acts(single, [ALL_DMG, SPIRIT, AURA]))
    assert ess is not None and ess.omen == "Omen of Dextral Crystallisation"
    assert ess.certainty == "certain"  # one junk suffix, slot freed by its own removal

    # (f) corrupted: no step at all
    assert _kinds(_acts(replace(base_state, corrupted=True), SCEPTRE_TARGETS)) == ["blocked"]


# --------------------------------------------------------------------------- more rules


def test_essence_only_target_needs_essence() -> None:
    # the aura mod cannot come from Exalted, desecration or Chaos
    state = _state(_mod(ALL_DMG), _mod(SPIRIT), _mod(REGEN), _mod(CRIT))
    acts = _acts(state, [ALL_DMG, SPIRIT, REGEN, AURA])
    assert {"exalt", "desecrate", "chaos"}.isdisjoint(_kinds(acts))
    assert "essence" in _kinds(acts)
    ess = next(a for a in acts if a.kind == "essence")
    assert ess.currencies[0].name == "Perfect Essence of Command"
    # an essence-only target is valid because an essence grants it; an unrelated base is not
    assert validate_targets([AURA], BASE, ILVL, DATA) == []
    ring = DATA.base_by_name("Gold Ring")
    if ring is not None:
        assert validate_targets([AURA], ring, ILVL, DATA)


def test_essence_text_link_matches_poe2db_spelling() -> None:
    from poe2gp.craft_plan import _make_ctx, _norm

    assert _norm("Aura Skills have (15 — 20) % increased Magnitudes") == _norm(
        "Aura Skills have (15-20)% increased Magnitudes"
    )
    ctx = _make_ctx(BASE, ILVL, DATA)
    assert any(o.family_type == "EssenceAuraEffect" and o.side == "suffix" for o in ctx.ess)


def test_magic_item_regal_and_essence() -> None:
    state = _state(_mod(REGEN), rarity="Magic")
    acts = _acts(state, [ALL_DMG, SPIRIT, REGEN])
    regal = next(a for a in acts if a.kind == "regal")
    assert regal.omen == "Omen of Sinistral Coronation"  # only prefixes are missing
    assert regal.currencies[0].name == "Regal Orb"
    # without a price for the Coronation omen the cost is None and the omen is named
    priced = _acts(state, [ALL_DMG, SPIRIT, REGEN], {"Regal Orb": 0.1})
    regal = next(a for a in priced if a.kind == "regal")
    assert regal.cost_div is None and "Omen of Sinistral Coronation" in regal.missing_prices
    assert any("no market price" in n.text for n in regal.notes)
    # a magic->rare essence that grants a target is offered, guaranteed
    ess = next(a for a in acts if a.kind == "essence_magic")
    assert ess.certainty == "certain" and ess.currencies[0].name.endswith("Essence of Command")
    assert acts.index(ess) < acts.index(next(a for a in acts if a.kind == "regal"))
    # min tier is honoured: Command essences cannot reach T1 of the damage mod
    strict = _acts(state, [Target("AlliesInPresenceAllDamage", "prefix", 1), SPIRIT])
    assert "essence_magic" not in _kinds(strict)
    # magic item with the other side open: both sides open -> mirror omen
    mirror = _acts(_state(_mod(ALL_DMG), rarity="Magic"), [ALL_DMG, REGEN])
    assert next(a for a in mirror if a.kind == "regal").omen == "Omen of Dextral Coronation"


def test_normal_item_start() -> None:
    acts = _acts(_state(rarity="Normal"), [SPIRIT, REGEN])
    assert acts[0].kind == "start"
    assert [c.name for c in acts[0].currencies] == ["Orb of Transmutation", "Orb of Augmentation"]
    assert any("Orb of Alteration" in n.text for n in acts[0].notes)
    ess = _acts(_state(rarity="Normal"), [ALL_DMG, REGEN])
    assert ess[0].kind == "start_essence" and "Essence of Command" in ess[0].title


def test_removal_actions_and_l6() -> None:
    # both sides full; a junk suffix blocks the missing suffix target
    state = _state(
        _mod(ALL_DMG),
        _mod(SPIRIT),
        _mod(SPIRIT_MANA, tier=2),
        _mod(REGEN),
        _mod(ATK_SPEED),
        _mod(CRIT),
    )
    acts = _acts(
        state,
        [
            ALL_DMG,
            SPIRIT,
            SPIRIT_MANA,
            REGEN,
            ATK_SPEED,
            Target("AlliesInPresenceIncreasedCastSpeed", "suffix"),
        ],
    )
    annul = next(a for a in acts if a.kind == "annul")
    assert annul.omen == "Omen of Dextral Annulment" and annul.certainty == "random"
    assert "1 of 3 suffixes" in annul.explanation and "2 are targets" in annul.explanation
    chaos = next(a for a in acts if a.kind == "chaos")
    assert chaos.omen == "Omen of Dextral Erasure" and chaos.certainty == "random"
    assert "must be a suffix" in chaos.explanation and "suffix side" in chaos.explanation
    assert "exalt" not in _kinds(acts)  # no room anywhere
    # exactly one removable mod on a side -> the Annulment is certain
    lone = _state(_mod(COLD), _mod(ALL_DMG), _mod(SPIRIT), _mod(REGEN), _mod(ATK_SPEED), _mod(CRIT))
    lone_acts = _acts(lone, [ALL_DMG, SPIRIT, SPIRIT_MANA, REGEN, ATK_SPEED])
    assert "annul" in _kinds(lone_acts)


def test_light_annul_for_desecrated_junk() -> None:
    state = _state(
        _mod(COLD, kind="desecrated"),
        _mod(ALL_DMG),
        _mod(SPIRIT),
        _mod(REGEN),
        _mod(ATK_SPEED),
        _mod(CRIT),
    )
    acts = _acts(state, [ALL_DMG, SPIRIT, SPIRIT_MANA, REGEN, ATK_SPEED])
    light = next(a for a in acts if a.kind == "light_annul")
    assert light.omen == "Omen of Light" and light.certainty == "certain"
    assert light.currencies[0].name == "Orb of Annulment"


def test_wrong_tier_counts_as_junk_and_blocks() -> None:
    state = _state(_mod(ALL_DMG, tier=5), _mod(REGEN), _mod(ATK_SPEED))
    targets = [Target("AlliesInPresenceAllDamage", "prefix", 2), REGEN, ATK_SPEED]
    acts = _acts(state, targets)
    # the T5 copy blocks the family: a removal step is planned, Exalted cannot add the family
    assert "exalt" not in _kinds(acts) and "annul" in _kinds(acts)


def test_done_and_divine() -> None:
    done_state = _state(_mod(ALL_DMG), _mod(REGEN))
    acts = _acts(done_state, [ALL_DMG, REGEN])
    assert _kinds(acts) == ["done"] and acts[0].certainty == "certain"
    rolled = replace(_mod(ALL_DMG), values=((106.0, 105.0, 119.0),))
    acts = _acts(_state(rolled, _mod(REGEN)), [ALL_DMG, REGEN])
    assert _kinds(acts) == ["done", "divine"]
    top_roll = replace(_mod(ALL_DMG), values=((119.0, 105.0, 119.0),))
    assert _kinds(_acts(_state(top_roll, _mod(REGEN)), [ALL_DMG, REGEN])) == ["done"]


def test_costs_and_missing_prices() -> None:
    prices = {"Exalted Orb": 0.02, "Omen of Sinistral Exaltation": 0.3}
    state = _state(_mod(COLD), _mod(REGEN))
    top = _acts(state, [ALL_DMG, REGEN], prices, exalted_per_divine=50.0)[0]
    assert top.cost_div == pytest.approx(0.32)
    assert top.cost_ex == pytest.approx(16.0)
    assert top.omen_price_div == 0.3 and top.missing_prices == ()
    assert top.currencies[0].price_div == 0.02
    no_omen_price = _acts(state, [ALL_DMG, REGEN], {"Exalted Orb": 0.02})[0]
    assert no_omen_price.cost_div is None and no_omen_price.cost_ex is None
    assert no_omen_price.missing_prices == ("Omen of Sinistral Exaltation",)


def test_unknown_tiers_note_and_unresolved_note() -> None:
    state = _state(_mod(COLD, tier=None), _mod(REGEN, tier=None), tiers_known=False)
    state = replace(state, unresolved=2)
    acts = _acts(state, [ALL_DMG, Target("AlliesInPresenceLifeRegeneration", "suffix", 2)])
    assert acts[0].kind != "blocked"
    texts = " ".join(n.text for n in acts[0].notes)
    assert "tiers are unknown" in texts and "2 modifier line" in texts


def test_unique_item_blocked() -> None:
    acts = _acts(_state(rarity="Unique"), [ALL_DMG])
    assert _kinds(acts) == ["blocked"]


def test_from_item_state_adapter() -> None:
    """Duck-typed against the craft_item.ItemState contract (no import needed)."""
    from types import SimpleNamespace as NS

    from poe2gp.craft_plan import from_item_state

    mods = [
        NS(
            mod_id="m1",
            side="prefix",
            family_type=COLD[0],
            groups=("ColdDamage",),
            level=75,
            tier=1,
            kind="normal",
            text="cold",
            values=[(22.0, 21.0, 24.0)],
        ),
        NS(
            mod_id=None,
            side="suffix",
            family_type=REGEN.family_type,
            groups=("LifeRegeneration",),
            level=75,
            tier=None,
            kind="implicit",
            text="x",
            values=[],
        ),
    ]
    item = NS(
        base=BASE,
        ilvl=76,
        rarity="Rare",
        mods=mods,
        corrupted=False,
        tiers_known=False,
        unresolved=["weird line"],
    )
    state = from_item_state(item)
    assert state.rarity == "Rare" and state.unresolved == 1 and not state.tiers_known
    assert state.mods[0].values == ((22.0, 21.0, 24.0),)
    # an implicit never takes a slot and never counts as present
    acts = next_actions(state, [REGEN], {}, DATA)
    assert acts[0].kind != "done"


def test_mod_text_stays_verbatim() -> None:
    top = _acts(_entropy_1(), SCEPTRE_TARGETS)[0]
    assert "Aura Skills have (15-20)% increased Magnitudes" in top.explanation
    exalt = next(
        a for a in _acts(_state(_mod(COLD), _mod(REGEN)), [ALL_DMG, REGEN]) if a.kind == "exalt"
    )
    assert "(90-104)% increased Damage (T1 needs ilvl 82)" in exalt.explanation
    assert "(105-119)" not in exalt.explanation
    crit = Target("AlliesInPresenceCriticalStrikeChance", "suffix")
    a = next(a for a in _acts(_state(_mod(COLD)), [ALL_DMG, crit]) if a.kind == "exalt")
    assert "Critical Hit Chance" in a.explanation


def _synthetic_alloy_target():
    from poe2gp.craft_plan import _make_ctx

    ctx = _make_ctx(BASE, ILVL, DATA)
    opt = next(
        o
        for o in ctx.ess
        if o.family_type.startswith("essence:")
        and o.effect.currency.endswith("Alloy")
        and o.effect.applies_to == "rare"
    )
    return opt, Target(opt.family_type, opt.side)


def test_unlinked_alloy_effect_is_targetable() -> None:
    opt, tgt = _synthetic_alloy_target()
    assert validate_targets([tgt], BASE, ILVL, DATA) == []
    other_side = "suffix" if tgt.side == "prefix" else "prefix"
    assert validate_targets([Target(tgt.family_type, other_side)], BASE, ILVL, DATA)
    ring = DATA.base_by_name("Gold Ring")
    if ring is not None and not any(
        e.text == opt.effect.text for e in DATA.essences_for(ring.item_class)
    ):
        assert validate_targets([tgt], ring, ILVL, DATA)
    # nothing but the alloy can add it: junk on both sides, room left
    junk = [_mod(COLD) if tgt.side == "prefix" else _mod(CRIT), _mod(FIRE), _mod(MANA)]
    junk = [m for m in junk if m.side == tgt.side][:1]
    state = _state(*junk, _mod(CRIT) if tgt.side == "prefix" else _mod(COLD))
    acts = _acts(state, [tgt])
    assert {"exalt", "desecrate", "chaos"}.isdisjoint(_kinds(acts))
    ess = next(a for a in acts if a.kind == "essence")
    assert ess.currencies[0].name == opt.effect.currency
    assert opt.effect.text in ess.explanation  # verbatim
    # satisfied by a crafted mod whose item text carries a rolled value before the range
    rolled = re.sub(
        r"\((\d+)\s*[\u2014-]\s*(\d+)\)", lambda m: f"{m[1]}({m[1]}-{m[2]})", opt.effect.text
    )
    crafted = PlanMod(None, tgt.side, "Whatever", (), 60, "crafted", 1, rolled)
    assert _kinds(
        _acts(_state(crafted, _mod(CRIT) if tgt.side == "prefix" else _mod(COLD)), [tgt])
    ) == ["done"]


def _fixture_state(name: str) -> PlanState:
    from pathlib import Path

    from poe2gp.craft_item import parse_item, resolve
    from poe2gp.craft_plan import from_item_state

    fx = Path(__file__).parent / "fixtures" / "craft" / "items" / name
    parsed = parse_item(fx.read_text(encoding="utf-8"))
    assert not isinstance(parsed, str), parsed
    item = resolve(parsed, DATA)
    assert not isinstance(item, str), item
    return from_item_state(item)


def test_missing_labels_use_tier_available_at_ilvl() -> None:
    acts = _acts(_fixture_state("entropy_3_exalt.txt"), SCEPTRE_TARGETS)
    for a in acts:
        if a.kind in {"exalt", "desecrate"}:
            assert "(90-104)% increased Damage (T1 needs ilvl 82)" in a.explanation
            assert "(105-119)" not in a.explanation
            assert "(56-60)% increased Spirit (T1 needs ilvl 82)" in a.explanation
    # a mod on the item is shown with its own tier's range, not T1's
    full = _acts(_fixture_state("entropy_4_final.txt"), SCEPTRE_TARGETS)
    annul = next(a for a in full if a.kind == "annul")
    assert "(55-64)% increased Damage (prefix T5)" in annul.removal_target


def test_stop_when_item_full_and_every_step_risks_a_target() -> None:
    acts = _acts(_fixture_state("entropy_4_final.txt"), SCEPTRE_TARGETS)
    assert _kinds(acts)[-1] == "stop" and {"annul", "chaos"} <= set(_kinds(acts))
    stop = acts[-1]
    assert stop.certainty == "certain" and not stop.currencies and stop.omen is None
    assert "Item is full. Every remaining step can remove a target" in stop.explanation
    assert "removes 1 of 3 prefixes; 2 are targets" in stop.explanation
    assert "Stopping here is a valid choice" in stop.explanation
    # a safe (certain) step or an open slot means no "stop"
    assert "stop" not in _kinds(_acts(_fixture_state("entropy_3_exalt.txt"), SCEPTRE_TARGETS))
    assert "stop" not in _kinds(_acts(_entropy_1(), SCEPTRE_TARGETS))


def test_public_essence_targets_and_target_label() -> None:
    from poe2gp.craft_plan import EssenceTarget, essence_targets, target_label

    ets = essence_targets(BASE, DATA)
    aura = next(e for e in ets if e.family_type == "EssenceAuraEffect")
    assert isinstance(aura, EssenceTarget) and aura.side == "suffix"
    assert aura.currencies == ("Perfect Essence of Command",) and aura.applies_to == "rare"
    assert aura.text == "Aura Skills have (15-20)% increased Magnitudes"
    # essence-only means: not a family the normal pool can roll
    pool = {(f.side, f.type) for f in DATA.pool(BASE, ILVL, source="desecration")}
    assert all((e.side, e.family_type) not in pool for e in ets)
    # unlinked alloy effects are listed under their synthetic id, text verbatim
    synth = [e for e in ets if e.family_type.startswith("essence:")]
    assert synth and all(
        c.endswith(("Alloy", "Essence")) or "Essence" in c for e in synth for c in e.currencies
    )
    assert validate_targets([Target(synth[0].family_type, synth[0].side)], BASE, ILVL, DATA) == []
    # ilvl-aware labels
    assert target_label(ALL_DMG, BASE, 76, DATA) == (
        "Allies in your Presence deal (90-104)% increased Damage (T1 needs ilvl 82)"
    )
    assert target_label(ALL_DMG, BASE, 82, DATA) == (
        "Allies in your Presence deal (105-119)% increased Damage"
    )
    assert target_label(AURA, BASE, 76, DATA) == aura.text


# --------------------------------------------------------------------------- review fixes


def test_unresolved_lines_never_certain() -> None:
    state = replace(_entropy_1(), unresolved=1)
    top = _essence(_acts(state, SCEPTRE_TARGETS))
    assert top is not None and top.certainty == "random"
    assert "1 line(s) on the item could not be read; the removal may hit them" in top.omen_reason
    # annulment: one removable junk mod would be certain, unresolved lines make it random
    lone = _state(_mod(COLD), _mod(ALL_DMG), _mod(SPIRIT), _mod(REGEN), _mod(ATK_SPEED), _mod(CRIT))
    targets = [ALL_DMG, SPIRIT, SPIRIT_MANA, REGEN, ATK_SPEED]
    assert next(a for a in _acts(lone, targets) if a.kind == "annul").certainty == "random"
    unread = replace(lone, unresolved=2)
    annul = next(a for a in _acts(unread, targets) if a.kind == "annul")
    assert (
        annul.certainty == "random"
        and "2 line(s) on the item could not be read" in annul.omen_reason
    )
    # Light + Annulment likewise
    des = _state(
        _mod(COLD, kind="desecrated"),
        _mod(ALL_DMG),
        _mod(SPIRIT),
        _mod(REGEN),
        _mod(ATK_SPEED),
        _mod(CRIT),
    )
    assert next(a for a in _acts(des, targets) if a.kind == "light_annul").certainty == "certain"
    light = next(a for a in _acts(replace(des, unresolved=1), targets) if a.kind == "light_annul")
    assert light.certainty == "random" and "could not be read" in light.omen_reason


def _whittle_state(**kw) -> PlanState:
    junk_low = _mod(COLD, level=10)
    return replace(
        _full_prefix_state(junk_low, (_mod(ALL_DMG, level=82), _mod(SPIRIT, level=82))), **kw
    )


def test_whittling_skipped_when_unreadable_or_tiers_unknown() -> None:
    targets = [ALL_DMG, SPIRIT, SPIRIT_MANA, REGEN, ATK_SPEED]
    assert "whittle" in _kinds(_acts(_whittle_state(), targets))
    acts = _acts(_whittle_state(unresolved=1), targets)
    assert "whittle" not in _kinds(acts) and "annul" in _kinds(acts)
    annul = next(a for a in acts if a.kind == "annul")
    assert any("Whittling skipped" in n.text and "lowest-level" in n.text for n in annul.notes)
    acts = _acts(_whittle_state(tiers_known=False), targets)
    assert "whittle" not in _kinds(acts)
    annul = next(a for a in acts if a.kind == "annul")
    assert any("Whittling skipped: it needs tiers" in n.text for n in annul.notes)


def test_light_annul_with_desecrated_target() -> None:
    state = _state(
        _mod(COLD, kind="desecrated", level=75),
        _mod(ALL_DMG, kind="desecrated", level=10),
        _mod(SPIRIT, level=82),
        _mod(REGEN, level=90),
        _mod(ATK_SPEED, level=90),
        _mod(CRIT, level=90),
    )
    targets = [ALL_DMG, SPIRIT, SPIRIT_MANA, REGEN, ATK_SPEED]
    acts = _acts(state, targets)
    light = next(a for a in acts if a.kind == "light_annul")
    assert light.certainty == "random"
    assert "stay safe" not in light.omen_reason
    assert "1 of 2 desecrated modifiers is a target" in light.omen_reason
    assert light.target_risk == "removes 1 of 2 desecrated modifiers; 1 is a target"
    # every step can hit a target and nothing is open: the "stop" action closes the list
    assert all(a.target_risk for a in acts if a.kind != "stop")
    assert _kinds(acts)[-1] == "stop"


def test_route_costs_include_omens() -> None:
    steps = route(BASE, ILVL, SCEPTRE_TARGETS, {"Perfect Essence of Command": 1.0}, DATA)
    ess = next(a for a in steps if a.kind == "route_essence")
    assert ess.omen == "Omen of Dextral Crystallisation"
    assert ess.cost_div is None and ess.missing_prices == ("Omen of Dextral Crystallisation",)
    assert "removes a random modifier" in ess.explanation
    priced = route(
        BASE,
        ILVL,
        SCEPTRE_TARGETS,
        {
            "Perfect Essence of Command": 1.0,
            "Omen of Dextral Crystallisation": 0.25,
            "Orb of Annulment": 0.1,
            "Omen of Sinistral Annulment": 0.2,
        },
        DATA,
        exalted_per_divine=100.0,
    )
    ess = next(a for a in priced if a.kind == "route_essence")
    assert ess.cost_div == pytest.approx(1.25) and ess.cost_ex == pytest.approx(125.0)
    annul = next(a for a in priced if a.kind == "route_fix_annul")
    assert annul.omen == "Omen of Sinistral Annulment"
    assert annul.cost_div == pytest.approx(0.3) and annul.missing_prices == ()
    # an essence that removes nothing must not claim to
    fake = replace(
        next(e for e in DATA.essences if e.currency == "Perfect Essence of Command"),
        currency="Fake Essence",
        removes_random=False,
    )
    data = replace(DATA, essences=(fake,))
    steps = route(BASE, ILVL, [AURA], {}, data)
    ess = next(a for a in steps if a.kind == "route_essence")
    assert ess.omen is None and "removes nothing" in ess.explanation
    assert "removes a random" not in ess.explanation


def test_pool_count_uses_reachability_rule() -> None:
    from poe2gp.craft_plan import _make_ctx, _pool_count, _view

    # at ilvl 60 the best available AllDamage tier is above min_tier 1: not counted as a target
    strict = Target("AlliesInPresenceAllDamage", "prefix", 1)
    ctx = _make_ctx(BASE, 60, DATA)
    state = PlanState(BASE, 60, "Rare", ())
    assert _pool_count(_view(state, [strict], ctx), ["prefix"], "normal").startswith("0 of ")
    loose = Target("AlliesInPresenceAllDamage", "prefix")
    assert _pool_count(_view(state, [loose], ctx), ["prefix"], "normal").startswith("1 of ")


def test_synthetic_state_mod_through_adapter() -> None:
    from types import SimpleNamespace as NS

    from poe2gp.craft_plan import from_item_state

    opt, tgt = _synthetic_alloy_target()
    for mod_id in (None, ""):
        crafted = NS(
            mod_id=mod_id,
            side=tgt.side,
            family_type=tgt.family_type,
            groups=(),
            level=opt.effect.req_level,
            tier=None,
            kind="crafted",
            text="unparsed",
            values=(),
        )
        item = NS(
            base=BASE,
            ilvl=76,
            rarity="Rare",
            mods=[crafted],
            corrupted=False,
            tiers_known=True,
            unresolved=(),
        )
        state = from_item_state(item)
        assert _kinds(next_actions(state, [tgt], {}, DATA)) == ["done"]


def test_whittling_skipped_for_unknown_level_alloy_mod() -> None:
    from types import SimpleNamespace as NS

    from poe2gp.craft_plan import from_item_state

    targets = [ALL_DMG, SPIRIT, SPIRIT_MANA, REGEN, ATK_SPEED]
    opt, _tgt = _synthetic_alloy_target()
    alloy = NS(
        mod_id=None,
        side="suffix",
        family_type=opt.family_type,
        groups=(),
        level=None,
        tier=None,
        kind="crafted",
        text=opt.effect.text,
        values=(),
    )

    def mods(*pm: PlanMod) -> list:
        return [
            NS(
                mod_id=None,
                side=m.side,
                family_type=m.family_type,
                groups=m.groups,
                level=m.level,
                tier=m.tier,
                kind=m.kind,
                text=m.text,
                values=(),
            )
            for m in pm
        ]

    # full prefixes with a junk mod blocking SPIRIT_MANA; the alloy mod is not a target
    base_mods = mods(
        _mod(COLD, level=40),
        _mod(ALL_DMG, level=82),
        _mod(SPIRIT, level=82),
        _mod(REGEN, level=70),
        _mod(ATK_SPEED, level=70),
    ) + [alloy]
    item = NS(
        base=BASE,
        ilvl=76,
        rarity="Rare",
        mods=base_mods,
        corrupted=False,
        tiers_known=True,
        unresolved=(),
    )
    state = from_item_state(item)
    assert next(m for m in state.mods if m.kind == "crafted").level is None
    known = from_item_state(
        NS(**{**item.__dict__, "mods": [*base_mods[:-1], NS(**{**alloy.__dict__, "level": 60})]})
    )
    assert "whittle" in _kinds(_acts(known, targets))  # same item with a known level
    acts = _acts(state, targets)
    assert "whittle" not in _kinds(acts)
    assert any("level is unknown" in n.text for a in acts if a.kind == "annul" for n in a.notes)
    # the note belongs to removal steps only
    assert not any(
        "Whittling skipped" in n.text
        for a in acts
        if a.kind != "annul" and a.kind not in {"chaos", "light_annul"}
        for n in a.notes
    )
    # with no junk blocking a full side, nothing mentions Whittling at all
    entropy3 = replace(_fixture_state("entropy_3_exalt.txt"), unresolved=0)
    notes = [n.text for a in _acts(entropy3, SCEPTRE_TARGETS) for n in a.notes]
    assert not any("Whittling" in n for n in notes)


def test_whittling_unknown_level_with_group_blocker_does_not_crash() -> None:
    """Review R2 round 3: an unknown level on a side with room must not raise."""
    state = _state(_mod(ALL_DMG, tier=5), replace(_mod(CRIT), level=None))
    acts = _acts(state, [Target("AlliesInPresenceAllDamage", "prefix", 2), REGEN])
    assert all(a.kind != "whittle" for a in acts)


# --------------------------------------------------------------------------- K-6 rewire


def test_omen_tables_are_gone() -> None:
    """Omen/currency effects come from craft_rules (K-2): no hard-coded omen names or
    side-word table left in the planner source."""
    from pathlib import Path

    import poe2gp.craft_plan as module

    src = Path(module.__file__).read_text(encoding="utf-8")
    assert "_SIDE_OMEN" not in src and "_omen_name" not in src
    assert "Omen of " not in src
    assert "Sinistral" not in src and "Dextral" not in src


def test_action_omen_text_is_the_game_text() -> None:
    from poe2gp.craft_rules import RULE_BY_NAME, normalize_text

    states = [
        _state(_mod(COLD), _mod(REGEN)),  # both sides open -> Sinistral Exaltation
        _entropy_1(),  # Perfect Essence + Crystallisation
        _state(_mod(REGEN), _mod(ATK_SPEED)),  # Necromancy
    ]
    seen = set()
    for st in states:
        for a in _acts(st, SCEPTRE_TARGETS):
            if not a.omen:
                continue
            seen.add(a.omen)
            data_text = normalize_text(DATA.currencies[a.omen])
            assert a.omen_text == data_text, a.omen
            assert normalize_text(RULE_BY_NAME[a.omen].game_text) == data_text, a.omen
    assert {"Omen of Sinistral Exaltation", "Omen of Sinistral Crystallisation"} <= seen


def test_changed_game_text_marks_the_step_unverified() -> None:
    changed = replace(
        DATA,
        currencies={**DATA.currencies, "Omen of Sinistral Exaltation": "Does something else"},
    )
    state = _state(_mod(COLD), _mod(REGEN))
    top = next_actions(state, [ALL_DMG, REGEN], {}, changed)[0]
    assert top.omen == "Omen of Sinistral Exaltation"
    assert "UNVERIFIED" in top.labels
    ok = next_actions(state, [ALL_DMG, REGEN], {}, DATA)[0]
    assert "UNVERIFIED" not in ok.labels and ok.labels == ("GAME",)


def test_sceptre_with_only_prefixes_open_uses_prefix_only_effects() -> None:
    """2026-12-12 regression: 3 suffixes (two T2 + the crafted essence suffix) and one T7
    prefix, 2 open prefixes. Every suggested add must land a prefix, and an omen, if any,
    is a Sinistral one whose text is the game text."""
    from poe2gp import craft_sim
    from poe2gp.craft_effects import effective_rule
    from poe2gp.craft_plan import _make_ctx, sim_inputs
    from poe2gp.craft_rules import RULE_BY_NAME, normalize_text

    state = _fixture_state("entropy_3_exalt.txt")
    assert [m.side for m in state.mods].count("suffix") == 3
    acts = next_actions(state, SCEPTRE_TARGETS, {}, DATA)
    adds = [a for a in acts if a.kind in {"exalt", "desecrate"}]
    assert adds
    ctx = _make_ctx(BASE, ILVL, DATA)
    sim, _goal = sim_inputs(ctx, state, SCEPTRE_TARGETS)
    for a in adds:
        assert a.omen is None or "Sinistral" in a.omen, a.omen
        assert "suffixes full" in a.omen_reason
        if a.omen:
            assert a.omen_text == normalize_text(DATA.currencies[a.omen])
    # the simulator agrees: with the suffix side full an Exalted Orb can only add a prefix
    outs = craft_sim.outcomes(sim, RULE_BY_NAME["Exalted Orb"], DATA)
    assert outs and all(
        st.mods[-1].side == "prefix" and len(st.mods) == len(sim.mods) + 1 for _, st in outs
    )
    # no removal is suggested: the junk prefix blocks nothing while prefix room is left
    assert not {"annul", "chaos", "whittle"} & {a.kind for a in acts}
    # the same item with the Sinistral omen from the registry gives the identical pool
    omen = craft_sim.outcomes(
        sim,
        effective_rule(
            RULE_BY_NAME["Exalted Orb"], (RULE_BY_NAME["Omen of Sinistral Exaltation"],)
        ),
        DATA,
    )
    assert len(omen) == len(outs)


def test_desecration_rule_label_is_unverified() -> None:
    des = next(
        a for a in _acts(_state(_mod(REGEN), _mod(ATK_SPEED)), [ALL_DMG]) if a.kind == "desecrate"
    )
    assert des.labels[0] == "UNVERIFIED"  # the 3-option reveal is a code assumption
