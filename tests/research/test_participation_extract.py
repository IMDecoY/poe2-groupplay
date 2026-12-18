"""Participation (party vs carry service) extraction, parsing and merge stickiness (T1)."""

from __future__ import annotations

import sqlite3

from poe2gp import kb
from poe2gp.research import cluster
from poe2gp.research.extract import extract_document
from poe2gp.research.merge import Merger
from poe2gp.research.schemas import DocExtraction, MethodItem

from .helpers import NOW, FakeLlm, add_source, item, league_id

URL = "https://www.reddit.com/r/PathOfExile2/comments/carry1/xp_leech_train/"
TEXT = (
    "XP leech train\n\n"
    "One carry drags four AFK leechers through every map while they sit in the party.\n\n"
    "Carry + culler duo: both players kill and cull, the rest of the party leeches."
)
CARRY_Q = "One carry drags four AFK leechers through every map while they sit in the party."
PARTY_Q = "Carry + culler duo: both players kill and cull, the rest of the party leeches."
NOW_ISO = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
Q = "XP leech train"


def _extract(methods: list[dict], text: str = TEXT):
    """Run extract_document with a fake LLM whose JSON output is `methods`."""
    llm = FakeLlm(
        lambda cls, user: DocExtraction.model_validate(
            {"relevant": True, "methods": methods, "builds": [], "mechanics": []}
        )
    )
    return extract_document(
        llm, url=URL, text=text, title="Carry services", league_name="Forbidden Rites"
    )


def test_extract_participation_service() -> None:
    res = _extract(
        [{"name": "XP leech train", "evidence_quote": CARRY_Q, "participation": "service"}]
    )
    assert res.items[0].data["participation"] == "service"
    # default when the model says nothing: party
    res = _extract([{"name": "XP leech train", "evidence_quote": CARRY_Q}])
    assert res.items[0].data["participation"] == "party"


def test_extract_participation_party_with_carry() -> None:
    res = _extract(
        [{"name": "Carry + culler duo", "evidence_quote": PARTY_Q, "participation": "party"}]
    )
    assert res.items[0].data["participation"] == "party"


def test_participation_two_active_plus_leechers() -> None:
    # 2 active players + leecher slots is still party; a bogus value drops the item instead
    for given in ("party", None):
        method: dict = {"name": "Carry + culler with leechers", "evidence_quote": PARTY_Q}
        if given is not None:
            method["participation"] = given
        res = _extract([method])
        assert res.items[0].data["participation"] == "party", given
    bogus = _extract(
        [{"name": "Carry + culler", "evidence_quote": PARTY_Q, "participation": "leechers"}]
    )
    assert bogus.items == []  # lenient list drops a method with an invalid participation


def test_method_item_model_participation() -> None:
    assert MethodItem(name="X", evidence_quote=Q).participation == "party"
    assert MethodItem(name="X", evidence_quote=Q, participation="service").participation == (
        "service"
    )


def _merger(conn: sqlite3.Connection) -> Merger:
    return Merger(conn, league_id(conn), None, None, now=NOW_ISO)


def test_merge_service_sticky(conn: sqlite3.Connection) -> None:
    m = _merger(conn)
    s1, s2 = add_source(conn, "https://r/1"), add_source(conn, "https://r/2")
    stats = m.merge_document(
        [item("method", "XP leech train", Q, participation="service")], s1, None
    )
    mid = next(iter(stats.new["method"]))
    assert kb.get_method(conn, mid)["participation"] == "service"  # new row: extracted value

    # existing row: a later service extraction stays service; never flips back to party
    m.merge_document([item("method", "XP leech train", Q, participation="service")], s2, None)
    assert kb.get_method(conn, mid)["participation"] == "service"
    m.merge_document([item("method", "XP leech train", Q)], s2, None)
    assert kb.get_method(conn, mid)["participation"] == "service"

    # NULL + party extraction -> 'party'; locked methods keep their value
    null_id = kb.create_method(conn, league_id(conn), name="Old Method", created_by="user")
    kb.add_alias(conn, league_id(conn), "method", null_id, "Old Method")
    m.merge_document([item("method", "Old Method", Q, participation="party")], s2, None)
    assert kb.get_method(conn, null_id)["participation"] == "party"
    locked = kb.create_method(
        conn,
        league_id(conn),
        name="Locked Carry",
        locked=1,
        participation="party",
        created_by="user",
    )
    kb.add_alias(conn, league_id(conn), "method", locked, "Locked Carry")
    m.merge_document([item("method", "Locked Carry", Q, participation="service")], s2, None)
    assert kb.get_method(conn, locked)["participation"] == "party"


