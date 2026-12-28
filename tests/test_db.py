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
    "method_items",
    "crafts",
    "craft_steps",
    "trade_price_cache",
}


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row["name"] for row in rows}


def test_migrate_fresh(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        assert migrate(conn) == [
            1,
            2,
            3,
            4,
            5,
            6,
            7,
            8,
            9,
            10,
            11,
            12,
            13,
            14,
            15,
            16,
            17,
            18,
            19,
            20,
            21,
            22,
            23,
            24,
            25,
            26,
        ]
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


def _migrate_up_to(conn: sqlite3.Connection, last: int) -> None:
    """Apply only migrations <= `last` (a DB as it was before a later migration shipped)."""
    from poe2gp import db

    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY, "
        "name TEXT NOT NULL, applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    for path in sorted((Path(db.__file__).parent / "migrations").glob("[0-9][0-9][0-9]_*.sql")):
        version = int(path.name[:3])
        if version > last:
            continue
        sql = path.read_text(encoding="utf-8")
        rebuild = db._REBUILD_MARKER in sql
        if rebuild:
            conn.execute("PRAGMA foreign_keys=OFF")
        db._apply(conn, version, path, sql, rebuild, [])
        if rebuild:
            conn.execute("PRAGMA foreign_keys=ON")


def test_migration_008_keeps_data_and_adds_gear_schema(tmp_path: Path) -> None:
    # regression guard: the sources rebuild must not cascade-delete claims / build items
    conn = connect(tmp_path / "test.db")
    try:
        _migrate_up_to(conn, 7)
        conn.execute(
            "INSERT INTO leagues (id, slug, name, status) VALUES (1, 'fr', 'FR', 'legacy')"
        )
        conn.execute("INSERT INTO users (id, username, pw_hash) VALUES (1, 'u', 'x')")
        conn.execute("INSERT INTO sources (id, url, kind) VALUES (1, 'https://x/1', 'reddit')")
        conn.execute("INSERT INTO builds (id, league_id, slug, name) VALUES (1, 1, 'b', 'B')")
        conn.execute(
            "INSERT INTO build_items (id, build_id, item_name) VALUES (1, 1, 'Headhunter')"
        )
        conn.execute(
            "INSERT INTO characters (id, user_id, league_id, name, build_id) "
            "VALUES (1, 1, 1, 'C', 1)"
        )
        conn.execute(
            "INSERT INTO character_gear (character_id, build_item_id, have) VALUES (1, 1, 1)"
        )
        conn.execute(
            "INSERT INTO claims (source_id, league_id, entity_type, entity_id, quote)"
            " VALUES (1, 1, 'build', 1, 'q')"
        )
        assert migrate(conn) == [
            8,
            9,
            10,
            11,
            12,
            13,
            14,
            15,
            16,
            17,
            18,
            19,
            20,
            21,
            22,
            23,
            24,
            25,
            26,
        ]
        assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM build_items").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM character_gear").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        item = conn.execute("SELECT * FROM build_items").fetchone()
        assert (item["source"], item["seen_in"], item["mods_json"]) == ("research", 0, None)
        build = conn.execute("SELECT pob_count, gear_checked_at FROM builds").fetchone()
        assert (build["pob_count"], build["gear_checked_at"]) == (0, None)
        # new source kind, still-working cascade from the rebuilt table
        conn.execute("INSERT INTO sources (id, url, kind) VALUES (2, 'https://pobb.in/a', 'pob')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO sources (url, kind) VALUES ('https://x/9', 'nope')")
        conn.execute("DELETE FROM sources WHERE id = 1")
        assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM build_items").fetchone()[0] == 1
    finally:
        conn.close()


