"""Tests for the emerging-trends board."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi.testclient import TestClient

from poe2gp import db, kb
from poe2gp.web import kbview


def _seed(client: TestClient) -> None:
    conn = db.connect(client.app.state.settings.db_path)  # type: ignore[attr-defined]
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id)"
            " VALUES ('emerg', 'Emerg League', 'current', 'emerg', 'Emerg')"
        )
        league_id = int(cur.lastrowid or 0)
        hot = kb.create_build(conn, league_id, name="Hot Lich", trend_score=3.0)
        kb.create_build(conn, league_id, name="Cold Monk", trend_score=0.5)
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        for i in range(2):
            source_id = kb.upsert_source(
                conn, url=f"https://example.com/hot-{i}", kind="guide", published_at=now
            )
            kb.add_claim(
                conn,
                source_id=source_id,
                league_id=league_id,
                entity_type="build",
                entity_id=hot,
                quote="Hot Lich is great",
                quote_verified=1.0,
                published_at=now,
            )
    finally:
        conn.close()


def test_emerging_page(member_client: TestClient) -> None:
    _seed(member_client)
    resp = member_client.get("/l/emerg/emerging")
    assert resp.status_code == 200
    assert "Hot Lich" in resp.text
    assert "Cold Monk" not in resp.text
    assert "3.0" in resp.text


def test_emerging_page_watch_heading(member_client: TestClient) -> None:
    _seed(member_client)
    resp = member_client.get("/l/emerg/emerging")
    assert resp.status_code == 200
    assert "Watch (at least 1 verified source in the last 7 days)" in resp.text


def test_emerging_requires_login(client: TestClient) -> None:
    resp = client.get("/l/emerg/emerging", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login")


def test_is_emerging_needs_two_recent_sources() -> None:
    base = {"trend_score": 3.0}
    assert not kbview.is_emerging(dict(base))
    assert not kbview.is_emerging({**base, "sources_72h": 1})
    assert not kbview.is_emerging({**base, "sources_72h": None})
    assert kbview.is_emerging({**base, "sources_72h": 2})
    assert kbview.is_emerging({**base, "sources_72h": 5})
    assert not kbview.is_emerging({"trend_score": 1.0, "sources_72h": 5})
