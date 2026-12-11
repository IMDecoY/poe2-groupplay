"""Worker API + worker loop tests (no network: MockTransport / TestClient only)."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from poe2gp import db, kb, verify
from poe2gp.app import create_app
from poe2gp.config import Settings
from poe2gp.research.pipeline import Deps
from poe2gp.research.types import FetchedDoc
from poe2gp.worker import WorkerError, run_worker

TOKEN = "s3cret-worker-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SLUG = "forbiddenrites"
URL = "https://example.com/guides/burrows"

ITEM: dict[str, Any] = {
    "source_url": URL,
    "source_title": "Burrows guide",
    "published_at": "2026-05-20",
    "relevant": True,
    "methods": [
        {
            "name": "Burrow farming",
            "group_focus": "party",
            "party_evidence_quote": "best in a party of four",
            "evidence_quote": "Burrow farming is the best group strategy",
        }
    ],
}


@pytest.fixture
def wsettings(settings: Settings, tmp_path: Path) -> Settings:
    # hermetic usage file: the real ~/.claude/usage-status.json must never decide a test
    usage = tmp_path / "usage-status.json"
    usage.write_text(
        '{"rate_limits": {"five_hour": {"used_percentage": 10}, '
        '"seven_day": {"used_percentage": 10}}}'
    )
    return dataclasses.replace(
        settings, worker_token=TOKEN, research_max_claude_sessions=1, claude_usage_file=usage
    )


class FakeFetcher:
    """url -> FetchedDoc; unknown URLs are 'blocked'. Never touches the network."""

    def __init__(self) -> None:
        self.pages: dict[str, FetchedDoc] = {}
        self.calls: list[str] = []

    def page(self, url: str, text: str, status: str = "ok") -> None:
        self.pages[url] = FetchedDoc(
            url=url, final_url=url, kind="guide", title="Guide", author=None, published_at=None,
            text=text, status=status, content_hash=f"hash-{len(text)}",
        )  # type: ignore[arg-type]  # fmt: skip

    def fetch(self, url: str, snippet: str | None = None) -> FetchedDoc:
        self.calls.append(url)
        if url in self.pages:
            return self.pages[url]
        return FetchedDoc(
            url=url, final_url=url, kind="guide", title=None, author=None, published_at=None,
            text="", status="blocked", content_hash="", error="robots",
        )  # fmt: skip


def _join_threads(c: TestClient) -> None:
    for t in getattr(c.app.state, "research_threads", []):
        t.join(timeout=20)
        assert not t.is_alive()


@pytest.fixture
def fetcher() -> FakeFetcher:
    return FakeFetcher()


@pytest.fixture
def site(wsettings: Settings, fetcher: FakeFetcher) -> Iterator[TestClient]:
    app = create_app(wsettings)
    app.state.deps_factory = lambda _s, _b: Deps(search={}, fetcher=fetcher)
    with TestClient(app) as c:
        conn = _open(c)
        try:
            conn.execute(
                "INSERT INTO leagues (slug, name, patch, start_at, status) VALUES "
                "(?, 'Forbidden Rites', '0.5.0', '2026-05-01T00:00:00Z', 'current')",
                (SLUG,),
            )
        finally:
            conn.close()
        yield c
        _join_threads(c)


def _open(c: TestClient) -> sqlite3.Connection:
    return db.connect(Path(c.app.state.settings.db_path))


def _queue(c: TestClient, backend: str = "claude-code") -> int:
    conn = _open(c)
    try:
        cur = conn.execute(
            "INSERT INTO research_runs (league_id, backend, trigger, status) "
            "SELECT id, ?, 'schedule', 'queued' FROM leagues WHERE slug = ?",
            (backend, SLUG),
        )
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def _claim(c: TestClient) -> dict[str, Any] | None:
    r = c.post("/api/worker/claim", headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()["run"]  # type: ignore[no-any-return]


def _ingest(
    c: TestClient, run_id: int, items: list[dict[str, Any]], batch_id: str | None = None
) -> httpx.Response:
    body: dict[str, Any] = {"items": items}
    if batch_id is not None:
        body["batch_id"] = batch_id
    return c.post(f"/api/worker/runs/{run_id}/ingest", headers=AUTH, json=body)


def test_token(site: TestClient, settings: Settings) -> None:
    assert site.post("/api/worker/claim").status_code == 401
    assert (
        site.post("/api/worker/claim", headers={"Authorization": "Bearer nope"}).status_code == 401
    )
    assert (
        site.post("/api/worker/claim", headers={"Authorization": f"Basic {TOKEN}"}).status_code
        == 401
    )
    r = site.post("/api/worker/claim", headers={"Authorization": "Bearer nope"})
    assert r.headers["content-type"].startswith("application/json")
    assert TOKEN not in r.text
    assert site.post("/api/worker/claim", headers=AUTH).status_code == 200
    # no token configured: the API does not exist, even with a header
    with TestClient(create_app(settings)) as bare:
        assert bare.post("/api/worker/claim", headers=AUTH).status_code == 404
        assert bare.post("/api/worker/claim").status_code == 404
        assert bare.post("/api/worker/runs/1/events", headers=AUTH, json={}).status_code == 404


def test_claim_once(site: TestClient) -> None:
    assert _claim(site) is None
    _queue(site, "local")  # server-side backend: never handed to a worker
    assert _claim(site) is None
    first = _queue(site, "hermes")
    second = _queue(site, "claude-code")
    run = _claim(site)
    assert run is not None
    assert run["id"] == first
    assert run["league_slug"] == SLUG
    assert run["backend"] == "hermes"
    assert run["mode"] == "normal"
    assert run["league"]["name"] == "Forbidden Rites"
    # one running run at a time
    assert _claim(site) is None
    conn = _open(site)
    try:
        row = conn.execute("SELECT status, claimed_by FROM research_runs WHERE id = ?", (first,))
        got = row.fetchone()
        assert got["status"] == "running" and got["claimed_by"]
        assert (
            conn.execute("SELECT status FROM research_runs WHERE id = ?", (second,)).fetchone()[0]
            == "queued"
        )
    finally:
        conn.close()


def test_ingest_validation(site: TestClient) -> None:
    _queue(site)
    run = _claim(site)
    assert run is not None
    rid = run["id"]
    bad = {**ITEM, "methods": [{"name": "x"}]}  # evidence_quote missing
    assert _ingest(site, rid, [bad]).status_code == 422
    assert (
        site.post(f"/api/worker/runs/{rid}/ingest", headers=AUTH, json={"nope": 1}).status_code
        == 422
    )
    assert (
        site.post(f"/api/worker/runs/{rid}/ingest", headers=AUTH, content=b"{not json").status_code
        == 422
    )
    bad_q = {**ITEM, "quote_verified": "lots"}
    assert _ingest(site, rid, [bad_q]).status_code == 422
    # 413 by Content-Length
    big = json.dumps({"items": [], "pad": "x" * (5 * 1024 * 1024 + 10)}).encode()
    r = site.post(f"/api/worker/runs/{rid}/ingest", headers=AUTH, content=big)
    assert r.status_code == 413

    # 413 by actual size when no Content-Length is sent (chunked)
    def chunks() -> Iterator[bytes]:
        for _ in range(6):
            yield b" " * (1024 * 1024)

    r = site.post(f"/api/worker/runs/{rid}/ingest", headers=AUTH, content=chunks())
    assert r.status_code == 413
    # nothing stored
    conn = _open(site)
    try:
        assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
    finally:
        conn.close()
    # unknown / finished runs
    assert _ingest(site, 9999, [ITEM]).status_code == 404


def test_ingest_merges(site: TestClient) -> None:
    _queue(site)
    run = _claim(site)
    assert run is not None
    rid = run["id"]
    evil = {**ITEM, "source_url": "http://127.0.0.1/admin"}
    r = _ingest(site, rid, [{**ITEM, "quote_verified": 1.0}, evil])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["items"] == 1 and body["claims"] == 1
    assert body["skipped_urls"] == 1
    conn = _open(site)
    try:
        claims = conn.execute("SELECT * FROM claims WHERE run_id = ?", (rid,)).fetchall()
        assert len(claims) == 1
        assert claims[0]["quote_verified"] <= 0.5
        data = json.loads(claims[0]["data_json"])
        assert data["party_evidence_verified"] <= 0.5
        method = conn.execute("SELECT name FROM farm_methods").fetchone()
        assert method["name"] == "Burrow farming"
        src = conn.execute("SELECT status FROM sources WHERE url = ?", (URL,)).fetchone()
        assert src["status"] == "snippet"
        stats = json.loads(
            conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (rid,)).fetchone()[0]
        )
        assert stats["items"] == 1
        assert stats["new_ids"]["method"]
    finally:
        conn.close()
    # a worker claiming 0 or garbage is clamped as well; a lower claim is kept
    r2 = _ingest(
        site,
        rid,
        [
            {
                **ITEM,
                "source_url": URL + "-2",
                "quote_verified": 0.2,
                "methods": [{"name": "Other farm", "evidence_quote": "other farm quote"}],
            }
        ],
    )
    assert r2.status_code == 200
    conn = _open(site)
    try:
        vals = sorted(
            r["quote_verified"] for r in conn.execute("SELECT quote_verified FROM claims")
        )
        assert vals == [0.2, 0.5]
        stats = json.loads(
            conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (rid,)).fetchone()[0]
        )
        assert stats["items"] == 2  # counters accumulate across ingest calls
    finally:
        conn.close()


def test_events_cancel_flag(site: TestClient) -> None:
    _queue(site)
    run = _claim(site)
    assert run is not None
    rid = run["id"]
    url = f"/api/worker/runs/{rid}/events"
    ev = {"stage": "search", "level": "info", "message": "hello"}
    r = site.post(url, headers=AUTH, json={"events": [ev]})
    assert r.status_code == 200 and r.json() == {"cancel": False}
    assert (
        site.post(url, headers=AUTH, json={"events": [{**ev, "message": "x" * 1001}]}).status_code
        == 422
    )
    assert site.post(url, headers=AUTH, json={"events": [ev] * 201}).status_code == 422
    assert (
        site.post(url, headers=AUTH, json={"events": [{**ev, "level": "bogus"}]}).status_code == 422
    )
    conn = _open(site)
    try:
        conn.execute("UPDATE research_runs SET cancel_requested = 1 WHERE id = ?", (rid,))
        n = conn.execute("SELECT COUNT(*) FROM research_run_events WHERE run_id = ?", (rid,))
        assert n.fetchone()[0] == 1
    finally:
        conn.close()
    assert site.post(url, headers=AUTH, json={"events": []}).json() == {"cancel": True}


def test_finish_rescored(site: TestClient) -> None:
    _queue(site)
    run = _claim(site)
    assert run is not None
    rid = run["id"]
    assert _ingest(site, rid, [ITEM]).status_code == 200
    bad = site.post(f"/api/worker/runs/{rid}/finish", headers=AUTH, json={"status": "weird"})
    assert bad.status_code == 422
    r = site.post(
        f"/api/worker/runs/{rid}/finish",
        headers=AUTH,
        json={
            "status": "done",
            "stats": {"claude_sessions": 2, "cost_usd": 0.42, "items": 999, "x": 1},
        },
    )
    assert r.status_code == 200, r.text
    _join_threads(site)
    conn = _open(site)
    try:
        row = conn.execute("SELECT * FROM research_runs WHERE id = ?", (rid,)).fetchone()
        assert row["status"] == "done"
        assert row["finished_at"]
        assert "Burrow farming" in row["report_md"]
        stats = json.loads(row["stats_json"])
        assert stats["claude_sessions"] == 2 and stats["cost_usd"] == 0.42
        assert stats["items"] == 1  # server-side counter, not the worker's claim
        assert "x" not in stats
        method = conn.execute("SELECT evidence_score, confidence FROM farm_methods").fetchone()
        assert method["evidence_score"] > 0
    finally:
        conn.close()
    # finished runs accept nothing more, and the lock is free again
    assert (
        site.post(
            f"/api/worker/runs/{rid}/finish", headers=AUTH, json={"status": "done"}
        ).status_code
        == 409
    )
    assert (
        site.post(f"/api/worker/runs/{rid}/events", headers=AUTH, json={"events": []}).status_code
        == 409
    )
    assert _ingest(site, rid, [ITEM]).status_code == 409


def test_claim_and_finish_snapshot_scores(site: TestClient) -> None:
    from poe2gp.research.summary import run_summary

    conn = _open(site)
    try:
        conn.execute(
            "INSERT INTO farm_methods (league_id, slug, name, confidence) "
            "SELECT id, 'pre', 'Pre Method', 0.1 FROM leagues WHERE slug = ?",
            (SLUG,),
        )
    finally:
        conn.close()
    _queue(site)
    run = _claim(site)
    assert run is not None
    rid = run["id"]
    conn = _open(site)
    try:
        phases = conn.execute(
            "SELECT phase, confidence FROM run_scores WHERE run_id = ?", (rid,)
        ).fetchall()
        assert [(r["phase"], r["confidence"]) for r in phases] == [("before", 0.1)]
    finally:
        conn.close()
    assert _ingest(site, rid, [ITEM]).status_code == 200
    r = site.post(f"/api/worker/runs/{rid}/finish", headers=AUTH, json={"status": "done"})
    assert r.status_code == 200, r.text
    _join_threads(site)
    conn = _open(site)
    try:
        n_after = conn.execute(
            "SELECT COUNT(*) FROM run_scores WHERE run_id = ? AND phase = 'after'", (rid,)
        ).fetchone()[0]
        assert n_after >= 2  # the pre-existing method and the ingested one
        assert run_summary(conn, rid)["movers_basis"] == "confidence_change"
    finally:
        conn.close()


def test_snapshot_failure_never_blocks_claim_or_finish(
    site: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from poe2gp import kb

    def boom(*a: object, **k: object) -> None:
        raise RuntimeError("snapshot boom")

    monkeypatch.setattr(kb, "snapshot_run_scores", boom)
    _queue(site)
    run = _claim(site)
    assert run is not None
    rid = run["id"]
    r = site.post(f"/api/worker/runs/{rid}/finish", headers=AUTH, json={"status": "done"})
    assert r.status_code == 200, r.text
    _join_threads(site)
    conn = _open(site)
    try:
        row = conn.execute("SELECT status FROM research_runs WHERE id = ?", (rid,)).fetchone()
        assert row["status"] == "done"
    finally:
        conn.close()


class FakeRunner:
    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.total_cost_usd = 0.25

    def run_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        self.prompts.append(prompt)
        assert schema["type"] == "object"
        return {"items": [ITEM]}


def _bridge(site: TestClient) -> httpx.Client:
    """An httpx client whose requests are served by the in-process site."""

    def handler(request: httpx.Request) -> httpx.Response:
        r = site.request(
            request.method, request.url.path, content=request.content, headers=dict(request.headers)
        )
        return httpx.Response(
            r.status_code, content=r.content, headers={"content-type": "application/json"}
        )

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://testserver")


def _bridge2(site: TestClient, calls: list[str]) -> httpx.Client:
    """Like _bridge but also records request paths."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        r = site.request(
            request.method, request.url.path, content=request.content, headers=dict(request.headers)
        )
        return httpx.Response(
            r.status_code, content=r.content, headers={"content-type": "application/json"}
        )

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://testserver")