def test_migration_009_keeps_method_items_and_adds_waystone_tier(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        _migrate_up_to(conn, 8)
        conn.execute(
            "INSERT INTO leagues (id, slug, name, status) VALUES (1, 'fr', 'FR', 'legacy')"
        )
        conn.execute("INSERT INTO farm_methods (id, league_id, slug, name) VALUES (1, 1, 'm', 'M')")
        conn.execute(
            "INSERT INTO method_items (id, method_id, kind, name, priority, source) "
            "VALUES (1, 1, 'map', 'T16', 'core', 'research'), "
            "(2, 1, 'tablet', 'Breach Tablet', 'optional', 'user')"
        )
        assert migrate(conn) == [
            9,
            10,
            11,
            12,
            13,
            14,
            15,
            16,
            17,
            18,
            19,
            20,
            21,
            22,
            23,
            24,
            25,
            26,
        ]
        assert conn.execute("SELECT COUNT(*) FROM method_items").fetchone()[0] == 2
        rows = conn.execute(
            "SELECT id, method_id, kind, name, priority, source FROM method_items ORDER BY id"
        ).fetchall()
        assert [(r["id"], r["kind"], r["name"], r["priority"], r["source"]) for r in rows] == [
            (1, "map", "T16", "core", "research"),
            (2, "tablet", "Breach Tablet", "optional", "user"),
        ]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        idx = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_method_items_method'"
        ).fetchone()
        assert idx is not None
        # the new kind is accepted, an unknown one still rejected, cascade still works
        conn.execute(
            "INSERT INTO method_items (method_id, kind, name) "
            "VALUES (1, 'waystone_tier', 'Tier 16')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO method_items (method_id, kind, name) VALUES (1, 'bogus', 'X')"
            )
        conn.execute("DELETE FROM farm_methods WHERE id = 1")
        assert conn.execute("SELECT COUNT(*) FROM method_items").fetchone()[0] == 0
    finally:
        conn.close()


