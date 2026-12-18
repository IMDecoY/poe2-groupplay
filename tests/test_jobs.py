"""Tests for the scheduled jobs (no network)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from poe2gp import db
from poe2gp.app import create_app
from poe2gp.config import Settings
from poe2gp.jobs import make_jobs

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def conn_factory(settings: Settings) -> Iterator[object]:
    db.init_db(settings)
    yield lambda: db.connect(settings.db_path)


def _handler(request: httpx.Request) -> httpx.Response:
    if "index-state" in request.url.path:
        return httpx.Response(200, content=(FIXTURES / "ninja_index_state.json").read_bytes())
    if "trade2/data/leagues" in request.url.path:
        return httpx.Response(200, content=(FIXTURES / "trade2_leagues.json").read_bytes())
    return httpx.Response(404)


def test_jobs_league_sync(settings: Settings, conn_factory: object) -> None:
    jobs = make_jobs(
        settings,
        conn_factory,  # type: ignore[arg-type]
        lambda: httpx.Client(transport=httpx.MockTransport(_handler)),
    )
    jobs["league_sync"]("")
    conn = db.connect(settings.db_path)
    try:
        slugs = {r["slug"] for r in conn.execute("SELECT slug FROM leagues")}
    finally:
        conn.close()
    assert "forbiddenrites" in slugs
    assert "standard" in slugs


def test_jobs_research_claude_code_queued(settings: Settings, conn_factory: object) -> None:
    conn = db.connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES ('jobleague', 'Job League', 'current')"
        )
    finally:
        conn.close()
    cc_settings = Settings(
        **{
            **settings.__dict__,
            "research_backend": "claude-code",
            "worker_token": "t0k",
            "research_supplement_fetches": 0,
        }
    )

    def no_client() -> httpx.Client:
        raise AssertionError("no http client should be needed for a queued run")

    jobs = make_jobs(cc_settings, conn_factory, no_client)  # type: ignore[arg-type]
    jobs["research"]("jobleague")
    jobs["research"]("jobleague")  # second call: a run is already pending -> skipped

    conn = db.connect(settings.db_path)
    try:
        rows: list[sqlite3.Row] = conn.execute(
            "SELECT status, backend, trigger, started_at FROM research_runs"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0]["status"] == "queued"
    assert rows[0]["backend"] == "claude-code"
    assert rows[0]["trigger"] == "schedule"
    assert rows[0]["started_at"] is None


def test_enqueue_without_worker_token_inserts_nothing(
    settings: Settings, conn_factory: object
) -> None:
    conn = db.connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES ('tokleague', 'Tok', 'current')"
        )
    finally:
        conn.close()
    cc_settings = Settings(**{**settings.__dict__, "research_backend": "claude-code"})
    assert cc_settings.worker_token is None

    def no_client() -> httpx.Client:
        raise AssertionError("no http client should be needed")

    jobs = make_jobs(cc_settings, conn_factory, no_client)  # type: ignore[arg-type]
    jobs["research"]("tokleague")

    conn = db.connect(settings.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) AS n FROM research_runs").fetchone()["n"] == 0
    finally:
        conn.close()


def test_local_research_client_failure_marks_run_failed(
    settings: Settings, conn_factory: object
) -> None:
    conn = db.connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status) "
            "VALUES ('failleague', 'Fail League', 'current')"
        )
    finally:
        conn.close()

    def boom() -> httpx.Client:
        raise RuntimeError("kaboom")

    jobs = make_jobs(settings, conn_factory, boom)  # type: ignore[arg-type]
    jobs["research"]("failleague")  # must not raise

    conn = db.connect(settings.db_path)
    try:
        rows: list[sqlite3.Row] = conn.execute(
            "SELECT status, error, finished_at FROM research_runs"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0]["status"] == "failed"
    assert "kaboom" in (rows[0]["error"] or "")
    assert rows[0]["finished_at"] is not None


def test_scheduler_not_started_when_off(settings: Settings) -> None:
    assert settings.schedule == "off"
    with TestClient(create_app(settings)) as c:
        assert c.app.state.scheduler is None  # type: ignore[attr-defined]


def test_price_refresh_runs_even_when_schedule_off(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prices are automatic: schedule=off keeps research off but still starts the price job."""
    import dataclasses

    import poe2gp.app as app_mod

    def fake_make_jobs(*_a: object, **_k: object) -> dict[str, object]:
        noop = lambda _slug: None  # noqa: E731
        return {"prices": noop, "research": noop, "ninja_snapshot": noop, "league_sync": noop}

    monkeypatch.setattr(app_mod, "make_jobs", fake_make_jobs)
    on = dataclasses.replace(settings, price_refresh=True)
    with TestClient(create_app(on)) as c:
        sched = c.app.state.scheduler  # type: ignore[attr-defined]
        assert sched is not None
        assert sorted(sched._jobs) == ["prices"]
    off = dataclasses.replace(settings, price_refresh=False)
    with TestClient(create_app(off)) as c:
        assert c.app.state.scheduler is None  # type: ignore[attr-defined]


