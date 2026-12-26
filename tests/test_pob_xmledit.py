"""Build edits as pure XML text splicing (no engine, no Lua)."""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from poe2gp.pob_engine import xmledit
from poe2gp.pob_engine.types import EngineInputError

FIX = Path(__file__).parent / "fixtures" / "pob"
XML = (FIX / "planner_build.xml").read_text()

NEW_GEM = (
    '<Gem nameSpec="Arcane Tempo" gemId="Metadata/Items/Gems/SupportGemArcaneTempo" level="1"/>'
)
ANCHOR = "Time Snap"  # first gem of group 0 of the fixture

# Two SkillSets and two Specs, the second ones active: the inactive ones must stay untouched.
SMALL = (
    '<PathOfBuilding2><Skills activeSkillSet="2">'
    '\t\t<SkillSet id="1"><Skill enabled="true" source="Tree:1">'
    '<Gem nameSpec="A" gemId="GA" enabled="true"/></Skill></SkillSet>'
    '\t\t<SkillSet id="2"><Skill enabled="true" source="Tree:2">'
    '<Gem nameSpec="B" gemId="GB" enabled="true"/></Skill></SkillSet>'
    '\t</Skills><Tree activeSpec="2">'
    '\t\t<Spec nodes="100,200"><Overrides>'
    '<AttributeOverride strNodes="100" dexNodes="" intNodes="200"/></Overrides></Spec>'
    '\t\t<Spec nodes="300,400"><Overrides>'
    '<AttributeOverride strNodes="300" dexNodes="" intNodes="400"/></Overrides></Spec>'
    "\t</Tree></PathOfBuilding2>"
)


def _gem_names(skill: ET.Element) -> list[str]:
    return [gem.get("nameSpec", "") for gem in skill.findall("Gem")]


def test_skill_groups_reads_the_active_skillset() -> None:
    groups = xmledit.skill_groups(XML)
    assert len(groups) >= 2
    g0 = groups[0]
    assert g0.index == 0
    assert g0.enabled is True
    assert g0.source is not None and g0.source.startswith("Tree:")
    assert g0.gems[0].name == ANCHOR
    assert g0.gems[0].is_support is False
    assert g0.gems[0].enabled is True
    assert any(g.is_support for g in g0.gems)
    assert all(("SupportGem" in g.gem_id) == g.is_support for g in g0.gems)
    assert any(g.slot for g in groups)  # item groups carry a slot, tree groups do not
    assert groups[0].slot is None


def test_replace_gem() -> None:
    g0 = xmledit.skill_groups(XML)[0]
    target = next(g.name for g in g0.gems if g.is_support)
    edits = xmledit.BuildEdits(gems=(xmledit.GemEdit(0, ANCHOR, target, NEW_GEM),))
    out = xmledit.apply_edits(XML, edits)
    names = _gem_names(ET.fromstring(out).find("Skills/SkillSet/Skill"))
    assert names[0] == ANCHOR  # the anchor survives
    assert target not in names
    assert names.count("Arcane Tempo") == 1


def test_append_gem() -> None:
    g0 = xmledit.skill_groups(XML)[0]
    edits = xmledit.BuildEdits(gems=(xmledit.GemEdit(0, ANCHOR, None, NEW_GEM),))
    out = xmledit.apply_edits(XML, edits)
    names = _gem_names(ET.fromstring(out).find("Skills/SkillSet/Skill"))
    assert names[-1] == "Arcane Tempo"
    assert len(names) == len(g0.gems) + 1


def test_shifted_group_index_is_found_by_anchor() -> None:
    groups = xmledit.skill_groups(XML)
    holder = next(i for i, g in enumerate(groups) if any(x.name == ANCHOR for x in g.gems))
    edits = xmledit.BuildEdits(gems=(xmledit.GemEdit(holder + 5, ANCHOR, None, NEW_GEM),))
    out = xmledit.apply_edits(XML, edits)
    skills = ET.fromstring(out).find("Skills").findall("SkillSet/Skill")
    gained = [
        i
        for i, skill in enumerate(skills)
        if any(gem.get("nameSpec") == "Arcane Tempo" for gem in skill.findall("Gem"))
    ]
    assert gained == [holder]


