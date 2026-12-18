"""S4: participation backfill — NULL unlocked methods only, dry-run, invalid answers, CLI (C6)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from poe2gp import db, kb
from poe2gp.research.participation import (
    UNCLEAR_REASON,
    Decision,
    ParticipationReply,
    backfill_participation,
)
from research.helpers import FakeLlm, add_source, league_id

# --- fixtures -----------------------------------------------------------------------------


def _world(tmp_path: Path) -> tuple[Any, sqlite3.Connection, int]:
    from poe2gp.config import Settings

    cfg = Settings(data_dir=tmp_path, research_max_queries=8)
    db.init_db(cfg)
    conn = db.connect(cfg.db_path)
    conn.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, status) VALUES "
        "('forbiddenrites', 'Forbidden Rites', '0.5.0', '2026-05-01T00:00:00Z', 'current')"
    )
    conn.execute(
        "INSERT INTO leagues (slug, name, status) VALUES ('standard', 'Standard', 'current')"
    )
    lid = league_id(conn)
    return cfg, conn, lid


def _method(
    conn: sqlite3.Connection,
    lid: int,
    name: str,
    *,
    locked: int = 0,
    participation: str | None = None,
    summary: str | None = None,
) -> int:
    fields: dict[str, Any] = {"name": name, "locked": locked}
    if participation is not None:
        fields["participation"] = participation
    if summary is not None:
        fields["summary"] = summary
    return kb.create_method(conn, lid, **fields)


def _fake_llm(answers: dict[str, ParticipationReply | BaseException]) -> FakeLlm:
    def handler(model_cls: type, user: str) -> Any:
        for key, out in answers.items():
            if key in user:
                return out
        raise AssertionError(f"no fake answer for prompt: {user}")

    return FakeLlm(handler)


# --- backfill_participation ---------------------------------------------------------------


def test_classifies_only_null_unlocked_methods(
    tmp_path: Path,
) -> None:
    _, conn, lid = _world(tmp_path)
    todo = _method(conn, lid, "XP leech train", participation=None)
    locked = _method(conn, lid, "Locked carry", locked=1)
    done = _method(conn, lid, "Duo mapping", participation="party")
    std = int(conn.execute("SELECT id FROM leagues WHERE slug = 'standard'").fetchone()["id"])
    other_league = _method(conn, std, "Standard carry")

    llm = _fake_llm(
        {"XP leech train": ParticipationReply(participation="service", reason="one carry")}
    )
    decisions = backfill_participation(conn, llm, lid)

    assert decisions == [Decision(todo, "XP leech train", "service", "one carry")]
    assert (
        conn.execute("SELECT participation FROM farm_methods WHERE id = ?", (todo,)).fetchone()[
            "participation"
        ]
        == "service"
    )
    assert (
        conn.execute("SELECT participation FROM farm_methods WHERE id = ?", (locked,)).fetchone()[
            "participation"
        ]
        is None
    )
    assert (
        conn.execute("SELECT participation FROM farm_methods WHERE id = ?", (done,)).fetchone()[
            "participation"
        ]
        == "party"
    )
    assert (
        conn.execute(
            "SELECT participation FROM farm_methods WHERE id = ?", (other_league,)
        ).fetchone()["participation"]
        is None
    )
    assert llm.count("ParticipationReply") == 1


def test_none_league_classifies_every_league(tmp_path: Path) -> None:
    _, conn, lid = _world(tmp_path)
    _method(conn, lid, "Solo trial carry")
    std = int(conn.execute("SELECT id FROM leagues WHERE slug = 'standard'").fetchone()["id"])
    _method(conn, std, "Standard boss carry")
    llm = _fake_llm({"carry": ParticipationReply(participation="service", reason="solo")})
    decisions = backfill_participation(conn, llm, None)
    assert {d.participation for d in decisions} == {"service"}
    assert len(decisions) == 2


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    _, conn, lid = _world(tmp_path)
    mid = _method(conn, lid, "Six-player carry")
    llm = _fake_llm({"Six-player": ParticipationReply(participation="service", reason="all loot")})
    decisions = backfill_participation(conn, llm, lid, dry_run=True)
    assert decisions == [Decision(mid, "Six-player carry", "service", "all loot")]
    assert (
        conn.execute("SELECT participation FROM farm_methods WHERE id = ?", (mid,)).fetchone()[
            "participation"
        ]
        is None
    )


def test_invalid_or_failed_answer_becomes_party(tmp_path: Path) -> None:
    _, conn, lid = _world(tmp_path)
    bad_value = _method(conn, lid, "Weird method", summary=None)
    boom = _method(conn, lid, "Broken method")
    llm = _fake_llm(
        {
            "Weird method": {"participation": "maybe", "reason": "huh"},
            "Broken method": RuntimeError("llm down"),
        }
    )
    decisions = backfill_participation(conn, llm, lid)
    by_name = {d.name: d for d in decisions}
    assert by_name["Weird method"].participation == "party"
    assert by_name["Weird method"].reason == UNCLEAR_REASON
    assert by_name["Broken method"].participation == "party"
    assert by_name["Broken method"].reason == UNCLEAR_REASON
    for mid in (bad_value, boom):
        assert (
            conn.execute("SELECT participation FROM farm_methods WHERE id = ?", (mid,)).fetchone()[
                "participation"
            ]
            == "party"
        )


def test_prompt_carries_name_summary_and_at_most_three_quotes(tmp_path: Path) -> None:
    _, conn, lid = _world(tmp_path)
    mid = _method(conn, lid, "Aurabot carry", summary="carry plus aurabot")
    reddit = add_source(conn, "https://r/1", kind="reddit")
    for i in range(4):
        kb.add_claim(
            conn,
            source_id=reddit,
            league_id=lid,
            entity_type="method",
            entity_id=mid,
            quote=f"quote {i}",
        )
    prompts: list[str] = []

    def handler(model_cls: type, user: str) -> ParticipationReply:
        prompts.append(user)
        return ParticipationReply(participation="party", reason="two actives")

    backfill_participation(conn, FakeLlm(handler), lid)
    assert len(prompts) == 1
    prompt = prompts[0]
    assert "Aurabot carry" in prompt and "carry plus aurabot" in prompt
    for i in range(3):
        assert f"quote {i}" in prompt
    assert "quote 3" not in prompt


# --- CLI ----------------------------------------------------------------------------------


def test_cli_participation_backfill_prints_decisions_and_honours_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from poe2gp.cli import main

    cfg, conn, lid = _world(tmp_path)
    mid = _method(conn, lid, "XP leech train")
    llm = _fake_llm({"XP leech": ParticipationReply(participation="service", reason="one carry")})

    assert (
        main(["participation-backfill", "--dry-run"], settings=cfg, llm_factory=lambda s: llm) == 0
    )
    out = capsys.readouterr().out
    assert f"{mid}\tXP leech train\tservice\tone carry" in out
    assert "nothing stored" in out
    assert (
        conn.execute("SELECT participation FROM farm_methods").fetchone()["participation"] is None
    )

    assert main(["participation-backfill"], settings=cfg, llm_factory=lambda s: llm) == 0
    out = capsys.readouterr().out
    assert f"{mid}\tXP leech train\tservice\tone carry" in out
    assert (
        conn.execute("SELECT participation FROM farm_methods").fetchone()["participation"]
        == "service"
    )
    conn.close()


def test_cli_participation_backfill_all_and_unknown_league(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from poe2gp.cli import main

    cfg, conn, lid = _world(tmp_path)
    _method(conn, lid, "Solo carry")
    std = int(conn.execute("SELECT id FROM leagues WHERE slug = 'standard'").fetchone()["id"])
    _method(conn, std, "Standard carry")
    llm = _fake_llm({"carry": ParticipationReply(participation="service", reason="solo")})

    assert main(["participation-backfill", "--all"], settings=cfg, llm_factory=lambda s: llm) == 0
    out = capsys.readouterr().out
    assert out.count("\tservice\t") == 2

    assert main(["participation-backfill", "--league", "nope"], settings=cfg) == 2
    assert "unknown league" in capsys.readouterr().err
    conn.close()
