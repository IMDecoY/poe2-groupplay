from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from poe2gp.config import Settings

logger = logging.getLogger(__name__)

_MIGRATION_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")


def connect(path: Path) -> sqlite3.Connection:
    # check_same_thread=False: FastAPI opens the dependency and runs sync endpoints
    # on different threadpool threads; each connection is still used by one
    # request at a time.
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _split_statements(sql: str) -> list[str]:
    statements: list[str] = []
    buf = ""
    for line in sql.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            statements.append(buf.strip())
            buf = ""
    if buf.strip():
        statements.append(buf.strip())
    return statements


_REBUILD_MARKER = "-- poe2gp:rebuild-table"
_REBUILD_CREATE = re.compile(r"CREATE\s+TABLE\s+(\w+)_new\b", re.IGNORECASE)


def migrate(conn: sqlite3.Connection) -> list[int]:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS schema_version (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL DEFAULT (datetime('now'))
        )"""
    )
    migration_dir = Path(__file__).parent / "migrations"
    files = []
    for p in migration_dir.iterdir():
        m = _MIGRATION_RE.match(p.name)
        if m:
            files.append((int(m.group(1)), p))
    files.sort(key=lambda t: t[0])

    newly_applied: list[int] = []
    for version, path in files:
        sql = path.read_text(encoding="utf-8")
        # Table rebuilds (SQLite's 12-step ALTER procedure) must run with foreign keys OFF:
        # DROP TABLE on a parent fires ON DELETE CASCADE even with defer_foreign_keys, and the
        # pragma is a no-op inside a transaction, so it is switched here, before BEGIN.
        rebuild = _REBUILD_MARKER in sql
        if rebuild:
            conn.execute("PRAGMA foreign_keys=OFF")
        try:
            _apply(conn, version, path, sql, rebuild, newly_applied)
        finally:
            if rebuild:
                conn.execute("PRAGMA foreign_keys=ON")
    return newly_applied


def _apply(
    conn: sqlite3.Connection,
    version: int,
    path: Path,
    sql: str,
    rebuild: bool,
    newly_applied: list[int],
) -> None:
    with transaction(conn):
        # Re-read inside the transaction: another process may have applied
        # this migration between our first read and acquiring the write lock.
        already = conn.execute(
            "SELECT 1 FROM schema_version WHERE version = ?", (version,)
        ).fetchone()
        if already:
            return
        for stmt in _split_statements(sql):
            conn.execute(stmt)
        if rebuild:
            # Only violations against a table this migration rebuilt are its fault;
            # pre-existing orphans elsewhere must not block startup.
            rebuilt = {m.group(1).lower() for m in _REBUILD_CREATE.finditer(sql)}
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            ours = [v for v in violations if (v["parent"] or "").lower() in rebuilt]
            if ours:
                raise RuntimeError(f"migration {path.name} left {len(ours)} foreign key violations")
            if len(violations) > len(ours):
                logger.warning(
                    "migration %s: %d pre-existing foreign key violations in other tables",
                    path.name,
                    len(violations) - len(ours),
                )
        conn.execute(
            "INSERT INTO schema_version (version, name) VALUES (?, ?)",
            (version, path.name),
        )
        newly_applied.append(version)
    # after the transaction commits: the migration is durable only then
    logger.info("Applied migration %d: %s", version, path.name)


def init_db(settings: Settings) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    conn = connect(settings.db_path)
    try:
        migrate(conn)
    finally:
        conn.close()


def get_conn(request: object) -> Iterator[sqlite3.Connection]:
    app = getattr(request, "app", None)
    if app is None or app.state.settings is None:
        raise RuntimeError("request.app.state.settings not set")
    conn = connect(app.state.settings.db_path)
    try:
        yield conn
    finally:
        conn.close()
