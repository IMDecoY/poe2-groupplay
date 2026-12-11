"""Tests for the research admin UI (no network)."""

from __future__ import annotations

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


def _post_run(client: TestClient, **data: Any) -> Any:
    form = {"csrf_token": client.csrf_token, "backend": "local", "mode": "normal", **data}  # type: ignore[attr-defined]
    return client.post(f"/l/{SLUG}/research/run", data=form, follow_redirects=False)


def _join(client: TestClient) -> None:
    threads: list[threading.Thread] = getattr(client.app.state, "research_threads", [])
    for t in threads:
        t.join(timeout=20)
        assert not t.is_alive()


def test_run_now_starts_and_finishes(admin: TestClient) -> None:
    resp = _post_run(admin, max_fetches="5")
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith(f"/l/{SLUG}/research/runs/")
    _join(admin)
    page = admin.get(location)
    assert page.status_code == 200
    assert "<strong>done</strong>" in page.text
    assert "Report" in page.text
    index = admin.get(f"/l/{SLUG}/research")
    assert index.status_code == 200
    assert location.rsplit("/", 1)[1] in index.text


def test_run_now_claude_code_queues(admin: TestClient) -> None:
    resp = _post_run(admin, backend="claude-code")
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/l/{SLUG}/research"
    conn = _conn(admin)
    try:
        rows = conn.execute(
            "SELECT status, backend FROM research_runs WHERE league_id = "
            "(SELECT id FROM leagues WHERE slug = ?)",
            (SLUG,),
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0]["status"] == "queued"
    assert rows[0]["backend"] == "claude-code"
    # no thread started
    threads = getattr(admin.app.state, "research_threads", [])
    assert not threads


def test_run_in_progress_409(admin: TestClient) -> None:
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
    resp = _post_run(admin)
    assert resp.status_code == 409
    assert "run in progress" in resp.text


def test_cancel_running_sets_flag(admin: TestClient) -> None:
    conn = _conn(admin)
    try:
        league_id = conn.execute("SELECT id FROM leagues WHERE slug = ?", (SLUG,)).fetchone()["id"]
        run_id = conn.execute(
            "INSERT INTO research_runs (league_id, backend, status) "
            "VALUES (?, 'hermes', 'running')",
            (league_id,),
        ).lastrowid
    finally:
        conn.close()
    resp = admin.post(
        f"/l/{SLUG}/research/runs/{run_id}/cancel",
        data={"csrf_token": admin.csrf_token},  # type: ignore[attr-defined]
        follow_redirects=False,
    )
    assert resp.status_code == 303
    conn = _conn(admin)
    try:
        flag = conn.execute(
            "SELECT cancel_requested FROM research_runs WHERE id = ?", (run_id,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert flag == 1


def test_cancel_queued_run_sets_cancelled(admin: TestClient) -> None:
    conn = _conn(admin)
    try:
        league_id = conn.execute("SELECT id FROM leagues WHERE slug = ?", (SLUG,)).fetchone()["id"]
        run_id = conn.execute(
            "INSERT INTO research_runs (league_id, backend, status) "
            "VALUES (?, 'claude-code', 'queued')",
            (league_id,),
        ).lastrowid
        token = admin.csrf_token  # type: ignore[attr-defined]
    finally:
        conn.close()
    resp = admin.post(
        f"/l/{SLUG}/research/runs/{run_id}/cancel",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    conn = _conn(admin)
    try:
        row = conn.execute(
            "SELECT status, finished_at FROM research_runs WHERE id = ?", (run_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row["status"] == "cancelled"
    assert row["finished_at"]


def test_member_403(member_client: TestClient) -> None:
    conn = _conn(member_client)
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES (?, 'Res League', 'current')",
            (SLUG,),
        )
    finally:
        conn.close()
    assert member_client.get(f"/l/{SLUG}/research").status_code == 403
    assert _post_run(member_client).status_code == 403
    assert member_client.get(f"/l/{SLUG}/research/runs/1").status_code == 403


def test_events_partial(admin: TestClient) -> None:
    conn = _conn(admin)
    try:
        league_id = conn.execute("SELECT id FROM leagues WHERE slug = ?", (SLUG,)).fetchone()["id"]
        run_id = conn.execute(
            "INSERT INTO research_runs (league_id, backend, status) VALUES (?, 'hermes', 'queued')",
            (league_id,),
        ).lastrowid
        conn.execute(
            "INSERT INTO research_run_events (run_id, stage, level, message)"
            " VALUES (?, 'plan', 'info', '<b>hello</b> events')",
            (run_id,),
        )
        conn.execute(
            "UPDATE research_runs SET report_md = '<script>x</script>' WHERE id = ?", (run_id,)
        )
    finally:
        conn.close()
    resp = admin.get(f"/l/{SLUG}/research/runs/{run_id}/events")
    assert resp.status_code == 200
    assert "<html" not in resp.text
    assert 'hx-trigger="every 3s [!document.hidden]"' in resp.text
    assert f"/l/{SLUG}/research/runs/{run_id}/events" in resp.text
    assert "&lt;b&gt;hello&lt;/b&gt; events" in resp.text
    assert "<script>x" not in resp.text
    # run page embeds the same block; unknown run -> 404
    assert admin.get(f"/l/{SLUG}/research/runs/{run_id}").status_code == 200
    assert admin.get(f"/l/{SLUG}/research/runs/9999").status_code == 404