class RecordingRunner:
    def __init__(self) -> None:
        self.total_cost_usd = 0.0

    def run_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        return {"items": [ITEM, {**ITEM, "source_url": URL + "-2"}]}


def test_ingest_batch_id(site: TestClient, wsettings: Settings) -> None:
    """Ingest bodies carry a batch_id, and the same POST retries with the same id.

    The first ingest gets HTTP 500 (forcing a retry through the real ``_Api`` loop);
    the retried request must carry the identical batch_id as the failed attempt.
    """
    _queue(site)
    bodies: list[dict[str, Any]] = []
    fail_ingest = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/ingest"):
            bodies.append(json.loads(request.content))
            fail_ingest["n"] += 1
            if fail_ingest["n"] == 1:
                return httpx.Response(
                    500, content=b"{\"detail\": \"boom\"}",
                    headers={"content-type": "application/json"},
                )  # fmt: skip
        r = site.request(
            request.method, request.url.path, content=request.content, headers=dict(request.headers)
        )
        return httpx.Response(
            r.status_code, content=r.content, headers={"content-type": "application/json"}
        )

    runner = RecordingRunner()
    run_worker(
        "http://testserver",
        TOKEN,
        wsettings,
        once=True,
        client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://testserver"),
        sleep=lambda _s: None,
        runner_factory=lambda _s, _b: runner,
        usage_guard=lambda _s: True,
    )
    assert len(bodies) >= 2, f"expected a retry, got {len(bodies)} ingest calls"
    for body in bodies:
        bid = body["batch_id"]
        assert isinstance(bid, str) and len(bid) == 32 and int(bid, 16) >= 0
    assert bodies[0]["batch_id"] == bodies[1]["batch_id"]  # retry reuses the id
    assert bodies[0]["items"] == bodies[1]["items"]
    # server-side: a repeated batch_id replays the stored counts (idempotent).
    # The worker's run is finished by now (ingest -> 409), so use a fresh running run.
    _join_threads(site)
    rid = _queue(site)
    claimed = _claim(site)
    assert claimed is not None and int(claimed["id"]) == rid
    first = "a" * 32
    assert _ingest(site, rid, [ITEM], batch_id=first).status_code == 200
    n_before = _open(site).execute("SELECT COUNT(*) FROM claims").fetchone()[0]
    assert _ingest(site, rid, [ITEM], batch_id=first).status_code == 200
    assert _open(site).execute("SELECT COUNT(*) FROM claims").fetchone()[0] == n_before
    # a new batch_id with new content is ingested (same content would dedupe anyway)
    other = {**ITEM, "source_url": URL + "-3"}
    assert _ingest(site, rid, [other], batch_id="b" * 32).status_code == 200
    assert _open(site).execute("SELECT COUNT(*) FROM claims").fetchone()[0] == n_before + 1


