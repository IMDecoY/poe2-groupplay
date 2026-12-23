"""Pure-Python XML edits of the PoB engine (no PoB install, no Lua)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from poe2gp.pob_engine import xmlswap
from poe2gp.pob_engine.types import (
    MAX_CUSTOM_MOD_CHARS,
    MAX_CUSTOM_MODS,
    MAX_ITEM_TEXT,
    MAX_SWAPS,
    EngineInputError,
    Swap,
)

FIX = Path(__file__).parent / "fixtures" / "pob"
XML = (FIX / "planner_build.xml").read_text()
SVALINN_GAME = (FIX / "svalinn_game.txt").read_text()
NIGHTFALL = (FIX / "nightfall_pob.txt").read_text()


def _item_text(xml: str, slot: str) -> str:
    root = ET.fromstring(xml)
    item_id = xmlswap._slot_item_ids(root)[slot]
    return next(i for i in root.iter("Item") if i.get("id") == item_id).text or ""


def test_escaping() -> None:
    nasty = (
        'Rarity: RARE\nEvil </Item> <Item id="99">&amp; "quoted" \'single\' <![CDATA[x]]> &lt;\n'
        "Plumed Cap\n</Items></PathOfBuilding2>\n+10% to Cold Resistance"
    )
    out, ids = xmlswap.prepare(XML, [Swap("Helmet", nasty)])
    root = ET.fromstring(out)  # still well-formed
    assert len(ids) == 1
    new = [i for i in root.iter("Item") if i.get("id") == str(ids[0])]
    assert len(new) == 1
    assert list(new[0]) == []  # no child elements: the text was not interpreted as XML
    assert new[0].text is not None and nasty in new[0].text
    # exactly one more item, no injected <Item id="99">, structure otherwise untouched
    assert len(list(root.iter("Item"))) == len(list(ET.fromstring(XML).iter("Item"))) + 1
    assert not [i for i in root.iter("Item") if i.get("id") == "99"]
    # the raw markup is escaped in the serialised text
    assert "</Item> <Item" not in out and "&lt;/Item&gt;" in out
    assert (
        xmlswap.equipped(out)["Helmet"]
        == 'Evil </Item> <Item id="99">&amp; "quoted" \'single\' <![CDATA[x]]> &lt;'
    )


def test_limits() -> None:
    ok = Swap("Helmet", "Rarity: RARE\nX\nPlumed Cap")
    with pytest.raises(EngineInputError):
        xmlswap.prepare(XML, [Swap("Helmet", "x" * (MAX_ITEM_TEXT + 1))])
    with pytest.raises(EngineInputError):
        xmlswap.prepare(XML, [ok] * (MAX_SWAPS + 1))
    with pytest.raises(EngineInputError):
        xmlswap.prepare(XML, [], ["+1% to Cold Resistance"] * (MAX_CUSTOM_MODS + 1))
    with pytest.raises(EngineInputError):
        xmlswap.prepare(XML, [], ["x" * (MAX_CUSTOM_MOD_CHARS + 1)])
    with pytest.raises(EngineInputError):
        xmlswap.prepare(XML, [], ["two\nlines"])
    with pytest.raises(EngineInputError):
        xmlswap.prepare("x" * (xmlswap.MAX_XML_CHARS + 1))
    with pytest.raises(EngineInputError):
        xmlswap.prepare("<PathOfBuilding2><unclosed>")
    with pytest.raises(EngineInputError):
        xmlswap.prepare('<!DOCTYPE x [<!ENTITY a "b">]><PathOfBuilding2/>')
    with pytest.raises(EngineInputError):
        xmlswap.prepare("<html/>")
    with pytest.raises(EngineInputError):
        xmlswap.prepare(XML, [Swap("No Such Slot", "Rarity: RARE\nX\nY")])
    with pytest.raises(EngineInputError):
        xmlswap.prepare(XML, [Swap("Jewel 12345", "Rarity: RARE\nX\nY")])
    with pytest.raises(EngineInputError):
        xmlswap.prepare(
            XML,
            [
                Swap("Helmet", "  "),
            ],
        )
    # the limits themselves are accepted
    xmlswap.prepare(XML, [Swap("Helmet", "x" * MAX_ITEM_TEXT)])
    xmlswap.prepare(XML, [], ["x" * MAX_CUSTOM_MOD_CHARS] * MAX_CUSTOM_MODS)


def test_swap_keeps_xml_otherwise_intact() -> None:
    out, ids = xmlswap.prepare(XML, [Swap("Weapon 2", NIGHTFALL)])
    before, after = ET.fromstring(XML), ET.fromstring(out)
    slot = next(s for s in after.iter("Slot") if s.get("name") == "Weapon 2")
    assert slot.get("itemId") == str(ids[0])
    # attribute order (itemId before name) survives; PoB's reader does not care, but keep it
    assert list(slot.attrib) == ["itemId", "itemPbURL", "name"]
    assert f'itemId="{ids[0]}" itemPbURL="" name="Weapon 2"' in out
    # nothing else changed: same elements, the old item is still stored
    assert len(list(before.iter())) + 1 == len(list(after.iter()))
    assert xmlswap.equipped(out)["Weapon 2"] == "Nightfall"
    assert xmlswap.equipped(XML)["Weapon 2"] == "Svalinn"
    # ModRange export residue in the pasted text is dropped, the rest is verbatim
    text = _item_text(out, "Weapon 2")
    assert "<ModRange" not in text and "Unique ID: f22112f9" in text


def test_list_slots_and_jewels() -> None:
    slots = xmlswap.list_slots(XML)
    assert {"Weapon 1", "Weapon 2", "Helmet", "Body Armour", "Ring 1", "Belt"} <= set(slots)
    assert slots[-2:] == ["Jewel 7960", "Jewel 50864"]
    assert len(slots) == len(set(slots))


def test_jewel_swap_uses_active_spec_sockets() -> None:
    jewel = (
        "Rarity: RARE\nTest Jewel\nDiamond\nItem Level: 80\nImplicits: 0\n+5% to Cold Resistance"
    )
    out, ids = xmlswap.prepare(XML, [Swap("Jewel 7960", jewel)])
    root = ET.fromstring(out)
    socks = {s.get("nodeId"): s.get("itemId") for s in root.iter("Socket")}
    assert socks["7960"] == str(ids[0]) and socks["50864"] == "17"
    assert xmlswap.equipped(out)["Jewel 7960"] == "Test Jewel"


def test_custom_mods_block() -> None:
    mods = ["+27% to Cold Resistance", "+2% to Maximum Cold Resistance"]
    out, _ = xmlswap.prepare(XML, [], mods)
    block = ET.fromstring(out).find("Config/ConfigSet/CustomModifierBlock")
    assert block is not None and block.get("enabled") == "true"
    assert (block.text or "").split() == [
        "+27%",
        "to",
        "Cold",
        "Resistance",
        "+2%",
        "to",
        "Maximum",
        "Cold",
        "Resistance",
    ]
    assert [ln for ln in (block.text or "").splitlines() if ln.strip()] == mods
    # existing custom lines are kept, new ones appended; a missing block is created
    again, _ = xmlswap.prepare(out, [], ["+1% to Fire Resistance"])
    lines = (ET.fromstring(again).find("Config/ConfigSet/CustomModifierBlock").text or "").split(
        "\n"
    )  # type: ignore[union-attr]
    assert [ln for ln in lines if ln.strip()] == [*mods, "+1% to Fire Resistance"]
    bare = XML.replace(
        '<CustomModifierBlock enabled="true" title="Default">',
        '<Placeholder name="x" number="1"/><Old>',
    ).replace("</CustomModifierBlock>", "</Old>")
    made, _ = xmlswap.prepare(bare, [], mods)
    assert ET.fromstring(made).find("Config/ConfigSet/CustomModifierBlock") is not None


def test_item_helpers() -> None:
    assert xmlswap.item_name(SVALINN_GAME) == "Svalinn"
    assert xmlswap.item_name(NIGHTFALL) == "Nightfall"
    assert xmlswap.socket_count(SVALINN_GAME) == 1
    assert xmlswap.socket_count("Sockets: S S\nx") == 2
    assert xmlswap.socket_count("nothing") == 0
    assert xmlswap.rune_lines(SVALINN_GAME) == []
    assert xmlswap.rune_lines("a\n{enchant}{rune}+12 to Strength\nb (rune)\nc") == [
        "+12 to Strength",
        "b",
    ]
    info = xmlswap.sockets_info(XML)
    assert info["Weapon 2"] == {
        "count": 1,
        "runes": [
            "15% increased Block chance",
            "Bonded: 15% chance for Damage of Enemies Hitting you to be Unlucky",
        ],
    }
    assert info["Helmet"]["count"] == 2 and len(info["Helmet"]["runes"]) == 3
    assert xmlswap.item_slots(XML)["4"] == "Weapon 2"


def test_keep_runes_game_text() -> None:
    out, _ = xmlswap.prepare(XML, [Swap("Weapon 2", SVALINN_GAME, keep_runes=True)])
    text = _item_text(out, "Weapon 2")
    assert "15% increased Block chance (rune)" in text
    assert xmlswap.socket_count(text) == 1
    assert xmlswap.rune_lines(text)[0] == "15% increased Block chance"
    # the rune section sits after the header sections, before the item's own modifiers
    assert text.index("(rune)") > text.index("Item Level: 80")
    assert text.index("(rune)") < text.index("Grants Skill")


def test_keep_runes_pob_text_copies_names_and_respects_sockets() -> None:
    helmet = (
        "Rarity: RARE\nNew Hat\nPlumed Cap\nSockets: S\nLevelReq: 1\nImplicits: 0\n+5 to Spirit"
    )
    xml, ids, notes = xmlswap.prepare_with_warnings(XML, [Swap("Helmet", helmet, keep_runes=True)])
    text = _item_text(xml, "Helmet")
    # the old helmet has two runes; one free socket -> the first rune, as a name (PoB rebuilds
    # the lines from names), plus a note that not everything fit
    assert xmlswap._rune_names(text) == ["Bear Idol"]
    assert "{rune}" not in text and "Implicits: 0" in text
    assert notes and "1 of 2" in notes[0]
    # no sockets -> nothing is copied
    nosock = "Rarity: RARE\nNew Hat\nPlumed Cap\nImplicits: 0\n+5 to Spirit"
    out, _ = xmlswap.prepare(XML, [Swap("Helmet", nosock, keep_runes=True)])
    assert "Rune" not in _item_text(out, "Helmet") and "{rune}" not in _item_text(out, "Helmet")
    # a replaced item without runes: no-op
    out, _ = xmlswap.prepare(XML, [Swap("Belt", helmet, keep_runes=True)])
    assert "{rune}" not in _item_text(out, "Belt") and "Rune:" not in _item_text(out, "Belt")


def _with_item(xml: str, slot: str, text: str) -> str:
    """The build with ``slot``'s item text replaced by ``text`` (test helper)."""
    root = ET.fromstring(xml)
    item_id = xmlswap._slot_item_ids(root)[slot]
    next(i for i in root.iter("Item") if i.get("id") == item_id).text = "\n" + text + "\n"
    return ET.tostring(root, encoding="unicode")


