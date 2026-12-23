"""Tests for the "Research specific links" form and link runs (no network)."""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any

import pytest
from fastapi.testclient import TestClient
from research.helpers import FakeFetcher, FakeLlm, make_deps

from poe2gp import db
from poe2gp.config import Settings
from poe2gp.research.pipeline import Deps

SLUG = "resleague"
URL_A = "https://example.com/a"
URL_B = "https://example.com/b"


def _conn(client: TestClient) -> sqlite3.Connection:
    return db.connect(client.app.state.settings.db_path)  # type: ignore[attr-defined]


def _fake_deps(settings: Settings, backend: str) -> Deps:
    llm = FakeLlm(lambda cls, user: cls())
    return make_deps({}, FakeFetcher(), llm, expand_queries=False)


@pytest.fixture
def admin(admin_client: TestClient) -> TestClient:
    conn = _conn(admin_client)
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id)"
            " VALUES (?, 'Res League', 'current', 'resleague', 'Res')",
            (SLUG,),
        )
    finally:
        conn.close()
    admin_client.app.state.deps_factory = _fake_deps  # type: ignore[attr-defined]
    return admin_client


def _post_links(client: TestClient, **data: Any) -> Any:
    form = {"csrf_token": client.csrf_token, **data}  # type: ignore[attr-defined]
    return client.post(f"/l/{SLUG}/research/links", data=form, follow_redirects=False)


def _join(client: TestClient) -> None:
    threads: list[threading.Thread] = getattr(client.app.state, "research_threads", [])
    for t in threads:
        t.join(timeout=20)
        assert not t.is_alive()


def _run_row(client: TestClient) -> sqlite3.Row | None:
    conn = _conn(client)
    try:
        return conn.execute(
            "SELECT * FROM research_runs WHERE league_id = "
            "(SELECT id FROM leagues WHERE slug = ?) ORDER BY id DESC LIMIT 1",
            (SLUG,),
        ).fetchone()
    finally:
        conn.close()


def test_links_form_rendered_for_admin(admin: TestClient) -> None:
    page = admin.get(f"/l/{SLUG}/research")
    assert page.status_code == 200
    assert "Research specific links" in page.text
    assert 'name="urls"' in page.text
    assert 'rows="4"' in page.text
    assert "Research these links" in page.text
    assert f"/l/{SLUG}/research/links" in page.text


def test_post_valid_links_starts_link_run(admin: TestClient) -> None:
    resp = _post_links(admin, urls=f"{URL_A}\n\n  {URL_B}  \n")
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith(f"/l/{SLUG}/research/runs/")
    row = _run_row(admin)
    assert row is not None
    assert row["backend"] == "local"
    assert row["mode"] == "normal"
    assert json.loads(row["seed_urls_json"]) == [URL_A, URL_B]
    _join(admin)
    page = admin.get(location)
    assert page.status_code == 200
    assert "Links researched:" in page.text
    assert URL_A in page.text and URL_B in page.text


def test_empty_links_400(admin: TestClient) -> None:
    resp = _post_links(admin, urls="  \n\n  ")
    assert resp.status_code == 400
    assert "Enter at least one link." in resp.text
    assert _run_row(admin) is None


def test_invalid_url_400(admin: TestClient) -> None:
    resp = _post_links(admin, urls="ftp://x")
    assert resp.status_code == 400
    assert "ftp://x" in resp.text
    assert _run_row(admin) is None


def test_busy_league_409(admin: TestClient) -> None:
    conn = _conn(admin)
    try:
        league_id = conn.execute("SELECT id FROM leagues WHERE slug = ?", (SLUG,)).fetchone()["id"]
        conn.execute(
            "INSERT INTO research_runs (league_id, backend, status, started_at, heartbeat_at)"
            " VALUES (?, 'local', 'running', strftime('%Y-%m-%dT%H:%M:%SZ','now'),"
            " strftime('%Y-%m-%dT%H:%M:%SZ','now'))",
            (league_id,),
        )
    finally:
        conn.close()
    resp = _post_links(admin, urls=URL_A)
    assert resp.status_code == 409
    assert "run in progress" in resp.text


def test_run_page_shows_seed_links(admin: TestClient) -> None:
    conn = _conn(admin)
    try:
        league_id = conn.execute("SELECT id FROM leagues WHERE slug = ?", (SLUG,)).fetchone()["id"]
        run_id = conn.execute(
            "INSERT INTO research_runs (league_id, backend, status, seed_urls_json)"
            " VALUES (?, 'local', 'done', ?)",
            (league_id, json.dumps([URL_A])),
        ).lastrowid
    finally:
        conn.close()
    page = admin.get(f"/l/{SLUG}/research/runs/{run_id}")
    assert page.status_code == 200
    assert "Links researched:" in page.text
    assert f'<a href="{URL_A}" target="_blank" rel="noopener noreferrer">' in page.text


def test_run_page_without_seeds(admin: TestClient) -> None:
    conn = _conn(admin)
    try:
        league_id = conn.execute("SELECT id FROM leagues WHERE slug = ?", (SLUG,)).fetchone()["id"]
        run_id = conn.execute(
            "INSERT INTO research_runs (league_id, backend, status) VALUES (?, 'local', 'done')",
            (league_id,),
        ).lastrowid
    finally:
        conn.close()
    page = admin.get(f"/l/{SLUG}/research/runs/{run_id}")
    assert page.status_code == 200
    assert "Links researched:" not in page.text


def test_member_cannot_post_links(member_client: TestClient) -> None:
    conn = _conn(member_client)
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES (?, 'Res League', 'current')",
            (SLUG,),
        )
    finally:
        conn.close()
    assert _post_links(member_client, urls=URL_A).status_code == 403