def _stats(c: TestClient, run_id: int) -> dict[str, Any]:
    row = (
        _open(c).execute("SELECT stats_json FROM research_runs WHERE id = ?", (run_id,)).fetchone()
    )
    return json.loads(row[0])  # type: ignore[no-any-return]


def test_ingest_batch_id_persisted_and_replay_keeps_counts(site: TestClient) -> None:
    rid = _queue(site)
    assert _claim(site) is not None
    bid = "c" * 32
    first = _ingest(site, rid, [ITEM], batch_id=bid)
    assert first.status_code == 200
    stats = _stats(site, rid)
    assert bid in stats["batches"] and stats["batch_counts"][bid] == first.json()
    relevant, items = stats["docs_relevant"], stats["items"]
    assert relevant >= 1 and items >= 1
    again = _ingest(site, rid, [ITEM], batch_id=bid)
    assert again.status_code == 200 and again.json() == first.json()
    after = _stats(site, rid)
    assert (after["docs_relevant"], after["items"]) == (relevant, items)
    assert after["batches"] == [bid]


def test_batch_memory_is_per_run(site: TestClient) -> None:
    r1 = _queue(site)
    assert _claim(site) is not None
    assert _ingest(site, r1, [ITEM], batch_id="d" * 32).status_code == 200
    site.post(f"/api/worker/runs/{r1}/finish", headers=AUTH, json={"status": "done"})
    _join_threads(site)
    r2 = _queue(site)
    assert _claim(site) is not None
    assert (
        _ingest(site, r2, [{**ITEM, "source_url": URL + "-9"}], batch_id="e" * 32).status_code
        == 200
    )
    assert _stats(site, r2)["batches"] == ["e" * 32]


