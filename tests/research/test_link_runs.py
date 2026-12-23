"""Link runs (spec A1-A3, A5): seed URLs are fetched/extracted/merged with no search."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from poe2gp import db
from poe2gp.cli import main
from poe2gp.config import Settings
from poe2gp.research.pipeline import MAX_SEED_URLS, execute_run, start_run

from .helpers import FakeLlm, make_deps, settings
from .test_pipeline import G_URL, R_URL, _handler, _world

SEED = R_URL
SEED2 = G_URL


def _seed_run(conn: sqlite3.Connection, urls: list[str], **kw) -> tuple[int, str]:
    search, fetcher = _world()
    llm = FakeLlm(_handler())
    run_id = start_run(conn, "forbiddenrites", seed_urls=urls, **kw)
    status = execute_run(conn, run_id, make_deps(search, fetcher, llm), settings())
    return run_id, status


def test_seed_run_fetches_only_seeds_no_search(conn: sqlite3.Connection) -> None:
    search, fetcher = _world()
    llm = FakeLlm(_handler())
    run_id = start_run(conn, "forbiddenrites", seed_urls=[SEED, SEED2])
    status = execute_run(conn, run_id, make_deps(search, fetcher, llm), settings())
    assert status == "done"
    assert sorted(fetcher.fetched) == sorted({SEED, SEED2})
    assert all(not s.queries for s in search.values())  # no search calls at all
    row = conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (run_id,)).fetchone()
    stats = json.loads(row[0])
    assert stats["queries"] == 0 and stats["results"] == 0
    assert stats["seed_urls"] == 2
    # the gear/supplement passes never ran: no extra events beyond plan/extract/score/report
    stages = {
        r["stage"]
        for r in conn.execute(
            "SELECT stage FROM research_run_events WHERE run_id = ?", (run_id,)
        ).fetchall()
    }
    assert "search" not in stages and "rank" not in stages


def test_seed_already_in_sources_is_reextracted(conn: sqlite3.Connection) -> None:
    # first pass: a normal run stores SEED with its content hash
    run1, status1 = _seed_run(conn, [SEED])
    assert status1 == "done" and run1 == 1
    # second pass: same seed, same (unchanged) content -> still re-extracted (--reprocess)
    search2, fetcher2 = _world()
    llm2 = FakeLlm(_handler())
    run_id = start_run(conn, "forbiddenrites", seed_urls=[SEED])
    status = execute_run(conn, run_id, make_deps(search2, fetcher2, llm2), settings())
    assert status == "done"
    assert fetcher2.fetched == [SEED]
    assert llm2.count("DocExtraction") == 1
    stats = json.loads(
        conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (run_id,)).fetchone()[0]
    )
    assert stats["unchanged"] == 0  # the unchanged-content skip was bypassed


def test_seed_validation(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="http"):
        start_run(conn, "forbiddenrites", seed_urls=["ftp://example.org/x"])
    many = [f"https://example.org/p{i}" for i in range(MAX_SEED_URLS + 1)]
    with pytest.raises(ValueError, match=str(MAX_SEED_URLS)):
        start_run(conn, "forbiddenrites", seed_urls=many)
    # dedupe by canonical_url, first form kept; stored as a JSON list
    run_id = start_run(conn, "forbiddenrites", seed_urls=[SEED, SEED])
    row = conn.execute(
        "SELECT seed_urls_json FROM research_runs WHERE id = ?", (run_id,)
    ).fetchone()
    assert json.loads(row[0]) == [SEED]
    # finish that run so the next start_run is not blocked by the one-running-run lock
    search, fetcher = _world()
    execute_run(conn, run_id, make_deps(search, fetcher, FakeLlm(_handler())), settings())
    # a normal run stores an empty list and behaves as before
    run2 = start_run(conn, "forbiddenrites")
    row2 = conn.execute("SELECT seed_urls_json FROM research_runs WHERE id = ?", (run2,)).fetchone()
    assert json.loads(row2[0]) == []


def test_seed_stats_and_report_section(conn: sqlite3.Connection) -> None:
    run_id, status = _seed_run(conn, [SEED, SEED2])
    assert status == "done"
    row = conn.execute(
        "SELECT stats_json, report_md FROM research_runs WHERE id = ?", (run_id,)
    ).fetchone()
    stats = json.loads(row[0])
    assert stats["seed_urls"] == 2
    report: str = row[1]
    assert "## Links researched" in report
    assert SEED in report and SEED2 in report


def test_normal_run_unchanged(conn: sqlite3.Connection) -> None:
    search, fetcher = _world()
    llm = FakeLlm(_handler())
    run_id = start_run(conn, "forbiddenrites")
    status = execute_run(conn, run_id, make_deps(search, fetcher, llm), settings())
    assert status == "done"
    assert any(s.queries for s in search.values())  # search still runs
    assert len(fetcher.fetched) > 2  # search candidates, not just one URL
    stats = json.loads(
        conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (run_id,)).fetchone()[0]
    )
    assert "seed_urls" not in stats
    report: str = conn.execute(
        "SELECT report_md FROM research_runs WHERE id = ?", (run_id,)
    ).fetchone()[0]
    assert "## Links researched" not in report


# --- CLI --------------------------------------------------------------------------------


@pytest.fixture
def cfg(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        research_max_queries=8,
        research_max_fetches=10,
        research_max_videos=5,
    )


@pytest.fixture
def cli_conn(cfg: Settings) -> sqlite3.Connection:
    db.init_db(cfg)
    c = db.connect(cfg.db_path)
    c.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, status) VALUES "
        "('forbiddenrites', 'Forbidden Rites', '0.5.0', '2026-05-01T00:00:00Z', 'current')"
    )
    return c


def test_cli_url_flag_stored_on_run(cli_conn: sqlite3.Connection, cfg: Settings) -> None:
    search, fetcher = _world()
    llm = FakeLlm(_handler())
    deps = make_deps(search, fetcher, llm)
    rc = main(
        ["research", "--league", "forbiddenrites", "--url", SEED, "--url", SEED2],
        settings=cfg,
        deps_factory=lambda _cfg, _backend: deps,
    )
    assert rc == 0
    row = cli_conn.execute("SELECT seed_urls_json FROM research_runs WHERE id = 1").fetchone()
    assert json.loads(row[0]) == [SEED, SEED2]
    assert sorted(fetcher.fetched) == sorted({SEED, SEED2})
    # invalid seed URL -> stderr + exit 2
    rc = main(
        ["research", "--league", "forbiddenrites", "--url", "note://x"],
        settings=cfg,
        deps_factory=lambda _cfg, _backend: deps,
    )
    assert rc == 2