def test_anchor_missing_and_replace_missing() -> None:
    with pytest.raises(EngineInputError, match="no gem group holds"):
        xmledit.apply_edits(
            XML, xmledit.BuildEdits(gems=(xmledit.GemEdit(0, "No Gem", None, NEW_GEM),))
        )
    with pytest.raises(EngineInputError, match="No Gem"):
        xmledit.apply_edits(
            XML, xmledit.BuildEdits(gems=(xmledit.GemEdit(0, ANCHOR, "No Gem", NEW_GEM),))
        )


def test_replace_first_of_several_same_name() -> None:
    xml = (
        '<PathOfBuilding2><Skills activeSkillSet="1"><SkillSet id="1">'
        '<Skill enabled="true"><Gem nameSpec="A" gemId="G1"/><Gem nameSpec="A" gemId="G2"/>'
        "</Skill></SkillSet></Skills><Tree><Spec nodes='1'><Overrides/></Spec></Tree>"
        "</PathOfBuilding2>"
    )
    edits = xmledit.BuildEdits(
        gems=(xmledit.GemEdit(0, "A", "A", '<Gem nameSpec="A" gemId="G3"/>'),)
    )
    out = xmledit.apply_edits(xml, edits)
    assert 'gemId="G1"' not in out
    assert 'gemId="G2"' in out and 'gemId="G3"' in out


@pytest.mark.parametrize(
    "gem_xml",
    [
        '<Gem nameSpec="A" gemId="G"><Mod text="x"/></Gem>',  # child element
        '<Gem nameSpec="A" gemId="G" foo="1"/>',  # unknown attribute
        '<Gem nameSpec="A" gemId="G"/><Gem nameSpec="B" gemId="H"/>',  # two elements
        '<Gem nameSpec="A" gemId="G" ' + 'x="0123456789" ' * 80 + "/>",  # too long
        '<!DOCTYPE Gem><Gem nameSpec="A" gemId="G"/>',  # DOCTYPE
        '<Skill nameSpec="A" gemId="G"/>',  # not a Gem
        '<Gem nameSpec="" gemId="G"/>',  # empty nameSpec
        '<Gem nameSpec="A"/>',  # missing gemId
    ],
)
def test_bad_gem_xml(gem_xml: str) -> None:
    edits = xmledit.BuildEdits(gems=(xmledit.GemEdit(0, ANCHOR, None, gem_xml),))
    with pytest.raises(EngineInputError):
        xmledit.apply_edits(XML, edits)


def test_gem_attribute_escaping_round_trip() -> None:
    gem_xml = '<Gem nameSpec="A > B &amp; C &quot;Q&quot;" gemId="G&amp;H"/>'
    edits = xmledit.BuildEdits(gems=(xmledit.GemEdit(0, ANCHOR, None, gem_xml),))
    out = xmledit.apply_edits(XML, edits)
    assert gem_xml not in out  # what is inserted is rebuilt, never the raw user string
    gem = ET.fromstring(out).find("Skills/SkillSet/Skill").findall("Gem")[-1]
    assert gem.get("nameSpec") == 'A > B & C "Q"'
    assert gem.get("gemId") == "G&H"


def test_attribute_move_str_to_int() -> None:
    assert xmledit.attribute_nodes(XML)[3025] == "str"
    out = xmledit.apply_edits(XML, xmledit.BuildEdits(attributes={3025: "int"}))
    assert xmledit.attribute_nodes(out)[3025] == "int"
    override = ET.fromstring(out).find("Tree/Spec/Overrides/AttributeOverride")
    str_nodes = override.get("strNodes", "").split(",")
    int_nodes = override.get("intNodes", "").split(",")
    assert "3025" not in str_nodes and str_nodes[0] == "3251"  # the others keep their order
    assert int_nodes[-1] == "3025"  # the moved id goes at the end


def test_attribute_move_to_same_list_changes_nothing() -> None:
    out = xmledit.apply_edits(XML, xmledit.BuildEdits(attributes={3025: "str"}))
    assert out == XML