def test_claim_malformed_body_is_422(site: TestClient) -> None:
    _queue(site)
    r = site.post("/api/worker/claim", headers=AUTH, content=b"{nope")
    assert r.status_code == 422
    r = site.post("/api/worker/claim", headers=AUTH, json=["hermes"])
    assert r.status_code == 422
    r = site.post("/api/worker/claim", headers=AUTH, json={"backends": ["bogus"]})
    assert r.status_code == 200 and r.json() == {"run": None}


def test_usage_guard_refused_no_claim(site: TestClient, wsettings: Settings) -> None:
    """Guard refusal: the claim is restricted to hermes; nothing queued for hermes."""
    _queue(site, "claude-code")
    calls: list[str] = []
    claim_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/claim"):
            claim_bodies.append(json.loads(request.content) if request.content else None)
        r = site.request(
            request.method, request.url.path, content=request.content, headers=dict(request.headers)
        )
        return httpx.Response(
            r.status_code, content=r.content, headers={"content-type": "application/json"}
        )

    slept: list[float] = []
    done = run_worker(
        "http://testserver",
        TOKEN,
        wsettings,
        once=True,
        client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://testserver"),
        sleep=slept.append,
        usage_guard=lambda _s: False,
    )
    assert done == 0
    assert calls == ["/api/worker/claim"]  # a hermes-only claim, returning null
    assert claim_bodies == [{"backends": ["hermes"]}]
    assert slept == []


