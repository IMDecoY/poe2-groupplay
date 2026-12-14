"""T32 G4: item cards, gear sheet, method Setup panel, PoB import (preview + confirm)."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from poe2gp import db, gear_view, kb
from poe2gp.research.catalog import Catalog, CatalogEntry
from poe2gp.research.pob import find_codes
from poe2gp.research.types import FetchedDoc
from poe2gp.web import pob_import_routes

FIXTURE = Path(__file__).parent / "fixtures" / "pob_ritualist.txt"
CODE = find_codes(FIXTURE.read_text())[0]

CATALOG = Catalog(
    [
        CatalogEntry(
            kind="unique",
            name="Headhunter",
            base_type="Heavy Belt",
            requirements="Level 40",
            implicits=("+(25—35) to Strength",),
            explicits=("+(60—100) to maximum Life", "Steal Rare Monster mods on Kill"),
            url="https://poe2db.tw/us/Headhunter",
        ),
        CatalogEntry(
            kind="tablet",
            name="Breach Tablet",
            base_type="Breach Tablet",
            explicits=("Breach Splinters drop (10—20)% more",),
            url="https://poe2db.tw/us/Breach_Tablet",
        ),
        CatalogEntry(
            kind="map",
            name="Mesa",
            category="Desert",
            notes=("Biome: Desert", "Tileset: Mesa", "Boss: The Sun King", "Open layout"),
            url="https://www.poe2wiki.net/wiki/Mesa",
        ),
    ]
)


@pytest.fixture(autouse=True)
def fake_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gear_view, "get_catalog", lambda: CATALOG)


def _conn(client: TestClient) -> sqlite3.Connection:
    return db.connect(client.app.state.settings.db_path)  # type: ignore[attr-defined]


@pytest.fixture
def league_id(member_client: TestClient) -> int:
    conn = _conn(member_client)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?, ?, ?, ?, ?)",
            ("rites", "Forbidden Rites", "current", "rites-league", "RitesTrade"),
        )
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def _build(client: TestClient, league_id: int, **fields: Any) -> int:
    conn = _conn(client)
    try:
        return kb.create_build(
            conn,
            league_id,
            **{
                "name": "Gear Build",
                "role": "carry",
                "confidence": 0.5,
                "group_score": 0.5,
                "status": "active",
                **fields,
            },
        )
    finally:
        conn.close()


# ----------------------------------------------------------------------------- gear_view


def test_item_card_from_catalog_pob_and_missing() -> None:
    card = gear_view.item_card("headhunter", kind="unique", catalog=CATALOG, catalog_kind="unique")
    assert card is not None
    assert card["origin"] == "catalog" and card["rarity"] == "unique"
    assert "+(60—100) to maximum Life" in card["explicits"]
    assert card["requirements"] == "Level 40"

    rolled = gear_view.item_card(
        "Headhunter",
        base_type="Heavy Belt",
        kind="unique",
        mods=json.dumps({"implicits": ["+31 to Strength"], "explicits": ["+93 to maximum Life"]}),
        catalog=CATALOG,
        catalog_kind="unique",
    )
    assert rolled is not None and rolled["origin"] == "pob"
    assert rolled["explicits"] == ["+93 to maximum Life"]

    assert gear_view.item_card("Nobody Knows", kind="unique", catalog=CATALOG) is None
    assert gear_view.item_card("Bad", mods="{not json", catalog=CATALOG) is None


def test_slot_order_and_gem_groups() -> None:
    slots = [
        "Flask 1",
        "Ring 1",
        "Boots",
        "Weapon 2",
        "Weapon 1",
        "Helmet",
        "Belt",
        "Charm 1",
        "Body Armour",
        "Amulet",
        "Gloves",
        None,
        "Mystery",
    ]
    ordered = [i["slot"] for i in gear_view.sort_items([{"slot": s} for s in slots])]
    assert ordered == [
        "Weapon 1",
        "Weapon 2",
        "Helmet",
        "Body Armour",
        "Gloves",
        "Boots",
        "Belt",
        "Amulet",
        "Ring 1",
        "Charm 1",
        "Flask 1",
        "Mystery",
        None,
    ]
    groups = gear_view.gem_groups(
        [{"skill_name": "Whirling Slash", "supports_json": '["Reach", "Font of Rage"]'}]
    )
    assert groups[0]["supports"][1]["url"] == "https://poe2db.tw/us/Font_of_Rage"


# ----------------------------------------------------------------------------- build page


def test_build_page_gear_sheet(member_client: TestClient, league_id: int) -> None:
    bid = _build(
        member_client, league_id, playstyle="Slam and run", pob_url="https://pobb.in/abc123"
    )
    conn = _conn(member_client)
    try:
        kb.add_build_items(
            conn,
            bid,
            [
                {
                    "slot": "Ring 1",
                    "item_name": "Plain Ring",
                    "kind": "rare",
                    "priority": "optional",
                },
                {
                    "slot": "Belt",
                    "item_name": "Headhunter",
                    "kind": "unique",
                    "base_type": "Heavy Belt",
                },
                {
                    "slot": "Amulet",
                    "item_name": "Astramentis",
                    "kind": "unique",
                    "mods_json": json.dumps(
                        {"implicits": [], "explicits": ["+17 to all Attributes"]}
                    ),
                    "source": "pob",
                    "seen_in": 2,
                },
                {"slot": "Weapon 1", "item_name": "Mystery Spear", "kind": "unique"},
            ],
        )
        kb.add_build_skills(
            conn,
            bid,
            [{"skill_name": "Whirling Slash", "supports_json": json.dumps(["Reach", "Expanse"])}],
        )
        conn.execute("UPDATE builds SET pob_count = 3 WHERE id = ?", (bid,))
    finally:
        conn.close()
    page = member_client.get(f"/l/rites/builds/{bid}").text
    # catalog card with ranges, PoB card with rolls
    assert "+(60—100) to maximum Life" in page
    assert "+17 to all Attributes" in page and "from PoB" in page
    assert 'role="tooltip"' in page and 'tabindex="0"' in page
    assert "in 2 of 3 PoBs" in page and "source-badge src-pob" in page
    # unknown unique and rare without rolls: plain name, no card for them
    # (the lone rare gets a summary card: 3 tooltips)
    sheet = page[page.index('<h2 id="h-items">') :]
    assert "Mystery Spear" in sheet and sheet.count('role="tooltip"') == 3
    # slot order: weapon, belt, amulet, ring (the lone rare shows as "Rare item": no base_type)
    order = [sheet.index(n) for n in ("Mystery Spear", "Headhunter", "Astramentis", "Rare item")]
    assert order == sorted(order)
    assert "Plain Ring" not in sheet
    # gem group with poe2db links, playstyle and PoB link
    assert "https://poe2db.tw/us/Reach" in page and "https://poe2db.tw/us/Whirling_Slash" in page
    assert "Slam and run" in page and "https://pobb.in/abc123" in page
    assert "Checked against 3 PoBs" in page


# ----------------------------------------------------------------------------- method page


def test_method_setup_panel(member_client: TestClient, league_id: int) -> None:
    conn = _conn(member_client)
    try:
        mid = kb.create_method(
            conn,
            league_id,
            name="Breach Farm",
            mechanics_json=["breach"],
            est_div_per_hour=7.5,
            confidence=0.5,
            group_score=0.5,
            trend_score=0.0,
        )
        kb.add_method_items(
            conn,
            mid,
            [
                {"kind": "tablet", "name": "Breach Tablet"},
                {"kind": "map", "name": "Mesa"},
                {"kind": "waystone_mod", "name": "+30% Rare Monsters", "note": "stack it"},
                {"kind": "tablet", "name": "Unheard Of Tablet", "priority": "optional"},
            ],
        )
    finally:
        conn.close()
    page = member_client.get(f"/l/rites/methods/{mid}").text
    assert "<h2>Setup</h2>" in page
    assert "Breach Splinters drop (10—20)% more" in page
    assert "Boss: The Sun King" in page and "Tileset: Mesa" in page
    assert "https://www.poe2wiki.net/wiki/Mesa" in page
    assert "https://poe2db.tw/us/Breach_Tablet" in page
    assert "pathofexile.com/trade2/search/poe2/RitesTrade" in page
    assert "+30% Rare Monsters" in page and "stack it" in page
    assert "Unheard Of Tablet" in page
    assert "7.5" in page


def test_method_without_items_has_no_crash(member_client: TestClient, league_id: int) -> None:
    conn = _conn(member_client)
    try:
        mid = kb.create_method(conn, league_id, name="Empty", confidence=0.1, group_score=0.1)
    finally:
        conn.close()
    page = member_client.get(f"/l/rites/methods/{mid}")
    assert page.status_code == 200 and "No tablets, map types" in page.text


# ----------------------------------------------------------------------------- PoB import


class FakeFetcher:
    def __init__(self, text: str | None = None, status: str = "ok") -> None:
        self.text, self.status, self.urls = text, status, []  # type: ignore[var-annotated]
        self.closed = False

    def fetch(self, url: str, snippet: str | None = None) -> FetchedDoc:
        self.urls.append(url)
        text = self.text if self.text is not None else f"Title\nPath of Building code:\n{CODE}"
        return FetchedDoc(
            url=url,
            final_url=url,
            kind="other",
            title=None,
            author=None,
            published_at=None,
            text=text if self.status == "ok" else "",
            status=self.status,  # type: ignore[arg-type]
            content_hash="h",
            error=None if self.status == "ok" else "disallowed by robots.txt",
        )

    def close(self) -> None:
        self.closed = True


def _use_fetcher(client: TestClient, fetcher: FakeFetcher) -> None:
    client.app.dependency_overrides[pob_import_routes.pob_fetcher_factory] = lambda: lambda: fetcher  # type: ignore[attr-defined]


def _preview(client: TestClient, bid: int, source: str, token: str | None = None) -> Any:
    token = client.csrf_token if token is None else token  # type: ignore[attr-defined]
    return client.post(
        f"/l/rites/builds/{bid}/import-pob", data={"source": source, "csrf_token": token}
    )


def _confirm(client: TestClient, bid: int, code: str, url: str = "") -> Any:
    return client.post(
        f"/l/rites/builds/{bid}/import-pob/confirm",
        data={"code": code, "url": url, "csrf_token": client.csrf_token},  # type: ignore[attr-defined]
        follow_redirects=False,
    )


def _rows(client: TestClient, bid: int) -> list[sqlite3.Row]:
    conn = _conn(client)
    try:
        return conn.execute(
            "SELECT * FROM build_items WHERE build_id = ? ORDER BY id", (bid,)
        ).fetchall()
    finally:
        conn.close()


def test_import_code_preview_then_confirm(member_client: TestClient, league_id: int) -> None:
    bid = _build(member_client, league_id)
    resp = _preview(member_client, bid, CODE)
    assert resp.status_code == 200
    assert "Huntress" in resp.text and "Ritualist" in resp.text and "90" in resp.text
    assert "Headhunter" in resp.text and "Whirling Slash" in resp.text
    assert 'role="tooltip"' in resp.text and "from PoB" in resp.text
    assert _rows(member_client, bid) == []  # preview saves nothing

    done = _confirm(member_client, bid, CODE)
    assert done.status_code == 303 and "imp_items=" in done.headers["location"]
    rows = _rows(member_client, bid)
    kinds = {r["kind"] for r in rows}
    assert kinds == {"unique", "rare"}  # magic/normal are not imported
    assert {r["source"] for r in rows} == {"user"}
    hh = next(r for r in rows if r["item_name"] == "Headhunter")
    assert json.loads(hh["mods_json"])["explicits"]
    conn = _conn(member_client)
    try:
        build = kb.get_build(conn, bid)
    finally:
        conn.close()
    assert build is not None
    assert build["class_name"] == "Huntress" and build["ascendancy"] == "Ritualist"
    assert any(s["skill_name"] == "Whirling Slash" for s in build["skills"])
    page = member_client.get(done.headers["location"]).text
    assert "PoB imported" in page and "imported</span>" in page


def test_import_is_add_only_and_idempotent(member_client: TestClient, league_id: int) -> None:
    bid = _build(member_client, league_id)
    conn = _conn(member_client)
    try:
        kb.add_build_items(
            conn,
            bid,
            [
                {"slot": None, "item_name": "Headhunter", "kind": "unique", "priority": "core"},
                {"slot": "Belt", "item_name": "Kept Forever", "kind": "unique"},
            ],
        )
        kb.add_build_skills(conn, bid, [{"skill_name": "Whirling Slash"}])
    finally:
        conn.close()
    before = {r["item_name"]: r["id"] for r in _rows(member_client, bid)}
    _confirm(member_client, bid, CODE)
    first = _rows(member_client, bid)
    assert {r["item_name"]: r["id"] for r in first if r["item_name"] in before} == before
    hh = next(r for r in first if r["item_name"] == "Headhunter")
    assert hh["priority"] == "core" and hh["source"] == "research"  # not downgraded
    assert hh["mods_json"] and hh["slot"] == "Belt"  # filled in place
    _confirm(member_client, bid, CODE)
    second = _rows(member_client, bid)
    assert [tuple(r) for r in second] == [tuple(r) for r in first]
    conn = _conn(member_client)
    try:
        skills = conn.execute(
            "SELECT * FROM build_skills WHERE build_id = ? AND skill_name = 'Whirling Slash'",
            (bid,),
        ).fetchall()
    finally:
        conn.close()
    assert len(skills) == 1 and json.loads(skills[0]["supports_json"])  # supports filled in


def test_import_marks_pob_skill_rows_as_import(member_client: TestClient, league_id: int) -> None:
    bid = _build(member_client, league_id)
    conn = _conn(member_client)
    try:
        kb.add_build_skills(conn, bid, [{"skill_name": "Whirling Slash"}], origin="pob")
    finally:
        conn.close()
    conn = _conn(member_client)
    try:
        conn.execute("UPDATE build_skills SET note = 'my note' WHERE build_id = ?", (bid,))
    finally:
        conn.close()
    _confirm(member_client, bid, CODE)
    conn = _conn(member_client)
    try:
        rows = conn.execute(
            "SELECT origin, note FROM build_skills WHERE build_id = ? "
            "AND skill_name = 'Whirling Slash'",
            (bid,),
        ).fetchall()
    finally:
        conn.close()
    assert [(r["origin"], r["note"]) for r in rows] == [("import", "my note")]


def test_import_locked_build_scalars_untouched(member_client: TestClient, league_id: int) -> None:
    bid = _build(member_client, league_id, locked=1, class_name=None, pob_url=None)
    _confirm(member_client, bid, CODE, "https://pobb.in/abc123")
    conn = _conn(member_client)
    try:
        build = kb.get_build(conn, bid)
    finally:
        conn.close()
    assert build is not None
    assert build["class_name"] is None and build["ascendancy"] is None
    assert build["pob_url"] is None
    assert build["items"]  # add-only rows still arrive


def test_import_fills_empty_fields_only_from_valid_url(
    member_client: TestClient, league_id: int
) -> None:
    keep = _build(
        member_client, league_id, name="Keep", class_name="Monk", pob_url="https://pobb.in/keepme1"
    )
    bad = _build(member_client, league_id, name="Bad")
    _confirm(member_client, keep, CODE, "https://pobb.in/other123")
    _confirm(member_client, bad, CODE, "https://evil.example/abc123")
    conn = _conn(member_client)
    try:
        a, b = kb.get_build(conn, keep), kb.get_build(conn, bad)
    finally:
        conn.close()
    assert a is not None and b is not None
    assert a["class_name"] == "Monk" and a["pob_url"] == "https://pobb.in/keepme1"
    assert a["ascendancy"] == "Ritualist"  # was empty
    assert b["pob_url"] is None


def _ref_of(client: TestClient, bid: int) -> dict[str, Any] | None:
    conn = _conn(client)
    try:
        build = kb.get_build(conn, bid)
    finally:
        conn.close()
    assert build is not None
    return build["ref_pob"]


def _set_ref(client: TestClient, bid: int, ref: dict[str, Any], *, locked: bool = False) -> None:
    conn = _conn(client)
    try:
        kb.set_build_ref_pob(conn, bid, ref, replace=True)
        if locked:
            conn.execute("UPDATE builds SET locked = 1 WHERE id = ?", (bid,))
    finally:
        conn.close()


def test_import_sets_reference_pob_when_empty(member_client: TestClient, league_id: int) -> None:
    bid = _build(member_client, league_id)
    _confirm(member_client, bid, CODE, "https://evil.example/abc123")  # url not accepted
    ref = _ref_of(member_client, bid)
    assert ref is not None
    assert ref["url"] is None and ref["level"] == 90 and ref["tree_version"] == "0_2"
    assert ref["source"] == "import"
    assert len(ref["tree_nodes"]) > 50 and ref["items"]


@pytest.mark.parametrize("stored", [{"level": 99, "source": "research"}, {"level": 99}])
def test_import_replaces_research_or_legacy_reference(
    member_client: TestClient, league_id: int, stored: dict[str, Any]
) -> None:
    bid = _build(member_client, league_id)
    _set_ref(member_client, bid, stored)
    _confirm(member_client, bid, CODE)
    ref = _ref_of(member_client, bid)
    assert ref is not None and ref["source"] == "import" and ref["level"] == 90


def test_import_never_overwrites_an_earlier_import_reference(
    member_client: TestClient, league_id: int
) -> None:
    bid = _build(member_client, league_id)
    first = {"level": 5, "source": "import", "marker": True}
    _set_ref(member_client, bid, first)
    _confirm(member_client, bid, CODE)
    assert _ref_of(member_client, bid) == first


def test_import_sets_reference_on_locked_build(member_client: TestClient, league_id: int) -> None:
    bid = _build(member_client, league_id)
    _set_ref(member_client, bid, {"level": 99, "source": "research"}, locked=True)
    _confirm(member_client, bid, CODE)
    ref = _ref_of(member_client, bid)
    assert ref is not None and ref["source"] == "import" and ref["level"] == 90


def test_import_link_uses_fetcher(member_client: TestClient, league_id: int) -> None:
    bid = _build(member_client, league_id)
    fake = FakeFetcher()
    _use_fetcher(member_client, fake)
    resp = _preview(member_client, bid, "https://pobb.in/Abc123xy/")
    assert resp.status_code == 200 and "Ritualist" in resp.text
    assert fake.urls == ["https://pobb.in/Abc123xy"] and fake.closed
    assert 'name="url" value="https://pobb.in/Abc123xy"' in resp.text
    sig = re.search(r'name="sig" value="([0-9a-f]{64})"', resp.text)
    assert sig
    member_client.post(
        f"/l/rites/builds/{bid}/import-pob/confirm",
        data={
            "code": CODE,
            "url": "https://pobb.in/Abc123xy",
            "sig": sig.group(1),
            "csrf_token": member_client.csrf_token,  # type: ignore[attr-defined]
        },
        follow_redirects=False,
    )
    conn = _conn(member_client)
    try:
        build = kb.get_build(conn, bid)
    finally:
        conn.close()
    assert build is not None and build["pob_url"] == "https://pobb.in/Abc123xy"


@pytest.mark.parametrize(
    "source",
    [
        "https://evil.example/abc12345",
        "https://pobb.in.evil.example/abc12345",
        "https://evilpobb.in/abc12345",
        "https://pobb.in/raw/abc12345",
        "https://pobb.in/abc12345/raw",
        "https://pobb.in@evil.example/abc12345",
        "https://pobb.in:8443/abc12345",
        "https://pobb.in:abc/abc12345",
        "pobb.in:99999999/abc12345",
        "https://pobb.in/json",
        "http://127.0.0.1/abc12345 https://pobb.in/abc12345",
        "https://example.com/?u=https://pobb.in/abc12345",
        "ftp://pobb.in/abc12345",
    ],
)
def test_import_rejects_other_links(member_client: TestClient, league_id: int, source: str) -> None:
    bid = _build(member_client, league_id)
    fake = FakeFetcher()
    _use_fetcher(member_client, fake)
    resp = _preview(member_client, bid, source)
    assert resp.status_code == 400
    assert "pobb.in" in resp.text and 'role="alert"' in resp.text
    assert fake.urls == []  # nothing was fetched


def test_import_friendly_errors(member_client: TestClient, league_id: int) -> None:
    bid = _build(member_client, league_id)
    bad = _preview(member_client, bid, "eN" + "A" * 300)
    assert bad.status_code == 400 and "valid Path of Building code" in bad.text
    empty = _preview(member_client, bid, "   ")
    assert empty.status_code == 400
    fake = FakeFetcher(status="blocked")
    _use_fetcher(member_client, fake)
    blocked = _preview(member_client, bid, "https://pobb.in/abc12345")
    assert blocked.status_code == 400 and "paste it here instead" in blocked.text
    _use_fetcher(member_client, FakeFetcher(text="no code at all"))
    nocode = _preview(member_client, bid, "https://pobb.in/abc12345")
    assert nocode.status_code == 400 and "No PoB code" in nocode.text
    garbage = _confirm(member_client, bid, "not a code")
    assert garbage.status_code == 400
    link_confirm = _confirm(member_client, bid, "https://pobb.in/abc12345")
    assert link_confirm.status_code == 400
    assert _rows(member_client, bid) == []


def test_import_requires_csrf_and_login(
    member_client: TestClient, client: TestClient, league_id: int
) -> None:
    bid = _build(member_client, league_id)
    assert _preview(member_client, bid, CODE, token="wrong").status_code == 403
    no_token = member_client.post(
        f"/l/rites/builds/{bid}/import-pob/confirm", data={"code": CODE}, follow_redirects=False
    )
    assert no_token.status_code == 403
    assert _rows(member_client, bid) == []
    anon = client.post(
        f"/l/rites/builds/{bid}/import-pob", data={"source": CODE}, follow_redirects=False
    )
    assert anon.status_code in (303, 401, 403)


def test_import_other_league_404(member_client: TestClient, league_id: int) -> None:
    conn = _conn(member_client)
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES ('other', 'Other', 'current')"
        )
    finally:
        conn.close()
    bid = _build(member_client, league_id)
    resp = member_client.post(
        f"/l/other/builds/{bid}/import-pob",
        data={"source": CODE, "csrf_token": member_client.csrf_token},  # type: ignore[attr-defined]
    )
    assert resp.status_code == 404


def test_import_rate_limited(
    member_client: TestClient, league_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pob_import_routes, "IMPORT_LIMIT", 2)
    bid = _build(member_client, league_id)
    assert _preview(member_client, bid, CODE).status_code == 200
    assert _preview(member_client, bid, CODE).status_code == 200
    third = _preview(member_client, bid, CODE)
    assert third.status_code == 429 and "Too many imports" in third.text
    assert _confirm(member_client, bid, CODE).status_code == 429
    assert _rows(member_client, bid) == []


# ----------------------------------------------------------------------------- phones / CSP


def test_tooltip_assets_phone_ready(member_client: TestClient, league_id: int) -> None:
    bid = _build(member_client, league_id)
    page = member_client.get(f"/l/rites/builds/{bid}").text
    assert re.search(r'<script src="/static/items\.js"', page)
    assert "<script>" not in page and " onclick=" not in page  # no inline script
    css = member_client.get("/static/app.css").text
    sheet = re.search(r"@media \(max-width: 600px\)\s*\{[^@]*\.item-card[^}]*position: fixed", css)
    assert sheet, "item cards become a fixed bottom sheet on phones"
    assert "bottom: 0" in css and "max-width: calc(100vw - 1rem)" in css
    js = member_client.get("/static/items.js")
    assert js.status_code == 200 and "item-tip" in js.text
    # the import form scrolls inside the page, tables inside .table-wrap
    assert 'class="import-box"' in page
    assert 'closest(".item-card")' in js.text and "tips-hold" in js.text and "tips-hold" in css


def test_import_confirm_url_is_bound_to_code(member_client: TestClient, league_id: int) -> None:
    fake = FakeFetcher()
    _use_fetcher(member_client, fake)
    bid = _build(member_client, league_id, name="Signed")
    other = _build(member_client, league_id, name="Forged")
    page = _preview(member_client, bid, "https://pobb.in/Abc123xy").text
    sig = re.search(r'name="sig" value="([0-9a-f]{64})"', page)
    assert sig
    url = "https://pobb.in/Abc123xy"

    def confirm(target: int, code: str, u: str, s: str) -> None:
        member_client.post(
            f"/l/rites/builds/{target}/import-pob/confirm",
            data={"code": code, "url": u, "sig": s, "csrf_token": member_client.csrf_token},  # type: ignore[attr-defined]
            follow_redirects=False,
        )

    def pob_url(target: int) -> str | None:
        conn = _conn(member_client)
        try:
            row = conn.execute("SELECT pob_url FROM builds WHERE id = ?", (target,)).fetchone()
        finally:
            conn.close()
        return row[0]

    confirm(other, CODE, url, sig.group(1))  # signature is for another build
    assert pob_url(other) is None
    confirm(bid, CODE, "https://pobb.in/Zzz999zz", sig.group(1))  # other url
    assert pob_url(bid) is None
    confirm(bid, CODE, url, "")  # unsigned
    assert pob_url(bid) is None
    assert _rows(member_client, bid)  # the code itself is still imported
    confirm(bid, CODE, url, sig.group(1))
    assert pob_url(bid) == url


def test_import_redirect_counts_clamped(
    member_client: TestClient, league_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    bid = _build(member_client, league_id)
    monkeypatch.setattr(
        pob_import_routes,
        "apply_import",
        lambda *a, **k: {
            "items_added": 5000,
            "items_updated": 7,
            "skills_added": 3000,
            "skills_updated": 0,
        },
    )
    resp = _confirm(member_client, bid, CODE)
    assert resp.headers["location"].endswith("?imp_items=1000&imp_skills=1000")
    assert member_client.get(resp.headers["location"]).status_code == 200


def test_import_item_cap(member_client: TestClient, league_id: int) -> None:
    from poe2gp.research.pob import PobBuild, PobItem

    items = tuple(
        PobItem(f"Rare {n}", "Ring", "rare", f"Ring {n}", (), ("+1 to all",)) for n in range(500)
    )
    pob = PobBuild("Monk", None, 1, None, None, items, ())
    assert len(pob_import_routes.importable_items(pob)) == pob_import_routes.MAX_IMPORT_ITEMS
