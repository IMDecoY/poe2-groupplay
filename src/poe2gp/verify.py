"""Server-side quote verification for worker-ingested claims.

The worker's own verification is never trusted (ingested claims are stored at
``quote_verified <= 0.5``). After a worker run finishes, the server fetches each touched
source itself and re-checks the claims' quotes against the page text.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from poe2gp import db
from poe2gp.config import Settings
from poe2gp.research import score as score_mod
from poe2gp.research.extract import verify_quote
from poe2gp.research.merge import VERIFIED, Merger
from poe2gp.research.pipeline import is_public_url
from poe2gp.research.report import build_report_md
from poe2gp.research.types import FetchedDoc

logger = logging.getLogger(__name__)

STAGE = "verify"
FetcherFactory = Callable[[], "_Fetcher"]


class _Fetcher(Protocol):
    def fetch(self, url: str, snippet: str | None = None) -> FetchedDoc: ...


def _event(conn: sqlite3.Connection, run_id: int, message: str, level: str = "info") -> None:
    logger.log({"warn": logging.WARNING, "error": logging.ERROR}.get(level, logging.INFO),
               "run %d [%s] %s", run_id, STAGE, message)  # fmt: skip
    conn.execute(
        "INSERT INTO research_run_events (run_id, stage, level, message) VALUES (?, ?, ?, ?)",
        (run_id, STAGE, level, message[:1000]),
    )


def _targets(conn: sqlite3.Connection, run_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT DISTINCT s.id, s.url, s.title FROM sources s
           JOIN claims c ON c.source_id = s.id
           WHERE c.run_id = ? AND s.status != 'blocked'
             AND (s.status = 'snippet' OR c.quote_verified < ?)
           ORDER BY s.id""",
        (run_id, VERIFIED),
    ).fetchall()


def _verify_claims(
    conn: sqlite3.Connection, run_id: int, source_id: int, text: str, mechanics: set[int]
) -> int:
    """Raise `quote_verified` (and party_evidence_verified) of this run's claims; returns n."""
    raised = 0
    rows = conn.execute(
        "SELECT id, entity_type, entity_id, quote, quote_verified, data_json FROM claims "
        "WHERE run_id = ? AND source_id = ?",
        (run_id, source_id),
    ).fetchall()
    for row in rows:
        try:
            data: dict[str, Any] = json.loads(row["data_json"] or "{}")
        except ValueError:
            data = {}
        quote = row["quote"] or data.get("evidence_quote") or ""
        new_qv = float(row["quote_verified"])
        if quote and verify_quote(str(quote), text) >= 1.0:
            new_qv = 1.0
        party = data.get("party_evidence_quote")
        if party and verify_quote(str(party), text) >= 1.0:
            data["party_evidence_verified"] = 1.0
        if new_qv != float(row["quote_verified"]) or data != json.loads(row["data_json"] or "{}"):
            conn.execute(
                "UPDATE claims SET quote_verified = ?, data_json = ? WHERE id = ?",
                (new_qv, json.dumps(data), row["id"]),
            )
            if new_qv >= VERIFIED > float(row["quote_verified"]):
                raised += 1
                if row["entity_type"] == "mechanic":
                    mechanics.add(int(row["entity_id"]))
    return raised