def test_usage_guard_refused_claims_hermes(site: TestClient, wsettings: Settings) -> None:
    """Guard refusal still claims and executes a queued hermes run."""
    rid = _queue(site, "hermes")
    runner = FakeRunner()
    done = run_worker(
        "http://testserver",
        TOKEN,
        wsettings,
        once=True,
        client=_bridge(site),
        sleep=lambda _s: None,
        runner_factory=lambda _s, _b: runner,
        usage_guard=lambda _s: False,
    )
    assert done == 1
    _join_threads(site)
    assert len(runner.prompts) == 1
    row = _open(site).execute("SELECT status FROM research_runs WHERE id = ?", (rid,)).fetchone()
    assert row["status"] == "done"


def test_usage_guard_refused_only_claude_queued(site: TestClient, wsettings: Settings) -> None:
    """Guard refusal with only a claude-code run queued claims nothing."""
    rid = _queue(site, "claude-code")
    runner = FakeRunner()
    done = run_worker(
        "http://testserver",
        TOKEN,
        wsettings,
        once=True,
        client=_bridge(site),
        sleep=lambda _s: None,
        runner_factory=lambda _s, _b: runner,
        usage_guard=lambda _s: False,
    )
    assert done == 0
    assert runner.prompts == []
    row = _open(site).execute("SELECT status FROM research_runs WHERE id = ?", (rid,)).fetchone()
    assert row["status"] == "queued"


