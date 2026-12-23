from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any  # noqa: F401

import pytest

from poe2gp import db, kb


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "kb-test.db")
    db.migrate(c)
    c.execute("INSERT INTO leagues (slug, name, status) VALUES ('l1', 'L1', 'current')")
    c.execute("INSERT INTO leagues (slug, name, status) VALUES ('l2', 'L2', 'current')")
    return c


def test_slugify_normalize() -> None:
    assert kb.slugify("Aura-Bot  (Ritualist)!") == "aura-bot-ritualist"
    assert kb.slugify("  Hello -- World  ") == "hello-world"
    assert kb.normalize_name("Aura-Bot  (Ritualist)!") == "aura bot ritualist"
    assert kb.normalize_name("  Multi   Word\tName  ") == "multi word name"


def test_source_upsert_keeps_published(conn: sqlite3.Connection) -> None:
    sid = kb.upsert_source(
        conn,
        url="https://x.com/1",
        kind="guide",
        title="Guide",
        published_at="2026-01-01T00:00:00Z",
        text_excerpt="e" * 3000,
    )
    sid2 = kb.upsert_source(
        conn,
        url="https://x.com/1",
        kind="reddit",
        title="Guide v2",
        author="bob",
        status="ok",
    )
    assert sid == sid2
    row = conn.execute("SELECT * FROM sources WHERE id = ?", (sid,)).fetchone()
    assert row["title"] == "Guide v2"
    assert row["author"] == "bob"
    assert row["kind"] == "reddit"
    assert row["published_at"] == "2026-01-01T00:00:00Z"
    assert len(row["text_excerpt"] or "") == 2000


def test_build_crud_items_skills(conn: sqlite3.Connection) -> None:
    bid = kb.create_build(conn, 1, name="Aura Bot", class_name="Ritualist", role="aurabot")
    got = kb.get_build(conn, bid)
    assert got is not None
    assert got["slug"] == "aura-bot"
    assert got["items"] == []
    kb.set_build_items(
        conn,
        bid,
        [
            {"item_name": "Sceptre", "slot": "weapon", "stat_filters_json": {"flat": 5}},
            {"item_name": "Ring", "kind": "rare"},
        ],
    )
    kb.set_build_skills(
        conn,
        bid,
        [{"skill_name": "Detonate", "supports_json": ["Blast"]}, {"skill_name": "Armage"}],
    )
    got = kb.get_build(conn, bid)
    assert got is not None
    assert [i["item_name"] for i in got["items"]] == ["Sceptre", "Ring"]
    assert got["items"][0]["stat_filters_json"] == '{"flat": 5}'
    assert [s["skill_name"] for s in got["skills"]] == ["Detonate", "Armage"]
    assert got["skills"][0]["supports_json"] == '["Blast"]'
    kb.update_build(conn, bid, summary="nice", confidence=0.7)
    assert kb.get_build(conn, bid) is not None
    assert kb.get_build(conn, bid)["summary"] == "nice"
    kb.set_build_items(conn, bid, [{"item_name": "Only"}])
    assert len(kb.get_build(conn, bid)["items"]) == 1
    assert kb.get_build(conn, 999) is None


def test_unique_slug_suffix(conn: sqlite3.Connection) -> None:
    b1 = kb.create_build(conn, 1, name="Aura Bot")
    b2 = kb.create_build(conn, 1, name="Aura Bot")
    b3 = kb.create_build(conn, 2, name="Aura Bot")
    assert (
        conn.execute("SELECT slug FROM builds WHERE id = ?", (b1,)).fetchone()["slug"] == "aura-bot"
    )
    assert (
        conn.execute("SELECT slug FROM builds WHERE id = ?", (b2,)).fetchone()["slug"]
        == "aura-bot-2"
    )
    assert (
        conn.execute("SELECT slug FROM builds WHERE id = ?", (b3,)).fetchone()["slug"] == "aura-bot"
    )
    m1 = kb.create_method(conn, 1, name="Boss Rush")
    m2 = kb.create_method(conn, 1, name="Boss Rush")
    assert (
        conn.execute("SELECT slug FROM farm_methods WHERE id = ?", (m1,)).fetchone()["slug"]
        == "boss-rush"
    )
    assert (
        conn.execute("SELECT slug FROM farm_methods WHERE id = ?", (m2,)).fetchone()["slug"]
        == "boss-rush-2"
    )