def test_migration_010_adds_ref_pob_column_to_populated_db(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        _migrate_up_to(conn, 9)
        conn.execute(
            "INSERT INTO leagues (id, slug, name, status) VALUES (1, 'fr', 'FR', 'legacy')"
        )
        conn.execute("INSERT INTO builds (id, league_id, slug, name) VALUES (1, 1, 'b', 'B')")
        assert migrate(conn) == [10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26]
        row = conn.execute("SELECT name, ref_pob_json FROM builds").fetchone()
        assert (row["name"], row["ref_pob_json"]) == ("B", None)
        conn.execute("UPDATE builds SET ref_pob_json = '{}' WHERE id = 1")
    finally:
        conn.close()


def test_migration_011_adds_facts_json_default_to_populated_db(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        _migrate_up_to(conn, 10)
        conn.execute(
            "INSERT INTO leagues (id, slug, name, status) VALUES (1, 'fr', 'FR', 'legacy')"
        )
        conn.execute("INSERT INTO farm_methods (id, league_id, slug, name) VALUES (1, 1, 'm', 'M')")
        assert migrate(conn) == [11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26]
        row = conn.execute("SELECT name, facts_json FROM farm_methods").fetchone()
        assert (row["name"], row["facts_json"]) == ("M", "[]")
    finally:
        conn.close()


def test_method_items_constraints(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        migrate(conn)
        conn.execute(
            "INSERT INTO leagues (id, slug, name, status) VALUES (1, 'fr', 'FR', 'legacy')"
        )
        conn.execute("INSERT INTO farm_methods (id, league_id, slug, name) VALUES (1, 1, 'm', 'M')")
        conn.execute("INSERT INTO method_items (method_id, kind, name) VALUES (1, 'tablet', 'T')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO method_items (method_id, kind, name) VALUES (1, 'tablet', 'T')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO method_items (method_id, kind, name) VALUES (1, 'bogus', 'X')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO method_items (method_id, kind, name, priority) "
                "VALUES (1, 'map', 'X', 'upgrade')"
            )
        conn.execute("DELETE FROM farm_methods WHERE id = 1")
        assert conn.execute("SELECT COUNT(*) FROM method_items").fetchone()[0] == 0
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


def test_migration_025_rebuild_keeps_suggestions(tmp_path: Path) -> None:
    # spec goal-route-advisor A8: every suggestion, patch link, step, run and both indexes survive
    conn = connect(tmp_path / "t.db")
    try:
        _migrate_up_to(conn, 24)
        conn.execute("INSERT INTO leagues (slug, name, status) VALUES ('l', 'L', 'current')")
        conn.execute("INSERT INTO users (id, username, pw_hash) VALUES (1, 'u', 'x')")
        conn.execute(
            "INSERT INTO planner_plans (id, league_id, user_id, title, created_at, updated_at) "
            "VALUES (1, 1, 1, 'P', 't', 't')"
        )
        conn.execute(
            "INSERT INTO planner_snapshots (id, plan_id, role, source, pob_code, "
            "created_by, created_at) VALUES (1, 1, 'current', 'code', 'c', 1, 't')"
        )
        conn.execute(
            "INSERT INTO planner_steps (id, plan_id, position, title, kind, "
            "custom_mods, cost_div, status, updated_at) "
            "VALUES (7, 1, 1, 'S', 'gear', '+1 m', 2.5, 'next', 't')"
        )
        conn.execute(
            "INSERT INTO planner_finder_runs (id, plan_id, snapshot_id, trigger, created_at) "
            "VALUES (3, 1, 1, 'manual', 't')"
        )
        conn.execute(
            "INSERT INTO planner_suggestions "
            "(id, run_id, plan_id, lever, slot, title, detail, variant_json, stats_json, "
            "delta_json, value_u, cost_div, net_cost_div, cost_kind, cost_note, "
            "temporary_step_id, patch_warning, patch_json, gaps_json, trade_url) "
            "VALUES (5, 3, 1, 'rolls', 'Weapon 2', 'T', 'd', '{\"v\":1}', '{\"s\":2}', "
            "'{\"d\":3}', 4.5, 1.5, 3.0, 'instant', 'note', 7, 'warn', '{\"p\":1}', "
            "'[\"g\"]', 'https://x/1')"
        )
        conn.commit()
        before = dict(conn.execute("SELECT * FROM planner_suggestions").fetchone())
        assert migrate(conn) == [25, 26]
        after = dict(conn.execute("SELECT * FROM planner_suggestions").fetchone())
        assert after == before
        # step/run/plan rows still exist, with their links and the new columns
        assert conn.execute("SELECT * FROM planner_steps WHERE id = 7").fetchone() is not None
        assert conn.execute("SELECT * FROM planner_finder_runs WHERE id = 3").fetchone() is not None
        run = conn.execute("SELECT route_json FROM planner_finder_runs").fetchone()
        assert run["route_json"] is None
        step = conn.execute("SELECT edits_json, keep_runes FROM planner_steps").fetchone()
        assert step["edits_json"] is None
        assert step["keep_runes"] == 0  # old steps keep today's numbers (runes are not carried)
        indexes = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {"planner_suggestions_run_idx", "planner_suggestions_plan_idx"} <= indexes
        # the widened CHECK accepts the new levers and still refuses everything else
        conn.execute(
            "INSERT INTO planner_suggestions (run_id, plan_id, lever, title, value_u) "
            "VALUES (3, 1, 'goal', 'G', 1.0)"
        )
        conn.execute(
            "INSERT INTO planner_suggestions (run_id, plan_id, lever, title, value_u) "
            "VALUES (3, 1, 'combo', 'C', 2.0)"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO planner_suggestions (run_id, plan_id, lever, title, value_u) "
                "VALUES (3, 1, 'nonsense', 'N', 3.0)"
            )
        # the FKs still work: deleting the step nulls the link, deleting the run cascades
        conn.execute("DELETE FROM planner_steps WHERE id = 7")
        assert (
            conn.execute(
                "SELECT temporary_step_id FROM planner_suggestions WHERE id = 5"
            ).fetchone()[0]
            is None
        )
        conn.execute("DELETE FROM planner_finder_runs WHERE id = 3")
        assert conn.execute("SELECT COUNT(*) FROM planner_suggestions").fetchone()[0] == 0
    finally:
        conn.close()


def test_migration_019_adds_method_item_details(tmp_path: Path) -> None:
    conn = connect(tmp_path / "t.db")
    try:
        _migrate_up_to(conn, 18)
        conn.execute("INSERT INTO leagues (slug, name, status) VALUES ('l', 'L', 'current')")
        conn.execute("INSERT INTO farm_methods (id, league_id, slug, name) VALUES (1, 1, 'm', 'M')")
        conn.execute("INSERT INTO method_items (method_id, kind, name) VALUES (1, 'tablet', 'T')")
        conn.commit()
        assert migrate(conn) == [19, 20, 21, 22, 23, 24, 25, 26]
        row = conn.execute("SELECT count, mods_json FROM method_items").fetchone()
        assert (row["count"], row["mods_json"]) == (None, None)
    finally:
        conn.close()


def test_migration_026_points_stored_links_at_the_trade_site(tmp_path: Path) -> None:
    conn = connect(tmp_path / "test.db")
    try:
        _migrate_up_to(conn, 25)
        bad = "https://www.pathofexile.com/api/trade2/search/poe2/L/abc"
        good = "https://www.pathofexile.com/trade2/search/poe2/L/abc"
        conn.execute("INSERT INTO leagues (id, slug, name, status) VALUES (1, 'l', 'L', 'current')")
        conn.executemany(
            "INSERT INTO trade_price_cache (query_hash, league_id, amount, currency,"
            " listings_total, trade_url, fetched_at) VALUES (?, 1, 1, 'chaos', 1, ?, 'x')",
            [("bad", bad), ("good", good)],
        )
        assert migrate(conn) == [26]
        urls = [r[0] for r in conn.execute("SELECT trade_url FROM trade_price_cache")]
        assert urls == [good, good]
    finally:
        conn.close()
