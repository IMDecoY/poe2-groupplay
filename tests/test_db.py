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
        assert migrate(conn) == [1, 2, 3, 4, 5, 6]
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
