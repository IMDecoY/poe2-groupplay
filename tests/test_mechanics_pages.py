"""K3: mechanics + sources pages."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from poe2gp import db, kb
from poe2gp.config import Settings


def _conn(settings: Settings) -> sqlite3.Connection:
    return db.connect(Path(settings.db_path))


@pytest.fixture
def league_id(member_client: TestClient, settings: Settings) -> int:
    conn = _conn(settings)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id)"
            " VALUES (?, ?, 'current', NULL, NULL)",
            ("rites", "Forbidden Rites"),
        )
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def test_mechanics_status(member_client: TestClient, settings: Settings, league_id: int) -> None:
    conn = _conn(settings)
    try:
        kb.create_fact(
            conn,
            league_id,
            topic="Bosses",
            statement="Izaro drops tablets",
            status="verified",
            confidence=0.9,
            patch="0.3.0",
        )
        kb.create_fact(
            conn,
            league_id,
            topic="Bosses",
            statement="Maybe a second phase",
            status="unverified",
            confidence=0.4,
        )
        kb.create_fact(
            conn,
            league_id,
            topic="Mapping",
            statement="Waystones stack",
            status="contradicted",
            confidence=0.2,
        )
    finally:
        conn.close()
    resp = member_client.get("/l/rites/mechanics")
    assert resp.status_code == 200
    body = resp.text
    assert "badge-verified" in body
    assert "badge-unverified" in body
    assert "badge-contradicted" in body
    # grouped by topic, topics sorted
    assert body.index(">Bosses<") < body.index(">Mapping<")
    # both Bosses facts under one topic heading, one Mapping heading
    assert body.count(">Bosses<") == 1
    assert body.count(">Mapping<") == 1


def test_mechanics_sources_listed(
    member_client: TestClient, settings: Settings, league_id: int
) -> None:
    conn = _conn(settings)
    try:
        source_id = kb.upsert_source(
            conn,
            url="https://example.com/guide",
            kind="guide",
            title="Boss guide",
            published_at="2026-06-01T00:00:00Z",
        )
        fact_id = kb.create_fact(
            conn, league_id, topic="Bosses", statement="Izaro drops tablets", status="verified"
        )
        kb.add_claim(
            conn,
            source_id=source_id,
            league_id=league_id,
            entity_type="mechanic",
            entity_id=fact_id,
            quote="Tablets drop from Izaro",
            quote_verified=1.0,
        )
    finally:
        conn.close()
    resp = member_client.get("/l/rites/mechanics")
    assert resp.status_code == 200
    body = resp.text
    assert 'href="https://example.com/guide"' in body
    assert "Boss guide" in body
    assert "guide" in body
    assert "2026-06-01" in body
    assert "Tablets drop from Izaro" in body


def test_sources_page_counts_and_filter(
    member_client: TestClient, settings: Settings, league_id: int
) -> None:
    conn = _conn(settings)
    try:
        fact_id = kb.create_fact(conn, league_id, topic="T", statement="S")
        reddit = kb.upsert_source(
            conn,
            url="https://reddit.com/r/1",
            kind="reddit",
            title="Reddit thread",
            published_at="2026-05-01T00:00:00Z",
        )
        guide = kb.upsert_source(
            conn,
            url="https://example.com/g",
            kind="guide",
            title="Guide",
            published_at="2026-05-02T00:00:00Z",
        )
        for i in range(3):
            kb.add_claim(
                conn,
                source_id=reddit,
                league_id=league_id,
                entity_type="mechanic",
                entity_id=fact_id,
                quote=f"q{i}",
                quote_verified=1.0 if i < 2 else 0.5,
            )
        kb.add_claim(
            conn,
            source_id=guide,
            league_id=league_id,
            entity_type="mechanic",
            entity_id=fact_id,
            quote="g",
        )
    finally:
        conn.close()
    resp = member_client.get("/l/rites/sources")
    assert resp.status_code == 200
    body = resp.text
    assert "Reddit thread" in body and "Guide" in body
    # reddit (3 claims) sorts before guide (1 claim)
    assert body.index("Reddit thread") < body.index("Guide")
    assert "reddit: 1" in body and "guide: 1" in body
    # filter
    resp2 = member_client.get("/l/rites/sources", params={"kind": "guide"})
    body2 = resp2.text
    assert "Guide" in body2
    assert "Reddit thread" not in body2


def test_sources_other_league_excluded(
    member_client: TestClient, settings: Settings, league_id: int
) -> None:
    conn = _conn(settings)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES (?, ?, 'current')",
            ("conquerors", "Conquerors"),
        )
        other_id = int(cur.lastrowid or 0)
        fact_id = kb.create_fact(conn, other_id, topic="T", statement="S")
        src = kb.upsert_source(
            conn, url="https://example.com/other", kind="wiki", title="Other league source"
        )
        kb.add_claim(
            conn,
            source_id=src,
            league_id=other_id,
            entity_type="mechanic",
            entity_id=fact_id,
            quote="q",
        )
    finally:
        conn.close()
    body = member_client.get("/l/rites/sources").text
    assert "Other league source" not in body
    assert "no sources yet" in body


def test_mechanics_escaping(member_client: TestClient, settings: Settings, league_id: int) -> None:
    conn = _conn(settings)
    try:
        fact_id = kb.create_fact(conn, league_id, topic="<T>", statement="<b>bold</b> &amp;")
        src = kb.upsert_source(
            conn,
            url="https://example.com/x?q=1&r=2",
            kind="other",
            title="<script>alert(1)</script>",
        )
        kb.add_claim(
            conn,
            source_id=src,
            league_id=league_id,
            entity_type="mechanic",
            entity_id=fact_id,
            quote='quote "quoted" & <em>',
            quote_verified=0.0,
        )
    finally:
        conn.close()
    body = member_client.get("/l/rites/mechanics").text
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;" in body
    assert "<b>bold</b>" not in body
    assert "&lt;b&gt;bold&lt;/b&gt;" in body
