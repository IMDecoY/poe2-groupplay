"""K-2 rules registry tests: the table against the bundled data, ``combine``
merging omens, labels/kinds per spec §4.1, and the Rule↔simulator contract
(the simulator only needs ``.kind``/``.params``, which a Rule provides)."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest

from poe2gp.craft_data import FORGEMARK_MATERIALS, Base, CraftData, Mod, load_craft_data
from poe2gp.craft_effects import find_omen, rule_for_currency, rule_label
from poe2gp.craft_rules import (
    BONE_RULES,
    CHANGED,
    CONFIRMED,
    CONFLICT,
    FORGEMARK_RULES,
    GAME,
    LIKELY,
    MISSING,
    RULE_BY_NAME,
    RULES,
    UNVERIFIED,
    _is_crafting,
    check_rules,
    combine,
)
from poe2gp.craft_sim import ItemState, PlacedMod, outcomes, p_success

# --------------------------------------------------------------------------- helpers


def _mod(mid: str, side: str, mtype: str, level: int) -> Mod:
    return Mod(
        id=mid,
        name=mid,
        side=side,
        type=mtype,
        groups=(mtype,),
        level=level,
        text=f"+{level} {mtype}",
        tags=(),
        domain="item",
    )


def _data(mods: list[Mod]) -> CraftData:
    """Tiny synthetic CraftData copied from tests/test_craft_sim.py."""
    base = Base(id="Ring", name="Ring", item_class="Ring", tags=("ring",), drop_level=0)
    return CraftData(
        base_index={"Ring": base},
        mods={m.id: m for m in mods},
        spawns={m.id: (("ring", 1),) for m in mods},
    )


def _pm(m: Mod, *, fractured: bool = False, desecrated: bool = False) -> PlacedMod:
    return PlacedMod(
        m.id, m.side, m.level, tuple(m.groups), fractured=fractured, desecrated=desecrated
    )


def _state(data: CraftData, mods: list[PlacedMod] | None = None, *, ilvl: int = 70) -> ItemState:
    base = data.base_index["Ring"]
    return ItemState(
        base_id="Ring",
        base_tags=base.tags,
        item_class=base.item_class,
        ilvl=ilvl,
        rarity="rare",
        mods=tuple(mods or []),
    )


# --------------------------------------------------------------------------- check_rules


def test_every_rule_matches_bundled_data() -> None:
    """No rule may be 'game text changed' or 'missing from data': the seed is the
    authority and the registry was written against it."""
    statuses = check_rules(load_craft_data())
    bad = [s for s in statuses if s.status in (CHANGED, MISSING)]
    assert bad == [], f"rules drifted from data: {bad}"


def test_changed_description_marks_rule_changed() -> None:
    """A data object whose description differs from the rule's game_text flags
    that rule CHANGED (and only that rule)."""
    data = CraftData(currencies={"Exalted Orb": "Adds something entirely new"})
    status = next(s for s in check_rules(data) if s.name == "Exalted Orb")
    assert status.status == CHANGED


# --------------------------------------------------------------------------- combine


@pytest.mark.parametrize(
    ("currency", "omen", "kind", "param", "value"),
    [
        ("Exalted Orb", "Omen of Sinistral Exaltation", "add", "side", "prefix"),
        ("Chaos Orb", "Omen of Whittling", "remove_add", "lowest_level", True),
        ("Orb of Annulment", "Omen of Light", "remove", "only_desecrated", True),
        ("Exalted Orb", "Omen of Greater Exaltation", "add", "count", 2),
        ("Orb of Annulment", "Omen of Greater Annulment", "remove", "count", 2),
        ("Regal Orb", "Omen of Sinistral Coronation", "upgrade", "side", "prefix"),
    ],
)
def test_combine_merges_omen_params(
    currency: str, omen: str, kind: str, param: str, value: object
) -> None:
    """combine returns the currency rule with the omen's param merged in, kind
    unchanged."""
    eff = combine(RULE_BY_NAME[currency], RULE_BY_NAME[omen])
    assert eff.kind == kind
    assert eff.params[param] == value


def test_combine_wrong_omen_raises() -> None:
    """An omen whose ``modifies`` misses the currency is an error, not a no-op."""
    with pytest.raises(ValueError, match="modifies"):
        combine(RULE_BY_NAME["Exalted Orb"], RULE_BY_NAME["Omen of Whittling"])


# --------------------------------------------------------------------------- labels & kinds


def test_spot_labels_and_params() -> None:
    """The documented confidence facts: Fracturing is CONFIRMED, Greater Exalted's
    min level 35 is LIKELY, bones' 3-option reveal is an UNVERIFIED caveat,
    forgemarks reforge with same-side fractured results."""
    assert RULE_BY_NAME["Fracturing Orb"].label == CONFIRMED
    greater = RULE_BY_NAME["Greater Exalted Orb"]
    assert greater.label == LIKELY and greater.params["min_level"] == 35
    for rule in BONE_RULES:
        assert rule.params["options"] == 3
        assert rule.label == UNVERIFIED, rule.name  # every bone assumes the 3-option reveal
        assert "UNVERIFIED" in rule.source  # the reveal choice is a code assumption
    for rule in FORGEMARK_RULES:
        assert rule.kind == "reforge" and rule.params["same_side"] is True


def test_every_rule_label_and_kind_is_valid() -> None:
    """Labels are one of the five; kinds are exactly the spec §4.1 set."""
    labels = {GAME, CONFIRMED, LIKELY, UNVERIFIED, CONFLICT}
    kinds = {
        "upgrade",
        "add",
        "remove",
        "remove_add",
        "essence",
        "desecrate",
        "fracture",
        "reforge",
        "upgrade_tier",
        "reroll_values",
        "not_modelled",
    }
    for rule in RULES:
        assert rule.label in labels, rule.name
        assert rule.kind in kinds, rule.name


# --------------------------------------------------------------------------- simulator contract


def test_real_rules_fit_the_simulator_protocol() -> None:
    """Three representative rules (add / remove / reforge) run through
    craft_sim.outcomes on a tiny synthetic item: a Rule satisfies the RuleLike
    protocol via its .kind/.params attributes."""
    # 4 mods in the pool, 2 placed: adds/reforges need unplaced candidates.
    mods = [
        _mod(f"M{i}", side, f"T{i}", 60)
        for i, side in enumerate(("prefix", "suffix", "prefix", "suffix"))
    ]
    data = _data(mods)
    state = _state(data, [_pm(m) for m in mods[:2]])

    added = outcomes(state, RULE_BY_NAME["Exalted Orb"], data)
    assert added and all(len(s.mods) == 3 for _, s in added)

    removed = outcomes(state, RULE_BY_NAME["Orb of Annulment"], data)
    assert removed and all(len(s.mods) == 1 for _, s in removed)

    reforged = outcomes(state, RULE_BY_NAME["Crimson Iron"], data)
    assert reforged
    for _, s in reforged:
        assert len(s.mods) == 2
        assert all(pm.fractured for pm in s.mods)  # reforge result is fractured


# --------------------------------------------------------------------------- review fixes


def test_desecrate_default_reroll_options_is_zero() -> None:
    """Item 8: only Omen of Abyssal Echoes rerolls; every other desecrate rule 0."""
    for rule in RULES:
        if rule.kind == "desecrate" and rule.name != "Omen of Abyssal Echoes":
            # omens carry partial params; an absent reroll_options means 0
            assert rule.params.get("reroll_options", 0) == 0, rule.name
    assert RULE_BY_NAME["Omen of Abyssal Echoes"].params["reroll_options"] == 1


def test_crystallisation_omens_modify_breach_essence() -> None:
    """Item 9: game text covers Alloy, Perfect AND Corrupted Essence — the corrupted
    essences include "Essence of the Breach", so combine must accept it."""
    for omen_name in ("Omen of Sinistral Crystallisation", "Omen of Dextral Crystallisation"):
        omen = RULE_BY_NAME[omen_name]
        assert "Essence of the Breach" in omen.modifies
        assert "Alloy" in omen.modifies
        assert "Perfect or Corrupted Essence" in omen.modifies
        combined = combine(RULE_BY_NAME["Essence of the Breach"], omen)  # must not raise
        assert combined.params["remove_side"] == omen.params["remove_side"]


# --------------------------------------------------------------------------- final review


def test_rule_label_is_unverified_for_a_changed_description() -> None:
    """K-2: a description that differs from the rule's game_text flips it to UNVERIFIED
    (also inside a combined rule), an unchanged one keeps the rule's own label."""
    changed = CraftData(currencies={"Exalted Orb": "Adds something entirely new"})
    exalt = RULE_BY_NAME["Exalted Orb"]
    assert exalt.label == GAME and rule_label(changed, exalt) == UNVERIFIED
    combined = combine(exalt, RULE_BY_NAME["Omen of Sinistral Exaltation"])
    assert rule_label(changed, combined) == UNVERIFIED
    same = CraftData(currencies={"Exalted Orb": exalt.game_text})
    assert rule_label(same, exalt) == GAME


