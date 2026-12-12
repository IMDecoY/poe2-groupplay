from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from poe2gp import db, leagues

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def index_data() -> dict:
    return _load("ninja_index_state.json")


@pytest.fixture
def trade_data() -> dict:
    return _load("trade2_leagues.json")


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "test.db")
    db.migrate(c)
    try:
        yield c
    finally:
        c.close()


def _client(index_data: dict, trade_data: dict, *, fail: bool = False) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if fail:
            raise httpx.ConnectError("boom", request=request)
        if str(request.url) == leagues.NINJA_INDEX_URL:
            return httpx.Response(200, json=index_data)
        if str(request.url) == leagues.TRADE_LEAGUES_URL:
            return httpx.Response(200, json=trade_data)
        return httpx.Response(404, json={"error": "not found"})

    return httpx.Client(transport=httpx.MockTransport(handler))


def _names(conn: sqlite3.Connection) -> set[str]:
    return {row["name"] for row in conn.execute("SELECT name FROM leagues").fetchall()}


def _status_of(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute("SELECT status FROM leagues WHERE name = ?", (name,)).fetchone()
    assert row is not None
    return row["status"]


def test_parse_filters_private_ssf_exilecon(index_data: dict) -> None:
    parsed = leagues.parse_index_state(index_data)
    names = {item["name"] for item in parsed}
    assert names == {
        "Standard",
        "Hardcore",
        "Forbidden Rites",
        "Runes of Aldur",
        "HC Forbidden Rites",
        "HC Runes of Aldur",
    }
    assert not any("SSF" in name or name.startswith("Exilecon") for name in names)
    assert not any("PL8" in name for name in names)

    standard = next(item for item in parsed if item["name"] == "Standard")
    assert standard["status"] == "current"
    assert standard["slug"] == "standard"
    assert standard["ninja_url"] == "standard"
    assert standard["hardcore"] is False

    hc = next(item for item in parsed if item["name"] == "HC Forbidden Rites")
    assert hc["status"] == "legacy"
    assert hc["slug"] == "hcforbiddenrites"
    assert hc["hardcore"] is True

    assert leagues.slugify("HC Forbidden Rites") == "hcforbiddenrites"


def test_sync(conn: sqlite3.Connection, index_data: dict, trade_data: dict) -> None:
    result = leagues.sync_leagues(conn, _client(index_data, trade_data))
    assert result == {"added": 6, "updated": 0, "error": None}

    assert _status_of(conn, "Standard") == "current"
    assert _status_of(conn, "Hardcore") == "current"
    for name in ("Forbidden Rites", "Runes of Aldur", "HC Forbidden Rites", "HC Runes of Aldur"):
        assert _status_of(conn, name) == "legacy"

    assert "SSF Forbidden Rites" not in _names(conn)
    assert not any(name.startswith("Exilecon") for name in _names(conn))
    assert not any("PL8" in name for name in _names(conn))

    standard = conn.execute("SELECT * FROM leagues WHERE name = 'Standard'").fetchone()
    assert standard is not None
    assert standard["slug"] == "standard"
    assert standard["trade_id"] == "Standard"
    assert standard["sort"] == 100
    assert standard["hardcore"] == 0

    hardcore = conn.execute("SELECT * FROM leagues WHERE name = 'Hardcore'").fetchone()
    assert hardcore is not None
    assert hardcore["sort"] == 101
    assert hardcore["hardcore"] == 1

    second = leagues.sync_leagues(conn, _client(index_data, trade_data))
    assert second == {"added": 0, "updated": 6, "error": None}


def test_sync_keeps_admin_edits(
    conn: sqlite3.Connection, index_data: dict, trade_data: dict
) -> None:
    leagues.sync_leagues(conn, _client(index_data, trade_data))
    leagues.update_league(conn, "forbiddenrites", patch="9.9.9", status="legacy")

    result = leagues.sync_leagues(conn, _client(index_data, trade_data))
    assert result["error"] is None

    row = conn.execute("SELECT * FROM leagues WHERE slug = 'forbiddenrites'").fetchone()
    assert row is not None
    assert row["patch"] == "9.9.9"
    assert row["admin_edited"] == 1


def test_sync_failure_keeps_data(
    conn: sqlite3.Connection, index_data: dict, trade_data: dict
) -> None:
    leagues.sync_leagues(conn, _client(index_data, trade_data))
    before = {tuple(row) for row in conn.execute("SELECT * FROM leagues ORDER BY id").fetchall()}

    result = leagues.sync_leagues(conn, _client(index_data, trade_data, fail=True))
    assert result == {"added": 0, "updated": 0, "error": result["error"]}
    assert result["error"]

    after = {tuple(row) for row in conn.execute("SELECT * FROM leagues ORDER BY id").fetchall()}
    assert before == after


def test_seed_upcoming_idempotent(conn: sqlite3.Connection) -> None:
    leagues.seed_upcoming(conn)
    leagues.seed_upcoming(conn)

    rows = conn.execute("SELECT * FROM leagues WHERE name = 'Conquerors of Wraeclast'").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["slug"] == "conquerorsofwraeclast"
    assert row["status"] == "upcoming"
    assert row["patch"] == "1.0.0"
    assert row["start_at"] == "2026-12-11T20:00:00Z"
    assert row["trade_id"] == "Conquerors of Wraeclast"
    assert row["ninja_url"] is None


def test_list_order(conn: sqlite3.Connection, index_data: dict, trade_data: dict) -> None:
    leagues.sync_leagues(conn, _client(index_data, trade_data))
    leagues.seed_upcoming(conn)

    order = [row["name"] for row in leagues.list_leagues(conn)]
    assert order[0] == "Conquerors of Wraeclast"
    assert order.index("Forbidden Rites") < order.index("HC Forbidden Rites")
    assert order.index("Runes of Aldur") < order.index("HC Runes of Aldur")
    assert order[-2:] == ["Standard", "Hardcore"]

    assert leagues.get_league(conn, "forbiddenrites")["name"] == "Forbidden Rites"
    assert leagues.default_league(conn)["name"] == "Conquerors of Wraeclast"
    assert leagues.get_league(conn, "nope") is None


def test_update_league_bad_status(conn: sqlite3.Connection) -> None:
    leagues.seed_upcoming(conn)
    with pytest.raises(ValueError):
        leagues.update_league(conn, "conquerorsofwraeclast", status="soon")

    leagues.update_league(conn, "conquerorsofwraeclast", end_at="2027-01-01T00:00:00Z")
    row = leagues.get_league(conn, "conquerorsofwraeclast")
    assert row is not None
    assert row["end_at"] == "2027-01-01T00:00:00Z"
    assert row["admin_edited"] == 1


def test_legacy_newest_first(conn: sqlite3.Connection) -> None:
    leagues.seed_upcoming(conn)
    conn.execute(
        "INSERT INTO leagues (slug, name, trade_id, status, end_at) VALUES (?, ?, ?, 'legacy', ?)",
        ("old-league-sep", "Old League Sep", "Old League Sep", "2026-09-04T00:00:00Z"),
    )
    conn.execute(
        "INSERT INTO leagues (slug, name, trade_id, status, end_at) VALUES (?, ?, ?, 'legacy', ?)",
        ("old-league-dec", "Old League Dec", "Old League Dec", "2026-12-07T00:00:00Z"),
    )
    conn.commit()

    names = [row["name"] for row in leagues.list_leagues(conn)]
    assert names.index("Old League Dec") < names.index("Old League Sep")
    # Newest first regardless of insertion order: the Sep league was inserted first
    # but has a lower id, yet must still come last.
    assert names.index("Old League Dec") < names.index("Old League Sep")


def test_admin_edited_status_still_syncs(
    conn: sqlite3.Connection, index_data: dict, trade_data: dict
) -> None:
    leagues.seed_upcoming(conn)
    leagues.update_league(conn, "conquerorsofwraeclast", start_at="2026-12-01T00:00:00Z")

    index = json.loads(json.dumps(index_data))
    for entry in index["oldEconomyLeagues"]:
        entry["name"] = entry["name"]
    index["economyLeagues"].append({"name": "Conquerors of Wraeclast", "hardcore": False})

    result = leagues.sync_leagues(conn, _client(index, trade_data))
    assert result["error"] is None

    row = leagues.get_league(conn, "conquerorsofwraeclast")
    assert row is not None
    assert row["status"] == "current"
    assert row["start_at"] == "2026-12-01T00:00:00Z"
    assert row["admin_edited"] == 1


def test_early_access_listed_as_permanent(conn: sqlite3.Connection) -> None:
    for name, status, start in (
        ("Early Access", "current", None),
        ("Conquerors of Wraeclast", "current", "2026-12-11T20:00:00Z"),
        ("Forbidden Rites", "legacy", "2026-09-04T20:00:00Z"),
    ):
        conn.execute(
            "INSERT INTO leagues (slug, name, status, start_at) VALUES (?, ?, ?, ?)",
            (name.replace(" ", "").lower(), name, status, start),
        )
    order = [row["name"] for row in leagues.list_leagues(conn)]
    assert order.index("Conquerors of Wraeclast") < order.index("Forbidden Rites")
    assert order.index("Forbidden Rites") < order.index("Early Access")
