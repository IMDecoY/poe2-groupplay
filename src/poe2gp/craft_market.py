"""Buy-finished lookups for the craft planner (spec 2026-12-23-craft-planner-rebuild, K-5).

Turns a craft's target mods into trade2 searches (the finished item, and "all but one mod"
bases for 3+ targets), runs them through the shared ``TradeClient`` and returns the cheapest
real instant-buyout listings priced in divines. The numbers feed ``craft_methods``
(``BuyOption``) and the "Buy it finished" panel.

Why the shapes are what they are:
* GGG refuses "weight" stat groups without a login ("Query is too complex", measured
  2026-12-23, even for one stat), so queries use only "and" / "count" groups.
* The client forces status "securable" (instant buyout); a listing without a price or without
  a psapi / fee method is skipped, same as ``planner_market``.
* Targets whose text has no trade stat id are never dropped silently: ``unmapped_texts`` lists
  them so the page can say the search is wider than the craft.

Pure apart from ``cheapest_listings`` (HTTP through the client it is given) and the lazy load
of the trade stats map (``_stat_id``).
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from . import trade_stats
from .craft_data import Base, CraftData, ModFamily, strip_markup
from .craft_plan import Target
from .trade_api import (
    TradeBudgetExceeded,
    TradeClient,
    TradeError,
    TradeQueryRejected,
    TradeRateLimited,
    search_url,
)

log = logging.getLogger(__name__)

NOTE_REJECTED = "The trade site refused this search (too complex for a public query)."
NOTE_BUDGET = "Search budget for this page is used up; some searches were skipped."
NOTE_LIMIT = "The trade site is rate limiting us right now; try again in a few minutes."
NOTE_DOWN = "The trade site could not be reached right now."
FETCH_BATCH = 10

# RePoE / poe2db item class -> trade2 category option. A class that is not here is searched
# without a category (wider, never wrong).
CATEGORY_BY_CLASS: dict[str, str] = {
    "Helmet": "armour.helmet",
    "Body Armour": "armour.chest",
    "Gloves": "armour.gloves",
    "Boots": "armour.boots",
    "Quiver": "armour.quiver",
    "Buckler": "armour.buckler",
    "Targe": "armour.targe",
    "TowerShield": "armour.towershield",
    "CrestShield": "armour.crestshield",
    "Focus": "armour.focus",
    "Amulet": "accessory.amulet",
    "Ring": "accessory.ring",
    "Belt": "accessory.belt",
    "Bow": "weapon.bow",
    "Crossbow": "weapon.crossbow",
    "Wand": "weapon.wand",
    "Staff": "weapon.staff",
    "Warstaff": "weapon.warstaff",
    "Sceptre": "weapon.sceptre",
    "Claw": "weapon.claw",
    "Dagger": "weapon.dagger",
    "Flail": "weapon.flail",
    "Spear": "weapon.spear",
    "Talisman": "weapon.talisman",
    "One Hand Axe": "weapon.oneaxe",
    "One Hand Mace": "weapon.onemace",
    "One Hand Sword": "weapon.onesword",
    "Two Hand Axe": "weapon.twoaxe",
    "Two Hand Mace": "weapon.twomace",
    "Two Hand Sword": "weapon.twosword",
}

# shield subtype by the base's attribute tag when its class is not one of the above (the craft
# data already splits shields by class, so this is only a safety net)
_SHIELD_TAGS: dict[str, str] = {
    "str_shield": "armour.towershield",
    "str_dex_shield": "armour.targe",
    "str_int_shield": "armour.crestshield",
    "dex_shield": "armour.buckler",
}


def category_for(base: Base) -> str | None:
    """Trade category option for a base: by item class, else by shield attribute tag; None
    (no category filter, a wider search) when unknown."""
    found = CATEGORY_BY_CLASS.get(base.item_class)
    if found is not None:
        return found
    if "shield" in base.tags:
        return next((cat for tag, cat in _SHIELD_TAGS.items() if tag in base.tags), None)
    return None


# trade currency id -> poe.ninja price book name (divines come out of the book)
CURRENCY_NAMES: dict[str, str] = {
    "divine": "Divine Orb",
    "exalted": "Exalted Orb",
    "chaos": "Chaos Orb",
    "alch": "Orb of Alchemy",
    "regal": "Regal Orb",
    "vaal": "Vaal Orb",
    "annul": "Orb of Annulment",
    "mirror": "Mirror of Kalandra",
    "aug": "Orb of Augmentation",
    "transmute": "Orb of Transmutation",
    "fracturing-orb": "Fracturing Orb",
    "perfect-exalted-orb": "Perfect Exalted Orb",
    "greater-exalted-orb": "Greater Exalted Orb",
}
_BUYOUT_TYPES = ("~b/o", "~price")

_RANGE = re.compile(r"\((\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\)")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
# explicit mod line (numbers already "#") -> the matching pseudo-stat line
_PSEUDO_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"^\+?#% to all Elemental Resistances?$"),
        "+#% total to all Elemental Resistances",  # the pseudo stat keeps the plural
    ),
    (
        re.compile(r"^\+?#% to (Fire|Cold|Lightning|Chaos) Resistance$"),
        r"+#% total to \1 Resistance",
    ),
    (re.compile(r"^\+?# to (Strength|Dexterity|Intelligence)$"), r"+# total to \1"),
    (re.compile(r"^\+?# to maximum (Life|Mana|Energy Shield)$"), r"+# total maximum \1"),
)

# an override for tests / callers that already hold an index
_INDEX: trade_stats.StatIndex | None = None
STATS_RETRY_S = 300.0  # after a failed stats download, do not try again for this long
_stats_retry_at = 0.0


def set_stat_index(index: trade_stats.StatIndex | None) -> None:
    """Use ``index`` instead of the downloaded stats map (tests, offline runs)."""
    global _INDEX
    _INDEX = index


def _stat_id(line: str, group: str) -> str | None:
    """Trade stat id for a normalised mod line; loads the stats map on first use (cached on
    disk for 24 h by ``trade_stats``). None when the map cannot be had."""
    global _stats_retry_at
    if _INDEX is not None:
        return _INDEX.stat_id_for(line, group)
    try:
        return trade_stats.stat_id_for(line, group)
    except RuntimeError:
        pass
    if time.monotonic() < _stats_retry_at:
        return None  # the last download failed a moment ago: do not hammer the site
    try:
        with httpx.Client(timeout=20.0) as http:
            trade_stats.load_stats(http)
        return trade_stats.stat_id_for(line, group)
    except (httpx.HTTPError, TradeError, OSError, RuntimeError, ValueError) as exc:
        log.warning("trade stats unavailable: %s", exc)
        _stats_retry_at = time.monotonic() + STATS_RETRY_S
    return None


@dataclass(frozen=True)
class Filter:
    """One mod line of a target as a trade stat filter."""

    stat_id: str
    minimum: float | None = None

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.stat_id}
        if self.minimum is not None:
            out["value"] = {"min": self.minimum}
        return out


@dataclass(frozen=True)
class MappedTarget:
    """A target and its trade filters (one per mod line; hybrids have several)."""

    text: str  # the T1 text with ranges, for display
    filters: tuple[Filter, ...]
    min_ilvl: int = 0  # item level the worst accepted tier needs


@dataclass(frozen=True)
class TargetMap:
    """Targets split into mapped ones and the texts that have no trade stat id."""

    mapped: tuple[MappedTarget, ...]
    unmapped: tuple[str, ...]
    notes: tuple[str, ...] = ()


@dataclass
class Listing:
    """One cheapest-listing row: price in divines (None never happens here: unpriced
    listings are skipped), the seller's price text, and the item's mod lines."""

    name: str
    price_div: float
    price_text: str
    mods: list[str] = field(default_factory=list)
    item_text: str = ""
    url: str = ""


class Listings(list):
    """``list[Listing]`` that also carries a plain-language ``note`` (why it is short or empty)."""

    note: str = ""


# --------------------------------------------------------------------------- mapping


def _family(base: Base, ilvl: int, target: Target, data: CraftData) -> ModFamily | None:
    for fam in data.families_by_side(base, ilvl).get(target.side, []):
        if fam.type == target.family_type:
            return fam
    return None


def _normal_line(line: str) -> tuple[str, list[tuple[float, float]]]:
    """Mod line with every "(a-b)" range and bare number as "#", plus the (low, high) pairs."""
    pairs = [(float(a), float(b)) for a, b in _RANGE.findall(line)]
    text = _RANGE.sub("#", line)
    for num in _NUMBER.findall(_RANGE.sub("", line)):
        pairs.append((float(num), float(num)))
    return _NUMBER.sub("#", text), pairs


def _min_value(fam: ModFamily, line_no: int, min_tier: int | None) -> float | None:
    """Lowest roll of the worst accepted tier for one mod line, None when it is not one number
    (two-value lines such as added damage: GGG filters the average, so no safe floor)."""
    if min_tier is None or not fam.tiers:
        return None
    tier = next((t for t in fam.tiers if t.tier == min_tier), fam.tiers[-1])
    lines = tier.mod.text.split("\n")
    if line_no >= len(lines):
        return None
    _norm, pairs = _normal_line(lines[line_no])
    return pairs[0][0] if len(pairs) == 1 else None


def _tier_level(fam: ModFamily, min_tier: int | None) -> int:
    """Required level of the worst tier the target accepts: no item below it can carry the
    mod, so it is the honest item level floor (the craft's own item level is not)."""
    if not fam.tiers:
        return 0
    tier = next((t for t in fam.tiers if t.tier == min_tier), fam.tiers[-1])
    return int(tier.mod.level)


def _lookup(norm: str) -> str | None:
    """Explicit stat first, then the pseudo stat for the same line (resists, attributes)."""
    found = _stat_id(norm, "explicit")
    if found is not None:
        return found
    for pattern, repl in _PSEUDO_RULES:
        if pattern.match(norm):
            return _stat_id(pattern.sub(repl, norm), "pseudo")
    return None


def map_targets(base: Base, ilvl: int, targets: Sequence[Target], data: CraftData) -> TargetMap:
    """Each target's mod lines as trade filters; targets with any unmapped line (or no known
    family) are reported by text instead of being searched with a hole in them."""
    mapped: list[MappedTarget] = []
    unmapped: list[str] = []
    notes: list[str] = []
    for target in targets:
        fam = _family(base, ilvl, target, data)
        if fam is None or not fam.tiers:
            unmapped.append(target.family_type)
            continue
        label = fam.label.replace("\n", " / ")
        filters: list[Filter] = []
        ok = True
        for i, line in enumerate(fam.tiers[0].mod.text.split("\n")):
            norm, _pairs = _normal_line(line)
            stat = _lookup(norm)
            if stat is None:
                ok = False
                break
            low = _min_value(fam, i, target.min_tier)
            if target.min_tier is not None and low is None:
                notes.append(f"{label}: tier is not filtered (two-value line)")
            filters.append(Filter(stat, low))
        if ok and filters:
            mapped.append(MappedTarget(label, tuple(filters), _tier_level(fam, target.min_tier)))
        else:
            unmapped.append(label)
    return TargetMap(tuple(mapped), tuple(unmapped), tuple(dict.fromkeys(notes)))


def unmapped_texts(base: Base, ilvl: int, targets: Sequence[Target], data: CraftData) -> list[str]:
    """Target texts the trade search cannot filter on (shown on the page)."""
    return list(map_targets(base, ilvl, targets, data).unmapped)


# --------------------------------------------------------------------------- queries


def _type_filters(base: Base, floor: int) -> dict[str, Any]:
    filters: dict[str, Any] = {"rarity": {"option": "nonunique"}}
    if floor > 0:
        filters["ilvl"] = {"min": floor}
    category = category_for(base)
    if category:
        filters["category"] = {"option": category}
    return {"type_filters": {"filters": filters}}


def _query(base: Base, floor: int, stats: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "query": {
            "status": {"option": "securable"},
            "stats": stats,
            "filters": _type_filters(base, floor),
        },
        "sort": {"price": "asc"},
    }


@dataclass(frozen=True)
class BuyPlan:
    """Everything one buy lookup needs, mapped once: the finished-item query (None when no
    target could be turned into a trade filter: such a search would list junk), the
    "all but one" queries, the targets without a trade filter and plain-language notes."""

    finished: dict[str, Any] | None
    partials: tuple[tuple[str, dict[str, Any]], ...]
    unmapped: tuple[str, ...]
    notes: tuple[str, ...] = ()

    @property
    def finished_complete(self) -> bool:
        """True when the finished search covers every wanted mod (a listing can then be
        recommended as a finished item)."""
        return self.finished is not None and not self.unmapped


def buy_plan(base: Base, ilvl: int, targets: Sequence[Target], data: CraftData) -> BuyPlan:
    """Map the targets once (the stats map may be a download) and build every query."""
    tmap = map_targets(base, ilvl, targets, data)
    mapped = tmap.mapped
    finished: dict[str, Any] | None = None
    if mapped:
        flat = [f for m in mapped for f in m.filters]
        flat.sort(key=lambda f: f.stat_id.startswith("pseudo."))  # stable: explicit first
        stats = [{"type": "and", "filters": [f.as_json() for f in flat]}]
        finished = _query(base, max(m.min_ilvl for m in mapped), stats)
    partials: list[tuple[str, dict[str, Any]]] = []
    if len(mapped) >= 3:  # with 2 targets, one mod is no base worth paying for
        need = len(mapped) - 1
        group = {
            "type": "count",
            "filters": [m.filters[0].as_json() for m in mapped],
            "value": {"min": need},
        }
        # an item may lack any one mod, so only the second-highest level requirement is safe
        floor = sorted((m.min_ilvl for m in mapped), reverse=True)[1]
        partials.append((f"{need} of {len(mapped)} mods", _query(base, floor, [group])))
    return BuyPlan(finished, tuple(partials), tmap.unmapped, tmap.notes)


def finished_query(
    base: Base, ilvl: int, targets: Sequence[Target], data: CraftData
) -> dict[str, Any]:
    """The finished item: one "and" group of every mapped target (explicit stats first, then
    pseudo ones), nonunique, item level at least what the worst accepted tiers need, cheapest
    first. With no mappable target the stats list is empty (``buy_plan`` returns None then:
    do not run it)."""
    plan = buy_plan(base, ilvl, targets, data)
    return plan.finished if plan.finished is not None else _query(base, 0, [])


def partial_queries(
    base: Base, ilvl: int, targets: Sequence[Target], data: CraftData
) -> list[tuple[str, dict[str, Any]]]:
    """Bases that already have all but one target mod ("2 of 3 mods"): a "count" group with
    min = mapped targets - 1. Only for 3+ mapped targets. A hybrid target counts through its
    first line."""
    return list(buy_plan(base, ilvl, targets, data).partials)


# --------------------------------------------------------------------------- listings


def _price_div(listing: Mapping[str, Any], book: Mapping[str, float]) -> tuple[float, str] | None:
    """(divines, "5 chaos") for an instant-buyout price in a currency the book knows."""
    if listing.get("method") != "psapi" and "fee" not in listing:
        return None
    price = listing.get("price")
    if not isinstance(price, Mapping) or price.get("type") not in _BUYOUT_TYPES:
        return None
    amount = price.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, int | float):
        return None
    amount = float(amount)
    if not math.isfinite(amount) or amount <= 0:
        return None
    currency = str(price.get("currency") or "")
    if not currency:
        return None
    if currency == "divine":
        unit: float | None = 1.0
    else:
        unit = book.get(CURRENCY_NAMES.get(currency, currency))
    if unit is None or unit <= 0:
        return None
    return amount * unit, f"{amount:g} {currency}"


