"""T34 UI: Go button, live progress, end summary, sources panel (no network, no real runs)."""

from __future__ import annotations

import json
import sqlite3
import sys
import types
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from poe2gp import db
from poe2gp.web import research_view

SLUG = "goleague"
HOME = f"/l/{SLUG}/"
RESEARCH = f"/l/{SLUG}/research"


def _conn(client: TestClient) -> sqlite3.Connection:
    return db.connect(client.app.state.settings.db_path)  # type: ignore[attr-defined]


def _league(client: TestClient) -> int:
    conn = _conn(client)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES (?, 'Go League', 'current')", (SLUG,)
        )
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def _run(
    client: TestClient,
    league_id: int,
    status: str,
    stats: dict[str, Any] | None = None,
    stages: tuple[str, ...] = (),
) -> int:
    conn = _conn(client)
    try:
        cur = conn.execute(
            "INSERT INTO research_runs (league_id, backend, status, stats_json) "
            "VALUES (?, 'local', ?, ?)",
            (league_id, status, json.dumps(stats or {})),
        )
        rid = int(cur.lastrowid or 0)
        for st in stages:
            conn.execute(
                "INSERT INTO research_run_events (run_id, stage, level, message) "
                "VALUES (?, ?, 'info', ?)",
                (rid, st, f"{st} happened"),
            )
        return rid
    finally:
        conn.close()


@pytest.fixture
def admin(admin_client: TestClient) -> TestClient:
    admin_client.league_id = _league(admin_client)  # type: ignore[attr-defined]
    return admin_client


# --- Go button ---------------------------------------------------------------------------


def test_overview_go_form_for_admin(admin: TestClient) -> None:
    text = admin.get(HOME).text
    assert f'action="/l/{SLUG}/research/run"' in text
    assert 'name="mode" value="normal"' in text
    assert 'name="backend" value="local"' in text
    assert ">Go<" in text
    assert "Last research run" not in text  # no run yet
    assert "No research has run" in text


def test_overview_member_has_no_go(member_client: TestClient) -> None:
    _league(member_client)
    text = member_client.get(HOME).text
    assert "research/run" not in text
    assert "Last research run" not in text