def test_keep_runes_none_sockets_and_identical_runes() -> None:
    two_iron = (
        "Rarity: RARE\nOld\nPlumed Cap\nSockets: S S\nRune: Greater Iron Rune\n"
        "Rune: Greater Iron Rune\nImplicits: 1\n{enchant}{rune}+40 to Armour"  # merged line
    )
    base = _with_item(XML, "Helmet", two_iron)
    # target with two empty sockets written the way PoB exports them
    target = (
        "Rarity: RARE\nNew\nPlumed Cap\nSockets: S S\nRune: None\nRune: None\n"
        "Implicits: 0\n+5 to Spirit"
    )
    out, _, notes = xmlswap.prepare_with_warnings(base, [Swap("Helmet", target, keep_runes=True)])
    text = _item_text(out, "Helmet")
    assert xmlswap._rune_names(text) == ["Greater Iron Rune", "Greater Iron Rune"]
    assert notes == []
    # one rune already in the target, one empty socket: the first old rune fills the gap
    half = (
        "Rarity: RARE\nNew\nPlumed Cap\nSockets: S S\nRune: Bear Idol\nRune: None\nImplicits: 0\nx"
    )
    out, _, notes = xmlswap.prepare_with_warnings(base, [Swap("Helmet", half, keep_runes=True)])
    assert xmlswap._rune_names(_item_text(out, "Helmet")) == ["Bear Idol", "Greater Iron Rune"]
    assert notes and "1 of 2" in notes[0]
    # all sockets taken: nothing changes
    full = "Rarity: RARE\nNew\nPlumed Cap\nSockets: S\nRune: Bear Idol\nImplicits: 0\nx"
    out, _, _ = xmlswap.prepare_with_warnings(base, [Swap("Helmet", full, keep_runes=True)])
    assert xmlswap._rune_names(_item_text(out, "Helmet")) == ["Bear Idol"]


