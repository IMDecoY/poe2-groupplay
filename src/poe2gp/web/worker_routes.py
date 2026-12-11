"""Worker API: an external machine runs the Claude Code / Hermes agent and reports back.

Auth is a shared bearer token (``POE2GP_WORKER_TOKEN``) compared in constant time; when no
token is configured every route answers 404 so the API does not exist. All routes speak JSON
and never use sessions or CSRF. The server never trusts the worker's quote verification:
ingested quotes are stored with ``quote_verified <= 0.5``.
"""

from __future__ import annotations

import hmac
import json
import logging
import math
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from poe2gp import db, kb
from poe2gp.research import plan as plan_mod
from poe2gp.research import rank as rank_mod
from poe2gp.research import score as score_mod
from poe2gp.research.extract import DocResult, ExtractedItem, process_extraction
from poe2gp.research.glossary import load_glossary
from poe2gp.research.pipeline import (
    Deps,
    _merge_items,
    _norm_ts,
    _Run,
    is_public_url,
    sweep_stale_runs,
)
from poe2gp.research.report import build_report_md
from poe2gp.research.schemas import SourcedExtraction
from poe2gp.research.urls import canonical_url, classify_kind
from poe2gp.verify import start_verification
from poe2gp.web.deps import get_conn

logger = logging.getLogger(__name__)

AGENT_BACKENDS = ("claude-code", "hermes")
MAX_INGEST_BYTES = 5 * 1024 * 1024
MAX_SMALL_BYTES = 2 * 1024 * 1024
MAX_EVENTS = 200
MAX_MESSAGE = 1000
MAX_INGEST_ITEMS = 100
MAX_BATCHES = 500  # ingested batch ids remembered per run (idempotent retries)
MAX_QUOTE_VERIFIED = 0.5  # the server never trusts the worker's own verification
FINISH_STATUSES = ("done", "failed", "budget_exhausted", "cancelled")
WORKER_STAT_KEYS = ("queries", "claude_sessions", "llm_calls", "cost_usd")
_MAX_STAT = 1e9


