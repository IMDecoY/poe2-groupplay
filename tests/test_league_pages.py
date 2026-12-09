from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from poe2gp import db, kb, leagues
from poe2gp.config import Settings

FIXTURES = Path(__file__).parent / "fixtures"


def _conn(settings: Settings) -> sqlite3.Connection:
    return db.connect(settings.db_path)


@pytest.fixture
def seeded(settings: Settings) -> dict[str, int]:
    """Leagues: upcoming Conquerors, current Rites, legacy Old (HC + softcore), permanent."""
    db.init_db(settings)
    conn = _conn(settings)
    try:
        rows = [
            ("conquerors", "Conquerors of Wraeclast", "upcoming", "2026-12-11", 0),
            ("rites", "Forbidden Rites", "current", "2026-06-01", 0),
            ("oldsc", "Old Softcore", "legacy", "2025-01-01", 0),
            ("oldhc", "HC Old", "legacy", "2025-01-01", 1),
            ("standard", "Standard", "current", None, 0),
            ("hardcore", "Hardcore", "current", None, 1),
        ]
        ids = {}
        for slug, name, status, start, hc in rows:
            sort = 100 if name == "Standard" else 101 if name == "Hardcore" else 0
            cur = conn.execute(
                "INSERT INTO leagues (slug, name, status, start_at, hardcore, sort)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (slug, name, status, start, hc, sort),
            )
            ids[slug] = cur.lastrowid
    finally:
        conn.close()
    return ids


def _options(html: str) -> list[str]:
    return re.findall(r'<option value="([^"]+)"', html)