def test_keep_runes_game_text_all_or_nothing() -> None:
    two = (
        "Rarity: RARE\nOld\nPlumed Cap\nSockets: S S\nRune: Bear Idol\nRune: Greater Iron Rune\n"
        "Implicits: 2\n{enchant}{rune}10% increased Area\n{enchant}{rune}+40 to Armour"
    )
    base = _with_item(XML, "Helmet", two)
    game = (
        "Item Class: Helmets\nRarity: Rare\nNew\nPlumed Cap\n--------\nSockets: S \n--------\n"
        "Item Level: 80\n--------\n+5 to Spirit"
    )
    # two runes do not fit one socket: nothing copied, a note says so
    out, _, notes = xmlswap.prepare_with_warnings(base, [Swap("Helmet", game, keep_runes=True)])
    assert "(rune)" not in _item_text(out, "Helmet")
    assert notes and "not kept" in notes[0]
    fits = game.replace("Sockets: S ", "Sockets: S S")
    out, _, notes = xmlswap.prepare_with_warnings(base, [Swap("Helmet", fits, keep_runes=True)])
    assert xmlswap.rune_lines(_item_text(out, "Helmet")) == ["10% increased Area", "+40 to Armour"]
    assert notes == []


def test_control_characters_are_rejected() -> None:
    for bad in ("a\x01b", "a\x0bb", "a\x1fb", "a\ufffeb", "a\uffffb", "a\ud800b", "a\x00b"):
        with pytest.raises(EngineInputError):
            xmlswap.prepare(XML, [Swap("Helmet", f"Rarity: RARE\n{bad}\nPlumed Cap")])
        with pytest.raises(EngineInputError):
            xmlswap.prepare(XML, [], [f"+1 {bad}"])
    # tab and CRLF (game text copied on Windows) are fine; CRs do not reach the stored item
    out, ids = xmlswap.prepare(
        XML, [Swap("Helmet", "Rarity: RARE\r\nTabbed\tName\r\nPlumed Cap\r")]
    )
    text = _item_text(out, "Helmet")
    assert "\r" not in text and "Tabbed\tName" in text
    # whatever got through can be re-read and encoded as a code
    from poe2gp.pob_engine.codec import code_to_xml, xml_to_code

    assert code_to_xml(xml_to_code(out)) == out
    assert xmlswap.equipped(out)["Helmet"] == "Tabbed\tName"


