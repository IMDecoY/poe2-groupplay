"""Tests for the backtest page (R1b / T11b)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from poe2gp import db, kb
from poe2gp.config import Settings

START = "2025-01-01T00:00:00+00:00"


def _conn(client: TestClient) -> sqlite3.Connection:
    return db.connect(client.app.state.settings.db_path)


@pytest.fixture
def league(settings: Settings) -> Iterator[dict[str, object]]:
    """A league with start_at + ninja_url, one method backed by 2 verified sources in week 1."""
    db.init_db(settings)
    conn = db.connect(settings.db_path)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id, start_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            ("btleague", "Backtest League", "current", "bt-league", "BtTrade", START),
        )
        league_id = int(cur.lastrowid)
        method_id = kb.create_method(conn, league_id, name="Delirium Farms", status="active")
        for i in range(2):
            source_id = kb.upsert_source(
                conn,
                url=f"https://example.com/guide-{i}",
                kind="guide",
                published_at="2025-01-05T00:00:00+00:00",
            )
            kb.add_claim(
                conn,
                source_id=source_id,
                league_id=league_id,
                entity_type="method",
                entity_id=method_id,
                quote="Delirium farms well in a party",
                quote_verified=1.0,
                published_at="2025-01-05T00:00:00+00:00",
            )
        yield {"id": league_id, "method_id": method_id}
    finally:
        conn.close()


def test_backtest_page_shows_week1(member_client: TestClient, league: dict[str, object]) -> None:
    resp = member_client.get("/l/btleague/backtest")
    assert resp.status_code == 200
    body = resp.text
    assert "week-1" in body
    assert "Delirium Farms" in body
    # poe.ninja time-machine links for the three windows
    assert "timemachine=week-1" in body
    assert "timemachine=week-2" in body
    assert "timemachine=week-4" in body
    assert "pre-league" in body


def test_backtest_no_start_at_message(member_client: TestClient, league: dict[str, object]) -> None:
    conn = _conn(member_client)
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?, ?, ?, ?, ?)",
            ("nostart", "No Start", "current", "ns-league", "NsTrade"),
        )
    finally:
        conn.close()
    resp = member_client.get("/l/nostart/backtest")
    assert resp.status_code == 200
    assert "start_at" in resp.text


def test_backtest_requires_login(client: TestClient) -> None:
    resp = client.get("/l/btleague/backtest", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login")
