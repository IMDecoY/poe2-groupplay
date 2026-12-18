"""Craft log tests: roundtrip with costs, owner-only edits, group listing, limits, cascade."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from poe2gp import crafts, db


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "test.db")
    db.migrate(c)
    c.execute("INSERT INTO leagues (slug, name, status) VALUES ('l', 'L', 'current')")
    for username, admin in (("alice", 0), ("bob", 0), ("admin", 1)):
        c.execute(
            "INSERT INTO users (username, pw_hash, is_admin) VALUES (?, ?, ?)",
            (username, "x", admin),
        )
    c.commit()
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _uid(c: sqlite3.Connection, username: str) -> int:
    row = c.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    assert row is not None
    return int(row["id"])


def _league(c: sqlite3.Connection) -> int:
    row = c.execute("SELECT id FROM leagues LIMIT 1").fetchone()
    assert row is not None
    return int(row["id"])


def _new_craft(c: sqlite3.Connection, *, title: str = "Chest") -> int:
    return crafts.create_craft(
        c,
        league_id=_league(c),
        user_id=_uid(c, "alice"),
        title=title,
        base_name="Crimson Raiment",
        item_class="body armour",
        ilvl=75,
        targets=[{"name": "+1 to all spell levels"}],
    )


def test_craft_roundtrip(conn: sqlite3.Connection) -> None:
    """T5.1 — create a craft with steps and costs; total and unknown count."""
    craft_id = _new_craft(conn)
    s1 = crafts.add_step(
        conn,
        craft_id,
        user_id=_uid(conn, "alice"),
        is_admin=False,
        action="Augment",
        currencies=[("Orb of Transmutation", 1)],
        cost_div=0.05,
        item_text=None,
    )
    s2 = crafts.add_step(
        conn,
        craft_id,
        user_id=_uid(conn, "alice"),
        is_admin=False,
        action="Chaos",
        currencies=[("Chaos Orb", 3)],
        cost_div=0.3,
        item_text=None,
    )
    s3 = crafts.add_step(
        conn,
        craft_id,
        user_id=_uid(conn, "alice"),
        is_admin=False,
        action="Annul",
        currencies=[],
        cost_div=None,
        item_text=None,
    )
    steps = crafts.list_steps(conn, craft_id)
    assert [s.id for s in steps] == [s1, s2, s3]
    assert steps[0].currencies == [{"name": "Orb of Transmutation", "qty": 1}]
    assert steps[1].currencies == [{"name": "Chaos Orb", "qty": 3}]
    assert steps[2].currencies == []
    known, unknown = crafts.total_cost(steps)
    assert known == pytest.approx(0.35)
    assert unknown == 1

    craft = crafts.get_craft(conn, craft_id)
    assert craft is not None
    assert craft.title == "Chest"
    assert craft.owner_name == "alice"
    assert craft.targets == [{"name": "+1 to all spell levels"}]
    # created as 'planned'; the steps logged above flipped it to 'crafting' (L4)
    assert craft.status == "crafting"

    crafts.set_status(conn, craft_id, "done", user_id=_uid(conn, "alice"), is_admin=False)
    craft = crafts.get_craft(conn, craft_id)
    assert craft is not None and craft.status == "done"


def test_add_step_validates_qty_and_cost_div(conn: sqlite3.Connection) -> None:
    """qty must be 1..10000; cost_div must be finite and >= 0 (ValueError otherwise)."""
    craft_id = _new_craft(conn)
    kw = {"user_id": _uid(conn, "alice"), "is_admin": False, "action": "Chaos", "item_text": None}
    for currencies, cost_div in (
        ([("Chaos Orb", 0)], None),
        ([("Chaos Orb", -1)], None),
        ([("Chaos Orb", 10001)], None),
        ([], -0.05),
        ([], float("nan")),
        ([], float("inf")),
    ):
        with pytest.raises(ValueError):
            crafts.add_step(conn, craft_id, currencies=currencies, cost_div=cost_div, **kw)
    sid = crafts.add_step(conn, craft_id, currencies=[("Chaos Orb", 10000)], cost_div=0.0, **kw)
    steps = crafts.list_steps(conn, craft_id)
    assert [s.id for s in steps] == [sid]
    assert steps[0].currencies == [{"name": "Chaos Orb", "qty": 10000}]


def test_owner_only(conn: sqlite3.Connection) -> None:
    """T5.2 — non-owner non-admin is refused; admin and owner allowed."""
    craft_id = _new_craft(conn)
    alice, bob, admin = _uid(conn, "alice"), _uid(conn, "bob"), _uid(conn, "admin")
    step_id = crafts.add_step(
        conn,
        craft_id,
        user_id=alice,
        is_admin=False,
        action="Augment",
        currencies=[],
        cost_div=None,
        item_text=None,
    )
    with pytest.raises(PermissionError):
        crafts.add_step(
            conn,
            craft_id,
            user_id=bob,
            is_admin=False,
            action="Chaos",
            currencies=[],
            cost_div=None,
            item_text=None,
        )
    with pytest.raises(PermissionError):
        crafts.set_status(conn, craft_id, "done", user_id=bob, is_admin=False)
    with pytest.raises(PermissionError):
        crafts.delete_step(conn, step_id, user_id=bob, is_admin=False)
    # owner may
    crafts.set_status(conn, craft_id, "done", user_id=alice, is_admin=False)
    crafts.add_step(
        conn,
        craft_id,
        user_id=alice,
        is_admin=False,
        action="Annul",
        currencies=[],
        cost_div=None,
        item_text=None,
    )
    # admin may
    step2 = crafts.add_step(
        conn,
        craft_id,
        user_id=admin,
        is_admin=True,
        action="Annul",
        currencies=[],
        cost_div=None,
        item_text=None,
    )
    crafts.delete_step(conn, step2, user_id=admin, is_admin=True)
    assert crafts.get_craft(conn, craft_id) is not None


def test_list_group_crafts(conn: sqlite3.Connection) -> None:
    """T5.3 — both users' crafts listed, newest updated first."""
    league = _league(conn)
    alice, bob = _uid(conn, "alice"), _uid(conn, "bob")
    c1 = crafts.create_craft(
        conn,
        league_id=league,
        user_id=alice,
        title="Old",
        base_name="B",
        item_class="i",
        ilvl=50,
        targets=[],
    )
    c2 = crafts.create_craft(
        conn,
        league_id=league,
        user_id=bob,
        title="New",
        base_name="B",
        item_class="i",
        ilvl=50,
        targets=[],
    )
    # make c2 strictly newest by bumping its updated_at
    conn.execute("UPDATE crafts SET updated_at = '2099-01-01T00:00:00Z' WHERE id = ?", (c2,))
    conn.commit()
    listed = crafts.list_crafts(conn, league)
    assert [c.id for c in listed] == [c2, c1]
    assert {c.title for c in listed} == {"New", "Old"}
    assert {c.owner_name for c in listed} == {"alice", "bob"}