LEGACY = (
    '<ConfigSet id="1" title="Default">\n<Input name="customMods" string="+1% to Fire Resistance\n'
    '+3 to Spirit"/>\n<CustomModifierBlock enabled="true" title="Default">\n</CustomModifierBlock>'
    "\n</ConfigSet>"
)


def _legacy_build() -> str:
    start = XML.index('<ConfigSet id="1"')
    end = XML.index("</ConfigSet>") + len("</ConfigSet>")
    return XML[:start] + LEGACY + XML[end:]


def test_legacy_custom_mods_input_survives_and_migrates() -> None:
    legacy = _legacy_build()
    # (a) the raw newline inside the attribute value is not flattened to a space by the parser
    root = xmlswap.parse(legacy)
    string = root.find("Config/ConfigSet/Input").get("string")  # type: ignore[union-attr]
    assert string == "+1% to Fire Resistance\n+3 to Spirit"
    # ... and an unchanged build keeps it raw (PoB's reader drops character references)
    same, _ = xmlswap.prepare(legacy)
    assert 'string="+1% to Fire Resistance\n+3 to Spirit"' in same
    # (b) writing a custom mod moves the legacy lines into the block and removes the input
    out, _ = xmlswap.prepare(legacy, [], ["+27% to Cold Resistance"])
    cfg = ET.fromstring(out).find("Config/ConfigSet")
    assert cfg is not None
    assert [i for i in cfg.findall("Input") if i.get("name") == "customMods"] == []
    block = cfg.find("CustomModifierBlock")
    assert block is not None
    assert [ln for ln in (block.text or "").splitlines() if ln.strip()] == [
        "+1% to Fire Resistance",
        "+3 to Spirit",
        "+27% to Cold Resistance",
    ]
    # a block that already has text makes PoB ignore the legacy input: leave it alone
    filled = legacy.replace(
        '<CustomModifierBlock enabled="true" title="Default">\n',
        '<CustomModifierBlock enabled="true" title="Default">\n+9 to Strength\n',
    )
    out, _ = xmlswap.prepare(filled, [], ["+27% to Cold Resistance"])
    cfg = ET.fromstring(out).find("Config/ConfigSet")
    assert cfg is not None and cfg.find("Input") is not None
    assert "+3 to Spirit" not in (cfg.find("CustomModifierBlock").text or "")  # type: ignore[union-attr]
    # attribute whitespace elsewhere (a long note) is kept too
    noted = XML.replace('<Items activeItemSet="1"', '<Items note="a\nb" activeItemSet="1"')
    assert 'note="a\nb"' in xmlswap.prepare(noted)[0]


