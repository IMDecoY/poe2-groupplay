"""Parser tests for poe.ninja character pages (fixture: ninja_character_snap.md)."""

from __future__ import annotations

from pathlib import Path

from poe2gp.research.catalog import load_catalog
from poe2gp.research.ninja_char import (
    CharacterSnapshot,
    parse_character_page,
    unique_icons_from_catalog,
)

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "research" / "ninja_character_snap.md"
URL = "https://poe.ninja/poe2/builds/conquerorsofwraeclast/character/Snap-5863/Snap_help"


def _markdown() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def test_parse_fixture_identity() -> None:
    snap = parse_character_page(_markdown(), URL)
    assert snap is not None
    assert snap.level == 97
    assert snap.ascendancy == "Blood Mage"
    assert snap.name == "Snap_help"
    assert snap.account == "Snap-5863"


def test_parse_fixture_skill_groups() -> None:
    snap = parse_character_page(_markdown(), URL)
    assert snap is not None
    groups = {group.gem: group for group in snap.skills}
    weakness = groups["Elemental Weakness"]
    assert weakness.level == "18"
    assert weakness.supports == (
        "Focused Curse",
        "Cursed Ground",
        "Heightened Curse",
        "Magnified Area II",
    )
    vulnerability = groups["Vulnerability"]
    assert vulnerability.level == "19 / 20"


def test_parse_fixture_main_skills() -> None:
    snap = parse_character_page(_markdown(), URL)
    assert snap is not None
    assert snap.main_skills == ("Bonestorm", "Bone Cage")


def test_parse_fixture_keystones_and_nodes() -> None:
    snap = parse_character_page(_markdown(), URL)
    assert snap is not None
    assert "Whispers of Doom" in snap.keystones
    assert "Crimson Power" in snap.ascendancy_nodes


def test_parse_fixture_stats() -> None:
    snap = parse_character_page(_markdown(), URL)
    assert snap is not None
    assert snap.stats["life"] == "9,326"
    assert snap.stats["energy_shield"] == "593"
    assert snap.stats["mana"] == "855"
    assert snap.stats["spirit"] == "206"
    assert snap.stats["resistances"] == "75% / 39% / 3% / 15%"
    assert snap.stats["movement_speed"] == "94%"


def test_uniques_with_catalog_icons() -> None:
    icons = unique_icons_from_catalog(load_catalog())
    snap = parse_character_page(_markdown(), URL, unique_icons=icons)
    assert snap is not None
    assert "Guiding Palm of the Heart" in snap.uniques
    assert "Darkness Enthroned" in snap.uniques
    assert "Kaom's Roots" in snap.uniques  # its icon is in the catalog since the 1.0.1 refresh
    assert "Kaoms Roots" not in snap.uniques_unmatched


def test_uniques_all_unmatched_without_icons() -> None:
    snap = parse_character_page(_markdown(), URL, unique_icons={})
    assert snap is not None
    assert snap.uniques == ()
    assert "Kaoms Roots" in snap.uniques_unmatched
    assert "The Hallowed Monarch" in snap.uniques_unmatched


def test_parse_non_character_page() -> None:
    assert parse_character_page("no character here", URL) is None


def test_round_trip() -> None:
    snap = parse_character_page(_markdown(), URL)
    assert snap is not None
    assert CharacterSnapshot.from_dict(snap.to_dict()) == snap


def test_stats_drop_markdown_escapes() -> None:
    page = "Level 98 Tactician\nResistances\n14% / \\-14% / \\-50% / 57%\n"
    url = "https://poe.ninja/poe2/builds/x/character/a-1/B"
    snap = parse_character_page(page, url)
    assert snap is not None
    assert snap.stats["resistances"] == "14% / -14% / -50% / 57%"