def test_attribute_nodes_need_allocation() -> None:
    with pytest.raises(EngineInputError, match="440"):  # allocated, but in no list
        xmledit.apply_edits(XML, xmledit.BuildEdits(attributes={440: "int"}))
    with pytest.raises(EngineInputError, match="not allocated"):  # not in the Spec at all
        xmledit.apply_edits(XML, xmledit.BuildEdits(attributes={1: "int"}))


def test_attribute_nodes_ignore_unlisted_nodes() -> None:
    xml = (
        "<PathOfBuilding2><Tree><Spec nodes='100'>"
        "<Overrides><AttributeOverride strNodes='100,200'/></Overrides>"
        "</Spec></Tree></PathOfBuilding2>"
    )
    assert xmledit.attribute_nodes(xml) == {100: "str"}


def test_comments_are_refused() -> None:
    xml = XML.replace("</Skills>", "<!-- note --></Skills>", 1)
    edits = xmledit.BuildEdits(gems=(xmledit.GemEdit(0, ANCHOR, None, NEW_GEM),))
    with pytest.raises(EngineInputError, match="comment"):
        xmledit.apply_edits(xml, edits)
    with pytest.raises(EngineInputError):
        xmledit.skill_groups(xml)
    with pytest.raises(EngineInputError):
        xmledit.attribute_nodes(xml)


def test_everything_outside_the_edited_tag_is_byte_identical() -> None:
    g0 = xmledit.skill_groups(XML)[0]
    target = next(g.name for g in g0.gems if g.is_support)
    gem = next(g for g in g0.gems if g.name == target)
    edits = xmledit.BuildEdits(gems=(xmledit.GemEdit(0, ANCHOR, target, NEW_GEM),))
    out = xmledit.apply_edits(XML, edits)
    i = XML.index(gem.xml)
    suffix = XML[i + len(gem.xml) :]
    assert out[:i] == XML[:i]
    assert out.endswith(suffix)
    assert NEW_GEM in out
    assert len(out) == len(XML) - len(gem.xml) + len(NEW_GEM)


def test_empty_edits_return_the_identical_object() -> None:
    edits = xmledit.BuildEdits()
    assert not edits
    assert xmledit.apply_edits(XML, edits) is XML
    assert xmledit.BuildEdits(gems=(xmledit.GemEdit(0, ANCHOR, None, NEW_GEM),))
    assert xmledit.BuildEdits(attributes={3025: "int"})


def test_inactive_skillset_and_spec_are_untouched() -> None:
    groups = xmledit.skill_groups(SMALL)
    assert [g.gems[0].name for g in groups] == ["B"]
    assert xmledit.attribute_nodes(SMALL) == {300: "str", 400: "int"}
    edits = xmledit.BuildEdits(
        gems=(xmledit.GemEdit(0, "B", None, '<Gem nameSpec="C" gemId="GC"/>'),),
        attributes={300: "int"},
    )
    out = xmledit.apply_edits(SMALL, edits)
    assert 'nameSpec="C"' in out
    assert 'nameSpec="A"' in out  # inactive SkillSet untouched
    assert 'strNodes="100"' in out  # inactive Spec untouched
    assert xmledit.attribute_nodes(out) == {300: "int", 400: "int"}


def test_json_round_trip() -> None:
    edits = xmledit.BuildEdits(
        gems=(
            xmledit.GemEdit(0, ANCHOR, "Second Wind III", NEW_GEM),
            xmledit.GemEdit(1, "Time Freeze", None, NEW_GEM),
        ),
        attributes={3025: "int"},
    )
    data = edits.as_json()
    assert data["gems"][0]["replace"] == "Second Wind III"
    assert data["attributes"] == {"3025": "int"}
    assert xmledit.BuildEdits.from_json(data) == edits