def test_locked_update_only_scores(conn: sqlite3.Connection) -> None:
    bid = kb.create_build(conn, 1, name="Locked Build", confidence=0.5, locked=1)
    kb.update_build(conn, bid, name="Renamed", summary="s", confidence=0.9, evidence_score=3.0)
    got = kb.get_build(conn, bid)
    assert got is not None
    assert got["name"] == "Locked Build"
    assert got["summary"] is None
    assert got["confidence"] == 0.9
    assert got["evidence_score"] == 3.0
    kb.update_build(conn, bid, respect_lock=False, name="Renamed")
    assert kb.get_build(conn, bid) is not None
    assert kb.get_build(conn, bid)["name"] == "Renamed"
    kb.update_scores(
        conn,
        "build",
        bid,
        evidence_score=1.0,
        confidence=0.8,
        trend_score=0.1,
        last_seen_at="2026-01-02T00:00:00Z",
    )
    got = kb.get_build(conn, bid)
    assert got["evidence_score"] == 1.0 and got["last_seen_at"] == "2026-01-02T00:00:00Z"


def test_list_builds_filters_order(conn: sqlite3.Connection) -> None:
    kb.create_build(conn, 1, name="Low", role="carry", confidence=0.1)
    kb.create_build(conn, 1, name="High", role="aurabot", class_name="Ritualist", confidence=0.9)
    kb.create_build(conn, 1, name="Mid", role="aurabot", confidence=0.5)
    kb.create_build(conn, 1, name="Dead", status="rejected", confidence=0.99)
    kb.create_build(conn, 2, name="Other league")
    all_active = kb.list_builds(conn, 1)
    assert [b["name"] for b in all_active] == ["High", "Mid", "Low"]
    aurabots = kb.list_builds(conn, 1, role="aurabot")
    assert [b["name"] for b in aurabots] == ["High", "Mid"]
    rit = kb.list_builds(conn, 1, class_name="Ritualist")
    assert [b["name"] for b in rit] == ["High"]
    assert [b["name"] for b in kb.list_builds(conn, 1, status="rejected")] == ["Dead"]
    assert [b["name"] for b in kb.list_builds(conn, 1, include_rejected=True)][0] == "Dead"
    assert kb.list_builds(conn, 2)[0]["name"] == "Other league"


def test_method_roles_with_build(conn: sqlite3.Connection) -> None:
    bid = kb.create_build(conn, 1, name="Carry Build", role="carry")
    mid = kb.create_method(conn, 1, name="Expedition", mechanics_json=["dig", "boom"])
    kb.set_method_roles(
        conn,
        mid,
        [
            {"role": "carry", "count": 1, "build_id": bid},
            {"role": "aurabot", "count": 2, "build_hint": "aura bot"},
        ],
    )
    got = kb.get_method(conn, mid)
    assert got is not None
    assert got["mechanics"] == ["dig", "boom"]
    assert got["roles"][0]["build_id"] == bid
    assert got["roles"][0]["build_name"] == "Carry Build"
    assert got["roles"][1]["build_id"] is None
    assert got["roles"][1]["build_name"] is None
    listed = kb.list_methods(conn, 1)
    assert listed[0]["mechanics"] == ["dig", "boom"]
    kb.set_method_roles(conn, mid, [{"role": "solo"}])
    assert len(kb.get_method(conn, mid)["roles"]) == 1


def test_fact_crud(conn: sqlite3.Connection) -> None:
    fid = kb.create_fact(conn, 1, topic="atlas", statement="Waystones reroll", confidence=0.4)
    assert fid > 0
    kb.update_fact(conn, fid, status="verified", confidence=0.8)
    facts = kb.list_facts(conn, 1)
    assert facts[0]["statement"] == "Waystones reroll"
    assert facts[0]["status"] == "verified"
    kb.update_fact(conn, fid, locked=1)
    kb.update_fact(conn, fid, statement="changed", confidence=0.9)
    facts = kb.list_facts(conn, 1)
    assert facts[0]["statement"] == "Waystones reroll"
    assert facts[0]["confidence"] == 0.9
    kb.update_fact(conn, fid, respect_lock=False, statement="changed")
    assert kb.list_facts(conn, 1)[0]["statement"] == "changed"
    kb.create_fact(conn, 1, topic="aaa", statement="first")
    kb.create_fact(conn, 1, topic="bbb", statement="second")
    topics = [f["topic"] for f in kb.list_facts(conn, 1)]
    assert topics == sorted(topics)