def _mod_line(value: Any) -> str:
    """One mod line: plain text, or the ``{"description": ...}`` object the extended trade
    format uses, with the game's ``[A|B]`` markup stripped."""
    if isinstance(value, Mapping):
        value = value.get("description") or ""
    return strip_markup(str(value))


def _mods_of(item: Mapping[str, Any]) -> list[str]:
    mods: list[str] = []
    for key in ("fracturedMods", "explicitMods", "desecratedMods", "craftedMods"):
        value = item.get(key)
        if isinstance(value, list):
            mods.extend(line for line in map(_mod_line, value) if line)
    return mods


def _item_text(item: Mapping[str, Any], mods: list[str]) -> str:
    head = [str(item.get("name") or ""), str(item.get("baseType") or item.get("typeLine") or "")]
    lines = [h for h in head if h]
    if item.get("ilvl"):
        lines.append(f"Item Level: {item['ilvl']}")
    return "\n".join(lines + mods)


def _to_listing(entry: Mapping[str, Any], book: Mapping[str, float], url: str) -> Listing | None:
    listing = entry.get("listing")
    item = entry.get("item")
    if not isinstance(listing, Mapping) or not isinstance(item, Mapping):
        return None
    priced = _price_div(listing, book)
    if priced is None:
        return None
    div, text = priced
    name = str(item.get("name") or item.get("typeLine") or item.get("baseType") or "item")
    base_type = str(item.get("baseType") or item.get("typeLine") or "")
    if base_type and base_type != name:
        name = f"{name} ({base_type})"
    mods = _mods_of(item)
    return Listing(
        name=name,
        price_div=div,
        price_text=text,
        mods=mods,
        item_text=_item_text(item, mods),
        url=url,
    )


