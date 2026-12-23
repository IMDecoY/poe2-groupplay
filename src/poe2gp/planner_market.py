"""Market sweep, lever "Replace" (spec 2026-12-22-upgrade-advisor section 4.3).

Per equipped gear slot and socketed jewel: PoB's own trade weights (``trade_weights``, no HTTP)
turned into a count search (GGG rejects weighted-sum searches without a login: "Query is too
complex", measured 2026-12-23, even with one stat), plus category / level / budget /
resistance-safety filters, cheapest first; the top 20 listings fetched, each converted to PoB
item text and evaluated as a swap, so PoB does the ranking the weights would have done.
Every worn unique is also searched by name (other rolls, cheapest first).

The runner (``planner_finder.Runner``) owns budgets, scoring and collection; this module only
builds queries and drives the trade client.
"""

from __future__ import annotations

import copy
import logging
import math
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from . import planner_conditions as conds
from . import planner_costs as costs
from . import planner_value as pv
from . import prices
from .planner_options import Option, Variant
from .pob_engine.types import EngineError, EngineInputError, Swap
from .trade_api import TradeBudgetExceeded, TradeError, TradeQueryRejected, TradeRateLimited

if TYPE_CHECKING:
    from .planner_finder import Runner

log = logging.getLogger(__name__)

LISTINGS_PER_SLOT = 20
UNIQUE_LISTINGS = 10
KEEP_BY_VALUE_PER_DIV = 3
WEIGHT_MODS = 30
COUNT_STATS = 8  # the highest-weighted stats a listing is checked against
COUNT_MIN = 3  # ... of which it must have this many (lowered once if nothing matches)
NOTE_TRADE_REJECTED = "partial: trade refused some searches"
NOTE_TRADE_BUDGET = "partial: trade budget reached"
NOTE_TRADE_DOWN = "partial: trade site unavailable"
NOTE_TRADE_LIMIT = "partial: trade rate limit reached"
_ELEMENTS = (("FireResist", "Fire"), ("ColdResist", "Cold"), ("LightningResist", "Lightning"))


def market_slots(slots: Sequence[str]) -> list[str]:
    """Gear slots and jewel sockets worth searching (no flasks, charms, swap sets)."""
    out = []
    for slot in slots:
        if slot.startswith(("Flask", "Charm", "Arm", "Leg", "Prospero")):
            continue
        if "Swap" in slot or " Set " in slot:
            continue
        out.append(slot)
    return out


def stat_weights(runner: Runner) -> list[dict[str, Any]]:
    """Weights mirroring the value scale (a relative change counts the same everywhere), scaled so
    the largest is 1.

    TotalEHP and the build's own damage; support plans also weigh the buff stats, scaled by
    how much the buffs add to the carry's damage (an approximation of a per-run calibration).
    """
    ctx = runner.ctx
    weights: list[dict[str, Any]] = []
    ehp = ctx.base.ehp
    if ehp > 0:
        weights.append({"stat": "TotalEHP", "weight": pv.W_EHP / ehp})
    if ctx.carry_xml is None and ctx.base.dps:
        weights.append({"stat": "DamageDPS", "weight": pv.W_DPS / ctx.base.dps})
    if ctx.carry_xml is not None and ctx.base_dps_without and ctx.base.dps:
        gain = math.log(ctx.base.dps / ctx.base_dps_without)
        for stat in ("CurseEffectMod", "AuraEffectMod"):
            value = ctx.base_stats.get(stat)
            if isinstance(value, int | float) and value > 0 and gain > 0:
                weights.append({"stat": stat, "weight": pv.W_DPS * gain / value / 100.0})
    if not weights:
        return [{"stat": "TotalEHP", "weight": 1.0}]
    # PoB drops mods whose weighted gain is tiny in absolute terms: only the ratios matter, so
    # scale the largest weight to 1
    top = max(w["weight"] for w in weights)
    return [{"stat": w["stat"], "weight": round(w["weight"] / top, 6)} for w in weights]


