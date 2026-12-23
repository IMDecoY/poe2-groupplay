"""K-7 craft UI: method table, label badges + legend, steps with game text, assumptions box,
htmx buy partial (mocked craft_market), shared item card, permissions."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from poe2gp import db
from poe2gp.craft_data import CraftData, load_craft_data

SLUG = "craftleague"
ITEMS = Path(__file__).parent / "fixtures" / "craft" / "items"
TARGETS = [
    ("target", "prefix|AlliesInPresenceAllDamage"),
    ("target", "suffix|AlliesInPresenceLifeRegeneration"),
    ("target", "suffix|AlliesInPresenceIncreasedAttackSpeed"),
]
PRICES = {
    "Orb of Transmutation": 0.001,
    "Orb of Alchemy": 0.003,
    "Regal Orb": 0.01,
    "Exalted Orb": 0.01,
    "Chaos Orb": 0.02,
    "Orb of Annulment": 0.5,
    "Fracturing Orb": 2.6,
    "Preserved Jawbone": 0.05,
    "Perfect Essence of Command": 1.0,
    "Omen of Sinistral Exaltation": 0.5,
    "Omen of Dextral Exaltation": 0.5,
    "Omen of Sinistral Annulment": 1.0,
    "Omen of Dextral Annulment": 1.0,
    "Omen of Sinistral Erasure": 0.3,
    "Omen of Dextral Erasure": 0.3,
    "Omen of Whittling": 0.3,
    "Omen of Abyssal Echoes": 2.0,
    "Omen of Sinistral Necromancy": 0.5,
    "Omen of Dextral Necromancy": 0.5,
    "Omen of Sinistral Alchemy": 0.1,
    "Omen of Dextral Alchemy": 0.1,
    "Omen of Sinistral Crystallisation": 0.5,
    "Omen of Dextral Crystallisation": 0.5,
}
ICON = "https://web.poecdn.com/gen/image/exalted.png"


@pytest.fixture(autouse=True)
def _fresh_caches() -> None:
    from poe2gp.web import craft_routes

    craft_routes._SUMMARY_CACHE.clear()
    craft_routes._METHODS_CACHE.clear()
    craft_routes._BUY_CACHE.clear()


@pytest.fixture(scope="module")
def seed() -> CraftData:
    data = load_craft_data()
    if data.empty:
        pytest.skip("craft data seed is empty")
    return data


def _conn(client: TestClient):  # type: ignore[no-untyped-def]
    return db.connect(client.app.state.settings.db_path)  # type: ignore[attr-defined]


def _setup(client: TestClient, prices: dict[str, float] | None = None) -> int:
    conn = _conn(client)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?,?,?,?,?)",
            (SLUG, "Craft League", "current", "CraftLeague", "CraftTrade"),
        )
        league_id = int(cur.lastrowid or 0)
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        for name, value in (PRICES if prices is None else prices).items():
            image = ICON if name == "Exalted Orb" else None
            conn.execute(
                "INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at, image)"
                " VALUES (?,?,?,?,?,?)",
                (league_id, name.lower().replace(" ", "-"), name, value, stamp, image),
            )
        return league_id
    finally:
        conn.close()


def _post(client: TestClient, path: str, data: list[tuple[str, str]]):  # type: ignore[no-untyped-def]
    payload = [*data, ("csrf_token", client.csrf_token)]  # type: ignore[attr-defined]
    fields: dict[str, list[str]] = {}
    for key, value in payload:
        fields.setdefault(key, []).append(value)
    return client.post(path, data=fields, follow_redirects=False)


def _save(client: TestClient) -> int:
    resp = _post(
        client,
        f"/l/{SLUG}/crafts",
        [("title", "Entropy"), ("base", "Clasped Sceptre"), ("ilvl", "76"), *TARGETS],
    )
    assert resp.status_code == 303, resp.text[:300]
    match = re.search(r"/crafts/(\d+)$", resp.headers["location"])
    assert match
    return int(match.group(1))


def _methods(client: TestClient, craft_id: int, m: str = "") -> str:
    suffix = f"?m={m}" if m else ""
    resp = client.get(f"/l/{SLUG}/crafts/{craft_id}/methods{suffix}")
    assert resp.status_code == 200, resp.text[:300]
    return resp.text


class _Listing(SimpleNamespace):
    pass


def _fake_market(
    calls: list[str], *, fail: bool = False, unmapped: tuple[str, ...] = (), no_filter: bool = False
) -> SimpleNamespace:
    def buy_plan(base, ilvl, targets, data):  # type: ignore[no-untyped-def]
        calls.append("plan")
        finished = None if no_filter else {"q": "finished"}
        return SimpleNamespace(
            finished=finished,
            partials=(("2 of 3 mods", {"q": "partial"}),),
            unmapped=unmapped,
            finished_complete=finished is not None and not unmapped,
        )

    def cheapest_listings(client, league, query, limit, book):  # type: ignore[no-untyped-def]
        calls.append(f"search:{league}:{query['q']}")
        if fail:
            raise RuntimeError("trade down")
        price = 400.0 if query["q"] == "finished" else 3.0
        return [
            _Listing(
                name="Entropy Crusher",
                price_div=price,
                price_text=f"{price:g} divine",
                mods=["Allies in your Presence have 13% increased Attack Speed"],
                item_text="",
                url="https://www.pathofexile.com/trade2/search/poe2/CraftTrade/abc123",
            )
        ]

    return SimpleNamespace(buy_plan=buy_plan, cheapest_listings=cheapest_listings)


# --------------------------------------------------------------------------- page + partials


def test_detail_page_defers_the_slow_parts_to_htmx(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert f'hx-get="/l/{SLUG}/crafts/{craft_id}/methods"' in page
    assert f'hx-get="/l/{SLUG}/crafts/{craft_id}/buy"' in page
    assert page.count('hx-trigger="load') == 2
    assert "Comparing methods" in page and "Searching the trade site" in page  # loading states
    assert 'data-testid="methods-table"' not in page  # nothing computed in the page render
    # the target item is the site's shared item card
    assert 'role="tooltip"' in page and "wanted modifiers" in page


def test_method_table_badges_legend_and_recommendation(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client)
    text = _methods(member_client, _save(member_client))
    assert 'data-testid="methods-table"' in text
    assert text.count('data-testid="recommended"') == 1
    for head in ("Method", "Chance", "Expected cost", "p90", "Rules"):
        assert head in text
    # legend lists all five labels with their meaning
    legend = text.split('data-testid="label-legend"')[1].split("</dl>")[0]
    for label in ("GAME", "CONFIRMED", "LIKELY", "UNVERIFIED", "CONFLICT"):
        assert f"lab-{label}" in legend
    assert "the game&#39;s own item text says so" in legend
    # rows carry badges; desecration uses the unverified 3-option reveal
    rows = {
        m.group(1): m.group(0)
        for m in re.finditer(r'<tr class="m-row[^>]*data-method="([^"]+)".*?</tr>', text, re.S)
    }
    assert {"alchemy_chaos", "desecration", "forgemark"} <= set(rows)
    assert (
        "lab-UNVERIFIED" in rows["desecration"] and "uses unverified rules" in rows["desecration"]
    )
    assert "lab-GAME" in rows["alchemy_chaos"]
    # costs in divines with the exalted equivalent, p90 beside the mean
    assert re.search(r"<b>[\d.]+ div</b> <span class=\"muted\">/ [\d.]+ ex</span>", text)
    # currency icons from the price cache
    assert f'src="{ICON}"' in text


def test_price_unknown_methods_and_forgemark_rank_after_priced(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client)
    text = _methods(member_client, _save(member_client))
    order = re.findall(r'data-method="([^"]+)"', text)
    assert "forgemark" in order
    fm = re.search(r'<tr class="m-row[^>]*data-method="forgemark".*?</tr>', text, re.S)
    assert fm and 'data-testid="price-unknown"' in fm.group(0) and "fractured result" in fm.group(0)
    unknown = [
        k
        for k in order
        if 'data-testid="price-unknown"'
        in re.search(rf'data-method="{k}".*?</tr>', text, re.S).group(0)  # type: ignore[union-attr]
    ]
    assert order[len(order) - len(unknown) :] == unknown  # unknown prices come last


def test_selected_method_steps_show_game_text_and_markers(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    text = html.unescape(_methods(member_client, craft_id, "forgemark"))
    steps = text.split('data-testid="method-steps"')[1]
    assert "a miss ruins the item" in steps and "fractured result" in steps
    assert 'role="tooltip"' in steps and "Chance per use" in steps and "Expected uses" in steps
    assert "in place of a modifier of your choice" in steps  # the Forgemark game text
    assert "Augments a Rare item with a new random modifier" in steps  # the Exalted Orb text
    # the omen texts on a side-omen method equal the data text
    alch = html.unescape(_methods(member_client, craft_id, "alchemy_chaos"))
    assert "While this item is active in your inventory" in alch
    # an unknown method key falls back to the recommended one
    assert 'data-testid="method-steps"' in _methods(member_client, craft_id, "nope")


def test_assumptions_box(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    text = _methods(member_client, _save(member_client))
    box = html.unescape(text.split('data-testid="assumptions"')[1].split("</aside>")[0])
    assert "equally likely" in box and "no modifier weights" in box.replace("publishes ", "")
    assert "Quality per currency use is unknown" in box
    assert "Forgemark materials have no market price" in box
    assert "pool rule label LIKELY" in box and "sampling noise" in box
    assert f"Craft data version {seed.version}" in box


def test_unpriced_book_reads_price_unknown_everywhere(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client, prices={})
    text = _methods(member_client, _save(member_client))
    assert text.count('data-testid="price-unknown"') >= 3
    assert 'data-testid="recommended"' not in text  # nothing priced: no recommendation


# --------------------------------------------------------------------------- buy-finished


def test_buy_partial_lists_cached_listings_and_feeds_the_table(
    member_client: TestClient, seed: CraftData, monkeypatch: pytest.MonkeyPatch
) -> None:
    from poe2gp.web import craft_routes

    calls: list[str] = []
    monkeypatch.setattr(craft_routes, "_market", lambda: _fake_market(calls))
    _setup(member_client)
    craft_id = _save(member_client)
    first = member_client.get(f"/l/{SLUG}/crafts/{craft_id}/buy")
    assert first.status_code == 200 and first.headers.get("HX-Trigger") == "buy-loaded"
    assert "Finished item" in first.text and "2 of 3 mods" in first.text
    assert "Entropy Crusher" in first.text and "400.00 div" in first.text
    assert 'href="https://www.pathofexile.com/trade2/search/poe2/CraftTrade/abc123"' in first.text
    assert 'rel="noopener noreferrer"' in first.text
    assert any(c == "search:CraftTrade:finished" for c in calls)
    n = len(calls)
    again = member_client.get(f"/l/{SLUG}/crafts/{craft_id}/buy")
    assert again.status_code == 200 and "Entropy Crusher" in again.text
    assert len(calls) == n  # cached per craft: no second trade round trip
    assert "HX-Trigger" not in again.headers
    # the listings are methods in the comparison, with their trade link, and refresh on the event
    table = _methods(member_client, craft_id)
    assert 'hx-trigger="buy-loaded from:body"' in table
    # only the complete finished listing is a method; "2 of 3 mods" needs more crafting
    assert "Finished item: Entropy Crusher" in table and "open on trade" in table
    assert "2 of 3 mods: Entropy Crusher" not in table
    assert 'data-testid="not-ranked"' in first.text  # the panel says why it is not ranked
    assert 'data-method="buy:2 of 3 mods' not in table


def test_buy_partial_skips_the_finished_search_when_nothing_maps(
    member_client: TestClient, seed: CraftData, monkeypatch: pytest.MonkeyPatch
) -> None:
    from poe2gp.web import craft_routes

    calls: list[str] = []
    monkeypatch.setattr(craft_routes, "_market", lambda: _fake_market(calls, no_filter=True))
    _setup(member_client)
    craft_id = _save(member_client)
    resp = member_client.get(f"/l/{SLUG}/crafts/{craft_id}/buy")
    assert resp.status_code == 200 and "finished-item search was skipped" in resp.text
    assert "search:CraftTrade:finished" not in calls  # no junk "finished" search


def test_unmapped_targets_make_finished_listings_unranked(
    member_client: TestClient, seed: CraftData, monkeypatch: pytest.MonkeyPatch
) -> None:
    from poe2gp.web import craft_routes

    calls: list[str] = []
    monkeypatch.setattr(
        craft_routes, "_market", lambda: _fake_market(calls, unmapped=("Some Mod text",))
    )
    _setup(member_client)
    craft_id = _save(member_client)
    panel = member_client.get(f"/l/{SLUG}/crafts/{craft_id}/buy")
    assert "Not in the search" in panel.text and "Some Mod text" in panel.text
    assert 'data-testid="not-ranked"' in panel.text
    table = _methods(member_client, craft_id)
    assert "Entropy Crusher" not in table  # shown in the panel, never ranked as finished


def test_concurrent_buy_loads_share_one_lookup(
    member_client: TestClient, seed: CraftData, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time as time_mod

    from poe2gp.web import craft_routes

    calls: list[str] = []
    market = _fake_market(calls)
    slow = market.cheapest_listings

    def slow_search(*args, **kwargs):  # type: ignore[no-untyped-def]
        time_mod.sleep(0.15)
        return slow(*args, **kwargs)

    market.cheapest_listings = slow_search
    monkeypatch.setattr(craft_routes, "_market", lambda: market)
    _setup(member_client)
    craft_id = _save(member_client)
    results: list[int] = []

    def load() -> None:
        results.append(member_client.get(f"/l/{SLUG}/crafts/{craft_id}/buy").status_code)

    threads = [threading.Thread(target=load) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [200, 200, 200]
    assert calls.count("plan") == 1  # single flight: the others read the cache


def test_buy_partial_failure_is_a_message_not_an_error(
    member_client: TestClient, seed: CraftData, monkeypatch: pytest.MonkeyPatch
) -> None:
    from poe2gp.web import craft_routes

    calls: list[str] = []
    monkeypatch.setattr(craft_routes, "_market", lambda: _fake_market(calls, fail=True))
    _setup(member_client)
    craft_id = _save(member_client)
    resp = member_client.get(f"/l/{SLUG}/crafts/{craft_id}/buy")
    assert resp.status_code == 200 and "could not be reached" in resp.text
    assert "HX-Trigger" not in resp.headers
    member_client.get(f"/l/{SLUG}/crafts/{craft_id}/buy")
    assert len([c for c in calls if c.startswith("search")]) >= 2  # failures are not cached


def test_buy_partial_without_market_module(
    member_client: TestClient, seed: CraftData, monkeypatch: pytest.MonkeyPatch
) -> None:
    from poe2gp.web import craft_routes

    monkeypatch.setattr(craft_routes, "_market", lambda: None)
    _setup(member_client)
    craft_id = _save(member_client)
    resp = member_client.get(f"/l/{SLUG}/crafts/{craft_id}/buy")
    assert resp.status_code == 200 and "not available" in resp.text


# --------------------------------------------------------------------------- next step + access


def test_next_step_view_shows_labels_and_omen_game_text(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client)
    craft_id = _save_full(member_client)
    resp = _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps/other",
        [
            ("currency", "Chaos Orb"),
            ("qty", "1"),
            ("attempts", "1"),
            ("item_text", (ITEMS / "entropy_1_start.txt").read_text(encoding="utf-8")),
        ],
    )
    assert resp.status_code == 303
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "Next step" in page and "Current item" in page
    assert re.search(r'class="lab lab-GAME"', page)  # rule labels on the action
    assert 'data-testid="omen-text"' in page
    shown = html.unescape(page.split('data-testid="omen-text"')[1].split("</span>")[0])
    data_text = " ".join(
        re.sub(
            r"\[[^|\]]*\|([^\]]*)\]|\[([^\]]*)\]",
            lambda m: m.group(1) or m.group(2),
            seed.currencies["Omen of Sinistral Crystallisation"],
        ).split()
    )
    assert data_text in shown
    # methods are planned from the pasted item
    assert "Perfect Essence of Command" in _methods(member_client, craft_id)


def _save_full(client: TestClient) -> int:
    targets = [
        ("target", "prefix|AlliesInPresenceAllDamage"),
        ("target", "prefix|LocalIncreasedSpiritPercent"),
        ("target", "prefix|LocalIncreasedSpiritAndMana"),
        ("target", "suffix|EssenceAuraEffect"),
        ("target", "suffix|AlliesInPresenceLifeRegeneration"),
        ("target", "suffix|AlliesInPresenceIncreasedAttackSpeed"),
    ]
    resp = _post(
        client,
        f"/l/{SLUG}/crafts",
        [("title", "Entropy"), ("base", "Clasped Sceptre"), ("ilvl", "76"), *targets],
    )
    return int(re.search(r"/crafts/(\d+)$", resp.headers["location"]).group(1))  # type: ignore[union-attr]


def test_partials_need_login_and_the_right_league(
    client: TestClient, member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    for tail in ("methods", "buy"):
        path = f"/l/{SLUG}/crafts/{craft_id}/{tail}"
        assert member_client.get(path).status_code == 200
        guest = client.get(path, follow_redirects=False)
        assert guest.status_code in (302, 303) and "/login" in guest.headers["location"]
        missing = member_client.get(f"/l/{SLUG}/crafts/99999/{tail}")
        assert missing.status_code == 404


def test_other_members_can_read_but_nobody_can_post_to_the_partials(
    member_client: TestClient, admin_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    assert admin_client.get(f"/l/{SLUG}/crafts/{craft_id}/methods").status_code == 200
    for tail in ("methods", "buy"):
        resp = member_client.post(f"/l/{SLUG}/crafts/{craft_id}/{tail}", follow_redirects=False)
        assert resp.status_code == 405


def test_done_craft_has_no_comparison(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    resp = _post(member_client, f"/l/{SLUG}/crafts/{craft_id}/status", [("status", "done")])
    assert resp.status_code == 303
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert f"/crafts/{craft_id}/methods" not in page and f"/crafts/{craft_id}/buy" not in page
