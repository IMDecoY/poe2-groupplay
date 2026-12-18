"""Craft UI rework (spec U1-U4): list, item builder, craft path, other step, suggestions."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from poe2gp import craft_plan, crafts, db
from poe2gp.craft_data import CraftData, load_craft_data
from poe2gp.craft_plan import Target

SLUG = "craftleague"
ITEMS = Path(__file__).parent / "fixtures" / "craft" / "items"
STATIC = Path(__file__).parents[1] / "src" / "poe2gp" / "static"
TARGETS = [
    ("target", "prefix|AlliesInPresenceAllDamage"),
    ("target", "prefix|LocalIncreasedSpiritPercent"),
    ("target", "prefix|LocalIncreasedSpiritAndMana"),
    ("target", "suffix|EssenceAuraEffect"),
    ("target", "suffix|AlliesInPresenceLifeRegeneration"),
    ("target", "suffix|AlliesInPresenceIncreasedAttackSpeed"),
]
TARGET_OBJS = [Target(v.split("|")[1], v.split("|")[0]) for _, v in TARGETS]
PRICES = {"Exalted Orb": 0.02, "Chaos Orb": 0.1}
UNIT = 0.01  # price of every currency on the route in the path tests


@pytest.fixture(autouse=True)
def _fresh_card_cache() -> None:
    """Card estimates are cached per (craft id, update time, ...): ids repeat across test DBs."""
    from poe2gp.web import craft_routes

    craft_routes._SUMMARY_CACHE.clear()


@pytest.fixture(scope="module")
def seed() -> CraftData:
    data = load_craft_data()
    if data.empty:
        pytest.skip("craft data seed is empty")
    return data


def _item(name: str) -> str:
    return (ITEMS / name).read_text(encoding="utf-8")


def _conn(client: TestClient):  # type: ignore[no-untyped-def]
    return db.connect(client.app.state.settings.db_path)  # type: ignore[attr-defined]


def _setup(client: TestClient, seed: CraftData | None = None, *, route_prices: bool = False) -> int:
    """League + prices; with ``route_prices`` every currency on the test route costs UNIT."""
    prices = dict(PRICES)
    if route_prices and seed is not None:
        base = seed.base_by_name("Clasped Sceptre")
        assert base is not None
        for a in craft_plan.route(base, 76, TARGET_OBJS, {}, seed):
            prices.update({c.name: UNIT for c in a.currencies})
            if a.omen:
                prices[a.omen] = UNIT
        prices["Exalted Orb"] = UNIT
    conn = _conn(client)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?,?,?,?,?)",
            (SLUG, "Craft League", "current", "CraftLeague", "CraftTrade"),
        )
        league_id = int(cur.lastrowid or 0)
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        for name, value in prices.items():
            conn.execute(
                "INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at)"
                " VALUES (?,?,?,?,?)",
                (league_id, name.lower().replace(" ", "-"), name, value, stamp),
            )
        return league_id
    finally:
        conn.close()


def _post(client: TestClient, path: str, data: object, *, csrf: bool = True):  # type: ignore[no-untyped-def]
    payload = list(data.items()) if isinstance(data, dict) else list(data)  # type: ignore[attr-defined]
    if csrf:
        payload.append(("csrf_token", client.csrf_token))  # type: ignore[attr-defined]
    fields: dict[str, list[str]] = {}
    for key, value in payload:
        fields.setdefault(key, []).append(value)
    return client.post(path, data=fields, follow_redirects=False)


def _save(client: TestClient, title: str = "Entropy", **extra: str) -> int:
    resp = _post(
        client,
        f"/l/{SLUG}/crafts",
        [("title", title), ("base", "Clasped Sceptre"), ("ilvl", "76"), *TARGETS, *extra.items()],
    )
    assert resp.status_code == 303, resp.text[:300]
    match = re.search(r"/crafts/(\d+)$", resp.headers["location"])
    assert match
    return int(match.group(1))


def _craft(client: TestClient, craft_id: int) -> crafts.Craft:
    conn = _conn(client)
    try:
        craft = crafts.get_craft(conn, craft_id)
        assert craft is not None
        return craft
    finally:
        conn.close()


def _steps(client: TestClient, craft_id: int) -> list[crafts.CraftStep]:
    conn = _conn(client)
    try:
        return crafts.list_steps(conn, craft_id)
    finally:
        conn.close()


def _user_id(client: TestClient, name: str = "pal") -> int:
    conn = _conn(client)
    try:
        return int(conn.execute("SELECT id FROM users WHERE username = ?", (name,)).fetchone()[0])
    finally:
        conn.close()


# --------------------------------------------------------------------------- access


def test_craft_pages_render_and_guests(
    client: TestClient, member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client, seed)
    craft_id = _save(member_client)
    paths = [f"/l/{SLUG}/craft", f"/l/{SLUG}/craft/new", f"/l/{SLUG}/crafts/{craft_id}"]
    for path in paths:
        assert member_client.get(path).status_code == 200
        guest = client.get(path, follow_redirects=False)
        assert guest.status_code in (302, 303) and "/login" in guest.headers["location"]
    for path in (f"/l/{SLUG}/craft/new?tab=paste", f"/l/{SLUG}/craft/new?base=Clasped+Sceptre"):
        page = member_client.get(path)
        assert page.status_code == 200
        assert 'name="viewport"' in page.text  # phone layout hook from base.html
    assert "max-width: 720px" in (STATIC / "craft.css").read_text()


def test_crafts_redirects_to_list(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed)
    resp = member_client.get(f"/l/{SLUG}/crafts", follow_redirects=False)
    assert resp.status_code in (301, 302, 303, 307, 308)
    assert resp.headers["location"] == f"/l/{SLUG}/craft"


def test_old_forms_are_gone(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed)
    craft_id = _save(member_client)
    assert _post(member_client, f"/l/{SLUG}/craft/plan", TARGETS).status_code in (404, 405)
    assert _post(member_client, f"/l/{SLUG}/craft/prices", {}).status_code == 404
    for url in (
        f"/l/{SLUG}/craft",
        f"/l/{SLUG}/craft/new",
        f"/l/{SLUG}/craft/new?base=Clasped+Sceptre",
        f"/l/{SLUG}/crafts/{craft_id}",
    ):
        text = member_client.get(url).text
        for leftover in (
            "Plan the route",
            "Refresh prices",
            "free_currencies",
            "Log a step",
            "Own currencies",
            'name="price',
        ):
            assert leftover not in text, (url, leftover)


# --------------------------------------------------------------------------- list


def test_list_tabs_and_status_groups(
    member_client: TestClient, admin_client: TestClient, seed: CraftData
) -> None:
    league_id = _setup(member_client, seed)
    me = _user_id(member_client)
    conn = _conn(member_client)
    try:
        admin = int(conn.execute("SELECT id FROM users WHERE is_admin = 1").fetchone()[0])
        for title, status, uid in (
            ("Mine crafting", "crafting", me),
            ("Mine planned", "planned", me),
            ("Mine done", "done", me),
            ("Mine abandoned", "abandoned", me),
            ("Admin planned", "planned", admin),
        ):
            crafts.create_craft(
                conn,
                league_id=league_id,
                user_id=uid,
                title=title,
                base_name="Clasped Sceptre",
                item_class="Sceptre",
                ilvl=76,
                targets=[{"family_type": "AlliesInPresenceAllDamage", "side": "prefix"}],
                status=status,
            )
    finally:
        conn.close()
    mine = member_client.get(f"/l/{SLUG}/craft").text
    assert ">My list</a>" in mine and ">Group</a>" in mine and "New item" in mine
    for title in ("Mine crafting", "Mine planned", "Mine done", "Mine abandoned"):
        assert title in mine
    assert "Admin planned" not in mine
    assert mine.index("Mine crafting") < mine.index("Mine planned") < mine.index("Mine done")
    assert '<details class="cl-group cl-abandoned">' in mine  # abandoned is collapsed
    assert 'class="item-card' in mine  # item-card look
    assert "estimate, equal mod odds" in mine or "equal mod odds" in mine
    group = member_client.get(f"/l/{SLUG}/craft?tab=group").text
    assert "Admin planned" in group and "Mine planned" in group
    assert group.count("item level 76") >= 5


def test_list_card_shows_estimate_and_at_least(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed, route_prices=True)
    _save(member_client)
    page = member_client.get(f"/l/{SLUG}/craft").text
    card = re.search(r'data-testid="card-estimate"[^>]*>(.*?)equal mod odds', page, re.S)
    assert card and "at least" in card.group(1) and "div" in card.group(1) and "ex" in card.group(1)
    assert "Allies in your Presence" in page  # wanted mods by name
    assert "planned" in page


# --------------------------------------------------------------------------- builder


def test_builder_search_and_picker(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed)
    page = member_client.get(f"/l/{SLUG}/craft/new").text
    assert 'name="q"' in page and 'name="item_class"' in page and 'id="ilvl"' in page
    assert "Type a base name" in page
    found = member_client.get(f"/l/{SLUG}/craft/bases?q=clasped").text
    assert "Clasped Sceptre" in found and "hx-get" in found
    by_class = member_client.get(f"/l/{SLUG}/craft/bases?item_class=Sceptre").text
    assert "Clasped Sceptre" in by_class
    assert "No base matches" in member_client.get(f"/l/{SLUG}/craft/bases?q=zzzzqq").text
    picked = member_client.get(f"/l/{SLUG}/craft/new?base=Clasped+Sceptre&ilvl=76").text
    assert "prefixes 0/3, suffixes 0/3" in picked
    assert 'class="tier-chip' in picked and "essence only" in picked
    assert "Save to my list" in picked and 'name="title"' in picked
    low = member_client.get(f"/l/{SLUG}/craft/pool?base=Clasped+Sceptre&ilvl=76").text
    assert "needs ilvl 82" in low and "tier-locked" in low
    empty = member_client.get(f"/l/{SLUG}/craft/pool?base=Nope&ilvl=76").text
    assert "Pick a base above" in empty


def test_picker_keeps_selection_counter_and_blocks(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client, seed)
    url = (
        f"/l/{SLUG}/craft/pool?base=Clasped+Sceptre&ilvl=82"
        "&target=prefix|AlliesInPresenceAllDamage&min__prefix|AlliesInPresenceAllDamage=2"
        "&target=prefix|LocalIncreasedSpiritPercent&target=prefix|LocalIncreasedSpiritAndMana"
    )
    page = member_client.get(url).text
    assert "prefixes 3/3, suffixes 0/3" in page
    assert 'value="prefix|AlliesInPresenceAllDamage" checked' in page
    assert re.search(r'<option value="2" selected>T2 or better', page)
    assert "prefix slots full (3/3)" in page  # the other prefixes are greyed out
    assert "fam-blocked" in page


def test_builder_save_creates_planned_craft_and_redirects(
    member_client: TestClient, seed: CraftData
) -> None:
    league_id = _setup(member_client, seed)
    assert _post(member_client, f"/l/{SLUG}/crafts", TARGETS, csrf=False).status_code == 403
    craft_id = _save(member_client, "")  # title optional
    craft = _craft(member_client, craft_id)
    assert craft.status == "planned" and craft.source == "user" and craft.league_id == league_id
    assert craft.title == "Clasped Sceptre" and len(craft.targets) == 6
    assert _steps(member_client, craft_id) == []
    listed = member_client.get(f"/l/{SLUG}/craft").text
    assert "Clasped Sceptre" in listed and f"/crafts/{craft_id}" in listed
    resp = _post(member_client, f"/l/{SLUG}/crafts", [("base", "Clasped Sceptre"), ("ilvl", "76")])
    assert resp.status_code == 422 and "Tick at least one" in resp.text
    resp = _post(member_client, f"/l/{SLUG}/crafts", [("base", "Nope"), ("ilvl", "76"), *TARGETS])
    assert resp.status_code == 422 and "Pick a base" in resp.text
    resp = _post(member_client, f"/l/{SLUG}/crafts", [("base", "Clasped Sceptre"), ("ilvl", "x")])
    assert resp.status_code == 422


def test_paste_tab_prefills_and_saves_with_start_state(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client, seed)
    form = f"/l/{SLUG}/craft/paste"
    read = _post(member_client, form, [("text", _item("entropy_1_start.txt"))])
    assert read.status_code == 200
    assert read.text.count('class="ic-mod"') >= 3  # the item card
    assert "checked" in read.text and 'textarea name="item_text" hidden' in read.text
    bad = _post(member_client, form, [("text", "not an item")])
    assert bad.status_code == 422
    assert _post(member_client, form, [("text", "x")], csrf=False).status_code == 403
    craft_id = _save(member_client, "From item", item_text=_item("entropy_1_start.txt"))
    craft = _craft(member_client, craft_id)
    assert craft.status == "planned"  # the starting snapshot does not make it "crafting"
    steps = _steps(member_client, craft_id)
    assert len(steps) == 1 and steps[0].item_text and steps[0].cost_div == 0.0
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "Current item" in page and "Next step" in page  # planned from the pasted state


# --------------------------------------------------------------------------- path


def test_path_page_labels_totals_and_running_total(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client, seed, route_prices=True)
    craft_id = _save(member_client)
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "Craft path" in page and 'class="timeline"' in page
    assert page.count('class="tl-step') >= 5
    assert "estimate, equal mod odds" in page
    total = re.search(r'data-testid="plan-total".*?</p>', page, re.S)
    assert total and "at least" in total.group(0)  # some steps have unknown odds
    assert "Running total" in page and "at least" in page
    assert "certain" in page or "choice" in page
    assert re.search(r'~\d+\s*<span class="est">estimate, equal mod odds', page)  # tries
    assert "per try only" in page  # unknown step: cost per try only
    assert 'data-testid="running-total"' in page and "Spent so far" in page
    assert "Mark craft done" in page and "Abandon" in page and "paste" in page.lower()
    first = re.search(r'name="attempts" min="1" max="1000" value="(\d+)"', page)
    assert first and first.group(1) == "1"  # unknown/certain steps default to one attempt


def test_log_path_step_cost_and_status_flip(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed, route_prices=True)
    craft_id = _save(member_client)
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    title = re.search(
        r'name="step_index" value="2">\s*<input type="hidden" name="title" value="([^"]*)"', page
    )
    assert title
    import html

    assert _craft(member_client, craft_id).status == "planned"
    resp = _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps",
        [("step_index", "2"), ("title", html.unescape(title.group(1))), ("attempts", "5")],
    )
    assert resp.status_code == 303
    craft = _craft(member_client, craft_id)
    assert craft.status == "crafting"
    (step,) = _steps(member_client, craft_id)
    assert step.attempts == 5 and step.step_index == 2 and step.item_text is None
    per_try = sum(float(c["qty"]) * UNIT for c in step.currencies)
    assert step.cost_div == pytest.approx(per_try * 5)
    after = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "done &times;5" in after  # the timeline marks it
    assert "tl-isdone" in after
    stale = _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps",
        [("step_index", "2"), ("title", "Something gone"), ("attempts", "1")],
    )
    assert stale.status_code == 422 and "no longer current" in stale.text
    for bad in ("0", "x", "9999", "²"):
        resp = _post(
            member_client,
            f"/l/{SLUG}/crafts/{craft_id}/steps",
            [("step_index", "2"), ("title", html.unescape(title.group(1))), ("attempts", bad)],
        )
        assert resp.status_code == 422


def test_log_path_step_unpriced_is_unknown(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed)  # only Exalted + Chaos priced
    craft_id = _save(member_client)
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    title = re.search(
        r'name="step_index" value="0">\s*<input type="hidden" name="title" value="([^"]*)"', page
    )
    assert title
    import html

    resp = _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps",
        [("step_index", "0"), ("title", html.unescape(title.group(1))), ("attempts", "1")],
    )
    assert resp.status_code == 303
    assert _steps(member_client, craft_id)[0].cost_div is None
    assert "without price" in member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text


def test_pasted_item_replans_remaining_path(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed, route_prices=True)
    craft_id = _save(member_client)
    before = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "Craft path" in before and "Next step" not in before
    import html

    title = re.search(
        r'name="step_index" value="0">\s*<input type="hidden" name="title" value="([^"]*)"', before
    )
    assert title
    resp = _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps",
        [
            ("step_index", "0"),
            ("title", html.unescape(title.group(1))),
            ("attempts", "1"),
            ("item_text", _item("entropy_1_start.txt")),
        ],
    )
    assert resp.status_code == 303
    after = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "Next step" in after and "Current item" in after
    assert "Perfect Essence of Command" in after  # re-planned from the pasted item
    assert "Running total" not in after  # options, not a sequence
    assert _craft(member_client, craft_id).status == "crafting"
    bad = _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps",
        [("step_index", "0"), ("title", "x"), ("attempts", "1"), ("item_text", "garbage")],
    )
    assert bad.status_code == 422


def test_other_step_uses_priced_dropdown_only(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed)
    craft_id = _save(member_client)
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    form = re.search(r'<form class="stack other-form".*?</form>', page, re.S)
    assert form
    body = form.group(0)
    assert "<select" in body and '<option value="Chaos Orb">' in body
    assert "price" not in body.lower().replace("priced", "").replace("live price", "")
    url = f"/l/{SLUG}/crafts/{craft_id}/steps/other"
    ok = _post(member_client, url, [("currency", "Chaos Orb"), ("qty", "2"), ("attempts", "3")])
    assert ok.status_code == 303
    (step,) = _steps(member_client, craft_id)
    assert step.cost_div == pytest.approx(2 * 3 * 0.1) and step.attempts == 3
    assert step.step_index is None and step.action == "Other: Chaos Orb"
    assert _craft(member_client, craft_id).status == "crafting"
    for fields in (
        [("currency", "Mystery Orb"), ("qty", "1"), ("attempts", "1")],
        [("currency", ""), ("qty", "1"), ("attempts", "1")],
        [("currency", "Chaos Orb"), ("qty", "0"), ("attempts", "1")],
        [("currency", "Chaos Orb"), ("qty", "1"), ("attempts", "x")],
    ):
        assert _post(member_client, url, fields).status_code == 422
    # a typed price field is simply ignored
    _post(member_client, url, [("currency", "Chaos Orb"), ("cost_div", "999"), ("price", "999")])
    assert _steps(member_client, craft_id)[-1].cost_div == pytest.approx(0.1)


def test_status_buttons_and_history(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed)
    craft_id = _save(member_client)
    _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps/other",
        [("currency", "Chaos Orb"), ("qty", "1"), ("attempts", "2")],
    )
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert '<details class="panel cd-history"' in page and "History" in page
    assert "0.20 div" in page or "0.200 div" in page
    done = _post(member_client, f"/l/{SLUG}/crafts/{craft_id}/status", {"status": "done"})
    assert done.status_code == 303 and _craft(member_client, craft_id).status == "done"
    finished = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "Craft path" not in finished and "Reopen" in finished
    assert (
        _post(member_client, f"/l/{SLUG}/crafts/{craft_id}/status", {"status": "bogus"}).status_code
        == 422
    )


# --------------------------------------------------------------------------- suggestions


def _seed_party_item(client: TestClient) -> int:
    conn = _conn(client)
    try:
        league_id = int(
            conn.execute("SELECT id FROM leagues WHERE slug = ?", (SLUG,)).fetchone()[0]
        )
        build = conn.execute(
            "INSERT INTO builds (league_id, slug, name, confidence)"
            " VALUES (?, 'b', 'Ring Build', 0.5)",
            (league_id,),
        ).lastrowid
        conn.execute(
            "INSERT INTO characters (user_id, league_id, name, build_id) VALUES (?, ?, 'Pal', ?)",
            (_user_id(client), league_id, build),
        )
        mods = {
            "implicits": ["+20 to Dexterity"],
            "explicits": [
                "+45 to maximum Life",
                "+12% to all Elemental Resistances",
                "Regurgitated nonsense",
            ],
        }
        item = conn.execute(
            """INSERT INTO build_items
                   (build_id, slot, item_name, base_type, kind, source, mods_json)
               VALUES (?, 'ring', 'Greased Lazuli Ring', 'Lazuli Ring', 'rare', 'pob', ?)""",
            (build, json.dumps(mods)),
        ).lastrowid
        return int(item or 0)
    finally:
        conn.close()


def test_suggestion_add_creates_build_craft(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed)
    item_id = _seed_party_item(member_client)
    page = member_client.get(f"/l/{SLUG}/craft").text
    assert "Suggested from our builds" in page and "Greased Lazuli Ring" in page
    assert "Ring Build" in page and "Add to list" in page
    assert "Regurgitated nonsense" in page and "cc-unmatched" in page  # unmatched line, muted
    assert f'name="build_item_id" value="{item_id}"' in page
    assert (
        _post(
            member_client, f"/l/{SLUG}/craft/suggest", {"build_item_id": str(item_id)}, csrf=False
        ).status_code
        == 403
    )
    resp = _post(member_client, f"/l/{SLUG}/craft/suggest", {"build_item_id": str(item_id)})
    assert resp.status_code == 303 and resp.headers["location"].startswith(f"/l/{SLUG}/craft")
    conn = _conn(member_client)
    try:
        (craft,) = crafts.list_crafts(
            conn, int(conn.execute("SELECT id FROM leagues").fetchone()[0])
        )
    finally:
        conn.close()
    assert craft.source == "build" and craft.build_item_id == item_id and craft.status == "planned"
    assert craft.base_name == "Lazuli Ring" and craft.targets
    assert craft.build_id is not None and craft.build_slot == "ring"
    after = member_client.get(f"/l/{SLUG}/craft").text
    assert "On list" in after and "Add to list" not in after
    # adding again does not duplicate
    _post(member_client, f"/l/{SLUG}/craft/suggest", {"build_item_id": str(item_id)})
    conn = _conn(member_client)
    try:
        assert len(crafts.list_crafts(conn, craft.league_id)) == 1
    finally:
        conn.close()
    assert (
        _post(member_client, f"/l/{SLUG}/craft/suggest", {"build_item_id": "999999"}).status_code
        == 404
    )
    assert (
        _post(member_client, f"/l/{SLUG}/craft/suggest", {"build_item_id": "abc"}).status_code
        == 422
    )
    group = member_client.get(f"/l/{SLUG}/craft?tab=group").text
    assert "Suggested from our builds" not in group


# --------------------------------------------------------------------------- permissions


def test_path_forms_only_for_owner_or_admin(
    member_client: TestClient, admin_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client, seed, route_prices=True)
    craft_id = _save(member_client)
    admin_page = admin_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert 'name="attempts"' in admin_page  # admins may log
    steps = f"/l/{SLUG}/crafts/{craft_id}/steps"
    other = f"{steps}/other"
    assert _post(admin_client, other, [("currency", "Chaos Orb")]).status_code == 303
    assert len(_steps(member_client, craft_id)) == 1


def test_empty_craft_data(member_client: TestClient, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _setup(member_client)
    monkeypatch.setattr("poe2gp.craft_data.load_craft_data", lambda *a, **k: CraftData())
    for url in (f"/l/{SLUG}/craft", f"/l/{SLUG}/craft/new", f"/l/{SLUG}/craft/new?tab=paste"):
        resp = member_client.get(url)
        assert resp.status_code == 200 and "poe2gp craft-data refresh" in resp.text
    save = _post(
        member_client, f"/l/{SLUG}/crafts", [("base", "Clasped Sceptre"), ("ilvl", "80"), *TARGETS]
    )
    assert save.status_code == 422


# --------------------------------------------------------------------------- review fixes


def test_list_card_shows_unpriced_steps(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed)  # route currencies are not priced
    craft_id = _save(member_client)
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    title = re.search(
        r'name="step_index" value="0">\s*<input type="hidden" name="title" value="([^"]*)"', page
    )
    assert title
    import html

    resp = _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps",
        [("step_index", "0"), ("title", html.unescape(title.group(1))), ("attempts", "1")],
    )
    assert resp.status_code == 303
    card = member_client.get(f"/l/{SLUG}/craft").text
    assert "(+1 unpriced)" in card and "1 step, spent" in card


def test_old_tab_paste_redirects_and_unknown_tab_falls_back(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client, seed)
    old = member_client.get(f"/l/{SLUG}/craft?tab=paste", follow_redirects=False)
    assert old.status_code in (301, 302, 303, 307, 308)
    assert old.headers["location"] == f"/l/{SLUG}/craft/new?tab=paste"
    weird = member_client.get(f"/l/{SLUG}/craft?tab=bogus")
    assert weird.status_code == 200 and 'class="active" aria-current="page">My list' in weird.text


def test_list_says_when_it_is_truncated(
    member_client: TestClient, seed: CraftData, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from poe2gp.web import craft_routes

    _setup(member_client, seed)
    _save(member_client, "One")
    _save(member_client, "Two")
    assert "list-truncated" not in member_client.get(f"/l/{SLUG}/craft").text
    monkeypatch.setattr(craft_routes, "CARD_LIMIT", 2)
    assert "most recent crafts" in member_client.get(f"/l/{SLUG}/craft").text


def test_card_cache_hit_skips_step_query(
    member_client: TestClient, seed: CraftData, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from poe2gp.web import craft_routes

    _setup(member_client, seed)
    craft_id = _save(member_client)
    other = _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps/other",
        [("currency", "Chaos Orb")],
    )
    assert other.status_code == 303
    member_client.get(f"/l/{SLUG}/craft")  # warms the cache
    calls: list[int] = []
    real = crafts.list_steps
    monkeypatch.setattr(
        craft_routes.crafts, "list_steps", lambda conn, cid: calls.append(cid) or real(conn, cid)
    )
    assert member_client.get(f"/l/{SLUG}/craft").status_code == 200
    assert calls == []


def test_all_unknown_total_reads_unknown_so_far(
    member_client: TestClient, seed: CraftData, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from poe2gp.web import craft_routes

    _setup(member_client, seed)
    craft_id = _save(member_client)
    monkeypatch.setattr(craft_routes.craft_estimate, "plan_total", lambda actions: (0.0, True))
    listed = member_client.get(f"/l/{SLUG}/craft").text
    assert "unknown so far" in listed and "at least <b>0.000" not in listed
    assert "estimate, equal mod odds" in listed  # visible label on the card
    detail = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "unknown so far" in detail and "at least <b>0.000" not in detail


def test_next_mode_step_has_no_route_index(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, seed, route_prices=True)
    craft_id = _save(member_client)
    _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps/other",
        [
            ("currency", "Chaos Orb"),
            ("item_text", _item("entropy_1_start.txt")),
        ],
    )
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    found = re.findall(
        r'name="step_index" value="(\d+)">\s*<input type="hidden" name="title" value="([^"]*)"',
        page,
    )
    assert found and "Next step" in page
    import html

    index, title = found[0]
    resp = _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps",
        [("step_index", index), ("title", html.unescape(title)), ("attempts", "1")],
    )
    assert resp.status_code == 303
    assert (
        _steps(member_client, craft_id)[-1].step_index is None
    )  # indexes next_actions, not the route


def test_builder_keeps_base_in_base_form_and_hides_search_without_js(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client, seed)
    page = member_client.get(f"/l/{SLUG}/craft/new?base=Clasped+Sceptre&ilvl=82").text
    form = re.search(r'<form id="base-form".*?</form>', page, re.S)
    assert form and 'name="base" value="Clasped Sceptre"' in form.group(0)
    assert "html:not(.js) .cp-search { display: none; }" in (STATIC / "craft.css").read_text()