@pytest.mark.parametrize(
    "data",
    [
        "x",  # not an object
        {"gems": [], "bogus": 1},  # unknown key
        {"gems": {}},  # gems not a list
        {"gems": [{"group": 0, "anchor": "A"}]},  # missing gem_xml
        {"gems": [{"group": 0, "anchor": "A", "gem_xml": NEW_GEM, "x": 1}]},  # unknown key
        {"gems": [{"group": -1, "anchor": "A", "gem_xml": NEW_GEM}]},  # negative group
        {"gems": [{"group": True, "anchor": "A", "gem_xml": NEW_GEM}]},  # bool group
        {"gems": [{"group": 0, "anchor": "", "gem_xml": NEW_GEM}]},  # empty anchor
        {"gems": [{"group": 0, "anchor": "A", "replace": "", "gem_xml": NEW_GEM}]},  # empty replace
        {"gems": [{"group": 0, "anchor": "A", "gem_xml": "<Gem nameSpec='A'/>"}]},  # missing gemId
        {"gems": [{"group": 0, "anchor": "A", "gem_xml": "<Skill/>"}]},  # not a Gem
        {"gems": [{"group": 0, "anchor": "A", "gem_xml": 5}]},  # gem_xml not text
        {"attributes": {"12x": "int"}},  # bad node key
        {"attributes": {"12": "agi"}},  # unknown list
        {"gems": [], "attributes": 5},  # attributes not an object
    ],
)
def test_from_json_strict(data: object) -> None:
    with pytest.raises(EngineInputError):
        xmledit.BuildEdits.from_json(data)


def test_edit_limits() -> None:
    one = xmledit.GemEdit(0, ANCHOR, None, NEW_GEM)
    with pytest.raises(EngineInputError, match="gem edits"):
        xmledit.apply_edits(XML, xmledit.BuildEdits(gems=(one,) * (xmledit.MAX_GEM_EDITS + 1)))
    with pytest.raises(EngineInputError, match="attribute nodes"):
        xmledit.apply_edits(
            XML,
            xmledit.BuildEdits(attributes={i: "str" for i in range(xmledit.MAX_ATTR_NODES + 1)}),
        )


def test_attribute_override_with_children_keeps_them() -> None:
    xml = (
        '<PathOfBuilding2><Tree activeSpec="1"><Spec nodes="1,2,3"><Overrides>'
        '<AttributeOverride strNodes="1,2" dexNodes="" intNodes="">'
        '<other id="3" dn="Tribute"/></AttributeOverride>'
        "</Overrides></Spec></Tree></PathOfBuilding2>"
    )
    assert xmledit.attribute_nodes(xml) == {1: "str", 2: "str"}
    out = xmledit.apply_edits(xml, xmledit.BuildEdits(attributes={1: "int"}))
    assert '<AttributeOverride strNodes="2" dexNodes="" intNodes="1">' in out
    assert '<other id="3" dn="Tribute"/></AttributeOverride>' in out
    assert xmledit.attribute_nodes(out) == {1: "int", 2: "str"}


def _doc(skills: str = "", tree: str = "", before: str = "") -> str:
    return f"<PathOfBuilding2>{before}{tree}{skills}</PathOfBuilding2>"


def _gem(name: str, extra: str = "") -> str:
    return f'<Gem nameSpec="{name}" gemId="Metadata/{name}"{extra}/>'


def _skills(inner: str, active: str = ' activeSkillSet="1"') -> str:
    return f"<Skills{active}>{inner}</Skills>"


def _edit(anchor: str, replace: str | None, new: str, group: int = 0) -> xmledit.BuildEdits:
    return xmledit.BuildEdits(gems=(xmledit.GemEdit(group, anchor, replace, _gem(new)),))


def test_many_groups_stay_linear() -> None:
    group = f'<Skill enabled="true">{_gem("A")}</Skill>'
    xml = _doc(_skills(f'<SkillSet id="1">{group * 20_000}</SkillSet>'))
    started = time.monotonic()
    assert len(xmledit.skill_groups(xml)) == 20_000
    xmledit.apply_edits(xml, _edit("A", None, "B", group=19_999))
    assert time.monotonic() - started < 10  # was minutes when every group re-read all tags


def test_processing_instruction_is_refused() -> None:
    hidden = f"<?x <Skill>{_gem('A')}</Skill> ?>"
    xml = _doc(_skills(f'<SkillSet id="1">{hidden}</SkillSet>'))
    with pytest.raises(EngineInputError, match="processing"):
        xmledit.skill_groups(xml)
    head = '<?xml version="1.0" encoding="UTF-8"?>\n'
    assert xmledit.skill_groups(head + _doc()) == []


