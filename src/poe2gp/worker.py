"""External research worker: claims queued agent runs from the site and executes them locally.

The worker machine has the Claude Code / Hermes CLI; the site only stores results. Flow per
run: claim -> plan queries -> one agent session per topic cluster -> POST the extracted items
to /ingest (the server stores them with unverified quotes) and progress to /events -> /finish.
The bearer token is never logged.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
from pydantic import ValidationError

from poe2gp.config import Settings
from poe2gp.research import plan as plan_mod
from poe2gp.research.errors import BackendUnavailable, LlmError
from poe2gp.research.llm import ClaudeCodeRunner, HermesRunner
from poe2gp.research.pipeline import _AGENT_PROMPT, _clusters
from poe2gp.research.schemas import ExtractionList, inline_json_schema
from poe2gp.research.usage_guard import UsageLimitError
from poe2gp.research.usage_guard import check as usage_check

logger = logging.getLogger(__name__)

UsageGuard = Callable[[Settings], bool]


def _real_usage_guard(settings: Settings) -> bool:
    """True when Claude usage is under both thresholds (else logs and refuses).

    Only the Claude usage file is checked; Hermes runs are unaffected.
    """
    try:
        usage_check(settings.claude_usage_file)
    except UsageLimitError as exc:
        logger.info("usage guard refused a claude-code claim: %s", exc)
        return False
    return True


IDLE_SLEEP_S = 60.0
RETRIES = 3
RETRY_SLEEP_S = 5.0
INGEST_BATCH = 20
REQUEST_TIMEOUT_S = 60.0


class WorkerError(Exception):
    """Unrecoverable worker problem (bad token, site not offering the worker API)."""


class Runner(Protocol):
    def run_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]: ...


RunnerFactory = Callable[[Settings, str], Runner]


def make_runner(settings: Settings, backend: str) -> Runner:
    if backend == "claude-code":
        return ClaudeCodeRunner(
            settings.claude_bin, settings.claude_model, settings.claude_usage_file
        )
    if backend == "hermes":
        return HermesRunner(settings.hermes_bin)
    raise WorkerError(f"unsupported backend {backend!r}")


@dataclass
class _Api:
    """Thin retrying JSON client for the site's worker API."""

    site_url: str
    token: str = field(repr=False)
    client: httpx.Client
    sleep: Callable[[float], None]

    def post(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.site_url.rstrip('/')}/api/worker/{path}"
        headers = {"Authorization": f"Bearer {self.token}"}
        last: Exception | None = None
        for attempt in range(RETRIES):
            try:
                response = self.client.post(
                    url, json=payload or {}, headers=headers, timeout=REQUEST_TIMEOUT_S
                )
            except httpx.HTTPError as exc:
                last = exc
                logger.warning(
                    "worker API %s failed (%s), attempt %d", path, type(exc).__name__, attempt + 1
                )
            else:
                if response.status_code in (401, 404):
                    raise WorkerError(
                        f"site rejected the worker ({response.status_code}): "
                        "check POE2GP_WORKER_TOKEN and --site"
                    )
                if response.status_code < 400:
                    try:
                        data = response.json()
                    except ValueError:
                        last = WorkerError(f"{path}: invalid JSON response")
                        logger.warning("worker API %s returned invalid JSON", path)
                    else:
                        return data if isinstance(data, dict) else {}
                if response.status_code in (409, 413, 422):
                    raise WorkerError(f"{path}: HTTP {response.status_code}: {response.text[:200]}")
                last = WorkerError(f"{path}: HTTP {response.status_code}")
                logger.warning("worker API %s -> HTTP %d", path, response.status_code)
            if attempt + 1 < RETRIES:
                self.sleep(RETRY_SLEEP_S)
        raise WorkerError(f"{path}: giving up after {RETRIES} attempts ({last})")


def _event(stage: str, message: str, level: str = "info") -> dict[str, str]:
    return {"stage": stage[:40], "level": level, "message": message[:1000]}


def _plan_clusters(run: dict[str, Any], settings: Settings) -> list[list[str]]:
    league = run.get("league") or {}
    queries = plan_mod.plan_queries(
        league,
        run.get("snapshot") or {},
        settings.research_max_queries,
        mode=str(run.get("mode") or "normal"),
        chinese=settings.research_chinese,
    )
    return _clusters(queries, settings.research_max_claude_sessions)


