"""Canonical archetype clustering (T22): taxonomy, extraction schema, merge, recluster."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from poe2gp import db, kb
from poe2gp.cli import main
from poe2gp.config import Settings
from poe2gp.research import cluster, taxonomy
from poe2gp.research.backtest import compute_backtest
from poe2gp.research.cluster import ArchetypeAnswer, recluster_league
from poe2gp.research.errors import LlmError
from poe2gp.research.merge import Merger
from poe2gp.research.schemas import BuildItem, DocExtraction, MethodItem, inline_json_schema

from .helpers import FakeLlm, add_source, item, league_id

Q = "We run a rarity bot with a carry"
NOW = "2026-06-01T12:00:00Z"
RARITY = "rarity-culler-party"


def _merger(conn: sqlite3.Connection) -> Merger:
    return Merger(conn, league_id(conn), None, None, now=NOW)


def _methods(conn: sqlite3.Connection, lid: int) -> list[dict]:
    return kb.list_methods(conn, lid)


def _claim(conn, lid, etype, eid, url, published, name=None, verified=1.0):
    sid = add_source(conn, url, "reddit", published)
    kb.add_claim(
        conn,
        source_id=sid,
        league_id=lid,
        entity_type=etype,
        entity_id=eid,
        quote=url,
        quote_verified=verified,
        data={"name": name} if name else {},
    )
    return sid


# --- taxonomy ---------------------------------------------------------------------------


def test_taxonomy_loads_and_classifies() -> None:
    ids = taxonomy.archetype_ids()
    for needed in (
        "rarity-culler-party",
        "aurabot-carry-mapping",
        "juiced-expedition-party",
        "breach-party",
        "ritual-party",
        "delirium-party",
        "abyss-party",
        "trial-carry",
        "pinnacle-boss-carry",
        "leech-train",
        "campaign-coop",
        "duo-mapping",
    ):
        assert needed in ids
    cases = {
        "Temple Rarity Bot": RARITY,
        "Rarity/Cull Bot support for duos and groups": RARITY,
        "Full Party Rarity Bot + Banner Bot": RARITY,
        "6-Man Grand Expedition": "juiced-expedition-party",
        "Co-op Sekhemas Trial": "trial-carry",
        "Ascendancy Trial Boss Carry": "trial-carry",
        "Leecher Train (T15 six-player party)": "leech-train",
        "Chronomancer Aurabot Team Mapping": "aurabot-carry-mapping",
        "Aurabot + Carry + Culler party mapping": "aurabot-carry-mapping",
        "Duo T7 mapping without leechers": "duo-mapping",
        "Ritualist solo clear": taxonomy.OTHER,  # 'ritual' must not match 'Ritualist'
        "Four-role party model": taxonomy.OTHER,
    }
    for name, want in cases.items():
        assert taxonomy.classify_text([name]) == want, name


GENERAL_ARCHETYPES = (
    "castle-conquest",
    "citadel-farming",
    "high-tier-waystones",
    "ritual-farming",
    "expedition-farming",
    "essence-farming",
    "breach-farming",
    "delirium-farming",
    "abyss-farming",
    "gold-farming",
)


def test_general_archetypes_load_and_are_not_party() -> None:
    ids = taxonomy.archetype_ids()
    for needed in GENERAL_ARCHETYPES:
        assert needed in ids, needed
        assert needed not in taxonomy.PARTY_ARCHETYPES, needed


def test_general_archetype_classification() -> None:
    cases = {
        "Faction Castle Conquest": "castle-conquest",
        "Castle Hunting Grounds": "castle-conquest",
        "Conquerors Castle Hunting Grounds": "castle-conquest",
        "Castle Siege Treasury Farming": "castle-conquest",
        "High-Tier Waystone Maps (T15/T16) for Divine Orbs": "high-tier-waystones",
        "High-Tier Waystone Maps (Tier 15-16)": "high-tier-waystones",
        "Breach farming": "breach-farming",
        "Breach party farming": "breach-party",
        "Ritual on Every Map": "ritual-farming",
        "Rite Chains": "ritual-farming",
        "Ritual party farming": "ritual-party",
        "6-Man Grand Expedition": "juiced-expedition-party",
        "Essence farming": "essence-farming",
    }
    for name, want in cases.items():
        assert taxonomy.classify_text([name]) == want, name


def test_party_variants_name_existing_party_archetypes() -> None:
    ids = taxonomy.archetype_ids()
    variants = [
        (a.id, a.party_variant)
        for a in taxonomy.load_taxonomy().archetypes
        if a.party_variant is not None
    ]
    assert variants, "expected general archetypes with a party_variant"
    for general_id, variant in variants:
        assert variant in ids, variant
        assert variant.endswith("-party"), variant
        assert general_id not in taxonomy.PARTY_ARCHETYPES, general_id


def test_party_markers_switch_to_the_party_variant() -> None:
    cases = {
        "Party ritual farming": "ritual-party",
        "Group ritual farming": "ritual-party",
        "ritual tribute party farming": "ritual-party",
        "multiplayer ritual tribute party": "ritual-party",
        "grouped breach splinter farming": "breach-party",
        "Party breach farming": "breach-party",
        "Party delirium farming simulacrum": "delirium-party",
        "Party abyss farming": "abyss-party",
        "Aldur's Saga grand expedition farming": "juiced-expedition-party",
    }
    for name, want in cases.items():
        assert taxonomy.classify_text([name]) == want, name


def test_generic_party_words_stay_in_their_own_archetype() -> None:
    cases = {
        "Duo juiced mapping": "duo-mapping",
        "Aurabot carry T16 juiced mapping": "aurabot-carry-mapping",
        "Leech party breach": "leech-train",
        "Duo T16 juiced mapping": "duo-mapping",  # tie with high-tier-waystones (t16)
        "T16 mapping": "high-tier-waystones",  # no party word: stays general
        "Solo breach farming (no party needed)": "breach-farming",
        "Breach farming solo or group": "breach-farming",
    }
    for name, want in cases.items():
        assert taxonomy.classify_text([name]) == want, name


def test_general_ids_exist_and_are_not_party() -> None:
    ids = set(taxonomy.archetype_ids())
    services = {"leech-train", "trial-carry", "pinnacle-boss-carry"}
    # every non-party, non-service archetype must be listed, or it loses the party handover
    assert ids - taxonomy.PARTY_ARCHETYPES - services == set(taxonomy._GENERAL_IDS)
    for general_id in taxonomy._GENERAL_IDS:
        assert general_id in ids, general_id
        assert general_id not in taxonomy.PARTY_ARCHETYPES, general_id


def test_schema_archetype_mapping() -> None:
    assert MethodItem(name="x", evidence_quote="q").archetype == "other"
    assert (
        MethodItem(name="x", archetype="Rarity_Culler_Party", evidence_quote="q").archetype
        == RARITY
    )
    assert MethodItem(name="x", archetype="made-up", evidence_quote="q").archetype == "other"
    assert MethodItem(name="x", archetype=7, evidence_quote="q").archetype == "other"  # type: ignore[arg-type]
    assert BuildItem(name="b", main_skill=" Eye Shot ", evidence_quote="q").main_skill == "Eye Shot"
    ex = DocExtraction.model_validate(
        {
            "relevant": True,
            "methods": [{"name": "m", "archetype": "breach-party", "evidence_quote": "q"}],
        }
    )
    assert ex.methods[0].archetype == "breach-party"
    enum = inline_json_schema(DocExtraction)["properties"]["methods"]["items"]["properties"][
        "archetype"
    ]["enum"]
    assert "other" in enum and RARITY in enum


def test_build_key() -> None:
    assert taxonomy.build_key("culler", "Ritualist", "Huntress", None) == (
        "culler|ritualist",
        "Ritualist Rarity culler",
    )
    # role refined from the name, ascendancy found in the name, class-only fallback
    assert (
        taxonomy.build_key("aurabot", None, None, None, "464% Rarity Ritualist")[0]
        == "culler|ritualist"
    )  # type: ignore[index]
    assert taxonomy.build_key("curse", None, "Witch", None) == (
        "curse|witch",
        "Witch Curse support",
    )
    assert (
        taxonomy.build_key("support", "Mercenary/Warrior", None, None, "Banner Bot")[0]
        == "support|mercenary"
    )  # type: ignore[index]
    assert taxonomy.build_key("carry", "Deadeye", None, "Eye Shot")[0] == "carry|deadeye|eye shot"  # type: ignore[index]
    assert taxonomy.build_key("carry", "Deadeye", None, None) is None  # no main skill
    assert taxonomy.build_key("aurabot", None, None, None, "Aura Bot") is None  # nothing to key on
    assert taxonomy.build_key("flex", "Lich", None, None) is None


def test_defining_uniques_load() -> None:
    assert taxonomy.defining_uniques() == ("Doryani's Prototype", "Sacred Flame")


def test_build_key_defining_unique() -> None:
    unique = "Doryani's Prototype"
    normed = taxonomy.norm(unique)
    # support branch: the defining unique joins key and name
    key, name = taxonomy.build_key(
        "support", "Tactician", None, None, "Banner Bot", key_items=[unique]
    )
    assert key == f"support|tactician|{normed}"  # type: ignore[union-attr]
    assert name == f"Tactician Support ({unique})"  # type: ignore[union-attr]
    # without key_items (or with an unrelated one): unchanged
    assert taxonomy.build_key("support", "Tactician", None, None, "Banner Bot") == (
        "support|tactician",
        "Tactician Support",
    )
    assert taxonomy.build_key(
        "support", "Tactician", None, None, "Banner Bot", key_items=["Gravebind"]
    ) == ("support|tactician", "Tactician Support")
    # carry branch: same suffix rule
    assert taxonomy.build_key(
        "carry", "Deadeye", None, "Eye Shot", None, key_items=["Sacred Flame"]
    ) == (
        f"carry|deadeye|eye shot|{taxonomy.norm('Sacred Flame')}",
        "Deadeye Eye Shot carry (Sacred Flame)",
    )
    # first match in taxonomy order wins when several are carried
    assert taxonomy.build_key(
        "carry", "Deadeye", None, "Eye Shot", key_items=["Sacred Flame", unique]
    )[0].endswith(f"|{normed}")


# --- merge ------------------------------------------------------------------------------


def test_merge_methods_into_canonical(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    m = _merger(conn)
    s1 = add_source(conn, "https://r/1", published="2026-05-20T10:00:00Z")
    s2 = add_source(conn, "https://r/2", published="2026-05-21T10:00:00Z")
    s3 = add_source(conn, "https://r/3", published="2026-05-22T10:00:00Z")
    m.merge_document(
        [item("method", "Rarity Bot Duo", Q, archetype=RARITY, party_size_min=2, party_size_max=2)],
        s1,
        None,
    )
    m.merge_document(
        [
            item(
                "method",
                "Full Party Rarity Bot",
                "q2",
                archetype=RARITY,
                party_size_min=3,
                party_size_max=6,
                aliases=["RB party"],
            )
        ],
        s2,
        None,
    )
    # LLM said "other" but the name clearly hits the keywords -> fallback
    stats = m.merge_document(
        [item("method", "Temple Rarity Bot", "q3", archetype="other")], s3, None
    )
    assert stats.new == {}
    rows = _methods(conn, lid)
    assert len(rows) == 1
    row = kb.get_method(conn, rows[0]["id"])
    assert row["name"] == "Rarity bot / culler party mapping" and row["created_by"] == "research"
    assert (row["party_size_min"], row["party_size_max"]) == (2, 6)  # widened across variants
    for alias in ("rarity bot duo", "full party rarity bot", "rb party", "temple rarity bot"):
        assert kb.find_by_alias(conn, lid, "method", alias) == row["id"]
    assert cluster.variants(conn, "method", row["id"]) == [
        ("Full Party Rarity Bot", 1),
        ("Rarity Bot Duo", 1),
        ("Temple Rarity Bot", 1),
    ]
    assert len(kb.claims_for(conn, "method", row["id"])) == 3


def test_other_archetype_keeps_fuzzy_path(conn: sqlite3.Connection) -> None:
    m = _merger(conn)
    s = add_source(conn, "https://r/1")
    m.merge_document([item("method", "Spark pair farming", Q)], s, None)
    m.merge_document([item("method", "Spark pair farming", "q2")], s, None)
    assert [r["name"] for r in _methods(conn, league_id(conn))] == ["Spark pair farming"]


def test_merge_builds_by_key(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    m = _merger(conn)
    s1, s2, s3, s4 = (add_source(conn, f"https://b/{i}") for i in range(4))
    m.merge_document(
        [
            item(
                "build",
                "Ritualist Rarity/Cull Bot",
                Q,
                role="culler",
                ascendancy="Ritualist",
                key_skills=["Spark"],
            )
        ],
        s1,
        None,
    )
    m.merge_document(
        [
            item(
                "build",
                "Gravebind Rarity Culler (Huntress)",
                "q2",
                role="culler",
                class_name="Huntress",
                ascendancy="Ritualist / Huntress",
            )
        ],
        s2,
        None,
    )
    m.merge_document(
        [item("build", "464% Rarity Ritualist", "q3", role="aurabot", ascendancy="Ritualist")],
        s3,
        None,
    )  # role refined to culler
    builds = kb.list_builds(conn, lid)
    assert len(builds) == 1 and builds[0]["name"] == "Ritualist Rarity culler"
    assert len(kb.claims_for(conn, "build", builds[0]["id"])) == 3
    assert kb.find_by_alias(conn, lid, "build", "464% Rarity Ritualist") == builds[0]["id"]

    # carries are keyed by (ascendancy, main skill)
    m.merge_document(
        [
            item(
                "build",
                "Eye Shot Deadeye",
                "q4",
                role="carry",
                ascendancy="Deadeye",
                main_skill="Eye Shot",
            )
        ],
        s4,
        None,
    )
    m.merge_document(
        [
            item(
                "build",
                "Deadeye Eye Shot carry",
                "q5",
                role="carry",
                ascendancy="Deadeye",
                main_skill="eye shot",
            )
        ],
        s4,
        None,
    )
    m.merge_document(
        [
            item(
                "build",
                "Lightning Arrow Deadeye",
                "q6",
                role="carry",
                ascendancy="Deadeye",
                main_skill="Lightning Arrow",
            )
        ],
        s4,
        None,
    )
    names = sorted(b["name"] for b in kb.list_builds(conn, lid))
    assert names == [
        "Deadeye Eye Shot carry",
        "Deadeye Lightning Arrow carry",
        "Ritualist Rarity culler",
    ]
    carry = next(b for b in kb.list_builds(conn, lid) if b["name"] == "Deadeye Eye Shot carry")
    assert [s["skill_name"] for s in kb.get_build(conn, carry["id"])["skills"]] == ["Eye Shot"]
    # unknown key fields -> old fuzzy path
    m.merge_document([item("build", "Mana Guardian", "q7", role="support")], s4, None)
    assert len(kb.list_builds(conn, lid)) == 4


def test_locked_canonical_gets_claims_only(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    name = taxonomy.load_taxonomy().get(RARITY).name
    locked = kb.create_method(conn, lid, name=name, summary="manual", locked=1, created_by="user")
    kb.add_alias(conn, lid, "method", locked, name)
    s = add_source(conn, "https://r/1")
    stats = _merger(conn).merge_document(
        [
            item(
                "method",
                "Rarity Bot Duo",
                Q,
                archetype=RARITY,
                atlas_setup="x",
                party_size_min=2,
                mechanics=["Breach"],
            )
        ],
        s,
        None,
    )
    assert stats.updated == {"method": {locked}}
    row = kb.get_method(conn, locked)
    assert row["summary"] == "manual" and row["atlas_setup"] is None and row["mechanics"] == []
    assert len(kb.claims_for(conn, "method", locked)) == 1
    assert len(_methods(conn, lid)) == 1


# --- recluster --------------------------------------------------------------------------


def _legacy_world(conn: sqlite3.Connection) -> tuple[int, dict[str, int]]:
    """RoA-like: 4 spellings of one strategy (1 source each) + an unrelated + a locked one."""
    lid = league_id(conn, "runesofaldur")
    ids: dict[str, int] = {}
    day = {
        "Temple Rarity Bot": "2026-01-11T00:00:00Z",
        "Rarity Bot Duo": "2026-01-13T00:00:00Z",
        "Full Party Rarity Bot + Banner Bot": "2026-03-01T00:00:00Z",
        "Rarity/Cull Bot support for duos and groups": "2026-03-02T00:00:00Z",
    }
    for i, (name, pub) in enumerate(day.items()):
        mid = kb.create_method(
            conn,
            lid,
            name=name,
            created_by="research",
            mechanics_json=["rarity"],
            party_size_min=2 + i,
            first_seen_at=pub,
        )
        kb.add_alias(conn, lid, "method", mid, name)
        kb.add_alias(conn, lid, "method", mid, "shared alias" if i < 2 else f"alias {i}")
        kb.set_method_roles(
            conn, mid, [{"role": "culler", "count": 1}, {"role": "carry", "count": 1}]
        )
        _claim(conn, lid, "method", mid, f"https://x/{i}", pub, name=name)
        ids[name] = mid
    other = kb.create_method(conn, lid, name="Four-role party model", created_by="research")
    kb.add_alias(conn, lid, "method", other, "Four-role party model")
    ids["other"] = other
    locked = kb.create_method(conn, lid, name="Rarity Bot Locked", created_by="user", locked=1)
    kb.add_alias(conn, lid, "method", locked, "Rarity Bot Locked")
    _claim(
        conn,
        lid,
        "method",
        locked,
        "https://x/locked",
        "2026-01-12T00:00:00Z",
        name="Rarity Bot Locked",
    )
    ids["locked"] = locked
    return lid, ids


def test_recluster_dry_run_changes_nothing(conn: sqlite3.Connection) -> None:
    lid, ids = _legacy_world(conn)
    before = conn.execute("SELECT COUNT(*) FROM farm_methods").fetchone()[0]
    plan = recluster_league(conn, lid, dry_run=True)
    assert plan.merged_away == 3 and "merge #" in plan.render()
    assert conn.execute("SELECT COUNT(*) FROM farm_methods").fetchone()[0] == before
    assert conn.execute("SELECT COUNT(*) FROM entity_clusters").fetchone()[0] == 0
    assert kb.get_method(conn, ids["Temple Rarity Bot"])["name"] == "Temple Rarity Bot"


def test_recluster_moves_claims_and_dedupes(conn: sqlite3.Connection) -> None:
    lid, ids = _legacy_world(conn)
    plan = recluster_league(conn, lid)
    assert plan.merged_away == 3 and [m.id for m in plan.skipped_locked] == [ids["locked"]]
    names = sorted(m["name"] for m in _methods(conn, lid))
    assert names == [
        "Four-role party model",
        "Rarity Bot Locked",
        "Rarity bot / culler party mapping",
    ]
    keep = ids["Temple Rarity Bot"]  # equal claims -> lowest id; renamed to the archetype name
    row = kb.get_method(conn, keep)
    assert row["name"] == "Rarity bot / culler party mapping"
    assert (row["party_size_min"], row["party_size_max"]) == (2, None)
    assert len(kb.claims_for(conn, "method", keep)) == 4
    assert {r["role"] for r in row["roles"]} == {"culler", "carry"} and len(row["roles"]) == 2
    assert kb.find_by_alias(conn, lid, "method", "shared alias") == keep
    assert kb.find_by_alias(conn, lid, "method", "rarity bot duo") == keep
    assert kb.find_by_alias(conn, lid, "method", "alias 3") == keep
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM claims WHERE entity_type='method' AND entity_id NOT IN "
            "(SELECT id FROM farm_methods)"
        ).fetchone()[0]
        == 0
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM entity_aliases WHERE entity_type='method' AND entity_id NOT IN "
            "(SELECT id FROM farm_methods)"
        ).fetchone()[0]
        == 0
    )
    assert len(cluster.variants(conn, "method", keep)) == 4
    # locked entity: byte-for-byte untouched, still has its own claim
    locked = kb.get_method(conn, ids["locked"])
    assert (
        locked["name"] == "Rarity Bot Locked"
        and len(kb.claims_for(conn, "method", ids["locked"])) == 1
    )
    # idempotent; new merges land on the same canonical entity
    assert recluster_league(conn, lid).merged_away == 0
    s = add_source(conn, "https://r/new")
    Merger(conn, lid, None, None, now=NOW).merge_document(
        [item("method", "Rarity Culler Overrun", "q", archetype=RARITY)], s, None
    )
    assert len(kb.claims_for(conn, "method", keep)) == 5


def test_recluster_locked_canonical_keeps_claims_only(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, "runesofaldur")
    name = taxonomy.load_taxonomy().get(RARITY).name
    locked = kb.create_method(conn, lid, name=name, summary="mine", locked=1, created_by="user")
    kb.add_alias(conn, lid, "method", locked, name)
    loose = kb.create_method(conn, lid, name="Rarity Bot Duo", atlas_setup="duo atlas")
    kb.add_alias(conn, lid, "method", loose, "Rarity Bot Duo")
    _claim(conn, lid, "method", loose, "https://x/1", "2026-01-11T00:00:00Z", name="Rarity Bot Duo")
    recluster_league(conn, lid)
    assert [m["id"] for m in _methods(conn, lid)] == [locked]
    row = kb.get_method(conn, locked)
    assert row["summary"] == "mine" and row["atlas_setup"] is None
    assert len(kb.claims_for(conn, "method", locked)) == 1


def test_recluster_first_signal_for_cluster(conn: sqlite3.Connection) -> None:
    lid, _ = _legacy_world(conn)
    rows = {r.name: r for r in compute_backtest(conn, lid) if r.entity_type == "method"}
    assert rows["Temple Rarity Bot"].first_window is None  # one source each
    recluster_league(conn, lid)
    rows = {r.name: r for r in compute_backtest(conn, lid) if r.entity_type == "method"}
    canon = rows["Rarity bot / culler party mapping"]
    # Temple (Jan 11) and Duo (Jan 13) are both inside week 1 of a Jan 10 start
    assert canon.first_window == "week-1" and canon.window_counts["week-1"] == 2
    assert canon.verified_sources == 4
    assert canon.confidence > 0.1  # claims scored together


def test_recluster_llm_classification_budgeted(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, "runesofaldur")
    for i in range(5):
        mid = kb.create_method(conn, lid, name=f"Mystery strat {i}", created_by="research")
        kb.add_alias(conn, lid, "method", mid, f"Mystery strat {i}")

    def handler(model_cls, user):
        assert model_cls is ArchetypeAnswer
        return ArchetypeAnswer(
            archetype="breach-party" if "strat 0" in user or "strat 1" in user else "nonsense"
        )

    llm = FakeLlm(handler)
    plan = recluster_league(conn, lid, llm, max_llm_calls=3)
    assert llm.count("ArchetypeAnswer") == 3 and plan.llm_calls == 3
    names = sorted(m["name"] for m in _methods(conn, lid))
    assert "Breach party farming" in names and len(names) == 4  # 0+1 merged; 2 invalid; 3,4 unasked
    # no LLM -> nothing for those
    assert recluster_league(conn, lid, None).llm_calls == 0


def test_recluster_llm_failures_stop_calls(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, "runesofaldur")
    for i in range(6):
        kb.create_method(conn, lid, name=f"Mystery {i}", created_by="research")
    llm = FakeLlm(lambda cls, user: LlmError("down"))
    plan = recluster_league(conn, lid, llm)
    assert plan.llm_calls == 3 and plan.merged_away == 0


def test_recluster_builds_and_references(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, "runesofaldur")
    a = kb.create_build(
        conn, lid, name="Ritualist Aura Bot", role="aurabot", ascendancy="Ritualist"
    )
    b = kb.create_build(
        conn,
        lid,
        name="Aura Bot Ritualist",
        role="aurabot",
        ascendancy="Ritualist",
        class_name="Huntress",
    )
    c = kb.create_build(conn, lid, name="Aura Bot", role="aurabot")
    kb.set_build_skills(conn, a, [{"skill_name": "Presence"}])
    kb.set_build_skills(conn, b, [{"skill_name": "presence"}, {"skill_name": "Banner"}])
    mid = kb.create_method(conn, lid, name="x method")
    kb.set_method_roles(conn, mid, [{"role": "aurabot", "count": 1, "build_id": b}])
    for i, bid in enumerate((a, b, c)):
        kb.add_alias(
            conn,
            lid,
            "build",
            bid,
            conn.execute("SELECT name FROM builds WHERE id=?", (bid,)).fetchone()[0],
        )
        _claim(conn, lid, "build", bid, f"https://b/{i}", "2026-01-12T00:00:00Z")
    plan = recluster_league(conn, lid)
    assert plan.merged_away == 1 and plan.unclustered["build"] == 1
    left = {x["id"]: x for x in kb.list_builds(conn, lid)}
    assert set(left) == {a, c}  # lowest id kept (equal claims), unkeyable "Aura Bot" untouched
    assert left[a]["name"] == "Ritualist Aurabot"
    assert [s["skill_name"] for s in kb.get_build(conn, a)["skills"]] == ["Presence", "Banner"]
    assert kb.get_method(conn, mid)["roles"][0]["build_id"] == a
    assert len(kb.claims_for(conn, "build", a)) == 2


def test_recluster_ignores_pob_origin_skill_for_build_key(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, "runesofaldur")
    a = kb.create_build(conn, lid, name="Deadeye Ice Shot", role="carry", ascendancy="Deadeye")
    b = kb.create_build(conn, lid, name="Deadeye Comet", role="carry", ascendancy="Deadeye")
    kb.add_build_skills(conn, a, [{"skill_name": "Ice Shot"}])
    kb.add_build_skills(conn, b, [{"skill_name": "Comet"}], origin="pob")  # no text main skill
    for i, bid in enumerate((a, b)):
        kb.add_alias(conn, lid, "build", bid, f"Deadeye build {i}")
        _claim(conn, lid, "build", bid, f"https://b/{i}", "2026-01-12T00:00:00Z")
    plan = recluster_league(conn, lid)
    assert plan.unclustered["build"] == 1  # b has only a PoB skill: not keyable


def test_recluster_defining_unique_item_keys_builds(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, "runesofaldur")
    a = kb.create_build(
        conn, lid, name="Tactician Banner Bot", role="support", ascendancy="Tactician"
    )
    b = kb.create_build(
        conn, lid, name="Banner Bot Tactician", role="support", ascendancy="Tactician"
    )
    kb.set_build_items(conn, a, [{"item_name": "Doryani's Prototype"}])  # text/research origin
    kb.set_build_items(
        conn,
        b,
        [
            {"item_name": "Doryani's Prototype", "source": "pob"},
            {"item_name": "Doryani's Prototype", "source": "user"},
        ],
    )
    for i, bid in enumerate((a, b)):
        kb.add_alias(conn, lid, "build", bid, f"Banner build {i}")
        _claim(conn, lid, "build", bid, f"https://b/{i}", "2026-01-12T00:00:00Z")
    plan = recluster_league(conn, lid)
    assert plan.merged_away == 0  # 2 groups: b's PoB / hand-edited items do not join a's key
    assert cluster.cluster_key_of(conn, "build", a) == "support|tactician|doryani s prototype"
    assert cluster.cluster_key_of(conn, "build", b) == "support|tactician"
    # a text-origin item on b too: same key, so they merge into one group
    kb.set_build_items(conn, b, [{"item_name": "Doryani's Prototype"}])
    plan = recluster_league(conn, lid)
    assert plan.merged_away == 1


def test_cli_recluster(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = Settings(data_dir=tmp_path)
    db.init_db(cfg)
    conn = db.connect(cfg.db_path)
    conn.execute(
        "INSERT INTO leagues (slug, name, status) VALUES ('runesofaldur', 'RoA', 'legacy')"
    )
    lid = 1
    for name in ("Rarity Bot Duo", "Temple Rarity Bot"):
        mid = kb.create_method(conn, lid, name=name)
        kb.add_alias(conn, lid, "method", mid, name)
    assert (
        main(["recluster", "--league", "runesofaldur", "--dry-run", "--no-llm"], settings=cfg) == 0
    )
    out = capsys.readouterr().out
    assert "1 entities merged away" in out and "dry run" in out
    assert conn.execute("SELECT COUNT(*) FROM farm_methods").fetchone()[0] == 2
    assert main(["recluster", "--league", "runesofaldur", "--no-llm"], settings=cfg) == 0
    assert "reclustered" in capsys.readouterr().out
    assert conn.execute("SELECT COUNT(*) FROM farm_methods").fetchone()[0] == 1
    assert main(["recluster", "--league", "nope"], settings=cfg) == 2


# --- review regressions -----------------------------------------------------------------------


def test_exact_name_item_adopts_seed(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    seed_m = kb.create_method(conn, lid, name="6-Man Grand Expedition", created_by="seed")
    kb.add_alias(conn, lid, "method", seed_m, "6-Man Grand Expedition")
    seed_b = kb.create_build(
        conn,
        lid,
        name="Ritualist Aura Bot",
        role="aurabot",
        ascendancy="Ritualist",
        created_by="seed",
    )
    kb.add_alias(conn, lid, "build", seed_b, "Ritualist Aura Bot")
    s = add_source(conn, "https://r/1")
    stats = _merger(conn).merge_document(
        [
            item("method", "6-Man Grand Expedition", Q, archetype="juiced-expedition-party"),
            item("build", "Ritualist Aura Bot", Q, role="aurabot", ascendancy="Ritualist"),
        ],
        s,
        None,
    )
    assert stats.new == {}
    assert [m["id"] for m in _methods(conn, lid)] == [seed_m]
    assert [b["id"] for b in kb.list_builds(conn, lid)] == [seed_b]
    assert len(kb.claims_for(conn, "method", seed_m)) == 1
    assert (
        cluster.cluster_entity(conn, lid, "method", "archetype|juiced-expedition-party") == seed_m
    )
    assert cluster.cluster_entity(conn, lid, "build", "aurabot|ritualist") == seed_b
    # a later spelling of the same archetype joins the seed, not a new entity
    s2 = add_source(conn, "https://r/2")
    _merger(conn).merge_document(
        [item("method", "Grand Expedition farming", "q2", archetype="juiced-expedition-party")],
        s2,
        None,
    )
    assert len(_methods(conn, lid)) == 1


def test_seed_alias_repoints_research_canonical(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    m = _merger(conn)
    s = add_source(conn, "https://r/1")
    m.merge_document([item("method", "Temple Rarity Bot", Q, archetype=RARITY)], s, None)
    research = _methods(conn, lid)[0]["id"]
    seed = kb.create_method(conn, lid, name="Culler party", created_by="seed")
    kb.add_alias(conn, lid, "method", seed, "Culler party")
    m.merge_document([item("method", "Culler party", "q2", archetype=RARITY)], s, None)
    assert cluster.cluster_entity(conn, lid, "method", f"archetype|{RARITY}") == seed
    recluster_league(conn, lid)
    assert [r["id"] for r in _methods(conn, lid)] == [seed]
    assert kb.get_method(conn, seed)["created_by"] == "seed"
    assert research not in [r["id"] for r in _methods(conn, lid)]


def test_recluster_keeps_seed_and_moves_summary(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    seed = kb.create_method(conn, lid, name="Rarity Bot Duo", created_by="seed", confidence=0.4)
    kb.add_alias(conn, lid, "method", seed, "Rarity Bot Duo")
    research = kb.create_method(
        conn, lid, name="Temple Rarity Bot", created_by="research", summary="research text"
    )
    kb.add_alias(conn, lid, "method", research, "Temple Rarity Bot")
    _claim(
        conn,
        lid,
        "method",
        research,
        "https://x/1",
        "2026-01-11T00:00:00Z",
        name="Temple Rarity Bot",
    )
    _claim(
        conn,
        lid,
        "method",
        research,
        "https://x/2",
        "2026-01-12T00:00:00Z",
        name="Temple Rarity Bot",
    )
    cluster.set_cluster(conn, lid, "method", f"archetype|{RARITY}", research)  # research was mapped
    other_seed = kb.create_method(conn, lid, name="Culler Bot Party", created_by="user")
    kb.add_alias(conn, lid, "method", other_seed, "Culler Bot Party")
    recluster_league(conn, lid)
    ids = sorted(m["id"] for m in _methods(conn, lid))
    assert ids == sorted([seed, other_seed])  # the research entity was merged away, seeds stay
    row = kb.get_method(conn, seed)
    assert row["name"] == "Rarity Bot Duo" and row["created_by"] == "seed"
    assert row["summary"] == "research text" and row["confidence"] >= 0.4
    assert len(kb.claims_for(conn, "method", seed)) == 2
    assert cluster.cluster_entity(conn, lid, "method", f"archetype|{RARITY}") == seed


def _character(conn: sqlite3.Connection, lid: int, name: str) -> int:
    conn.execute("INSERT OR IGNORE INTO users (id, username, pw_hash) VALUES (1, 'u', 'x')")
    cur = conn.execute(
        "INSERT INTO characters (user_id, league_id, name) VALUES (1, ?, ?)", (lid, name)
    )
    return int(cur.lastrowid)


@pytest.mark.parametrize("keep_locked", [False, True])
def test_character_gear_survives_build_merge(conn: sqlite3.Connection, keep_locked: bool) -> None:
    lid = league_id(conn)
    keep = kb.create_build(
        conn, lid, name="Ritualist Aurabot", role="aurabot", ascendancy="Ritualist"
    )
    drop = kb.create_build(
        conn, lid, name="Ritualist Aura Bot", role="aurabot", ascendancy="Ritualist"
    )
    kb.set_build_items(conn, keep, [{"item_name": "Gravebind"}])
    kb.set_build_items(conn, drop, [{"item_name": "gravebind"}, {"item_name": "Alpha's Howl"}])
    if keep_locked:
        conn.execute("UPDATE builds SET locked = 1 WHERE id = ?", (keep,))
    item_ids = {
        r["item_name"]: r["id"]
        for r in conn.execute("SELECT id, item_name FROM build_items WHERE build_id = ?", (drop,))
    }
    c1, c2 = _character(conn, lid, "A"), _character(conn, lid, "B")
    conn.execute(
        "INSERT INTO character_gear (character_id, build_item_id, have) VALUES (?, ?, 1)",
        (c1, item_ids["gravebind"]),
    )
    conn.execute(
        "INSERT INTO character_gear (character_id, build_item_id, have) VALUES (?, ?, 1)",
        (c2, item_ids["Alpha's Howl"]),
    )
    cluster.merge_entities(conn, "build", keep, drop)
    gear = conn.execute(
        "SELECT g.character_id, i.item_name, i.build_id FROM character_gear g "
        "JOIN build_items i ON i.id = g.build_item_id ORDER BY g.character_id"
    ).fetchall()
    assert [(g["character_id"], g["item_name"].lower(), g["build_id"]) for g in gear] == [
        (c1, "gravebind", keep),
        (c2, "alpha's howl", keep),
    ]


def test_classifier_negatives() -> None:
    cases = {
        "Abyssal Lich carry with culler": RARITY,  # ascendancy is not the Abyss mechanic
        "Abyssal Lich Aurabot": taxonomy.OTHER,
        "League starter group farming": taxonomy.OTHER,
        "Witch league start": taxonomy.OTHER,
        # "duo" is a party marker, so the general archetype hands over to abyss-party
        "Abyss farming duo": "abyss-party",
    }
    for name, want in cases.items():
        assert taxonomy.classify_text([name]) == want, name


def test_ascendancy_longest_first() -> None:
    assert taxonomy.primary_ascendancy(None, None, "Abyssal Lich Support") == "abyssal lich"
    assert taxonomy.primary_ascendancy(None, None, "Lich Support") == "lich"
    key = taxonomy.build_key("curse", None, None, None, "Abyssal Lich Cursebot")
    assert key == ("curse|abyssal lich", "Abyssal Lich Curse support")


def test_copy_forward_copies_aliases_clusters_and_nulls_foreign_build(
    conn: sqlite3.Connection,
) -> None:
    src, dst = league_id(conn, "runesofaldur"), league_id(conn)
    m = Merger(conn, src, None, None, now=NOW)
    s = add_source(conn, "https://r/1")
    m.merge_document(
        [
            item("method", "Temple Rarity Bot", Q, archetype=RARITY),
            item("build", "Ritualist Rarity Bot", Q, role="culler", ascendancy="Ritualist"),
        ],
        s,
        None,
    )
    method = _methods(conn, src)[0]["id"]
    rejected = kb.create_build(conn, src, name="Dead", status="rejected")
    kb.set_method_roles(conn, method, [{"role": "carry", "count": 1, "build_id": rejected}])
    kb.copy_forward(conn, src, dst)
    new_m = _methods(conn, dst)[0]["id"]
    assert new_m != method
    assert kb.find_by_alias(conn, dst, "method", "temple rarity bot") == new_m
    assert cluster.cluster_entity(conn, dst, "method", f"archetype|{RARITY}") == new_m
    new_b = kb.list_builds(conn, dst)[0]["id"]
    assert cluster.cluster_entity(conn, dst, "build", "culler|ritualist") == new_b
    assert kb.get_method(conn, new_m)["roles"][0]["build_id"] is None
    # carried copy keeps absorbing new mentions instead of spawning a duplicate
    m2 = Merger(conn, dst, None, None, now=NOW)
    m2.merge_document([item("method", "Rarity Bot Duo", "q2", archetype=RARITY)], s, None)
    assert len(_methods(conn, dst)) == 1


def test_stale_archetype_cluster_rows_removed(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    mid = kb.create_method(conn, lid, name="Temple Rarity Bot")
    kb.add_alias(conn, lid, "method", mid, "Temple Rarity Bot")
    cluster.set_cluster(conn, lid, "method", "archetype|gone-archetype", mid)
    recluster_league(conn, lid)
    assert cluster.cluster_entity(conn, lid, "method", "archetype|gone-archetype") is None
    assert cluster.cluster_entity(conn, lid, "method", f"archetype|{RARITY}") == mid


def test_build_role_refined_on_update(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    bid = kb.create_build(conn, lid, name="Banner Bot", role="flex")
    kb.add_alias(conn, lid, "build", bid, "Banner Bot")
    s = add_source(conn, "https://r/1")
    _merger(conn).merge_document([item("build", "Banner Bot", Q, role="flex")], s, None)
    assert kb.get_build(conn, bid)["role"] == "banner"


def test_adjudication_sees_matching_alias(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    mid = kb.create_method(conn, lid, name="Zebra")
    kb.add_alias(conn, lid, "method", mid, "Zebra")
    kb.add_alias(conn, lid, "method", mid, "rarity farm duo")
    llm = FakeLlm(lambda cls, user: cls(same=False))
    Merger(conn, lid, None, llm, now=NOW).match("method", ["Rarity farm squads"], "q")
    assert llm.count("SameAnswer") == 1
    user = llm.calls[0][1]
    assert "Name A: rarity farm duo" in user and "Name B: Rarity farm squads" in user


def test_merge_keeps_gear_data_and_method_items(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    keep = kb.create_build(conn, lid, name="Ritualist Aurabot", role="aurabot")
    drop = kb.create_build(
        conn, lid, name="Ritualist Aura Bot", role="aurabot", party_size_min=2, party_size_max=4
    )
    kb.add_build_items(conn, keep, [{"item_name": "Gravebind", "seen_in": 1}])
    kb.add_build_items(
        conn,
        drop,
        [
            {"item_name": "gravebind", "seen_in": 3, "mods_json": {"x": 1}, "source": "pob"},
            {"item_name": "Alpha's Howl", "seen_in": 2, "source": "pob", "mods_json": {}},
        ],
    )
    conn.execute("UPDATE builds SET pob_count = 3 WHERE id = ?", (drop,))
    cluster.merge_entities(conn, "build", keep, drop)
    b = kb.get_build(conn, keep)
    assert b["pob_count"] == 3 and (b["party_size_min"], b["party_size_max"]) == (2, 4)
    by_name = {i["item_name"].lower(): i for i in b["items"]}
    assert by_name["gravebind"]["seen_in"] == 3 and by_name["alpha's howl"]["seen_in"] == 2
    assert by_name["alpha's howl"]["source"] == "pob"  # moved, not recreated

    m_keep = kb.create_method(conn, lid, name="Rarity Duo A")
    m_drop = kb.create_method(conn, lid, name="Rarity Duo B")
    kb.add_method_items(conn, m_keep, [{"kind": "tablet", "name": "Breach Tablet"}])
    kb.add_method_items(
        conn,
        m_drop,
        [{"kind": "tablet", "name": "Breach Tablet"}, {"kind": "map", "name": "Vaal Temple"}],
    )
    cluster.merge_entities(conn, "method", m_keep, m_drop)
    got = sorted((i["kind"], i["name"]) for i in kb.get_method_items(conn, m_keep))
    assert got == [("map", "Vaal Temple"), ("tablet", "Breach Tablet")]
    assert conn.execute("SELECT COUNT(*) FROM method_items").fetchone()[0] == 2


def test_merge_build_children_text_skill_replaces_keep_pob_row(conn: sqlite3.Connection) -> None:
    from poe2gp.research.cluster import _merge_build_children

    lid = league_id(conn, "runesofaldur")
    keep = kb.create_build(conn, lid, name="Keep")
    drop = kb.create_build(conn, lid, name="Drop")
    kb.add_build_skills(conn, keep, [{"skill_name": "Comet"}, {"skill_name": "Arc"}], origin="pob")
    kb.add_build_skills(conn, keep, [{"skill_name": "Warmth"}])
    kb.add_build_skills(conn, drop, [{"skill_name": "arc"}])  # text; keep has it as pob
    kb.add_build_skills(conn, drop, [{"skill_name": "Warmth"}], origin="pob")  # keep has text
    kb.add_build_skills(conn, drop, [{"skill_name": "Spark"}], origin="import")
    _merge_build_children(conn, keep, drop, keep_locked=False)
    rows = {
        r["skill_name"].lower(): r["origin"]
        for r in conn.execute(
            "SELECT skill_name, origin FROM build_skills WHERE build_id = ?", (keep,)
        )  # fmt: skip
    }
    assert rows == {"comet": "pob", "arc": "text", "warmth": "text", "spark": "import"}
