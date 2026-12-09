"""poe.ninja economy prices: cache item values in divines and value loot lines."""

from __future__ import annotations

import logging
import math
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import httpx

from poe2gp.leagues import TIMEOUT, USER_AGENT

logger = logging.getLogger(__name__)

ECONOMY_URL = "https://poe.ninja/poe2/api/economy/exchange/current/overview"
TYPES = ("Currency",)

_DIVINE = "divine"


def _iso_z(now: datetime) -> str:
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_json(client: httpx.Client, url: str, params: Mapping[str, str]) -> Any:
    response = client.get(
        url, params=dict(params), headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError(f"{url}: expected a JSON object, got {type(data).__name__}")
    return data


def refresh_prices(
    conn: sqlite3.Connection, client: httpx.Client, league: Mapping[str, Any], now: datetime
) -> int:
    """Fetch poe.ninja overview for one league and upsert price_cache.

    Returns the number of upserts performed, or 0 on HTTP/JSON error (old rows kept).
    """
    league_id = league["id"]
    fetched_at = _iso_z(now)
    try:
        data = _get_json(client, ECONOMY_URL, {"league": str(league["name"]), "type": TYPES[0]})
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("price refresh failed for league %s: %s", league["name"], exc)
        return 0

    core = data.get("core") if isinstance(data.get("core"), dict) else {}
    names = {
        str(i["id"]): str(i.get("name") or i["id"])
        for i in data.get("items") or []
        if isinstance(i, dict) and i.get("id")
    }
    rates = core.get("rates") if isinstance(core.get("rates"), dict) else {}
    primary = core.get("primary")
    stored_ids: set[str] = set()

    def upsert(item_id: str, value: float) -> None:
        conn.execute(
            """INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(league_id, item_id) DO UPDATE SET
                 name = excluded.name,
                 value_div = excluded.value_div,
                 fetched_at = excluded.fetched_at""",
            (league_id, item_id, names.get(item_id, item_id), value, fetched_at),
        )
        stored_ids.add(item_id)

    # rates[X] = units of X per 1 primary unit, so a value in primary units converts to
    # divines by multiplying with rates["divine"] (verified against a live exalted-primary league).
    divine_rate = _positive(rates.get(_DIVINE))
    for line in data.get("lines") or []:
        if not isinstance(line, dict):
            continue
        item_id = line.get("id")
        value = line.get("primaryValue")
        if not item_id or isinstance(value, bool) or not isinstance(value, int | float):
            continue
        if not math.isfinite(value) or value < 0:
            continue
        if primary == _DIVINE:
            div = float(value)
        elif divine_rate is not None:
            div = float(value) * divine_rate
        else:
            logger.warning("no usable divine rate in core; skipping %s", item_id)
            continue
        upsert(str(item_id), div)

    if stored_ids:
        upsert(_DIVINE, 1.0)
    stored = len(stored_ids)
    logger.info("cached %d prices for league %s", stored, league["name"])
    return stored


def _positive(value: Any) -> float | None:
    """A finite number > 0, else None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None


def price_map(conn: sqlite3.Connection, league_id: int) -> dict[str, float]:
    """Cached prices keyed by lower-cased item id and name (ids win over names)."""
    out: dict[str, float] = {}
    rows = conn.execute(
        "SELECT item_id, name, value_div FROM price_cache WHERE league_id = ?", (league_id,)
    ).fetchall()
    for row in rows:
        out[str(row["item_id"]).lower()] = float(row["value_div"])
    for row in rows:
        out.setdefault(str(row["name"]).lower(), float(row["value_div"]))
    return out


def price_of(conn: sqlite3.Connection, league_id: int, item: str) -> float | None:
    row = conn.execute(
        """SELECT value_div FROM price_cache
           WHERE league_id = ? AND (item_id = ? COLLATE NOCASE OR name = ? COLLATE NOCASE)
           LIMIT 1""",
        (league_id, item, item),
    ).fetchone()
    return float(row["value_div"]) if row is not None else None


def is_stale(
    conn: sqlite3.Connection, league_id: int, now: datetime, ttl: timedelta = timedelta(hours=1)
) -> bool:
    row = conn.execute(
        "SELECT MAX(fetched_at) AS newest FROM price_cache WHERE league_id = ?", (league_id,)
    ).fetchone()
    if row is None or row["newest"] is None:
        return True
    return row["newest"] < _iso_z(now - ttl)


def value_loot(
    conn: sqlite3.Connection, league_id: int, lines: list[dict[str, Any]]
) -> tuple[float, list[str]]:
    """Total div value of loot lines.

    Manual/explicit unit_value_div wins, else the cached price is used.
    Returns (total, unpriced_item_names); unpriced items contribute 0.
    """
    total = 0.0
    unpriced: list[str] = []
    for line in lines:
        item = str(line.get("item") or "")
        qty = 1.0 if line.get("qty") is None else float(line["qty"])
        unit: float | None = line.get("unit_value_div")
        if unit is None:
            unit = price_of(conn, league_id, item)
        if unit is None:
            unpriced.append(item)
            continue
        total += qty * float(unit)
    return total, unpriced