def _execute(
    api: _Api, run: dict[str, Any], settings: Settings, runner: Runner
) -> tuple[str, str | None, dict[str, Any]]:
    """Run all sessions of one claimed run; returns (status, error, stats)."""
    run_id = int(run["id"])
    league = run.get("league") or {}
    patch = f" (patch {league['patch']})" if league.get("patch") else ""
    clusters = _plan_clusters(run, settings)
    schema = inline_json_schema(ExtractionList)
    stats: dict[str, Any] = {"queries": sum(len(c) for c in clusters), "claude_sessions": 0}
    pending: list[dict[str, str]] = [_event("plan", f"{len(clusters)} sessions planned (worker)")]

    def flush() -> bool:
        """Send queued events; True when the site asked us to cancel."""
        nonlocal pending
        batch, pending = pending[:200], pending[200:]
        reply = api.post(f"runs/{run_id}/events", {"events": batch})
        return bool(reply.get("cancel"))

    def finish_stats() -> dict[str, Any]:
        stats["cost_usd"] = float(getattr(runner, "total_cost_usd", 0.0) or 0.0)
        return stats

    if flush():
        return "cancelled", None, finish_stats()
    for i, topics in enumerate(clusters, 1):
        prompt = _AGENT_PROMPT.format(
            league=league.get("name", ""),
            patch=patch,
            topics="\n".join(f"- {t}" for t in topics),
        )
        stats["claude_sessions"] += 1
        try:
            raw = runner.run_json(prompt, schema)
        except BackendUnavailable as exc:
            pending.append(_event("run", f"backend unavailable: {exc}", "error"))
            flush()
            return "failed", f"backend unavailable: {exc}", finish_stats()
        except LlmError as exc:
            pending.append(_event("search", f"session {i}/{len(clusters)} failed: {exc}", "error"))
            if flush():
                return "cancelled", None, finish_stats()
            continue
        try:
            listing = ExtractionList.model_validate(raw)
        except ValidationError as exc:
            pending.append(
                _event(
                    "search",
                    f"session {i}/{len(clusters)} invalid JSON: {exc.error_count()} errors",
                    "error",
                )
            )
            if flush():
                return "cancelled", None, finish_stats()
            continue
        pending.append(
            _event("search", f"session {i}/{len(clusters)}: {len(listing.items)} source pages")
        )
        for start in range(0, len(listing.items), INGEST_BATCH):
            chunk = listing.items[start : start + INGEST_BATCH]
            batch_id = uuid.uuid4().hex
            try:
                counts = api.post(
                    f"runs/{run_id}/ingest",
                    {
                        "batch_id": batch_id,
                        "items": [it.model_dump(mode="json") for it in chunk],
                    },
                )
            except WorkerError as exc:
                if "HTTP 409" in str(exc):
                    raise
                pending.append(_event("merge", f"ingest failed: {exc}", "error"))
                continue
            pending.append(_event("merge", f"ingested {counts.get('items', 0)} items"))
        if flush():
            return "cancelled", None, finish_stats()
    return "done", None, finish_stats()


def _handle_run(api: _Api, run: dict[str, Any], settings: Settings, factory: RunnerFactory) -> str:
    run_id = int(run["id"])
    logger.info(
        "running claimed run %d (%s, %s)", run_id, run.get("league_slug"), run.get("backend")
    )
    try:
        runner = factory(settings, str(run.get("backend")))
        status, error, stats = _execute(api, run, settings, runner)
    except WorkerError as exc:
        logger.error("run %d aborted: %s", run_id, exc)
        status, error, stats = "failed", str(exc)[:900], {}
    except Exception as exc:  # noqa: BLE001 - always report an outcome so the site frees the run
        logger.exception("run %d crashed", run_id)
        status, error, stats = "failed", f"{type(exc).__name__}: {exc}"[:900], {}
    try:
        api.post(f"runs/{run_id}/finish", {"status": status, "error": error, "stats": stats})
    except WorkerError as exc:
        logger.error("could not finish run %d: %s", run_id, exc)
    return status


def run_worker(
    site_url: str,
    token: str,
    settings: Settings,
    *,
    once: bool = False,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
    runner_factory: RunnerFactory = make_runner,
    usage_guard: UsageGuard = _real_usage_guard,
) -> int:
    """Claim and execute runs until interrupted (or one claim attempt with ``once``).

    Returns the number of runs processed. Raises WorkerError on a rejected token.
    """
    guard: UsageGuard = usage_guard or _real_usage_guard

    own_client = client is None
    http = client or httpx.Client(timeout=REQUEST_TIMEOUT_S)
    api = _Api(site_url, token, http, sleep)
    processed = 0
    try:
        while True:
            allowed = guard(settings)
            body: dict[str, Any] | None = None if allowed else {"backends": ["hermes"]}
            try:
                run = api.post("claim", body).get("run")
            except WorkerError as exc:
                if "rejected" in str(exc):
                    raise
                logger.warning("claim failed: %s", exc)
                run = None
            if run:
                _handle_run(api, run, settings, runner_factory)
                processed += 1
                if once:
                    return processed
                continue
            if once:
                return processed
            sleep(IDLE_SLEEP_S)
    except KeyboardInterrupt:
        logger.info("worker interrupted")
        return processed
    finally:
        if own_client:
            http.close()