def test_go_form_posts_through_existing_endpoint(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[dict[str, Any]] = []

    def fake_start(conn: sqlite3.Connection, slug: str, **kw: Any) -> int:
        started.append({"slug": slug, **kw})
        raise research_view_pipeline.RunInProgress("run in progress (#1)")

    from poe2gp.research import pipeline as research_view_pipeline

    monkeypatch.setattr(research_view_pipeline, "start_run", fake_start)
    resp = admin.post(
        f"/l/{SLUG}/research/run",
        data={"csrf_token": admin.csrf_token, "backend": "local", "mode": "normal"},  # type: ignore[attr-defined]
    )
    assert resp.status_code == 409
    assert started == [{"slug": SLUG, "mode": "normal", "backend": "local", "trigger": "manual"}]
    assert "run in progress" in resp.text


def test_active_run_turns_go_into_view_progress(admin: TestClient) -> None:
    rid = _run(admin, admin.league_id, "running", stages=("plan",))  # type: ignore[attr-defined]
    for url in (HOME, RESEARCH):
        text = admin.get(url).text
        assert "(view progress)" in text
        assert f'href="/l/{SLUG}/research/runs/{rid}"' in text
        assert 'class="go-form"' not in text


def test_research_page_has_go_first_and_advanced_details(admin: TestClient) -> None:
    text = admin.get(RESEARCH).text
    assert text.index('class="go-form"') < text.index('class="panel adv"')
    assert "Advanced options" in text
    assert 'name="max_fetches"' in text
    assert "/static/research.css" in text


# --- progress ----------------------------------------------------------------------------


def test_active_run_page_shows_stepper_counters_bars(admin: TestClient) -> None:
    stats = {"queries": 10, "results": 80, "fetched": 20, "docs_relevant": 5, "items": 7,
             "gear": {"pobs_matched": 3}}  # fmt: skip
    rid = _run(admin, admin.league_id, "running", stats, ("plan", "search", "fetch"))  # type: ignore[attr-defined]
    text = admin.get(f"{RESEARCH}/runs/{rid}").text
    assert 'aria-live="polite"' in text
    assert 'class="step step-current" aria-current="step"' in text
    assert text.count("step-done") == 2
    assert "Pages fetched" in text and "PoBs matched" in text
    assert 'role="progressbar"' in text
    assert "10 / 40 queries" in text
    assert "20 / 80 pages" in text
    assert "Cancel run" in text
    frag = admin.get(f"{RESEARCH}/runs/{rid}/events").text
    assert 'hx-trigger="every 3s [!document.hidden]"' in frag
    assert "<html" not in frag
    assert "Summary" not in frag  # not finished


def test_finished_run_stops_polling_and_hides_cancel(admin: TestClient) -> None:
    rid = _run(admin, admin.league_id, "done", {}, ("plan", "search", "merge", "gear"))  # type: ignore[attr-defined]
    frag = admin.get(f"{RESEARCH}/runs/{rid}/events").text
    assert "hx-trigger" not in frag
    assert "Cancel run" not in frag
    assert "<strong>done</strong>" in frag
    assert "step-current" not in frag


def test_progress_view_marks_skipped_and_stopped(admin: TestClient) -> None:
    rid = _run(admin, admin.league_id, "failed", {}, ("plan", "search"))  # type: ignore[attr-defined]
    conn = _conn(admin)
    try:
        row = conn.execute("SELECT * FROM research_runs WHERE id = ?", (rid,)).fetchone()
        p = research_view.progress_view(conn, row, admin.app.state.settings)  # type: ignore[attr-defined]
    finally:
        conn.close()
    states = {s["key"]: s["state"] for s in p["steps"]}
    assert states["plan"] == "done" and states["search"] == "stopped"
    assert states["fetch"] == "pending" and states["done"] == "pending"


# --- summary -----------------------------------------------------------------------------


def _fake_summary(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]) -> None:
    def fn(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
        return payload

    monkeypatch.setattr(research_view, "_find_run_summary", lambda: fn)


def test_summary_panel_from_run_summary(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_summary(
        monkeypatch,
        {
            "new_methods": 2,
            "new_method_items": [{"id": 1, "name": "Alpha Farm"}, {"id": 2, "name": "Beta Farm"}],
            "new_builds": 1,
            "new_build_items": [{"id": 9, "name": "Blood Mage"}],
            "new_character_views": 1,
            "character_view_items": [{"id": 11, "name": "Lich View"}],
            "top_movers": [
                {"type": "method", "id": 1, "name": "Alpha Farm", "after": 0.8, "delta": 0.4},
                {"type": "build", "id": 9, "name": "Blood Mage", "after": 0.5, "delta": -0.2},
            ],
            "movers_basis": "confidence_change",
            "movers_note": "Biggest confidence increase during this run.",
            "sources_by_kind": {"youtube": 6, "forum": 3, "empty": 0},
        },
    )
    rid = _run(admin, admin.league_id, "done", {}, ("plan",))  # type: ignore[attr-defined]
    text = admin.get(f"{RESEARCH}/runs/{rid}").text
    assert "<strong>2</strong> new methods" in text
    assert "<strong>1</strong> new build" in text
    assert "<strong>1</strong> new character view" in text
    assert f'href="/l/{SLUG}/methods/1">Alpha Farm' in text
    assert f'href="/l/{SLUG}/builds/9">Blood Mage' in text
    assert f'href="/l/{SLUG}/builds/11">Lich View' in text
    assert "&#9650;+0.4" in text
    assert "mover down" in text and "&#9660;-0.2" in text
    assert "youtube <strong>6</strong>" in text
    assert "empty" not in text.split("sum-sources")[1].split("</p>")[0]
    home = admin.get(HOME).text
    assert "2 new methods · 1 new build · 1 new character view" in home


def test_summary_without_history_shows_note_not_deltas(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_summary(
        monkeypatch,
        {
            "top_movers": [{"type": "method", "id": 1, "name": "Top", "after": 0.9, "delta": 0.0}],
            "movers_basis": "top_confidence",
            "movers_note": "No score history for this run: showing the most confident entries.",
        },
    )
    rid = _run(admin, admin.league_id, "done", {}, ("plan",))  # type: ignore[attr-defined]
    text = admin.get(f"{RESEARCH}/runs/{rid}").text
    assert "No score history for this run" in text
    assert "conf 0.90" in text
    assert "mover up" not in text


def test_summary_fallback_from_stats(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(research_view, "_find_run_summary", lambda: None)
    conn = _conn(admin)
    try:
        conn.execute(
            "INSERT INTO farm_methods (id, league_id, slug, name) "
            "VALUES (7, ?, 'fallback-farm', 'Fallback Farm')",
            (admin.league_id,),  # type: ignore[attr-defined]
        )
    finally:
        conn.close()
    stats = {"new_ids": {"method": [7]}, "updated_ids": {"method": [7]}, "fetched": 12}
    rid = _run(admin, admin.league_id, "done", stats, ("plan",))  # type: ignore[attr-defined]
    text = admin.get(f"{RESEARCH}/runs/{rid}").text
    assert "Fallback Farm" in text
    assert "fetched <strong>12</strong>" in text


def test_real_run_summary_renders(admin: TestClient) -> None:
    rid = _run(admin, admin.league_id, "done", {"fetched": 3}, ("plan",))  # type: ignore[attr-defined]
    text = admin.get(f"{RESEARCH}/runs/{rid}").text
    assert 'id="h-summary"' in text
    assert "<strong>0</strong> new methods" in text


def test_summary_not_shown_while_running(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_summary(monkeypatch, {"new_methods": [{"id": 1, "name": "Zed"}]})
    rid = _run(admin, admin.league_id, "running", {}, ("plan",))  # type: ignore[attr-defined]
    assert "Zed" not in admin.get(f"{RESEARCH}/runs/{rid}").text


def test_run_summary_crash_falls_back(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
        raise RuntimeError("nope")

    monkeypatch.setattr(research_view, "_find_run_summary", lambda: boom)
    rid = _run(admin, admin.league_id, "done", {}, ("plan",))  # type: ignore[attr-defined]
    assert admin.get(f"{RESEARCH}/runs/{rid}").status_code == 200


@pytest.mark.parametrize(
    "stats",
    [
        {"updated_ids": [1]},
        {"updated_ids": {"method": 3, "build": "x"}},
        {"new_ids": "x"},
        {"new_ids": {"method": 3}},
        {"new_ids": {"method": [True, None, "a", 2**70, -1, [1]]}},
        {"gear": {"ref_new_ids": 5}},
        {"gear": "x"},
        {"gear": [1]},
        {"queries": [1], "fetched": {"a": 1}, "videos": "x", "docs_relevant": float("inf")},
        [1, 2],
    ],
)
def test_wrong_shape_stats_never_500(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch, stats: Any
) -> None:
    for real in (True, False):
        if not real:
            monkeypatch.setattr(research_view, "_find_run_summary", lambda: None)
        rid = _run(admin, admin.league_id, "done", stats, ("plan",))  # type: ignore[attr-defined]
        for url in (HOME, RESEARCH, f"{RESEARCH}/runs/{rid}", f"{RESEARCH}/runs/{rid}/events"):
            assert admin.get(url).status_code == 200, url


def test_summary_view_last_resort_returns_none(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any) -> Any:
        raise RuntimeError("x")

    monkeypatch.setattr(research_view, "_build_summary", boom)
    rid = _run(admin, admin.league_id, "done", {}, ("plan",))  # type: ignore[attr-defined]
    assert admin.get(f"{RESEARCH}/runs/{rid}").status_code == 200
    assert admin.get(HOME).status_code == 200


# --- accessibility / polling --------------------------------------------------------------


def test_live_region_is_small_status_only(admin: TestClient) -> None:
    rid = _run(admin, admin.league_id, "running", {}, ("plan", "search"))  # type: ignore[attr-defined]
    page = admin.get(f"{RESEARCH}/runs/{rid}").text
    assert page.count('aria-live="polite"') == 1
    assert '<div id="run-announce" class="sr-only" aria-live="polite"' in page
    assert "Run running, stage search" in page
    assert "/static/research.js" in page
    base = f"{RESEARCH}/runs/{rid}/events"
    frag = admin.get(f"{base}?seen=running%3Aplan").text  # stage changed since -> announce
    assert 'hx-swap-oob="innerHTML"' in frag and "stage search" in frag
    assert "seen=running%3Asearch" in frag
    same = admin.get(f"{base}?seen=running%3Asearch").text  # nothing changed -> silent
    assert "hx-swap-oob" not in same
    assert 'aria-live="polite"' not in frag


def test_running_go_link_keeps_link_role(admin: TestClient) -> None:
    _run(admin, admin.league_id, "running", {}, ("plan",))  # type: ignore[attr-defined]
    text = admin.get(HOME).text
    assert '<a class="go-btn go-running" role="status"' not in text
    assert '<span role="status"><a class="go-btn go-running"' in text


def test_polling_only_while_visible(admin: TestClient) -> None:
    rid = _run(admin, admin.league_id, "running", {}, ("plan",))  # type: ignore[attr-defined]
    frag = admin.get(f"{RESEARCH}/runs/{rid}/events").text
    assert "[!document.hidden]" in frag


# --- sources panel -----------------------------------------------------------------------


def _fake_sources(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]] | None) -> None:
    mod: Any = None
    if rows is not None:
        mod = types.ModuleType("poe2gp.research.sources")
        fn: Callable[[Any], list[dict[str, Any]]] = lambda settings: rows  # noqa: E731
        mod.list_sources = fn
    monkeypatch.setitem(sys.modules, "poe2gp.research.sources", mod)  # None -> ImportError


def test_sources_panel_lists_modes_and_status(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_sources(
        monkeypatch,
        [
            {"id": "reddit", "label": "Reddit", "mode": "snippets", "available": True,
             "reason": "awaiting Reddit approval"},
            {"id": "forum", "label": "Forum", "mode": "off", "available": False,
             "reason": "switched off"},
            {"id": "youtube", "label": "YouTube", "mode": "title, description, transcript",
             "available": True, "reason": ""},
        ],
    )  # fmt: skip
    text = admin.get(RESEARCH).text
    assert "Reddit" in text and "awaiting Reddit approval" in text
    assert "snippets" in text
    assert "title, description, transcript" in text
    assert "&#10003;</span> available" in text
    assert 'class="src-wait">awaiting Reddit approval' in text
    assert 'class="src-off">off' in text
    assert "POE2GP_YOUTUBE_API_KEY" not in text


def test_sources_panel_hidden_without_registry(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_sources(monkeypatch, None)
    resp = admin.get(RESEARCH)
    assert resp.status_code == 200
    assert 'id="h-sources"' not in resp.text


def test_sources_panel_escapes(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_sources(
        monkeypatch,
        [{"id": "x", "label": "<b>X</b>", "mode": "m", "available": False, "reason": "<i>r</i>"}],
    )
    text = admin.get(RESEARCH).text
    assert "<b>X</b>" not in text and "&lt;b&gt;X&lt;/b&gt;" in text


def test_dead_run_page_shows_failed_not_running(admin: TestClient) -> None:
    """A run whose heartbeat stopped is swept when its page or event feed is polled."""
    rid = _run(admin, admin.league_id, "running", stages=("extract",))  # type: ignore[attr-defined]
    conn = _conn(admin)
    try:
        conn.execute(
            "UPDATE research_runs SET heartbeat_at = '2020-01-01T00:00:00Z' WHERE id = ?", (rid,)
        )
    finally:
        conn.close()
    resp = admin.get(f"{RESEARCH}/runs/{rid}/events")
    assert resp.status_code == 200
    conn = _conn(admin)
    try:
        row = conn.execute(
            "SELECT status, error FROM research_runs WHERE id = ?", (rid,)
        ).fetchone()
    finally:
        conn.close()
    assert row["status"] == "failed" and row["error"] == "stale: worker died"
