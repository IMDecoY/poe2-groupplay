"""Tests for the PoB export decoder (research.pob)."""

from __future__ import annotations

import base64
import zlib
from pathlib import Path

import pytest

from poe2gp.research.pob import (
    MAX_XML_BYTES,
    PobBuild,
    PobError,
    decode,
    find_codes,
    pobb_links,
)

FIXTURES = Path(__file__).parent.parent / "fixtures"
POB_CODE = (FIXTURES / "pob_ritualist.txt").read_text(encoding="utf-8").strip()
POBB_HTML = FIXTURES / "pobb_ritualist_min.html"


def _encode(xml: str) -> str:
    data = zlib.compress(xml.encode("utf-8"))
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def test_real_fixture_build() -> None:
    build = decode(POB_CODE)
    assert isinstance(build, PobBuild)
    assert build.class_name == "Huntress"
    assert build.ascendancy == "Ritualist"
    assert build.level == 90
    assert build.main_skill is not None
    assert "whirling slash" in build.gem_names()


def test_real_fixture_uniques() -> None:
    build = decode(POB_CODE)
    uniques = {item.name: item for item in build.uniques()}
    assert "Headhunter" in uniques
    assert uniques["Headhunter"].slot == "Belt"
    assert uniques["Headhunter"].base_type == "Heavy Belt"
    assert "Astramentis" in uniques
    assert uniques["Astramentis"].rarity == "unique"


def test_real_fixture_skill_groups() -> None:
    build = decode(POB_CODE)
    assert build.skill_groups
    assert any(group.gems and "Whirling Slash" in group.gems for group in build.skill_groups)


MINIMAL_XML = """<?xml version="1.0"?>
<PathOfBuilding2>
  <Build className="Druid" ascendClassName="None" level="50" targetVersion="0_1"
         mainSocketGroup="1"/>
  <Tree activeSpec="1">
    <Spec treeVersion="0_2"/>
  </Tree>
  <Items activeItemSet="1">
    <Item id="1">
      Rarity: UNIQUE
      Headhunter
      Heavy Belt
      Unique ID: abc
      Item Level: 80
      Implicits: 1
      {crafted}22% increased Stun Threshold
      +49 to maximum Life
      +34 to Strength
    </Item>
    <Item id="2">
      Rarity: MAGIC
      Sapphire Flask of Wonder
      Unique ID: def
      Implicits: 0
      Recover 2% of maximum Life on Kill
    </Item>
    <Item id="3">
      Rarity: NORMAL
      Rustic Sash
      Unique ID: ghi
      Implicits: 0
      +10 to Dexterity
    </Item>
    <ItemSet id="1">
      <Slot name="Belt" itemId="1"/>
      <Slot name="Flask 1" itemId="2"/>
    </ItemSet>
  </Items>
  <Skills activeSkillSet="1">
    <SkillSet id="1">
      <Skill enabled="true">
        <Gem nameSpec="Rampage" enabled="true"/>
        <Gem nameSpec="Magnified Effect" enabled="true"/>
      </Skill>
      <Skill enabled="false">
        <Gem nameSpec="Sleep Gem" enabled="true"/>
      </Skill>
    </SkillSet>
  </Skills>
</PathOfBuilding2>
"""


def test_synthetic_items_and_groups() -> None:
    build = decode(_encode(MINIMAL_XML))
    assert build.class_name == "Druid"
    assert build.ascendancy is None
    assert build.level == 50
    assert build.game_version == "0.2"
    assert build.main_skill == "Rampage"
    assert len(build.items) == 2  # unequipped item 3 excluded
    belt = next(item for item in build.items if item.slot == "Belt")
    assert belt.name == "Headhunter"
    assert belt.base_type == "Heavy Belt"
    assert belt.implicits == ("22% increased Stun Threshold",)  # {crafted} stripped
    assert belt.explicits == ("+49 to maximum Life", "+34 to Strength")
    flask = next(item for item in build.items if item.slot == "Flask 1")
    assert flask.name == "Sapphire Flask of Wonder"  # magic name = name line
    assert flask.rarity == "magic"
    groups = build.skill_groups
    assert len(groups) == 2
    assert groups[0].gems == ("Rampage", "Magnified Effect")
    assert groups[0].enabled is True
    assert groups[1].enabled is False
    assert build.gem_names() == {"rampage", "magnified effect"}


