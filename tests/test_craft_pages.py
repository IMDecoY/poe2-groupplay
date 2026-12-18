"""Craft pages: list, builder paste flow, path logging, permissions, escaping, limits."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from poe2gp import crafts, db
from poe2gp.craft_data import CraftData, load_craft_data

SLUG = "craftleague"
ITEMS = Path(__file__).parent / "fixtures" / "craft" / "items"
TARGETS = [
    ("target", "prefix|AlliesInPresenceAllDamage"),
    ("target", "prefix|LocalIncreasedSpiritPercent"),
    ("target", "prefix|LocalIncreasedSpiritAndMana"),
    ("target", "suffix|EssenceAuraEffect"),
    ("target", "suffix|AlliesInPresenceLifeRegeneration"),
    ("target", "suffix|AlliesInPresenceIncreasedAttackSpeed"),
]
PRICES = {
    "Exalted Orb": 0.02,
    "Perfect Essence of Command": 2.0,
    "Omen of Sinistral Crystallisation": 0.5,
    "Chaos Orb": 0.1,
}


@pytest.fixture(autouse=True)
def _fresh_card_cache() -> None:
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


def _setup(client: TestClient, *, priced: bool = True, age: timedelta = timedelta(0)) -> int:
    conn = _conn(client)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?,?,?,?,?)",
            (SLUG, "Craft League", "current", "CraftLeague", "CraftTrade"),
        )
        league_id = int(cur.lastrowid or 0)
        if priced:
            stamp = (datetime.now(UTC) - age).strftime("%Y-%m-%dT%H:%M:%SZ")
            for name, value in PRICES.items():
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


def _paste(client: TestClient, text: str):  # type: ignore[no-untyped-def]
    return _post(client, f"/l/{SLUG}/craft/paste", [("text", text)])


def _steps_of(client: TestClient, craft_id: int):  # type: ignore[no-untyped-def]
    conn = _conn(client)
    try:
        return crafts.list_steps(conn, craft_id)
    finally:
        conn.close()


def _save(client: TestClient, title: str = "Entropy") -> int:
    resp = _post(
        client,
        f"/l/{SLUG}/crafts",
        [("title", title), ("base", "Clasped Sceptre"), ("ilvl", "76"), *TARGETS],
    )
    assert resp.status_code == 303, resp.text[:300]
    match = re.search(r"/crafts/(\d+)$", resp.headers["location"])
    assert match
    return int(match.group(1))


def _path_titles(page: str) -> dict[str, int]:
    """Title -> step_index of every 'Done' form on a path page."""
    found = re.findall(
        r'name="step_index" value="(\d+)">\s*<input type="hidden" name="title" value="([^"]*)"',
        page,
    )
    return {html.unescape(title): int(index) for index, title in found}


def _log(client: TestClient, craft_id: int, title_part: str, **fields: str):  # type: ignore[no-untyped-def]
    """Log the path step whose title contains ``title_part`` (read off the page)."""
    page = client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    titles = _path_titles(page)
    title = next(t for t in titles if title_part in t)
    payload = {"step_index": str(titles[title]), "title": title, "attempts": "1", **fields}
    return _post(client, f"/l/{SLUG}/crafts/{craft_id}/steps", payload)


def _other(client: TestClient, craft_id: int, **fields: str):  # type: ignore[no-untyped-def]
    return _post(client, f"/l/{SLUG}/crafts/{craft_id}/steps/other", fields)


def test_craft_page_auth(client: TestClient, member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    guest = client.get(f"/l/{SLUG}/craft", follow_redirects=False)
    assert guest.status_code in (302, 303)
    assert "/login" in guest.headers["location"]
    resp = member_client.get(f"/l/{SLUG}/craft")
    assert resp.status_code == 200
    assert ">My list</a>" in resp.text and ">Group</a>" in resp.text
    assert f'href="/l/{SLUG}/craft"' in resp.text  # nav tab
    paste = member_client.get(f"/l/{SLUG}/craft/new?tab=paste")
    assert "Start from my item" in paste.text and "<textarea" in paste.text


def test_bases_and_pool(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    bases = member_client.get(f"/l/{SLUG}/craft/bases?item_class=Sceptre")
    assert bases.status_code == 200 and "Clasped Sceptre" in bases.text
    low = member_client.get(f"/l/{SLUG}/craft/pool?base=Clasped+Sceptre&ilvl=76").text
    # family rows plus the essence-only mods of each side
    assert int(re.search(r"Prefixes <span[^>]*>\((\d+)\)", low).group(1)) >= 9
    assert int(re.search(r"Suffixes <span[^>]*>\((\d+)\)", low).group(1)) >= 13
    assert "needs ilvl 82" in low
    assert "tier-locked" in low
    high = member_client.get(f"/l/{SLUG}/craft/pool?base=Clasped+Sceptre&ilvl=82").text
    assert "needs ilvl 82" not in high
    assert "essence only" in high and "via " in high  # essence-only mods have their own badge
    assert 'name="target"' in high and "min tier" in high


def test_plan_form_is_gone(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    resp = _post(member_client, f"/l/{SLUG}/craft/plan", [("base", "Clasped Sceptre"), *TARGETS])
    assert resp.status_code in (404, 405)


def test_paste_flow(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    first = _paste(member_client, _item("entropy_1_start.txt"))
    assert first.status_code == 200
    assert first.text.count('class="ic-mod"') >= 3
    assert 'value="prefix|' in first.text and "checked" in first.text
    assert "Ctrl</kbd>+<kbd>Alt" in first.text
    assert "already on the item are ticked" in first.text
    assert "Save to my list" in first.text
    # the item's own mods are ticked at their current tier
    assert re.search(r'<option value="\d+" selected>T\d+ or better', first.text)


STOP_TARGETS = [
    ("target", "prefix|LocalIncreasedSpiritAndMana"),
    ("target", "prefix|AlliesInPresenceAllDamage"),
    ("target", "prefix|AlliesInPresenceAddedColdDamage"),
    ("target", "suffix|AlliesInPresenceLifeRegeneration"),
    ("target", "suffix|AlliesInPresenceIncreasedAttackSpeed"),
    ("target", "suffix|EssenceAuraEffect"),
]


def test_stop_action_is_an_info_box(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    created = _post(
        member_client,
        f"/l/{SLUG}/crafts",
        [("title", "Full"), ("base", "Clasped Sceptre"), ("ilvl", "76"), *STOP_TARGETS],
    )
    assert created.status_code == 303
    craft_id = int(created.headers["location"].rsplit("/", 1)[1])
    first = _log(
        member_client, craft_id, "Orb of Transmutation", item_text=_item("entropy_4_final.txt")
    )
    assert first.status_code == 303
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert 'class="craft-stop"' in page and "Stop here" in page
    assert not re.search(r'<li class="tl-step[^>]*>(?:(?!</li>).)*Stop here', page, re.S)
    assert "Stop here" not in _path_titles(page)
    refused = _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps",
        {"step_index": "0", "title": "Stop here", "attempts": "1"},
    )
    assert refused.status_code == 422 and "no longer current" in refused.text


def test_path_without_prices_names_missing(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, priced=False)
    craft_id = _save(member_client)
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "no price for" in page and "unknown" in page
    assert "No prices cached" in page
    assert "Refresh prices" not in page


def test_save_craft(member_client: TestClient, seed: CraftData) -> None:
    league_id = _setup(member_client)
    form = [("title", "My craft"), ("base", "Clasped Sceptre"), ("ilvl", "76"), *TARGETS]
    assert _post(member_client, f"/l/{SLUG}/crafts", form, csrf=False).status_code == 403
    craft_id = _save(member_client, "My craft")
    conn = _conn(member_client)
    try:
        craft = crafts.get_craft(conn, craft_id)
        assert craft is not None and craft.title == "My craft" and craft.league_id == league_id
        assert len(craft.targets) == 6 and craft.item_class == "Sceptre"
        assert craft.status == "planned"
    finally:
        conn.close()
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}")
    assert page.status_code == 200 and "My craft" in page.text
    assert "Craft path" in page.text and "From a white Clasped Sceptre" in page.text
    assert "My craft" in member_client.get(f"/l/{SLUG}/craft").text
    bad = _post(
        member_client, f"/l/{SLUG}/crafts", [("title", ""), ("base", "Nope"), ("ilvl", "76")]
    )
    assert bad.status_code == 422


def test_log_step_diff(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    first = _other(
        member_client,
        craft_id,
        currency="Chaos Orb",
        label="Start",
        item_text=_item("entropy_1_start.txt"),
    )
    assert first.status_code == 303
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "Next step" in page and "Perfect Essence of Command" in page
    second = _other(
        member_client,
        craft_id,
        currency="Perfect Essence of Command",
        label="Essence of the Abyss",
        item_text=_item("entropy_2_essence.txt"),
    )
    assert second.status_code == 303
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert 'class="diff-removed"' in page and 'class="diff-added"' in page
    removed = re.search(r'class="diff-removed"><b>removed</b>([^<]*)', page)
    added = re.search(r'class="diff-added"><b>added</b>([^<]*)', page)
    assert removed and "Cold Damage" in removed.group(1)
    assert added and "Aura Skills" in added.group(1)
    assert "2.10 div" in page  # 0.1 + 2.0, priced at log time
    assert "without price" not in page


def test_log_suggested_action_prices_cost(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    _other(
        member_client,
        craft_id,
        currency="Chaos Orb",
        label="Start",
        item_text=_item("entropy_1_start.txt"),
    )
    resp = _log(member_client, craft_id, "Perfect Essence of Command", attempts="2")
    assert resp.status_code == 303
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    steps = _steps_of(member_client, craft_id)
    assert steps[-1].attempts == 2 and steps[-1].cost_div is not None
    per_try = sum(float(c["qty"]) * PRICES[c["name"]] for c in steps[-1].currencies)
    assert steps[-1].cost_div == pytest.approx(per_try * 2)
    assert "History" in page
    stale = _post(
        member_client,
        f"/l/{SLUG}/crafts/{craft_id}/steps",
        {"step_index": "0", "title": "Something gone", "attempts": "1"},
    )
    assert stale.status_code == 422 and "no longer current" in stale.text


def test_links_and_notice(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    for url in (
        f"/l/{SLUG}/craft",
        f"/l/{SLUG}/craft/new",
        f"/l/{SLUG}/craft/new?tab=paste",
        f"/l/{SLUG}/craft/new?base=Clasped+Sceptre&ilvl=82",
        f"/l/{SLUG}/crafts/{craft_id}",
    ):
        text = member_client.get(url).text
        assert 'href="https://www.craftofexile.com/?game=poe2"' in text
        assert 'rel="noopener noreferrer"' in text
        assert "https://github.com/repoe-fork/repoe-fork" in text
        assert "Game data:" in text and "RePoE" in text and "(MIT)" in text
    assert f"version {seed.version}" in member_client.get(f"/l/{SLUG}/craft").text
    plan = member_client.get(f"/l/{SLUG}/craft/new?base=Clasped+Sceptre&ilvl=82").text
    assert "pathofexile.com/trade2/search/poe2/CraftTrade" in plan
    assert "Save to my list" in plan  # server-rendered picker without htmx
    assert (
        "pathofexile.com/trade2/search/poe2/CraftTrade"
        in member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    )


def test_price_age_and_stale_badge(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, age=timedelta(hours=4))  # over the 3 h stale threshold
    text = member_client.get(f"/l/{SLUG}/craft").text
    assert "Prices from poe.ninja" in text and "old." in text
    assert 'badge-unverified">stale' in text


def test_price_age_fresh_has_no_badge(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, age=timedelta(hours=1))
    text = member_client.get(f"/l/{SLUG}/craft").text
    assert "Prices from poe.ninja" in text and "old." in text
    assert 'badge-unverified">stale' not in text


def test_prices_empty_cache_text(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, priced=False)
    text = member_client.get(f"/l/{SLUG}/craft").text
    assert "No prices cached for this league yet." in text
    assert "stale" in text  # nothing cached counts as stale


def test_no_refresh_route(member_client: TestClient, seed: CraftData) -> None:
    """The manual refresh POST is gone: prices refresh from the scheduler only."""
    _setup(member_client)
    assert _post(member_client, f"/l/{SLUG}/craft/prices", {}).status_code == 404
    text = member_client.get(f"/l/{SLUG}/craft").text
    assert "Refresh prices" not in text and f'action="/l/{SLUG}/craft/prices"' not in text


def test_paste_limits_and_escaping(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    too_long = _paste(member_client, "x" * 8193)
    assert too_long.status_code == 422 and "too long" in too_long.text
    assert _paste(member_client, "x" * 8192).status_code == 422  # accepted length, not an item
    hostile = _item("entropy_1_start.txt").replace(
        "Allies in your Presence Regenerate 25.6(23.1-29) Life per second",
        "<script>alert(1)</script> Allies in your Presence Regenerate",
    )
    resp = _paste(member_client, hostile)
    assert resp.status_code == 200
    assert "<script>alert(1)</script>" not in resp.text
    assert "&lt;script&gt;" in resp.text
    garbage = _paste(member_client, "<script>alert(2)</script>")
    assert "<script>alert(2)</script>" not in garbage.text
    craft_id = _save(member_client)
    _other(member_client, craft_id, currency="Chaos Orb", item_text=hostile)
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "<script>alert(1)" not in page


def test_permissions(
    settings,
    member_client: TestClient,
    admin_client: TestClient,
    seed: CraftData,  # type: ignore[no-untyped-def]
) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    other = TestClient(member_client.app)
    conn = _conn(member_client)
    try:
        from poe2gp import auth

        uid = auth.create_user(conn, "stranger", "correct-horse-battery", is_admin=False)
        token = auth.create_session(conn, uid)
        csrf = conn.execute("SELECT csrf_token FROM sessions WHERE user_id = ?", (uid,)).fetchone()[
            0
        ]
    finally:
        conn.close()
    other.cookies.set(auth.SESSION_COOKIE, token)
    other.csrf_token = csrf  # type: ignore[attr-defined]
    page = other.get(f"/l/{SLUG}/crafts/{craft_id}")
    assert page.status_code == 200 and 'name="attempts"' not in page.text
    assert _other(other, craft_id, currency="Chaos Orb").status_code == 403
    assert (
        _post(
            other,
            f"/l/{SLUG}/crafts/{craft_id}/steps",
            {"step_index": "0", "title": "x", "attempts": "1"},
        ).status_code
        == 403
    )
    assert (
        _post(other, f"/l/{SLUG}/crafts/{craft_id}/status", {"status": "done"}).status_code == 403
    )
    assert _other(admin_client, craft_id, currency="Chaos Orb").status_code == 303
    assert _log(admin_client, craft_id, "Orb of Transmutation").status_code == 303
    admin_page = admin_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert 'name="attempts"' in admin_page
    done = _post(admin_client, f"/l/{SLUG}/crafts/{craft_id}/status", {"status": "done"})
    assert done.status_code == 303
    assert "done" in member_client.get(f"/l/{SLUG}/craft").text
    conn = _conn(member_client)
    try:
        step_id = crafts.list_steps(conn, craft_id)[0].id
    finally:
        conn.close()
    assert (
        _post(other, f"/l/{SLUG}/crafts/{craft_id}/steps/{step_id}/delete", {}).status_code == 403
    )
    assert (
        _post(member_client, f"/l/{SLUG}/crafts/{craft_id}/steps/{step_id}/delete", {}).status_code
        == 303
    )
    assert member_client.get(f"/l/{SLUG}/crafts/99999").status_code == 404


def test_craft_of_other_league_is_404(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    conn = _conn(member_client)
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES ('other', 'Other', 'current')"
        )
    finally:
        conn.close()
    assert member_client.get(f"/l/other/crafts/{craft_id}").status_code == 404
    other = _post(member_client, f"/l/other/crafts/{craft_id}/steps", {"choice": "free"})
    assert other.status_code == 404


def test_empty_data_message(member_client: TestClient, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _setup(member_client)
    monkeypatch.setattr("poe2gp.craft_data.load_craft_data", lambda *a, **k: CraftData())
    for url in (
        f"/l/{SLUG}/craft",
        f"/l/{SLUG}/craft/new",
        f"/l/{SLUG}/craft/new?tab=paste",
    ):
        resp = member_client.get(url)
        assert resp.status_code == 200
        assert "poe2gp craft-data refresh" in resp.text
    assert "poe2gp craft-data refresh" in _paste(member_client, "Rarity: Rare").text
    pool = member_client.get(f"/l/{SLUG}/craft/pool?base=Clasped+Sceptre&ilvl=80")
    assert pool.status_code == 200 and "poe2gp craft-data refresh" in pool.text
    save = _post(
        member_client,
        f"/l/{SLUG}/crafts",
        [("title", "x"), ("base", "Clasped Sceptre"), ("ilvl", "80")],
    )
    assert save.status_code == 422


def test_bad_digits_never_500(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    for bad in ("²", "9" * 5000, "٣", "-1", "1e3", ""):
        save = _post(
            member_client,
            f"/l/{SLUG}/crafts",
            [
                ("title", "t"),
                ("base", "Clasped Sceptre"),
                ("ilvl", "76"),
                *TARGETS[:1],
                ("min__prefix|AlliesInPresenceAllDamage", bad),
            ],
        )
        assert save.status_code < 500
        bad_ilvl = _post(
            member_client,
            f"/l/{SLUG}/crafts",
            [("base", "Clasped Sceptre"), ("ilvl", bad), *TARGETS],
        )
        assert bad_ilvl.status_code < 500
        pool = member_client.get(
            f"/l/{SLUG}/craft/pool",
            params=[
                ("base", "Clasped Sceptre"),
                ("target", "prefix|AlliesInPresenceAllDamage"),
                ("min__prefix|AlliesInPresenceAllDamage", bad),
            ],
        )
        assert pool.status_code < 500
    craft_id = _save(member_client)
    for bad in ("²", "9" * 5000, "٣"):
        resp = _other(member_client, craft_id, currency="Chaos Orb", qty=bad)
        assert resp.status_code == 422
        resp = _other(member_client, craft_id, currency="Chaos Orb", attempts=bad)
        assert resp.status_code == 422
        resp = _post(
            member_client,
            f"/l/{SLUG}/crafts/{craft_id}/steps",
            {"step_index": bad, "title": "Whatever", "attempts": bad},
        )
        assert resp.status_code == 422


def test_class_change_without_js_drops_stale_base(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client)
    resp = member_client.get(f"/l/{SLUG}/craft/new?item_class=Bow&base=Clasped+Sceptre&ilvl=82")
    assert resp.status_code == 200
    assert 'class="craft-picker"' not in resp.text  # the stale base is dropped
    assert "Bow</option>" in resp.text
    same = member_client.get(f"/l/{SLUG}/craft/new?item_class=Sceptre&base=Clasped+Sceptre&ilvl=82")
    assert 'class="craft-picker"' in same.text and "Clasped Sceptre" in same.text


def test_crlf_counts_as_lf(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    text = "x\n" * 4096  # 8192 characters with LF
    resp = _paste(member_client, text.replace("\n", "\r\n"))
    assert "too long" not in resp.text
    over = _paste(member_client, ("x\n" * 4097).replace("\n", "\r\n"))
    assert "too long" in over.text
    craft_id = _save(member_client)
    ok = _other(
        member_client,
        craft_id,
        currency="Chaos Orb",
        item_text=_item("entropy_1_start.txt").replace("\n", "\r\n") + "\r\n" * 3000,
    )
    assert "too long" not in ok.text
