"""Pasted-item card parsing and planner view helpers: hostile input, suffixes, edge cases."""

from __future__ import annotations

import time

import pytest

from poe2gp.web import planner_item
from poe2gp.web import planner_view as pv

RARE = """Item Class: Body Armours
Rarity: Rare
Doom Shell
Vile Robe
--------
Energy Shield: 412 (augmented)
Evasion Rating: 300
--------
Requires: Level 70
--------
Sockets: S S
--------
Item Level: 82
--------
+40% of Armour also applies to Lightning Damage (rune)
+12% to Fire Resistance (rune)
--------
+30 to maximum Mana (implicit)
--------
+59 to maximum Energy Shield (desecrated)
Immune to Chill (fractured)
+101 to maximum Life
15% increased Rarity of Items found
"""

HOSTILE = 6000 * " "


def _timed(text: str) -> object:
    start = time.perf_counter()
    card = planner_item.item_card(text)
    assert time.perf_counter() - start < 0.5
    return card


@pytest.mark.parametrize(
    "text",
    [
        # advanced-copy header line
        f"Item Class: Shields\nRarity: Unique\nX\nY\n--------\n{{{HOSTILE}x\n+1 to Life\n",
        f"Item Class: Shields\nRarity: Unique\nX\nY\n--------\n{{{HOSTILE}}}x\n+1 to Life\n",
        f"Item Class: Shields\nRarity: Unique\nX\nY\n--------\n{{ Unique Modifier }}\n{HOSTILE}x\n",
        # ordinary block line and property line
        f"Item Class: Shields\nRarity: Rare\nX\nY\n--------\n+{HOSTILE}1 to Life\n",
        f"Item Class: Shields\nRarity: Rare\nX\nY\n--------\nArmour:{HOSTILE}x\n",
        f"Item Class: Shields\nRarity: Rare\nX\nY\n--------\nArmour{HOSTILE}: 5\n",
        f"Rarity: Rare\nX\n{HOSTILE}Y\nImplicits: 0\n{{range:0.5}}(1-{HOSTILE}2)x\n",
        "Item Class: Gloves\n" + "{" * 6000 + "\nRarity: Rare\n",
        "Rarity: UNIQUE\nX\nY\nImplicits: 1\n" + "{tags:" * 2000 + "x\n",
        "Item Class: " + HOSTILE + "\nRarity: Rare\nA\nB\n",
        "\n".join(["{" + HOSTILE + "}"] * 120),
    ],
)
def test_hostile_lines_parse_quickly(text: str) -> None:
    _timed(text)
    start = time.perf_counter()
    pv.slot_from_text(text, ["Weapon 1"])
    assert time.perf_counter() - start < 0.5


def test_long_lines_are_clipped() -> None:
    card = planner_item.item_card("Rarity: Rare\nName\nBase\n--------\n" + "a" * 5000)
    assert card is not None
    for key in ("explicits", "implicits", "notes", "runes"):
        assert all(len(line) <= planner_item.MAX_LINE_CHARS + 1 for line in card[key])


def test_plain_copy_suffixes_decide_the_block() -> None:  # V2
    card = planner_item.item_card(RARE)
    assert card is not None
    assert card["runes"] == [
        "+40% of Armour also applies to Lightning Damage",
        "+12% to Fire Resistance",
    ]
    assert card["implicits"] == ["+30 to maximum Mana"]
    assert "+59 to maximum Energy Shield (desecrated)" in card["explicits"]
    assert "Immune to Chill (fractured)" in card["explicits"]
    assert "+101 to maximum Life" in card["explicits"]
    assert not any(
        "(rune)" in m or "(implicit)" in m for m in card["explicits"] + card["implicits"]
    )


def test_plain_copy_without_suffixes_uses_block_position() -> None:
    text = "Rarity: Rare\nA\nB\n--------\n+30 to maximum Mana\n--------\n+101 to maximum Life\n"
    card = planner_item.item_card(text)
    assert card is not None
    assert card["implicits"] == ["+30 to maximum Mana"]
    assert card["explicits"] == ["+101 to maximum Life"]


def test_property_lines_become_notes() -> None:  # V3
    card = planner_item.item_card(RARE)
    assert card is not None
    assert "Evasion Rating: 300" in card["notes"]
    assert "Energy Shield: 412 (augmented)" in card["notes"]
    svalinn = planner_item.item_card(
        "Item Class: Shields\nRarity: Rare\nA\nB\n--------\nBlock chance: 26%\n"
        "Armour: 691\nRunic Ward: 92\nSpirit: 30\nEnergy Shield: 5\n--------\n+1 to Life\n"
    )
    assert svalinn is not None
    for note in ("Block chance: 26%", "Armour: 691", "Runic Ward: 92", "Spirit: 30"):
        assert note in svalinn["notes"]


def test_immune_stat_with_target() -> None:  # V4
    stats = {"ChaosMaximumHitTaken": None, "PhysicalMaximumHitTaken": 5000.0}
    at_least = [{"stat": "ChaosMaximumHitTaken", "op": ">=", "value": 9000.0, "label": ""}]
    at_most = [{"stat": "ChaosMaximumHitTaken", "op": "<=", "value": 9000.0, "label": ""}]
    key = (("ChaosMaximumHitTaken", "Chaos"),)
    assert pv.size_bars(stats, None, at_least, key)[0]["status"] == "ok"
    assert pv.size_bars(stats, None, at_most, key)[0]["status"] == "missing"


def test_missing_stat_is_a_dash_not_immune() -> None:  # V5, V7
    rows, _ = pv.result_rows(
        {"Life": 100.0}, {"Life": 150.0, "ChaosMaximumHitTaken": None, "Mana": 5.0}, []
    )
    life = next(r for r in rows if r["stat"] == "Life")
    assert life["word"] == "better"
    _, other = pv.result_rows({"Life": 1.0}, {"Life": 1.0, "Mana": 5.0}, [])
    mana = next(r for r in other if r["stat"] == "Mana")
    assert mana["before"] == "—" and mana["after"] == "5"
    _, other = pv.result_rows({"Mana": None}, {"Mana": 5.0}, [])
    assert other[0]["before"] == "immune"  # present and None


def test_negative_goal_resistance_is_not_clamped() -> None:  # V6
    stats = {"LightningResist": 30.0, "LightningResistMax": 75.0}
    goal = {"LightningResist": -80.0, "LightningResistMax": 75.0}
    bars = pv.res_bars(stats, goal, [], 10)
    light = next(b for b in bars if b["key"] == "LightningResist")
    goal_marker = next(m for m in light["markers"] if m["kind"] == "goal")
    assert goal_marker["x"] > 0  # clamped markers sit at exactly 0