def test_tag_stripping() -> None:
    xml = MINIMAL_XML.replace(
        "{crafted}22% increased Stun Threshold",
        "+{range:0.5} to Strength{tags:A, B}{variant:1,2}",
    )
    build = decode(_encode(xml))
    belt = next(item for item in build.items if item.slot == "Belt")
    assert belt.implicits == ("+ to Strength",)


def test_garbage_base64() -> None:
    with pytest.raises(PobError):
        decode("eN!!!!not base64 at all " + "x" * 200)


def test_valid_base64_not_zlib() -> None:
    code = base64.urlsafe_b64encode(b"not compressed").decode("ascii").rstrip("=")
    with pytest.raises(PobError):
        decode(code)


def test_zlib_bomb_above_cap() -> None:
    payload = b"<a>" + b"x" * 6_000_000 + b"</a>"
    assert len(zlib.decompress(zlib.compress(payload))) > MAX_XML_BYTES
    code = base64.urlsafe_b64encode(zlib.compress(payload)).decode("ascii").rstrip("=")
    with pytest.raises(PobError):
        decode(code)


def test_doctype_rejected() -> None:
    xml = "<!DOCTYPE PathOfBuilding2><PathOfBuilding2><Build/></PathOfBuilding2>"
    with pytest.raises(PobError):
        decode(_encode(xml))


def test_not_xml() -> None:
    with pytest.raises(PobError):
        decode(_encode("<Build><unclosed>"))


def test_empty_code() -> None:
    with pytest.raises(PobError):
        decode("")


def test_find_codes_in_pobb_html() -> None:
    codes = find_codes(POBB_HTML.read_text(encoding="utf-8"))
    assert len(codes) == 1
    assert codes[0].startswith("eN")


def test_find_codes_dedupes() -> None:
    code = "eN" + "A" * 250
    assert find_codes(f"before {code} after {code}") == [code]


def test_pobb_links() -> None:
    text = (
        "See https://pobb.in/JRM_JzYr625Y and pobb.in/abc123XYZ/raw "
        "plus https://pobb.in/JRM_JzYr625Y again and pobb.in/api/x"
    )
    assert pobb_links(text) == ["https://pobb.in/JRM_JzYr625Y", "https://pobb.in/abc123XYZ"]


# --- hardening (security review) -------------------------------------------------------


def _encode_bytes(data: bytes) -> str:
    return base64.urlsafe_b64encode(zlib.compress(data)).decode("ascii").rstrip("=")


_BOMB = (
    '<!DOCTYPE b [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">'
    '<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">]>'
    '<PathOfBuilding2><Build className="&c;&c;&c;&c;&c;&c;" level="1"/></PathOfBuilding2>'
)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le", "utf-16-be", "utf-32"])
def test_entity_bomb_rejected_in_any_encoding(encoding: str) -> None:
    import time

    start = time.monotonic()
    with pytest.raises(PobError):
        decode(_encode_bytes(_BOMB.encode(encoding)))
    assert time.monotonic() - start < 2


def test_mixed_case_doctype_and_foreign_encoding_rejected() -> None:
    with pytest.raises(PobError):
        decode(_encode('<!doctype x><PathOfBuilding2><Build className="A"/></PathOfBuilding2>'))
    xml = '<?xml version="1.0" encoding="UTF-16"?><PathOfBuilding2><Build/></PathOfBuilding2>'
    with pytest.raises(PobError):
        decode(_encode(xml))


def _items_xml(slots: list[tuple[str, str]], items: dict[str, str]) -> str:
    item_els = "".join(f'<Item id="{i}">{t}</Item>' for i, t in items.items())
    slot_els = "".join(f'<Slot name="{n}" itemId="{i}"/>' for n, i in slots)
    return (
        '<PathOfBuilding2><Build className="Monk" level="5"/>'
        f'<Items activeItemSet="1">{item_els}<ItemSet id="1">{slot_els}</ItemSet></Items>'
        "</PathOfBuilding2>"
    )