def test_worker_once(site: TestClient, wsettings: Settings) -> None:
    rid = _queue(site)
    runner = FakeRunner()
    slept: list[float] = []
    done = run_worker(
        "http://testserver",
        TOKEN,
        wsettings,
        once=True,
        client=_bridge(site),
        sleep=slept.append,
        runner_factory=lambda _s, _b: runner,
    )
    assert done == 1 and slept == []
    _join_threads(site)
    assert len(runner.prompts) == 1 and "Forbidden Rites" in runner.prompts[0]
    conn = _open(site)
    try:
        row = conn.execute(
            "SELECT status, stats_json, report_md FROM research_runs WHERE id = ?", (rid,)
        ).fetchone()
        assert row["status"] == "done"
        assert json.loads(row["stats_json"])["cost_usd"] == 0.25
        assert (
            conn.execute("SELECT COUNT(*) FROM claims WHERE run_id = ?", (rid,)).fetchone()[0] == 1
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM research_run_events WHERE run_id = ?", (rid,)
            ).fetchone()[0]
            >= 2
        )
    finally:
        conn.close()
    # nothing queued: once -> returns immediately without sleeping
    assert (
        run_worker(
            "http://testserver",
            TOKEN,
            wsettings,
            once=True,
            client=_bridge(site),
            sleep=slept.append,
        )
        == 0
    )
    assert slept == []


