"""G2: normalize_class_fields cleans combined class/ascendancy values (poe2gp.research.classes)."""

from __future__ import annotations

from poe2gp.research.classes import class_ascendancy_map, normalize_class_fields


def test_map_loads_from_bundled_trees() -> None:
    merged = class_ascendancy_map()
    assert "Tactician" in merged["Mercenary"]
    assert "Lich" in merged["Witch"]


def test_combined_classes_become_one_class() -> None:
    assert normalize_class_fields(None, "Mercenary/Warrior") == ("Mercenary", None)
    assert normalize_class_fields("", "Mercenary/Warrior") == ("Mercenary", None)


def test_single_ascendancy_gets_its_class() -> None:
    assert normalize_class_fields(None, "Tactician") == ("Mercenary", "Tactician")
    # canonical casing
    assert normalize_class_fields(None, "tactician") == ("Mercenary", "Tactician")


def test_first_known_ascendancy_of_several_wins() -> None:
    assert normalize_class_fields(None, "tactician / Witchhunter") == (
        "Mercenary",
        "Tactician",
    )


def test_known_ascendancy_keeps_given_class() -> None:
    assert normalize_class_fields("Witch", "Lich") == ("Witch", "Lich")


def test_unknown_single_value_kept() -> None:
    assert normalize_class_fields(None, "Foo") == (None, "Foo")
    assert normalize_class_fields("Bard", "Foo") == ("Bard", "Foo")


def test_several_unknown_parts_cleared() -> None:
    assert normalize_class_fields(None, "Foo/Bar") == (None, None)


def test_class_name_with_separators_keeps_first_known_class() -> None:
    assert normalize_class_fields("Monk/Huntress", None) == ("Monk", None)
    assert normalize_class_fields("Foo/Bar", None) == ("Foo/Bar", None)


def test_class_name_filled_from_ascendancy_parts() -> None:
    # a known class in the ascendancy field fills an empty class name
    assert normalize_class_fields(None, "Monk") == ("Monk", None)
    # an existing class name is never overwritten
    assert normalize_class_fields("Witch", "Lich") == ("Witch", "Lich")


def test_none_and_empty_passthrough() -> None:
    assert normalize_class_fields(None, None) == (None, None)
    assert normalize_class_fields("", "") == (None, None)


def test_idempotent() -> None:
    once = normalize_class_fields(None, "Mercenary/Warrior")
    assert normalize_class_fields(*once) == once