def test_only_the_places_pob_reads_are_edited() -> None:
    spec = '<Spec nodes="1"><Overrides><AttributeOverride strNodes="1"/></Overrides></Spec>'
    decoy = f'<Foo>{spec}<SkillSet id="1"><Skill>{_gem("A")}</Skill></SkillSet></Foo>'
    real = _skills(f'<SkillSet id="1"><Skill enabled="true">{_gem("A")}</Skill></SkillSet>')
    xml = _doc(real, f"<Tree>{spec}</Tree>", decoy)
    edits = xmledit.BuildEdits(gems=_edit("A", "A", "B").gems, attributes={1: "int"})
    out = xmledit.apply_edits(xml, edits)
    assert decoy in out
    assert xmledit.attribute_nodes(out) == {1: "int"}
    assert [g.name for g in xmledit.skill_groups(out)[0].gems] == ["B"]


def test_active_skillset_like_pob() -> None:
    def one(set_id: str, gem: str) -> str:
        return f'<SkillSet id="{set_id}"><Skill>{_gem(gem)}</Skill></SkillSet>'

    def names(inner: str, active: str) -> list[str]:
        return [g.gems[0].name for g in xmledit.skill_groups(_doc(_skills(inner, active)))]

    assert names(one("2", "X") + one("1", "Y"), "") == ["Y"]  # missing = 1
    assert names(one("1", "X") + one("1", "Y"), ' activeSkillSet="1"') == ["Y"]  # last wins
    assert names(one("1", "X") + one("2", "Y"), ' activeSkillSet="02"') == ["Y"]


def test_enabled_and_removed_like_pob() -> None:
    off = _gem("B", ' enabled="false"')
    groups = xmledit.skill_groups(
        _doc(
            _skills(
                f'<SkillSet id="1"><Skill active="true">{_gem("A")}</Skill>'
                f'<Skill enabled="true" removed="true">{off}'
                "</Skill></SkillSet>"
            )
        )
    )
    assert [(g.enabled, g.removed, g.gems[0].enabled) for g in groups] == [
        (True, False, True),
        (True, True, False),
    ]


def test_removed_group_is_never_the_target() -> None:
    xml = _doc(
        _skills(
            f'<SkillSet id="1"><Skill removed="true">{_gem("A")}</Skill>'
            f"<Skill>{_gem('A')}</Skill></SkillSet>"
        )
    )
    out = xmledit.apply_edits(xml, _edit("A", None, "B"))
    assert [len(g.gems) for g in xmledit.skill_groups(out)] == [1, 2]


def test_edit_already_in_the_build_changes_nothing() -> None:
    xml = _doc(_skills(f'<SkillSet id="1"><Skill>{_gem("A")}{_gem("B")}</Skill></SkillSet>'))
    assert xmledit.apply_edits(xml, _edit("A", None, "B")) == xml
    assert xmledit.apply_edits(xml, _edit("A", "Old", "B")) == xml
    with pytest.raises(EngineInputError, match="no gem 'Old'"):
        xmledit.apply_edits(xml, _edit("A", "Old", "C"))


def test_attribute_node_in_several_lists_moves_completely() -> None:
    lists = 'strNodes="5,5,6" dexNodes="" intNodes="5"'
    override = f"<Overrides><AttributeOverride {lists}/></Overrides>"
    tree = f'<Tree><Spec nodes="5,6">{override}</Spec></Tree>'
    assert xmledit.attribute_nodes(_doc(tree=tree)) == {5: "int", 6: "str"}
    out = xmledit.apply_edits(_doc(tree=tree), xmledit.BuildEdits(attributes={5: "dex"}))
    assert '<AttributeOverride strNodes="6" dexNodes="5" intNodes=""/>' in out


def test_non_ascii_text_keeps_offsets_right() -> None:
    before = "<Notes>立志成為 – ü</Notes>"
    xml = _doc(_skills(f'<SkillSet id="1"><Skill>{_gem("A")}</Skill></SkillSet>'), "", before)
    out = xmledit.apply_edits(xml, _edit("A", "A", "B"))
    assert out == xml.replace(_gem("A"), _gem("B"))