def _item_contribution(ctx: Any, slot: str, name: str, stat: str) -> float:
    """What the worn item gives to ``stat`` (rows labelled with its name and slot)."""
    total = 0.0
    for label, value in ctx.base_sources.get(stat, ()):
        text = label.removesuffix(" (all elemental)")
        worn = text == f"Item: {name} ({slot})" or (
            slot.startswith("Jewel") and text == f"Jewel: {name}"
        )
        if worn:
            total += float(value)
    return total


def _pseudo_total(stat_id: Callable[[str, str], str | None], element: str) -> str | None:
    return stat_id(f"+#% total to {element} Resistance", "pseudo")


def res_requirements(
    ctx: Any, slot: str, name: str, stat_id: Callable[[str, str], str | None]
) -> list[dict[str, Any]]:
    """Filters keeping the search from returning items that break a resistance rule, on the
    pseudo "total to <Element> Resistance" (all-elemental mods and every res line counted):

    - an element without a target: the new item must provide at least what the worn one gives
      beyond the overcap (``min``);
    - an element with a target that is met at base: the item may not move the stat further
      than the target's slack (``max`` for ``<=``, ``min`` for ``>=``).
    """
    filters: list[dict[str, Any]] = []
    targets = {t["stat"]: t for t in ctx.targets_norm}
    for key, element in _ELEMENTS:
        have = _item_contribution(ctx, slot, name, key)
        target = targets.get(key)
        sid = _pseudo_total(stat_id, element)
        if not sid:
            continue
        if target is None:
            overcap = ctx.base_stats.get(key + "OverCap") or 0.0
            needed = math.ceil(max(0.0, have - float(overcap)))
            if needed > 0:
                filters.append({"id": sid, "value": {"min": needed}})
            continue
        stat = ctx.base_stats.get(key)
        if not isinstance(stat, int | float):
            continue
        want = float(target["value"])
        if target["op"] == "<=" and stat <= want:
            filters.append({"id": sid, "value": {"max": math.floor(have + (want - stat))}})
        elif target["op"] == ">=" and stat >= want:
            floor = math.ceil(have - (stat - want))
            if floor > 0:
                filters.append({"id": sid, "value": {"min": floor}})
    return filters


def count_group(query_stats: Sequence[Mapping[str, Any]], minimum: int = COUNT_MIN) -> list[dict]:
    """PoB's weighted group as a count group: at least ``minimum`` of the COUNT_STATS stats with
    the highest positive weight (negative weights are left to PoB's evaluation)."""
    weighted: dict[str, float] = {}
    for group in query_stats:
        if group.get("type") != "weight":
            continue
        for f in group.get("filters") or []:
            weight = (f.get("value") or {}).get("weight")
            if isinstance(f.get("id"), str) and isinstance(weight, int | float) and weight > 0:
                weighted[f["id"]] = max(weight, weighted.get(f["id"], 0.0))
    top = sorted(weighted, key=lambda sid: -weighted[sid])[:COUNT_STATS]
    if not top:
        return []
    need = max(1, min(minimum, len(top)))
    return [{"type": "count", "filters": [{"id": sid} for sid in top], "value": {"min": need}}]