def test_nesting_depth_is_limited() -> None:
    deep = "<PathOfBuilding2>" + "<a>" * 40 + "</a>" * 40 + "</PathOfBuilding2>"
    with pytest.raises(EngineInputError, match="deeply"):
        xmlswap.parse(deep)
    very = "<PathOfBuilding2>" + "<a>" * 200_000 + "</a>" * 200_000 + "</PathOfBuilding2>"
    with pytest.raises(EngineInputError):
        xmlswap.parse(very)


def test_unallocated_jewel_socket_is_not_a_slot() -> None:
    extra = XML.replace(
        '<SocketIdURL itemPbURL="" name="Jewel 7960" nodeId="7960"/>',
        '<SocketIdURL itemPbURL="" name="Jewel 7960" nodeId="7960"/>'
        '<SocketIdURL itemPbURL="" name="Jewel 99999" nodeId="99999"/>',
    )
    assert "Jewel 99999" in extra
    assert xmlswap.list_slots(extra) == xmlswap.list_slots(XML)
    with pytest.raises(EngineInputError):
        xmlswap.prepare(extra, [Swap("Jewel 99999", "Rarity: RARE\nX\nDiamond")])


def test_custom_mods_must_be_a_list() -> None:
    with pytest.raises(EngineInputError):
        xmlswap.prepare(XML, [], "+27% to Cold Resistance")  # type: ignore[arg-type]
    with pytest.raises(EngineInputError):
        xmlswap.prepare(XML, "swap", [])  # type: ignore[arg-type]


def _multi_set_build() -> str:
    """The fixture plus a second item set, spec and config set, all three made active."""
    import copy

    root = ET.fromstring(XML)
    items = root.find("Items")
    assert items is not None
    set1 = items.find("ItemSet")
    assert set1 is not None
    set2 = copy.deepcopy(set1)
    set2.set("id", "2")
    next(s for s in set2.findall("Slot") if s.get("name") == "Weapon 2").set("itemId", "16")
    items.insert(list(items).index(set1) + 1, set2)
    items.set("activeItemSet", "2")
    tree = root.find("Tree")
    assert tree is not None
    spec1 = tree.find("Spec")
    assert spec1 is not None
    spec2 = copy.deepcopy(spec1)
    spec2.set("nodes", ",".join(n for n in spec1.get("nodes", "").split(",") if n != "7960"))
    tree.insert(list(tree).index(spec1) + 1, spec2)
    tree.set("activeSpec", "2")
    config = root.find("Config")
    assert config is not None
    cfg1 = config.find("ConfigSet")
    assert cfg1 is not None
    cfg2 = copy.deepcopy(cfg1)
    cfg2.set("id", "2")
    config.append(cfg2)
    config.set("activeConfigSet", "2")
    return ET.tostring(root, encoding="unicode")