class WorkerRoute(APIRoute):
    """JSON error bodies (instead of the site's HTML error page) for every worker route."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except HTTPException as exc:
                return JSONResponse(
                    {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
                )

        return handler


router = APIRouter(route_class=WorkerRoute)


# --- auth and body helpers -------------------------------------------------------------


def worker_auth(request: Request) -> None:
    """404 when no token is configured, 401 on a missing/wrong bearer token."""
    token = request.app.state.settings.worker_token
    if not token:
        raise HTTPException(status_code=404, detail="Not found")
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    supplied_ok = hmac.compare_digest(supplied.strip().encode(), token.encode())
    if scheme.lower() != "bearer" or not supplied_ok:
        logger.warning("worker API: rejected request with bad credentials")
        raise HTTPException(
            status_code=401, detail="Invalid worker token", headers={"WWW-Authenticate": "Bearer"}
        )


def _json_body(limit: int, *, optional: bool = False) -> Callable[..., Awaitable[Any]]:
    async def dependency(request: Request, _auth: None = Depends(worker_auth)) -> Any:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise HTTPException(status_code=413, detail=f"Body larger than {limit} bytes")
        size = 0
        chunks: list[bytes] = []
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise HTTPException(status_code=413, detail=f"Body larger than {limit} bytes")
            chunks.append(chunk)
        raw = b"".join(chunks)
        if optional and not raw.strip():
            return None
        try:
            return json.loads(raw)
        except (ValueError, RecursionError) as exc:
            # ValueError incl. JSONDecodeError; RecursionError: deeply nested JSON
            raise HTTPException(status_code=422, detail="Body is not valid JSON") from exc

    return dependency


_small_body = _json_body(MAX_SMALL_BYTES)


# the claim body is optional (an empty body claims every agent backend)
_optional_body = _json_body(MAX_SMALL_BYTES, optional=True)


_ingest_body = _json_body(MAX_INGEST_BYTES)


def _validate[M: BaseModel](model: type[M], data: Any) -> M:
    try:
        return model.model_validate(data, context={"strict": True})
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        raise HTTPException(status_code=422, detail=errors[:20]) from exc  # type: ignore[arg-type]


def _snapshot(conn: sqlite3.Connection, run_id: int, league_id: int, phase: str) -> None:
    """Confidence snapshot for the run summary's top movers (own transaction; a failure is
    logged and never blocks or changes a claim / finish)."""
    try:
        with db.transaction(conn):
            kb.snapshot_run_scores(conn, run_id, league_id, phase)
    except Exception:  # noqa: BLE001
        logger.exception("score snapshot (%s) failed for run %d", phase, run_id)


def _claimed_run(conn: sqlite3.Connection, run_id: int) -> sqlite3.Row:
    """A worker-claimed run that is still running (404 unknown, 409 otherwise)."""
    row = conn.execute("SELECT * FROM research_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Run not found")
    if row["claimed_by"] is None or row["status"] != "running":
        raise HTTPException(status_code=409, detail=f"Run is {row['status']}, not a running job")
    return row


# --- claim -----------------------------------------------------------------------------


class _ClaimBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    backends: list[str] | None = None


@router.post("/api/worker/claim")
def claim(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    _auth: None = Depends(worker_auth),
    body: Any = Depends(_optional_body),
) -> dict[str, Any]:
    payload = _validate(_ClaimBody, body) if body is not None else None
    name = request.headers.get("x-worker-name") or (request.client.host if request.client else "")
    claimed_by = f"worker:{name[:60] or 'unknown'}"
    now = kb.now_iso()
    wanted = (
        [b for b in AGENT_BACKENDS if b in set(payload.backends)]  # dedupe, bounded
        if payload and payload.backends
        else list(AGENT_BACKENDS)
    )
    if not wanted:
        return {"run": None}
    placeholders = ", ".join("?" for _ in wanted)
    with db.transaction(conn):
        sweep_stale_runs(conn)
    try:
        with db.transaction(conn):
            rows = conn.execute(
                f"""UPDATE research_runs
                   SET status = 'running', claimed_by = ?, started_at = ?, heartbeat_at = ?
                   WHERE id = (SELECT id FROM research_runs
                               WHERE status = 'queued' AND backend IN ({placeholders})
                               ORDER BY id LIMIT 1)
                     AND status = 'queued'
                   RETURNING id, league_id, mode, backend""",
                (claimed_by, now, now, *wanted),
            ).fetchall()
    except sqlite3.IntegrityError:
        logger.info("worker claim refused: another run is already running")
        return {"run": None}
    if not rows:
        return {"run": None}
    row = rows[0]
    _snapshot(conn, row["id"], row["league_id"], "before")
    league = conn.execute("SELECT * FROM leagues WHERE id = ?", (row["league_id"],)).fetchone()
    logger.info("run %d claimed by %s", row["id"], claimed_by)
    return {
        "run": {
            "id": row["id"],
            "league_slug": league["slug"],
            "mode": row["mode"],
            "backend": row["backend"],
            "league": {k: league[k] for k in ("name", "patch", "status", "start_at", "end_at")},
            "snapshot": plan_mod.kb_snapshot(conn, int(row["league_id"])),
        }
    }


# --- events ----------------------------------------------------------------------------


class _Event(BaseModel):
    model_config = ConfigDict(extra="ignore")
    stage: str = Field(min_length=1, max_length=40)
    level: Literal["info", "warn", "error"] = "info"
    message: str = Field(max_length=MAX_MESSAGE)


class _EventsBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    events: list[_Event] = Field(max_length=MAX_EVENTS)


@router.post("/api/worker/runs/{run_id}/events")
def post_events(
    run_id: int,
    body: Any = Depends(_small_body),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, bool]:
    payload = _validate(_EventsBody, body)
    _claimed_run(conn, run_id)
    with db.transaction(conn):
        conn.executemany(
            "INSERT INTO research_run_events (run_id, stage, level, message) VALUES (?, ?, ?, ?)",
            [(run_id, e.stage, e.level, e.message) for e in payload.events],
        )
        conn.execute(
            "UPDATE research_runs SET heartbeat_at = ? WHERE id = ?", (kb.now_iso(), run_id)
        )
    row = conn.execute(
        "SELECT cancel_requested FROM research_runs WHERE id = ?", (run_id,)
    ).fetchone()
    return {"cancel": bool(row["cancel_requested"])}


# --- ingest ----------------------------------------------------------------------------


class _IngestItem(SourcedExtraction):
    """A worker extraction; its own `quote_verified` claim is only ever clamped, not trusted."""

    quote_verified: float | None = Field(default=None, allow_inf_nan=False)


class _IngestBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    items: list[_IngestItem] = Field(max_length=MAX_INGEST_ITEMS)
    batch_id: str | None = Field(default=None, max_length=64)


class _NoFetcher:
    """The server never fetches for worker ingests (and so cannot verify quotes itself)."""

    def fetch(self, url: str, snippet: str | None = None) -> Any:
        raise RuntimeError("the worker API does not fetch")


class _WorkerRun(_Run):
    """Pipeline run bookkeeping plus ingested-batch memory (idempotent retries)."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self.batch_counts: dict[str, dict[str, Any]] = {}  # per run, never shared
        self.batches: list[str] = []

    def remember_batch(self, batch_id: str, counts: dict[str, Any]) -> None:
        if batch_id in self.batch_counts:
            return
        self.batch_counts[batch_id] = counts
        self.batches.append(batch_id)
        if len(self.batches) > MAX_BATCHES:
            for old in self.batches[: len(self.batches) - MAX_BATCHES]:
                self.batch_counts.pop(old, None)
            self.batches = self.batches[-MAX_BATCHES:]

    def extra_stats(self) -> dict[str, Any]:
        return {"batches": list(self.batches), "batch_counts": dict(self.batch_counts)}


