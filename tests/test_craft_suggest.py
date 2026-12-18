"""Task B3b (spec L2/L3): PoB item -> targets conversion and craft-list suggestions."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from poe2gp import crafts, db
from poe2gp.craft_data import load_craft_data
from poe2gp.craft_suggest import pob_item_to_targets, suggestions

DATA = load_craft_data()
pytestmark = pytest.mark.skipif(DATA.empty, reason="craft seed missing")

RING = {
    "item_name": "Greased Lazuli Ring",
    "base_type": "Lazuli Ring",
    "mods_json": json.dumps(
        {
            "implicits": ["+20 to Dexterity"],
            "explicits": [
                "+45 to maximum Life",
                "+12% to all Elemental Resistances",
                "Regurgitated nonsense",
            ],
        }
    ),
}


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "test.db")
    db.migrate(c)
    c.execute("INSERT INTO leagues (slug, name, status) VALUES ('l', 'L', 'current')")
    for username in ("alice", "bob"):
        c.execute(
            "INSERT INTO users (username, pw_hash, is_admin) VALUES (?, ?, 0)",
            (username, "x"),
        )
    c.commit()
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _league(c: sqlite3.Connection) -> int:
    return int(c.execute("SELECT id FROM leagues LIMIT 1").fetchone()["id"])


def _uid(c: sqlite3.Connection, username: str) -> int:
    return int(c.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()["id"])


def _build(c: sqlite3.Connection, slug: str, name: str, confidence: float) -> int:
    cur = c.execute(
        "INSERT INTO builds (league_id, slug, name, confidence) VALUES (?, ?, ?, ?)",
        (_league(c), slug, name, confidence),
    )
    c.commit()
    return int(cur.lastrowid)


def _character(c: sqlite3.Connection, username: str, name: str, build_id: int) -> int:
    cur = c.execute(
        "INSERT INTO characters (user_id, league_id, name, build_id) VALUES (?, ?, ?, ?)",
        (_uid(c, username), _league(c), name, build_id),
    )
    c.commit()
    return int(cur.lastrowid)


def _item(
    c: sqlite3.Connection,
    build_id: int,
    *,
    item_name: str = RING["item_name"],
    base_type: str = "Lazuli Ring",
    kind: str = "rare",
    source: str = "pob",
) -> int:
    cur = c.execute(
        """INSERT INTO build_items (build_id, slot, item_name, base_type, kind, source, mods_json)
           VALUES (?, 'ring', ?, ?, ?, ?, ?)""",
        (build_id, item_name, base_type, kind, source, RING["mods_json"]),
    )
    c.commit()
    return int(cur.lastrowid)


# --------------------------------------------------------------------------- conversion


def test_pob_item_to_targets() -> None:
    """L2 — a real PoB ring: life + resist lines become targets, junk stays unmatched."""
    conv = pob_item_to_targets(RING, DATA)
    assert conv.error is None
    assert (conv.base_name, conv.item_class, conv.ilvl) == ("Lazuli Ring", "Ring", 82)
    by_family = {t.family_type: t for t in conv.targets}
    # "+45 to maximum Life" falls in the (40-59) tier => T5 of the family at ilvl 82
    life = by_family["IncreasedLife"]
    assert (life.side, life.min_tier) == ("prefix", 5)
    # "+12% to all Elemental Resistances" => the (12-14)% tier; the (17-18)% tier does
    # not spawn on rings, so it is T2 of the ring pool at ilvl 82
    res = by_family["AllResistances"]
    assert (res.side, res.min_tier) == ("suffix", 2)
    assert conv.unmatched == ("Regurgitated nonsense",)


def test_pob_item_to_targets_unknown_base() -> None:
    conv = pob_item_to_targets(
        {"item_name": "X", "base_type": "Not A Base", "mods_json": "{}"}, DATA
    )
    assert conv.error == "base not craftable"
    assert conv.targets == ()


# --------------------------------------------------------------------------- suggestions


def test_suggestions_from_party(conn: sqlite3.Connection) -> None:
    """L2 — party characters' builds suggest their rare PoB items."""
    party_build = _build(conn, "party", "Party Build", 0.5)
    other_build = _build(conn, "other", "Other Build", 0.9)
    _character(conn, "alice", "Al", party_build)
    _character(conn, "bob", "Bo", party_build)
    party_item = _item(conn, party_build)
    _item(conn, other_build, item_name="Someone Elses Ring")  # no party link -> not suggested
    _item(conn, party_build, item_name="Unique Ring", kind="unique")  # not rare
    _item(conn, party_build, item_name="Old Ring", source="research")  # not from PoB

    out = suggestions(conn, _league(conn), DATA)
    assert [s.build_item_id for s in out] == [party_item]
    s = out[0]
    assert (s.build_id, s.build_name, s.item_name, s.base_name) == (
        party_build,
        "Party Build",
        RING["item_name"],
        "Lazuli Ring",
    )
    assert s.conversion.error is None and s.conversion.targets
    assert s.on_list is False


