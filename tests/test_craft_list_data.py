"""Craft list data tests (spec 2026-12-18-craft-list, tasks T3): migration 017,
planned crafts from the builder, auto-crafting on first step, path-step costs."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from test_db import _migrate_up_to

from poe2gp import crafts, db


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "test.db")
    db.migrate(c)
    c.execute("INSERT INTO leagues (slug, name, status) VALUES ('l', 'L', 'current')")
    c.execute("INSERT INTO users (username, pw_hash, is_admin) VALUES ('alice', 'x', 0)")
    c.commit()
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _ids(c: sqlite3.Connection) -> tuple[int, int]:
    league = int(c.execute("SELECT id FROM leagues LIMIT 1").fetchone()["id"])
    user = int(c.execute("SELECT id FROM users WHERE username = 'alice'").fetchone()["id"])
    return league, user


def _mk(conn: sqlite3.Connection, *, source: str = "user", build_item_id: int | None = None) -> int:
    league, user = _ids(conn)
    return crafts.create_craft(
        conn,
        league_id=league,
        user_id=user,
        title="Rare Body",
        base_name="Crimson Raiment",
        item_class="body armour",
        ilvl=75,
        targets=[],
        source=source,
        build_item_id=build_item_id,
    )


def test_migration_017_craft_status(tmp_path: Path) -> None:
    """M1 — old 'open' crafts map to crafting (with steps) / planned (without), steps kept."""
    conn = db.connect(tmp_path / "test.db")
    try:
        _migrate_up_to(conn, 16)
        conn.execute("INSERT INTO leagues (id, slug, name, status) VALUES (1, 'l', 'L', 'current')")
        conn.execute("INSERT INTO users (id, username, pw_hash, is_admin) VALUES (1, 'u', 'x', 0)")
        conn.execute("INSERT INTO builds (id, league_id, slug, name) VALUES (1, 1, 'b', 'B')")
        conn.execute(
            "INSERT INTO build_items (id, build_id, item_name, kind) "
            "VALUES (1, 1, 'Rare Body', 'rare')"
        )
        conn.execute(
            "INSERT INTO crafts (id, league_id, user_id, title, base_name, item_class, ilvl,"
            " targets_json, status, created_at, updated_at)"
            " VALUES (1, 1, 1, 'With steps', 'B', 'i', 75, '[]', 'open', 't', 't'),"
            "        (2, 1, 1, 'No steps', 'B', 'i', 75, '[]', 'open', 't', 't'),"
            "        (3, 1, 1, 'Finished', 'B', 'i', 75, '[]', 'done', 't', 't')"
        )
        conn.execute(
            "INSERT INTO craft_steps (craft_id, action, currencies_json, created_at)"
            " VALUES (1, 'Augment', '[]', 't')"
        )
        conn.commit()
        assert db.migrate(conn) == [17, 18, 19, 20, 21, 22, 23, 24, 25, 26]
        rows = conn.execute(
            "SELECT id, status, source, build_item_id FROM crafts ORDER BY id"
        ).fetchall()
        assert [(r["id"], r["status"]) for r in rows] == [
            (1, "crafting"),
            (2, "planned"),
            (3, "done"),
        ]
        assert all(r["source"] == "user" and r["build_item_id"] is None for r in rows)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(crafts)").fetchall()}
        assert {"build_id", "build_slot"} <= cols
        steps = conn.execute(
            "SELECT craft_id, action, attempts, step_index FROM craft_steps"
        ).fetchall()
        assert [(s["craft_id"], s["action"], s["attempts"], s["step_index"]) for s in steps] == [
            (1, "Augment", 1, None)
        ]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        # the new CHECK accepts the new statuses and rejects 'open'
        conn.execute("UPDATE crafts SET status = 'crafting' WHERE id = 2")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE crafts SET status = 'open' WHERE id = 2")
        # source='build' rows keep their link; it goes NULL when the item is deleted
        conn.execute(
            "INSERT INTO crafts (id, league_id, user_id, title, base_name, item_class, ilvl,"
            " targets_json, status, source, build_item_id, created_at, updated_at)"
            " VALUES (4, 1, 1, 'From PoB', 'B', 'i', 75, '[]', 'planned', 'build', 1, 't', 't')"
        )
        conn.execute("DELETE FROM build_items WHERE id = 1")
        assert conn.execute("SELECT build_item_id FROM crafts WHERE id = 4").fetchone()[0] is None
    finally:
        conn.close()


def test_create_planned_craft(conn: sqlite3.Connection) -> None:
    """L1 — saving an item from the builder creates a planned craft in My list."""
    league, user = _ids(conn)
    craft_id = _mk(conn)
    craft = crafts.get_craft(conn, craft_id)
    assert craft is not None
    assert craft.status == "planned"
    assert craft.source == "user"
    assert craft.build_item_id is None
    mine = crafts.list_crafts(conn, league, user_id=user, status="planned")
    assert [c.id for c in mine] == [craft_id]
    # items converted from PoB build items: source='build' + build_item_id link
    conn.execute(
        "INSERT INTO builds (id, league_id, slug, name) VALUES (1, ?, 'b', 'B')", (league,)
    )
    conn.execute(
        "INSERT INTO build_items (id, build_id, item_name, kind) VALUES (1, 1, 'Rare Body', 'rare')"
    )
    conn.commit()
    build_craft = _mk(conn, source="build", build_item_id=1)
    craft = crafts.get_craft(conn, build_craft)
    assert craft is not None
    assert craft.status == "planned"
    assert craft.source == "build"
    assert craft.build_item_id == 1
    with pytest.raises(ValueError):
        _mk(conn, source="bogus")


def test_status_auto_crafting(conn: sqlite3.Connection) -> None:
    """L4 — the first logged step on a planned craft sets it to crafting."""
    craft_id = _mk(conn)
    _, user = _ids(conn)
    assert crafts.get_craft(conn, craft_id) is not None
    assert crafts.get_craft(conn, craft_id).status == "planned"  # type: ignore[union-attr]
    crafts.add_step(
        conn,
        craft_id,
        user_id=user,
        is_admin=False,
        action="Augment",
        currencies=[("Orb of Transmutation", 1)],
        cost_div=None,
        item_text=None,
    )
    assert crafts.get_craft(conn, craft_id).status == "crafting"  # type: ignore[union-attr]
    # later steps keep it crafting; explicit statuses and the 'open' alias still work
    crafts.add_step(
        conn,
        craft_id,
        user_id=user,
        is_admin=False,
        action="Chaos",
        currencies=[],
        cost_div=None,
        item_text=None,
    )
    assert crafts.get_craft(conn, craft_id).status == "crafting"  # type: ignore[union-attr]
    crafts.set_status(conn, craft_id, "done", user_id=user, is_admin=False)
    assert crafts.get_craft(conn, craft_id).status == "done"  # type: ignore[union-attr]
    crafts.set_status(conn, craft_id, "open", user_id=user, is_admin=False)
    assert crafts.get_craft(conn, craft_id).status == "crafting"  # type: ignore[union-attr]


def test_log_path_step_cost(conn: sqlite3.Connection) -> None:
    """L5 — cost = sum(qty x live price) x attempts; a missing price means unknown."""
    craft_id = _mk(conn)
    _, user = _ids(conn)
    prices = {"Orb of Transmutation": 0.05, "Chaos Orb": 0.3}
    step_id = crafts.log_path_step(
        conn,
        craft_id,
        user,
        action_title="Augment",
        currencies=[("Orb of Transmutation", 2), ("Chaos Orb", 1)],
        attempts=3,
        step_index=0,
        item_text=None,
        prices=prices,
    )
    steps = {s.id: s for s in crafts.list_steps(conn, craft_id)}
    step = steps[step_id]
    assert step.cost_div == pytest.approx((2 * 0.05 + 1 * 0.3) * 3)
    assert step.attempts == 3
    assert step.step_index == 0
    assert step.currencies == [
        {"name": "Orb of Transmutation", "qty": 2},
        {"name": "Chaos Orb", "qty": 1},
    ]
    # a currency with no live price -> cost unknown, step still logged
    unknown_id = crafts.log_path_step(
        conn,
        craft_id,
        user,
        action_title="Exalt",
        currencies=[("Perfect Exalted Orb", 1)],
        attempts=2,
        step_index=1,
        item_text=None,
        prices=prices,
    )
    fresh = {s.id: s for s in crafts.list_steps(conn, craft_id)}[unknown_id]
    assert fresh.cost_div is None
    assert fresh.attempts == 2
    # logging a path step flips planned -> crafting too
    assert crafts.get_craft(conn, craft_id).status == "crafting"  # type: ignore[union-attr]


def test_create_craft_build_link_and_log_path_admin(conn: sqlite3.Connection) -> None:
    league, owner = _ids(conn)
    conn.execute("INSERT INTO users (username, pw_hash, is_admin) VALUES ('bob', 'x', 0)")
    other = int(conn.execute("SELECT id FROM users WHERE username = 'bob'").fetchone()["id"])
    conn.execute("INSERT INTO builds (league_id, slug, name) VALUES (?, 'b', 'B')", (league,))
    build_id = int(conn.execute("SELECT id FROM builds").fetchone()["id"])
    craft_id = crafts.create_craft(
        conn,
        league_id=league,
        user_id=owner,
        title="From build",
        base_name="B",
        item_class="i",
        ilvl=75,
        targets=[],
        source="build",
        build_id=build_id,
        build_slot="ring",
    )
    craft = crafts.get_craft(conn, craft_id)
    assert craft is not None
    assert (craft.build_id, craft.build_slot) == (build_id, "ring")
    # deleting the build keeps the craft; the link goes NULL
    conn.execute("DELETE FROM builds WHERE id = ?", (build_id,))
    after = crafts.get_craft(conn, craft_id)
    assert after is not None and after.build_id is None
    kw = {"action_title": "Step", "currencies": [("Chaos Orb", 1)], "attempts": 1, "step_index": 0}
    with pytest.raises(PermissionError):
        crafts.log_path_step(conn, craft_id, other, prices={"Chaos Orb": 1.0}, **kw)
    assert crafts.log_path_step(
        conn, craft_id, other, prices={"Chaos Orb": 1.0}, is_admin=True, **kw
    )
