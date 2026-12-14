"""A9 (evidence-cleanup) and A10 (stance-backfill) for poe2gp.research.cleanup (B5)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from poe2gp import db, kb
from poe2gp.research import cleanup
from poe2gp.research.cleanup import STANCE_SYSTEM_PROMPT, StanceReply
from research.helpers import LEAGUE, add_source  # noqa: F401  (fixture)

LID = None  # resolved per test via helpers.league_id


def _make_build(conn: sqlite3.Connection, name: str, *, locked: int = 0, **kw: int) -> int:
    lid = int(conn.execute("SELECT id FROM leagues WHERE slug = ?", (LEAGUE,)).fetchone()["id"])
    return kb.create_build(conn, lid, name=name, locked=locked, **kw)


def _ref(gems: list[str], *, source: str = "import") -> dict[str, object]:
    return {
        "source": source,
        "skill_groups": [{"slot": 0, "enabled": True, "gems": gems}],
        "items": [],
    }


# --- A9: evidence-cleanup pieces ------------------------------------------------------


def test_backup_database_writes_readable_copy(conn: sqlite3.Connection, tmp_path: Path) -> None:
    db_path = tmp_path / "research-test.db"
    path = cleanup.backup_database(db_path)
    assert path.name.startswith("research-test.db.bak-evidence-")
    assert path.exists()
    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT COUNT(*) FROM leagues").fetchone()[0] >= 1
    finally:
        check.close()
    # a second call never overwrites: a new file appears
    path2 = cleanup.backup_database(db_path)
    assert path2 != path and path2.exists()


def test_classify_skill_origins(conn: sqlite3.Connection) -> None:
    lid = int(conn.execute("SELECT id FROM leagues WHERE slug = ?", (LEAGUE,)).fetchone()["id"])
    reddit = add_source(conn, "https://r/1", kind="reddit")

    # research build, unlocked, with a research ref and a text claim
    b = kb.create_build(conn, lid, name="Aurabot")
    kb.set_build_ref_pob(conn, b, _ref(["Warmth", "Discipline"], source="research"), replace=True)
    kb.add_build_skills(conn, b, [{"skill_name": "Warmth"}], origin="text")  # text claim below
    kb.add_build_skills(conn, b, [{"skill_name": "Arc"}], origin="text")  # not in claims/ref
    kb.add_claim(
        conn,
        source_id=reddit,
        league_id=lid,
        entity_type="build",
        entity_id=b,
        data={"name": "Aurabot", "main_skill": "Warmth"},
    )

    # user build (locked): every skill row is 'text' regardless of claims
    u = kb.create_build(conn, lid, name="Locked", created_by="user", locked=1)
    kb.add_build_skills(conn, u, [{"skill_name": "Arc"}], origin="text")

    # research build whose ref is an import: gem names become 'import'
    i = kb.create_build(conn, lid, name="Imported")
    kb.set_build_ref_pob(conn, i, _ref(["Frostbolt"]), replace=True)
    kb.add_build_skills(conn, i, [{"skill_name": "Frostbolt"}], origin="text")

    result = cleanup.classify_skill_origins(conn, lid)
    rows = {
        (int(r["build_id"]), r["skill_name"]): r["origin"]
        for r in conn.execute("SELECT build_id, skill_name, origin FROM build_skills")
    }
    assert rows[(b, "Warmth")] == "text"  # main_skill of a non-pob claim
    assert rows[(b, "Arc")] == "pob"  # nowhere else
    assert rows[(u, "Arc")] == "text"  # created_by user + locked
    assert rows[(i, "Frostbolt")] == "import"  # gem of the imported ref
    assert (result.text, result.import_, result.pob) == (2, 1, 1)
    assert result.classified == 4


def test_reset_research_pobs(conn: sqlite3.Connection) -> None:
    lid = int(conn.execute("SELECT id FROM leagues WHERE slug = ?", (LEAGUE,)).fetchone()["id"])
    reddit = add_source(conn, "https://r/1", kind="reddit")
    pob_src = add_source(conn, "https://pobb.in/x", kind="pob")

    b = kb.create_build(conn, lid, name="Research Build")
    kb.set_build_ref_pob(conn, b, _ref(["Arc"], source="research"), replace=True)
    kb.add_build_skills(conn, b, [{"skill_name": "Arc"}], origin="pob")
    kb.add_build_items(conn, b, [{"slot": "Weapon", "item_name": "X", "source": "pob"}])
    kb.add_claim(
        conn, source_id=pob_src, league_id=lid, entity_type="build", entity_id=b, kind="pob"
    )
    kb.add_claim(
        conn,
        source_id=reddit,
        league_id=lid,
        entity_type="build",
        entity_id=b,
        data={"name": "Research Build"},
    )
    conn.execute(
        "UPDATE builds SET pob_count = 5, gear_checked_at = '2026-05-01T00:00:00Z' WHERE id = ?",
        (b,),
    )
    # locked build keeps everything
    locked = kb.create_build(conn, lid, name="Kept", locked=1)
    kb.set_build_ref_pob(conn, locked, _ref(["Arc"], source="research"), replace=True)
    kb.add_build_skills(conn, locked, [{"skill_name": "Arc"}], origin="pob")
    conn.execute("UPDATE builds SET pob_count = 3 WHERE id = ?", (locked,))

    result = cleanup.reset_research_pobs(conn, lid)
    assert (result.claims, result.items, result.skills, result.refs_cleared) == (1, 1, 1, 1)
    assert result.builds == 1  # only the unlocked one
    row = conn.execute(
        "SELECT ref_pob_json, pob_count, gear_checked_at FROM builds WHERE id=?", (b,)
    ).fetchone()
    assert row["ref_pob_json"] is None and row["pob_count"] == 0
    assert row["gear_checked_at"] is None
    assert conn.execute("SELECT COUNT(*) FROM claims WHERE entity_id=?", (b,)).fetchone()[0] == 1
    assert (
        conn.execute("SELECT COUNT(*) FROM build_skills WHERE build_id=?", (b,)).fetchone()[0] == 0
    )
    kept = conn.execute(
        "SELECT ref_pob_json, pob_count FROM builds WHERE id=?", (locked,)
    ).fetchone()
    assert kept["ref_pob_json"] is not None and kept["pob_count"] == 3


def test_reset_keeps_imported_ref(conn: sqlite3.Connection) -> None:
    lid = int(conn.execute("SELECT id FROM leagues WHERE slug = ?", (LEAGUE,)).fetchone()["id"])
    b = kb.create_build(conn, lid, name="Imported")
    kb.set_build_ref_pob(conn, b, _ref(["Arc"], source="import"), replace=True)
    result = cleanup.reset_research_pobs(conn, lid)
    assert result.refs_cleared == 0
    assert conn.execute("SELECT ref_pob_json FROM builds WHERE id=?", (b,)).fetchone()[0]


def test_cleanup_rescores(conn: sqlite3.Connection) -> None:
    """A9 end-to-end: the reset removes claims and rescore changes the remaining confidence."""
    from poe2gp.research import score

    lid = int(conn.execute("SELECT id FROM leagues WHERE slug = ?", (LEAGUE,)).fetchone()["id"])
    reddit = add_source(conn, "https://r/1", kind="reddit")
    pob_src = add_source(conn, "https://pobb.in/x", kind="pob")
    b = kb.create_build(conn, lid, name="Mixed")
    kb.add_build_skills(conn, b, [{"skill_name": "Arc"}], origin="pob")
    kb.add_claim(
        conn, source_id=pob_src, league_id=lid, entity_type="build", entity_id=b, kind="pob"
    )
    kb.add_claim(
        conn,
        source_id=reddit,
        league_id=lid,
        entity_type="build",
        entity_id=b,
        data={"name": "Mixed"},
        published_at="2026-05-10T00:00:00Z",
    )
    conn.execute("UPDATE builds SET confidence = 0.0 WHERE id = ?", (b,))
    with db.transaction(conn):
        cleanup.classify_skill_origins(conn, lid)
        cleanup.reset_research_pobs(conn, lid)
        rescored = score.rescore_league(conn, lid)
    assert rescored == 1
    assert conn.execute("SELECT COUNT(*) FROM claims WHERE entity_id=?", (b,)).fetchone()[0] == 1
    after = conn.execute("SELECT confidence FROM builds WHERE id=?", (b,)).fetchone()[0]
    assert after > 0.0  # the surviving text claim was rescored from zero


# --- A10: stance-backfill -------------------------------------------------------------


def _stance_claims(conn: sqlite3.Connection) -> list[int]:
    return [int(r["id"]) for r in conn.execute("SELECT id FROM claims ORDER BY id")]


def test_stance_backfill_only_sends_stance_less_claims(conn: sqlite3.Connection) -> None:
    lid = int(conn.execute("SELECT id FROM leagues WHERE slug = ?", (LEAGUE,)).fetchone()["id"])
    reddit = add_source(conn, "https://r/1", kind="reddit")
    pob_src = add_source(conn, "https://pobb.in/x", kind="pob")

    b = kb.create_build(conn, lid, name="Ritualist Rarity Culler")
    m = kb.create_method(conn, lid, name="Rarity Bot Duo")
    # no stance key: sent
    c1 = kb.add_claim(
        conn,
        source_id=reddit,
        league_id=lid,
        entity_type="build",
        entity_id=b,
        quote="The rarity bot fantasy is over",
        data={"party_notes": "duo rarity"},
    )
    c2 = kb.add_claim(
        conn,
        source_id=reddit,
        league_id=lid,
        entity_type="method",
        entity_id=m,
        quote="Old meta, gone",
        data={"key_facts": ["was top tier"]},
    )
    # has stance: never sent
    c3 = kb.add_claim(
        conn,
        source_id=reddit,
        league_id=lid,
        entity_type="build",
        entity_id=b,
        data={"stance": "neutral"},
    )
    # pob source: never sent
    c4 = kb.add_claim(
        conn, source_id=pob_src, league_id=lid, entity_type="build", entity_id=b, kind="pob"
    )

    sent: list[dict] = []

    def classifier(items: list[dict]) -> dict[int, str]:
        sent.extend(items)
        return {c1: "nerfed", c2: "banana", 9999: "recommends"}

    result = cleanup.stance_backfill(conn, lid, classifier)
    assert result.sent == 2 and result.stored == {"nerfed": 1, "neutral": 1}
    assert result.ignored_ids == 1  # id 9999 ignored
    sent_ids = {item["id"] for item in sent}
    assert sent_ids == {c1, c2}  # only stance-less, non-pob claims
    assert c3 not in sent_ids and c4 not in sent_ids
    stored = {
        int(r["id"]): json.loads(r["data_json"]).get("stance")
        for r in conn.execute("SELECT id, data_json FROM claims")
    }
    assert stored[c1] == "nerfed"  # real answer
    assert stored[c2] == "neutral"  # garbage -> neutral via StanceName
    assert stored[c3] == "neutral"  # untouched
    assert stored[c4] is None  # pob claim untouched
    first = sent[0]
    assert first["entity"] and first["quote"] and first["notes"]


def test_stance_backfill_batches_and_dry_run(conn: sqlite3.Connection) -> None:
    lid = int(conn.execute("SELECT id FROM leagues WHERE slug = ?", (LEAGUE,)).fetchone()["id"])
    reddit = add_source(conn, "https://r/1", kind="reddit")
    b = kb.create_build(conn, lid, name="Batched")
    for _ in range(5):
        kb.add_claim(conn, source_id=reddit, league_id=lid, entity_type="build", entity_id=b)
    batches: list[list[dict]] = []

    def classifier(items: list[dict]) -> dict[int, str]:
        batches.append(list(items))
        return {int(it["id"]): "recommends" for it in items}

    result = cleanup.stance_backfill(conn, lid, classifier, batch_size=2)
    assert [len(x) for x in batches] == [2, 2, 1]
    assert result.sent == 5 and result.stored == {"recommends": 5}
    assert result.ignored_ids == 0 and result.skipped == 0

    # dry_run: classifier runs, nothing is written
    conn.execute("UPDATE claims SET data_json = '{}'")
    batches.clear()
    dry = cleanup.stance_backfill(conn, lid, classifier, batch_size=3, dry_run=True)
    assert dry.sent == 5 and dry.stored == {"recommends": 5}
    assert [len(x) for x in batches] == [3, 2]
    for r in conn.execute("SELECT data_json FROM claims"):
        assert "stance" not in json.loads(r["data_json"])


def test_llm_stance_classifier_uses_chat_json(conn: sqlite3.Connection) -> None:
    from research.helpers import FakeLlm

    lid = int(conn.execute("SELECT id FROM leagues WHERE slug = ?", (LEAGUE,)).fetchone()["id"])
    reddit = add_source(conn, "https://r/1", kind="reddit")
    b = kb.create_build(conn, lid, name="LLM")
    cid = kb.add_claim(conn, source_id=reddit, league_id=lid, entity_type="build", entity_id=b)

    prompts: list[str] = []

    def handler(model_cls: type, user: str) -> StanceReply:
        assert model_cls is StanceReply
        prompts.append(user)
        assert "id 1" in user  # the claim id is in the listing
        return StanceReply.model_validate({"items": [{"id": cid, "stance": "outdated"}]})

    llm = FakeLlm(handler)
    result = cleanup.stance_backfill(conn, lid, cleanup.llm_stance_classifier(llm))
    assert result.stored == {"outdated": 1}
    assert llm.count("StanceReply") == 1
    assert "recommends" in STANCE_SYSTEM_PROMPT and "nerfed" in STANCE_SYSTEM_PROMPT


# --- CLI smoke (dry-run, no network) ----------------------------------------------------


def test_cli_evidence_cleanup_dry_run(
    conn: sqlite3.Connection, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from poe2gp.cli import main
    from poe2gp.config import Settings

    cfg = Settings(data_dir=tmp_path, research_max_queries=8)
    db.init_db(cfg)
    c = db.connect(cfg.db_path)
    c.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, status) VALUES "
        "('forbiddenrites', 'Forbidden Rites', '0.5.0', '2026-05-01T00:00:00Z', 'current')"
    )
    lid = int(c.execute("SELECT id FROM leagues").fetchone()["id"])
    b = kb.create_build(c, lid, name="Cli Build")
    kb.add_build_skills(c, b, [{"skill_name": "Arc"}], origin="text")
    rc = main(["evidence-cleanup", "--dry-run"], settings=cfg)
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry run" in out and "classified" in out
    # rollback: the origin column is back to its migration default 'text'
    assert c.execute("SELECT origin FROM build_skills").fetchone()[0] == "text"
    c.close()


def test_cli_stance_backfill_dry_run(
    conn: sqlite3.Connection, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from poe2gp.cli import main
    from poe2gp.config import Settings

    cfg = Settings(data_dir=tmp_path, research_max_queries=8)
    db.init_db(cfg)
    c = db.connect(cfg.db_path)
    c.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, status) VALUES "
        "('forbiddenrites', 'Forbidden Rites', '0.5.0', '2026-05-01T00:00:00Z', 'current')"
    )
    # no claims at all: backfill succeeds with zero sent (no LLM call happens)
    rc = main(["stance-backfill", "--dry-run"], settings=cfg)
    assert rc == 0
    assert "0 claim" in capsys.readouterr().out
    c.close()


# --- review round 1: origins, locked builds, stance split, CLI ----------------------------------


def _lid(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT id FROM leagues WHERE slug = ?", (LEAGUE,)).fetchone()["id"])


def test_reset_keeps_locked_builds_and_non_pob_items(conn: sqlite3.Connection) -> None:
    lid = _lid(conn)
    pob_src = add_source(conn, "https://pobb.in/x", kind="pob")
    kept = kb.create_build(conn, lid, name="Locked", locked=1)
    kb.add_build_items(conn, kept, [{"slot": "Belt", "item_name": "LockedItem", "source": "pob"}])
    kb.add_claim(conn, source_id=pob_src, league_id=lid, entity_type="build", entity_id=kept)
    plain = kb.create_build(conn, lid, name="Plain")
    kb.add_build_items(
        conn,
        plain,
        [
            {"slot": "Belt", "item_name": "TextItem", "source": "research"},
            {"slot": "Ring", "item_name": "PobItem", "source": "pob"},
        ],
    )
    # a claim recognised only by gear's data payload (its source is not a pob page)
    reddit = add_source(conn, "https://r/payload", kind="reddit")
    kb.add_claim(
        conn,
        source_id=reddit,
        league_id=lid,
        entity_type="build",
        entity_id=plain,
        data={"pob": {"url": "https://pobb.in/y"}},
    )
    result = cleanup.reset_research_pobs(conn, lid)
    assert result.claims == 1 and result.items == 1
    names = {r[0] for r in conn.execute("SELECT item_name FROM build_items")}
    assert names == {"LockedItem", "TextItem"}
    assert conn.execute("SELECT COUNT(*) FROM claims WHERE entity_id=?", (kept,)).fetchone()[0] == 1
    assert (
        conn.execute("SELECT COUNT(*) FROM claims WHERE entity_id=?", (plain,)).fetchone()[0] == 0
    )


def test_classify_carry_build_uses_origin_build_claims(conn: sqlite3.Connection) -> None:
    lid = _lid(conn)
    reddit = add_source(conn, "https://r/1", kind="reddit")
    origin = kb.create_build(conn, lid, name="Last league", created_by="research")
    kb.add_claim(
        conn,
        source_id=reddit,
        league_id=lid,
        entity_type="build",
        entity_id=origin,
        data={"main_skill": "Comet", "key_skills": ["Spark"]},
    )
    carry = kb.create_build(conn, lid, name="Carried", created_by="carry", origin_id=origin)
    kb.add_build_skills(conn, carry, [{"skill_name": "Comet"}, {"skill_name": "Frostbolt"}])
    seed = kb.create_build(conn, lid, name="Seeded", created_by="seed")
    kb.add_build_skills(conn, seed, [{"skill_name": "Frostbolt"}])
    cleanup.classify_skill_origins(conn, lid)
    rows = {
        (int(r["build_id"]), r["skill_name"]): r["origin"]
        for r in conn.execute("SELECT build_id, skill_name, origin FROM build_skills")
    }
    assert rows[(carry, "Comet")] == "text"  # named in the origin build's claims
    assert rows[(carry, "Frostbolt")] == "pob"  # carry builds are classified like research
    assert rows[(seed, "Frostbolt")] == "text"


def test_classify_never_downgrades_import_and_runs_once(conn: sqlite3.Connection) -> None:
    lid = _lid(conn)
    b = kb.create_build(conn, lid, name="Research")
    kb.add_build_skills(conn, b, [{"skill_name": "Arc"}], origin="import")
    kb.add_build_skills(conn, b, [{"skill_name": "Added later by an admin"}])
    first = cleanup.classify_skill_origins(conn, lid)
    assert first.import_ == 1 and first.pob == 1 and not first.skipped
    origins = {r["skill_name"]: r["origin"] for r in conn.execute("SELECT * FROM build_skills")}
    assert origins == {"Arc": "import", "Added later by an admin": "pob"}
    cleanup.mark_origins_done(conn, lid)
    # the admin re-adds a text skill after the one-time pass: a re-run must not downgrade it
    kb.add_build_skills(conn, b, [{"skill_name": "Manual"}])
    again = cleanup.classify_skill_origins(conn, lid)
    assert again.skipped and "skipped" in again.render()
    assert (
        conn.execute("SELECT origin FROM build_skills WHERE skill_name='Manual'").fetchone()[0]
        == "text"
    )
    forced = cleanup.classify_skill_origins(conn, lid, reclassify=True)
    assert not forced.skipped
    assert (
        conn.execute("SELECT origin FROM build_skills WHERE skill_name='Arc'").fetchone()[0]
        == "import"
    )


def _stance_world(conn: sqlite3.Connection, n: int) -> tuple[int, list[int]]:
    lid = _lid(conn)
    reddit = add_source(conn, "https://r/1", kind="reddit")
    b = kb.create_build(conn, lid, name="Many")
    ids = [
        kb.add_claim(conn, source_id=reddit, league_id=lid, entity_type="build", entity_id=b)
        for _ in range(n)
    ]
    return lid, ids


def test_classify_accepts_only_ids_of_the_current_batch(conn: sqlite3.Connection) -> None:
    lid, ids = _stance_world(conn, 4)

    def classifier(items: list[dict]) -> dict[int, str]:
        # first batch also answers an id of the NEXT batch; every batch answers its own ids
        reply = {int(it["id"]): "nerfed" for it in items}
        if int(items[0]["id"]) == ids[0]:
            reply[ids[3]] = "recommends"
        return reply

    c = cleanup.classify_stances(conn, lid, classifier, batch_size=2)
    assert c.sent == 4 and c.ignored_ids == 1
    assert set(c.answers.values()) == {"nerfed"}  # the early "recommends" for ids[3] was ignored
    # nothing is written by the classification step
    for r in conn.execute("SELECT data_json FROM claims"):
        assert "stance" not in json.loads(r["data_json"])
    stored = cleanup.apply_stances(conn, c.answers)
    assert stored == {"nerfed": 4}
    assert cleanup.apply_stances(conn, {ids[0]: "recommends"}) == {}  # never overwrites


def test_failing_llm_batch_leaves_claims_without_stance(conn: sqlite3.Connection) -> None:
    from research.helpers import FakeLlm

    lid, ids = _stance_world(conn, 3)
    calls = {"n": 0}

    def handler(model_cls: type, user: str) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            return RuntimeError("model fell over")
        return StanceReply.model_validate(
            {"items": [{"id": i, "stance": "nerfed"} for i in ids if f"id {i}:" in user]}
        )

    llm = FakeLlm(handler)
    result = cleanup.stance_backfill(conn, lid, cleanup.llm_stance_classifier(llm), batch_size=2)
    assert result.sent == 3 and result.stored == {"nerfed": 1} and result.skipped == 2
    stances = [
        json.loads(r["data_json"]).get("stance")
        for r in conn.execute("SELECT data_json FROM claims ORDER BY id")
    ]
    assert stances == [None, None, "nerfed"]


def _cli_world(tmp_path: Path):
    from poe2gp.config import Settings

    cfg = Settings(data_dir=tmp_path, research_max_queries=8)
    db.init_db(cfg)
    c = db.connect(cfg.db_path)
    c.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, status) VALUES "
        "('forbiddenrites', 'Forbidden Rites', '0.5.0', '2026-05-01T00:00:00Z', 'current')"
    )
    lid = int(c.execute("SELECT id FROM leagues").fetchone()["id"])
    pob_src = add_source(c, "https://pobb.in/x", kind="pob")
    reddit = add_source(c, "https://r/1", kind="reddit", published="2026-06-01T00:00:00Z")
    b = kb.create_build(c, lid, name="Ritualist Aurabot", ascendancy="Ritualist", confidence=0.7)
    kb.add_build_skills(c, b, [{"skill_name": "Arc"}], origin="text")
    kb.add_build_skills(c, b, [{"skill_name": "Comet"}], origin="text")  # will turn into pob
    kb.add_claim(
        c, source_id=reddit, league_id=lid, entity_type="build", entity_id=b,
        quote="aura bot", quote_verified=1.0, data={"main_skill": "Arc"},
    )  # fmt: skip
    kb.add_claim(
        c, source_id=pob_src, league_id=lid, entity_type="build", entity_id=b, kind="pob",
        quote_verified=1.0,
    )  # fmt: skip
    return cfg, c, lid, b


def test_cli_evidence_cleanup_writes_backup_and_rescores(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from poe2gp.cli import main

    cfg, c, lid, b = _cli_world(tmp_path)
    assert main(["evidence-cleanup"], settings=cfg) == 0
    out = capsys.readouterr().out
    assert "backup written" in out and "rescored" in out and "rolled back" not in out
    assert list(tmp_path.glob("*.bak-evidence-*"))
    origins = {r["skill_name"]: r["origin"] for r in c.execute("SELECT * FROM build_skills")}
    assert origins == {"Arc": "text"}  # Comet was classified pob and deleted
    assert c.execute("SELECT COUNT(*) FROM claims WHERE kind='pob'").fetchone()[0] == 0
    conf = c.execute("SELECT confidence FROM builds WHERE id=?", (b,)).fetchone()[0]
    assert conf != 0.7  # rescored from its claims (the text claim only)
    # second run: classification is skipped, --reclassify redoes it
    assert main(["evidence-cleanup"], settings=cfg) == 0
    assert "already classified" in capsys.readouterr().out
    assert main(["evidence-cleanup", "--reclassify", "--dry-run"], settings=cfg) == 0
    assert "already classified" not in capsys.readouterr().out
    c.close()


def test_cli_evidence_cleanup_regear(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from poe2gp.cli import main
    from research.helpers import FakeFetcher, FakeSearch, make_deps

    cfg, c, lid, b = _cli_world(tmp_path)
    c.execute("UPDATE builds SET gear_checked_at = '2026-01-01T00:00:00Z' WHERE id = ?", (b,))
    seen: list[str] = []

    def deps_factory(settings: object, mode: str) -> object:
        seen.append(mode)
        return make_deps({"searxng-general": FakeSearch()}, FakeFetcher())

    assert main(["evidence-cleanup", "--regear"], settings=cfg, deps_factory=deps_factory) == 0
    out = capsys.readouterr().out
    assert seen == ["local"] and "regear done" in out
    stamp = c.execute("SELECT gear_checked_at FROM builds WHERE id=?", (b,)).fetchone()[0]
    assert stamp and stamp != "2026-01-01T00:00:00Z"  # reset cleared it, the regear stamped it

    # a failing regear is reported and exits non-zero, the cleanup itself stays committed
    def broken(settings: object, mode: str) -> object:
        raise RuntimeError("no search configured")

    assert main(["evidence-cleanup", "--regear"], settings=cfg, deps_factory=broken) == 1
    assert "regear failed" in capsys.readouterr().err
    c.close()


def test_cli_dry_run_propagates_real_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from poe2gp.cli import main

    cfg, c, lid, b = _cli_world(tmp_path)

    def boom(conn: sqlite3.Connection, league_id: int) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(cleanup, "reset_research_pobs", boom)
    with pytest.raises(sqlite3.OperationalError):
        main(["evidence-cleanup", "--dry-run"], settings=cfg)
    c.close()


def test_cli_all_leagues_and_scope_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from poe2gp.cli import main

    cfg, c, lid, b = _cli_world(tmp_path)
    c.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, status) VALUES "
        "('old', 'Old', '0.4.0', '2026-01-01T00:00:00Z', 'legacy')"
    )
    assert main(["evidence-cleanup", "--all-leagues", "--dry-run"], settings=cfg) == 0
    out = capsys.readouterr().out
    assert "== forbiddenrites" in out and "== old" in out
    with pytest.raises(SystemExit):
        main(["evidence-cleanup", "--all-leagues", "--league", "old"], settings=cfg)
    c.close()


def test_cli_stance_backfill_applies_after_classifying(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from poe2gp.cli import main
    from research.helpers import FakeLlm

    cfg, c, lid, b = _cli_world(tmp_path)
    cid = int(c.execute("SELECT id FROM claims WHERE kind != 'pob'").fetchone()[0])

    def handler(model_cls: type, user: str) -> StanceReply:
        return StanceReply.model_validate({"items": [{"id": cid, "stance": "nerfed"}]})

    llm = FakeLlm(handler)
    assert main(["stance-backfill", "--dry-run"], settings=cfg, llm_factory=lambda s: llm) == 0
    assert "nothing stored" in capsys.readouterr().out
    assert (
        json.loads(c.execute("SELECT data_json FROM claims WHERE id=?", (cid,)).fetchone()[0]).get(
            "stance"
        )
        is None
    )
    assert main(["stance-backfill"], settings=cfg, llm_factory=lambda s: llm) == 0
    assert "rescored" in capsys.readouterr().out
    data = json.loads(c.execute("SELECT data_json FROM claims WHERE id=?", (cid,)).fetchone()[0])
    assert data["stance"] == "nerfed"
    # the nerfed claim no longer supports the build: only the PoB claim is left (capped)
    assert c.execute("SELECT confidence FROM builds WHERE id=?", (b,)).fetchone()[0] <= 0.3
    c.close()


def test_cli_stance_backfill_interrupt_leaves_db_untouched(tmp_path: Path) -> None:
    from poe2gp.cli import main

    cfg, c, lid, b = _cli_world(tmp_path)

    class Interrupted:
        def chat_json(self, *a: object, **k: object) -> object:
            raise KeyboardInterrupt

    before = c.execute("SELECT data_json FROM claims ORDER BY id").fetchall()
    with pytest.raises(KeyboardInterrupt):
        main(["stance-backfill"], settings=cfg, llm_factory=lambda s: Interrupted())
    assert c.execute("SELECT data_json FROM claims ORDER BY id").fetchall() == before
    c.close()


# --- G2: class/ascendancy normalisation --------------------------------------------------


def test_normalize_build_classes_fixes_unlocked_and_keeps_locked(
    conn: sqlite3.Connection,
) -> None:
    lid = int(conn.execute("SELECT id FROM leagues WHERE slug = ?", (LEAGUE,)).fetchone()["id"])
    b = _make_build(
        conn, "Banner Bot", class_name="Mercenary/Warrior", ascendancy="Mercenary/Warrior"
    )
    locked = _make_build(conn, "Kept", locked=1, class_name="Monk/Huntress")
    clean = _make_build(conn, "Clean", class_name="Witch", ascendancy="Lich")

    result = cleanup.normalize_build_classes(conn, lid)
    assert result.builds == 1
    assert result.render() == "1 build(s) with class/ascendancy normalised"
    row = conn.execute("SELECT class_name, ascendancy FROM builds WHERE id = ?", (b,)).fetchone()
    assert (row["class_name"], row["ascendancy"]) == ("Mercenary", None)
    # locked builds keep their combined values; clean rows are untouched
    assert conn.execute("SELECT class_name FROM builds WHERE id = ?", (locked,)).fetchone()[0] == (
        "Monk/Huntress"
    )
    assert conn.execute("SELECT class_name FROM builds WHERE id = ?", (clean,)).fetchone()[0] == (
        "Witch"
    )
    # idempotent: a second run changes nothing
    assert cleanup.normalize_build_classes(conn, lid).builds == 0


def test_cli_evidence_cleanup_normalises_classes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from poe2gp.cli import main

    cfg, c, lid, b = _cli_world(tmp_path)
    c.execute(
        "UPDATE builds SET class_name = 'Mercenary/Warrior', ascendancy = 'Mercenary/Warrior' "
        "WHERE id = ?",
        (b,),
    )
    assert main(["evidence-cleanup"], settings=cfg) == 0
    out = capsys.readouterr().out
    assert "1 build(s) with class/ascendancy normalised" in out
    row = c.execute("SELECT class_name, ascendancy FROM builds WHERE id = ?", (b,)).fetchone()
    assert (row["class_name"], row["ascendancy"]) == ("Mercenary", None)
    c.close()
