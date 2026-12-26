"""Prices for advisor options, always in divines (spec 2026-12-22-upgrade-advisor section 4.2).

- roll on a unique: cheapest instant buyout of the same unique with that stat (trade search);
- roll on a rare/magic item: Divine Orb estimate (expected orbs = 1 / P(line >= needed));
- quality / catalyst: assumed number of uses x the currency price;
- rune: the price of the rune / soul core by name;
- tree: free ("respec, N points");
- replace: the listing's own instant-buyout price.

Anything we could not price has ``div=None``: it is listed after the priced options with "price
unknown" and no value per div.
Trade errors (``TradeError`` and subclasses) propagate to the caller, which decides whether
to stop the market phase; "no listing" is the value ``NO_LISTING``.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import prices, trade_api

log = logging.getLogger(__name__)

# R1/R2: per-use amounts are unconfirmed; these are configuration constants, and every cost
# note built from them says "assumed".
CATALYST_USES_TO_MAX = 4  # catalyst uses to reach 20% quality (assumed)
QUALITY_PER_USE = 5  # quality points per Scrap / Whetstone / Etcher (assumed)
MAX_QUALITY = 20
DIVINE_ORB = "Divine Orb"

_WEAPON_ETCHER = ("Sceptre", "Wand", "Staff", "Focus")


@dataclass(frozen=True)
class Cost:
    """A price. ``kind``: trade | estimate | ninja | assumed | respec | free | unknown."""

    div: float | None
    kind: str
    note: str
    trade_url: str | None = None


NO_LISTING = Cost(None, "unknown", "no instant-buyout listing found")


def free(note: str = "already owned") -> Cost:
    return Cost(0.0, "free", note)


def respec(points: int) -> Cost:
    """Tree changes cost no divines (gold is not converted)."""
    return Cost(0.0, "respec", f"respec, {points} point{'s' if points != 1 else ''}")


def free_points(points: int, unspent: int) -> Cost:
    """Allocating with points the build has not spent yet: nothing is removed, nothing costs."""
    return Cost(
        0.0,
        "free",
        f"uses {points} of your {unspent} unspent passive point{'s' if unspent != 1 else ''};"
        " nothing to remove",
    )


def unknown(note: str) -> Cost:
    return Cost(None, "unknown", note)


def price_book(conn: sqlite3.Connection, league_id: int) -> dict[str, float]:
    return prices.price_book(conn, league_id)


@dataclass(frozen=True)
class Bound:
    """One line's requirement: the roll range ``lo..hi`` and the value it has to reach (at
    least ``value``; at most ``value`` when ``upper``)."""

    lo: float
    hi: float
    value: float
    upper: bool = False


def _p_line(bound: Bound) -> float | None:
    """P(one roll meets the bound) over the integer range; None when it cannot."""
    low, high = int(round(min(bound.lo, bound.hi))), int(round(max(bound.lo, bound.hi)))
    span = high - low + 1
    if bound.upper:
        need = min(int(round(bound.value)), high)
        return None if need < low else (need - low + 1) / span
    need = max(int(round(bound.value)), low)
    return None if need > high else (high - need + 1) / span


def divine_estimate(
    lo: float, hi: float, needed: float, price_per_orb: float = 1.0, *, upper: bool = False
) -> Cost:
    """Expected Divine Orbs to reach a line value >= ``needed`` (<= with ``upper``) on an
    integer range ``lo..hi``: p = P(roll meets it), expected orbs = 1 / p. An estimate that
    ignores the item's other lines (see ``joint_divine_estimate``)."""
    p = _p_line(Bound(lo, hi, needed, upper))
    if p is None:
        return unknown("the needed value is outside the roll range")
    orbs = 1.0 / p
    return Cost(
        orbs * price_per_orb,
        "estimate",
        f"estimate: about {orbs:.0f} Divine Orb{'s' if orbs >= 1.5 else ''} "
        f"(1 in {1 / p:.0f} rolls reach {int(round(needed))})",
    )


