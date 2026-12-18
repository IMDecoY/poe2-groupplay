from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from poe2gp import db, prices

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
NEW_TABLES = {
    "groups",
    "group_members",
    "characters",
    "character_gear",
    "farm_sessions",
    "farm_session_loot",
    "price_cache",
    "checklist_templates",
    "checklist_items",
    "checklist_ticks",
}


def _load() -> dict:
    return json.loads((FIXTURES / "ninja_economy_currency.json").read_text(encoding="utf-8"))


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "test.db")
    db.migrate(c)
    c.execute(
        "INSERT INTO leagues (slug, name, status) VALUES ('leagues', 'Forbidden Rites', 'current')"
    )
    try:
        yield c
    finally:
        c.close()


def _client(data: dict | None = None, *, fail: bool = False) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if fail:
            raise httpx.ConnectError("boom", request=request)
        assert request.url.params["type"] in prices.TYPES
        assert request.url.params["league"] == "Forbidden Rites"
        return httpx.Response(200, json=data or _load())

    return httpx.Client(transport=httpx.MockTransport(handler))


def _league(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT id, ninja_url, name FROM leagues").fetchone()
    return {"id": row["id"], "ninja_url": row["ninja_url"], "name": row["name"]}


def _payload(item_id: str, name: str, value: float) -> dict:
    """A divine-primary overview with one priced item; divine only in core.items
    (like the real API for Essences/Ritual/Abyss, where items holds just that type)."""
    return {
        "core": {
            "items": [{"id": "divine", "name": "Divine Orb"}],
            "rates": {"divine": 1.0},
            "primary": "divine",
        },
        "items": [{"id": item_id, "name": name}],
        "lines": [{"id": item_id, "primaryValue": value}],
    }


def _mock_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_migration_003_tables(tmp_path: Path) -> None:
    c = db.connect(tmp_path / "test.db")
    try:
        versions = db.migrate(c)
        assert versions == sorted(versions)  # applied in order, no gaps skipped
        assert set(range(1, 16)) | {18} <= set(versions)  # 018 adds price_cache.image
        rows = c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        tables = {row["name"] for row in rows}
        assert NEW_TABLES <= tables, f"missing: {NEW_TABLES - tables}"
    finally:
        c.close()


def test_refresh_parses_fixture(conn: sqlite3.Connection) -> None:
    fixture = _load()
    league = _league(conn)
    with _client(fixture) as client:
        stored = prices.refresh_prices(conn, client, league, NOW)
    # the fixture already has a divine line; the forced divine row must not be double counted
    assert stored == len({line["id"] for line in fixture["lines"]} | {"divine"})
    rows = {
        row["item_id"]: dict(row)
        for row in conn.execute("SELECT * FROM price_cache WHERE league_id = ?", (league["id"],))
    }
    assert rows["divine"]["value_div"] == 1.0
    assert rows["divine"]["name"]
    expected_exalted = next(
        line["primaryValue"] for line in fixture["lines"] if line["id"] == "exalted"
    )
    assert rows["exalted"]["value_div"] == pytest.approx(expected_exalted)
    assert rows["exalted"]["name"] == "Exalted Orb"
    assert rows["exalted"]["fetched_at"] == "2026-12-08T12:00:00Z"


def test_refresh_exalted_primary(conn: sqlite3.Connection) -> None:
    """rates.divine = divines per 1 primary (exalted): divines = value * rate (live HC league)."""
    data = {
        "core": {
            "items": [],
            "rates": {"divine": 0.02, "chaos": 0.07},
            "primary": "exalted",
        },
        "items": [{"id": "divine", "name": "Divine Orb"}, {"id": "chaos", "name": "Chaos Orb"}],
        "lines": [
            {"id": "divine", "primaryValue": 50.0},
            {"id": "chaos", "primaryValue": 0.5},
            {"id": "junk", "primaryValue": "n/a"},
            {"id": "neg", "primaryValue": -3.0},
        ],
    }
    league = _league(conn)
    with _client(data) as client:
        assert prices.refresh_prices(conn, client, league, NOW) == 2
    assert prices.price_of(conn, league["id"], "chaos") == pytest.approx(0.01)
    assert prices.price_of(conn, league["id"], "divine") == pytest.approx(1.0)
    assert prices.price_of(conn, league["id"], "junk") is None


def test_refresh_bad_rate_stores_nothing(conn: sqlite3.Connection) -> None:
    for rate in (0, -1, "x", None):
        data = {
            "core": {"rates": {"divine": rate}, "primary": "exalted"},
            "items": [],
            "lines": [{"id": "chaos", "primaryValue": 0.5}],
        }
        league = _league(conn)
        with _client(data) as client:
            assert prices.refresh_prices(conn, client, league, NOW) == 0
    assert conn.execute("SELECT COUNT(*) FROM price_cache").fetchone()[0] == 0


def test_price_fallback(conn: sqlite3.Connection) -> None:
    league = _league(conn)
    with _client(_load()) as client:
        prices.refresh_prices(conn, client, league, NOW)
    before = conn.execute("SELECT COUNT(*) FROM price_cache").fetchone()[0]
    with _client(fail=True) as client:
        assert prices.refresh_prices(conn, client, league, NOW) == 0
    after = conn.execute("SELECT COUNT(*) FROM price_cache").fetchone()[0]
    assert after == before
    assert prices.price_of(conn, league["id"], "Divine Orb") == 1.0
    assert prices.price_of(conn, league["id"], "exalted") is not None
    assert prices.price_of(conn, league["id"], "missing-item") is None


def test_valuation(conn: sqlite3.Connection) -> None:
    league = _league(conn)
    with _client(_load()) as client:
        prices.refresh_prices(conn, client, league, NOW)
    lines = [
        {"item": "exalted", "qty": 2},
        {"item": "chaos", "qty": 3, "unit_value_div": 0.5, "manual": 1},
        {"item": "mystery", "qty": 1},
    ]
    total, unpriced = prices.value_loot(conn, league["id"], lines)
    exalted_price = prices.price_of(conn, league["id"], "exalted")
    assert exalted_price is not None
    assert total == pytest.approx(2 * exalted_price + 3 * 0.5)
    assert unpriced == ["mystery"]


def test_is_stale(conn: sqlite3.Connection) -> None:
    league = _league(conn)
    assert prices.is_stale(conn, league["id"], NOW) is True
    with _client(_load()) as client:
        prices.refresh_prices(conn, client, league, NOW)
    assert prices.is_stale(conn, league["id"], NOW) is False
    assert prices.is_stale(conn, league["id"], NOW + timedelta(minutes=59)) is False
    assert prices.is_stale(conn, league["id"], NOW + timedelta(hours=2)) is True


def test_refresh_all_types(conn: sqlite3.Connection) -> None:
    """T2.1: one request per type; every type's lines end up in price_cache."""
    league = _league(conn)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        item_type = request.url.params["type"]
        seen.append(item_type)
        payload = _payload(f"{item_type.lower()}-orb", f"{item_type} Orb", 1.5)
        if item_type == "Ritual":
            # harshest real-world case: a response with no item names at all;
            # the stored "Divine Orb" name must survive the forced divine upsert
            payload["core"]["items"] = []
        return httpx.Response(200, json=payload)

    with _mock_client(handler) as client:
        stored = prices.refresh_prices(conn, client, league, NOW)

    assert seen == list(prices.TYPES)
    rows = {row["item_id"]: dict(row) for row in conn.execute("SELECT * FROM price_cache")}
    # one item per type + the forced divine row; distinct items only
    assert stored == len(prices.TYPES) + 1
    assert rows["currency-orb"]["value_div"] == pytest.approx(1.5)
    assert rows["essences-orb"]["name"] == "Essences Orb"
    assert rows["ritual-orb"]["name"] == "Ritual Orb"
    assert rows["abyss-orb"]["fetched_at"] == "2026-12-08T12:00:00Z"
    assert rows["divine"]["value_div"] == 1.0
    # divine is only in core.items on non-Currency types: its name must still be known
    assert rows["divine"]["name"] == "Divine Orb"
    book = prices.price_book(conn, league["id"])
    assert prices.price_by_name(book, "Divine Orb") == pytest.approx(1.0)


def test_refresh_partial_failure(conn: sqlite3.Connection) -> None:
    """T2.2: a failing type (Essences -> 500) is skipped, the others are kept."""
    league = _league(conn)

    def handler(request: httpx.Request) -> httpx.Response:
        item_type = request.url.params["type"]
        if item_type == "Essences":
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(
            200, json=_payload(f"{item_type.lower()}-orb", f"{item_type} Orb", 1.5)
        )

    with _mock_client(handler) as client:
        stored = prices.refresh_prices(conn, client, league, NOW)

    assert stored == len(prices.TYPES)  # every type but Essences + the forced divine row
    rows = {row["item_id"] for row in conn.execute("SELECT item_id FROM price_cache")}
    assert rows == {f"{t.lower()}-orb" for t in prices.TYPES if t != "Essences"} | {"divine"}


def test_price_book_missing(conn: sqlite3.Connection) -> None:
    """T2.3: a name without a cached price maps to None."""
    league = _league(conn)
    with _client(_load()) as client:
        prices.refresh_prices(conn, client, league, NOW)
    assert prices.prices_fetched_at(conn, league["id"]) == "2026-12-08T12:00:00Z"

    book = prices.price_book(conn, league["id"])
    assert book
    assert prices.price_by_name(book, "Divine Orb") == pytest.approx(1.0)
    assert prices.price_by_name(book, "exalted orb") == pytest.approx(
        book["Exalted Orb"]
    )  # case-insensitive fallback
    assert prices.price_by_name(book, "no such item") is None
    assert prices.price_book(conn, 12345) == {}
    assert prices.price_by_name({}, "Divine Orb") is None
    assert prices.prices_fetched_at(conn, 12345) is None


def test_refresh_stores_image(conn: sqlite3.Connection) -> None:
    """018: https image URLs are cached (items[] and core.items[]); others are not."""
    league = _league(conn)
    icon = "https://assets.poe.ninja/gen/CurrencyUpgradeToRare.png"
    payload = {
        "core": {
            "items": [{"id": "divine", "name": "Divine Orb", "image": icon}],
            "rates": {"divine": 1.0},
            "primary": "divine",
        },
        "items": [
            {"id": "alch", "name": "Orb of Alchemy", "image": icon},
            {"id": "chaos", "name": "Chaos Orb", "image": "/gen/relative.png"},
        ],
        "lines": [
            {"id": "alch", "primaryValue": 1.5},
            {"id": "chaos", "primaryValue": 0.2},
            {"id": "divine", "primaryValue": 1.0},
        ],
    }
    with _client(payload) as client:
        prices.refresh_prices(conn, client, league, NOW)
    rows = {
        row["item_id"]: row["image"]
        for row in conn.execute("SELECT item_id, image FROM price_cache")
    }
    assert rows["alch"] == icon
    assert rows["divine"] == icon  # core.items carries the divine icon too
    assert rows["chaos"] is None  # a relative path is not an icon URL

    stripped = {  # same item, no image anywhere: value updates, icon survives
        "core": {"items": [], "rates": {"divine": 1.0}, "primary": "divine"},
        "items": [{"id": "alch", "name": "Orb of Alchemy"}],
        "lines": [{"id": "alch", "primaryValue": 1.0}],
    }
    with _client(stripped) as client:
        prices.refresh_prices(conn, client, league, NOW)
    row = conn.execute("SELECT image, value_div FROM price_cache WHERE item_id = 'alch'").fetchone()
    assert row["image"] == icon
    assert row["value_div"] == pytest.approx(1.0)


def test_price_map_new_types(conn: sqlite3.Connection) -> None:
    """P4: omens (Ritual), catalysts (Breach), runes and soul cores price via price_map."""
    league = _league(conn)
    items = {
        "Ritual": ("omen-of-the-siege", "Omen of the Siege", 0.25),
        "Breach": ("blood-catalyst", "Breach Catalyst", 1.5),
        "Runes": ("rune-of-life", "Rune of Life", 0.1),
        "SoulCores": ("soul-core", "Soul Core", 3.0),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        item_type = request.url.params["type"]
        item_id, name, value = items.get(
            item_type, (f"{item_type.lower()}-x", f"{item_type} X", 1.0)
        )
        return httpx.Response(200, json=_payload(item_id, name, value))

    with _mock_client(handler) as client:
        prices.refresh_prices(conn, client, league, NOW)

    pm = prices.price_map(conn, league["id"])
    for item_id, name, value in items.values():
        assert pm[item_id.lower()] == pytest.approx(value)
        assert pm[name.lower()] == pytest.approx(value)
