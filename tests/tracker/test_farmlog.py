"""Farm log tests: loot parsing, session values, div/hour aggregation."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from poe2gp import db, farmlog

LEAGUE = "test-league"


def _seed(c: sqlite3.Connection) -> dict[str, int]:
    c.execute(
        "INSERT INTO leagues (slug, name, status) VALUES (?, ?, ?)",
        (LEAGUE, "Test League", "current"),
    )
    league_id = int(c.execute("SELECT last_insert_rowid()").fetchone()[0])
    c.execute("INSERT INTO users (username, pw_hash) VALUES (?, ?)", ("alice", "x"))
    alice = int(c.execute("SELECT last_insert_rowid()").fetchone()[0])
    c.execute("INSERT INTO users (username, pw_hash) VALUES (?, ?)", ("bob", "x"))
    bob = int(c.execute("SELECT last_insert_rowid()").fetchone()[0])
    c.execute(
        "INSERT INTO groups (league_id, name, created_by) VALUES (?, ?, ?)",
        (league_id, "Squad", alice),
    )
    group_id = int(c.execute("SELECT last_insert_rowid()").fetchone()[0])
    c.execute(
        "INSERT INTO farm_methods (league_id, slug, name) VALUES (?, ?, ?)",
        (league_id, "burrows", "Burrows"),
    )
    method_id = int(c.execute("SELECT last_insert_rowid()").fetchone()[0])
    for item, value in (("Divine Orb", 1.0), ("Exalted Orb", 0.01)):
        c.execute(
            """INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at)
               VALUES (?, ?, ?, ?, '2026-01-01T00:00:00Z')""",
            (league_id, item, item, value),
        )
    return {
        "league_id": league_id,
        "group_id": group_id,
        "method_id": method_id,
        "alice": alice,
        "bob": bob,
    }


@pytest.fixture()
def env(tmp_path: Path) -> tuple[sqlite3.Connection, dict[str, int]]:
    c = db.connect(tmp_path / "t.db")
    db.migrate(c)
    state = _seed(c)
    try:
        yield c, state
    finally:
        c.close()


def test_loot_parse() -> None:
    parsed = farmlog.parse_loot(
        "\n".join(
            [
                "3 x Divine Orb",
                "3x Exalted Orb",
                "Mirror of Life",
                "2 x Scarab @ 0.5",
                "   ",
                "100 x Chaos",
            ]
        )
    )
    assert parsed == [
        {"item": "Divine Orb", "qty": 3.0, "unit_value_div": None, "manual": 0},
        {"item": "Exalted Orb", "qty": 3.0, "unit_value_div": None, "manual": 0},
        {"item": "Mirror of Life", "qty": 1.0, "unit_value_div": None, "manual": 0},
        {"item": "Scarab", "qty": 2.0, "unit_value_div": 0.5, "manual": 1},
        {"item": "Chaos", "qty": 100.0, "unit_value_div": None, "manual": 0},
    ]
    assert farmlog.parse_loot("") == []


def test_add_session_values_loot(env: tuple[sqlite3.Connection, dict[str, int]]) -> None:
    conn, state = env
    sid = farmlog.add_session(
        conn,
        league_id=state["league_id"],
        group_id=state["group_id"],
        method_id=state["method_id"],
        started_at="2026-01-01T12:00:00Z",
        duration_min=60,
        maps_run=10,
        party_size=4,
        notes="nice",
        created_by=state["alice"],
        loot=farmlog.parse_loot("3 x Divine Orb\n1 x Unpriced Thing @ 2.5\n1 x Mystery"),
    )
    row = conn.execute(
        "SELECT total_value_div, maps_run, party_size, notes FROM farm_sessions WHERE id = ?",
        (sid,),
    ).fetchone()
    assert row is not None
    # computed totals are not frozen at insert: NULL means "value at read time"
    assert row["total_value_div"] is None
    # manual price (2.5) wins over cache; unpriced = 0
    values = farmlog.session_values(conn, state["league_id"], state["group_id"])
    assert values[sid]["total"] == pytest.approx(3.0 + 2.5)
    assert values[sid]["unpriced"] == ["Mystery"]
    loot_rows = {
        r["item"]: dict(r)
        for r in conn.execute(
            "SELECT item, qty, unit_value_div, manual FROM farm_session_loot WHERE session_id = ?",
            (sid,),
        ).fetchall()
    }
    assert loot_rows["Divine Orb"]["unit_value_div"] is None
    assert loot_rows["Unpriced Thing"] == {
        "item": "Unpriced Thing",
        "qty": 1.0,
        "unit_value_div": 2.5,
        "manual": 1,
    }
    # explicit total overrides computation
    sid2 = farmlog.add_session(
        conn,
        league_id=state["league_id"],
        group_id=state["group_id"],
        method_id=None,
        started_at="2026-01-01T13:00:00Z",
        duration_min=30,
        loot=[],
        total_value_div=9.0,
    )
    assert (
        conn.execute("SELECT total_value_div FROM farm_sessions WHERE id = ?", (sid2,)).fetchone()[
            0
        ]
        == 9.0
    )


def test_profit_per_hour(env: tuple[sqlite3.Connection, dict[str, int]]) -> None:
    conn, state = env
    farmlog.add_session(
        conn,
        league_id=state["league_id"],
        group_id=state["group_id"],
        method_id=state["method_id"],
        started_at="2026-01-01T12:00:00Z",
        duration_min=60,
        loot=farmlog.parse_loot("3 x Divine Orb"),
        total_value_div=3.0,
    )
    farmlog.add_session(
        conn,
        league_id=state["league_id"],
        group_id=state["group_id"],
        method_id=state["method_id"],
        started_at="2026-01-01T14:00:00Z",
        duration_min=30,
        loot=farmlog.parse_loot("1 x Mystery"),
        total_value_div=1.5,
    )
    farmlog.add_session(
        conn,
        league_id=state["league_id"],
        group_id=state["group_id"],
        method_id=None,
        started_at="2026-01-01T16:00:00Z",
        duration_min=60,
        loot=[],
        total_value_div=0.0,
    )
    rows = farmlog.profit_per_hour(conn, state["league_id"], state["group_id"])
    assert rows[0]["label"] == "Burrows"
    assert rows[0]["sessions"] == 2
    assert rows[0]["hours"] == 1.5
    assert rows[0]["div_total"] == pytest.approx(4.5)
    assert rows[0]["div_per_hour"] == pytest.approx(3.0)
    assert rows[1]["label"] == "Unassigned"
    assert rows[1]["div_per_hour"] == 0.0


def test_per_player(env: tuple[sqlite3.Connection, dict[str, int]]) -> None:
    conn, state = env
    for user, minutes, value in (("alice", 60, 3.0), ("bob", 60, 1.0), ("alice", 60, 1.0)):
        farmlog.add_session(
            conn,
            league_id=state["league_id"],
            group_id=state["group_id"],
            method_id=state["method_id"],
            started_at="2026-01-01T12:00:00Z",
            duration_min=minutes,
            created_by=state[user],
            loot=[],
            total_value_div=value,
        )
    rows = farmlog.per_player(conn, state["league_id"], state["group_id"])
    assert [r["label"] for r in rows] == ["alice", "bob"]
    assert rows[0]["div_per_hour"] == pytest.approx(4.0 / 2.0)
    assert rows[0]["sessions"] == 2
    assert rows[1]["div_per_hour"] == pytest.approx(1.0)
