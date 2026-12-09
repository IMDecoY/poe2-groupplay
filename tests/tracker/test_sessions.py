"""Farm session page tests: SVG charts, membership, price fallback, form validation."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from poe2gp import db, farmlog, kb, tracker

SLUG = "test-league"


def _open(client: TestClient) -> sqlite3.Connection:
    return db.connect(Path(client.app.state.settings.db_path))


def _uid(conn: sqlite3.Connection, username: str) -> int:
    row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    assert row is not None
    return int(row["id"])


def _setup(admin: TestClient, *, member: str | None = None) -> tuple[int, int, int]:
    """League + method + group (owned by the admin; optionally with `member`)."""
    conn = _open(admin)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?,?,?,?,?)",
            (SLUG, "Test League", "current", "TestLeague", "TradeId"),
        )
        league_id = int(cur.lastrowid or 0)
        method_id = kb.create_method(conn, league_id, name="Burrows")
        group_id = tracker.create_group(conn, league_id, "Squad", _uid(conn, "boss"))
        if member:
            tracker.add_member(conn, group_id, _uid(conn, member))
        return league_id, group_id, method_id
    finally:
        conn.close()


def _post(client: TestClient, gid: int, **data: str) -> httpx.Response:
    data.setdefault("duration_min", "60")
    return client.post(
        f"/l/{SLUG}/group/{gid}/sessions",
        data={"csrf_token": client.csrf_token, **data},  # type: ignore[attr-defined]
        follow_redirects=False,
    )


def test_sessions_page_has_svg(admin_client: TestClient) -> None:
    _, gid, mid = _setup(admin_client)
    r = _post(
        admin_client,
        gid,
        method_id=str(mid),
        loot="3 x Divine Orb @ 1",
        maps_run="10",
        party_size="4",
        notes="<b>nice</b>",
    )
    assert r.status_code == 303
    page = admin_client.get(f"/l/{SLUG}/group/{gid}/sessions")
    assert page.status_code == 200
    assert page.text.count("<svg") >= 2
    assert "Burrows" in page.text
    assert "&lt;b&gt;nice&lt;/b&gt;" in page.text  # notes are escaped
    assert "<b>nice</b>" not in page.text


def test_non_member_403(admin_client: TestClient, member_client: TestClient) -> None:
    _, gid, _ = _setup(admin_client)
    url = f"/l/{SLUG}/group/{gid}/sessions"
    assert member_client.get(url).status_code == 403
    assert _post(member_client, gid).status_code == 403
    r = member_client.post(
        f"{url}/prices",
        data={"csrf_token": member_client.csrf_token},  # type: ignore[attr-defined]
    )
    assert r.status_code == 403
    # once added, the member may see and log
    conn = _open(admin_client)
    try:
        tracker.add_member(conn, gid, _uid(conn, "pal"))
    finally:
        conn.close()
    assert member_client.get(url).status_code == 200
    assert _post(member_client, gid, loot="1 x Foo @ 1").status_code == 303


def test_anonymous_and_csrf(admin_client: TestClient) -> None:
    _, gid, _ = _setup(admin_client)
    r = admin_client.post(
        f"/l/{SLUG}/group/{gid}/sessions", data={"duration_min": "60"}, follow_redirects=False
    )
    assert r.status_code == 403
    assert admin_client.get(f"/l/{SLUG}/group/{gid + 99}/sessions").status_code == 404


def test_price_fallback_marks_unpriced(admin_client: TestClient) -> None:
    league_id, gid, _ = _setup(admin_client)
    conn = _open(admin_client)
    try:
        conn.execute(
            "INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at) "
            "VALUES (?, 'divine', 'Divine Orb', 1.0, '2026-01-01T00:00:00Z')",
            (league_id,),
        )
    finally:
        conn.close()
    r = _post(admin_client, gid, loot="2 x Divine Orb\n1 x Mystery Thing\n1 x Manual @ 3")
    assert r.status_code == 303
    page = admin_client.get(f"/l/{SLUG}/group/{gid}/sessions")
    assert 'data-testid="unpriced-warning"' in page.text
    assert "Mystery Thing" in page.text
    assert "Manual" not in page.text.split('data-testid="unpriced-warning"')[1].split("</p>")[0]
    conn = _open(admin_client)
    try:
        values = farmlog.session_values(conn, league_id, gid)
    finally:
        conn.close()
    (value,) = values.values()
    assert value["total"] == 5.0  # 2 cached + 3 manual; unpriced counts as 0
    assert value["unpriced"] == ["Mystery Thing"]


def test_validation_errors(admin_client: TestClient) -> None:
    _, gid, _ = _setup(admin_client)
    for bad in (
        {"duration_min": ""},
        {"duration_min": "0"},
        {"duration_min": "abc"},
        {"party_size": "9"},
        {"method_id": "99999"},
        {"started_at": "yesterday"},
        {"total_value_div": "nan"},
        {"loot": "999999999999999999 x Foo"},
    ):
        r = _post(admin_client, gid, **bad)
        assert r.status_code == 422, bad
        assert 'role="alert"' in r.text
    conn = _open(admin_client)
    try:
        assert conn.execute("SELECT COUNT(*) FROM farm_sessions").fetchone()[0] == 0
    finally:
        conn.close()


def test_refresh_prices_uses_client_factory(admin_client: TestClient) -> None:
    league_id, gid, _ = _setup(admin_client)
    payload = {
        "core": {"primary": "divine", "rates": {}},
        "items": [{"id": "alch", "name": "Orb of Alchemy"}],
        "lines": [{"id": "alch", "primaryValue": 0.02}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    admin_client.app.state.http_client_factory = lambda: httpx.Client(  # type: ignore[attr-defined]
        transport=httpx.MockTransport(handler)
    )
    r = admin_client.post(
        f"/l/{SLUG}/group/{gid}/sessions/prices",
        data={"csrf_token": admin_client.csrf_token},  # type: ignore[attr-defined]
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "refreshed=2" in r.headers["location"]
    conn = _open(admin_client)
    try:
        row = conn.execute(
            "SELECT value_div FROM price_cache WHERE league_id = ? AND item_id = 'alch'",
            (league_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and row["value_div"] == 0.02


def test_unpriced_warning_clears_after_prices_arrive(admin_client: TestClient) -> None:
    """Totals are valued at read time: a price refresh fixes old sessions and the warning."""
    league_id, gid, _ = _setup(admin_client)
    assert _post(admin_client, gid, loot="2 x Divine Orb\n1 x Manual @ 3").status_code == 303
    assert _post(admin_client, gid, loot="1 x Orb @ 1", total_value_div="7").status_code == 303
    url = f"/l/{SLUG}/group/{gid}/sessions"
    page = admin_client.get(url)
    assert 'data-testid="unpriced-warning"' in page.text
    assert 'data-testid="session-unpriced"' in page.text  # per-session flag
    assert "1 unpriced" in page.text
    conn = _open(admin_client)
    try:
        conn.execute(
            "INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at) "
            "VALUES (?, 'divine', 'Divine Orb', 1.0, '2026-01-01T00:00:00Z')",
            (league_id,),
        )
        values = farmlog.session_values(conn, league_id, gid)
    finally:
        conn.close()
    assert sorted(v["total"] for v in values.values()) == [5.0, 7.0]  # manual total still wins
    page = admin_client.get(url)
    assert 'data-testid="unpriced-warning"' not in page.text
    assert 'data-testid="session-unpriced"' not in page.text
    assert "5.00" in page.text
