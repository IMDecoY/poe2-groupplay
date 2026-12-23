"""K-5 buy-finished: query shape (securable, no weight groups, category, ilvl), unmapped targets,
partial count groups, listing prices in divines, trade trouble as notes, and the route through
the real module with a mocked trade transport."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from poe2gp import craft_market as cm
from poe2gp.craft_data import CraftData, load_craft_data
from poe2gp.craft_plan import Target
from poe2gp.trade_api import RateLimiter, TradeClient
from poe2gp.trade_stats import StatIndex

FIX = Path(__file__).parent / "fixtures" / "trade"
SEARCH_HEADERS = {
    "x-rate-limit-ip": "5:10:60,15:60:300",
    "x-rate-limit-ip-state": "1:10:0,1:60:0",
}
FETCH_HEADERS = {
    "x-rate-limit-ip": "12:4:10,16:12:300",
    "x-rate-limit-ip-state": "1:4:0,1:12:0",
}
ALL_DAMAGE = Target("AlliesInPresenceAllDamage", "prefix", 2)
REGEN = Target("AlliesInPresenceLifeRegeneration", "suffix", None)
ATK_SPEED = Target("AlliesInPresenceIncreasedAttackSpeed", "suffix", None)
ADDED_COLD = Target("AlliesInPresenceAddedColdDamage", "prefix", 1)
TARGETS = [ALL_DAMAGE, REGEN, ATK_SPEED]
STAT_TEXTS = {
    "explicit": {
        "explicit.stat_dmg": "Allies in your Presence deal #% increased Damage",
        "explicit.stat_regen": "Allies in your Presence Regenerate # Life per second",
        "explicit.stat_aspd": "Allies in your Presence have #% increased Attack Speed",
        "explicit.stat_cold": "Allies in your Presence deal # to # added Attack Cold Damage",
    },
    "pseudo": {"pseudo.stat_fire": "+#% total to Fire Resistance"},
}
BOOK = {"Chaos Orb": 0.02, "Exalted Orb": 0.01}


@pytest.fixture(scope="module")
def data() -> CraftData:
    seed = load_craft_data()
    if seed.empty:
        pytest.skip("craft data seed is empty")
    return seed


@pytest.fixture(autouse=True)
def _index() -> Any:
    groups = [
        {"id": gid, "entries": [{"id": sid, "text": text} for sid, text in entries.items()]}
        for gid, entries in STAT_TEXTS.items()
    ]
    cm.set_stat_index(StatIndex(groups))
    yield
    cm.set_stat_index(None)


@pytest.fixture(autouse=True)
def _fresh_buy_cache() -> None:
    from poe2gp.web import craft_routes

    craft_routes._BUY_CACHE.clear()


@pytest.fixture
def base(data: CraftData) -> Any:
    found = data.base_by_name("Clasped Sceptre")
    assert found is not None
    return found


def _trade_client(
    sent: list[httpx.Request] | None = None,
    on_search: Callable[[dict[str, Any]], httpx.Response | None] | None = None,
    fetch: dict[str, Any] | None = None,
) -> TradeClient:
    search = json.loads((FIX / "search.sanitized.json").read_text())
    fetched = fetch or json.loads((FIX / "fetch.sanitized.json").read_text())

    def handler(request: httpx.Request) -> httpx.Response:
        if sent is not None:
            sent.append(request)
        if request.url.path.startswith("/api/trade2/search/"):
            if on_search is not None:
                custom = on_search(json.loads(request.content))
                if custom is not None:
                    return custom
            return httpx.Response(200, json=search, headers=SEARCH_HEADERS)
        return httpx.Response(200, json=fetched, headers=FETCH_HEADERS)

    return TradeClient(
        httpx.Client(transport=httpx.MockTransport(handler)),
        limiter=RateLimiter(sleep=lambda _s: None),
        sleep=lambda _s: None,
    )


def _worst_level(base: Any, data: CraftData, target: Target) -> int:
    fam = next(
        f for f in data.families_by_side(base, 76)[target.side] if f.type == target.family_type
    )
    tier = next((t for t in fam.tiers if t.tier == target.min_tier), fam.tiers[-1])
    return tier.mod.level


# --------------------------------------------------------------------------- queries


def test_finished_query_shape(base: Any, data: CraftData) -> None:
    query = cm.finished_query(base, 76, TARGETS, data)
    inner = query["query"]
    assert inner["status"] == {"option": "securable"}
    assert query["sort"] == {"price": "asc"}
    groups = inner["stats"]
    assert [g["type"] for g in groups] == ["and"]  # one "and" group, never "weight"
    assert {f["id"] for f in groups[0]["filters"]} == {
        "explicit.stat_dmg",
        "explicit.stat_regen",
        "explicit.stat_aspd",
    }
    type_filters = inner["filters"]["type_filters"]["filters"]
    assert type_filters["category"] == {"option": "weapon.sceptre"}
    assert type_filters["rarity"] == {"option": "nonunique"}
    # the floor is what the worst accepted tiers need (T2 All Damage is level 70), not the
    # craft's own item level
    levels = [_worst_level(base, data, t) for t in TARGETS]
    assert type_filters["ilvl"] == {"min": max(levels)} and max(levels) < 76


def test_no_weight_group_anywhere(base: Any, data: CraftData) -> None:
    queries = [cm.finished_query(base, 76, TARGETS, data)]
    queries += [q for _label, q in cm.partial_queries(base, 76, TARGETS, data)]
    assert queries
    for query in queries:
        assert "weight" not in json.dumps(query)


def test_min_tier_becomes_the_lowest_roll_of_that_tier(base: Any, data: CraftData) -> None:
    fam = next(
        f for f in data.families_by_side(base, 76)["prefix"] if f.type == ALL_DAMAGE.family_type
    )
    tier2 = next(t for t in fam.tiers if t.tier == 2)
    low = float(re.search(r"\((\d+)-", tier2.mod.text).group(1))  # type: ignore[union-attr]
    filters = cm.finished_query(base, 76, TARGETS, data)["query"]["stats"][0]["filters"]
    by_id = {f["id"]: f for f in filters}
    assert by_id["explicit.stat_dmg"]["value"] == {"min": low}
    assert "value" not in by_id["explicit.stat_regen"]  # no tier asked: any roll


def test_two_value_line_is_searched_without_a_floor_and_says_so(base: Any, data: CraftData) -> None:
    mapped = cm.map_targets(base, 76, [ADDED_COLD], data)
    assert mapped.mapped[0].filters[0].minimum is None
    assert any("not filtered" in note for note in mapped.notes)


def test_unmapped_targets_are_reported_not_searched(base: Any, data: CraftData) -> None:
    targets = [*TARGETS, Target("AlliesInPresenceCriticalStrikeChance", "suffix", None)]
    unmapped = cm.unmapped_texts(base, 76, targets, data)
    assert len(unmapped) == 1 and "Critical Hit Chance" in unmapped[0]
    ids = {
        f["id"] for f in cm.finished_query(base, 76, targets, data)["query"]["stats"][0]["filters"]
    }
    assert len(ids) == 3  # the three mapped ones only
    assert cm.unmapped_texts(base, 76, TARGETS, data) == []


def test_unknown_family_is_unmapped(base: Any, data: CraftData) -> None:
    assert cm.unmapped_texts(base, 76, [Target("NoSuchFamily", "prefix", None)], data) == [
        "NoSuchFamily"
    ]


def test_nothing_mapped_gives_an_empty_stats_list(base: Any, data: CraftData) -> None:
    cm.set_stat_index(StatIndex([]))
    query = cm.finished_query(base, 76, TARGETS, data)
    assert query["query"]["stats"] == []
    assert cm.partial_queries(base, 76, TARGETS, data) == []


def test_partial_query_is_a_count_group_one_short(base: Any, data: CraftData) -> None:
    targets = [*TARGETS, ADDED_COLD]
    ((label, query),) = cm.partial_queries(base, 76, targets, data)
    assert label == "3 of 4 mods"
    (group,) = query["query"]["stats"]
    assert group["type"] == "count" and group["value"] == {"min": 3}
    assert len(group["filters"]) == 4
    assert query["query"]["status"] == {"option": "securable"}
    ((label3, q3),) = cm.partial_queries(base, 76, TARGETS, data)
    assert label3 == "2 of 3 mods" and q3["query"]["stats"][0]["value"] == {"min": 2}


def test_no_partial_query_below_three_targets(base: Any, data: CraftData) -> None:
    assert cm.partial_queries(base, 76, TARGETS[:2], data) == []


def test_pseudo_fallback_for_resistance_lines(base: Any, data: CraftData) -> None:
    assert cm._lookup("+#% to Fire Resistance") == "pseudo.stat_fire"
    assert cm._lookup("#% increased Nothing") is None


@pytest.mark.parametrize(
    ("name", "item_class", "category"),
    [
        ("Crucible Tower Shield", "TowerShield", "armour.towershield"),
        ("Blazon Crest Shield", "CrestShield", "armour.crestshield"),
        ("Buckler", "Buckler", "armour.buckler"),
    ],
)
def test_shield_subtypes_map_to_their_trade_category(
    data: CraftData, name: str, item_class: str, category: str
) -> None:
    real = data.base_by_name(name) or next(
        b for b in data.base_index.values() if b.item_class == item_class
    )
    assert real.item_class == item_class and cm.category_for(real) == category
    filters = cm.finished_query(real, 70, [], data)["query"]["filters"]["type_filters"]["filters"]
    assert filters["category"] == {"option": category}


def test_targe_maps_to_armour_targe(data: CraftData) -> None:
    targe = next(b for b in data.base_index.values() if b.item_class == "Targe")
    assert cm.category_for(targe) == "armour.targe"


def test_shield_subtype_falls_back_to_the_attribute_tag(base: Any) -> None:
    odd = type(base)("id", "Odd Shield", "SomeShield", ("str_int_shield", "shield"), 1)
    assert cm.category_for(odd) == "armour.crestshield"
    assert cm.category_for(type(base)("id", "Odd", "SomeShield", ("armour",), 1)) is None


def test_every_category_class_is_a_real_item_class(data: CraftData) -> None:
    assert set(cm.CATEGORY_BY_CLASS) <= set(data.item_classes())


def test_unknown_class_has_no_category_filter(data: CraftData, base: Any) -> None:
    odd = type(base)("id", "Odd Base", "FishingRod", (), 1)
    filters = cm.finished_query(odd, 70, [], data)["query"]["filters"]["type_filters"]["filters"]
    assert "category" not in filters


# --------------------------------------------------------------------------- listings


def test_listing_prices_are_in_divines(base: Any, data: CraftData) -> None:
    query = cm.finished_query(base, 76, TARGETS, data)
    rows = cm.cheapest_listings(_trade_client(), "Conquerors of Wraeclast", query, 5, BOOK)
    assert len(rows) == 2
    assert [round(r.price_div, 4) for r in rows] == [0.1, 0.1]  # 5 chaos at 0.02 div
    assert rows[0].price_text == "5 chaos"
    assert rows[0].name == "Alpha's Howl (Plumed Cap)"
    assert any("Cold Resistance" in mod for mod in rows[0].mods)  # markup stripped
    assert not any("[" in mod for mod in rows[0].mods)
    assert rows[0].url.startswith("https://") and "Conquerors" in rows[0].url
    assert "Plumed Cap" in rows[0].item_text
    assert rows.note == ""


def test_limit_and_cheapest_first(base: Any, data: CraftData) -> None:
    fetched = json.loads((FIX / "fetch.sanitized.json").read_text())
    fetched["result"][0]["listing"]["price"] = {"type": "~b/o", "amount": 3, "currency": "divine"}
    query = cm.finished_query(base, 76, TARGETS, data)
    rows = cm.cheapest_listings(_trade_client(fetch=fetched), "L", query, 1, BOOK)
    assert [round(r.price_div, 2) for r in rows] == [0.1]
    rows = cm.cheapest_listings(_trade_client(fetch=fetched), "L", query, 5, BOOK)
    assert [round(r.price_div, 2) for r in rows] == [0.1, 3.0]


def test_unpriced_in_person_and_unknown_currency_listings_are_skipped(
    base: Any, data: CraftData
) -> None:
    fetched = json.loads((FIX / "fetch.sanitized.json").read_text())
    first, second = fetched["result"]
    del first["listing"]["price"]  # no price
    second["listing"]["method"] = "in_person"  # no psapi, ...
    second["listing"].pop("fee", None)  # ... and no fee
    query = cm.finished_query(base, 76, TARGETS, data)
    assert cm.cheapest_listings(_trade_client(fetch=fetched), "L", query, 5, BOOK) == []
    fetched = json.loads((FIX / "fetch.sanitized.json").read_text())
    for entry in fetched["result"]:
        entry["listing"]["price"]["currency"] = "mystery-coin"
    assert cm.cheapest_listings(_trade_client(fetch=fetched), "L", query, 5, BOOK) == []
    assert cm.cheapest_listings(_trade_client(), "L", query, 5, {}) == []  # book has no chaos


def test_search_is_sent_securable_even_for_a_foreign_status(base: Any, data: CraftData) -> None:
    sent: list[httpx.Request] = []
    query = cm.finished_query(base, 76, TARGETS, data)
    query["query"]["status"] = {"option": "any"}
    cm.cheapest_listings(_trade_client(sent), "L", query, 5, BOOK)
    body = json.loads(next(r for r in sent if "/search/" in r.url.path).content)
    assert body["query"]["status"] == {"option": "securable"}


def test_rejected_query_is_empty_with_a_note(base: Any, data: CraftData) -> None:
    def refuse(_body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": 2, "message": "Query is too complex"}})

    query = cm.finished_query(base, 76, TARGETS, data)
    rows = cm.cheapest_listings(_trade_client(on_search=refuse), "L", query, 5, BOOK)
    assert rows == [] and "refused" in rows.note


def test_rate_limit_is_a_note_not_a_crash(base: Any, data: CraftData) -> None:
    def limited(_body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "1"})

    query = cm.finished_query(base, 76, TARGETS, data)
    rows = cm.cheapest_listings(_trade_client(on_search=limited), "L", query, 5, BOOK)
    assert rows == [] and "rate limiting" in rows.note


def test_server_error_is_a_note(base: Any, data: CraftData) -> None:
    def broken(_body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(500, text="boom")

    query = cm.finished_query(base, 76, TARGETS, data)
    rows = cm.cheapest_listings(_trade_client(on_search=broken), "L", query, 5, BOOK)
    assert rows == [] and "could not be reached" in rows.note


def test_budget_used_up_is_a_note(base: Any, data: CraftData) -> None:
    client = _trade_client()
    client.max_searches = 0  # type: ignore[attr-defined]
    client.searches = 10**6  # type: ignore[attr-defined]
    query = cm.finished_query(base, 76, TARGETS, data)
    rows = cm.cheapest_listings(client, "L", query, 5, BOOK)
    assert rows == [] and rows.note  # whatever the cause, never an exception


def test_listings_work_with_the_adapter_fields(base: Any, data: CraftData) -> None:
    """The route reads name/price_div/price_text/mods/item_text/url off every row."""
    query = cm.finished_query(base, 76, TARGETS, data)
    row = cm.cheapest_listings(_trade_client(), "L", query, 1, BOOK)[0]
    for attr in ("name", "price_div", "price_text", "mods", "item_text", "url"):
        assert hasattr(row, attr)


# --------------------------------------------------------------------------- route


def test_buy_route_runs_the_real_module_over_a_mock_transport(
    member_client: TestClient, data: CraftData, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_craft_methods_ui import SLUG, _save, _setup

    sent: list[httpx.Request] = []
    search = json.loads((FIX / "search.sanitized.json").read_text())
    fetched = json.loads((FIX / "fetch.sanitized.json").read_text())

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.path.startswith("/api/trade2/search/"):
            return httpx.Response(200, json=search, headers=SEARCH_HEADERS)
        return httpx.Response(200, json=fetched, headers=FETCH_HEADERS)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    _setup(member_client, prices={"Chaos Orb": 0.02, "Exalted Orb": 0.01})
    craft_id = _save(member_client)
    resp = member_client.get(f"/l/{SLUG}/crafts/{craft_id}/buy")
    assert resp.status_code == 200, resp.text[:300]
    assert "Finished item" in resp.text and "2 of 3 mods" in resp.text
    assert "Alpha&#39;s Howl" in resp.text or "Alpha's Howl" in resp.text
    assert "0.100 div" in resp.text and "5 chaos" in resp.text
    assert 'href="https://www.pathofexile.com/' in resp.text
    searches = [json.loads(r.content) for r in sent if "/search/" in r.url.path]
    assert len(searches) == 2
    assert all(s["query"]["status"] == {"option": "securable"} for s in searches)
    assert "weight" not in json.dumps(searches)
    assert any(s["query"]["stats"][0]["type"] == "count" for s in searches)
    assert "could not be reached" not in resp.text


def test_buy_route_shows_the_refusal_note_and_unmapped_targets(
    member_client: TestClient, data: CraftData, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_craft_methods_ui import SLUG, _save, _setup

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "Query is too complex"}})

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    partial = {k: v for k, v in STAT_TEXTS["explicit"].items() if k != "explicit.stat_regen"}
    entries = [{"id": sid, "text": text} for sid, text in partial.items()]
    cm.set_stat_index(StatIndex([{"id": "explicit", "entries": entries}]))  # no Regenerate stat
    _setup(member_client, prices={"Chaos Orb": 0.02})
    craft_id = _save(member_client)
    resp = member_client.get(f"/l/{SLUG}/crafts/{craft_id}/buy")
    assert resp.status_code == 200
    assert "refused this search" in resp.text and "No instant-buyout listings" in resp.text
    assert "Not in the search" in resp.text and "Regenerate" in resp.text
    assert "could not be reached" not in resp.text


def test_buy_plan_maps_once_and_skips_the_finished_search_when_nothing_maps(
    base: Any, data: CraftData
) -> None:
    plan = cm.buy_plan(base, 76, TARGETS, data)
    assert plan.finished is not None and plan.finished_complete and not plan.unmapped
    assert [label for label, _q in plan.partials] == ["2 of 3 mods"]
    cm.set_stat_index(StatIndex([]))
    empty = cm.buy_plan(base, 76, TARGETS, data)
    assert empty.finished is None and not empty.finished_complete
    assert len(empty.unmapped) == 3 and empty.partials == ()


def test_unmapped_target_makes_the_finished_search_incomplete(base: Any, data: CraftData) -> None:
    targets = [*TARGETS, Target("AlliesInPresenceCriticalStrikeChance", "suffix", None)]
    plan = cm.buy_plan(base, 76, targets, data)
    assert plan.finished is not None and not plan.finished_complete
    assert len(plan.unmapped) == 1


def test_partial_query_floor_allows_one_missing_mod(base: Any, data: CraftData) -> None:
    plan = cm.buy_plan(base, 76, TARGETS, data)
    levels = sorted((_worst_level(base, data, t) for t in TARGETS), reverse=True)
    partial = plan.partials[0][1]["query"]["filters"]["type_filters"]["filters"]
    assert partial["ilvl"] == {"min": levels[1]}  # an item may lack the highest-level mod


def test_all_elemental_resistance_pseudo_keeps_its_plural() -> None:
    groups = [
        {
            "id": "pseudo",
            "entries": [
                {"id": "pseudo.all", "text": "+#% total to all Elemental Resistances"},
                {"id": "pseudo.cold", "text": "+#% total to Cold Resistance"},
            ],
        }
    ]
    cm.set_stat_index(StatIndex(groups))
    assert cm._lookup("+#% to all Elemental Resistances") == "pseudo.all"
    assert cm._lookup("+#% to Cold Resistance") == "pseudo.cold"


def test_failed_stats_download_is_not_retried_for_a_few_minutes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cm.set_stat_index(None)
    monkeypatch.setattr(cm, "_stats_retry_at", 0.0)
    monkeypatch.setattr(cm.trade_stats, "_INDEX", None)
    tries: list[int] = []

    def boom(_http: Any) -> None:
        tries.append(1)
        raise cm.TradeError("down")

    monkeypatch.setattr(cm.trade_stats, "load_stats", boom)
    assert cm._stat_id("#% increased Damage", "explicit") is None
    assert cm._stat_id("#% increased Damage", "explicit") is None
    assert len(tries) == 1  # the second call is inside the retry window
    monkeypatch.setattr(cm, "_stats_retry_at", 0.0)
    cm._stat_id("#% increased Damage", "explicit")
    assert len(tries) == 2
