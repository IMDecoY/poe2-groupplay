"""H1: rare items collapse into one "Rare <base>" row per (slot, base_type) on the build page."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient

from poe2gp import db, gear_view, kb

LIFE = "+# to maximum Life"


def _rare(
    name: str,
    *,
    slot: str = "Ring 1",
    base_type: str | None = "Ring",
    seen_in: int = 1,
    priority: str = "optional",
    explicits: tuple[str, ...] = (LIFE,),
    implicits: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "slot": slot,
        "item_name": name,
        "kind": "rare",
        "base_type": base_type,
        "priority": priority,
        "seen_in": seen_in,
        "mods_json": json.dumps({"implicits": list(implicits), "explicits": list(explicits)}),
    }


def _conn(client: TestClient) -> sqlite3.Connection:
    return db.connect(client.app.state.settings.db_path)  # type: ignore[attr-defined]


@pytest.fixture
def league_id(member_client: TestClient) -> int:
    conn = _conn(member_client)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?, ?, ?, ?, ?)",
            ("rites", "Forbidden Rites", "current", "rites-league", "RitesTrade"),
        )
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def _build(client: TestClient, league_id: int, **fields: Any) -> int:
    conn = _conn(client)
    try:
        return kb.create_build(
            conn,
            league_id,
            **{
                "name": "Rare Build",
                "role": "carry",
                "confidence": 0.5,
                "group_score": 0.5,
                "status": "active",
                **fields,
            },
        )
    finally:
        conn.close()


# ----------------------------------------------------------------------------- helper: collapse


def test_three_rares_same_slot_base_collapse_to_one_row() -> None:
    rows = gear_view.collapse_rare_items(
        [_rare("Spirit Keep"), _rare("Dire Coat"), _rare("Bone Ring")], pob_count=3
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["item_name"] == "Rare Ring" and row["kind"] == "rare"
    assert row["seen_in"] == 3  # summed across members
    assert row["member_count"] == 3
    assert {"mod": "+# to maximum Life", "count": 3} in row["common_mods"]


def test_mod_patterns_counted_across_members_most_frequent_first() -> None:
    items = [
        _rare("A", explicits=("+20 to maximum Life", "+10 to all Attributes")),
        _rare("B", explicits=("+35 to maximum Life", "+12 to all Attributes")),
        _rare("C", explicits=("+50 to maximum Life",)),
    ]
    rows = gear_view.collapse_rare_items(items, pob_count=3)
    mods = rows[0]["common_mods"]
    assert mods[0] == {"mod": "+# to maximum Life", "count": 3}
    assert mods[1] == {"mod": "+# to all Attributes", "count": 2}


def test_mod_summary_ignores_implicits() -> None:
    items = [
        _rare("A", explicits=("+20 to maximum Life",), implicits=("+5% to cold resistance",)),
        _rare("B", explicits=("+35 to maximum Life",), implicits=("+7 to Dexterity",)),
    ]
    rows = gear_view.collapse_rare_items(items, pob_count=3)
    mods = [m["mod"] for m in rows[0]["common_mods"]]
    assert mods == ["+# to maximum Life"]


def test_mod_summary_capped_at_eight_lines() -> None:
    # 11 distinct explicit lines, each normalising to a different pattern -> cap of 8.
    # The pattern of "+N to X" keeps X distinct, so the numbers must vary per stat.
    stats = ("Armour", "Evasion", "Energy Shield", "Life", "Mana", "Accuracy", "Damage", "Crit")
    members = [_rare(f"R{n}", explicits=(f"+{n} to {s}",)) for n, s in enumerate(stats)]
    members += [_rare("X", explicits=("+1 to all Attributes", "+2 to Strength"))] * 4
    rows = gear_view.collapse_rare_items(members, pob_count=3)
    assert len(rows[0]["common_mods"]) == 8
    top = rows[0]["common_mods"][0]
    assert top["count"] == 4  # the most frequent pattern leads
    assert rows[0]["common_mods"][0]["mod"] in {"+# to all Attributes", "+# to Strength"}


def test_normalise_mod_replaces_numbers_and_ranges() -> None:
    assert gear_view.normalise_mod("Adds 3 to 7 fire damage") == "Adds # to # fire damage"
    assert gear_view.normalise_mod("+12.5% to cold resistance") == "+#% to cold resistance"
    assert gear_view.normalise_mod("+(20—40) to maximum Life") == "+(#—#) to maximum Life"


def test_uniques_and_non_rares_untouched() -> None:
    items = gear_view.collapse_rare_items(
        [
            {
                "slot": "Belt",
                "item_name": "Headhunter",
                "kind": "unique",
                "base_type": "Heavy Belt",
                "seen_in": 1,
            },
            {"slot": "Amulet", "item_name": "Plain Amulet", "kind": "normal", "seen_in": 1},
        ],
        pob_count=3,
    )
    assert [i["item_name"] for i in items] == ["Headhunter", "Plain Amulet"]


def test_different_bases_stay_separate() -> None:
    rows = gear_view.collapse_rare_items(
        [_rare("A", base_type="Ring"), _rare("B", base_type="Amulet")], pob_count=3
    )
    assert [r["item_name"] for r in rows] == ["Rare Ring", "Rare Amulet"]


def test_missing_base_type_becomes_rare_item() -> None:
    rows = gear_view.collapse_rare_items(
        [_rare("A", base_type=None), _rare("B", base_type=None)], pob_count=3
    )
    assert len(rows) == 1 and rows[0]["item_name"] == "Rare item"


def test_priority_rule() -> None:
    # seen_in * 2 >= pob_count -> core
    rows = gear_view.collapse_rare_items(
        [_rare("A", seen_in=2), _rare("B", seen_in=1)], pob_count=3
    )
    assert rows[0]["seen_in"] == 3 and rows[0]["priority"] == "core"
    # 1 seen of 3 PoBs -> optional
    rows = gear_view.collapse_rare_items([_rare("A", seen_in=1)], pob_count=3)
    assert rows[0]["priority"] == "optional"
    # boundary: 1 of 2 PoBs -> core (members keep their own seen_in, no doubling)
    rows = gear_view.collapse_rare_items(
        [_rare("A", slot="Belt", seen_in=1), _rare("B", slot="Belt", seen_in=1)], pob_count=2
    )
    assert rows[0]["seen_in"] == 2 and rows[0]["priority"] == "core"


def test_priority_without_pob_count_keeps_best_member() -> None:
    rows = gear_view.collapse_rare_items(
        [_rare("A", priority="optional"), _rare("B", priority="core")], pob_count=0
    )
    assert rows[0]["priority"] == "core"
    rows = gear_view.collapse_rare_items(
        [_rare("A", priority="optional"), _rare("B", priority="optional")], pob_count=0
    )
    assert rows[0]["priority"] == "optional"


def test_collapse_keeps_slot_order_and_non_rare_rows() -> None:
    ordered = gear_view.sort_items(
        [
            {"slot": "Ring 1", "item_name": "Spirit Keep", "kind": "rare", "base_type": "Ring"},
            {"slot": "Belt", "item_name": "Headhunter", "kind": "unique"},
            {"slot": "Ring 1", "item_name": "Dire Coat", "kind": "rare", "base_type": "Ring"},
        ]
    )
    rows = gear_view.collapse_rare_items(ordered, pob_count=3)
    assert [r["item_name"] for r in rows] == ["Headhunter", "Rare Ring"]  # belt (rank 6) first


def test_rare_row_card_summary_and_footer() -> None:
    rows = gear_view.collapse_rare_items(
        [_rare("A", seen_in=1), _rare("B", seen_in=1), _rare("C", seen_in=1)], pob_count=0
    )
    card = gear_view.rare_row_card(rows[0])
    assert card["name"] == "Rare Ring" and card["rarity"] == "rare"
    assert card["explicits"] == ["+# to maximum Life (in 3 of 3)"]
    assert card["foot"] == "from 3 PoB rares"
    assert card["origin"] == "rare_summary"
    single = gear_view.collapse_rare_items([_rare("A", seen_in=1)], pob_count=0)
    assert gear_view.rare_row_card(single[0])["foot"] == "from 1 PoB rare"


# ----------------------------------------------------------------------------- build page


def test_build_page_shows_collapsed_rare_rows(member_client: TestClient, league_id: int) -> None:
    bid = _build(member_client, league_id, pob_url="https://pobb.in/abc123")
    conn = _conn(member_client)
    try:
        kb.add_build_items(
            conn,
            bid,
            [
                _rare("Spirit Keep", seen_in=1),
                _rare("Dire Coat", seen_in=1),
                _rare("Bone Ring", seen_in=1),
                {
                    "slot": "Belt",
                    "item_name": "Headhunter",
                    "kind": "unique",
                    "base_type": "Heavy Belt",
                    "seen_in": 1,
                },
            ],
        )
        conn.execute("UPDATE builds SET pob_count = 3 WHERE id = ?", (bid,))
    finally:
        conn.close()
    page = member_client.get(f"/l/rites/builds/{bid}").text
    sheet = page[page.index('<h2 id="h-items">') :]
    assert "Rare Ring" in sheet
    assert "in 3 of 3 PoBs" in sheet  # seen_in summed
    assert "+# to maximum Life (in 3 of 3)" in sheet
    assert "Common mods" in sheet and "from 3 PoB rares" in sheet
    # one random rare name is gone; the unique is untouched
    assert "Spirit Keep" not in sheet and "Headhunter" in sheet
    # trade link searches the base type, poe2db links the base
    assert "pathofexile.com/trade2/search/poe2/RitesTrade" in sheet
    assert "poe2db.tw/us/Ring" in sheet
    # rarity colour = rare
    assert "rarity-rare" in sheet
