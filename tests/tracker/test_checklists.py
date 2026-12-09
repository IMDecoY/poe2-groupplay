"""Checklist tests: grids, per-user toggles, seeding and admin-only template pages."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from poe2gp import auth, checklists, db, tracker


def _open(client: TestClient) -> sqlite3.Connection:
    return db.connect(Path(client.app.state.settings.db_path))


def _insert_league(client: TestClient, slug: str = "test-league") -> int:
    conn = _open(client)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?, ?, ?, ?, ?)",
            (slug, slug.title(), "current", "TestLeague", "TradeId"),
        )
        return int(cur.lastrowid)  # type: ignore[arg-type]
    finally:
        conn.close()


def _uid(client: TestClient, username: str) -> int:
    conn = _open(client)
    try:
        row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        assert row is not None
        return int(row["id"])
    finally:
        conn.close()


def _make_group(client: TestClient, league_id: int, *extra_usernames: str) -> int:
    """Group owned by 'boss' with 'pal' (+ extras) as members; returns group id."""
    conn = _open(client)
    try:
        with db.transaction(conn):
            gid = tracker.create_group(conn, league_id, "Squad", _uid(client, "boss"))
            tracker.add_member(conn, gid, _uid(client, "pal"))
            for username in extra_usernames:
                uid = auth.create_user(conn, username, "correct-horse-battery")
                tracker.add_member(conn, gid, uid)
        return gid
    finally:
        conn.close()


def _template_id(client: TestClient, name: str) -> int:
    conn = _open(client)
    try:
        row = conn.execute("SELECT id FROM checklist_templates WHERE name = ?", (name,)).fetchone()
        assert row is not None, f"template {name!r} missing"
        return int(row["id"])
    finally:
        conn.close()


def test_group_grid(admin_client: TestClient, member_client: TestClient) -> None:
    league_id = _insert_league(admin_client)
    gid = _make_group(admin_client, league_id)
    checklists.seed_default_templates(_open(admin_client))
    template_id = _template_id(admin_client, "Campaign")
    conn = _open(admin_client)
    try:
        items, members, done = checklists.group_grid(conn, template_id, gid)
    finally:
        conn.close()
    labels = [item["label"] for item in items]
    assert labels == [
        "Act 1",
        "Act 2",
        "Act 3",
        "Act 4",
        "Interlude 1",
        "Interlude 2",
        "Interlude 3",
    ]
    usernames = {m["username"] for m in members}
    assert usernames == {"boss", "pal"}
    assert done == set()
    # Page renders for a member too.
    r = admin_client.get(f"/l/test-league/group/{gid}/checklists")
    assert r.status_code == 200
    assert "Campaign" in r.text and "Act 1" in r.text


def test_toggle_only_own_column(admin_client: TestClient, member_client: TestClient) -> None:
    league_id = _insert_league(admin_client)
    gid = _make_group(admin_client, league_id)
    checklists.seed_default_templates(_open(admin_client))
    template_id = _template_id(admin_client, "Group-play setup")
    conn = _open(admin_client)
    try:
        items, _, _ = checklists.group_grid(conn, template_id, gid)
    finally:
        conn.close()
    item_id = int(items[0]["id"])
    url = f"/l/test-league/group/{gid}/checklists/{item_id}/toggle"

    # Member ticks their own column (form fallback + htmx).
    r = member_client.post(
        url, data={"done": "1", "csrf_token": member_client.csrf_token}, follow_redirects=False
    )  # type: ignore[attr-defined]
    assert r.status_code == 303
    r = member_client.post(
        url,
        data={"done": "1", "csrf_token": member_client.csrf_token},  # type: ignore[attr-defined]
        headers={"hx-request": "true"},
    )
    assert r.status_code == 200 and "<input" in r.text

    conn = _open(admin_client)
    try:
        ticks = {
            (int(row["item_id"]), int(row["user_id"]))
            for row in conn.execute("SELECT item_id, user_id FROM checklist_ticks")
        }
    finally:
        conn.close()
    assert ticks == {(item_id, _uid(member_client, "pal"))}

    # Member's page shows their tick; the admin column has no checkbox for them.
    page = member_client.get(f"/l/test-league/group/{gid}/checklists")
    assert page.status_code == 200
    assert "checked" in page.text
    # Admin ticks too -> only own column changes.
    r = admin_client.post(
        url,
        data={"done": "1", "csrf_token": admin_client.csrf_token},  # type: ignore[attr-defined]
        follow_redirects=False,
    )
    assert r.status_code == 303
    conn = _open(admin_client)
    try:
        ticks = {
            (int(row["item_id"]), int(row["user_id"]))
            for row in conn.execute("SELECT item_id, user_id FROM checklist_ticks")
        }
    finally:
        conn.close()
    assert ticks == {
        (item_id, _uid(admin_client, "boss")),
        (item_id, _uid(member_client, "pal")),
    }
    # Untick clears only the toggler's tick.
    r = admin_client.post(
        url,
        data={"done": "0", "csrf_token": admin_client.csrf_token},  # type: ignore[attr-defined]
        follow_redirects=False,
    )
    assert r.status_code == 303
    conn = _open(admin_client)
    try:
        ticks = {
            (int(row["item_id"]), int(row["user_id"]))
            for row in conn.execute("SELECT item_id, user_id FROM checklist_ticks")
        }
    finally:
        conn.close()
    assert ticks == {(item_id, _uid(member_client, "pal"))}


def test_seed_idempotent(admin_client: TestClient) -> None:
    conn = _open(admin_client)
    try:
        # default templates are seeded once at app startup, not on page views
        assert checklists.seed_default_templates(conn) == []
        names = [t["name"] for t in checklists.list_templates(conn)]
        assert names == ["Campaign", "Endgame / Atlas", "Group-play setup"]
        conn.execute("DELETE FROM checklist_templates WHERE name = 'Campaign'")
        assert checklists.seed_default_templates(conn) == ["Campaign"]
        assert checklists.seed_default_templates(conn) == []
        templates = checklists.list_templates(conn)
    finally:
        conn.close()
    counts = {t["name"]: len(t["items"]) for t in templates}
    assert counts == {"Campaign": 7, "Endgame / Atlas": 6, "Group-play setup": 5}


def test_toggle_requires_csrf(admin_client: TestClient, member_client: TestClient) -> None:
    league_id = _insert_league(admin_client)
    gid = _make_group(admin_client, league_id)
    template_id = _template_id(admin_client, "Group-play setup")
    conn = _open(admin_client)
    try:
        items, _, _ = checklists.group_grid(conn, template_id, gid)
    finally:
        conn.close()
    url = f"/l/test-league/group/{int(gid)}/checklists/{int(items[0]['id'])}/toggle"
    r = admin_client.post(url, data={"done": "1"}, follow_redirects=False)
    assert r.status_code == 403


def test_admin_only_templates(admin_client: TestClient, member_client: TestClient) -> None:
    checklists.seed_default_templates(_open(admin_client))
    r = admin_client.get("/admin/checklists")
    assert r.status_code == 200
    assert "Campaign" in r.text
    r = member_client.get("/admin/checklists")
    assert r.status_code == 403
    r = member_client.post(
        "/admin/checklists/templates",
        data={"name": "Nope", "scope": "player", "csrf_token": member_client.csrf_token},  # type: ignore[attr-defined]
    )
    assert r.status_code == 403
    conn = _open(admin_client)
    try:
        names = [row["name"] for row in conn.execute("SELECT name FROM checklist_templates")]
    finally:
        conn.close()
    assert "Nope" not in names