def _load_run(request: Request, conn: sqlite3.Connection, row: sqlite3.Row) -> _WorkerRun:
    """Rebuild the pipeline's run bookkeeping (counters, touched ids) from stats_json."""
    league = conn.execute("SELECT * FROM leagues WHERE id = ?", (row["league_id"],)).fetchone()
    run = _WorkerRun(
        conn,
        int(row["id"]),
        Deps(search={}, fetcher=_NoFetcher()),
        request.app.state.settings,
        league,
        row["mode"],
        row["backend"],
    )
    run.others = rank_mod.other_league_names(conn, run.league_id)
    try:
        stored = json.loads(row["stats_json"] or "{}")
    except ValueError:
        stored = {}
    if not isinstance(stored, dict):
        return run
    for key in run.stats:
        value = stored.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            run.stats[key] = value
    for attr, key in (("new_ids", "new_ids"), ("updated_ids", "updated_ids")):
        data = stored.get(key)
        if isinstance(data, dict):
            getattr(run, attr).update(
                {t: {int(i) for i in ids} for t, ids in data.items() if isinstance(ids, list)}
            )
    if isinstance(stored.get("windows"), dict):
        run.stats["windows"] = stored["windows"]  # per-window backtest stats survive re-saves
    errors = stored.get("error_messages")
    if isinstance(errors, list):
        run.errors = [str(e)[:300] for e in errors]
    batches = stored.get("batches")
    if isinstance(batches, list):
        run.batches = [str(b)[:64] for b in batches][-MAX_BATCHES:]
        counts = stored.get("batch_counts")
        if isinstance(counts, dict):
            run.batch_counts = {
                str(b)[:64]: dict(c)
                for b, c in counts.items()
                if str(b)[:64] in run.batches and isinstance(c, dict)
            }
    return run


def _quote_cap(value: float | None) -> float:
    if value is None:
        return MAX_QUOTE_VERIFIED
    return min(max(value, 0.0), MAX_QUOTE_VERIFIED)