def test_every_bone_rule_is_unverified_and_keeps_its_tier_fact() -> None:
    for rule in BONE_RULES:
        assert rule.label == UNVERIFIED, rule.name
    gnawed = RULE_BY_NAME["Gnawed Jawbone"]
    assert gnawed.params["max_ilvl"] == 64 and "item level at 64" in gnawed.source
    assert RULE_BY_NAME["Ancient Rib"].params["min_level"] == 40
    # the omens on a bone carry the bone's label
    assert combine(gnawed, RULE_BY_NAME["Omen of Dextral Necromancy"]).label == UNVERIFIED


def test_weapon_or_jewellery_omens_do_not_touch_armour_or_jewel_bones() -> None:
    """R1: the game text says "Weapon or Jewellery Desecration"."""
    for name in ("Omen of the Sovereign", "Omen of the Liege", "Omen of the Blackblooded"):
        omen = RULE_BY_NAME[name]
        assert set(omen.modifies) == {
            r.name for r in BONE_RULES if r.name.endswith(("Jawbone", "Collarbone"))
        }
        assert "Weapon or Jewellery" in omen.game_text
        with pytest.raises(ValueError, match="modifies"):
            combine(RULE_BY_NAME["Ancient Rib"], omen)  # Rib = armour
        with pytest.raises(ValueError, match="modifies"):
            combine(RULE_BY_NAME["Preserved Cranium"], omen)  # a Jewel is not jewellery
        ok = combine(RULE_BY_NAME["Ancient Collarbone"], omen)
        assert ok.params["guaranteed_pool"] == omen.params["guaranteed_pool"]
        combine(RULE_BY_NAME["Gnawed Jawbone"], omen)
    # Necromancy / Echoes name any desecration
    combine(RULE_BY_NAME["Ancient Rib"], RULE_BY_NAME["Omen of Sinistral Necromancy"])