def build_query(
    runner: Runner,
    slot: str,
    name: str,
    weights_result: Mapping[str, Any],
    minimum: int = COUNT_MIN,
) -> dict[str, Any]:
    ctx = runner.ctx
    filters = copy.deepcopy(dict(weights_result.get("base_filters") or {}))
    if ctx.level:
        req = filters.setdefault("req_filters", {"filters": {}})
        req.setdefault("filters", {})["lvl"] = {"max": ctx.level}
    exalt = prices.price_by_name(ctx.book, "Exalted Orb")
    if ctx.plan.budget_div is not None and exalt and exalt > 0:
        # PoB's generator leaves the currency out: a named option would drop every listing
        # priced in another currency. Without it the number is in exalted orbs (the exact
        # divine check happens after the fetch).
        trade = filters.setdefault("trade_filters", {"filters": {}})
        trade.setdefault("filters", {})["price"] = {
            "max": math.ceil(ctx.plan.budget_div / exalt * 100) / 100
        }
    stats = count_group(weights_result.get("query_stats") or [], minimum)
    safety = res_requirements(ctx, slot, name, runner.env.stat_id)
    if safety:
        stats.append({"type": "and", "filters": safety})
    return {
        "query": {"status": {"option": "securable"}, "stats": stats, "filters": filters},
        "sort": {"price": "asc"},
    }


def _listing_name(listing: Mapping[str, Any]) -> str:
    item = listing.get("item") or {}
    return str(item.get("name") or item.get("typeLine") or item.get("baseType") or "item")


def evaluate_listings(
    runner: Runner,
    slot: str,
    listings: Sequence[dict[str, Any]],
    *,
    note: str,
    adjust: Callable[[str], str] | None = None,
) -> list[Option]:
    """Convert and score fetched listings as swaps into ``slot`` (runes move over to the new
    item). ``adjust`` may rewrite each converted item text before it is scored."""
    ctx = runner.ctx
    worn = ctx.items.get(slot)
    worn_unique = worn is not None and worn.rarity.upper() == "UNIQUE"
    kept: list[Option] = []
    pairs: list[tuple[dict[str, Any], costs.Cost]] = []
    for listing in listings:
        cost = costs.listing_cost(ctx.conn, ctx.plan.league_id, listing.get("listing") or {})
        if cost is None or cost.div is None:
            continue
        if ctx.plan.budget_div is not None and cost.div > ctx.plan.budget_div:
            continue
        pairs.append((listing, cost))
    for start in range(0, len(pairs), 10):
        chunk = pairs[start : start + 10]
        runner.spend(1)
        texts = runner.engine.item_texts_from_trade([lst for lst, _ in chunk])
        for (listing, cost), text in zip(chunk, texts, strict=True):
            if adjust is not None:
                text = adjust(text)
            if worn is not None and text.strip() == worn.text.strip():
                continue
            name = _listing_name(listing)
            variant = Variant(
                lever="replace",
                slot=slot,
                title=f"{name} in {slot}",
                key=f"replace:{slot}:{listing.get('id')}",
                detail=f"{note}: {cost.note}",
                swaps=[Swap(slot, text, keep_runes=True)],  # runes move to the new item
                meta={
                    "listing_id": listing.get("id"),
                    "item_name": name,
                    "rarity": (listing.get("item") or {}).get("rarity"),
                },
            )
            option = runner.score(variant, cost)
            if option is None:
                continue
            new_rarity = str((listing.get("item") or {}).get("rarity") or "")
            dps = option.breakdown.d_dps
            if (
                worn_unique
                and new_rarity.lower() != "unique"
                and ctx.base.dps is not None
                and (dps is None or dps < 0)
            ):
                continue  # a defining unique is not replaced by a rare that loses damage
            kept.append(option)
    return kept


def _pick(options: list[Option]) -> list[Option]:
    """The 3 best per slot by value per div, plus the best by U."""
    worth = [o for o in options if o.value_u >= pv.MIN_VALUE]
    by_div = sorted(worth, key=lambda o: -pv.value_per_div(o))[:KEEP_BY_VALUE_PER_DIV]
    best = sorted(worth, key=lambda o: -o.value_u)[:1]
    picked: list[Option] = []
    for option in [*by_div, *best]:
        if option not in picked:
            picked.append(option)
    return picked