def test_claims_for_join_order(conn: sqlite3.Connection) -> None:
    bid = kb.create_build(conn, 1, name="Claimed")
    old_src = kb.upsert_source(
        conn, url="https://old", title="Old", published_at="2025-01-01T00:00:00Z"
    )
    new_src = kb.upsert_source(
        conn, url="https://new", title="New", published_at="2026-01-01T00:00:00Z"
    )
    kb.add_claim(
        conn,
        source_id=old_src,
        league_id=1,
        entity_type="build",
        entity_id=bid,
        quote="q" * 600,
        data={"k": 1},
    )
    kb.add_claim(
        conn,
        source_id=new_src,
        league_id=1,
        entity_type="build",
        entity_id=bid,
        kind="score",
        quote_verified=0.9,
    )
    kb.add_claim(conn, source_id=new_src, league_id=1, entity_type="method", entity_id=1)
    claims = kb.claims_for(conn, "build", bid)
    assert [c["source_id"] for c in claims] == [new_src, old_src]
    assert claims[0]["title"] == "New"
    assert claims[0]["source_kind"] == "other"
    assert claims[1]["quote"] == "q" * 500
    assert claims[1]["data"] == {"k": 1}
    assert kb.claims_for(conn, "build", 999) == []


def test_alias_find(conn: sqlite3.Connection) -> None:
    bid = kb.create_build(conn, 1, name="Aura Bot")
    mid = kb.create_method(conn, 1, name="Expedition")
    kb.add_alias(conn, 1, "build", bid, "  Aura  BOT! ")
    kb.add_alias(conn, 1, "build", bid, "aura bot")  # duplicate is ignored
    kb.add_alias(conn, 1, "method", mid, "exped")
    assert kb.find_by_alias(conn, 1, "build", "Aura Bot") == bid
    assert kb.find_by_alias(conn, 1, "build", "aura  bot") == bid
    assert kb.find_by_alias(conn, 2, "build", "Aura Bot") is None
    assert kb.find_by_alias(conn, 1, "method", "nope") is None
    names = kb.entity_names(conn, 1, "build")
    assert names == [(bid, "Aura Bot", ["aura bot"])]
    kb.create_build(conn, 1, name="Gone", status="rejected")
    assert [n[0] for n in kb.entity_names(conn, 1, "build")] == [bid]


def test_copy_forward(conn: sqlite3.Connection) -> None:
    bid = kb.create_build(
        conn, 1, name="Aura Bot", confidence=0.8, evidence_score=5.0, trend_score=2.0
    )
    kb.set_build_items(conn, bid, [{"item_name": "Sceptre"}])
    kb.set_build_skills(conn, bid, [{"skill_name": "Detonate"}])
    mid = kb.create_method(conn, 1, name="Expedition", confidence=0.6)
    kb.set_method_roles(conn, mid, [{"role": "carry", "build_id": bid}, {"role": "solo"}])
    kb.create_fact(conn, 1, topic="atlas", statement="fact", confidence=0.4)
    kb.create_build(conn, 1, name="Rejected", status="rejected")
    counts = kb.copy_forward(conn, 1, 2)
    assert counts == {"builds": 1, "methods": 1, "facts": 1, "skipped": 0}
    new_builds = kb.list_builds(conn, 2)
    assert len(new_builds) == 1
    nb = new_builds[0]
    assert nb["slug"] == "aura-bot"
    assert nb["status"] == "carried-over"
    assert nb["confidence"] == pytest.approx(0.4)
    assert nb["evidence_score"] == 0 and nb["trend_score"] == 0
    assert nb["created_by"] == "carry"
    assert nb["origin_id"] == bid
    assert nb["locked"] == 0
    assert kb.get_build(conn, nb["id"])["items"][0]["item_name"] == "Sceptre"
    assert kb.get_build(conn, nb["id"])["skills"][0]["skill_name"] == "Detonate"
    new_methods = kb.list_methods(conn, 2)
    assert len(new_methods) == 1
    nm = new_methods[0]
    assert nm["status"] == "carried-over" and nm["confidence"] == pytest.approx(0.3)
    roles = kb.get_method(conn, nm["id"])["roles"]
    assert roles[0]["build_id"] == nb["id"]
    assert roles[1]["build_id"] is None
    facts = kb.list_facts(conn, 2)
    assert facts[0]["status"] == "unverified"
    assert facts[0]["confidence"] == pytest.approx(0.2)
    assert facts[0]["created_by"] == "carry"
    counts2 = kb.copy_forward(conn, 1, 2)
    assert counts2 == {"builds": 0, "methods": 0, "facts": 0, "skipped": 3}
    assert len(kb.list_builds(conn, 2)) == 1


