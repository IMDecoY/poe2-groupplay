"""H2: map types vs waystone tiers — classify_setup_item, merge, kb.tidy, CLI."""

from __future__ import annotations

import sqlite3

import pytest

from poe2gp import db, kb
from poe2gp.cli import main
from poe2gp.config import Settings
from poe2gp.research.merge import Merger, canonical_item_name, classify_setup_item

from .helpers import add_source, item, league_id

Q = "We farm Augury and T16 waystone maps for the currency"
NOW = "2026-06-01T12:00:00Z"


def test_classify_map_kinds_vs_tiers() -> None:
    # a real catalog map stays kind 'map' with the catalog name
    assert classify_setup_item("map", "Augury") == ("map", "Augury")
    assert classify_setup_item("map", " augury ") == ("map", "Augury")
    # waystone tiers in every written form become kind 'waystone_tier'
    assert classify_setup_item("map", "T16") == ("waystone_tier", "Tier 16")
    assert classify_setup_item("map", "t 15") == ("waystone_tier", "Tier 15")
    assert classify_setup_item("map", "tier 16") == ("waystone_tier", "Tier 16")
    assert classify_setup_item("map", "T15+") == ("waystone_tier", "Tier 15+")
    assert classify_setup_item("map", "tier 14-16") == ("waystone_tier", "Tier 14–16")
    assert classify_setup_item("map", "T16 waystones") == ("waystone_tier", "Tier 16")
    assert classify_setup_item("map", "waystone tier 15") == ("waystone_tier", "Tier 15")
    # anything else is 'other' with the cleaned name
    assert classify_setup_item("map", "city maps") == ("other", "city maps")
    assert classify_setup_item("map", "  city   maps ") == ("other", "city maps")
    # empty -> None
    assert classify_setup_item("map", "") is None
    assert classify_setup_item("map", "   ") is None


def test_classify_tablet_and_other_kinds() -> None:
    assert classify_setup_item("tablet", "breach tablet") == ("tablet", "Breach Tablet")
    assert classify_setup_item("tablet", "Mystery Tablet") == ("tablet", "Mystery Tablet")
    assert classify_setup_item("waystone_mod", "  Rarity of Items  ") == (
        "waystone_mod",
        "Rarity of Items",
    )
    # canonical_item_name keeps working for its other callers
    assert canonical_item_name("tablet", "breach tablet") == "Breach Tablet"
    assert canonical_item_name("map", "augury") == "Augury"


def test_merge_classifies_map_types(conn: sqlite3.Connection) -> None:
    m = Merger(conn, league_id(conn), None, None, now=NOW)
    src = add_source(conn, "https://r/setup")
    stats = m.merge_document(
        [item("method", "Tier Farmer", Q, map_types=["Augury", "T16", "city maps"])], src, None
    )
    mid = next(iter(stats.new["method"]))
    got = sorted((i["kind"], i["name"]) for i in kb.get_method_items(conn, mid))
    assert got == [("map", "Augury"), ("other", "city maps"), ("waystone_tier", "Tier 16")]
    # re-merging the same document adds nothing (dedupe on the classified kind+name)
    stats2 = m.merge_document(
        [item("method", "Tier Farmer", Q, map_types=["Augury", "T16", "city maps"])], src, None
    )
    assert "method" not in stats2.new
    assert len(kb.get_method_items(conn, mid)) == 3


def test_tidy_method_items_reclassifies_and_is_idempotent(conn: sqlite3.Connection) -> None:
    mid = kb.create_method(conn, league_id(conn), name="Tidy")
    kb.add_method_items(
        conn,
        mid,
        [
            {"kind": "map", "name": "T16"},
            {"kind": "map", "name": "Augury"},
            {"kind": "map", "name": "city maps"},
        ],
    )
    assert kb.tidy_method_items(conn, classify_setup_item) == 2
    got = {(i["kind"], i["name"]) for i in kb.get_method_items(conn, mid)}
    assert got == {
        ("waystone_tier", "Tier 16"),
        ("map", "Augury"),
        ("other", "city maps"),
    }
    assert kb.tidy_method_items(conn, classify_setup_item) == 0


def test_tidy_method_items_merges_duplicates(conn: sqlite3.Connection) -> None:
    mid = kb.create_method(conn, league_id(conn), name="Dup")
    kb.add_method_items(
        conn,
        mid,
        [
            {"kind": "map", "name": "T16"},
            {"kind": "waystone_tier", "name": "Tier 16"},
        ],
    )
    assert kb.tidy_method_items(conn, classify_setup_item) == 1
    rows = [(i["kind"], i["name"]) for i in kb.get_method_items(conn, mid)]
    assert rows == [("waystone_tier", "Tier 16")]


def test_tidy_setup_cli_prints_count(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    settings = Settings(data_dir=tmp_path)
    db.init_db(settings)
    c = db.connect(settings.db_path)
    try:
        c.execute("INSERT INTO leagues (slug, name, status) VALUES ('fr', 'FR', 'legacy')")
        mid = kb.create_method(c, 1, name="Tidy")
        kb.add_method_items(c, mid, [{"kind": "map", "name": "T16"}])
        assert main(["tidy-setup"], settings=settings) == 0
        out = capsys.readouterr().out
        assert "1 method setup item(s) re-classified" in out
        rows = [(i["kind"], i["name"]) for i in kb.get_method_items(c, mid)]
        assert rows == [("waystone_tier", "Tier 16")]
    finally:
        c.close()