def cheapest_listings(
    client: TradeClient,
    league: str,
    query: dict[str, Any],
    limit: int,
    book: Mapping[str, float],
) -> Listings:
    """The ``limit`` cheapest instant-buyout listings of ``query``, priced in divines.

    Never raises on trade trouble: a refused query, the rate limit or the budget give an empty
    (or shorter) result with a plain-language ``.note``."""
    out = Listings()
    try:
        found = client.search(league, query)
        url = search_url(league, found.id, query)
        # fetch a little more than asked for: unpriced / in-person listings are skipped
        ids = found.result[: max(limit * 2, limit)]
        for start in range(0, len(ids), FETCH_BATCH):
            if len(out) >= limit:
                break
            for entry in client.fetch(ids[start : start + FETCH_BATCH], found.id):
                row = _to_listing(entry, book, url)
                if row is not None:
                    out.append(row)
    except TradeQueryRejected as exc:
        log.info("craft buy query rejected: %s", exc)
        out.note = NOTE_REJECTED
    except TradeRateLimited as exc:
        log.warning("craft buy rate limited: %s", exc)
        out.note = NOTE_LIMIT
    except TradeBudgetExceeded as exc:
        log.warning("craft buy budget used up: %s", exc)
        out.note = NOTE_BUDGET
    except TradeError as exc:
        log.warning("craft buy lookup failed: %s", exc)
        out.note = NOTE_DOWN
    out.sort(key=lambda row: row.price_div)
    del out[limit:]
    return out