def test_combine_rejects_conflicting_unmodelled_and_mismatched_omens() -> None:
    """R5."""
    alchemy = RULE_BY_NAME["Orb of Alchemy"]
    with pytest.raises(ValueError, match="side"):  # Sinistral + Dextral
        combine(
            alchemy,
            RULE_BY_NAME["Omen of Sinistral Alchemy"],
            RULE_BY_NAME["Omen of Dextral Alchemy"],
        )
    combine(  # the same omen twice is not a conflict
        alchemy,
        RULE_BY_NAME["Omen of Sinistral Alchemy"],
        RULE_BY_NAME["Omen of Sinistral Alchemy"],
    )
    for omen, currency in (
        ("Omen of Putrefaction", "Gnawed Jawbone"),
        ("Omen of Sanctification", "Divine Orb"),
        ("Omen of Recombination", "Divine Orb"),
    ):
        with pytest.raises(ValueError, match="not modelled"):
            combine(RULE_BY_NAME[currency], RULE_BY_NAME[omen])
    # kind mismatch: an add omen on a remove_add currency, even when `modifies` lists it
    sneaky = replace(RULE_BY_NAME["Omen of Sinistral Exaltation"], modifies=("Chaos Orb",))
    with pytest.raises(ValueError, match="omen"):
        combine(RULE_BY_NAME["Chaos Orb"], sneaky)
    # empty `modifies` is still checked against kind and applies_to
    loose = replace(RULE_BY_NAME["Omen of Sinistral Exaltation"], modifies=())
    combine(RULE_BY_NAME["Exalted Orb"], loose)
    with pytest.raises(ValueError, match="omen"):
        combine(RULE_BY_NAME["Chaos Orb"], loose)
    with pytest.raises(ValueError, match="applies to"):
        combine(RULE_BY_NAME["Orb of Augmentation"], replace(loose, applies_to=("rare",)))