def test_field_whitelist(conn: sqlite3.Connection) -> None:
    bid = kb.create_build(conn, 1, name="WB")
    with pytest.raises(ValueError, match="nope"):
        kb.create_build(conn, 1, name="WB2", nope=1)
    with pytest.raises(ValueError, match="nope"):
        kb.update_build(conn, bid, nope=1)
    with pytest.raises(ValueError, match="nope"):
        kb.set_build_items(conn, bid, [{"item_name": "x", "nope": 2}])
    with pytest.raises(ValueError, match="name"):
        kb.create_build(conn, 1, confidence=0.5)
    mid = kb.create_method(conn, 1, name="M")
    with pytest.raises(ValueError, match="nope"):
        kb.update_method(conn, mid, nope=3)
    fid = kb.create_fact(conn, 1, topic="t", statement="s")
    with pytest.raises(ValueError, match="nope"):
        kb.update_fact(conn, fid, nope=4)
    assert kb.get_build(conn, bid) is not None
    assert kb.get_method(conn, mid) is not None
    assert kb.list_facts(conn, 1)


def test_group_score_listed_and_copied_forward(conn: sqlite3.Connection) -> None:
    m = kb.create_method(conn, 1, name="Party Duo", group_score=0.8, confidence=0.6)
    b = kb.create_build(conn, 1, name="Aurabot", group_score=0.4)
    assert kb.get_method(conn, m)["group_score"] == 0.8
    assert kb.list_methods(conn, 1)[0]["group_score"] == 0.8
    assert kb.get_build(conn, b)["group_score"] == 0.4
    assert kb.list_builds(conn, 1)[0]["group_score"] == 0.4
    kb.update_scores(conn, "method", m, evidence_score=1.0, confidence=0.7, trend_score=0.0,
                     group_score=0.9)  # fmt: skip
    assert kb.get_method(conn, m)["group_score"] == 0.9
    kb.update_scores(conn, "method", m, evidence_score=1.0, confidence=0.7, trend_score=0.0)
    assert kb.get_method(conn, m)["group_score"] == 0.9  # omitted -> unchanged
    kb.copy_forward(conn, 1, 2)
    assert kb.list_methods(conn, 2)[0]["group_score"] == 0.9
    assert kb.list_builds(conn, 2)[0]["group_score"] == 0.4


def test_upsert_source_returns_existing_id_after_other_inserts(conn: sqlite3.Connection) -> None:
    first = kb.upsert_source(conn, url="https://x.com/a", kind="guide")
    kb.upsert_source(conn, url="https://x.com/b", kind="guide")
    kb.upsert_source(conn, url="https://x.com/c", kind="guide")
    assert kb.upsert_source(conn, url="https://x.com/a", kind="guide", title="again") == first


