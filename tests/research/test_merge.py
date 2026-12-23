from __future__ import annotations

import sqlite3
from datetime import UTC

import pytest

from poe2gp import kb
from poe2gp.research import merge as merge_mod
from poe2gp.research.errors import ExtractionError
from poe2gp.research.merge import (
    ContradictAnswer,
    Merger,
    SameAnswer,
    canonical_item_name,
    parse_div_per_hour,
)
from poe2gp.research.schemas import MethodItem

from .helpers import FakeLlm, add_source, item, league_id

Q1 = "We run a Ritualist Aurabot with a Gravebind carry"
NOW = "2026-06-01T12:00:00Z"


def _merger(conn: sqlite3.Connection, llm: FakeLlm | None = None) -> Merger:
    return Merger(conn, league_id(conn), None, llm, now=NOW)


def _claims(conn: sqlite3.Connection, etype: str, eid: int) -> list[dict]:
    return kb.claims_for(conn, etype, eid)


def test_merge_creates_entities_and_aliases(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    m = _merger(conn)
    src = add_source(conn, "https://r/1", published="2026-05-20T10:00:00Z")
    stats = m.merge_document(
        [
            item(
                "method", "Ritualist Aurabot Duo", Q1, aliases=["RAB duo"],
                mechanics=["Breach", "Delirium"], party_size_min=2, party_size_max=2,
                atlas_setup="Breach + delirium", profit_claim="5 div/h",
                roles=[{"role": "aurabot", "count": 1, "build_hint": "Ritualist Aurabot"},
                       {"role": "carry", "count": 1, "build_hint": None}],
            ),
            item("build", "Ritualist Aurabot", Q1, role="aurabot", class_name="Witch",
                 key_skills=["Presence", "Banner"], key_items=["Gravebind"]),
            item("mechanic", "Rarity in party", "rarity is not shared",
                 statement="Rarity is not shared"),
        ],
        src,
        "2026-05-20T10:00:00Z",
    )  # fmt: skip
    assert stats.items == 3 and stats.claims == 3
    assert {t: len(v) for t, v in stats.new.items()} == {"method": 1, "build": 1, "mechanic": 1}
    mid = next(iter(stats.new["method"]))
    method = kb.get_method(conn, mid)
    assert method["created_by"] == "research" and method["status"] == "active"
    assert method["first_seen_at"] == "2026-05-20T10:00:00Z"
    assert method["mechanics"] == ["Breach", "Delirium"]
    assert {r["role"] for r in method["roles"]} == {"aurabot", "carry"}
    aurabot_role = next(r for r in method["roles"] if r["role"] == "aurabot")
    assert aurabot_role["build_id"] == next(iter(stats.new["build"]))  # linked to the build
    assert kb.find_by_alias(conn, lid, "method", "rab duo") == mid
    assert kb.find_by_alias(conn, lid, "method", "Ritualist  Aurabot-Duo") == mid
    build = kb.get_build(conn, next(iter(stats.new["build"])))
    assert [s["skill_name"] for s in build["skills"]] == ["Presence", "Banner"]
    assert [i["item_name"] for i in build["items"]] == ["Gravebind"]
    claim = _claims(conn, "method", mid)[0]
    assert claim["quote"] == Q1 and claim["quote_verified"] == 1.0
    assert claim["data"]["name"] == "Ritualist Aurabot Duo"


def test_merge_existing_locked(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    locked = kb.create_method(
        conn, lid, name="Ritualist Aurabot", summary="manual text", locked=1,
        atlas_setup=None, created_by="user",
    )  # fmt: skip
    kb.add_alias(conn, lid, "method", locked, "Ritualist Aurabot")
    loose = kb.create_method(
        conn, lid, name="Breach Carry", atlas_setup="keep me", mechanics_json=["Breach"],
        created_by="user",
    )  # fmt: skip
    kb.add_alias(conn, lid, "method", loose, "Breach Carry")
    kb.set_method_roles(conn, loose, [{"role": "carry", "count": 1}])
    src = add_source(conn, "https://r/2")
    m = _merger(conn)
    # fuzzy hit (ratio .97) on the locked method: claim only, fields unchanged
    stats = m.merge_document(
        [item("method", "Ritualist Aura-bot", Q1, atlas_setup="NEW", profit_claim="NEW",
              party_size_min=2, mechanics=["Ritual"], roles=[{"role": "support", "count": 2}])],
        src, None,
    )  # fmt: skip
    assert stats.new == {} and stats.updated == {"method": {locked}}
    row = kb.get_method(conn, locked)
    assert row["summary"] == "manual text" and row["atlas_setup"] is None
    assert row["profit_claim"] is None and row["party_size_min"] is None
    assert row["mechanics"] == [] and row["roles"] == []
    assert len(_claims(conn, "method", locked)) == 1
    assert kb.find_by_alias(conn, lid, "method", "Ritualist Aura-bot") == locked

    # unlocked: fill empties only, union lists
    stats = m.merge_document(
        [item("method", "breach carry", Q1, atlas_setup="OTHER", profit_claim="3 div/h",
              mechanics=["breach", "Delirium"], roles=[{"role": "carry", "count": 2},
                                                          {"role": "aurabot", "count": 1}])],
        src, None,
    )  # fmt: skip
    row = kb.get_method(conn, loose)
    assert stats.updated == {"method": {loose}}
    assert row["atlas_setup"] == "keep me" and row["profit_claim"] == "3 div/h"
    assert row["mechanics"] == ["Breach", "Delirium"]
    assert {(r["role"], r["count"]) for r in row["roles"]} == {("carry", 2), ("aurabot", 1)}
    # the very same claim twice is not duplicated
    m.merge_document([item("method", "breach carry", Q1)], src, None)
    assert len(_claims(conn, "method", loose)) == 1


def test_fuzzy_and_adjudication(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    base = kb.create_method(conn, lid, name="Delirium Party Farm")
    kb.add_alias(conn, lid, "method", base, "Delirium Party Farm")
    src = add_source(conn, "https://r/3")

    # ratio >= .88 -> same entity, no LLM call
    llm = FakeLlm(lambda cls, user: SameAnswer(same=False))
    m = _merger(conn, llm)
    assert m.match("method", ["Delirium Party Farmin"]) == base
    assert llm.calls == []

    # .75-.88 -> adjudicated by the LLM
    name = "Delirium Party Farming Setup"
    yes = FakeLlm(lambda cls, user: SameAnswer(same=True))
    assert _merger(conn, yes).match("method", [name]) == base
    assert yes.count("SameAnswer") == 1 and name in yes.calls[0][1]

    no = FakeLlm(lambda cls, user: SameAnswer(same=False))
    assert _merger(conn, no).match("method", [name]) is None

    # LLM error or no LLM at all -> default "different"
    boom = FakeLlm(lambda cls, user: ExtractionError("nope"))
    assert _merger(conn, boom).match("method", [name]) is None
    assert _merger(conn, None).match("method", [name]) is None

    # below .75 -> new entity without asking
    far = FakeLlm(lambda cls, user: SameAnswer(same=True))
    assert _merger(conn, far).match("method", ["Totally Different Thing"]) is None
    assert far.calls == []

    # call gate (budget) blocks adjudication
    gated = Merger(conn, lid, None, yes, now=NOW, call_gate=lambda: False)
    assert gated.match("method", [name]) is None

    # end to end: "different" creates a second method
    _merger(conn, no).merge_document([item("method", name, Q1)], src, None)
    assert len(kb.list_methods(conn, lid)) == 2
    # word order does not matter
    assert _merger(conn).match("method", ["Party Farm Delirium"]) == base


def _fact(
    conn: sqlite3.Connection, merger: Merger, src: int, statement: str, quote: str, verified=1.0
):
    stats = merger.merge_document(
        [item("mechanic", "Rarity in party", quote, verified, statement=statement)], src, None
    )
    (ids,) = (stats.new or stats.updated).values()
    return next(iter(ids))


def _status(conn: sqlite3.Connection, fid: int) -> str:
    return conn.execute("SELECT status FROM mechanics_facts WHERE id = ?", (fid,)).fetchone()[0]


def test_contradiction(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    s1 = add_source(conn, "https://a/1", "reddit")
    s2 = add_source(conn, "https://b/2", "youtube")
    llm = FakeLlm(lambda cls, user: ContradictAnswer(contradict=True))
    m = _merger(conn, llm)
    f1 = _fact(conn, m, s1, "Item rarity is shared with the whole party", "rarity is shared")
    assert _status(conn, f1) == "unverified" and llm.calls == []
    f2 = _fact(conn, m, s2, "Item rarity is not shared with the party", "rarity is not shared")
    assert f2 != f1
    assert _status(conn, f1) == "contradicted" and _status(conn, f2) == "contradicted"
    assert llm.count("ContradictAnswer") == 1
    assert len(kb.list_facts(conn, lid)) == 2

    # the LLM only gets asked when both quotes are verified
    other = conn.execute("SELECT id FROM leagues WHERE slug = 'standard'").fetchone()[0]
    m2 = Merger(conn, other, None, llm, now=NOW)
    a = m2.merge_document(
        [item("mechanic", "Loot", "q1 quote", 1.0, statement="Loot is shared")], s1, None
    )
    b = m2.merge_document(
        [item("mechanic", "Loot", "q2 quote", 0.0, statement="Loot is not shared")], s2, None
    )
    assert llm.count("ContradictAnswer") == 1  # unchanged
    ids = {i for s in (a, b) for v in s.new.values() for i in v}
    assert {_status(conn, i) for i in ids} == {"unverified"}

    # a "no contradiction" answer leaves both unverified
    llm_no = FakeLlm(lambda cls, user: ContradictAnswer(contradict=False))
    m3 = Merger(conn, other, None, llm_no, now=NOW)
    c = m3.merge_document(
        [item("mechanic", "Loot", "q3 quote", 1.0, statement="Loot is not shared at all")], s2, None
    )
    assert {_status(conn, i) for v in c.new.values() for i in v} == {"unverified"}


def test_two_verified_sources_verify_fact(conn: sqlite3.Connection) -> None:
    s1, s2, s3 = (add_source(conn, f"https://v/{i}") for i in (1, 2, 3))
    m = _merger(conn)
    f = _fact(conn, m, s1, "Rarity is not shared with the party", "quote one")
    assert _status(conn, f) == "unverified"
    # same statement from the same source again does not count twice
    assert _fact(conn, m, s1, "Rarity is not shared with the party", "quote one again") == f
    assert _status(conn, f) == "unverified"
    # an unverified quote from another source does not count either
    assert _fact(conn, m, s2, "Rarity is not shared with the party.", "fabricated", 0.0) == f
    assert _status(conn, f) == "unverified"
    assert _fact(conn, m, s3, "rarity is not shared with the party", "quote three") == f
    assert _status(conn, f) == "verified"
    # locked facts keep their status
    locked = kb.create_fact(conn, league_id(conn), topic="Locked topic", statement="X works")
    conn.execute("UPDATE mechanics_facts SET locked = 1 WHERE id = ?", (locked,))
    for s, q in ((s1, "a quote a"), (s2, "a quote b")):
        m.merge_document([item("mechanic", "Locked topic", q, statement="X works")], s, None)
    assert _status(conn, locked) == "unverified"
    assert len(_claims(conn, "mechanic", locked)) == 2


def test_role_build_link(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    src = add_source(conn, "https://r/9")
    m = _merger(conn)
    # hint arrives before the build exists -> unlinked
    stats = m.merge_document(
        [item("method", "Duo Farm", Q1,
              roles=[{"role": "aurabot", "count": 1, "build_hint": "Ritualist Aurabot"},
                     {"role": "carry", "count": 1, "build_hint": "Nobody Knows"}])],
        src, None,
    )  # fmt: skip
    mid = next(iter(stats.new["method"]))
    assert all(r["build_id"] is None for r in kb.get_method(conn, mid)["roles"])
    # the build appears later (another doc) -> the hint is linked, fuzzy hints too
    stats2 = m.merge_document([item("build", "Ritualist Aurabot", Q1, role="aurabot")], src, None)
    bid = next(iter(stats2.new["build"]))
    roles = {r["role"]: r for r in kb.get_method(conn, mid)["roles"]}
    assert (
        roles["aurabot"]["build_id"] == bid
        and roles["aurabot"]["build_name"] == "Ritualist Aurabot"
    )
    assert roles["carry"]["build_id"] is None and roles["carry"]["build_hint"] == "Nobody Knows"
    # a fuzzy hint ("Ritualist Aura-bot") links straight away
    stats3 = m.merge_document(
        [item("method", "Trio Farm", Q1, roles=[{"role": "support", "count": 1,
                                                  "build_hint": "Ritualist Aura-bot"}])],
        src, None,
    )  # fmt: skip
    mid3 = next(iter(stats3.new["method"]))
    assert kb.get_method(conn, mid3)["roles"][0]["build_id"] == bid
    assert lid == kb.get_method(conn, mid3)["league_id"]


def test_before_league_flag(conn: sqlite3.Connection) -> None:
    from datetime import datetime

    before = datetime(2026, 5, 1, tzinfo=UTC)
    m = Merger(conn, league_id(conn), None, None, now=NOW, before_league=before)
    src_old = add_source(conn, "https://r/old", published="2026-04-01T10:00:00Z")
    src_new = add_source(conn, "https://r/new", published="2026-05-20T10:00:00Z")
    old_stats = m.merge_document(
        [item("mechanic", "Old Mechanic", "old quote", statement="old")],
        src_old,
        "2026-04-01T10:00:00Z",
    )
    new_stats = m.merge_document(
        [item("mechanic", "New Mechanic", "new quote", statement="new")],
        src_new,
        "2026-05-20T10:00:00Z",
    )
    old_id = next(iter(old_stats.new["mechanic"]))
    new_id = next(iter(new_stats.new["mechanic"]))
    old_claim = _claims(conn, "mechanic", old_id)[0]
    assert old_claim["data"]["before_league"] is True
    new_claim = _claims(conn, "mechanic", new_id)[0]
    assert "before_league" not in new_claim["data"]


def test_before_league_confirmed_by_league_name_or_patch(conn: sqlite3.Connection) -> None:
    """D3: a pre-league claim whose league_or_patch names this league is flagged confirmed."""
    from datetime import datetime

    conn.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, status) VALUES "
        "('conquerors', 'Conquerors of Wraeclast', '1.0.2', '2026-05-01T00:00:00Z', 'current')"
    )
    cid = int(conn.execute("SELECT id FROM leagues WHERE slug = 'conquerors'").fetchone()["id"])
    before = datetime(2026, 5, 1, tzinfo=UTC)
    m = Merger(conn, cid, None, None, now=NOW, before_league=before)
    cases = {
        # names the league (and its 1.0 patch) -> confirmed, not before_league
        "works": ("Works in 1.0 Conquerors of Wraeclast", True),
        "slug": ("conquerors-league build", True),
        # other patch / near-miss version / no statement -> plain before_league
        "oldpatch": ("0.4", False),
        "eleven": ("11.0", False),  # "1.0" must not match inside "11.0"
        "none": (None, False),
    }
    for tag, (lop, confirmed) in cases.items():
        src = add_source(conn, f"https://r/{tag}", published="2026-04-01T10:00:00Z")
        stats = m.merge_document(
            [item("mechanic", f"M {tag}", "old quote", statement=tag, league=lop)],
            src,
            "2026-04-01T10:00:00Z",
        )
        mid = next(iter(stats.new["mechanic"]))
        data = _claims(conn, "mechanic", mid)[0]["data"]
        if confirmed:
            assert data.get("before_league_confirmed") is True, tag
            assert "before_league" not in data, tag
        else:
            assert data.get("before_league") is True, tag
            assert "before_league_confirmed" not in data, tag


# --- T32: setup details, tablets/maps, est_div_per_hour -----------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12 div/h", 12.0),
        ("~30 divines per hour", 30.0),
        ("10 div an hour", 10.0),
        ("Roughly 2.5 divs/hr with a juiced map", 2.5),
        ("10-15 div/h", 12.5),
        ("5 div per map", None),
        ("about 40 div per 10 maps", None),
        ("12 div/h solo, 30 div/h in party", None),
        ("great profit", None),
        ("", None),
        (None, None),
        ("5000 div/h", None),
    ],
)
def test_parse_div_per_hour(text: str | None, expected: float | None) -> None:
    assert parse_div_per_hour(text) == expected


def test_build_extras_fill_only_empty_and_respect_lock(conn: sqlite3.Connection) -> None:
    m = _merger(conn)
    s1 = add_source(conn, "https://r/1")
    s2 = add_source(conn, "https://r/2")
    first = item(
        "build", "Ritualist Aurabot", Q1, role="aurabot", class_name="Witch",
        playstyle="Stands back and buffs", budget_tier="mid", party_size_min=3,
        party_size_max=6, pob_url="https://pobb.in/abcdef",
    )  # fmt: skip
    stats = m.merge_document([first], s1, None)
    bid = next(iter(stats.new["build"]))
    b = kb.get_build(conn, bid)
    assert (b["playstyle"], b["budget_tier"], b["party_size_min"], b["party_size_max"]) == (
        "Stands back and buffs", "mid", 3, 6,
    )  # fmt: skip
    assert b["pob_url"] == "https://pobb.in/abcdef"
    second = item(
        "build", "Ritualist Aurabot", Q1, role="aurabot", playstyle="Other", budget_tier="high",
        party_size_min=1, pob_url="https://pobb.in/zzzzzz",
    )  # fmt: skip
    m.merge_document([second], s2, None)
    b = kb.get_build(conn, bid)
    assert (b["playstyle"], b["budget_tier"], b["party_size_min"]) == (
        "Stands back and buffs",
        "mid",
        3,
    )
    assert b["pob_url"] == "https://pobb.in/abcdef"
    # a locked build is never touched; an off-site pob_url is never stored
    kb.update_build(conn, bid, respect_lock=False, locked=1, playstyle=None, pob_url=None)
    m.merge_document([second], s2, None)
    b = kb.get_build(conn, bid)
    assert b["playstyle"] is None and b["pob_url"] is None
    kb.update_build(conn, bid, respect_lock=False, locked=0)
    m.merge_document(
        [item("build", "Ritualist Aurabot", Q1, role="aurabot", pob_url="https://evil.test/x")],
        s2,
        None,
    )
    assert kb.get_build(conn, bid)["pob_url"] is None


def test_method_setup_items_add_only_and_normalized(conn: sqlite3.Connection) -> None:
    m = _merger(conn)
    s1 = add_source(conn, "https://r/1")
    s2 = add_source(conn, "https://r/2")
    stats = m.merge_document(
        [
            item(
                "method", "Ritualist Aurabot Duo", Q1, party_size_min=2,
                tablets=["Breach Tablet", " breach  tablet ", ""], map_types=["Vaal Temple"],
                waystone_mods=["Rarity of Items found"], profit_claim="~30 divines per hour",
            )
        ],
        s1,
        None,
    )  # fmt: skip
    mid = next(iter(stats.new["method"]))
    got = [
        (i["kind"], i["name"], i["priority"], i["source"]) for i in kb.get_method_items(conn, mid)
    ]
    assert got == [
        ("tablet", "Breach Tablet", "core", "research"),
        ("waystone_mod", "Rarity of Items found", "core", "research"),
        # "Vaal Temple" is not one of the 128 catalog maps -> kind 'other' (H2)
        ("other", "Vaal Temple", "core", "research"),
    ]
    assert kb.get_method(conn, mid)["est_div_per_hour"] == 30.0
    m.merge_document(
        [
            item(
                "method", "Ritualist Aurabot Duo", Q1, party_size_min=2,
                tablets=["breach tablet", "Delirium Tablet"], profit_claim="9 div/h",
            )
        ],
        s2,
        None,
    )  # fmt: skip
    names = [i["name"] for i in kb.get_method_items(conn, mid)]
    assert names.count("Breach Tablet") == 1 and "Delirium Tablet" in names
    assert kb.get_method(conn, mid)["est_div_per_hour"] == 30.0  # never overwritten
    # a user-added item is kept, and a locked method gets nothing new
    kb.add_method_items(conn, mid, [{"kind": "other", "name": "Mine", "source": "user"}])
    kb.update_method(conn, mid, respect_lock=False, locked=1)
    m.merge_document(
        [item("method", "Ritualist Aurabot Duo", Q1, tablets=["New Tablet"])], s2, None
    )
    names = [i["name"] for i in kb.get_method_items(conn, mid)]
    assert "Mine" in names and "New Tablet" not in names


def _tablets(conn: sqlite3.Connection, mid: int) -> dict[str, dict]:
    return {i["name"]: i for i in kb.get_method_items(conn, mid) if i["kind"] == "tablet"}


def test_tablet_count_and_mods_stored_then_unioned(conn: sqlite3.Connection) -> None:
    m = _merger(conn)
    s1 = add_source(conn, "https://r/1")
    s2 = add_source(conn, "https://r/2")
    claim = MethodItem.model_validate(  # A4: schema output (model_dump) goes straight to merge
        {
            "name": "Ritualist Aurabot Duo",
            "evidence_quote": Q1,
            "tablets": [
                "Breach Tablet",
                {"name": "Precursor Tablet", "count": 4, "mods": ["Map has 2 additional Breaches"]},
            ],
        }
    ).model_dump()
    stats = m.merge_document(
        [item("method", "Ritualist Aurabot Duo", Q1, party_size_min=2, tablets=claim["tablets"])],
        s1,
        None,
    )
    mid = next(iter(stats.new["method"]))
    got = _tablets(conn, mid)
    assert got["Breach Tablet"]["count"] is None and got["Breach Tablet"]["mods"] == []
    assert got["Precursor Tablet"]["count"] == 4
    assert got["Precursor Tablet"]["mods"] == ["Map has 2 additional Breaches"]
    # A5: a later claim unions mods (case-insensitive), keeps the first count, fills gaps
    m.merge_document(
        [
            item(
                "method", "Ritualist Aurabot Duo", Q1, party_size_min=2,
                tablets=[
                    {"name": "precursor tablet", "count": 6, "mods": [
                        "map has 2 additional breaches", "Rare monsters +30%"]},
                    {"name": "Breach Tablet", "count": 3, "mods": ["Breach splits"], "note": "x3"},
                    {"name": "Breach Tablet", "mods": ["Breach splits", "More Breaches"]},
                ],
            )
        ],
        s2,
        None,
    )  # fmt: skip
    got = _tablets(conn, mid)
    pre = got["Precursor Tablet"]
    assert pre["count"] == 4 and pre["mods"] == [
        "Map has 2 additional Breaches",
        "Rare monsters +30%",
    ]
    assert pre["note"] == "also seen with x6"
    br = got["Breach Tablet"]
    assert br["count"] == 3 and br["note"] == "x3"
    assert br["mods"] == ["Breach splits", "More Breaches"]
    assert len(got) == 2


def test_differing_count_note_keeps_hint_and_claim_note(conn: sqlite3.Connection) -> None:
    m = _merger(conn)
    s1 = add_source(conn, "https://r/1")
    s2 = add_source(conn, "https://r/2")
    name = "Ritualist Aurabot Duo"
    stats = m.merge_document(
        [item("method", name, Q1, tablets=[{"name": "T", "count": 2}])], s1, None
    )
    mid = next(iter(stats.new["method"]))
    claim = {"name": "T", "count": 5, "note": "per tower"}
    m.merge_document([item("method", name, Q1, tablets=[claim])], s2, None)
    got = _tablets(conn, mid)["T"]
    assert got["count"] == 2 and got["note"] == "also seen with x5 (per tower)"


def test_ambiguous_rate_leaves_est_empty(conn: sqlite3.Connection) -> None:
    m = _merger(conn)
    s1 = add_source(conn, "https://r/1")
    stats = m.merge_document(
        [item("method", "Rarity Duo", Q1, party_size_min=2, profit_claim="5 div per map")], s1, None
    )
    assert kb.get_method(conn, next(iter(stats.new["method"])))["est_div_per_hour"] is None


def test_catalog_name_preferred_for_tablets_and_maps(monkeypatch: pytest.MonkeyPatch) -> None:
    class Hit:
        name = "Breach Precursor Tablet"

    class Cat:
        def lookup(self, name: str, kind: str | None = None):
            return Hit() if kind == "tablet" and "breach" in name.lower() else None

    monkeypatch.setattr(merge_mod, "_catalog", lambda: Cat())
    assert canonical_item_name("tablet", "breach tablet") == "Breach Precursor Tablet"
    assert canonical_item_name("tablet", "Unknown Tablet") == "Unknown Tablet"
    assert canonical_item_name("waystone_mod", "breach tablet") == "breach tablet"
    monkeypatch.setattr(merge_mod, "_catalog", lambda: None)
    assert canonical_item_name("tablet", "breach  tablet") == "breach tablet"


def test_text_skill_upgrades_pob_row(conn: sqlite3.Connection) -> None:
    """A3: a text skill that exists as a pob row replaces it (fresh row, text order kept)."""
    from poe2gp.research.gear import main_skill_of

    m = _merger(conn)
    src = add_source(conn, "https://r/up1", published="2026-05-20T10:00:00Z")
    stats = m.merge_document(
        [item("build", "Ritualist Aurabot", Q1, role="aurabot", class_name="Witch",
              key_skills=["Presence"])],
        src, "2026-05-20T10:00:00Z",
    )  # fmt: skip
    bid = next(iter(stats.new["build"]))
    conn.execute("DELETE FROM build_skills WHERE build_id = ?", (bid,))
    kb.add_build_skills(conn, bid, [{"skill_name": "A"}, {"skill_name": "B"}], origin="pob")
    assert main_skill_of(conn, bid) is None
    src2 = add_source(conn, "https://r/up2", published="2026-05-21T10:00:00Z")
    m.merge_document(
        [item("build", "Ritualist Aurabot", Q1, role="aurabot", class_name="Witch",
              key_skills=["B"])],
        src2, "2026-05-21T10:00:00Z",
    )  # fmt: skip
    rows = [(r["skill_name"], r["origin"]) for r in kb.get_build(conn, bid)["skills"]]
    assert sorted(rows) == [("A", "pob"), ("B", "text")]  # one B row only
    assert main_skill_of(conn, bid) == "B"
    # a text skill added later still comes after the replaced row
    kb.add_build_skills(conn, bid, [{"skill_name": "a"}])
    assert main_skill_of(conn, bid) == "B"


def test_add_build_skills_origin(conn: sqlite3.Connection) -> None:
    bid = kb.create_build(conn, league_id(conn), name="B")
    kb.add_build_skills(conn, bid, [{"skill_name": "Arc"}])
    kb.add_build_skills(conn, bid, [{"skill_name": "Spark"}], origin="pob")
    kb.add_build_skills(conn, bid, [{"skill_name": "spark"}], origin="import")
    assert [(r["skill_name"], r["origin"]) for r in kb.get_build(conn, bid)["skills"]] == [
        ("Arc", "text"),
        ("spark", "import"),
    ]
    with pytest.raises(ValueError):
        kb.add_build_skills(conn, bid, [{"skill_name": "X"}], origin="nope")


def test_text_skill_collapses_duplicate_pob_rows(conn: sqlite3.Connection) -> None:
    bid = kb.create_build(conn, league_id(conn), name="B")
    conn.executemany(
        "INSERT INTO build_skills (build_id, skill_name, origin, note) VALUES (?, ?, 'pob', ?)",
        [(bid, "Arc", None), (bid, "arc", "kept note"), (bid, "Other", None)],
    )
    kb.add_build_skills(conn, bid, [{"skill_name": "Arc"}])
    rows = [(r["skill_name"], r["origin"], r["note"]) for r in kb.get_build(conn, bid)["skills"]]
    assert rows == [("Other", "pob", None), ("Arc", "text", "kept note")]


def test_character_urls_union_capped(conn: sqlite3.Connection) -> None:
    m = _merger(conn)
    s1 = add_source(conn, "https://r/1")
    s2 = add_source(conn, "https://r/2")
    a = [f"https://poe.ninja/poe2/characters/A{i}" for i in range(3)]
    stats = m.merge_document([item("build", "Ritualist Aurabot", Q1, character_urls=a)], s1, None)
    bid = next(iter(stats.new["build"]))
    assert kb.get_build(conn, bid)["character_urls"] == a
    # union: existing first, exact duplicates skipped, cap 6
    b = [f"https://poe.ninja/poe2/characters/B{i}" for i in range(4)]
    b.append(a[1])
    m.merge_document([item("build", "Ritualist Aurabot", Q1, character_urls=b)], s2, None)
    merged = kb.get_build(conn, bid)["character_urls"]
    assert merged == [*a, b[0], b[1], b[2]]  # a[1] dup skipped; cap 6 cuts b[3]
    # cap 6: later URLs cannot push older ones out
    c = [f"https://poe.ninja/poe2/characters/C{i}" for i in range(3)]
    m.merge_document([item("build", "Ritualist Aurabot", Q1, character_urls=c)], s2, None)
    assert kb.get_build(conn, bid)["character_urls"] == merged
    # NULL builds read as []
    bid2 = next(
        iter(
            m.merge_document(
                [item("build", "Marauder", Q1)], add_source(conn, "https://r/3"), None
            ).new["build"]
        )
    )
    assert kb.get_build(conn, bid2)["character_urls"] == []


def test_names_league_whole_words_only() -> None:
    from poe2gp.research.merge import _names_league

    n, s = "Conquerors of Wraeclast", "conquerorsofwraeclast"
    assert _names_league("Conquerors of Wraeclast league", n, s)
    assert _names_league("conquerorsofwraeclast", n, s)
    assert _names_league("CONQUERORS-OF-WRAECLAST", n, s)
    assert not _names_league("Conquerors of the Atlas", n, s)
    assert not _names_league("nonstandard", "Standard", "standard")
    assert _names_league("Standard league", "Standard", "standard")
    assert not _names_league("", n, s)