def test_merge_canonical_path_sets_participation(conn: sqlite3.Connection) -> None:
    """Review R1: a method created via cluster.canonical_method also gets the extraction value.

    The archetype is passed explicitly so the test does not rely on the conftest stub of
    taxonomy.classify_text (stubbed to 'other' for every module but test_cluster).
    """
    m = _merger(conn)
    s1 = add_source(conn, "https://r/canon1")
    stats = m.merge_document(
        [item("method", "XP leech train", Q, participation="service", archetype="leech-train")],
        s1,
        None,
    )
    mid = next(iter(stats.new["method"]))
    assert kb.get_method(conn, mid)["participation"] == "service"
    # a later 'party' extraction on the same canonical method stays service (C7)
    s2 = add_source(conn, "https://r/canon2")
    m.merge_document(
        [item("method", "XP leech train", Q, participation="party", archetype="leech-train")],
        s2,
        None,
    )
    assert kb.get_method(conn, mid)["participation"] == "service"


def test_merge_party_archetypes_never_auto_service(conn: sqlite3.Connection) -> None:
    """Spec §7 decision: party-by-definition archetypes follow the admin, not the extraction."""
    m = _merger(conn)
    s1 = add_source(conn, "https://r/duo")
    stats = m.merge_document(
        [item("method", "Duo map party", Q, participation="service", archetype="duo-mapping")],
        s1,
        None,
    )
    mid = next(iter(stats.new["method"]))
    assert kb.get_method(conn, mid)["participation"] != "service"  # NULL = party
    # "other" (and leech-train/trial-carry/pinnacle-boss-carry) follow the extraction as before
    s2 = add_source(conn, "https://r/other")
    stats = m.merge_document(
        [item("method", "XP leech train", "Solo carry quote", participation="service")], s2, None
    )
    other_id = next(iter(stats.new["method"]))
    assert kb.get_method(conn, other_id)["participation"] == "service"


def test_recluster_service_drop_carries_to_keep(conn: sqlite3.Connection) -> None:
    """Review R1 (C7): a 'service' drop merging into a keep must not lose the classification."""
    lid = league_id(conn)
    keep = kb.create_method(conn, lid, name="Carry Train", created_by="research")
    drop = kb.create_method(
        conn, lid, name="XP leech train", created_by="research", participation="service"
    )
    cluster.set_cluster(conn, lid, "method", "archetype|leech-train", keep)
    cluster.merge_entities(conn, "method", keep, drop)
    assert kb.get_method(conn, keep)["participation"] == "service"
    # a party-by-definition keep does NOT take the service classification
    keep2 = kb.create_method(conn, lid, name="Duo Party", created_by="research")
    drop2 = kb.create_method(
        conn, lid, name="Duo Service", created_by="research", participation="service"
    )
    cluster.set_cluster(conn, lid, "method", "archetype|duo-mapping", keep2)
    cluster.merge_entities(conn, "method", keep2, drop2)
    assert kb.get_method(conn, keep2)["participation"] != "service"


def test_apply_plan_keys_keep_before_merging(conn: sqlite3.Connection) -> None:
    """Review R1 round 2: on a first recluster the keep has no cluster key yet; apply_plan must
    key it before merging so a 'service' drop cannot hide a party-by-definition method."""
    lid = league_id(conn)
    keep = kb.create_method(conn, lid, name="Duo mapping", created_by="research")
    drop = kb.create_method(
        conn, lid, name="Duo carry", created_by="research", participation="service"
    )
    plan = cluster.ReclusterPlan(
        league_id=lid,
        groups=[
            cluster.Group(
                entity_type="method",
                key="archetype|duo-mapping",
                name="Duo mapping",
                keep=cluster.Member(keep, "Duo mapping", False, "research", 0),
                drop=[cluster.Member(drop, "Duo carry", False, "research", 0)],
            )
        ],
    )
    cluster.apply_plan(conn, plan)
    assert kb.get_method(conn, keep)["participation"] != "service"


def test_merge_stored_party_archetype_not_flipped(conn: sqlite3.Connection) -> None:
    """Review R1 round 2: an 'other' extraction that matches an existing party-archetype method
    by name must not flip it to service (the stored cluster key decides)."""
    lid = league_id(conn)
    mid = kb.create_method(conn, lid, name="Duo Party Farm", created_by="research")
    cluster.set_cluster(conn, lid, "method", "archetype|duo-mapping", mid)
    m = _merger(conn)
    s1 = add_source(conn, "https://r/duo-match")
    m.merge_document([item("method", "Duo Party Farm", Q, participation="service")], s1, None)
    assert kb.get_method(conn, mid)["participation"] != "service"