def verify_run(
    conn: sqlite3.Connection,
    run_id: int,
    settings: Settings,
    make_fetcher: FetcherFactory,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, int]:
    """Fetch the run's unverified sources and verify their claims; rescore and re-report."""
    run = conn.execute("SELECT league_id FROM research_runs WHERE id = ?", (run_id,)).fetchone()
    stats = {"sources": 0, "fetched": 0, "verified": 0}
    if run is None:
        return stats
    targets = _targets(conn, run_id)
    stats["sources"] = len(targets)
    if not targets:
        return stats
    fetcher = make_fetcher()
    try:
        mechanics: set[int] = set()
        for src in targets:
            url = str(src["url"])
            if not is_public_url(url):
                _event(conn, run_id, f"skipping non-public URL {url[:100]}", "warn")
                continue
            if stats["fetched"] >= settings.research_max_fetches:
                _event(conn, run_id, f"fetch budget reached ({settings.research_max_fetches})")
                break
            stats["fetched"] += 1
            try:
                doc = fetcher.fetch(url)
            except Exception as exc:  # noqa: BLE001 - any fetcher failure just leaves the claims as is
                _event(conn, run_id, f"{url}: fetch failed: {type(exc).__name__}: {exc}", "warn")
                continue
            if doc.status != "ok" or not doc.text.strip():
                _event(conn, run_id, f"{url}: {doc.status}, quotes left unverified", "warn")
                continue
            text = f"{doc.title or ''}\n{doc.text}"
            with db.transaction(conn):
                conn.execute(
                    "UPDATE sources SET status = 'ok', fetched_at = ?, content_hash = ?, "
                    "text_excerpt = ?, title = COALESCE(title, ?) WHERE id = ?",
                    (
                        score_mod.to_iso(now()),
                        doc.content_hash or None,
                        doc.text[:2000],
                        doc.title,
                        src["id"],
                    ),
                )
                raised = _verify_claims(conn, run_id, int(src["id"]), text, mechanics)
            stats["verified"] += raised
            _event(conn, run_id, f"{url}: {raised} claim(s) verified")
        if stats["verified"] or stats["fetched"]:
            _finalize(conn, run_id, int(run["league_id"]), mechanics, now())
    finally:
        close = getattr(fetcher, "close", None)
        if callable(close):
            close()  # the fetcher owns two httpx clients
    return stats


def _finalize(
    conn: sqlite3.Connection, run_id: int, league_id: int, mechanics: set[int], now: datetime
) -> None:
    merger = Merger(conn, league_id, run_id, None, now=score_mod.to_iso(now))
    for fact_id in sorted(mechanics):
        merger._maybe_verify(fact_id)  # noqa: SLF001 - same promotion rule as the pipeline
    try:
        n = score_mod.rescore_league(conn, league_id, now=now)
        _event(conn, run_id, f"rescored {n} entities")
        conn.execute(
            "UPDATE research_runs SET report_md = ? WHERE id = ?",
            (build_report_md(conn, run_id), run_id),
        )
    except Exception as exc:  # noqa: BLE001 - verification results are kept even if this fails
        logger.exception("rescore/report after verification failed for run %d", run_id)
        _event(conn, run_id, f"rescore/report failed: {type(exc).__name__}: {exc}", "error")


def start_verification(
    app_state: Any, settings: Settings, run_id: int, fetcher_factory: FetcherFactory | None = None
) -> threading.Thread:
    """Run `verify_run` in a daemon thread tracked in ``app_state.research_threads``."""

    def make_fetcher() -> _Fetcher:
        if fetcher_factory is not None:
            return fetcher_factory()
        deps_factory = getattr(app_state, "deps_factory", None)
        if deps_factory is not None:
            return deps_factory(settings, "local").fetcher  # type: ignore[no-any-return]
        from poe2gp.research.deps import make_fetcher

        return make_fetcher(settings)

    def work() -> None:
        conn = db.connect(settings.db_path)
        try:
            stats = verify_run(conn, run_id, settings, make_fetcher)
            logger.info("run %d server-side verification: %s", run_id, stats)
        except Exception:  # noqa: BLE001 - thread boundary: log, never propagate
            logger.exception("verification of run %d crashed", run_id)
        finally:
            conn.close()

    thread = threading.Thread(target=work, name=f"verify-run-{run_id}", daemon=True)
    threads: list[threading.Thread] | None = getattr(app_state, "research_threads", None)
    if threads is None:
        threads = []
        app_state.research_threads = threads
    threads.append(thread)
    thread.start()
    return thread
