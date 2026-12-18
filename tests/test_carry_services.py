"""Carry services are hidden from lists, overview and alerts; ?services=1 shows them.

Spec: docs/specs/2026-12-18-no-carry-services.md (C3, C4).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx

from poe2gp import db, kb, notify, trends
from poe2gp.config import Settings, load_settings

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

SLUG = "svc-league"
NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)

SERVICE = "Pinnacle Carry Service"
PARTY = "Group Delirium Farms"
NULLP = "Solo Mapping"


def _open(client: TestClient) -> sqlite3.Connection:
    return db.connect(client.app.state.settings.db_path)


def _league(conn: sqlite3.Connection, slug: str = SLUG) -> int:
    conn.execute(
        "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?, ?, ?, ?, ?)",
        (slug, slug.replace("-", " ").title(), "current", slug, f"{slug}-trade"),
    )
    row = conn.execute("SELECT id FROM leagues WHERE slug = ?", (slug,)).fetchone()
    assert row is not None
    return int(row[0])


def _method(conn: sqlite3.Connection, league_id: int, name: str, participation: str | None) -> int:
    fields = {} if participation is None else {"participation": participation}
    if participation in ("party", "service"):
        # D4a group evidence for both, so only the service rule can exclude a service (review)
        fields["party_size_min"] = 2
        fields["party_size_max"] = 6
    return kb.create_method(
        conn,
        league_id,
        name=name,
        status="active",
        confidence=0.9,
        trend_score=0.0,
        first_seen_at="2026-01-15T00:00:00Z",
        **fields,
    )


def _seed_methods(conn: sqlite3.Connection, league_id: int) -> None:
    _method(conn, league_id, SERVICE, "service")
    _method(conn, league_id, PARTY, "party")
    _method(conn, league_id, NULLP, None)  # NULL counts as party


def test_service_hidden_lists(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed_methods(conn, lid)

    names = [m["name"] for m in kb.list_methods(conn, lid)]
    assert SERVICE not in names
    assert PARTY in names and NULLP in names
    with_services = [m["name"] for m in kb.list_methods(conn, lid, include_services=True)]
    assert SERVICE in with_services
    conn.close()

    page = member_client.get(f"/l/{SLUG}/methods")
    assert page.status_code == 200
    assert PARTY in page.text and NULLP in page.text
    assert SERVICE not in page.text
    assert "1 carry service hidden" in page.text

    overview = member_client.get(f"/l/{SLUG}/")
    assert overview.status_code == 200
    assert PARTY in overview.text
    assert SERVICE not in overview.text


def test_services_toggle(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed_methods(conn, lid)
    conn.close()

    page = member_client.get(f"/l/{SLUG}/methods", params={"services": "1"})
    assert page.status_code == 200
    assert SERVICE in page.text
    assert "carry service" in page.text  # badge
    assert "hide carry services" in page.text


def test_filter_form_keeps_services_toggle(member_client: TestClient) -> None:
    """Review R1: the filter form must carry ?services=1 so filtering keeps the toggle."""
    conn = _open(member_client)
    lid = _league(conn)
    _seed_methods(conn, lid)
    conn.close()

    on = member_client.get(f"/l/{SLUG}/methods", params={"services": "1"})
    assert on.status_code == 200
    assert '<input type="hidden" name="services" value="1">' in on.text
    off = member_client.get(f"/l/{SLUG}/methods")
    assert off.status_code == 200
    assert 'name="services"' not in off.text


def test_hidden_services_count_respects_outdated(member_client: TestClient) -> None:
    """Review R1: the hidden count applies the same status filter as the list."""
    conn = _open(member_client)
    lid = _league(conn)
    _method(conn, lid, SERVICE, "service")  # active
    old = _method(conn, lid, "Outdated Carry", "service")
    conn.execute("UPDATE farm_methods SET status = 'outdated' WHERE id = ?", (old,))
    conn.close()

    page = member_client.get(f"/l/{SLUG}/methods")
    assert "1 carry service hidden" in page.text
    with_outdated = member_client.get(f"/l/{SLUG}/methods", params={"outdated": "1"})
    assert "2 carry services hidden" in with_outdated.text


def _alert_db(tmp_path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "carry.db")
    db.migrate(conn)
    conn.execute("INSERT INTO leagues (id, slug, name, status) VALUES (1, 'svc', 'Svc', 'current')")
    return conn


def _method_with_claims(
    conn: sqlite3.Connection, name: str, participation: str | None, *, trend: float, claims: int
) -> int:
    mid = _method(conn, 1, name, participation)
    conn.execute("UPDATE farm_methods SET trend_score = ? WHERE id = ?", (trend, mid))
    recent = trends._iso_z(NOW - timedelta(hours=10))
    for i in range(claims):
        source_id = kb.upsert_source(
            conn, url=f"https://example.com/{name}-{i}", kind="guide", published_at=recent
        )
        kb.add_claim(
            conn,
            source_id=source_id,
            league_id=1,
            entity_type="method",
            entity_id=mid,
            quote_verified=1.0,
            published_at=recent,
        )
    return mid


def test_service_not_in_alerts(tmp_path) -> None:
    conn = _alert_db(tmp_path)
    _method_with_claims(conn, "Hot Service", "service", trend=5.0, claims=2)
    _method_with_claims(conn, "Hot Party", "party", trend=5.0, claims=2)
    _method_with_claims(conn, "Warm Service", "service", trend=1.5, claims=1)
    _method_with_claims(conn, "Warm Party", "party", trend=1.5, claims=1)

    emerging = [e["name"] for e in trends.emerging_entities(conn, 1, NOW)]
    assert "Hot Party" in emerging
    assert "Hot Service" not in emerging

    watch = [e["name"] for e in trends.watch_entities(conn, 1, NOW)]
    assert "Warm Party" in watch
    assert "Warm Service" not in watch

    settings = load_settings(
        {
            "POE2GP_SECRET_KEY": "x",
            "POE2GP_DATA_DIR": str(tmp_path),
            "POE2GP_NTFY_URL": "http://ntfy.local/topic",
        }
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    league = {"id": 1, "slug": "svc", "name": "Svc"}
    assert notify.alert_emerging(conn, settings, client, league, NOW, base_url="http://s") == 1
    titles = [json.loads(r.content)["title"] for r in requests]
    assert any("Hot Party" in t for t in titles)
    assert not any("Hot Service" in t for t in titles)
    conn.close()


def test_admin_sets_participation(admin_client: TestClient, settings: Settings) -> None:
    conn = _open(admin_client)
    lid = _league(conn)
    mid = _method(conn, lid, NULLP, None)
    conn.close()

    form = admin_client.get(f"/l/{SLUG}/methods/{mid}/edit")
    assert form.status_code == 200
    assert 'name="participation"' in form.text
    assert "service" in form.text and "party" in form.text

    save = admin_client.post(
        f"/l/{SLUG}/methods/{mid}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": NULLP,
            "status": "active",
            "participation": "service",
        },
        follow_redirects=False,
    )
    assert save.status_code == 303

    conn = _open(admin_client)
    row = conn.execute("SELECT participation FROM farm_methods WHERE id = ?", (mid,)).fetchone()
    assert row is not None and row[0] == "service"
    assert NULLP not in [m["name"] for m in kb.list_methods(conn, lid)]
    # unset again -> NULL, treated as party
    save = admin_client.post(
        f"/l/{SLUG}/methods/{mid}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": NULLP,
            "status": "active",
            "participation": "",
        },
        follow_redirects=False,
    )
    assert save.status_code == 303
    row = conn.execute("SELECT participation FROM farm_methods WHERE id = ?", (mid,)).fetchone()
    assert row is not None and row[0] is None
    assert NULLP in [m["name"] for m in kb.list_methods(conn, lid)]
    conn.close()


def test_admin_form_marks_current_participation(
    admin_client: TestClient, settings: Settings
) -> None:
    conn = _open(admin_client)
    lid = _league(conn, "svc-two")
    mid = _method(conn, lid, SERVICE, "service")
    conn.close()

    form = admin_client.get(f"/l/svc-two/methods/{mid}/edit")
    assert form.status_code == 200
    assert '<option value="service" selected>' in form.text