def test_method_items_api_and_copy_forward(conn: sqlite3.Connection) -> None:
    mid = kb.create_method(conn, 1, name="Expedition", confidence=0.6)
    added = kb.add_method_items(
        conn,
        mid,
        [
            {"kind": "tablet", "name": "Breach Tablet"},
            {"kind": "tablet", "name": "Breach Tablet"},  # duplicate (kind, name): ignored
            {"kind": "map", "name": "Vaal Temple", "priority": "optional", "note": "n"},
            {"kind": "waystone_mod", "name": "Rarity", "source": "seed"},
        ],
    )
    assert added == 3
    items = kb.get_method_items(conn, mid)
    assert [(i["kind"], i["name"], i["priority"]) for i in items] == [
        ("tablet", "Breach Tablet", "core"),
        ("waystone_mod", "Rarity", "core"),
        ("map", "Vaal Temple", "optional"),
    ]
    assert kb.get_method(conn, mid)["items"] == items
    with pytest.raises(ValueError):
        kb.add_method_items(conn, mid, [{"kind": "tablet", "name": "x", "bogus": 1}])
    with pytest.raises(ValueError):
        kb.add_method_items(conn, mid, [{"kind": "tablet", "name": " "}])
    bid = kb.create_build(conn, 1, name="B")
    conn.execute("UPDATE builds SET pob_count = 3, gear_checked_at = '2026-01-01T00:00:00Z'")
    kb.add_build_items(
        conn,
        bid,
        [{"item_name": "HH", "mods_json": {"explicits": ["a"]}, "source": "pob", "seen_in": 2}],
    )
    row = kb.get_build(conn, bid)["items"][0]
    assert (row["source"], row["seen_in"], row["mods_json"]) == ("pob", 2, '{"explicits": ["a"]}')
    kb.copy_forward(conn, 1, 2)
    new_mid = conn.execute("SELECT id FROM farm_methods WHERE league_id = 2").fetchone()["id"]
    assert [i["name"] for i in kb.get_method_items(conn, new_mid)] == [
        "Breach Tablet",
        "Rarity",
        "Vaal Temple",
    ]
    new_b = conn.execute("SELECT * FROM builds WHERE league_id = 2").fetchone()
    assert new_b["pob_count"] == 3 and new_b["gear_checked_at"] is None  # re-checked there
    item = kb.get_build(conn, new_b["id"])["items"][0]
    assert (item["mods_json"], item["seen_in"], item["source"]) == (row["mods_json"], 2, "pob")


def test_method_item_count_mods_roundtrip(conn: sqlite3.Connection) -> None:
    mid = kb.create_method(conn, 1, name="Tablets", confidence=0.6)
    kb.add_method_items(
        conn,
        mid,
        [
            {"kind": "tablet", "name": "A", "count": 3, "mods": ["m1", "m2"]},
            {"kind": "tablet", "name": "B"},
        ],
    )
    a, b = kb.get_method_items(conn, mid)
    assert (a["count"], a["mods"]) == (3, ["m1", "m2"])
    assert (b["count"], b["mods"], b["note"]) == (None, [], None)
    kb.update_method_item_details(conn, b["id"], count=2, mods=["x"], note="n")
    kb.update_method_item_details(conn, a["id"])  # nothing to change
    got = {i["name"]: i for i in kb.get_method_items(conn, mid)}
    assert (got["B"]["count"], got["B"]["mods"], got["B"]["note"]) == (2, ["x"], "n")
    assert got["A"]["mods"] == ["m1", "m2"]


def test_cluster_merge_folds_dropped_tablet_details(conn: sqlite3.Connection) -> None:
    from poe2gp.research import cluster

    keep = kb.create_method(conn, 1, name="Tablet Farm A")
    drop = kb.create_method(conn, 1, name="Tablet Farm B")
    kb.add_method_items(conn, keep, [{"kind": "tablet", "name": "Breach Tablet"}])
    kb.add_method_items(
        conn,
        drop,
        [
            {"kind": "tablet", "name": "breach tablet", "count": 3, "mods": ["A"], "note": "n"},
            {"kind": "tablet", "name": "Delirium Tablet", "count": 2, "mods": ["B"]},
        ],
    )
    cluster.merge_entities(conn, "method", keep, drop)
    got = {i["name"]: i for i in kb.get_method_items(conn, keep)}
    assert (got["Breach Tablet"]["count"], got["Breach Tablet"]["mods"]) == (3, ["A"])
    assert got["Breach Tablet"]["note"] == "n"
    assert (got["Delirium Tablet"]["count"], got["Delirium Tablet"]["mods"]) == (2, ["B"])
    assert len(kb.get_method_items(conn, keep)) == 2  # "breach tablet" folded, not moved too
