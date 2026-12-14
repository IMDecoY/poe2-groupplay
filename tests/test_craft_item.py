"""T3: item-text parser + resolver against the REAL seed and pasted-game fixtures."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from poe2gp.craft_data import CraftData, load_craft_data
from poe2gp.craft_item import ItemState, ParsedItem, parse_item, resolve

ITEMS = Path(__file__).parent / "fixtures" / "craft" / "items"


@pytest.fixture(scope="module")
def data() -> CraftData:
    d = load_craft_data()
    if d.empty:
        pytest.skip("craft data seed is empty")
    return d


def _read(name: str) -> str:
    return (ITEMS / name).read_text(encoding="utf-8")


def _parsed(name: str) -> ParsedItem:
    p = parse_item(_read(name))
    assert not isinstance(p, str), p
    return p


def _parsed_text(text: str) -> ParsedItem:
    p = parse_item(text)
    assert not isinstance(p, str), p
    return p


def _state(name: str, data: CraftData) -> ItemState:
    s = resolve(_parsed(name), data)
    assert not isinstance(s, str), s
    return s


# --------------------------------------------------------------------------- T3.1


def test_parse_final_sceptre() -> None:
    p = _parsed("entropy_4_final.txt")
    assert p.advanced and p.rarity == "Rare" and p.item_class == "Sceptres"
    assert p.name == "Entropy Crusher" and p.base_name == "Clasped Sceptre"
    assert p.ilvl == 76 and not p.corrupted
    assert len(p.mods) == 6
    by_affix = {m.affix: m for m in p.mods}
    snap = by_affix["Snapping"]
    assert (snap.side, snap.tier, snap.kind, snap.lines) == (
        "prefix",
        7,
        "normal",
        ("Allies in your Presence deal 1 to 20(16-22) added Attack Lightning Damage",),
    )
    advisor = by_affix["Advisor's"]
    assert (advisor.side, advisor.tier, advisor.kind) == ("prefix", 7, "desecrated")
    assert len(advisor.lines) == 2  # hybrid: Spirit % + flat Mana
    essence = by_affix["of the Essence"]
    assert (essence.side, essence.tier, essence.kind) == ("suffix", 1, "crafted")


# --------------------------------------------------------------------------- T3.2


def test_resolve_all_fixtures(data: CraftData) -> None:
    names = sorted(f.name for f in ITEMS.glob("*.txt"))
    assert names, "no item fixtures found"
    for name in names:
        p = _parsed(name)
        s = resolve(p, data)
        assert not isinstance(s, str), (name, s)
        assert s.unresolved == (), name
        assert s.tiers_known is p.advanced, name
        assert all(m.mod_id and m.side and m.family_type and m.groups for m in s.mods), name
        assert s.ilvl == p.ilvl and s.base.name, name


def test_resolve_entropy_final_families(data: CraftData) -> None:
    s = _state("entropy_4_final.txt", data)
    assert s.base.name == "Clasped Sceptre" and s.base.item_class == "Sceptre"
    assert s.ilvl == 76 and s.rarity == "Rare" and s.tiers_known
    fams = {m.family_type: (m.tier, m.kind, m.side) for m in s.mods}
    assert fams["AlliesInPresenceAddedLightningDamage"] == (7, "normal", "prefix")
    assert fams["LocalIncreasedSpiritAndMana"] == (7, "desecrated", "prefix")
    assert fams["AlliesInPresenceAllDamage"] == (5, "normal", "prefix")
    hybrid = next(m for m in s.mods if m.family_type == "LocalIncreasedSpiritAndMana")
    assert len(hybrid.values) == 2 and hybrid.mod_id == "LocalIncreasedSpiritAndMana1"


def test_resolve_magic_blue_sortilege(data: CraftData) -> None:
    s = _state("magic_blue_sortilege_82.txt", data)
    tiers = {m.family_type: m.tier for m in s.mods}
    assert tiers == {"IncreasedMana": 1, "AlliesInPresenceIncreasedCastSpeed": 1}


def test_magic_name_resolves_base(data: CraftData) -> None:
    p = _parsed("magic_frozen_sage_75.txt")
    assert p.rarity == "Magic" and p.advanced
    assert p.name == "Frozen Clasped Sceptre of the Sage" and p.base_name is None
    s = _state("magic_frozen_sage_75.txt", data)
    assert s.base.name == "Clasped Sceptre" and s.base.item_class == "Sceptre"


# --------------------------------------------------------------------------- T3.3


def test_plain_copy(data: CraftData) -> None:
    p = _parsed("grim_blow_plain.txt")
    assert not p.advanced and p.rarity == "Rare" and p.ilvl == 49
    assert len(p.mods) == 6 and all(m.side is None and m.affix is None for m in p.mods)
    kinds = {m.kind for m in p.mods}
    assert kinds == {"normal", "desecrated", "crafted"}  # suffix markers stripped
    s = _state("grim_blow_plain.txt", data)
    assert s.tiers_known is False
    assert len(s.mods) + len(s.unresolved) == 6  # nothing dropped silently
    assert all(m.tier is None for m in s.mods)

    def find(family: str) -> object:
        return next((m for m in s.mods if m.family_type == family), None)

    dmg = find("AlliesInPresenceAllDamage")
    assert dmg is not None and dmg.values == ("Allies in your Presence deal 69% increased Damage",)
    spd = find("AlliesInPresenceIncreasedAttackSpeed")
    assert spd is not None and spd.side == "suffix"
    regen = find("AlliesInPresenceLifeRegeneration")
    assert regen is not None and regen.kind == "desecrated" and regen.side == "suffix"
    aura = find("EssenceAuraEffect")
    assert aura is not None and aura.kind == "crafted" and aura.mod_id == "EssenceAuraEffect1"
    # the Spirit line may legitimately stay ambiguous (hybrid split vs pure mod):
    spirit = find("LocalIncreasedSpiritPercent")
    assert spirit is not None or any("Spirit" in u for u in s.unresolved)


# --------------------------------------------------------------------------- T3.4


def test_garbage_input() -> None:
    assert isinstance(parse_item("random text\nwith lines and nothing else"), str)
    assert parse_item("") == "empty item text"
    long_text = parse_item("Rarity: Normal\n" + "x" * 9000)
    assert isinstance(long_text, str) and "too long" in long_text
    no_rarity = parse_item("Item Class: Sceptres\nEntropy Crusher\nClasped Sceptre")
    assert isinstance(no_rarity, str) and "Rarity" in no_rarity


def test_resolve_errors_are_strings(data: CraftData) -> None:
    p = parse_item("Item Class: Sceptres\nRarity: Normal\nClasped Sceptre")
    assert not isinstance(p, str) and p.ilvl is None
    err = resolve(p, data)
    assert isinstance(err, str) and "Item Level" in err
    p2 = ParsedItem(
        item_class=None,
        rarity="Rare",
        name="Ghost",
        base_name="Nope Base",
        ilvl=50,
        mods=(),
        corrupted=False,
        advanced=True,
    )
    assert isinstance(resolve(p2, data), str) and "unknown base" in resolve(p2, data)


# --------------------------------------------------------------------------- review batch


def test_plain_with_itemclass_stays_plain(data: CraftData) -> None:
    """A Ctrl+C copy that starts with "Item Class:" is still plain: all 6 mods parse
    (none dropped) and it resolves exactly like the plain copy."""
    p = _parsed("grim_blow_plain_itemclass.txt")
    assert p.item_class == "Sceptres" and not p.advanced and len(p.mods) == 6
    s = _state("grim_blow_plain_itemclass.txt", data)
    assert s.tiers_known is False
    plain = _state("grim_blow_plain.txt", data)
    assert s.unresolved == plain.unresolved  # nothing unresolved beyond plain matching


def test_advanced_headerless_values_go_to_unresolved(data: CraftData) -> None:
    text = (
        "Item Class: Sceptres\nRarity: Rare\nEntropy Crusher\nClasped Sceptre\n"
        "--------\nItem Level: 76\n--------\n"
        '{ Prefix Modifier "Snapping" (Tier: 7) — Damage }\n'
        "Allies in your Presence deal 1 to 20(16-22) added Attack Lightning Damage\n"
        "--------\nSome stray value line\n"
    )
    p = parse_item(text)
    assert not isinstance(p, str) and p.advanced
    orphan = next(m for m in p.mods if m.orphan)
    assert orphan.lines == ("Some stray value line",)
    s = resolve(p, data)
    assert not isinstance(s, str)
    assert len(s.mods) == 1 and s.unresolved == ("Some stray value line",)


def test_advisor_hybrid_reminder_line_is_ignored(data: CraftData) -> None:
    text = _read("entropy_4_final.txt").replace(
        '{ Desecrated Prefix Modifier "Advisor\'s" (Tier: 7) }\n',
        '{ Desecrated Prefix Modifier "Advisor\'s" (Tier: 7) }\n'
        "(Spirit is used to reserve skills)\n",
    )
    assert "(Spirit is used to reserve skills)" in text
    s = resolve(_parsed_text(text), data)
    assert not isinstance(s, str) and s.unresolved == ()
    hybrid = next(m for m in s.mods if m.family_type == "LocalIncreasedSpiritAndMana")
    assert len(hybrid.values) == 2  # the reminder was ignored; both values matched


def test_hybrid_values_outside_every_tier_goes_unresolved(data: CraftData) -> None:
    # the data has a single LocalIncreasedSpiritAndMana tier (T1): header Tier 1 + a
    # value outside its range — the old tier-only score 2 would have accepted it
    text = (
        _read("entropy_4_final.txt")
        .replace(
            '{ Desecrated Prefix Modifier "Advisor\'s" (Tier: 7) }',
            '{ Desecrated Prefix Modifier "Advisor\'s" (Tier: 1) }',
        )
        .replace("+20(17-20) to maximum Mana", "+25(17-20) to maximum Mana")
    )
    s = resolve(_parsed_text(text), data)
    assert not isinstance(s, str)
    # the tier alone no longer carries a hybrid whose values match nothing
    assert s.unresolved == ("14(10-14)% increased Spirit\n+25(17-20) to maximum Mana",)
    assert all(m.family_type != "LocalIncreasedSpiritAndMana" for m in s.mods)


def test_header_only_single_candidate_resolves(data: CraftData) -> None:
    """A header-only mod (no value lines, no tier) with exactly one affix candidate
    is trusted — the single-candidate fallback must actually return it."""
    text = (
        "Item Class: Sceptres\nRarity: Rare\nEntropy Crusher\nClasped Sceptre\n"
        "--------\nItem Level: 76\n--------\n"
        '{ Prefix Modifier "Advisor\'s" }\n'
    )
    s = resolve(_parsed_text(text), data)
    assert not isinstance(s, str) and s.unresolved == ()
    m = s.mods[0]
    assert m.family_type == "LocalIncreasedSpiritAndMana"
    assert m.mod_id == "LocalIncreasedSpiritAndMana1" and m.tier is None and m.values == ()


def test_header_affix_keyword_and_dash_separator() -> None:
    def parse_mod(header: str) -> object:
        p = parse_item(
            "Item Class: Sceptres\nRarity: Rare\nX\nClasped Sceptre\n"
            "--------\nItem Level: 76\n--------\n" + header + "\n"
        )
        assert not isinstance(p, str) and p.advanced
        return next(m for m in p.mods if m.affix == "Runed")

    # "-" (like "—"/"–") is a tag separator: the regex handles it, "Runed" stays an affix
    m = parse_mod('{ Prefix Modifier "Runed" (Tier: 2) - Damage }')
    assert (m.kind, m.side, m.tier) == ("normal", "prefix", 2)
    # regex-unmatched header: the keyword scan must not see the affix "Runed" -> "rune"
    m2 = parse_mod('{ Prefix "Runed" (Tier: 2) — Damage }')
    assert (m2.kind, m2.side, m2.tier) == ("normal", "prefix", 2)


def test_plain_kind_markers(data: CraftData) -> None:
    text = (
        "Rarity: Rare\nGrim Blow\nClasped Sceptre\n--------\nItem Level: 49\n--------\n"
        "+10 to Spirit (implicit)\n"
        "5% increased Attack Speed (rune)\n"
        "10% increased Mana (enchant)\n"
    )
    p = parse_item(text)
    assert not isinstance(p, str) and not p.advanced
    assert [(m.kind, m.lines) for m in p.mods] == [
        ("implicit", ("+10 to Spirit",)),
        ("rune", ("5% increased Attack Speed",)),
        ("enchant", ("10% increased Mana",)),
    ]
    s = resolve(p, data)
    assert not isinstance(s, str)
    assert s.mods == () and s.unresolved == ()  # non-craftable: skipped, never unresolved


def test_corrupted_line_is_exact() -> None:
    text = (
        "Rarity: Rare\nGrim Blow\nClasped Sceptre\n--------\nItem Level: 49\n--------\n"
        "Corrupted\n"
        "Corrupted something as a value\n"
    )
    p = parse_item(text)
    assert not isinstance(p, str) and p.corrupted
    # the bare "Corrupted" line is a flag, not a mod; other lines only an exact
    # "Corrupted" is structural
    assert [m.lines for m in p.mods] == [("Corrupted something as a value",)]


def test_unlinked_alloy_effect_resolves(data: CraftData) -> None:
    """An alloy/essence effect with no RePoE mod behind it resolves from a paste as a
    synthetic family, and the planner then reports "done" instead of recommending the
    alloy again."""
    from poe2gp import craft_plan

    base = data.base_by_name("Clasped Sceptre")
    target = next(
        t
        for t in craft_plan.essence_targets(base, data)
        if t.family_type.startswith("essence:") and t.side == "suffix" and t.applies_to == "rare"
    )
    rolled = re.sub(
        r"\((\d+)\s*[—–-]\s*(\d+)\)",
        lambda m: f"{m.group(1)}({m.group(1)}-{m.group(2)})",
        target.text,
    )
    text = (
        _read("entropy_3_exalt.txt")
        + '{ Crafted Suffix Modifier "of the Alloy" }\n'
        + rolled
        + "\n"
    )
    s = resolve(_parsed_text(text), data)
    assert not isinstance(s, str) and s.unresolved == ()
    sm = next(m for m in s.mods if m.family_type == target.family_type)
    assert sm.side == "suffix" and sm.kind == "crafted"
    assert sm.tier is None and sm.mod_id is None
    # a RePoE-linked essence mod still resolves as before
    assert any(m.mod_id == "EssenceAuraEffect1" for m in s.mods)
    state = craft_plan.from_item_state(s)
    acts = craft_plan.next_actions(
        state, [craft_plan.Target(target.family_type, "suffix")], {}, data
    )
    kinds = [a.kind for a in acts]
    assert kinds[0] == "done" and "essence" not in kinds


# --------------------------------------------------------------------------- properties


def test_property_and_status_lines_are_structural() -> None:
    """``Key: value`` lines and the single-word status lines are never mods."""
    text = (
        "Rarity: Rare\nGrim Blow\nClasped Sceptre\n--------\nItem Level: 49\n--------\n"
        "Mirrored\nUnidentified\nSplit\nCorrupted\n"
        "Quality: +20% (augmented)\nEnergy Shield: 412 (augmented)\n"
        "Sockets: S S\nNote: ~price 2 exalted\n"
        "+10 to maximum Life\n"
    )
    p = parse_item(text)
    assert not isinstance(p, str) and p.corrupted
    assert [m.lines for m in p.mods] == [("+10 to maximum Life",)]


def test_trailing_flavour_block_is_skipped() -> None:
    text = (
        "Rarity: Rare\nGrim Blow\nClasped Sceptre\n--------\nItem Level: 49\n--------\n"
        "+10 to maximum Life\n--------\nThe gods are not the only prisoners.\n"
    )
    p = parse_item(text)
    assert not isinstance(p, str)
    assert [m.lines for m in p.mods] == [("+10 to maximum Life",)]
    # a "flavour" line carrying a number is a value line after all
    p2 = parse_item(text.replace("prisoners.", "prisoners (5)."))
    assert not isinstance(p2, str)
    assert [m.lines for m in p2.mods] == [
        ("+10 to maximum Life",),
        ("The gods are not the only prisoners (5).",),
    ]


def test_armour_plain_properties(data: CraftData) -> None:
    p = _parsed("armour_plain_props.txt")
    assert not p.advanced and p.rarity == "Rare" and p.corrupted and p.ilvl == 81
    assert (p.name, p.base_name) == ("Doom Shell", "Vile Robe")
    assert [m.lines for m in p.mods] == [
        ("+2 to Level of all Minion Skills",),  # the " (rune)" marker is kept as a kind
        ("+40 to maximum Life",),
        ("+93 to maximum Energy Shield",),
        ("+38% to Fire Resistance",),
        ("+31% to Cold Resistance",),
    ]
    assert [m.kind for m in p.mods] == ["rune", "normal", "normal", "normal", "normal"]
    s = _state("armour_plain_props.txt", data)
    # the rune is not craftable; the 4 explicit mods all resolve against the seed
    assert len(s.mods) == 4 and s.unresolved == ()
    assert all(m.mod_id and m.side for m in s.mods)
    assert sorted(m.family_type for m in s.mods) == [
        "ColdResistance",
        "FireResistance",
        "IncreasedLife",
        "LocalEnergyShield",
    ]
    seen = [v for m in s.mods for v in m.values] + list(s.unresolved)
    assert not any(
        v.startswith(
            ("Quality:", "Energy Shield:", "Requires:", "Sockets:", "Item Level:", "Note:")
        )
        or v in ("Corrupted", "Mirrored")
        for v in seen
    )


def test_weapon_flavour_and_mirrored_are_not_mods(data: CraftData) -> None:
    p = _parsed("weapon_props_flavour.txt")
    assert not p.advanced and p.rarity == "Unique"
    assert (p.name, p.base_name) == ("Pillar of the Caged God", "Long Quarterstaff")
    assert [m.lines for m in p.mods] == [
        ("60% increased Physical Damage",),
        ("+10 to Intelligence",),
    ]
    s = resolve(p, data)
    assert isinstance(s, ItemState) or isinstance(s, str)  # uniques are out of scope
    state = s if isinstance(s, ItemState) else None
    seen = [v for m in (state.mods if state else ()) for v in m.values] + list(
        state.unresolved if state else ()
    )
    assert "The gods are not the only prisoners." not in seen
    assert "Mirrored" not in seen
    assert not any(
        v.startswith(
            (
                "Quality:",
                "Physical Damage:",
                "Critical Hit Chance:",
                "Attacks per Second:",
                "Requires:",
                "Sockets:",
                "Item Level:",
            )
        )
        for v in seen
    )


def test_numberless_mod_block_after_implicit_is_kept() -> None:
    """Review R3 round 2: a digit-less mod block after an implicit is not flavour."""
    text = (
        "Item Class: Crossbows\nRarity: Rare\nGrim Bolt\nTensioned Crossbow\n--------\n"
        "Item Level: 80\n--------\n+10 to Strength (implicit)\n--------\n"
        "Loads an additional bolt\n--------\nCorrupted\n"
    )
    parsed = parse_item(text)
    assert not isinstance(parsed, str)
    texts = [line for m in parsed.mods for line in m.lines]
    assert "Loads an additional bolt" in texts