def test_omens_on_greater_and_perfect_orbs_are_likely() -> None:
    """R6: the text names the base orb; Greater/Perfect variants are assumed (LIKELY)."""
    for omen_name, base in (
        ("Omen of Whittling", "Chaos Orb"),
        ("Omen of Sinistral Erasure", "Chaos Orb"),
        ("Omen of Dextral Exaltation", "Exalted Orb"),
        ("Omen of Greater Exaltation", "Exalted Orb"),
        ("Omen of Sinistral Coronation", "Regal Orb"),
    ):
        omen = RULE_BY_NAME[omen_name]
        assert omen.label == GAME
        assert combine(RULE_BY_NAME[base], omen).label == GAME  # the text names this orb
        for tier in ("Greater", "Perfect"):
            eff = combine(RULE_BY_NAME[f"{tier} {base}"], omen)
            assert eff.label in (LIKELY, UNVERIFIED), (omen_name, tier)
            assert "assumed" in eff.source
    assert (
        find_omen("Perfect Exalted Orb", side="prefix")
        is RULE_BY_NAME["Omen of Sinistral Exaltation"]
    )


def test_alchemy_works_on_normal_or_magic() -> None:
    """R8: the text says "a Normal or Magic item"."""
    assert set(RULE_BY_NAME["Orb of Alchemy"].params["from"]) == {"normal", "magic"}
    assert RULE_BY_NAME["Orb of Alchemy"].applies_to == ("normal", "magic")


def test_forgemark_labels_and_conflict_note() -> None:
    """R4: the basic Forgemark is LIKELY (same side is LIKELY) and records the CONFLICT."""
    crimson = RULE_BY_NAME["Crimson Iron"]
    assert crimson.label == LIKELY
    assert "CONFLICT" in crimson.source and "64" in crimson.source
    assert RULE_BY_NAME["Sanguine Iron"].label == LIKELY
    for rule in FORGEMARK_RULES:
        assert rule.name in FORGEMARK_MATERIALS


def test_greater_perfect_tier_rules_exist_and_are_honest() -> None:
    """R3: tier rules use the game text of the base orb; the min level is NOT in the text,
    so they are UNVERIFIED."""
    for tier, floor in (("Greater", 35), ("Perfect", 50)):
        for base in ("Orb of Transmutation", "Orb of Augmentation", "Regal Orb"):
            rule = RULE_BY_NAME[f"{tier} {base}"]
            assert rule.params["min_level"] == floor
            assert rule.label == UNVERIFIED and "assumed" in rule.source
            assert rule.game_text == RULE_BY_NAME[base].game_text
    statuses = {s.name: s.status for s in check_rules(load_craft_data())}
    assert statuses["Perfect Regal Orb"] == "ok"


def test_unmodelled_crafting_items_are_listed() -> None:
    """R3/R9: catalysts, fluxes, Orbs of Sacrifice and the Vaal Orb are reported as
    not modelled; the plain Gold currency is no longer in the data."""
    unmodelled = {s.name for s in check_rules(load_craft_data()) if s.status == "not modelled"}
    assert {"Flesh Catalyst", "Refined Esh's Catalyst", "Void Flux", "Vaal Orb"} <= unmodelled
    assert any(n.endswith("Orb of Sacrifice") for n in unmodelled)
    assert "Gold" not in unmodelled and "Thaumaturgic Flux (Level 1)" not in unmodelled