def test_from_json_refuses_too_many_edits() -> None:
    gem = {"group": 0, "anchor": "A", "replace": None, "gem_xml": _gem("B")}
    with pytest.raises(EngineInputError, match="too many gem edits"):
        xmledit.BuildEdits.from_json({"gems": [gem] * (xmledit.MAX_GEM_EDITS + 1)})
    many = {str(i): "int" for i in range(1, xmledit.MAX_ATTR_NODES + 2)}
    with pytest.raises(EngineInputError, match="too many attribute nodes"):
        xmledit.BuildEdits.from_json({"attributes": many})


def test_gem_already_there_gets_the_planned_level() -> None:
    old, new = _gem("B", ' level="1"'), _gem("B", ' level="20"')
    xml = _doc(_skills(f'<SkillSet id="1"><Skill>{_gem("A")}{old}</Skill></SkillSet>'))
    for replace in (None, "Gone"):
        edit = xmledit.GemEdit(0, "A", replace, new)
        assert xmledit.apply_edits(xml, xmledit.BuildEdits(gems=(edit,))) == xml.replace(old, new)


def test_replace_never_makes_a_second_copy() -> None:
    gems = _gem("A") + _gem("X") + _gem("Y")
    xml = _doc(_skills(f'<SkillSet id="1"><Skill>{gems}</Skill></SkillSet>'))
    with pytest.raises(EngineInputError, match="already has 'Y'"):
        xmledit.apply_edits(xml, _edit("A", "X", "Y"))


def test_replaced_anchor_is_found_by_the_new_gem() -> None:
    xml = _doc(_skills(f'<SkillSet id="1"><Skill>{_gem("A")}</Skill></SkillSet>'))
    done = xmledit.apply_edits(xml, _edit("A", "A", "B"))
    assert xmledit.apply_edits(done, _edit("A", "A", "B")) == done
    with pytest.raises(EngineInputError, match="no gem group holds"):
        xmledit.apply_edits(done, _edit("A", None, "B"))  # an added gem needs its anchor


def test_negative_group_uses_the_anchor() -> None:
    group = f"<Skill>{_gem('A')}</Skill>"
    xml = _doc(_skills(f'<SkillSet id="1">{group}{group}</SkillSet>'))
    out = xmledit.apply_edits(xml, _edit("A", None, "B", group=-1))
    assert [len(g.gems) for g in xmledit.skill_groups(out)] == [2, 1]


@pytest.mark.parametrize("key", ["\u00b2", "\u0663", "", "-1", " 5"])
def test_odd_node_keys_are_refused(key: str) -> None:
    with pytest.raises(EngineInputError, match="digit string"):
        xmledit.BuildEdits.from_json({"attributes": {key: "int"}})


def test_gem_already_there_keeps_its_pob_settings() -> None:
    own = ' skillStageCount="5" skillMinion="Wolf"'
    child = '<StatSetIndex grantedEffectId="x" index="2"/>'
    old = f'<Gem nameSpec="B" gemId="Metadata/B" level="1"{own}>{child}</Gem>'
    xml = _doc(_skills(f'<SkillSet id="1"><Skill>{_gem("A")}{old}</Skill></SkillSet>'))
    edit = xmledit.GemEdit(0, "A", None, _gem("B", ' level="20"'))
    out = xmledit.apply_edits(xml, xmledit.BuildEdits(gems=(edit,)))
    assert out == xml.replace('level="1"', 'level="20"')
    assert xmledit.apply_edits(out, xmledit.BuildEdits(gems=(edit,))) == out


def test_portable_gem_from_another_build() -> None:
    extra = ' level="20" skillStageCount="5" note="mine &amp; yours" skillMinionItemSet="3"'
    raw = f'<Gem nameSpec="B" gemId="Metadata/B"{extra}><StatSetIndex index="2"/></Gem>'
    theirs = _doc(_skills(f'<SkillSet id="1"><Skill>{raw}</Skill></SkillSet>'))
    tag = xmledit.portable_gem_xml(xmledit.skill_groups(theirs)[0].gems[0])
    assert tag == '<Gem nameSpec="B" gemId="Metadata/B" level="20" skillStageCount="5"/>'
    mine = _doc(_skills(f'<SkillSet id="1"><Skill>{_gem("A")}</Skill></SkillSet>'))
    edit = xmledit.GemEdit(0, "A", None, tag)
    assert tag in xmledit.apply_edits(mine, xmledit.BuildEdits(gems=(edit,)))