@router.post("/api/worker/runs/{run_id}/ingest")
def ingest(
    request: Request,
    run_id: int,
    body: Any = Depends(_ingest_body),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    payload = _validate(_IngestBody, body)
    row = _claimed_run(conn, run_id)
    run = _load_run(request, conn, row)
    if payload.batch_id and payload.batch_id in run.batch_counts:
        logger.info("run %d ingest batch %s already processed", run_id, payload.batch_id)
        return dict(run.batch_counts[payload.batch_id])
    claims_before = _claim_count(conn, run_id)
    items_before = run.stats["items"]

    by_url: dict[str, list[_IngestItem]] = {}
    skipped = 0
    for item in payload.items:
        url = item.source_url.strip()
        if not is_public_url(url):
            skipped += 1
            run.event("fetch", f"dropping non-public source URL {url[:100]!r}", "warn")
            continue
        by_url.setdefault(canonical_url(url), []).append(item)

    result = DocResult()
    glossary = load_glossary() if run.settings.research_chinese else None
    for url, items in by_url.items():
        extracted: list[ExtractedItem] = []
        relevant = False
        for it in items:
            if not it.relevant:
                continue
            relevant = True
            extracted += process_extraction(
                it,
                norm_text=None,  # unreadable on the server: never verified beyond the cap
                allowed_urls=[url, it.source_url],
                league_name=run.league["name"],
                other_leagues=run.others,
                unverifiable=_quote_cap(it.quote_verified),
                result=result,
                glossary=glossary,
            )
        published = next((_norm_ts(i.published_at) for i in items if i.published_at), None)
        source_id = _source_id(conn, url, items, published, run.now_iso)
        if relevant:
            run.stats["docs_relevant"] += 1
        run.event("extract", f"{url}: {len(extracted)} items (worker, quotes unverified)")
        _merge_items(run, extracted, source_id, published)
        run.save_stats()
    out = {
        "items": int(run.stats["items"] - items_before),
        "claims": _claim_count(conn, run_id) - claims_before,
        "sources": len(by_url),
        "dropped": dict(result.dropped),
        "skipped_urls": skipped,
    }
    if payload.batch_id:
        run.remember_batch(payload.batch_id, out)
    run.save_stats()  # after remember_batch: the batch id is persisted with the stats
    logger.info("run %d ingest: %s", run_id, out)
    return out


def _claim_count(conn: sqlite3.Connection, run_id: int) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM claims WHERE run_id = ?", (run_id,)).fetchone()
    return int(row["n"])


def _source_id(
    conn: sqlite3.Connection,
    url: str,
    items: list[_IngestItem],
    published: str | None,
    now: str,
) -> int:
    """Existing source row (never downgraded), else a new 'snippet' row (unread by the server)."""
    existing = conn.execute("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()
    if existing is not None:
        return int(existing["id"])
    title = next((i.source_title for i in items if i.source_title), None)
    return kb.upsert_source(
        conn,
        url=url,
        kind=classify_kind(url),
        title=title,
        published_at=published,
        fetched_at=now,
        status="snippet",
    )


# --- finish ----------------------------------------------------------------------------


class _FinishBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    status: Literal["done", "failed", "budget_exhausted", "cancelled"]
    error: str | None = Field(default=None, max_length=MAX_MESSAGE)
    stats: dict[str, Any] = Field(default_factory=dict)


@router.post("/api/worker/runs/{run_id}/finish")
def finish(
    request: Request,
    run_id: int,
    body: Any = Depends(_small_body),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    payload = _validate(_FinishBody, body)
    row = _claimed_run(conn, run_id)
    run = _load_run(request, conn, row)
    stats = run.stats_payload()
    for key in WORKER_STAT_KEYS:
        value = payload.stats.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and 0 <= value <= _MAX_STAT
        ):
            stats[key] = value
    try:
        rescored = score_mod.rescore_league(conn, run.league_id, now=datetime.now(UTC))
        run.event("score", f"rescored {rescored} entities")
    except Exception as exc:  # noqa: BLE001 - scoring must not hide the run's real outcome
        logger.exception("scoring failed for run %d", run_id)
        run.event("score", f"scoring failed: {type(exc).__name__}: {exc}", "error")
    _snapshot(conn, run_id, run.league_id, "after")
    with db.transaction(conn):
        updated = conn.execute(
            "UPDATE research_runs SET status = ?, finished_at = ?, error = ?, stats_json = ? "
            "WHERE id = ? AND status = 'running'",
            (payload.status, kb.now_iso(), payload.error, json.dumps(stats), run_id),
        ).rowcount
    if not updated:
        raise HTTPException(status_code=409, detail="Run is no longer running")
    try:
        conn.execute(
            "UPDATE research_runs SET report_md = ? WHERE id = ?",
            (build_report_md(conn, run_id), run_id),
        )
    except Exception as exc:  # noqa: BLE001 - a report bug must not lose the run
        logger.exception("report failed for run %d", run_id)
        run.event("report", f"report failed: {type(exc).__name__}: {exc}", "error")
    logger.info("run %d finished by worker: %s", run_id, payload.status)
    # the worker's verification is never trusted: re-check the quotes against fetched pages
    start_verification(request.app.state, request.app.state.settings, run_id)
    return {"status": payload.status}