def test_active_sets_are_the_ones_used() -> None:
    multi = _multi_set_build()
    assert xmlswap.equipped(multi)["Weapon 2"] == "Alpha's Howl"  # item set 2, not Svalinn
    slots = xmlswap.list_slots(multi)
    assert "Jewel 50864" in slots and "Jewel 7960" not in slots  # spec 2 has no node 7960
    out, ids = xmlswap.prepare(multi, [Swap("Weapon 2", NIGHTFALL)], ["+27% to Cold Resistance"])
    root = ET.fromstring(out)
    sets = {s.get("id"): s for s in root.iter("ItemSet")}
    pick = lambda st: next(s for s in st.findall("Slot") if s.get("name") == "Weapon 2")  # noqa: E731
    assert pick(sets["2"]).get("itemId") == str(ids[0])
    assert pick(sets["1"]).get("itemId") == "4"  # inactive set untouched
    blocks = {
        c.get("id"): (c.find("CustomModifierBlock").text or "")  # type: ignore[union-attr]
        for c in root.iter("ConfigSet")
    }
    assert "Cold Resistance" in blocks["2"] and "Cold Resistance" not in blocks["1"]
    with pytest.raises(EngineInputError):
        xmlswap.prepare(multi, [Swap("Jewel 7960", "Rarity: RARE\nX\nDiamond")])


def test_apply_swaps_roundtrips_through_codec() -> None:
    from poe2gp.pob_engine.codec import code_to_xml, xml_to_code

    out = xmlswap.apply_swaps(XML, [Swap("Weapon 2", NIGHTFALL)])
    assert code_to_xml(xml_to_code(out)) == out
    assert xmlswap.list_slots(out) == xmlswap.list_slots(XML)


def test_cdata_is_rejected() -> None:
    sneaky = XML.replace("</Notes>", '<![CDATA[ a="x\ny" ]]></Notes>', 1)
    assert "<![CDATA[" in sneaky
    with pytest.raises(EngineInputError, match="unsupported"):
        xmlswap.parse(sneaky)


def test_item_texts_fixture() -> None:
    items = xmlswap.item_texts(XML)
    root = ET.fromstring(XML)
    bodies = {i.get("id"): (i.text or "").strip() for i in root.iter("Item")}
    # every occupied slot of the active item set plus the two socketed jewels
    occupied = xmlswap._slot_item_ids(root)
    assert set(items) == set(occupied) and {"Jewel 7960", "Jewel 50864"} <= set(items)
    assert {"Weapon 1", "Weapon 2", "Helmet", "Body Armour", "Ring 1", "Amulet"} <= set(items)
    for slot, item in items.items():
        assert item.slot == slot and item.item_id == occupied[slot]
        assert item.text == bodies[item.item_id]  # the <Item> body, whitespace trimmed
    helmet = items["Helmet"]
    assert (helmet.name, helmet.base, helmet.rarity) == ("Alpha's Howl", "Plumed Cap", "UNIQUE")
    assert (helmet.quality, helmet.catalyst, helmet.catalyst_quality) == (20, None, None)
    assert helmet.sockets == 2 and helmet.runes == ("Bear Idol", "Soul Core of Atmohua")
    assert helmet.corrupted is True and items["Weapon 2"].corrupted is True
    assert items["Amulet"].rarity == "RARE" and items["Amulet"].corrupted is False
    assert items["Jewel 7960"].name == "Controlled Metamorphosis"
    assert items["Weapon 2"].runes == ("Ox Idol",)
    # swapped items show up with their new text
    out = xmlswap.apply_swaps(XML, [Swap("Weapon 2", NIGHTFALL)])
    assert xmlswap.item_texts(out)["Weapon 2"].name == "Nightfall"


def test_item_texts_active_set_and_empty_rune_sockets() -> None:
    multi = _multi_set_build()
    assert xmlswap.item_texts(multi)["Weapon 2"].name == "Alpha's Howl"
    text = "Rarity: RARE\nX\nPlumed Cap\nSockets: S S\nRune: Bear Idol\nImplicits: 0\n+1 to Spirit"
    item = xmlswap.equipped_item("Helmet", "9", text)
    assert item.runes == ("Bear Idol", "None") and item.sockets == 2 and item.quality is None


BUFFS = (
    '<PathOfBuilding2><Party><ExportedBuffs name="PartyMemberStats">LightningResist=-170'
    '</ExportedBuffs><ExportedBuffs name="Curse">--- Curse Limit ---\n3\nElemental Weakness\n139\n'
    "false\n-58|Skill:X|ElementalResist|BASE|-|-|type=GlobalEffect/effectType=Curse\n---\n"
    "Temporal Chains\n139\nfalse\n-58|Skill:Y|ActionSpeed|INC|-|-|-\n---\n"
    "</ExportedBuffs></Party></PathOfBuilding2>"
)


