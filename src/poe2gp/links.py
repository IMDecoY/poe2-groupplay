from __future__ import annotations

import json
from collections.abc import Sequence
from urllib.parse import quote, urlencode

TRADE_BASE = "https://www.pathofexile.com/trade2/search/poe2/"

_POB_HOSTS = frozenset(
    {"pobb.in", "www.pobb.in", "poe.ninja", "www.poe.ninja", "poe2db.tw", "www.poe2db.tw"}
)


def trade_query(
    *,
    name: str | None = None,
    type_: str | None = None,
    term: str | None = None,
    stats: Sequence[tuple[str, float | None, float | None]] = (),
    status: str = "securable",  # instant buyout only; in-person listings are often fake
) -> dict:
    query: dict = {"status": {"option": status}}
    if name is not None:
        query["name"] = name
    if type_ is not None:
        query["type"] = type_
    if term is not None:
        query["term"] = term
    filters: list[dict] = []
    for sid, mn, mx in stats:
        value: dict = {}
        if mn is not None:
            value["min"] = mn
        if mx is not None:
            value["max"] = mx
        filters.append({"id": sid, "value": value})
    if filters:
        query["stats"] = [{"type": "and", "filters": filters}]
    return {"query": query, "sort": {"price": "asc"}}


def trade_url(league_trade_id: str, **kwargs: object) -> str:
    payload = json.dumps(trade_query(**kwargs), separators=(",", ":"))  # type: ignore[arg-type]
    return f"{TRADE_BASE}{quote(league_trade_id, safe='')}{chr(63)}q={quote(payload, safe='')}"


def item_trade_url(
    league_trade_id: str,
    item_name: str,
    *,
    kind: str = "unique",
    base_type: str | None = None,
) -> str:
    if kind == "unique":
        kwargs: dict = {"name": item_name}
        if base_type is not None:
            kwargs["type_"] = base_type
    elif kind == "rare":
        kwargs = {"term": item_name}
    else:
        kwargs = {"type_": item_name}
    return trade_url(league_trade_id, **kwargs)


def poe2db_url(name: str) -> str:
    slug = "_".join(name.split())
    return f"https://poe2db.tw/us/{quote(slug, safe='_')}"


def ninja_league_url(ninja_league: str) -> str:
    return f"https://poe.ninja/poe2/builds/{quote(ninja_league, safe='')}"


def ninja_builds_url(
    ninja_league: str,
    *,
    cls: str | None = None,
    skills: Sequence[str] = (),
    items: Sequence[str] = (),
    timemachine: str | None = None,
) -> str:
    params: list[tuple[str, str]] = []
    if cls:
        params.append(("class", cls))
    if skills:
        params.append(("skills", ",".join(skills)))
    if items:
        params.append(("items", ",".join(items)))
    if timemachine:
        params.append(("timemachine", timemachine))
    base = ninja_league_url(ninja_league)
    if not params:
        return base
    return f"{base}?{urlencode(params)}"


def pob_link(url: str) -> str | None:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme != "https":
        return None
    if parsed.hostname not in _POB_HOSTS:
        return None
    return url
