"""Canonical mechanic vocabulary, key facts split, meme rejection and the tidy step (U6)."""

from __future__ import annotations

import json
import sqlite3

import pytest

from poe2gp import kb
from poe2gp.research import mechanics as mv

from .helpers import add_source, item, league_id
from .test_merge import Q1, _merger


def test_vocabulary_is_real_and_unique() -> None:
    names = mv.mechanic_names()
    assert len(names) == len(set(names)) >= 15
    for expected in ("Ritual", "Breach", "Delirium", "Expedition", "Trial of Chaos"):
        assert expected in names
    # the two trials are separate mechanics
    assert "Trial of the Sekhemas" in names


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ritual", "Ritual"),
        ("RITUALS", "Ritual"),
        ("Tribute", "Ritual"),
        ("Grand Expedition", "Expedition"),
        ("logbooks", "Expedition"),
        ("Genesis Tree", "Breach"),
        ("Trial of the Sekhemas", "Trial of the Sekhemas"),
        ("sekhemas", "Trial of the Sekhemas"),
        ("Trial of Chaos", "Trial of Chaos"),
        ("Verisium", "Runes of Aldur"),
        ("Waystones", "Mapping"),
        ("maps", "Mapping"),
        ("Tablets", "Tablets"),
    ],
)
def test_canonical_name(raw: str, expected: str) -> None:
    assert mv.split_mechanics([raw]) == ([expected], [])


def test_sentences_become_facts_and_tag_mentioned_mechanics() -> None:
    sentence = "Ritual sites in campaign and endgame: clear guards, activate effigy"
    mechs, facts = mv.split_mechanics(["Ritual", sentence, "464% item rarity", "P1 handles clear"])
    assert mechs == ["Ritual"]
    assert facts == [sentence, "464% item rarity", "P1 handles clear"]
    # a sentence mentioning a mechanic tags it (non-generic mechanics only)
    mechs, facts = mv.split_mechanics(["Everyone must hear Aoife's introduction before the Ritual"])
    assert mechs == ["Ritual"] and len(facts) == 1
    # generic words in a sentence do not tag; ascendancy names are not mechanics
    mechs, _ = mv.split_mechanics(
        ["T15 maps for leecher XP", "Abyssal Lich kills things", "Ritualist ascendancy rings"]
    )
    assert mechs == []


def test_short_phrase_is_mechanic_and_kept_as_fact() -> None:
    assert mv.split_mechanics(["Fully juiced Expeditions"]) == (
        ["Expedition"],
        ["Fully juiced Expeditions"],
    )


def test_nothing_is_lost_and_duplicates_dropped() -> None:
    raw = ["expedition", "Grand Expedition", "carry", "carry", "6 man party"]
    mechs, facts = mv.split_mechanics(raw)
    assert mechs == ["Expedition"]
    assert facts == ["carry", "6 man party"]


def test_merge_key_facts_from_extraction(conn: sqlite3.Connection) -> None:
    m = _merger(conn)
    s1 = add_source(conn, "https://r/1")
    stats = m.merge_document(
        [
            item(
                "method",
                "Ritual duo",
                Q1,
                mechanics=["Ritual"],
                key_facts=["Rewards are per player"],
            )
        ],
        s1,
        None,
    )
    row = kb.get_method(conn, next(iter(stats.new["method"])))
    assert row is not None
    assert row["mechanics"] == ["Ritual"] and row["facts"] == ["Rewards are per player"]


def test_method_schema_key_facts_capped() -> None:
    from poe2gp.research.schemas import MethodItem

    got = MethodItem(
        name="X", evidence_quote="q", key_facts=["a" * 300, "", 5, *[f"f{i}" for i in range(12)]]
    )
    assert len(got.key_facts) == 8 and len(got.key_facts[0]) == 200


def test_merge_splits_mechanics_and_accumulates_facts(conn: sqlite3.Connection) -> None:
    m = _merger(conn)
    s1, s2 = add_source(conn, "https://r/1"), add_source(conn, "https://r/2")
    stats = m.merge_document(
        [
            item(
                "method", "Ritual duo", Q1, mechanics=["ritual", "Party rewards cannot be rerolled"]
            )
        ],
        s1,
        None,
    )
    mid = next(iter(stats.new["method"]))
    row = kb.get_method(conn, mid)
    assert row is not None
    assert row["mechanics"] == ["Ritual"] and row["facts"] == ["Party rewards cannot be rerolled"]
    m.merge_document(
        [
            item(
                "method", "Ritual duo", Q1,
                mechanics=[
                    "Breach",
                    "Each player earns their own Tribute",
                    "party rewards cannot be rerolled",
                ],
            )
        ],
        s2,
        None,
    )  # fmt: skip
    row = kb.get_method(conn, mid)
    assert row is not None
    assert row["mechanics"] == ["Ritual", "Breach"]
    assert row["facts"] == [
        "Party rewards cannot be rerolled",
        "Each player earns their own Tribute",
    ]


# --- memes --------------------------------------------------------------------------------