def test_limits(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError):
        crafts.create_craft(
            conn,
            league_id=_league(conn),
            user_id=1,
            title="",
            base_name="B",
            item_class="i",
            ilvl=50,
            targets=[],
        )
    with pytest.raises(ValueError):
        crafts.create_craft(
            conn,
            league_id=_league(conn),
            user_id=1,
            title="t" * 121,
            base_name="B",
            item_class="i",
            ilvl=50,
            targets=[],
        )
    with pytest.raises(ValueError):
        crafts.create_craft(
            conn,
            league_id=_league(conn),
            user_id=1,
            title="ok",
            base_name="B",
            item_class="i",
            ilvl=101,
            targets=[],
        )
    craft_id = _new_craft(conn)
    alice = _uid(conn, "alice")
    with pytest.raises(ValueError):
        crafts.add_step(
            conn,
            craft_id,
            user_id=alice,
            is_admin=False,
            action="",
            currencies=[],
            cost_div=None,
            item_text=None,
        )
    with pytest.raises(ValueError):
        crafts.add_step(
            conn,
            craft_id,
            user_id=alice,
            is_admin=False,
            action="a" * 201,
            currencies=[],
            cost_div=None,
            item_text=None,
        )
    with pytest.raises(ValueError):
        crafts.add_step(
            conn,
            craft_id,
            user_id=alice,
            is_admin=False,
            action="ok",
            currencies=[],
            cost_div=None,
            item_text="x" * 8193,
        )
    with pytest.raises(ValueError):
        crafts.set_status(conn, craft_id, "weird", user_id=alice, is_admin=False)
    # boundary values pass
    crafts.add_step(
        conn,
        craft_id,
        user_id=alice,
        is_admin=False,
        action="a" * 200,
        currencies=[],
        cost_div=None,
        item_text="y" * 8192,
    )


def test_cascade_delete(conn: sqlite3.Connection) -> None:
    craft_id = _new_craft(conn)
    crafts.add_step(
        conn,
        craft_id,
        user_id=1,
        is_admin=True,
        action="Augment",
        currencies=[],
        cost_div=None,
        item_text=None,
    )
    conn.execute("DELETE FROM crafts WHERE id = ?", (craft_id,))
    conn.commit()
    assert crafts.list_steps(conn, craft_id) == []
    # league cascade takes crafts with it
    league = _league(conn)
    c2 = _new_craft(conn)
    crafts.add_step(
        conn,
        c2,
        user_id=1,
        is_admin=True,
        action="Augment",
        currencies=[],
        cost_div=None,
        item_text=None,
    )
    conn.execute("DELETE FROM leagues WHERE id = ?", (league,))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM craft_steps").fetchone()[0] == 0
