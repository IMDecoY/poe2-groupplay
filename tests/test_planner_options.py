"""planner_options: Change merge rules, variant_change, Variant.edits in as_json."""

from __future__ import annotations

from poe2gp.planner_options import Change, Variant, merge, variant_change
from poe2gp.pob_engine.types import Swap
from poe2gp.pob_engine.xmledit import BuildEdits, GemEdit

GEM = GemEdit(group=0, anchor="A", replace=None, gem_xml='<Gem nameSpec="A"/>')
GEM2 = GemEdit(group=1, anchor="B", replace="A", gem_xml='<Gem nameSpec="B"/>')


def _variant(**kw: object) -> Variant:
    base: dict[str, object] = {"lever": "rolls", "slot": "Weapon 2", "title": "T", "key": "k"}
    base.update(kw)
    return Variant(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- bool


def test_change_bool() -> None:
    assert not Change()
    assert Change(swaps=(Swap(slot="s", item_text="i"),))
    assert Change(custom_mods=("+1",))
    assert Change(edits=BuildEdits(gems=(GEM,)))
    assert Change(tree={"alloc": [1], "dealloc": []})
    # an empty tree dict is not an edit: the engine's validate_tree drops it too
    assert not Change(tree={"alloc": [], "dealloc": []})


# --------------------------------------------------------------------------- swaps


def test_merge_swaps_later_wins_keeps_first_position() -> None:
    a = Change(swaps=(Swap(slot="A", item_text="a1"), Swap(slot="B", item_text="b1")))
    b = Change(swaps=(Swap(slot="A", item_text="a2"),))
    out = merge(a, b)
    assert [(s.slot, s.item_text) for s in out.swaps] == [("A", "a2"), ("B", "b1")]
    # a new slot is appended after the existing ones
    out2 = merge(a, Change(swaps=(Swap(slot="C", item_text="c"),)))
    assert [(s.slot, s.item_text) for s in out2.swaps] == [
        ("A", "a1"),
        ("B", "b1"),
        ("C", "c"),
    ]


def test_merge_inputs_unchanged() -> None:
    a = Change(
        swaps=(Swap(slot="A", item_text="a1"),),
        custom_mods=("+1",),
        edits=BuildEdits(gems=(GEM,)),
        tree={"alloc": [5], "dealloc": []},
    )
    b = Change(swaps=(Swap(slot="A", item_text="a2"),), tree={"dealloc": [5]})
    merge(a, b)
    assert a == Change(
        swaps=(Swap(slot="A", item_text="a1"),),
        custom_mods=("+1",),
        edits=BuildEdits(gems=(GEM,)),
        tree={"alloc": [5], "dealloc": []},
    )
    assert b == Change(swaps=(Swap(slot="A", item_text="a2"),), tree={"dealloc": [5]})


# --------------------------------------------------------------------------- mods


def test_merge_custom_mods_appended() -> None:
    out = merge(Change(custom_mods=("+1",)), Change(custom_mods=("+2",)))
    assert out.custom_mods == ("+1", "+2")


def test_merge_edits_appended_in_order() -> None:
    out = merge(Change(edits=BuildEdits(gems=(GEM,))), Change(edits=BuildEdits(gems=(GEM2,))))
    assert out.edits.gems == (GEM, GEM2)


# --------------------------------------------------------------------------- attributes


def test_merge_attributes_by_node_later_wins() -> None:
    a = BuildEdits(attributes={1: "str", 2: "str"})
    b = BuildEdits(attributes={2: "dex"})
    out = merge(Change(edits=a), Change(edits=b))
    assert out.edits.attributes == {1: "str", 2: "dex"}


# --------------------------------------------------------------------------- tree


def test_merge_tree_opposite_edit_cancels() -> None:
    out = merge(
        Change(tree={"alloc": [5], "dealloc": []}),
        Change(tree={"alloc": [], "dealloc": [5]}),
    )
    assert out.tree is None
    out2 = merge(
        Change(tree={"alloc": [5, 6], "dealloc": []}),
        Change(tree={"alloc": [], "dealloc": [5]}),
    )
    assert out2.tree == {"alloc": [6], "dealloc": []}
    out3 = merge(
        Change(tree={"alloc": [5], "dealloc": []}),
        Change(tree={"alloc": [7], "dealloc": []}),
    )
    assert out3.tree == {"alloc": [5, 7], "dealloc": []}


def test_merge_empty_changes() -> None:
    assert merge(Change(), Change()) == Change()


# --------------------------------------------------------------------------- variant_change


def test_variant_change() -> None:
    v = _variant(
        swaps=[Swap(slot="Weapon 2", item_text="x")],
        custom_mods=["+1"],
        tree={"alloc": [1]},
        edits=BuildEdits(gems=(GEM,)),
    )
    c = variant_change(v)
    assert c == Change(
        swaps=(Swap(slot="Weapon 2", item_text="x"),),
        custom_mods=("+1",),
        edits=BuildEdits(gems=(GEM,)),
        tree={"alloc": [1]},
    )
    assert variant_change(_variant()) == Change()


def test_variant_as_json_edits_only_when_present() -> None:
    v = _variant()
    assert "edits" not in v.as_json()
    v2 = _variant(edits=BuildEdits(gems=(GEM,)))
    assert v2.as_json()["edits"] == v2.edits.as_json()


def test_merge_tree_realloc_after_dealloc_cancels() -> None:
    out = merge(Change(tree={"dealloc": [5, 7]}), Change(tree={"alloc": [5, 8]}))
    assert out.tree == {"alloc": [8], "dealloc": [7]}
