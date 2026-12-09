"""Tests for poe2gp.seed.load_seed."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from poe2gp import db, seed


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "seed-test.db")
    db.migrate(c)
    return c


def test_seed_group_scores(conn: sqlite3.Connection) -> None:
    seed.load_seed(conn)
    method_score = conn.execute(
        "SELECT group_score FROM farm_methods WHERE name LIKE 'Aurabot%'"
    ).fetchone()[0]
    assert method_score >= 0.8
    build_score = conn.execute(
        "SELECT group_score FROM builds WHERE name = 'Ritualist Aura Bot'"
    ).fetchone()[0]
    assert build_score >= 0.8


def _counts(c: sqlite3.Connection) -> dict[str, int]:
    return {
        "builds": c.execute("SELECT COUNT(*) FROM builds").fetchone()[0],
        "methods": c.execute("SELECT COUNT(*) FROM farm_methods").fetchone()[0],
        "facts": c.execute("SELECT COUNT(*) FROM mechanics_facts").fetchone()[0],
    }


def test_seed_idempotent(conn: sqlite3.Connection) -> None:
    first = seed.load_seed(conn)
    assert first["facts"] == 7
    assert first["builds"] == 6
    assert first["methods"] == 2
    assert first["skipped"] == 0
    before = _counts(conn)
    second = seed.load_seed(conn)
    assert second["skipped"] == 15
    assert second["facts"] == 0
    assert second["builds"] == 0
    assert second["methods"] == 0
    assert _counts(conn) == before


def test_seed_sources(conn: sqlite3.Connection) -> None:
    seed.load_seed(conn)
    league_id = conn.execute("SELECT id FROM leagues WHERE slug = 'forbiddenrites'").fetchone()[
        "id"
    ]
    for table, entity_type in (
        ("builds", "build"),
        ("farm_methods", "method"),
        ("mechanics_facts", "mechanic"),
    ):
        rows = conn.execute(f"SELECT id FROM {table} WHERE league_id = ?", (league_id,)).fetchall()
        assert rows, f"no {table} seeded"
        for row in rows:
            n = conn.execute(
                "SELECT COUNT(*) FROM claims WHERE entity_type = ? AND entity_id = ?",
                (entity_type, row["id"]),
            ).fetchone()[0]
            assert n >= 1, f"{table} id {row['id']} has no claims"


def test_seed_role_links_build(conn: sqlite3.Connection) -> None:
    seed.load_seed(conn)
    league_id = conn.execute("SELECT id FROM leagues WHERE slug = 'forbiddenrites'").fetchone()[
        "id"
    ]
    build_id = conn.execute(
        "SELECT id FROM builds WHERE league_id = ? AND name = 'Ritualist Aura Bot'", (league_id,)
    ).fetchone()["id"]
    method_id = conn.execute(
        "SELECT id FROM farm_methods WHERE league_id = ? AND name = ?",
        (league_id, "Aurabot + Carry + Culler party mapping"),
    ).fetchone()["id"]
    row = conn.execute(
        "SELECT build_id, build_hint FROM method_roles WHERE method_id = ? AND role = 'aurabot'",
        (method_id,),
    ).fetchone()
    assert row is not None
    assert row["build_id"] == build_id


def test_seed_creates_league_if_missing(conn: sqlite3.Connection) -> None:
    assert conn.execute("SELECT COUNT(*) FROM leagues").fetchone()[0] == 0
    seed.load_seed(conn)
    row = conn.execute("SELECT slug FROM leagues WHERE slug = 'forbiddenrites'").fetchone()
    assert row is not None