def test_scheduler_skips_unregistered_jobs(settings: Settings, conn_factory: object) -> None:
    from datetime import UTC, datetime

    from poe2gp.scheduler import Scheduler

    sched = Scheduler(
        conn_factory=conn_factory,  # type: ignore[arg-type]
        preset="off",
        jobs={},
        clock=lambda: datetime.now(UTC),
        sleep=lambda _s: None,  # type: ignore[arg-type,return-value]
        close_conn=False,
    )
    conn = db.connect(settings.db_path)
    try:
        sched._run_job(conn, "ninja_snapshot", "x", datetime.now(UTC))  # no KeyError
        assert sched._last_run(conn, "ninja_snapshot", "x") is None
    finally:
        conn.close()


def test_jobs_ninja_snapshot_alerts_even_without_new_rows(
    settings: Settings, conn_factory: object
) -> None:
    """Alerts run whether or not the snapshot inserted anything (e.g. already taken today)."""
    from datetime import UTC, datetime, timedelta

    conn = db.connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO leagues (id, slug, name, status, ninja_url) "
            "VALUES (50, 'hot', 'Hot League', 'current', 'hot')"
        )
        conn.execute(
            "INSERT INTO farm_methods (league_id, slug, name, trend_score, group_score) "
            "VALUES (50, 'm', 'Hot Method', 4.0, 0.8)"
        )
        method_id = conn.execute("SELECT id FROM farm_methods").fetchone()["id"]
        recent = (datetime.now(UTC) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for i in (1, 2):
            conn.execute("INSERT INTO sources (id, url, kind) VALUES (?, ?, 'other')", (i, f"u{i}"))
            conn.execute(
                "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
                " quote_verified, published_at) VALUES (?, 50, 'method', ?, 1.0, ?)",
                (i, method_id, recent),
            )
    finally:
        conn.close()
    notified: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "ntfy" in request.url.host:
            notified.append(request)
            return httpx.Response(200)
        return httpx.Response(500)  # snapshot fetch fails -> nothing inserted

    ntfy_settings = Settings(**{**settings.__dict__, "ntfy_url": "http://ntfy.local/t"})
    jobs = make_jobs(
        ntfy_settings, conn_factory, lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    jobs["ninja_snapshot"]("hot")
    assert len(notified) == 1


def test_jobs_ninja_snapshot_alerts_when_snapshot_fetch_fails(
    settings: Settings, conn_factory: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing ninja snapshot fetch must not prevent the alert step."""
    from poe2gp import jobs as jobs_module

    conn = db.connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO leagues (id, slug, name, status, ninja_url) "
            "VALUES (51, 'cold', 'Cold League', 'current', 'cold')"
        )
    finally:
        conn.close()

    calls: list[str] = []

    def fake_snapshot(*_a: object, **_k: object) -> int:
        calls.append("snapshot")
        raise RuntimeError("boom")

    def fake_alert(*_a: object, **_k: object) -> int:
        calls.append("alert")
        return 0

    monkeypatch.setattr(jobs_module.trends, "snapshot_ninja_classes", fake_snapshot)
    monkeypatch.setattr(jobs_module.notify, "alert_emerging", fake_alert)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    jobs = make_jobs(
        settings,
        conn_factory,  # type: ignore[arg-type]
        lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    jobs["ninja_snapshot"]("cold")
    assert "snapshot" in calls
    assert "alert" in calls


def _league_with_queued_run(settings: Settings, slug: str, trigger: str, hours_old: int) -> None:
    conn = db.connect(settings.db_path)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES (?, ?, 'current')", (slug, slug)
        )
        conn.execute(
            "INSERT INTO research_runs (league_id, mode, backend, trigger, status, created_at) "
            "VALUES (?, 'normal', 'claude-code', ?, 'queued', "
            "strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?))",
            (cur.lastrowid, trigger, f"-{hours_old} hours"),
        )
    finally:
        conn.close()


def _cc(settings: Settings, **kw: object) -> Settings:
    """Claude-code backend with a worker token; the supplement is off unless asked for."""
    base: dict[str, object] = {
        **settings.__dict__,
        "research_backend": "claude-code",
        "worker_token": "t",
        "research_supplement_fetches": 0,
    }
    return Settings(**{**base, **kw})  # type: ignore[arg-type]


def _runs(settings: Settings) -> list[sqlite3.Row]:
    conn = db.connect(settings.db_path)
    try:
        return conn.execute(
            "SELECT backend, trigger, status, error FROM research_runs ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def test_enqueue_sweeps_expired_queued_run(settings: Settings, conn_factory: object) -> None:
    """A 24 h-old queued run (no worker online) is expired, so a new run can be queued."""
    _league_with_queued_run(settings, "oldq", "manual", 30)
    cc = _cc(settings)

    def no_client() -> httpx.Client:
        raise AssertionError("no http client should be needed for a queued run")

    make_jobs(cc, conn_factory, no_client)["research"]("oldq")  # type: ignore[arg-type]
    rows = _runs(settings)
    assert [r["status"] for r in rows] == ["failed", "queued"]
    assert "expired" in (rows[0]["error"] or "")


def test_unclaimed_scheduled_run_falls_back_to_local(
    settings: Settings, conn_factory: object
) -> None:
    """A scheduled agent run nobody claimed within the fallback window runs locally instead."""
    _league_with_queued_run(settings, "fallq", "schedule", 7)
    cc = Settings(
        **{
            **settings.__dict__,
            "research_backend": "claude-code",
            "worker_token": "t",
            "research_agent_fallback_hours": 6,
        }
    )

    def boom() -> httpx.Client:  # the local run starts, then fails on its client: enough here
        raise RuntimeError("kaboom")

    make_jobs(cc, conn_factory, boom)["research"]("fallq")  # type: ignore[arg-type]
    rows = _runs(settings)
    assert len(rows) == 2
    assert rows[0]["status"] == "failed" and "ran locally instead" in rows[0]["error"]
    assert rows[1]["backend"] == "local" and rows[1]["trigger"] == "schedule"


def test_recent_unclaimed_run_is_not_replaced(settings: Settings, conn_factory: object) -> None:
    _league_with_queued_run(settings, "freshq", "schedule", 2)
    cc = _cc(settings)

    def no_client() -> httpx.Client:
        raise AssertionError("must not run locally")

    make_jobs(cc, conn_factory, no_client)["research"]("freshq")  # type: ignore[arg-type]
    assert [r["status"] for r in _runs(settings)] == ["queued"]


def test_expired_scheduled_run_falls_back_to_local(
    settings: Settings, conn_factory: object
) -> None:
    """24 h+ cadences: a worker claim already expired the unclaimed scheduled run."""
    _league_with_queued_run(settings, "expq", "schedule", 1)
    conn = db.connect(settings.db_path)
    try:
        conn.execute(
            "UPDATE research_runs SET status = 'failed', error = 'queued run expired (no worker)'"
        )
    finally:
        conn.close()
    cc = _cc(settings)

    def boom() -> httpx.Client:
        raise RuntimeError("kaboom")

    make_jobs(cc, conn_factory, boom)["research"]("expq")  # type: ignore[arg-type]
    rows = _runs(settings)
    assert len(rows) == 2 and rows[1]["backend"] == "local"

    # the next due tick (latest scheduled run is now the local one) queues an agent run again
    def no_client() -> httpx.Client:
        raise AssertionError("must queue, not run locally")

    make_jobs(cc, conn_factory, no_client)["research"]("expq")  # type: ignore[arg-type]
    rows = _runs(settings)
    assert rows[-1]["backend"] == "claude-code" and rows[-1]["status"] == "queued"


# --- T28: local supplement run (dated sources) before an agent run is queued ---------------


class _SupSearch:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        time_range: str | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> list[object]:
        self.queries.append(query)
        return []


class _NoFetch:
    def fetch(self, url: str, snippet: str | None = None) -> object:
        raise AssertionError("nothing to fetch")


def _sup_deps(search: dict[str, _SupSearch], seen: list[Settings]) -> object:
    from poe2gp.research.pipeline import Deps

    def factory(s: Settings, backend: str) -> Deps:
        assert backend == "local"
        seen.append(s)
        return Deps(search=search, fetcher=_NoFetch(), llm=object(), expand_queries=False)  # type: ignore[arg-type]

    return factory


def _add_league(settings: Settings, slug: str) -> None:
    conn = db.connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES (?, ?, 'current')", (slug, slug)
        )
    finally:
        conn.close()


def _runs_full(settings: Settings) -> list[sqlite3.Row]:
    conn = db.connect(settings.db_path)
    try:
        return conn.execute(
            "SELECT backend, trigger, status, error, finished_at, stats_json "
            "FROM research_runs ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("reddit", [False, True])
def test_agent_backend_runs_dated_source_supplement_then_queues(
    settings: Settings, conn_factory: object, reddit: bool
) -> None:
    import json

    _add_league(settings, "supl")
    extra = {"reddit_client_id": "i", "reddit_client_secret": "s"} if reddit else {}
    cc = _cc(settings, research_supplement_fetches=7, **extra)
    search = {k: _SupSearch() for k in ("searxng-general", "searxng-videos", "youtube", "reddit")}
    seen: list[Settings] = []
    make_jobs(cc, conn_factory, lambda: httpx.Client(), _sup_deps(search, seen))["research"](  # type: ignore[arg-type]
        "supl"
    )
    rows = _runs_full(settings)
    assert [(r["backend"], r["trigger"], r["status"]) for r in rows] == [
        ("local", "schedule", "done"),
        ("claude-code", "schedule", "queued"),
    ]
    assert rows[0]["finished_at"] is not None
    expected = ["reddit", "youtube"] if reddit else ["youtube"]
    assert json.loads(rows[0]["stats_json"])["sources_only"] == expected
    assert seen[0].research_max_fetches == 7
    assert search["youtube"].queries
    assert bool(search["reddit"].queries) is reddit
    assert not search["searxng-general"].queries and not search["searxng-videos"].queries


def test_supplement_disabled_with_zero_fetches(settings: Settings, conn_factory: object) -> None:
    _add_league(settings, "nosup")

    def factory(s: Settings, backend: str) -> object:
        raise AssertionError("no supplement expected")

    make_jobs(_cc(settings), conn_factory, None, factory)["research"]("nosup")  # type: ignore[arg-type]
    assert [(r["backend"], r["status"]) for r in _runs(settings)] == [("claude-code", "queued")]


def test_supplement_failure_still_queues_run(settings: Settings, conn_factory: object) -> None:
    _add_league(settings, "supfail")

    def factory(s: Settings, backend: str) -> object:
        raise RuntimeError("kaboom")

    cc = _cc(settings, research_supplement_fetches=5)
    make_jobs(cc, conn_factory, lambda: httpx.Client(), factory)["research"]("supfail")  # type: ignore[arg-type]
    rows = _runs_full(settings)
    assert [(r["backend"], r["status"]) for r in rows] == [
        ("local", "failed"),
        ("claude-code", "queued"),
    ]
    assert "kaboom" in rows[0]["error"] and rows[0]["finished_at"] is not None


def test_supplement_skipped_when_another_run_is_running(
    settings: Settings, conn_factory: object
) -> None:
    _add_league(settings, "busy1")
    _add_league(settings, "supbusy")
    conn = db.connect(settings.db_path)
    try:
        lid = conn.execute("SELECT id FROM leagues WHERE slug = 'busy1'").fetchone()["id"]
        conn.execute(
            "INSERT INTO research_runs (league_id, mode, backend, trigger, status, started_at) "
            "VALUES (?, 'normal', 'local', 'manual', 'running', "
            "strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))",
            (lid,),
        )
    finally:
        conn.close()

    def factory(s: Settings, backend: str) -> object:
        raise AssertionError("supplement must be skipped")

    cc = _cc(settings, research_supplement_fetches=5)
    make_jobs(cc, conn_factory, None, factory)["research"]("supbusy")  # type: ignore[arg-type]
    assert [(r["backend"], r["status"]) for r in _runs(settings)] == [
        ("local", "running"),
        ("claude-code", "queued"),
    ]


def test_supplement_run_does_not_hide_expired_agent_run(
    settings: Settings, conn_factory: object
) -> None:
    """Expired agent run, then a (later) supplement run: the T26b fallback must still trigger."""
    _league_with_queued_run(settings, "supexp", "schedule", 1)
    conn = db.connect(settings.db_path)
    try:
        conn.execute(
            "UPDATE research_runs SET status = 'failed', error = 'queued run expired (no worker)'"
        )
        lid = conn.execute("SELECT id FROM leagues WHERE slug = 'supexp'").fetchone()["id"]
        conn.execute(
            "INSERT INTO research_runs (league_id, mode, backend, trigger, status, finished_at, "
            "stats_json) VALUES (?, 'normal', 'local', 'schedule', 'done', "
            "strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), '{\"sources_only\": [\"youtube\"]}')",
            (lid,),
        )
    finally:
        conn.close()

    def boom() -> httpx.Client:
        raise RuntimeError("kaboom")

    make_jobs(_cc(settings), conn_factory, boom)["research"]("supexp")  # type: ignore[arg-type]
    rows = _runs(settings)
    assert len(rows) == 3 and rows[2]["backend"] == "local"  # fell back to a full local run
