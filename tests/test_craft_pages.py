"""T6: craft planner pages (plan/paste tabs, craft log, permissions, escaping)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from poe2gp import crafts, db
from poe2gp.craft_data import CraftData, load_craft_data
from poe2gp.web import craft_routes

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


def _paste(client: TestClient, text: str, extra: list[tuple[str, str]] | None = None):  # type: ignore[no-untyped-def]
    payload = [("text", text), *(extra or [])]
    if ("plan", "1") in payload:
        payload.append(("text_hash", craft_routes.text_hash(text)))
    return _post(client, f"/l/{SLUG}/craft/paste", payload)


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


def _log(client: TestClient, craft_id: int, **fields: str):  # type: ignore[no-untyped-def]
    return _post(client, f"/l/{SLUG}/crafts/{craft_id}/steps", fields)


def test_craft_page_auth(client: TestClient, member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    guest = client.get(f"/l/{SLUG}/craft", follow_redirects=False)
    assert guest.status_code in (302, 303)
    assert "/login" in guest.headers["location"]
    resp = member_client.get(f"/l/{SLUG}/craft")
    assert resp.status_code == 200
    assert "Plan</a>" in resp.text and "Paste item</a>" in resp.text
    assert f'href="/l/{SLUG}/craft"' in resp.text  # nav tab
    assert "Paste item" in member_client.get(f"/l/{SLUG}/craft?tab=paste").text
    assert "<textarea" in member_client.get(f"/l/{SLUG}/craft?tab=paste").text


def test_bases_and_pool(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    bases = member_client.get(f"/l/{SLUG}/craft/bases?item_class=Sceptre")
    assert bases.status_code == 200 and "Clasped Sceptre" in bases.text
    low = member_client.get(f"/l/{SLUG}/craft/pool?base=Clasped+Sceptre&ilvl=76").text
    assert "Prefixes (9)" in low
    assert "Suffixes (13)" in low
    assert "needs ilvl 82" in low
    assert 'class="tier-locked"' in low
    high = member_client.get(f"/l/{SLUG}/craft/pool?base=Clasped+Sceptre&ilvl=82").text
    assert "needs ilvl 82" not in high
    assert "only via" in high  # essence-only mods listed separately
    assert 'name="target"' in high and "min tier" in high


def test_plan_route_and_validation(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    form = [("base", "Clasped Sceptre"), ("ilvl", "76"), *TARGETS]
    resp = _post(member_client, f"/l/{SLUG}/craft/plan", form)
    assert resp.status_code == 200
    assert "Route from a white Clasped Sceptre" in resp.text
    assert "certain" in resp.text or "choice" in resp.text or "random" in resp.text
    assert "Save as craft" in resp.text
    bad = _post(
        member_client, f"/l/{SLUG}/craft/plan", [("base", "Clasped Sceptre"), ("ilvl", "76")]
    )
    assert "Tick at least one" in bad.text
    nocsrf = _post(member_client, f"/l/{SLUG}/craft/plan", form, csrf=False)
    assert nocsrf.status_code == 403


def test_paste_flow(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    first = _paste(member_client, _item("entropy_1_start.txt"))
    assert first.status_code == 200
    assert first.text.count('class="ic-mod"') == 3
    assert 'value="prefix|' in first.text and "checked" in first.text
    resp = _paste(member_client, _item("entropy_1_start.txt"), [*TARGETS, ("plan", "1")])
    assert resp.status_code == 200
    assert "Perfect Essence of Command" in resp.text
    assert "Omen of Sinistral Crystallisation" in resp.text
    assert "div</b>" in resp.text  # cost with prices
    assert "Ctrl</kbd>+<kbd>Alt" in resp.text


def test_paste_first_look_hint_actions_and_button(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client)
    first = _paste(member_client, _item("entropy_1_start.txt"))
    assert first.status_code == 200
    assert "Tick the mods you want to end up with, then Show next steps." in first.text
    assert first.text.index('data-testid="paste-hint"') > first.text.index("craft-sides")
    assert "Show next steps</button>" in first.text and "Plan next step" not in first.text
    assert "Pick more targets to get a plan for the open slots." in first.text
    assert (
        'class="craft-actions"' in first.text
    )  # actions for the current families, server-rendered
    full = _paste(member_client, _item("entropy_4_final.txt"))
    assert "Pick more targets to get a plan for the open slots." not in full.text
    assert "Tick the mods you want to end up with" in full.text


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
    resp = _paste(member_client, _item("entropy_4_final.txt"), [*STOP_TARGETS, ("plan", "1")])
    assert resp.status_code == 200
    assert 'class="craft-stop"' in resp.text and "Stop here" in resp.text
    assert not re.search(r'<li class="craft-action kind-stop', resp.text)
    created = _post(
        member_client,
        f"/l/{SLUG}/crafts",
        [("title", "Full"), ("base", "Clasped Sceptre"), ("ilvl", "76"), *STOP_TARGETS],
    )
    assert created.status_code == 303
    craft_id = int(created.headers["location"].rsplit("/", 1)[1])
    _log(
        member_client,
        craft_id,
        choice="free",
        free_action="Done",
        item_text=_item("entropy_4_final.txt"),
    )
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert 'class="craft-stop"' in page
    assert '<option value="Stop here"' not in page
    refused = _log(member_client, craft_id, choice="Stop here")
    assert refused.status_code == 422 and "no longer current" in refused.text


def test_paste_without_prices_names_missing(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client, priced=False)
    resp = _paste(member_client, _item("entropy_1_start.txt"), [*TARGETS, ("plan", "1")])
    assert resp.status_code == 200
    assert "cost unknown" in resp.text and "no price for" in resp.text
    assert "No prices cached" in resp.text
    assert "Refresh prices" in resp.text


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
    finally:
        conn.close()
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}")
    assert page.status_code == 200 and "My craft" in page.text
    assert "Planned route from a white base" in page.text
    assert "My craft" in member_client.get(f"/l/{SLUG}/crafts").text
    bad = _post(
        member_client, f"/l/{SLUG}/crafts", [("title", ""), ("base", "Nope"), ("ilvl", "76")]
    )
    assert bad.status_code == 422


def test_log_step_diff(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    first = _log(
        member_client,
        craft_id,
        choice="free",
        free_action="Start",
        item_text=_item("entropy_1_start.txt"),
    )
    assert first.status_code == 303
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "Next steps" in page and "Perfect Essence of Command" in page
    second = _log(
        member_client,
        craft_id,
        choice="free",
        free_action="Essence of the Abyss",
        free_currencies="1 x Perfect Essence of Command\n1 x Omen of Sinistral Crystallisation",
        item_text=_item("entropy_2_essence.txt"),
    )
    assert second.status_code == 303
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert 'class="diff-removed"' in page and 'class="diff-added"' in page
    removed = re.search(r'class="diff-removed"><b>removed</b>([^<]*)', page)
    added = re.search(r'class="diff-added"><b>added</b>([^<]*)', page)
    assert removed and "Cold Damage" in removed.group(1)
    assert added and "Aura Skills" in added.group(1)
    assert "2.50 div" in page  # 2.0 + 0.5, priced at log time
    assert "without price" not in page
    unpriced = _log(
        member_client, craft_id, choice="free", free_action="Odd", free_currencies="2 x Mystery Orb"
    )
    assert unpriced.status_code == 303
    assert "1 step without price" in member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "unpriced" in member_client.get(f"/l/{SLUG}/crafts").text


def test_log_suggested_action_prices_cost(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    _log(
        member_client,
        craft_id,
        choice="free",
        free_action="Start",
        item_text=_item("entropy_1_start.txt"),
    )
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    title = re.search(r'<option value="([^"]*Perfect Essence of Command[^"]*)"', page)
    assert title
    import html

    resp = _log(member_client, craft_id, choice=html.unescape(title.group(1)), times="2")
    assert resp.status_code == 303
    page = member_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "5.00 div" in page  # (2.0 + 0.5) x 2
    stale = _log(member_client, craft_id, choice="Something gone")
    assert stale.status_code == 422 and "no longer current" in stale.text


def test_links_and_notice(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    for url in (
        f"/l/{SLUG}/craft",
        f"/l/{SLUG}/craft?tab=paste",
        f"/l/{SLUG}/craft?base=Clasped+Sceptre&ilvl=82",
        f"/l/{SLUG}/crafts",
    ):
        text = member_client.get(url).text
        assert 'href="https://www.craftofexile.com/?game=poe2"' in text
        assert 'rel="noopener noreferrer"' in text
        assert "https://github.com/repoe-fork/repoe-fork" in text
        assert "Game data:" in text and "RePoE" in text and "(MIT)" in text
    assert f"version {seed.version}" in member_client.get(f"/l/{SLUG}/craft").text
    plan = member_client.get(f"/l/{SLUG}/craft?base=Clasped+Sceptre&ilvl=82").text
    assert "pathofexile.com/trade2/search/poe2/CraftTrade" in plan
    assert "Plan the route" in plan  # server-rendered pool without htmx


def test_price_age_and_refresh(member_client: TestClient, seed: CraftData, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _setup(member_client, age=timedelta(hours=7))
    text = member_client.get(f"/l/{SLUG}/craft").text
    assert "stale" in text and f'action="/l/{SLUG}/craft/prices"' in text
    from poe2gp import prices

    calls: list[int] = []
    monkeypatch.setattr(
        prices, "refresh_prices", lambda conn, client, league, now: calls.append(1) or 5
    )
    resp = _post(member_client, f"/l/{SLUG}/craft/prices", {})
    assert resp.status_code == 303 and calls == [1] and "p=refreshed" in resp.headers["location"]
    assert _post(member_client, f"/l/{SLUG}/craft/prices", {}, csrf=False).status_code == 403


def test_price_refresh_cooldown(member_client: TestClient, seed: CraftData, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _setup(member_client, age=timedelta(minutes=2))
    from poe2gp import prices

    calls: list[int] = []
    monkeypatch.setattr(prices, "refresh_prices", lambda *a: calls.append(1) or 5)
    resp = _post(member_client, f"/l/{SLUG}/craft/prices", {})
    assert resp.status_code == 303 and "p=toosoon" in resp.headers["location"] and not calls
    assert "less than 10 minutes" in member_client.get(resp.headers["location"]).text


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
    _log(member_client, craft_id, choice="free", free_action="Start", item_text=hostile)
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
    assert page.status_code == 200 and "Log a step" not in page.text
    assert _log(other, craft_id, choice="free", free_action="Hack").status_code == 403
    assert (
        _post(other, f"/l/{SLUG}/crafts/{craft_id}/status", {"status": "done"}).status_code == 403
    )
    assert _log(admin_client, craft_id, choice="free", free_action="Admin fix").status_code == 303
    admin_page = admin_client.get(f"/l/{SLUG}/crafts/{craft_id}").text
    assert "Log a step" in admin_page
    done = _post(admin_client, f"/l/{SLUG}/crafts/{craft_id}/status", {"status": "done"})
    assert done.status_code == 303
    assert "done" in member_client.get(f"/l/{SLUG}/crafts").text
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
    for url in (f"/l/{SLUG}/craft", f"/l/{SLUG}/craft?tab=paste", f"/l/{SLUG}/crafts"):
        resp = member_client.get(url)
        assert resp.status_code == 200
    assert "poe2gp craft-data refresh" in member_client.get(f"/l/{SLUG}/craft").text
    assert "poe2gp craft-data refresh" in _paste(member_client, "Rarity: Rare").text
    pool = member_client.get(f"/l/{SLUG}/craft/pool?base=Clasped+Sceptre&ilvl=80")
    assert pool.status_code == 200 and "poe2gp craft-data refresh" in pool.text
    plan = _post(
        member_client, f"/l/{SLUG}/craft/plan", [("base", "Clasped Sceptre"), ("ilvl", "80")]
    )
    assert plan.status_code == 200 and "poe2gp craft-data refresh" in plan.text
    save = _post(
        member_client,
        f"/l/{SLUG}/crafts",
        [("title", "x"), ("base", "Clasped Sceptre"), ("ilvl", "80")],
    )
    assert save.status_code == 422


def test_bad_digits_never_500(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    for bad in ("\u00b2", "9" * 5000, "\u0663", "-1", "1e3", ""):
        form = [
            ("base", "Clasped Sceptre"),
            ("ilvl", "76"),
            *TARGETS,
            ("min__prefix|AlliesInPresenceAllDamage", bad),
        ]
        assert _post(member_client, f"/l/{SLUG}/craft/plan", form).status_code < 500
        paste = _paste(
            member_client,
            _item("entropy_1_start.txt"),
            [*TARGETS, ("min__prefix|AlliesInPresenceAllDamage", bad), ("plan", "1")],
        )
        assert paste.status_code < 500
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
            f"/l/{SLUG}/craft/plan",
            [("base", "Clasped Sceptre"), ("ilvl", bad), *TARGETS],
        )
        assert bad_ilvl.status_code < 500
    craft_id = _save(member_client)
    for bad in ("\u00b2", "9" * 5000, "\u0663"):
        resp = _log(
            member_client,
            craft_id,
            choice="free",
            free_action="x",
            free_currencies=f"{bad} x Chaos Orb",
        )
        assert resp.status_code in (303, 422)
        resp = _log(member_client, craft_id, choice="Whatever", times=bad)
        assert resp.status_code == 422


def test_refresh_attempts_are_rate_limited(
    member_client: TestClient, seed: CraftData, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    _setup(member_client, age=timedelta(hours=7))
    from poe2gp import prices

    calls: list[int] = []
    monkeypatch.setattr(prices, "refresh_prices", lambda *a: calls.append(1) or 0)  # always fails
    first = _post(member_client, f"/l/{SLUG}/craft/prices", {})
    assert "p=failed" in first.headers["location"]
    second = _post(member_client, f"/l/{SLUG}/craft/prices", {})
    assert "p=toosoon" in second.headers["location"]
    assert calls == [1]


def test_long_currency_name_rejected(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    craft_id = _save(member_client)
    resp = _log(
        member_client, craft_id, choice="free", free_action="x", free_currencies="1 x " + "A" * 81
    )
    assert resp.status_code == 422 and "limited to 80" in resp.text
    ok = _log(
        member_client, craft_id, choice="free", free_action="x", free_currencies="1 x " + "A" * 80
    )
    assert ok.status_code == 303


def test_changed_text_resets_targets(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    explicit = _paste(member_client, _item("entropy_1_start.txt"), [*TARGETS, ("plan", "1")])
    assert "already on the item are ticked" not in explicit.text
    # same targets + plan=1 but the hash belongs to another item: first look again
    stale = _post(
        member_client,
        f"/l/{SLUG}/craft/paste",
        [
            ("text", _item("entropy_4_final.txt")),
            *TARGETS,
            ("plan", "1"),
            ("text_hash", craft_routes.text_hash(_item("entropy_1_start.txt"))),
        ],
    )
    assert stale.status_code == 200 and "already on the item are ticked" in stale.text
    assert f'value="{craft_routes.text_hash(_item("entropy_4_final.txt"))}"' in stale.text


def test_class_change_without_js_drops_stale_base(
    member_client: TestClient, seed: CraftData
) -> None:
    _setup(member_client)
    resp = member_client.get(f"/l/{SLUG}/craft?item_class=Bow&base=Clasped+Sceptre&ilvl=82")
    assert resp.status_code == 200
    assert "Modifier pool: Clasped Sceptre" not in resp.text
    assert 'value="Clasped Sceptre" selected' not in resp.text
    assert "Bow</option>" in resp.text
    same = member_client.get(f"/l/{SLUG}/craft?item_class=Sceptre&base=Clasped+Sceptre&ilvl=82")
    assert "Modifier pool: Clasped Sceptre" in same.text
    frag = member_client.get(f"/l/{SLUG}/craft/bases?item_class=Bow").text
    assert 'hx-swap-oob="innerHTML:#pool"' in frag  # a class change clears the pool


def test_crlf_counts_as_lf(member_client: TestClient, seed: CraftData) -> None:
    _setup(member_client)
    text = "x\n" * 4096  # 8192 characters with LF
    resp = _paste(member_client, text.replace("\n", "\r\n"))
    assert "too long" not in resp.text
    over = _paste(member_client, ("x\n" * 4097).replace("\n", "\r\n"))
    assert "too long" in over.text
    craft_id = _save(member_client)
    ok = _log(
        member_client,
        craft_id,
        choice="free",
        free_action="x",
        item_text=_item("entropy_1_start.txt").replace("\n", "\r\n") + "\r\n" * 3000,
    )
    assert "too long" not in ok.text