def test_imported_buffs_replace_party_block() -> None:
    blocks = xmlswap.parse_buffs(BUFFS)
    assert set(blocks) == {"PartyMemberStats", "Curse"}
    out, _ = xmlswap.prepare(XML, imported_buffs=BUFFS)
    party = ET.fromstring(out).find("Party")
    assert party is not None
    imported = {b.get("name"): b.text for b in party.findall("ImportedBuffs")}
    assert imported == blocks
    # the carry's curse slots are PoB-side work (curse shim); the XML gets no extra modifiers
    assert out == xmlswap.prepare(XML, imported_buffs=BUFFS)[0]
    assert "additional curse" not in out
    # importing twice replaces, never accumulates; imports keep the user's own custom mods
    again, _ = xmlswap.prepare(out, [], ["+1 to Strength"], imported_buffs=BUFFS)
    party = ET.fromstring(again).find("Party")
    assert party is not None and len(party.findall("ImportedBuffs")) == 2


def test_item_texts_skip_jewels_of_unallocated_sockets() -> None:
    root = ET.fromstring(XML)
    sockets = root.find("Tree/Spec/Sockets")
    assert sockets is not None
    first = sockets.findall("Socket")[0]
    ET.SubElement(sockets, "Socket", {"nodeId": "99999", "itemId": first.get("itemId", "")})
    extra = ET.tostring(root, encoding="unicode")
    assert xmlswap._slot_item_ids(ET.fromstring(extra)).get("Jewel 99999")  # PoB keeps it ...
    assert "Jewel 99999" not in xmlswap.item_texts(extra)  # ... but it is not a slot
    assert set(xmlswap.item_texts(extra)) == set(xmlswap.item_texts(XML))


def test_header_int_accepts_signs_and_suffixes() -> None:
    text = (
        "Rarity: RARE\nX\nQuality: +20% (augmented)\nCatalystQuality: -3\nImplicits: 0\nQuality: 5"
    )
    item = xmlswap.equipped_item("Ring 1", "1", text)
    assert (item.quality, item.catalyst_quality) == (20, -3)


def test_imported_buffs_are_validated() -> None:
    bad = [
        "not xml",
        "<html/>",
        '<!DOCTYPE x [<!ENTITY a "b">]><PathOfBuilding2/>',
        '<PathOfBuilding2><Party><ExportedBuffs name="Evil">x</ExportedBuffs></Party>'
        "</PathOfBuilding2>",
        '<PathOfBuilding2><Party><ExportedBuffs name="Aura"><![CDATA[x]]></ExportedBuffs>'
        "</Party></PathOfBuilding2>",
        '<PathOfBuilding2><Party><ExportedBuffs name="Aura">a\x01b</ExportedBuffs></Party>'
        "</PathOfBuilding2>",
        '<PathOfBuilding2><Party><ExportedBuffs name="Aura">'
        + "x" * (xmlswap.MAX_BUFF_BLOCK_CHARS + 1)
        + "</ExportedBuffs></Party></PathOfBuilding2>",
        "x" * (xmlswap.MAX_BUFFS_CHARS + 1),
        123,
    ]
    for buffs in bad:
        with pytest.raises(EngineInputError):
            xmlswap.parse_buffs(buffs)  # type: ignore[arg-type]
        with pytest.raises(EngineInputError):
            xmlswap.prepare(XML, imported_buffs=buffs)  # type: ignore[arg-type]


def test_validate_tree() -> None:
    assert xmlswap.validate_tree(None) is None and xmlswap.validate_tree({}) is None
    assert xmlswap.validate_tree({"dealloc": [3, 1, 3]}) == {"alloc": [], "dealloc": [1, 3]}
    for bad in (
        "x",
        {"other": [1]},
        {"alloc": [1.5]},
        {"alloc": [True]},
        {"alloc": [0]},
        {"alloc": ["1"]},
        {"alloc": "12"},
        {"alloc": list(range(1, xmlswap.MAX_TREE_IDS + 2))},
        {"alloc": [5], "dealloc": [5]},
        {"alloc": ""},
        {"alloc": 0},
        {"dealloc": {}},
        {"dealloc": None},
    ):
        with pytest.raises(EngineInputError):
            xmlswap.validate_tree(bad)