def test_catalysing_is_unverified_and_homogenising_is_likely() -> None:
    """S14: the catalyst bias is ignored by the simulator, so that omen says so."""
    cat = RULE_BY_NAME["Omen of Catalysing Exaltation"]
    assert cat.label == UNVERIFIED and "bias ignored" in cat.source
    for name in ("Omen of Homogenising Exaltation", "Omen of Homogenising Coronation"):
        assert RULE_BY_NAME[name].label == LIKELY


def test_breach_essence_rule_adds_a_fractured_mod_in_the_simulator() -> None:
    """S13 through the real rule."""
    g = _mod("G", "prefix", "G", 60)
    junk = _mod("J", "suffix", "J", 60)
    data = _data([g, junk])
    rule = replace(
        RULE_BY_NAME["Essence of the Breach"],
        params={**RULE_BY_NAME["Essence of the Breach"].params, "guaranteed": "G"},
    )
    out = outcomes(_state(data, [_pm(junk)]), rule, data)
    assert len(out) == 1 and next(m for m in out[0][1].mods if m.mod_id == "G").fractured


def test_real_sinistral_alchemy_and_homogenising_coronation_rules() -> None:
    """S3/S14 through the real combined rules."""
    mods = [
        Mod(f"P{i}", f"P{i}", "prefix", f"P{i}", (f"P{i}",), 60, "x", ("life",), "item")
        for i in range(5)
    ] + [
        Mod(f"S{i}", f"S{i}", "suffix", f"S{i}", (f"S{i}",), 60, "x", ("fire",), "item")
        for i in range(5)
    ]
    data = _data(mods)
    base = data.base_index["Ring"]
    normal = ItemState("Ring", base.tags, base.item_class, 70, "normal")
    sinistral = combine(RULE_BY_NAME["Orb of Alchemy"], RULE_BY_NAME["Omen of Sinistral Alchemy"])
    outs = outcomes(normal, sinistral, data, max_branches=10_000)
    assert outs
    for _, s in outs:
        assert sum(1 for m in s.mods if m.side == "prefix") == 3 and len(s.mods) == 4
    magic = ItemState("Ring", base.tags, base.item_class, 70, "magic", (_pm(mods[0]),))
    regal = combine(RULE_BY_NAME["Regal Orb"], RULE_BY_NAME["Omen of Homogenising Coronation"])
    outs = outcomes(magic, regal, data)
    assert outs and all(s.mods[-1].mod_id.startswith("P") for _, s in outs)  # shares "life"
    target = lambda s: len(s.mods) == 2  # noqa: E731
    assert p_success(magic, regal, target, data) == 1.0


def test_sanguar_and_bloodbound_essences_are_not_upgrades() -> None:
    """1.0.1: "Essence of the Sanguar" removes a random modifier instead of upgrading, and
    "Bloodbound Essence" (no "Essence of " prefix) does the same for martial weapons: the
    "Essence upgrade" family must not catch either, and each has its own remove_add rule."""
    upgrade = RULE_BY_NAME["Essence upgrade"]
    for name in ("Essence of the Sanguar", "Bloodbound Essence"):
        assert not re.match(upgrade.data_pattern or "", name), name
        assert rule_for_currency(name) is not None
        assert rule_for_currency(name) is RULE_BY_NAME[name]
        rule = RULE_BY_NAME[name]
        assert rule.kind == "essence" and rule.label == GAME
        assert rule.params["mode"] == "remove_add" and rule.applies_to == ("rare",)
        assert "fractured" not in rule.params
        assert not upgrade.modifies and rule.modifies == ()  # not in the omens' list


def test_bloodbound_essence_is_a_crafting_item() -> None:
    assert _is_crafting("Bloodbound Essence")
    assert not _is_crafting("Bloodbound Essence X")