def test_suggestions_fallback(conn: sqlite3.Connection) -> None:
    """L3 — no characters: the league's top builds by confidence, best first."""
    top = _build(conn, "top", "Top Build", 0.9)
    mid = _build(conn, "mid", "Mid Build", 0.4)
    low = _build(conn, "low", "Low Build", 0.1)
    for build in (top, mid, low):
        _item(conn, build, item_name=f"Ring of {build}")

    out = suggestions(conn, _league(conn), DATA)
    assert [s.build_id for s in out] == [top, mid, low]
    assert [s.build_name for s in out] == ["Top Build", "Mid Build", "Low Build"]


def test_on_list_flag(conn: sqlite3.Connection) -> None:
    """An item already saved as a craft is marked on_list (per user or for all)."""
    build = _build(conn, "b", "Build", 0.5)
    _character(conn, "alice", "Al", build)
    item_a = _item(conn, build, item_name="Ring A")
    _item(conn, build, item_name="Ring B")
    league = _league(conn)
    crafts.create_craft(
        conn,
        league_id=league,
        user_id=_uid(conn, "alice"),
        title="Ring A",
        base_name="Lazuli Ring",
        item_class="Ring",
        ilvl=82,
        targets=[],
        source="build",
        build_item_id=item_a,
    )
    conn.commit()

    alice = suggestions(conn, league, DATA, user_id=_uid(conn, "alice"))
    bob = suggestions(conn, league, DATA, user_id=_uid(conn, "bob"))
    anyone = suggestions(conn, league, DATA)
    by_item = {s.item_name: s for s in alice}
    assert by_item["Ring A"].on_list is True
    assert by_item["Ring B"].on_list is False
    # with user_id the flag is that user's own list: bob has no craft for Ring A
    assert next(s for s in bob if s.item_name == "Ring A").on_list is False
    # without user_id any user's craft marks the item as on the list
    assert next(s for s in anyone if s.item_name == "Ring A").on_list is True


def test_derive_tier_respects_ilvl() -> None:
    """+45 life only fits T5 (level 24): at ilvl 25 it is T5, below that it clamps to the
    best tier that can roll instead of an unavailable one."""

    def life(ilvl: int) -> int | None:
        conv = pob_item_to_targets(RING, DATA, ilvl)
        return next(t.min_tier for t in conv.targets if t.family_type == "IncreasedLife")

    assert life(82) == 5
    assert life(25) == 5
    assert life(10) == 7  # best available tier at ilvl 10 (level 6)
    base = DATA.base_by_name("Lazuli Ring")
    fam = next(f for f in DATA.pool(base, 10) if f.type == "IncreasedLife")
    assert life(10) == min(t.tier for t in fam.tiers if t.available)


def test_on_list_survives_build_items_reimport(conn: sqlite3.Connection) -> None:
    """build_items are deleted and re-inserted on research re-import: build_item_id goes
    NULL but the craft still matches by build + slot + base."""
    build = _build(conn, "b", "Build", 0.5)
    item = _item(conn, build, item_name="Ring A")
    league = _league(conn)
    alice = _uid(conn, "alice")
    crafts.create_craft(
        conn,
        league_id=league,
        user_id=alice,
        title="Ring A",
        base_name="Lazuli Ring",
        item_class="Ring",
        ilvl=82,
        targets=[],
        source="build",
        build_item_id=item,
        build_id=build,
        build_slot="ring",
    )
    conn.execute("DELETE FROM build_items WHERE build_id = ?", (build,))
    conn.commit()
    new_item = _item(conn, build, item_name="Ring A")
    craft = crafts.list_crafts(conn, league)[0]
    assert craft.build_item_id is None  # SET NULL by the delete; ids may be reused
    out = suggestions(conn, league, DATA, user_id=alice)
    assert [s.on_list for s in out] == [True]
    # a different slot is not the same item
    conn.execute("UPDATE build_items SET slot = 'ring2' WHERE id = ?", (new_item,))
    conn.commit()
    assert [s.on_list for s in suggestions(conn, league, DATA, user_id=alice)] == [False]


def test_party_ignores_other_league_builds(conn: sqlite3.Connection) -> None:
    other = conn.execute(
        "INSERT INTO leagues (slug, name, status) VALUES ('o', 'O', 'legacy')"
    ).lastrowid
    foreign = conn.execute(
        "INSERT INTO builds (league_id, slug, name, confidence) VALUES (?, 'f', 'Foreign', 0.9)",
        (other,),
    ).lastrowid
    conn.commit()
    _character(conn, "alice", "Al", int(foreign))
    _item(conn, int(foreign), item_name="Foreign Ring")
    mine = _build(conn, "mine", "Mine", 0.1)
    _item(conn, mine, item_name="My Ring")
    out = suggestions(conn, _league(conn), DATA)
    assert [s.item_name for s in out] == ["My Ring"]


def test_conversion_cache_hit(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    from poe2gp import craft_suggest

    build = _build(conn, "b", "Build", 0.5)
    _item(conn, build)
    craft_suggest._CACHE.clear()
    calls = []
    real = craft_suggest.pob_item_to_targets
    monkeypatch.setattr(
        craft_suggest, "pob_item_to_targets", lambda *a, **k: calls.append(1) or real(*a, **k)
    )
    first = suggestions(conn, _league(conn), DATA)
    second = suggestions(conn, _league(conn), DATA)
    assert len(calls) == 1
    assert first[0].conversion is second[0].conversion