def test_only_real_slots_and_item_count_capped() -> None:
    text = "Rarity: RARE\nDoom Coil\nPrismatic Ring\nImplicits: 0\n+1 to all"
    slots = [("Helmet", "1"), ("Ring 1", "1"), ("Bogus Slot", "1")]
    slots += [(f"x{n}", "1") for n in range(500)]
    slots += [(f"Jewel {n}", "1") for n in range(100)]
    build = decode(_encode(_items_xml(slots, {"1": text})))
    names = [i.slot for i in build.items]
    assert names[:2] == ["Helmet", "Ring 1"]
    assert "Bogus Slot" not in names and not any(n.startswith("x") for n in names)
    assert len(build.items) == 40


def test_item_mods_and_lengths_capped() -> None:
    mods = "\n".join(f"+{n} to something {'z' * 500}" for n in range(200))
    text = f"Rarity: RARE\n{'N' * 900}\nPrismatic Ring\nImplicits: 0\n{mods}"
    build = decode(_encode(_items_xml([("Ring 1", "1")], {"1": text})))
    item = build.items[0]
    assert len(item.name) <= 200
    assert len(item.explicits) <= 30
    assert all(len(m) <= 200 for m in item.explicits)


def test_empty_item_is_skipped_not_fatal() -> None:
    good = "Rarity: UNIQUE\nHeadhunter\nHeavy Belt\nImplicits: 0\n+10 to Strength"
    xml = _items_xml([("Belt", "1"), ("Helmet", "2")], {"1": good, "2": "  \n "})
    build = decode(_encode(xml))
    assert [i.name for i in build.items] == ["Headhunter"]


def _tree_xml(spec_attrs: str, second: str = "") -> str:
    return (
        '<?xml version="1.0"?><PathOfBuilding2>'
        '<Build className="Druid" ascendClassName="None" level="50"/>'
        f'<Tree activeSpec="1"><Spec {spec_attrs}/>{second}</Tree>'
        "</PathOfBuilding2>"
    )


def test_real_fixture_tree_version_and_nodes() -> None:
    build = decode(POB_CODE)
    assert build.tree_version == "0_2"
    assert len(build.tree_nodes) > 50
    assert all(isinstance(n, int) for n in build.tree_nodes)


def test_tree_nodes_skip_non_ints_and_cap() -> None:
    nodes = ",".join(
        ["10", "x", " 20 ", "", "3.5", "1_000", "+5", "-3", "1234567", "9" * 4300, "30"]
    )
    build = decode(_encode(_tree_xml(f'treeVersion="0_3" nodes="{nodes}"')))
    assert (build.tree_version, build.tree_nodes) == ("0_3", (10, 20, 30))
    many = ",".join(str(i) for i in range(1000))
    capped = decode(_encode(_tree_xml(f'treeVersion="0_3" nodes="{many}"')))
    assert capped.tree_nodes == tuple(range(400))


def test_tree_info_uses_active_spec_and_defaults() -> None:
    second = '<Spec treeVersion="0_4" nodes="7,8"/>'
    xml = _tree_xml('treeVersion="0_3" nodes="1,2"', second).replace(
        'activeSpec="1"', 'activeSpec="2"'
    )
    build = decode(_encode(xml))
    assert (build.tree_version, build.tree_nodes) == ("0_4", (7, 8))
    bare = decode(_encode(_tree_xml("")))
    assert (bare.tree_version, bare.tree_nodes) == (None, ())


def test_to_ref_shape_and_json_roundtrip() -> None:
    import json

    build = decode(POB_CODE)
    ref = build.to_ref("https://pobb.in/abc123")
    assert json.loads(json.dumps(ref)) == ref
    assert set(ref) == {
        "url",
        "level",
        "class_name",
        "ascendancy",
        "game_version",
        "tree_version",
        "tree_nodes",
        "items",
        "skill_groups",
        "main_skill",
    }
    assert ref["url"] == "https://pobb.in/abc123" and ref["level"] == 90
    assert ref["tree_version"] == "0_2" and ref["tree_nodes"] == list(build.tree_nodes)
    hh = next(i for i in ref["items"] if i["name"] == "Headhunter")
    assert set(hh) == {"slot", "name", "base_type", "rarity", "implicits", "explicits"}
    assert hh["slot"] == "Belt" and hh["base_type"] == "Heavy Belt"
    assert ref["skill_groups"] and set(ref["skill_groups"][0]) == {"slot", "enabled", "gems"}
    assert build.to_ref(None)["url"] is None
