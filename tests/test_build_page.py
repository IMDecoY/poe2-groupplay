"""Build detail page (T33 / U5): header, paperdoll, gems, tree, folds."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient

from poe2gp import build_view, db, gear_view, kb, tree
from poe2gp.research.catalog import Catalog, CatalogEntry

CATALOG = Catalog(
    [
        CatalogEntry(
            kind="unique",
            name="Headhunter",
            base_type="Heavy Belt",
            icon="Art/Headhunter.webp",
            implicits=(),
            explicits=("+(60—100) to maximum Life",),
            url="https://poe2db.tw/us/Headhunter",
        ),
        CatalogEntry(kind="base", name="Breach Ring", icon="Art/BreachRing.webp"),
    ]
)


@pytest.fixture(autouse=True)
def fake_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gear_view, "get_catalog", lambda: CATALOG)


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


def _ref(**over: Any) -> dict[str, Any]:
    ref: dict[str, Any] = {
        "url": "https://pobb.in/abc123",
        "level": 94,
        "class_name": "Huntress",
        "ascendancy": "Ritualist",
        "game_version": "0.5",
        "tree_version": "0_5",
        "tree_nodes": [],
        "items": [
            {
                "slot": "Belt",
                "name": "Headhunter",
                "base_type": "Heavy Belt",
                "rarity": "unique",
                "implicits": [],
                "explicits": ["+17 to all Attributes"],
            },
            {
                "slot": "Ring 1",
                "name": "Grim Hold",
                "base_type": "Breach Ring",
                "rarity": "rare",
                "implicits": [],
                "explicits": ["+50 to maximum Life"],
            },
            {
                "slot": "Charm 1",
                "name": "Silver Charm of X",
                "base_type": "Silver Charm",
                "rarity": "magic",
                "implicits": [],
                "explicits": ["Used when you Freeze"],
            },
        ],
        "skill_groups": [
            {"slot": None, "enabled": True, "gems": ["Spark", "Reach", "Expanse"]},
            {"slot": None, "enabled": True, "gems": ["Rake", "Heft"]},
        ],
        "main_skill": "Rake",
    }
    ref.update(over)
    return ref


def _make(client: TestClient, league_id: int, ref: dict[str, Any] | None, **fields: Any) -> int:
    conn = _conn(client)
    try:
        bid = kb.create_build(
            conn,
            league_id,
            **{
                "name": "Doll Build",
                "class_name": "Huntress",
                "ascendancy": "Ritualist",
                "role": "aurabot",
                "budget_tier": "mid",
                "party_size_min": 2,
                "party_size_max": 4,
                "confidence": 0.6,
                "group_score": 0.7,
                "status": "active",
                "summary": "Buff the carry.",
                **fields,
            },
        )
        conn.execute("UPDATE builds SET pob_count = 3 WHERE id = ?", (bid,))
        if ref is not None:
            kb.set_build_ref_pob(conn, bid, ref, replace=True)
        return bid
    finally:
        conn.close()


def test_page_with_ref_pob_renders_doll(member_client: TestClient, league_id: int) -> None:
    bid = _make(member_client, league_id, _ref())
    page = member_client.get(f"/l/rites/builds/{bid}").text
    # header
    assert "Huntress › Ritualist" in page and "role-aurabot" in page
    assert "Level 94" in page and "2-4 players" in page and "3 PoBs" in page
    assert "Confidence 0.60, group score 0.70" in page
    # doll: fixed slots, icons, rarity frames, cards with actual rolls
    for key in ("s-w1", "s-helm", "s-body", "s-ring1", "s-belt", "s-boots"):
        assert f"slot {key}" in page
    assert 'src="/icons/' in page and 'alt="Headhunter"' in page and 'loading="lazy"' in page
    assert "slot s-belt filled r-unique" in page and "slot s-ring1 filled r-rare" in page
    assert "+17 to all Attributes" in page and "from PoB (actual rolls)" in page
    assert re.search(r'<img class="slot-icon"[^>]* width="\d+" height="\d+"', page)
    assert "Charms" in page and "slot s-charm filled r-magic" in page
    # no swap items -> no toggle; ref PoB has no tree nodes -> no tree section
    assert "swap-toggle" not in page
    assert 'id="h-tree"' not in page
    # gem groups: main skill highlighted, supports linked to poe2db
    assert "gem-card is-main" in page and "https://poe2db.tw/us/Heft" in page
    assert "No PoB yet" not in page


def test_swap_toggle_only_with_swap_items(member_client: TestClient, league_id: int) -> None:
    ref = _ref()
    ref["items"].append(
        {
            "slot": "Weapon 1 Swap",
            "name": "Saitha's Spear",
            "base_type": "Barbed Spear",
            "rarity": "unique",
            "implicits": [],
            "explicits": ["x"],
        }
    )
    bid = _make(member_client, league_id, ref)
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert 'id="swap-toggle"' in page and 'for="swap-toggle"' in page
    assert "slot s-w1 set-swap filled" in page and "slot s-w1 set-main empty" in page


def test_page_without_ref_pob_falls_back(member_client: TestClient, league_id: int) -> None:
    bid = _make(member_client, league_id, None)
    conn = _conn(member_client)
    try:
        kb.set_build_items(
            conn,
            bid,
            [
                {"slot": "Belt", "item_name": "Headhunter", "kind": "unique", "priority": "core"},
                {"slot": "Ring", "item_name": "Some Rare", "kind": "rare"},
            ],
        )
        kb.set_build_skills(conn, bid, [{"skill_name": "Spark"}])
    finally:
        conn.close()
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert "No PoB yet" in page and "import one below" in page
    assert "slot s-belt filled r-unique" in page and "slot s-helm empty" in page
    assert "Rare item" in page  # collapsed rare row in the table
    assert "slot s-ring1 empty" in page  # rares do not go on the fallback doll
    assert "Spark" in page and "gem-card is-main" in page
    assert 'id="h-tree"' not in page and "swap-toggle" not in page


def test_tree_section_and_version_fallback(member_client: TestClient, league_id: int) -> None:
    nodes = [n[0] for n in tree.load_compact("0_5")["nodes"]][:5]
    bid = _make(member_client, league_id, _ref(tree_nodes=nodes))
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert 'id="h-tree"' in page and 'class="passive-tree"' in page
    assert 'data-version="0_5"' in page and "tree shown with" not in page
    # a version without data falls back to the newest bundled tree and says so
    bid2 = _make(member_client, league_id, _ref(tree_nodes=nodes, tree_version="0_9"), name="B2")
    page2 = member_client.get(f"/l/rites/builds/{bid2}").text
    newest = build_view.available_tree_versions()[0]
    assert f'data-version="{newest}"' in page2
    assert f"tree shown with {newest.replace('_', '.')} data" in page2


def test_folds_import_and_sources(member_client: TestClient, league_id: int) -> None:
    bid = _make(member_client, league_id, _ref())
    page = member_client.get(f"/l/rites/builds/{bid}").text
    imp = re.search(r'<details class="[^"]*import-fold"[^>]*>', page)
    assert imp and " open" not in imp.group(0)
    src = re.search(r'<details class="[^"]*sources-fold"[^>]*>', page)
    assert src and " open" not in src.group(0)
    assert "Sources <span" in page and "(0)" in page
    assert 'name="csrf_token"' in page and f"/builds/{bid}/import-pob" in page
    # the import flow's notice opens the details
    ok = member_client.get(f"/l/rites/builds/{bid}?imp_items=2&imp_skills=1").text
    assert re.search(r'<details class="[^"]*import-fold"[^>]*\sopen', ok)
    assert "PoB imported: 2 item(s)" in ok


def test_old_features_survive(
    member_client: TestClient, admin_client: TestClient, league_id: int
) -> None:
    conn = _conn(member_client)
    try:
        bid = _make(member_client, league_id, _ref(), pob_url="https://pobb.in/abc123")
        kb.set_build_skills(conn, bid, [{"skill_name": "Spark"}])
        kb.set_build_items(
            conn, bid, [{"slot": "Belt", "item_name": "Headhunter", "kind": "unique", "seen_in": 2}]
        )
    finally:
        conn.close()
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert "Find players on poe.ninja" in page and "https://pobb.in/abc123" in page
    assert "in 2 of 3 PoBs" in page and "What other PoBs use" in page
    assert "trade2/search/poe2/RitesTrade" in page and "poe2db.tw/us/Headhunter" in page
    assert "Trade search" in page
    assert f"/builds/{bid}/edit" not in page  # members do not see Edit
    admin_page = admin_client.get(f"/l/rites/builds/{bid}").text
    assert f"/l/rites/builds/{bid}/edit" in admin_page


def test_empty_notes_hidden(member_client: TestClient, league_id: int) -> None:
    bid = _make(
        member_client,
        league_id,
        _ref(),
        summary=None,
        playstyle=None,
        party_size_min=None,
        party_size_max=None,
    )
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert 'id="h-notes"' not in page and "any party size" in page


def test_slot_key_mapping() -> None:
    assert build_view.slot_key("Weapon 1 Swap") == ("w1", True, None)
    assert build_view.slot_key("Weapon 2")[0] == "w2"
    assert build_view.slot_key("Ring 3") == ("ring", False, 3)
    assert build_view.slot_key("Body Armour")[0] == "body"
    assert build_view.slot_key("Jewel 1234") == ("jewel", False, 1234)
    assert build_view.slot_key("nonsense") is None and build_view.slot_key(None) is None


@pytest.mark.parametrize(
    "bad",
    [
        {"items": ["x"]},
        {"items": {"slot": "Belt"}},
        {"items": [{"slot": 5, "name": "Headhunter"}]},
        {"items": [None, {"slot": "Belt", "name": "Headhunter", "explicits": "oops"}]},
        {"items": [{"slot": "Belt", "name": "Headhunter", "implicits": [None, 3]}]},
        {"skill_groups": [None, "x"]},
        {"skill_groups": {"gems": ["Spark"]}},
        {"skill_groups": [{"gems": "Spark"}, {"gems": [None, 4]}, {"slot": 7, "gems": ["Spark"]}]},
        {"tree_nodes": "1,2,3"},
        {"tree_nodes": [True, None, "5"]},
        {"main_skill": 5},
    ],
)
def test_malformed_ref_pob_does_not_500(
    member_client: TestClient, league_id: int, bad: dict[str, Any]
) -> None:
    bid = _make(member_client, league_id, _ref(**bad))
    resp = member_client.get(f"/l/rites/builds/{bid}")
    assert resp.status_code == 200
    assert "Doll Build" in resp.text


def _stance_claim(
    client: TestClient, league_id: int, bid: int, stance: str | None, quote: str, verified: float
) -> None:
    conn = _conn(client)
    try:
        sid = kb.upsert_source(
            conn, url=f"https://ex.com/{abs(hash(quote))}", kind="youtube", title="Boostmatch vid"
        )
        kb.add_claim(
            conn,
            source_id=sid,
            league_id=league_id,
            entity_type="build",
            entity_id=bid,
            quote=quote,
            quote_verified=verified,
            data={"stance": stance} if stance else {},
        )
    finally:
        conn.close()


def test_stance_warning_and_badge(member_client: TestClient, league_id: int) -> None:
    bid = _make(member_client, league_id, _ref())
    _stance_claim(member_client, league_id, bid, "neutral", "plain mention", 1.0)
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert "Sources say this build" not in page and "badge-stance" not in page
    _stance_claim(member_client, league_id, bid, "nerfed", "The rarity bot fantasy is over", 1.0)
    _stance_claim(member_client, league_id, bid, "outdated", "old meta, gone", 1.0)
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert "Sources say this build was nerfed" in page
    assert "The rarity bot fantasy is over" in page and "Boostmatch vid" in page
    assert "do not count toward confidence" in page
    assert 'badge-stance badge-stance-nerfed">nerfed<' in page
    assert 'badge-stance badge-stance-outdated">outdated<' in page
    # header comes before the character grid
    assert page.index("Sources say this build") < page.index('class="char-grid"')


def test_stance_outdated_only_and_unverified_quote(
    member_client: TestClient, league_id: int
) -> None:
    bid = _make(member_client, league_id, _ref())
    _stance_claim(member_client, league_id, bid, "outdated", "unverified outdated", 0.0)
    assert "Sources say this build" not in member_client.get(f"/l/rites/builds/{bid}").text
    _stance_claim(member_client, league_id, bid, "outdated", "verified outdated", 1.0)
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert "Sources say this build is outdated" in page


def test_stance_quote_is_escaped(member_client: TestClient, league_id: int) -> None:
    bid = _make(member_client, league_id, _ref())
    _stance_claim(member_client, league_id, bid, "nerfed", "<script>alert(1)</script>", 1.0)
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_builds_list_first_skill_ignores_pob_origin(
    member_client: TestClient, league_id: int
) -> None:
    from poe2gp.web.builds_routes import _first_skill

    bid = _make(member_client, league_id, None)
    other = _make(member_client, league_id, None, name="Other")
    conn = _conn(member_client)
    try:
        kb.add_build_skills(conn, bid, [{"skill_name": "Comet"}], origin="pob")
        kb.add_build_skills(conn, bid, [{"skill_name": "Ice Shot"}])
        kb.add_build_skills(conn, other, [{"skill_name": "Spark"}], origin="pob")
        assert _first_skill(conn, league_id) == {bid: "Ice Shot"}
    finally:
        conn.close()


def test_plain_gem_groups_main_is_first_text_skill() -> None:
    skills = [
        {"skill_name": "Comet", "origin": "pob"},
        {"skill_name": "Ice Shot", "origin": "text"},
        {"skill_name": "Spark", "origin": "import"},
    ]
    groups = build_view.plain_gem_groups(skills)
    assert [(g["skill"], g["main"]) for g in groups] == [
        ("Comet", False),
        ("Ice Shot", True),
        ("Spark", False),
    ]
    assert not any(g["main"] for g in build_view.plain_gem_groups(skills[:1]))


def test_character_links_render(member_client: TestClient, league_id: int) -> None:
    conn = _conn(member_client)
    try:
        bid = _make(member_client, league_id, None)
        assert kb.add_character_urls(
            conn,
            bid,
            [
                "https://poe.ninja/poe2/characters/Spark%20Aurabot",
                "https://poe.ninja/poe2/characters/x",
            ],
        )
    finally:
        conn.close()
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert "Example characters (poe.ninja)" in page
    assert 'target="_blank" rel="noopener noreferrer"' in page
    assert "Spark Aurabot" in page  # URL-decoded last path segment
    assert "https://poe.ninja/poe2/characters/Spark%20Aurabot" in page


def test_char_link_name_drops_fragment() -> None:
    from poe2gp.web.builds_routes import _char_links

    url = (
        "https://poe.ninja/poe2/builds/conquerorsofwraeclast/character/"
        "itsmitchyo-1500/Mitch_help#i=5&search=name%3D_help"
    )
    assert _char_links([url]) == [{"url": url, "name": "Mitch_help"}]


SNAP_CHAR: dict[str, Any] = {
    "url": "https://poe.ninja/poe2/builds/rites/character/acct/Snap_help",
    "name": "Snap_help",
    "account": "acct",
    "level": 97,
    "ascendancy": "Blood Mage",
    "main_skills": ["Bonestorm", "Bone Cage"],
    "skills": [
        {
            "gem": "Elemental Weakness",
            "level": "20",
            "supports": ["Focused Curse", "Cursed Ground"],
        },
        {"gem": "Bonestorm", "level": "20", "supports": []},
    ],
    "keystones": ["Whispers of Doom"],
    "ascendancy_nodes": ["Crimson Power"],
    "uniques": ["Guiding Palm of the Heart"],
    "uniques_unmatched": ["Kaoms Roots"],
    "stats": {
        "life": "9,326",
        "energy_shield": "0",
        "mana": "200",
        "spirit": "100",
        "resistances": "75/75/75/30",
        "movement_speed": "120",
    },
    "fetched_at": "2026-12-21T10:00:00+00:00",
}
OFFSITE_CHAR = {**SNAP_CHAR, "url": "https://example.com/x/Nope", "name": "Nope"}


def _snapshot_pages(member_client: TestClient, league_id: int) -> int:
    conn = _conn(member_client)
    try:
        bid = _make(member_client, league_id, None)
        assert kb.add_character_urls(conn, bid, [SNAP_CHAR["url"], OFFSITE_CHAR["url"]])
    finally:
        conn.close()
    return bid


def test_character_snapshot_card_render(
    member_client: TestClient, league_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    bid = _snapshot_pages(member_client, league_id)
    monkeypatch.setattr(
        kb,
        "get_build_characters",
        lambda conn, build_id: [dict(SNAP_CHAR), dict(OFFSITE_CHAR)],
        raising=False,
    )
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert "Level 97 Blood Mage" in page
    assert "Elemental Weakness (Focused Curse" in page
    assert "Whispers of Doom" in page
    assert "~Kaoms Roots" in page
    assert "Life 9,326" in page
    assert "read 2026-12-21" in page
    assert 'title="name guessed from the item icon"' in page
    assert "Nope" not in page  # non-poe.ninja url in the snapshot list is dropped


def test_character_without_snapshot_stays_plain_link(
    member_client: TestClient, league_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _conn(member_client)
    try:
        bid = _make(member_client, league_id, None)
        assert kb.add_character_urls(
            conn, bid, ["https://poe.ninja/poe2/characters/Spark%20Aurabot"]
        )
    finally:
        conn.close()
    monkeypatch.setattr(kb, "get_build_characters", lambda conn, build_id: [], raising=False)
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert "Spark Aurabot" in page
    assert 'href="https://poe.ninja/poe2/characters/Spark%20Aurabot" target="_blank"' in page
    assert "char-card" not in page