def joint_divine_estimate(bounds: Sequence[Bound], price_per_orb: float = 1.0) -> Cost:
    """Divine Orbs on a UNIQUE: the orb rerolls every line, so all bounds have to hold at once
    (p is the product over the lines that matter)."""
    p = 1.0
    for bound in bounds:
        p_line = _p_line(bound)
        if p_line is None:
            return unknown("the needed value is outside the roll range")
        p *= p_line
    orbs = 1.0 / p
    return Cost(
        orbs * price_per_orb,
        "estimate",
        f"estimate: about {orbs:.0f} Divine Orb{'s' if orbs >= 1.5 else ''} (rerolls every "
        f"line: 1 in {1 / p:.0f} rolls keep all {len(bounds)} line(s) good enough)",
    )


def quality_currency(slot: str, base: str) -> str:
    """The currency that adds quality to the item in ``slot`` (R2)."""
    if slot.startswith("Weapon"):
        if any(word in base for word in _WEAPON_ETCHER):
            return "Arcanist's Etcher"
        if any(word in base for word in ("Shield", "Buckler", "Quiver")):
            return "Armourer's Scrap"
        return "Blacksmith's Whetstone"
    return "Armourer's Scrap"


def quality_cost(
    book: Mapping[str, float], slot: str, base: str, from_quality: int, to_quality: int
) -> Cost:
    uses = max(1, -(-(to_quality - from_quality) // QUALITY_PER_USE))
    name = quality_currency(slot, base)
    unit = prices.price_by_name(book, name)
    note = f"assumed {uses} x {name} (+{QUALITY_PER_USE}% each)"
    if unit is None:
        return Cost(None, "unknown", f"{note}; price unknown")
    return Cost(uses * unit, "assumed", f"{note} at {unit:g} div each")


def catalyst_cost(book: Mapping[str, float], catalyst: str) -> Cost:
    name = f"{catalyst} Catalyst"
    unit = prices.price_by_name(book, name)
    note = f"assumed {CATALYST_USES_TO_MAX} x {name}"
    if unit is None:
        return Cost(None, "unknown", f"{note}; price unknown")
    return Cost(CATALYST_USES_TO_MAX * unit, "assumed", f"{note} at {unit:g} div each")


def rune_cost(book: Mapping[str, float], rune: str) -> Cost:
    unit = prices.price_by_name(book, rune)
    if unit is None:
        return Cost(None, "unknown", f"{rune}: price unknown")
    return Cost(unit, "ninja", f"{rune} at {unit:g} div (poe.ninja)")


def unique_listing_query(
    name: str, base_type: str, filters: Sequence[tuple[str, str, float]]
) -> dict[str, Any]:
    """Trade query for copies of a unique: ``filters`` are (stat id, "min"|"max", value),
    cheapest first. Instant buyout only (the client forces ``securable``)."""
    return {
        "query": {
            "name": name,
            "type": base_type,
            "stats": [
                {
                    "type": "and",
                    "filters": [
                        {"id": sid, "value": {side: value}} for sid, side, value in filters
                    ],
                }
            ],
        },
        "sort": {"price": "asc"},
    }


def unique_roll_query(name: str, base_type: str, stat_id: str, needed: float) -> dict[str, Any]:
    """Trade query for the same unique with ``stat_id`` >= ``needed``."""
    return unique_listing_query(name, base_type, [(stat_id, "min", needed)])


def trade_cost(
    conn: sqlite3.Connection,
    league_id: int,
    client: trade_api.TradeClient,
    league_name: str,
    query: dict[str, Any],
) -> Cost:
    """Cheapest instant buyout for ``query`` (cached 1 h). ``NO_LISTING`` when nothing priced.

    ``TradeError`` (incl. ``TradeBudgetExceeded``) propagates.
    """
    quote = trade_api.cheapest_div(conn, league_id, client, league_name, query)
    if quote is None:
        return NO_LISTING
    return Cost(
        quote.div,
        "trade",
        f"cheapest instant buyout: {quote.amount:g} {quote.currency} "
        f"({quote.listings_total} listed)",
        quote.trade_url,
    )


def listing_cost(
    conn: sqlite3.Connection, league_id: int, listing: Mapping[str, Any]
) -> Cost | None:
    """The price of one fetched trade listing (``result[i]["listing"]``), None if it is not
    an instant-buyout price in a currency we can convert."""
    found = trade_api.listing_divine(conn, league_id, listing)
    if found is None:
        return None
    div, amount, currency = found
    return Cost(div, "trade", f"instant buyout: {amount:g} {currency}")
