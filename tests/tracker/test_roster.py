"""Roster route tests: groups, characters, gear checklist, permissions."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from poe2gp import db, kb


def _insert_league(client: TestClient, slug: str = "test-league") -> int:
    conn = db.connect(Path(client.app.state.settings.db_path))
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?, ?, ?, ?, ?)",
            (slug, slug.title(), "current", "TestLeague", "TradeId"),
        )
        return int(cur.lastrowid)  # type: ignore[arg-type]
    finally:
        conn.close()


def _open(client: TestClient) -> sqlite3.Connection:
    return db.connect(Path(client.app.state.settings.db_path))


def _uid(client: TestClient, username: str) -> int:
    conn = _open(client)
    try:
        row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        assert row is not None
        return int(row["id"])
    finally:
        conn.close()


def test_create_group_and_member(admin_client: TestClient, member_client: TestClient) -> None:
    _insert_league(admin_client)
    pal_id = _uid(admin_client, "pal")
    r = admin_client.post(
        "/l/test-league/group",
        data={
            "name": "Sweaty Squad",
            "member_username": "pal",
            "csrf_token": admin_client.csrf_token,
        },  # type: ignore[attr-defined]
        follow_redirects=False,
    )
    assert r.status_code == 303
    gid = int(r.headers["location"].rsplit("/", 1)[-1])
    conn = _open(admin_client)
    try:
        members = {
            int(row["user_id"])
            for row in conn.execute("SELECT user_id FROM group_members WHERE group_id = ?", (gid,))
        }
    finally:
        conn.close()
    assert members == {_uid(admin_client, "boss"), pal_id}
    page = admin_client.get(f"/l/test-league/group/{gid}")
    assert page.status_code == 200
    assert "Sweaty Squad" in page.text
    assert "pal" in page.text


def test_add_character_assign_build(admin_client: TestClient) -> None:
    _insert_league(admin_client)
    conn = _open(admin_client)
    try:
        build_id = kb.create_build(conn, 1, name="Totem Carry", role="carry")
        from poe2gp import tracker

        group_id = tracker.create_group(conn, 1, "Squad", _uid(admin_client, "boss"))
    finally:
        conn.close()
    r = admin_client.post(
        f"/l/test-league/group/{group_id}/characters",
        data={
            "name": "TotemBoy",
            "class_name": "Druid",
            "ascendancy": "Stormweaver",
            "level": "42",
            "role": "carry",
            "build_id": str(build_id),
            "csrf_token": admin_client.csrf_token,  # type: ignore[attr-defined]
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    page = admin_client.get(f"/l/test-league/group/{group_id}")
    assert "TotemBoy" in page.text
    assert "Stormweaver" in page.text
    assert f"/l/test-league/builds/{build_id}" in page.text


def test_gear_checklist(admin_client: TestClient) -> None:
    _insert_league(admin_client)
    conn = _open(admin_client)
    try:
        build_id = kb.create_build(conn, 1, name="Gear Build")
        kb.set_build_items(
            conn,
            build_id,
            [
                {
                    "slot": "helm",
                    "item_name": "Vision of Orbus",
                    "kind": "unique",
                    "priority": "core",
                    "note": "cheap unique",
                }
            ],
        )
        from poe2gp import tracker

        char_id = tracker.create_character(
            conn, _uid(admin_client, "boss"), 1, name="GearGuy", build_id=build_id
        )
    finally:
        conn.close()
    page = admin_client.get(f"/l/test-league/characters/{char_id}")
    assert page.status_code == 200
    assert "Vision of Orbus" in page.text
    assert "pathofexile.com/trade2" in page.text  # links.item_trade_url
    assert "poe2db.tw" in page.text  # links.poe2db_url
    conn = _open(admin_client)
    try:
        row = conn.execute(
            "SELECT bi.id FROM build_items bi JOIN characters c ON c.build_id = bi.build_id"
            " WHERE c.id = ?",
            (char_id,),
        ).fetchone()
        assert row is not None
        item_id = int(row["id"])
    finally:
        conn.close()
    r = admin_client.post(
        f"/l/test-league/characters/{char_id}/gear/{item_id}",
        data={"have": "1", "csrf_token": admin_client.csrf_token},  # type: ignore[attr-defined]
        follow_redirects=False,
    )
    assert r.status_code == 303
    conn = _open(admin_client)
    try:
        have = conn.execute(
            "SELECT have FROM character_gear WHERE character_id = ? AND build_item_id = ?",
            (char_id, item_id),
        ).fetchone()["have"]
    finally:
        conn.close()
    assert have == 1
    page2 = admin_client.get(f"/l/test-league/characters/{char_id}")
    assert 'value="0"' in page2.text and "checked" in page2.text


def test_char_permissions(member_client: TestClient, admin_client: TestClient) -> None:
    _insert_league(member_client)
    conn = _open(member_client)
    try:
        from poe2gp import tracker

        boss_id = _uid(member_client, "boss")
        char_id = tracker.create_character(conn, boss_id, 1, name="BossChar")
    finally:
        conn.close()
    # admin sees any character; member gets 403 on someone else's
    assert admin_client.get(f"/l/test-league/characters/{char_id}").status_code == 200
    assert member_client.get(f"/l/test-league/characters/{char_id}").status_code == 403
    r = member_client.post(
        f"/l/test-league/characters/{char_id}/gear/1",
        data={"have": "1", "csrf_token": member_client.csrf_token},  # type: ignore[attr-defined]
    )
    assert r.status_code == 403


def test_char_owner_can_toggle(member_client: TestClient) -> None:
    _insert_league(member_client)
    conn = _open(member_client)
    try:
        build_id = kb.create_build(conn, 1, name="B")
        kb.set_build_items(conn, build_id, [{"item_name": "X", "kind": "other"}])
        from poe2gp import tracker

        char_id = tracker.create_character(
            conn, _uid(member_client, "pal"), 1, name="PalChar2", build_id=build_id
        )
    finally:
        conn.close()
    item_id = (
        _open(member_client)
        .execute("SELECT id FROM build_items WHERE build_id = ?", (build_id,))
        .fetchone()["id"]
    )
    r = member_client.post(
        f"/l/test-league/characters/{char_id}/gear/{item_id}",
        data={"have": "1", "csrf_token": member_client.csrf_token},  # type: ignore[attr-defined]
    )
    assert r.status_code in (200, 303)  # TestClient follows the redirect by default


def test_non_member_cannot_view_group(admin_client: TestClient, member_client: TestClient) -> None:
    _insert_league(admin_client)
    conn = _open(admin_client)
    try:
        from poe2gp import tracker

        gid = tracker.create_group(conn, 1, "Admins Only", _uid(admin_client, "boss"))
    finally:
        conn.close()
    assert admin_client.get(f"/l/test-league/group/{gid}").status_code == 200
    assert member_client.get(f"/l/test-league/group/{gid}").status_code == 403
    other = _insert_league(member_client, slug="other-league")
    assert other != 1
    assert member_client.get(f"/l/other-league/group/{gid}").status_code == 404


def _csrf(client: TestClient) -> str:
    return str(client.csrf_token)  # type: ignore[attr-defined]


def _group_with_member(admin_client: TestClient, member: str = "pal") -> tuple[int, int]:
    """League 1 + group owned by boss with `member` as plain member; returns (league, group)."""
    from poe2gp import tracker

    _insert_league(admin_client)
    conn = _open(admin_client)
    try:
        gid = tracker.create_group(conn, 1, "Squad", _uid(admin_client, "boss"))
        tracker.add_member(conn, gid, _uid(admin_client, member))
    finally:
        conn.close()
    return 1, gid


def test_add_member_requires_owner_or_admin(
    admin_client: TestClient, member_client: TestClient
) -> None:
    _, gid = _group_with_member(admin_client)
    url = f"/l/test-league/group/{gid}/members"
    # plain member: 403 whether or not the user exists (no username enumeration)
    for username in ("boss", "does-not-exist"):
        r = member_client.post(url, data={"username": username, "csrf_token": _csrf(member_client)})
        assert r.status_code == 403
    r = admin_client.post(
        url,
        data={"username": "does-not-exist", "csrf_token": _csrf(admin_client)},
    )
    assert r.status_code == 404


def _make_char(admin_client: TestClient, user: str = "pal", name: str = "Edity") -> int:
    from poe2gp import tracker

    conn = _open(admin_client)
    try:
        return tracker.create_character(conn, _uid(admin_client, user), 1, name=name)
    finally:
        conn.close()


def test_edit_character(admin_client: TestClient, member_client: TestClient) -> None:
    _group_with_member(admin_client)
    conn = _open(admin_client)
    try:
        build_id = kb.create_build(conn, 1, name="Edit Build")
        conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES ('other', 'Other', 'current')"
        )
        other_build = kb.create_build(conn, 2, name="Foreign Build")
    finally:
        conn.close()
    char_id = _make_char(admin_client)
    other_char = _make_char(admin_client, user="boss", name="BossOnly")
    url = f"/l/test-league/characters/{char_id}"
    good = {
        "name": "Renamed",
        "class_name": "Witch",
        "ascendancy": "Lich",
        "level": "55",
        "role": "aurabot",
        "build_id": str(build_id),
    }
    # csrf is mandatory
    assert member_client.post(url, data=good).status_code == 403
    r = member_client.post(
        url, data={**good, "csrf_token": _csrf(member_client)}, follow_redirects=False
    )
    assert r.status_code == 303
    conn = _open(admin_client)
    try:
        row = conn.execute("SELECT * FROM characters WHERE id = ?", (char_id,)).fetchone()
    finally:
        conn.close()
    assert (row["name"], row["class_name"], row["level"], row["role"], row["build_id"]) == (
        "Renamed",
        "Witch",
        55,
        "aurabot",
        build_id,
    )
    page = member_client.get(f"/l/test-league/characters/{char_id}")
    assert f'action="/l/test-league/characters/{char_id}"' in page.text
    token = _csrf(member_client)
    bad_cases = [
        ({"role": "wizard"}, 422),
        ({"level": "101"}, 422),
        ({"level": "0"}, 422),
        ({"level": "abc"}, 422),
        ({"build_id": str(other_build)}, 404),  # build of another league
        ({"name": "BossOnly"}, 409),  # duplicate name in league
        ({"name": " "}, 422),
    ]
    for override, status in bad_cases:
        r = member_client.post(url, data={**good, **override, "csrf_token": token})
        assert r.status_code == status, override
    # someone else's character
    r = member_client.post(
        f"/l/test-league/characters/{other_char}", data={**good, "csrf_token": token}
    )
    assert r.status_code == 403


def test_add_character_validation(admin_client: TestClient, member_client: TestClient) -> None:
    _, gid = _group_with_member(admin_client)
    _make_char(admin_client, user="boss", name="Dupe")
    url = f"/l/test-league/group/{gid}/characters"
    token = _csrf(admin_client)
    assert admin_client.post(url, data={"name": "Dupe", "csrf_token": token}).status_code == 409
    for level in ("0", "101", "x"):
        r = admin_client.post(url, data={"name": "Lv", "level": level, "csrf_token": token})
        assert r.status_code == 422, level


def test_toggle_gear_foreign_item_404(admin_client: TestClient, member_client: TestClient) -> None:
    _group_with_member(admin_client)
    conn = _open(admin_client)
    try:
        mine = kb.create_build(conn, 1, name="Mine")
        theirs = kb.create_build(conn, 1, name="Theirs")
        kb.set_build_items(conn, mine, [{"item_name": "A", "kind": "other"}])
        kb.set_build_items(conn, theirs, [{"item_name": "B", "kind": "other"}])
        foreign = conn.execute(
            "SELECT id FROM build_items WHERE build_id = ?", (theirs,)
        ).fetchone()["id"]
        from poe2gp import tracker

        char_id = tracker.create_character(
            conn, _uid(admin_client, "boss"), 1, name="G", build_id=mine
        )
    finally:
        conn.close()
    r = admin_client.post(
        f"/l/test-league/characters/{char_id}/gear/{foreign}",
        data={"have": "1", "csrf_token": _csrf(admin_client)},
        follow_redirects=False,
    )
    assert r.status_code == 404