def test_selector_cookie(member_client: TestClient, seeded: dict[str, int]) -> None:
    resp = member_client.get("/leagues/select?slug=oldsc&section=builds", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/l/oldsc/builds"
    assert "league=oldsc" in resp.headers["set-cookie"]
    assert (
        "SameSite=lax" in resp.headers["set-cookie"] or "SameSite=Lax" in resp.headers["set-cookie"]
    )
    assert member_client.cookies.get("league") == "oldsc"
    # "/" redirects to the remembered league
    home = member_client.get("/", follow_redirects=False)
    assert home.status_code == 303 and home.headers["location"] == "/l/oldsc/"
    # visiting a league page sets the cookie too
    page = member_client.get("/l/rites/")
    assert page.status_code == 200
    assert member_client.cookies.get("league") == "rites"
    # junk section is dropped, unknown slug 404s
    junk = member_client.get("/leagues/select?slug=rites&section=../x", follow_redirects=False)
    assert junk.headers["location"] == "/l/rites/"
    assert member_client.get("/leagues/select?slug=nope").status_code == 404


def test_root_falls_back_to_default(member_client: TestClient, seeded: dict[str, int]) -> None:
    member_client.cookies.set("league", "does-not-exist")
    resp = member_client.get("/", follow_redirects=False)
    assert resp.headers["location"] == "/l/conquerors/"


def test_selector_order(member_client: TestClient, seeded: dict[str, int]) -> None:
    html = member_client.get("/l/rites/").text
    opts = _options(html)
    assert opts[:2] == ["conquerors", "rites"]  # current/upcoming, newest first
    assert opts.index("oldsc") > opts.index("rites")
    assert opts.index("oldsc") < opts.index("standard")
    assert opts.index("oldhc") < opts.index("standard")
    assert opts[-2:] == ["standard", "hardcore"]
    assert "<noscript>" in html
    assert re.search(r'<option value="rites" selected>', html)


def test_league_home_counts(
    member_client: TestClient, settings: Settings, seeded: dict[str, int]
) -> None:
    conn = _conn(settings)
    try:
        kb.create_build(conn, seeded["rites"], name="Lich", status="active")
        kb.create_method(conn, seeded["rites"], name="Breach", status="active")
        conn.execute(
            "INSERT INTO research_runs (league_id, backend, status) VALUES (?, 'local', 'done')",
            (seeded["rites"],),
        )
    finally:
        conn.close()
    html = member_client.get("/l/rites/").text
    assert "Forbidden Rites" in html
    assert re.search(r"<strong>1</strong><span>Builds", html)
    assert re.search(r"<strong>1</strong><span>Farming methods", html)
    assert "<strong>done</strong>" in html
    assert member_client.get("/l/nope/").status_code == 404


def test_sources_page_sanitizes_js_url(
    member_client: TestClient, settings: Settings, seeded: dict[str, int]
) -> None:
    conn = _conn(settings)
    try:
        source_id = kb.upsert_source(conn, url="javascript:alert(1)", kind="guide")
        kb.add_claim(
            conn,
            source_id=source_id,
            league_id=seeded["rites"],
            entity_type="method",
            entity_id=kb.create_method(conn, seeded["rites"], name="X", status="active"),
            quote="q",
            quote_verified=1.0,
        )
    finally:
        conn.close()
    html = member_client.get("/l/rites/sources").text
    assert 'href="#"' in html


def test_nav_admin_links(
    admin_client: TestClient, member_client: TestClient, seeded: dict[str, int]
) -> None:
    admin_html = admin_client.get("/l/rites/").text
    member_html = member_client.get("/l/rites/").text
    assert "/admin/users" in admin_html and "/l/rites/research" in admin_html
    assert "/admin/users" not in member_html and "/research" not in member_html
    assert 'action="/logout"' in member_html


def _make_builds(settings: Settings, seeded: dict[str, int]) -> None:
    conn = _conn(settings)
    try:
        bid = kb.create_build(
            conn, seeded["oldsc"], name="Deadeye", status="active", confidence=0.8
        )
        kb.set_build_items(conn, bid, [{"item_name": "Some Bow", "kind": "unique"}])
        mid = kb.create_method(
            conn, seeded["oldsc"], name="Breach farm", status="active", confidence=0.6
        )
        kb.set_method_roles(conn, mid, [{"role": "carry", "count": 1, "build_id": bid}])
    finally:
        conn.close()


def test_copy_forward(admin_client: TestClient, settings: Settings, seeded: dict[str, int]) -> None:
    _make_builds(settings, seeded)
    resp = admin_client.post(
        "/admin/leagues/copy-forward",
        data={
            "csrf_token": admin_client.csrf_token,  # type: ignore[attr-defined]
            "from_slug": "oldsc",
            "to_slug": "conquerors",
        },
    )
    assert resp.status_code == 200
    assert "1 builds, 1 methods" in re.sub(r"\s+", " ", resp.text)
    conn = _conn(settings)
    try:
        b = conn.execute(
            "SELECT * FROM builds WHERE league_id = ?", (seeded["conquerors"],)
        ).fetchone()
        m = conn.execute(
            "SELECT * FROM farm_methods WHERE league_id = ?", (seeded["conquerors"],)
        ).fetchone()
        n_items = conn.execute(
            "SELECT COUNT(*) FROM build_items WHERE build_id = ?", (b["id"],)
        ).fetchone()[0]
        n_roles = conn.execute(
            "SELECT COUNT(*) FROM method_roles WHERE method_id = ?", (m["id"],)
        ).fetchone()[0]
        orig = conn.execute(
            "SELECT id FROM builds WHERE league_id = ?", (seeded["oldsc"],)
        ).fetchone()[0]
    finally:
        conn.close()
    assert b["status"] == "carried-over" and b["confidence"] == pytest.approx(0.4)
    assert b["origin_id"] == orig
    assert m["status"] == "carried-over" and m["confidence"] == pytest.approx(0.3)
    assert n_items == 1 and n_roles == 1


def test_copy_forward_validation(admin_client: TestClient, seeded: dict[str, int]) -> None:
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    same = admin_client.post(
        "/admin/leagues/copy-forward",
        data={"csrf_token": csrf, "from_slug": "rites", "to_slug": "rites"},
    )
    assert same.status_code == 400
    missing = admin_client.post(
        "/admin/leagues/copy-forward",
        data={"csrf_token": csrf, "from_slug": "rites", "to_slug": "zz"},
    )
    assert missing.status_code == 400


def test_member_cannot_admin_leagues(member_client: TestClient, seeded: dict[str, int]) -> None:
    csrf = member_client.csrf_token  # type: ignore[attr-defined]
    assert member_client.get("/admin/leagues").status_code == 403
    assert (
        member_client.post(
            "/admin/leagues/copy-forward",
            data={"csrf_token": csrf, "from_slug": "oldsc", "to_slug": "conquerors"},
        ).status_code
        == 403
    )
    assert (
        member_client.post(
            "/admin/leagues", data={"csrf_token": csrf, "slug": "rites", "patch": "9"}
        ).status_code
        == 403
    )
    assert member_client.post("/admin/leagues/sync", data={"csrf_token": csrf}).status_code == 403


def test_admin_edit_league(
    admin_client: TestClient, settings: Settings, seeded: dict[str, int]
) -> None:
    csrf = admin_client.csrf_token  # type: ignore[attr-defined]
    ok = admin_client.post(
        "/admin/leagues",
        data={
            "csrf_token": csrf,
            "slug": "rites",
            "patch": "0.4.1",
            "start_at": "2026-06-02",
            "end_at": "",
            "status": "legacy",
        },
    )
    assert ok.status_code == 200
    conn = _conn(settings)
    try:
        row = conn.execute("SELECT * FROM leagues WHERE slug = 'rites'").fetchone()
    finally:
        conn.close()
    assert (row["patch"], row["start_at"], row["status"], row["admin_edited"]) == (
        "0.4.1",
        "2026-06-02T00:00:00Z",
        "legacy",
        1,
    )
    # An empty form field clears the column to NULL.
    assert row["end_at"] is None
    bad = admin_client.post(
        "/admin/leagues", data={"csrf_token": csrf, "slug": "rites", "start_at": "tomorrow"}
    )
    assert bad.status_code == 400
    bad2 = admin_client.post(
        "/admin/leagues", data={"csrf_token": csrf, "slug": "rites", "status": "weird"}
    )
    assert bad2.status_code == 400
    # status is NOT NULL: an empty status is a 400, not a 500.
    bad3 = admin_client.post(
        "/admin/leagues", data={"csrf_token": csrf, "slug": "rites", "status": ""}
    )
    assert bad3.status_code == 400
    assert (
        admin_client.post("/admin/leagues", data={"csrf_token": csrf, "slug": "nope"}).status_code
        == 404
    )


def test_admin_sync_now(admin_client: TestClient) -> None:
    index = json.loads((FIXTURES / "ninja_index_state.json").read_text())
    trade = json.loads((FIXTURES / "trade2_leagues.json").read_text())

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == leagues.NINJA_INDEX_URL:
            return httpx.Response(200, json=index)
        return httpx.Response(200, json=trade)

    admin_client.app.state.http_client_factory = lambda: httpx.Client(  # type: ignore[attr-defined]
        transport=httpx.MockTransport(handler)
    )
    resp = admin_client.post("/admin/leagues/sync", data={"csrf_token": admin_client.csrf_token})  # type: ignore[attr-defined]
    assert resp.status_code == 200
    assert "Sync done" in resp.text
    assert "Conquerors of Wraeclast" in resp.text

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    admin_client.app.state.http_client_factory = lambda: httpx.Client(  # type: ignore[attr-defined]
        transport=httpx.MockTransport(boom)
    )
    failed = admin_client.post("/admin/leagues/sync", data={"csrf_token": admin_client.csrf_token})  # type: ignore[attr-defined]
    assert "Sync failed" in failed.text and "Conquerors of Wraeclast" in failed.text