def test_meme_reason_is_conservative() -> None:
    # the name itself says meme/joke/challenge
    assert mv.meme_reason("Joke build party", [], [])
    assert mv.meme_reason("Totem trio challenge run", [], [])
    # the extractor's own "Meme ... composition" label counts (it is a classification)
    assert mv.meme_reason("Six totem accountants", ["Meme six-character party composition"], [])
    # two distinct non-negated meme facts
    assert mv.meme_reason("X", [], ["a meme comp that is silly", "pure joke stack of ten"])
    # a single strong word, negated mentions and passing fun never reject
    for fact in (
        "This is no joke, 30 div/h",
        "Not a meme build, it really works",
        "started as a meme but turned out to be the best farm",
        "Leeching is fun but slower",
        "Played for fun by some, optimal for rarity",
        "a joke gem that is great",
    ):
        assert mv.meme_reason("Ritual party farming", [], [fact]) is None, fact
    assert mv.meme_reason("R", [], ["no joke", "not a meme", "started as a meme"]) is None
    # still surfaced as candidates for the admin
    assert mv.meme_candidate("R", [], ["a joke gem that is great"])
    assert mv.meme_candidate("Ritual party farming", [], ["Leeching is fun"]) is None


def test_negated_phrases_do_not_tag_mechanics() -> None:
    for text in ("no Breach", "without Delirium", "avoid Abyss", "Ritual isn't worth it"):
        mechs, facts = mv.split_mechanics([text])
        assert mechs == [] and facts == [text], text


def test_plain_english_and_simulacrum_splinters_not_aliases() -> None:
    assert mv.split_mechanics(["Simulacrum Splinters"])[0] == ["Simulacrum"]
    assert mv.split_mechanics(["breach splinters"])[0] == ["Breach"]
    for word in ("favour", "wager", "runic", "remnant", "effigy"):
        assert mv.canonical_name(word) is None, word
    assert mv.canonical_name("Ultimatum") == "Trial of Chaos"
    assert mv.canonical_name("Djinn Barya") == "Trial of the Sekhemas"


def test_facts_are_capped_first_seen_wins() -> None:
    old = [f"fact {i}" for i in range(mv.MAX_FACTS)]
    assert mv.merge_facts(old, ["newer fact"]) == old
    assert mv.merge_facts(["a"], ["a ", "b"]) == ["a", "b"]


def _method(conn: sqlite3.Connection, lid: int, name: str, **kw: object) -> int:
    return kb.create_method(conn, lid, name=name, **kw)


def test_tidy_methods_canonicalises_moves_facts_rejects_and_is_idempotent(
    conn: sqlite3.Connection,
) -> None:
    lid = league_id(conn)
    real = _method(
        conn, lid, "Ritual party farming",
        mechanics_json=["Ritual", "Tribute", "464% item rarity", "Leeching is fun but slower"],
    )  # fmt: skip
    meme = _method(
        conn, lid, "Six totem accountants", mechanics_json=["Meme six-character party composition"]
    )
    locked = _method(conn, lid, "Locked joke", mechanics_json=["Meme party composition"], locked=1)
    seeded = _method(conn, lid, "Seed joke", mechanics_json=["ritual"], created_by="user")
    candidate = _method(conn, lid, "Maybe silly", mechanics_json=["a joke gem that is great"])
    named = _method(conn, lid, "Duo mapping", mechanics_json=[])

    with conn:
        report = mv.tidy_methods(conn)
    assert report.rejected == [(meme, "Six totem accountants", report.rejected[0][2])]
    assert "Meme" in report.rejected[0][2]
    assert report.facts_moved == 4  # 2 real + 1 meme + 1 candidate; locked/user rows untouched
    assert [c[0] for c in report.candidates] == [candidate]

    got = kb.get_method(conn, real)
    assert got is not None
    assert got["mechanics"] == ["Ritual"]
    assert got["facts"] == ["464% item rarity", "Leeching is fun but slower"]
    assert got["status"] == "active"
    got = kb.get_method(conn, meme)
    assert got is not None
    assert got["status"] == "rejected" and got["facts"] == ["Meme six-character party composition"]
    got = kb.get_method(conn, locked)
    assert got is not None and got["status"] == "active"  # locked rows are skipped entirely
    assert got["mechanics"] == ["Meme party composition"] and got["facts"] == []
    got = kb.get_method(conn, seeded)
    assert got is not None and got["mechanics"] == ["ritual"]  # not research/carry: untouched
    got = kb.get_method(conn, candidate)
    assert got is not None and got["status"] == "active"  # a candidate is not rejected
    got = kb.get_method(conn, named)
    assert got is not None and got["mechanics"] == ["Mapping"]  # stated in the name

    before = conn.execute(
        "SELECT id, status, mechanics_json, facts_json FROM farm_methods ORDER BY id"
    ).fetchall()
    with conn:
        again = mv.tidy_methods(conn)
    assert (again.methods_changed, again.facts_moved, again.rejected) == (0, 0, [])
    after = conn.execute(
        "SELECT id, status, mechanics_json, facts_json FROM farm_methods ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in before] == [tuple(r) for r in after]
    assert json.loads(before[0]["facts_json"])


def test_rejected_methods_hidden_from_list(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    _method(conn, lid, "Real farm")
    _method(conn, lid, "Meme farm", status="rejected")
    assert [m["name"] for m in kb.list_methods(conn, lid)] == ["Real farm"]
