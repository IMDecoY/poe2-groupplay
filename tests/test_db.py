from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from poe2gp.db import connect, migrate, transaction

EXPECTED_TABLES = {
    "schema_version",
    "users",
    "sessions",
    "invites",
    "login_attempts",
    "leagues",
    "builds",
    "build_items",
    "build_skills",
    "farm_methods",
    "method_roles",
    "mechanics_facts",
    "research_runs",
    "research_run_events",
    "sources",
    "claims",
    "entity_aliases",
    "metric_snapshots",
    "settings",
}


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row["name"] for row in rows}


def test_migrate_fresh(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        assert migrate(conn) == [1, 2, 3, 4, 5, 6, 7]
        tables = _tables(conn)
        assert EXPECTED_TABLES <= tables, f"missing: {EXPECTED_TABLES - tables}"
    finally:
        conn.close()


def test_migrate_idempotent(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        migrate(conn)
        assert migrate(conn) == []
    finally:
        conn.close()


def test_migration_007_keeps_sources_and_accepts_cn_kinds(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        migrate(conn)
        conn.execute("INSERT INTO sources (url, kind, title) VALUES ('https://x/1', 'reddit', 'T')")
        before = conn.execute("SELECT * FROM sources").fetchone()
        # simulate a pre-007 DB: drop 007's version row and its old-shaped table
        conn.execute("DELETE FROM schema_version WHERE version = 7")
        conn.execute("DROP TABLE sources")
        conn.execute(
            """CREATE TABLE sources (
                id INTEGER PRIMARY KEY,
                url TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL DEFAULT 'other'
                    CHECK(kind IN ('reddit','youtube','forum','guide','wiki','ninja','other')),
                title TEXT,
                author TEXT,
                published_at TEXT,
                fetched_at TEXT,
                content_hash TEXT,
                status TEXT NOT NULL DEFAULT 'ok'
                    CHECK(status IN ('ok','blocked','error','snippet')),
                text_excerpt TEXT
            )"""
        )
        conn.execute(
            "INSERT INTO sources (id, url, kind, title) VALUES (?, ?, ?, ?)",
            (before["id"], before["url"], before["kind"], before["title"]),
        )
        assert migrate(conn) == [7]
        after = conn.execute("SELECT * FROM sources").fetchone()
        assert dict(after) == dict(before)
        conn.execute("INSERT INTO sources (url, kind) VALUES ('https://b/2', 'bilibili')")
        conn.execute("INSERT INTO sources (url, kind) VALUES ('https://b/3', 'tieba')")
        kinds = {
            r["url"]: r["kind"]
            for r in conn.execute("SELECT url, kind FROM sources WHERE id > 1").fetchall()
        }
        assert kinds == {"https://b/2": "bilibili", "https://b/3": "tieba"}
    finally:
        conn.close()


def test_migration_007_rebuild_keeps_claims(tmp_path: Path) -> None:
    # regression: DROP TABLE sources with foreign keys ON cascade-deleted every claim
    conn = connect(tmp_path / "test.db")
    try:
        migrate(conn)
        conn.execute(
            "INSERT INTO leagues (id, slug, name, status) VALUES (1, 'fr', 'FR', 'legacy')"
        )
        conn.execute("INSERT INTO sources (id, url, kind) VALUES (1, 'https://x/1', 'reddit')")
        conn.execute(
            "INSERT INTO claims (source_id, league_id, entity_type, entity_id, quote)"
            " VALUES (1, 1, 'build', 1, 'q')"
        )
        conn.execute("DELETE FROM schema_version WHERE version = 7")
        assert migrate(conn) == [7]
        assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        # the claims FK still points at the rebuilt table, so cascades keep working
        conn.execute("DELETE FROM sources WHERE id = 1")
        assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
    finally:
        conn.close()


def test_pragmas(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        fk = conn.execute("PRAGMA foreign_keys").fetchone()
        assert fk[0] == 1
        jm = conn.execute("PRAGMA journal_mode").fetchone()
        assert jm[0] == "wal"
    finally:
        conn.close()


def test_fk_cascade(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        migrate(conn)
        conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES ('l1', 'League 1', 'current')"
        )
        conn.execute(
            """INSERT INTO builds (league_id, slug, name, role, status)
               VALUES (1, 'b1', 'Build', 'carry', 'active')"""
        )
        conn.execute("DELETE FROM leagues WHERE id = 1")
        count = conn.execute("SELECT COUNT(*) FROM builds").fetchone()
        assert count[0] == 0
    finally:
        conn.close()


def test_one_running_run(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        migrate(conn)
        conn.execute("INSERT INTO leagues (slug, name, status) VALUES ('l1', 'L', 'current')")
        conn.execute(
            "INSERT INTO research_runs (league_id, backend, status) VALUES (1, 'x', 'queued')"
        )
        conn.execute(
            "INSERT INTO research_runs (league_id, backend, status) VALUES (1, 'y', 'running')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO research_runs (league_id, backend, status) VALUES (1, 'z', 'running')"
            )
    finally:
        conn.close()


def test_transaction_rollback(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        migrate(conn)
        conn.execute("INSERT INTO leagues (slug, name, status) VALUES ('l1', 'L', 'current')")
        with pytest.raises(ValueError, match="boom"):
            with transaction(conn):
                conn.execute(
                    "INSERT INTO leagues (slug, name, status) VALUES ('l2', 'L2', 'current')"
                )
                raise ValueError("boom")
        count = conn.execute("SELECT COUNT(*) FROM leagues").fetchone()
        assert count[0] == 1
    finally:
        conn.close()


def test_connection_usable_across_threads(tmp_path):
    import threading

    conn = connect(tmp_path / "x.db")
    errors: list[BaseException] = []

    def use() -> None:
        try:
            conn.execute("SELECT 1").fetchone()
        except BaseException as exc:  # noqa: BLE001 - surfaced via assertion below
            errors.append(exc)

    t = threading.Thread(target=use)
    t.start()
    t.join()
    assert errors == []


def test_rebuild_migration_tolerates_unrelated_orphans(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        migrate(conn)
        conn.execute("PRAGMA foreign_keys=OFF")
        # an orphan in a table the migration does not rebuild (league 999 does not exist)
        conn.execute("INSERT INTO research_runs (league_id, backend) VALUES (999, 'local')")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("DELETE FROM schema_version WHERE version = 7")
        assert migrate(conn) == [7]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()