def test_worker_cancelled_and_bad_token(site: TestClient, wsettings: Settings) -> None:
    rid = _queue(site)
    conn = _open(site)
    try:
        conn.execute("UPDATE research_runs SET cancel_requested = 1 WHERE id = ?", (rid,))
    finally:
        conn.close()
    runner = FakeRunner()
    run_worker(
        "http://testserver", TOKEN, wsettings, once=True, client=_bridge(site),
        sleep=lambda _s: None, runner_factory=lambda _s, _b: runner,
    )  # fmt: skip
    assert runner.prompts == []  # cancel flag seen before any agent session
    conn = _open(site)
    try:
        assert (
            conn.execute("SELECT status FROM research_runs WHERE id = ?", (rid,)).fetchone()[0]
            == "cancelled"
        )
    finally:
        conn.close()
    with pytest.raises(WorkerError):
        run_worker(
            "http://testserver",
            "wrong",
            wsettings,
            once=True,
            client=_bridge(site),
            sleep=lambda _s: None,
        )


def test_cli_worker_requires_token(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    from poe2gp import cli

    assert cli.main(["worker", "--site", "http://x", "--once"], settings=settings) == 2
    assert "POE2GP_WORKER_TOKEN" in capsys.readouterr().err
    with_token = dataclasses.replace(settings, worker_token=TOKEN)
    assert cli.main(["worker", "--once"], settings=with_token) == 2  # no site


def _item(url: str, name: str, quote: str, party: str | None = None) -> dict[str, Any]:
    method: dict[str, Any] = {"name": name, "group_focus": "party", "evidence_quote": quote}
    if party:
        method["party_evidence_quote"] = party
    return {"source_url": url, "relevant": True, "methods": [method]}


def test_finish_triggers_server_verification(site: TestClient, fetcher: FakeFetcher) -> None:
    ok_url, miss_url, blocked_url = (f"https://example.com/{n}" for n in ("ok", "miss", "blocked"))
    quote = "Burrow farming is the best group strategy"
    party = "Best in a party of four, honestly"
    fetcher.page(ok_url, f"Intro. {quote.upper()}!\n\nAnd {party.lower()}.")
    fetcher.page(miss_url, "A page that says nothing relevant about anything at all.")
    _queue(site)
    run = _claim(site)
    assert run is not None
    rid = run["id"]
    items = [
        _item(ok_url, "Burrow farming", quote, party),
        _item(miss_url, "Ghost farming", "Ghost farming prints divines"),
        _item(blocked_url, "Blocked farming", "Blocked farming is a thing"),
    ]
    assert _ingest(site, rid, [{**i, "quote_verified": 1.0} for i in items]).status_code == 200
    conn = _open(site)
    try:
        assert max(r[0] for r in conn.execute("SELECT quote_verified FROM claims")) <= 0.5
    finally:
        conn.close()
    assert fetcher.calls == []  # ingest itself never fetches
    r = site.post(f"/api/worker/runs/{rid}/finish", headers=AUTH, json={"status": "done"})
    assert r.status_code == 200
    _join_threads(site)
    assert sorted(fetcher.calls) == sorted([ok_url, miss_url, blocked_url])
    conn = _open(site)
    try:
        by_url = {
            r["url"]: r
            for r in conn.execute(
                "SELECT s.url, s.status, s.content_hash, c.quote_verified, c.data_json "
                "FROM claims c JOIN sources s ON s.id = c.source_id"
            )
        }
        ok = by_url[ok_url]
        assert ok["quote_verified"] == 1.0
        assert json.loads(ok["data_json"])["party_evidence_verified"] == 1.0
        assert ok["status"] == "ok" and ok["content_hash"]
        assert by_url[miss_url]["quote_verified"] == 0.5
        assert by_url[miss_url]["status"] == "ok"  # fetched, the quote just is not on the page
        assert by_url[blocked_url]["quote_verified"] == 0.5
        assert by_url[blocked_url]["status"] == "snippet"
        events = conn.execute(
            "SELECT level, message FROM research_run_events WHERE run_id = ? AND stage = 'verify'",
            (rid,),
        ).fetchall()
        assert any(e["level"] == "warn" and "blocked" in e["message"] for e in events)
        report = conn.execute("SELECT report_md FROM research_runs WHERE id = ?", (rid,)).fetchone()
        assert "Burrow farming" in report[0]
    finally:
        conn.close()


def test_verification_skips_private_urls(site: TestClient, fetcher: FakeFetcher) -> None:
    rid = _queue(site)
    conn = _open(site)
    try:
        league_id = int(conn.execute("SELECT id FROM leagues").fetchone()[0])
        mid = kb.create_method(conn, league_id, name="Internal farm")
        for url in ("http://127.0.0.1/admin", "http://localhost:8080/x", "http://10.0.0.5/y"):
            sid = kb.upsert_source(conn, url=url, status="snippet")
            kb.add_claim(
                conn, source_id=sid, league_id=league_id, entity_type="method", entity_id=mid,
                quote="Internal farm is great", quote_verified=0.5, run_id=rid,
            )  # fmt: skip
        stats = verify.verify_run(conn, rid, site.app.state.settings, lambda: fetcher)
        assert stats == {"sources": 3, "fetched": 0, "verified": 0}
        assert fetcher.calls == []
        assert conn.execute("SELECT MAX(quote_verified) FROM claims").fetchone()[0] == 0.5
        warns = conn.execute(
            "SELECT COUNT(*) FROM research_run_events WHERE stage = 'verify' AND level = 'warn'"
        ).fetchone()[0]
        assert warns == 3
    finally:
        conn.close()


def test_verification_skips_blocked_sources(site: TestClient, fetcher: FakeFetcher) -> None:
    rid = _queue(site)
    conn = _open(site)
    try:
        league_id = int(conn.execute("SELECT id FROM leagues").fetchone()[0])
        mid = kb.create_method(conn, league_id, name="Blocked farm")
        blocked_sid = kb.upsert_source(conn, url="https://example.com/blocked", status="blocked")
        open_sid = kb.upsert_source(conn, url="https://example.com/open", status="snippet")
        for sid in (blocked_sid, open_sid):
            kb.add_claim(
                conn, source_id=sid, league_id=league_id, entity_type="method", entity_id=mid,
                quote="Blocked farm is great", quote_verified=0.5, run_id=rid,
            )  # fmt: skip
        fetcher.page("https://example.com/open", "Blocked farm is great indeed.")
        stats = verify.verify_run(conn, rid, site.app.state.settings, lambda: fetcher)
        assert fetcher.calls == ["https://example.com/open"]  # blocked source is never fetched
        assert stats["sources"] == 1 and stats["fetched"] == 1
        blocked_qv = conn.execute(
            "SELECT quote_verified FROM claims WHERE source_id = ?", (blocked_sid,)
        ).fetchone()[0]
        assert blocked_qv == 0.5  # its claim is untouched: the source was skipped
    finally:
        conn.close()