def sweep(runner: Runner, only: Sequence[str] | None = None) -> None:
    """Run the whole sweep; trade/engine problems end it early with a budget note."""
    ctx, env = runner.ctx, runner.env
    if env.trade is None:
        runner.note("market skipped: trade not available")
        return
    slots = [s for s in market_slots(list(ctx.items)) if only is None or s in only]
    uniques = [
        s
        for s in slots
        if not s.startswith("Jewel")
        and ctx.items[s].rarity.upper() == "UNIQUE"
        and ctx.items[s].name
    ]
    runner.market_total = len(slots) + len(uniques)
    runner.progress("market")
    try:
        for slot in slots:
            runner.check_budget()
            item = ctx.items[slot]
            try:
                runner.spend(1)
                # weigh mods under the run's config, not PoB's default-ON assumptions
                weights = runner.engine.trade_weights(
                    conds.with_config(ctx.xml, ctx.config.overrides),
                    slot,
                    stat_weights(runner),
                    WEIGHT_MODS,
                )
            except (EngineError, EngineInputError) as exc:
                log.info("market: no trade weights for %s (%s)", slot, exc)
                runner.market_done += 1
                continue
            query = build_query(runner, slot, item.name, weights)
            try:
                found = runner.trade_client().search(env.league_name, query)
                if found.total == 0 and _count_min(query) > 1:
                    query = build_query(runner, slot, item.name, weights, _count_min(query) - 1)
                    found = runner.trade_client().search(env.league_name, query)
            except TradeQueryRejected as exc:
                log.warning("market: search for %s refused: %s", slot, exc)
                runner.note(NOTE_TRADE_REJECTED)
                runner.market_done += 1
                continue
            listings = fetch_listings(runner, found, LISTINGS_PER_SLOT)
            options = evaluate_listings(runner, slot, listings, note="market search")
            url = search_page_url(env.league_name, found.id, query)
            for option in _pick(options):
                if option.cost.trade_url is None:
                    option.cost = costs.Cost(
                        option.cost.div, option.cost.kind, option.cost.note, url
                    )
                runner.collect(option)
            runner.market_done += 1
            runner.progress("market")
        for slot in uniques:
            runner.check_budget()
            item = ctx.items[slot]
            query = {
                "query": {"name": item.name, "type": item.base},
                "sort": {"price": "asc"},
            }
            try:
                found = runner.trade_client().search(env.league_name, query)
            except TradeQueryRejected as exc:
                log.warning("market: unique search for %s refused: %s", slot, exc)
                runner.note(NOTE_TRADE_REJECTED)
                runner.market_done += 1
                continue
            listings = fetch_listings(runner, found, UNIQUE_LISTINGS)
            options = evaluate_listings(runner, slot, listings, note="same unique, other roll")
            url = search_page_url(env.league_name, found.id, query)
            for option in _pick(options):
                option.cost = costs.Cost(option.cost.div, option.cost.kind, option.cost.note, url)
                runner.collect(option)
            runner.market_done += 1
            runner.progress("market")
    except TradeBudgetExceeded:
        runner.note(NOTE_TRADE_BUDGET)
    except TradeRateLimited:
        runner.note(NOTE_TRADE_LIMIT)
    except TradeError as exc:
        log.warning("market sweep stopped: %s", exc)
        runner.note(NOTE_TRADE_DOWN)


def _count_min(query: Mapping[str, Any]) -> int:
    for group in query.get("query", {}).get("stats", []):
        if group.get("type") == "count":
            return int(group.get("value", {}).get("min", 0))
    return 0


def fetch_listings(runner: Runner, found: Any, limit: int) -> list[dict[str, Any]]:
    """The first ``limit`` listings of a search (fetched 10 at a time)."""
    ids = list(found.result[:limit])
    listings: list[dict[str, Any]] = []
    for start in range(0, len(ids), 10):
        listings.extend(runner.trade_client().fetch(ids[start : start + 10], found.id))
    return listings


def search_page_url(league_name: str, search_id: str, query: Mapping[str, Any]) -> str:
    from .trade_api import search_url

    return search_url(league_name, search_id, query)
