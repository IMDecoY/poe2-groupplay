"""Build planner pages (spec T4): read-only group view, paste evaluation, bought flow, limits."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from poe2gp import auth, db, planner
from poe2gp.auth import User
from poe2gp.config import Settings
from poe2gp.pob_engine.codec import xml_to_code
from poe2gp.pob_engine.types import (
    EngineBusy,
    EngineError,
    EngineInputError,
    EngineUnavailable,
    EvalResult,
    Swap,
)
from poe2gp.web import planner_routes, planner_view
from poe2gp.web.pob_import_routes import pob_fetcher_factory

XML = "<PathOfBuilding2><Character Name='Test'/></PathOfBuilding2>"
CODE = xml_to_code(XML)
_NOISE = "".join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(20))
# long enough (and incompressible) to be found as a code inside a fetched pobb.in page
PAGE_CODE = xml_to_code(XML.replace("</Path", "<Notes>" + _NOISE + "</Notes></Path"))
ITEM = (
    "Item Class: Shields\nRarity: Unique\nNightfall\nGlacial Fortress\n--------\n"
    "Item Level: 82\n--------\n+12 to Strength\n15% increased Block chance <b>x</b>\n"
)
SLUG = "plan-league"
FIXTURES = Path(__file__).parent / "fixtures" / "pob"


class FakeEngine:
    """Canned PoB: the item swap raises EHP and cold res and leaves the new item's socket empty."""

    def __init__(self, *, available: bool = True) -> None:
        self._available = available
        self.fail: Exception | None = None
        self.evaluations = 0

    def available(self) -> bool:
        return self._available

    def evaluate(
        self, pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()
    ) -> EvalResult:
        if self.fail is not None:
            exc, self.fail = self.fail, None  # one failure, then healthy again
            raise exc
        if not self._available:
            raise EngineUnavailable("PoB engine not installed")
        self.evaluations += 1
        swapped = bool(swaps) or "<Swapped" in pob_xml
        keep = bool(swaps) and swaps[0].keep_runes
        stats: dict[str, float | None] = {
            "TotalEHP": 60_000.0 + (12_000.0 if swapped else 0.0) + 10 * len(custom_mods),
            "Life": 5000.0 + (100.0 if swapped else 0.0),
            "PhysicalMaximumHitTaken": 7000.0,
            "FireMaximumHitTaken": 20000.0,
            "ColdMaximumHitTaken": 14000.0,
            "LightningMaximumHitTaken": 8000.0,
            "ChaosMaximumHitTaken": None,
            "FireResist": 75.0,
            "FireResistMax": 75.0,
            "FireResistOverCap": 16.0,
            "ColdResist": 75.0 if swapped else 54.0,
            "ColdResistMax": 75.0,
            "ColdResistOverCap": 0.0,
            "LightningResist": -170.0,
            "LightningResistMax": 75.0,
            "LightningResistOverCap": 0.0,
            "ChaosResist": 29.0,
            "ReqStr": 147.0,
            "Str": 212.0,
            "Spirit": 100.0,
            "SpiritUnreserved": 5.0,
        }
        runes = ["+10% to Fire Resistance"] if (not swapped or keep) else []
        return EvalResult(
            stats=stats,
            sources={"FireResist": [("Tree: Prism Guard", 15.0), ("Item: Ring", 30.0)]},
            slots={"Weapon 2": "Nightfall" if swapped else "Svalinn", "Helmet": "Alpha's Howl"},
            sockets={"Weapon 2": {"count": 1, "runes": runes}},
            info={"class": "Sorceress", "ascendancy": "Chronomancer", "level": "94"},
        )

    def list_slots(self, pob_xml: str) -> list[str]:
        return ["Weapon 1", "Weapon 2", "Helmet", "Ring 1", "Jewel 7960"]

    def apply_swaps(self, pob_xml: str, swaps: Sequence[Swap]) -> str:
        return pob_xml.replace("</PathOfBuilding2>", "<Swapped/></PathOfBuilding2>")


@dataclass
class Doc:
    status: str
    text: str
    error: str = ""
    title: str = ""  # goal pages name the build; empty keeps older behaviour


class FakeFetcher:
    def __init__(self, text: str = PAGE_CODE, *, title: str = "") -> None:
        self.text = text
        self.title = title
        self.urls: list[str] = []

    def fetch(self, url: str) -> Doc:
        self.urls.append(url)
        return Doc("ok", self.text, title=self.title)

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------- fixtures


def _client(settings: Settings, name: str, *, admin: bool) -> Iterator[TestClient]:
    from poe2gp.app import create_app

    with TestClient(create_app(settings)) as c:
        conn = db.connect(settings.db_path)
        try:
            uid = auth.create_user(conn, name, "correct-horse-battery", is_admin=admin)
            token = auth.create_session(conn, uid)
            csrf = conn.execute(
                "SELECT csrf_token FROM sessions WHERE user_id = ?", (uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        c.cookies.set(auth.SESSION_COOKIE, token)
        c.csrf_token = csrf  # type: ignore[attr-defined]
        c.uid = uid  # type: ignore[attr-defined]
        yield c


@pytest.fixture
def owner(settings: Settings) -> Iterator[TestClient]:
    yield from _client(settings, "owner", admin=False)


@pytest.fixture
def stranger(settings: Settings) -> Iterator[TestClient]:
    yield from _client(settings, "stranger", admin=False)


@pytest.fixture
def engine(owner: TestClient) -> FakeEngine:
    eng = FakeEngine()
    use_engine(owner, eng)
    return eng


def use_engine(client: TestClient, eng: Any) -> None:
    client.app.dependency_overrides[planner_routes.planner_engine] = lambda: eng  # type: ignore[attr-defined]


def use_fetcher(client: TestClient, fetcher: FakeFetcher) -> None:
    client.app.dependency_overrides[pob_fetcher_factory] = lambda: lambda: fetcher  # type: ignore[attr-defined]


def _db(client: TestClient) -> sqlite3.Connection:
    return db.connect(client.app.state.settings.db_path)  # type: ignore[attr-defined]


def _user(client: TestClient, name: str) -> User:
    return User(id=client.uid, username=name, is_admin=False)  # type: ignore[attr-defined]


def _league(conn: sqlite3.Connection, slug: str = SLUG) -> int:
    row = conn.execute("SELECT id FROM leagues WHERE slug = ?", (slug,)).fetchone()
    if row:
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO leagues (slug, name, status) VALUES (?, ?, 'current')", (slug, slug.title())
    )
    return int(cur.lastrowid or 0)


def make_plan(
    owner: TestClient,
    *,
    slug: str = SLUG,
    title: str = "Chrono tank",
    goal_text: str = "",
    steps: bool = False,
) -> planner.Plan:
    conn = _db(owner)
    try:
        eng = FakeEngine()
        user = _user(owner, "owner")
        plan = planner.create_plan(
            conn,
            league_id=_league(conn, slug),
            user=user,
            title=title,
            char_name="Tester",
            goal_text=goal_text,
        )
        planner.import_snapshot(conn, eng, plan.id, user, code=CODE, role="current")
        if steps:
            planner.set_steps(
                conn,
                eng,
                plan.id,
                user,
                [
                    {
                        "title": "Nightfall",
                        "kind": "gear",
                        "slot": "Weapon 2",
                        "item_text": ITEM,
                        "est_cost": "18 div",
                        "trade_url": "https://www.pathofexile.com/trade2/search/x",
                    },
                    {"title": "Respec cold nodes", "kind": "tree", "custom_mods": ["+5 to Dex"]},
                ],
            )
        return planner.get_plan(conn, plan.id)
    finally:
        conn.close()


def post(client: TestClient, url: str, data: dict[str, Any] | None = None, **kw: Any) -> Any:
    form = {"csrf_token": client.csrf_token, **(data or {})}  # type: ignore[attr-defined]
    return client.post(url, data=form, follow_redirects=False, **kw)


def plan_url(plan: planner.Plan, slug: str = SLUG) -> str:
    return f"/l/{slug}/planner/{plan.id}"


HX = {"HX-Request": "true"}


# --------------------------------------------------------------------------- T4.1


def test_group_read_only(owner: TestClient, stranger: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner, goal_text="Cap <script>alert(1)</script> res", steps=True)
    use_engine(stranger, engine)

    mine = owner.get(plan_url(plan))
    assert mine.status_code == 200
    assert 'id="paste-form"' in mine.text  # the owner has the paste box
    assert "Edit step" in mine.text

    seen = stranger.get(plan_url(plan))
    assert seen.status_code == 200
    assert "Chrono tank" in seen.text
    assert "read only" in seen.text
    for hidden in ('id="paste-form"', "Edit step", "/eval", "Delete this step", "Plan settings"):
        assert hidden not in seen.text
    # goal text is shown escaped, never as markup
    assert "<script>alert(1)</script>" not in seen.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in seen.text

    group = stranger.get(f"/l/{SLUG}/planner?tab=group")
    assert "Chrono tank" in group.text
    assert "Chrono tank" not in stranger.get(f"/l/{SLUG}/planner").text  # "Mine" tab is empty


# --------------------------------------------------------------------------- T4.2


def test_paste_renders_delta(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    r = post(
        owner,
        plan_url(plan) + "/eval",
        {"slot": "Weapon 2", "item_text": ITEM},
        headers=HX,
    )
    assert r.status_code == 200
    html = r.text
    assert "60,000" in html and "72,000" in html  # EHP before and after
    assert "+12,000" in html
    assert "pl-d-good" in html  # green rows
    assert "Cold resistance" in html and "54%" in html and "75%" in html
    assert "Nightfall" in html and 'class="item-card' in html  # the item card
    assert "&lt;b&gt;x&lt;/b&gt;" in html and "<b>x</b>" not in html  # item text escaped
    assert "Empty sockets" in html and "Recalculate with the old runes" in html
    assert "Bought" in html and "Keep as candidate" in html and "Discard" in html
    assert "Lightning" not in html or "error" not in html.lower()
    # nothing was stored by a preview
    conn = _db(owner)
    try:
        assert planner.list_candidates(conn, plan.id) == []
    finally:
        conn.close()

    # "recalculate with the old runes" removes the warning
    again = post(
        owner,
        plan_url(plan) + "/eval",
        {"slot": "Weapon 2", "item_text": ITEM, "keep_runes": "1"},
        headers=HX,
    )
    assert again.status_code == 200
    assert "Recalculate with the old runes" not in again.text
    assert "old item" in again.text

    # without htmx the whole page comes back with the result in it
    full = post(owner, plan_url(plan) + "/eval", {"slot": "Weapon 2", "item_text": ITEM})
    assert full.status_code == 200 and "<h1>" in full.text and "Effective HP" in full.text


def test_slot_preselect_from_item_class(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    # no slot posted: the Item Class line decides (Shields -> Weapon 2)
    r = post(owner, plan_url(plan) + "/eval", {"slot": "", "item_text": ITEM}, headers=HX)
    assert r.status_code == 200 and "Weapon 2" in r.text
    assert planner_view.slot_from_text(ITEM, ["Weapon 2"]) == "Weapon 2"
    assert planner_view.slot_from_text("Item Class: Jewels\n", ["Weapon 2"]) == ""
    page = owner.get(plan_url(plan)).text
    assert "data-slot-map=" in page and "Jewel sockets" in page and "Socket 7960" in page
    # no slot and no usable Item Class: asked to pick one
    r = post(owner, plan_url(plan) + "/eval", {"item_text": "Rarity: Rare\nX\nY"}, headers=HX)
    assert r.status_code == 400 and "Pick the slot" in r.text


# --------------------------------------------------------------------------- T4.3


def test_bought_flow(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner, steps=True)
    conn = _db(owner)
    try:
        step_id = planner.get_steps(conn, plan.id)[0].id
        old_current = planner.get_plan(conn, plan.id).current_snapshot_id
    finally:
        conn.close()

    r = post(
        owner,
        plan_url(plan) + "/buy",
        {"slot": "Weapon 2", "item_text": ITEM, "step_id": str(step_id)},
    )
    assert r.status_code == 303
    assert r.headers["location"].startswith(plan_url(plan))

    conn = _db(owner)
    try:
        now = planner.get_plan(conn, plan.id)
        assert now.current_snapshot_id != old_current
        snaps = {s.id: s for s in planner.list_snapshots(conn, plan.id)}
        assert snaps[now.current_snapshot_id].source == "bought"  # type: ignore[index]
        assert snaps[old_current].role == "history"  # type: ignore[index]
        assert planner.get_steps(conn, plan.id)[0].status == "bought"
        assert planner.list_candidates(conn, plan.id, status="bought")
    finally:
        conn.close()
    page = owner.get(r.headers["location"]).text
    assert "Marked as bought" in page and "bought" in page

    # keep-the-runes purchase goes through the engine swap and still ends in a new snapshot
    r2 = post(
        owner,
        plan_url(plan) + "/buy",
        {"slot": "Weapon 2", "item_text": ITEM, "keep_runes": "1"},
    )
    assert r2.status_code == 303
    conn = _db(owner)
    try:
        assert len(planner.list_snapshots(conn, plan.id)) == 3
    finally:
        conn.close()


def test_candidate_keep_bought_discard(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    r = post(owner, plan_url(plan) + "/candidates", {"slot": "Weapon 2", "item_text": ITEM})
    assert r.status_code == 303 and r.headers["location"].endswith("#candidates")
    conn = _db(owner)
    try:
        cands = planner.list_candidates(conn, plan.id, status="open")
        assert len(cands) == 1
        cid = cands[0].id
    finally:
        conn.close()
    page = owner.get(plan_url(plan)).text
    assert "Candidates" in page and "Nightfall" in page and f"/candidates/{cid}/bought" in page

    d = post(owner, plan_url(plan) + f"/candidates/{cid}/discard")
    assert d.status_code == 303
    conn = _db(owner)
    try:
        assert planner.list_candidates(conn, plan.id, status="discarded")
    finally:
        conn.close()


# --------------------------------------------------------------------------- T4.4


def test_engine_missing(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner, steps=True)
    missing = FakeEngine(available=False)
    use_engine(owner, missing)

    page = owner.get(plan_url(plan))
    assert page.status_code == 200
    assert "PoB engine not installed" in page.text
    assert "Effective HP" in page.text  # stored numbers still show
    assert "{{" not in page.text and "{%" not in page.text
    lst = owner.get(f"/l/{SLUG}/planner")
    assert lst.status_code == 200 and "PoB engine not installed" in lst.text

    for url, data in (
        (plan_url(plan) + "/eval", {"slot": "Weapon 2", "item_text": ITEM}),
        (plan_url(plan) + "/buy", {"slot": "Weapon 2", "item_text": ITEM}),
        (plan_url(plan) + "/recalc", {}),
        (f"/l/{SLUG}/planner", {"title": "New", "source": CODE}),
    ):
        r = post(owner, url, data, headers=HX)
        assert r.status_code == 503, url
        assert "PoB engine not installed" in r.text, url
    # a step can still be added; its numbers wait for the engine and the page says so
    added = post(owner, plan_url(plan) + "/steps", {"title": "Another", "kind": "gear"})
    assert added.status_code == 303
    assert "step_saved_norecalc" in added.headers["location"]
    again = owner.get(added.headers["location"])
    assert again.status_code == 200 and "numbers were not recalculated" in again.text
    conn = _db(owner)
    try:
        assert len(planner.list_plans(conn, _league(conn))) == 1  # the failed create left nothing
    finally:
        conn.close()


def test_engine_input_error_is_400(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    engine.fail = EngineInputError("item is not a valid item: no rarity line")
    r = post(owner, plan_url(plan) + "/eval", {"slot": "Weapon 2", "item_text": ITEM}, headers=HX)
    assert r.status_code == 400
    assert "no rarity line" in r.text
    assert r.headers.get("x-planner-fragment") == "1"

    engine.fail = EngineBusy("PoB engine busy")
    r = post(owner, plan_url(plan) + "/eval", {"slot": "Weapon 2", "item_text": ITEM}, headers=HX)
    assert r.status_code == 503 and "calculator is busy" in r.text

    engine.fail = EngineError("lua stack /secret/path blew up")
    r = post(owner, plan_url(plan) + "/eval", {"slot": "Weapon 2", "item_text": ITEM}, headers=HX)
    assert r.status_code == 503
    assert "secret" not in r.text  # engine internals are not shown


# --------------------------------------------------------------------------- T4.5


def test_rate_limit(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    url = plan_url(plan) + "/eval"
    data = {"slot": "Weapon 2", "item_text": ITEM}
    for i in range(30):
        assert post(owner, url, data, headers=HX).status_code == 200, i
    r = post(owner, url, data, headers=HX)
    assert r.status_code == 429
    assert "30 evaluations" in r.text


def test_engine_error_counts_five(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    url = plan_url(plan) + "/eval"
    data = {"slot": "Weapon 2", "item_text": ITEM}
    engine.fail = EngineError("PoB engine timed out")
    assert post(owner, url, data, headers=HX).status_code == 503  # uses 5 of the 30
    for i in range(25):
        assert post(owner, url, data, headers=HX).status_code == 200, i
    assert post(owner, url, data, headers=HX).status_code == 429


# --------------------------------------------------------------------------- T4.6


def test_pobb_validation(owner: TestClient, engine: FakeEngine) -> None:
    fetcher = FakeFetcher()
    use_fetcher(owner, fetcher)
    url = f"/l/{SLUG}/planner"
    with db.connect(owner.app.state.settings.db_path) as c:  # type: ignore[attr-defined]
        _league(c)
    bad = [
        "https://pobb.in/u/someone/builds",  # a user page, not a build
        "https://pobb.in.evil.example/abcdef1",  # look-alike host
        "https://evil.example/pobb.in/abcdef1",
        "http://169.254.169.254/pobb.in/abcdef1",
    ]
    for source in bad:
        r = post(owner, url, {"title": "T", "source": source})
        assert r.status_code == 400, source
        assert "pobb.in" in r.text, source
    assert fetcher.urls == []  # nothing was fetched for any of them

    ok = post(
        owner, url, {"title": "Fine", "char_name": "Hero", "source": "https://pobb.in/abcdef1"}
    )
    assert ok.status_code == 303, ok.text[-600:]
    assert fetcher.urls == ["https://pobb.in/abcdef1"]
    conn = _db(owner)
    try:
        plan = planner.list_plans(conn, _league(conn))[0]
        snap = planner.get_current(conn, plan)
        assert snap is not None and snap.source == "pobb" and snap.pob_url == fetcher.urls[0]
    finally:
        conn.close()

    # a raw PoB code works too, and a title is required
    assert post(owner, url, {"title": "Code", "source": CODE}).status_code == 303
    assert post(owner, url, {"title": " ", "source": CODE}).status_code == 400
    assert post(owner, url, {"title": "x", "source": "not a code at all"}).status_code == 400


# --------------------------------------------------------------------------- security


def test_csrf_required_on_every_post(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner, steps=True)
    conn = _db(owner)
    try:
        sid = planner.get_steps(conn, plan.id)[0].id
    finally:
        conn.close()
    base = plan_url(plan)
    conn = _db(owner)
    try:
        planner.set_targets(
            conn, plan.id, _user(owner, "owner"), [{"stat": "FireResist", "op": ">=", "value": 75}]
        )
        tid = planner.get_targets(conn, plan_id=plan.id)[0].id
    finally:
        conn.close()
    urls = [
        f"/l/{SLUG}/planner",
        base + "/targets",
        base + f"/targets/{tid}/delete",
        base + "/settings",
        base + "/delete",
        base + "/import",
        base + "/goal",
        base + "/goal/clear",
        base + "/eval",
        base + "/candidates",
        base + "/buy",
        base + "/candidates/1/bought",
        base + "/candidates/1/discard",
        base + "/candidates/1/recalc",
        base + "/recalc",
        base + "/steps",
        base + f"/steps/{sid}/status",
        base + f"/steps/{sid}/move",
        base + f"/steps/{sid}/edit",
        base + f"/steps/{sid}/delete",
    ]
    for url in urls:
        r = owner.post(url, data={"title": "x"}, follow_redirects=False)
        assert r.status_code == 403, url
    conn = _db(owner)
    try:
        assert len(planner.get_steps(conn, plan.id)) == 2  # nothing happened
    finally:
        conn.close()


def test_non_owner_post_is_403(owner: TestClient, stranger: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner, steps=True)
    use_engine(stranger, engine)
    conn = _db(owner)
    try:
        sid = planner.get_steps(conn, plan.id)[0].id
    finally:
        conn.close()
    base = plan_url(plan)
    conn = _db(owner)
    try:
        user = _user(owner, "owner")
        planner.evaluate_candidate(conn, engine, plan.id, user, slot="Weapon 2", item_text=ITEM)
        cid = planner.list_candidates(conn, plan.id)[0].id
        planner.set_targets(conn, plan.id, user, [{"stat": "FireResist", "op": ">=", "value": 75}])
        tid = planner.get_targets(conn, plan_id=plan.id)[0].id
    finally:
        conn.close()
    edit = {"title": "Hijacked", "kind": "gear"}
    for url, data in (
        (base + f"/candidates/{cid}/bought", {}),
        (base + f"/candidates/{cid}/discard", {}),
        (base + f"/candidates/{cid}/recalc", {}),
        (base + f"/steps/{sid}/edit", edit),
        (base + "/targets", {"stat": "ColdResist", "op": ">=", "value": "75"}),
        (base + f"/targets/{tid}/delete", {}),
        (base + "/eval", {"slot": "Weapon 2", "item_text": ITEM}),
        (base + "/buy", {"slot": "Weapon 2", "item_text": ITEM}),
        (base + "/settings", {"title": "Mine now"}),
        (base + "/delete", {}),
        (base + "/import", {"source": CODE}),
        (base + "/goal", {"source": CODE}),
        (base + "/goal/clear", {}),
        (base + "/recalc", {}),
        (base + "/steps", {"title": "x", "kind": "gear"}),
        (base + f"/steps/{sid}/status", {"status": "done"}),
        (base + f"/steps/{sid}/move", {"direction": "down"}),
        (base + f"/steps/{sid}/delete", {}),
    ):
        assert post(stranger, url, data).status_code == 403, url
    conn = _db(owner)
    try:
        assert planner.get_plan(conn, plan.id).title == "Chrono tank"
        assert [s.title for s in planner.get_steps(conn, plan.id)][0] == "Nightfall"
        assert [c.status for c in planner.list_candidates(conn, plan.id)] == ["open"]
        assert len(planner.get_targets(conn, plan_id=plan.id)) == 1
    finally:
        conn.close()


def test_ids_must_belong_to_plan_and_league(owner: TestClient, engine: FakeEngine) -> None:
    plan_a = make_plan(owner, title="A", steps=True)
    plan_b = make_plan(owner, title="B", steps=True)
    other_league = make_plan(owner, slug="other-league", title="C")
    conn = _db(owner)
    try:
        step_b = planner.get_steps(conn, plan_b.id)[0].id
        eng = FakeEngine()
        planner.evaluate_candidate(
            conn, eng, plan_b.id, _user(owner, "owner"), slot="Weapon 2", item_text=ITEM
        )
        cand_b = planner.list_candidates(conn, plan_b.id)[0].id
    finally:
        conn.close()

    # the plan of another league is invisible under this league's URL (and the other way round)
    assert owner.get(plan_url(other_league, SLUG)).status_code == 404
    assert owner.get(plan_url(plan_a, "other-league")).status_code == 404
    assert post(owner, plan_url(other_league, SLUG) + "/delete").status_code == 404
    assert post(owner, plan_url(plan_a, "other-league") + "/recalc").status_code == 404
    assert owner.get(f"/l/{SLUG}/planner/99999").status_code == 404

    # a step or candidate of plan B through plan A's URL
    for path, data in (
        (f"/steps/{step_b}/status", {"status": "done"}),
        (f"/steps/{step_b}/move", {"direction": "up"}),
        (f"/steps/{step_b}/edit", {"title": "x", "kind": "gear"}),
        (f"/steps/{step_b}/delete", {}),
        (f"/candidates/{cand_b}/bought", {}),
        (f"/candidates/{cand_b}/discard", {}),
        (f"/candidates/{cand_b}/recalc", {}),
    ):
        assert post(owner, plan_url(plan_a) + path, data).status_code == 404, path
    # a step id of another plan in the paste form's "for step"
    r = post(
        owner,
        plan_url(plan_a) + "/eval",
        {"slot": "Weapon 2", "item_text": ITEM, "step_id": str(step_b)},
        headers=HX,
    )
    assert r.status_code == 404
    conn = _db(owner)
    try:
        assert planner.get_steps(conn, plan_b.id)[0].status == "planned"
    finally:
        conn.close()


# --------------------------------------------------------------------------- steps


def test_step_reorder_status_edit_delete(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner, steps=True)
    base = plan_url(plan)
    conn = _db(owner)
    try:
        first, second = [s.id for s in planner.get_steps(conn, plan.id)]
    finally:
        conn.close()

    r = post(owner, base + f"/steps/{first}/move", {"direction": "down"})
    assert r.status_code == 303
    conn = _db(owner)
    try:
        assert [s.id for s in planner.get_steps(conn, plan.id)] == [second, first]
    finally:
        conn.close()
    post(owner, base + f"/steps/{first}/move", {"direction": "up"})

    assert post(owner, base + f"/steps/{first}/status", {"status": "next"}).status_code == 303
    assert post(owner, base + f"/steps/{first}/status", {"status": "bogus"}).status_code == 400
    r = post(
        owner,
        base + f"/steps/{second}/edit",
        {
            "title": "Respec <b>cold</b>",
            "kind": "tree",
            "detail": "swap two nodes",
            "est_cost": "free",
            "trade_url": "javascript:alert(1)",
        },
    )
    assert r.status_code == 400  # only http(s) trade links
    r = post(
        owner,
        base + f"/steps/{second}/edit",
        {
            "title": "Respec <b>cold</b>",
            "kind": "tree",
            "detail": "swap two nodes",
            "est_cost": "free",
            "trade_url": "https://example.org/t",
            "custom_mods": "+8 to Dex\n+3 to Int",
        },
    )
    assert r.status_code == 303
    conn = _db(owner)
    try:
        steps = {s.id: s for s in planner.get_steps(conn, plan.id)}
        assert steps[first].status == "next"
        assert steps[second].title == "Respec <b>cold</b>"
        assert steps[second].custom_mods == ["+8 to Dex", "+3 to Int"]
    finally:
        conn.close()
    page = owner.get(base).text
    assert "Respec &lt;b&gt;cold&lt;/b&gt;" in page and "Respec <b>cold</b>" not in page
    assert 'rel="noopener noreferrer"' in page and 'target="_blank"' in page
    assert "EHP +12,000" in page  # expected gain of Nightfall against the current build

    assert post(owner, base + f"/steps/{second}/delete").status_code == 303
    conn = _db(owner)
    try:
        assert [s.id for s in planner.get_steps(conn, plan.id)] == [first]
    finally:
        conn.close()


def test_step_add_and_stale_recalc(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner, steps=True)
    base = plan_url(plan)
    r = post(owner, base + "/steps", {"title": "Buy a ring", "kind": "gear", "slot": "Ring 1"})
    assert r.status_code == 303
    # importing a new current build makes the old calculations stale, then they can be redone
    assert post(owner, base + "/import", {"source": CODE}).status_code == 303
    r = post(owner, base + "/recalc")
    assert r.status_code == 303 and "recalculated" in r.headers["location"]
    conn = _db(owner)
    try:
        assert len(planner.get_steps(conn, plan.id)) == 3
        assert planner.stale_summary(conn, plan.id) == {"candidates": [], "steps": []}
    finally:
        conn.close()


def test_plan_edit_and_delete(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    r = post(
        owner, base + "/settings", {"title": "Renamed", "goal_text": "Tank", "overcap_warn": "5"}
    )
    assert r.status_code == 303, r.text[-500:]
    assert "Renamed" in owner.get(base).text
    assert post(owner, base + "/settings", {"title": "", "overcap_warn": "5"}).status_code == 400
    d = post(owner, base + "/delete")
    assert d.status_code == 303 and d.headers["location"] == f"/l/{SLUG}/planner"
    assert owner.get(base).status_code == 404


def test_stat_board_shows_targets_and_goal(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    conn = _db(owner)
    try:
        user = _user(owner, "owner")
        planner.set_targets(
            conn,
            plan.id,
            user,
            [
                {"stat": "LightningResist", "op": "<=", "value": -200},
                {"stat": "TotalEHP", "op": ">=", "value": 90_000},
            ],
        )
        planner.import_snapshot(conn, engine, plan.id, user, code=CODE, role="goal")
    finally:
        conn.close()
    html = owner.get(plan_url(plan)).text
    assert "Lightning resistance &lt;= -200%" in html  # the target chip
    assert "30 points lower to go" in html  # reads as progress, not as an error
    assert "pl-st-target" in html
    assert "pl-st-missing" in html or "pl-st-ok" in html
    assert "over" in html and "pl-over" in html  # fire at +16 over the cap
    assert "Matches the goal" in html or "Goal:" in html
    assert "{{" not in html and "{%" not in html
    assert "Not an item" not in html


# --------------------------------------------------------------------------- goal build


def test_goal_from_code_and_link(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    r = post(owner, base + "/goal", {"source": CODE, "label": "Guide build"})
    assert r.status_code == 303 and "goal_saved" in r.headers["location"]
    conn = _db(owner)
    try:
        goal = planner.get_goal(conn, planner.get_plan(conn, plan.id))
        assert goal is not None and goal.role == "goal" and goal.label == "Guide build"
    finally:
        conn.close()
    page = owner.get(r.headers["location"]).text
    assert "Goal build saved" in page
    assert "Guide build" in page
    # a pobb.in link is fetched and stored with its url as the goal's source
    fetcher = FakeFetcher()
    use_fetcher(owner, fetcher)
    r = post(owner, base + "/goal", {"source": "https://pobb.in/abcdef1"})
    assert r.status_code == 303 and "goal_saved" in r.headers["location"]
    assert fetcher.urls == ["https://pobb.in/abcdef1"]
    conn = _db(owner)
    try:
        goal = planner.get_goal(conn, planner.get_plan(conn, plan.id))
        assert goal is not None
        assert goal.pob_url == "https://pobb.in/abcdef1" and goal.source == "pobb"
    finally:
        conn.close()
    assert "Open the goal's source" in owner.get(base).text


def test_goal_choice(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    page_text = (
        PAGE_CODE
        + '\n<a href="https://pobb.in/abc111">One</a>\n<a href="https://pobb.in/def222">Two</a>'
    )
    fetcher = FakeFetcher(page_text, title="My Guide")
    use_fetcher(owner, fetcher)
    r = post(owner, base + "/goal", {"source": "https://www.youtube.com/watch?v=abc"})
    assert r.status_code == 200
    assert "My Guide" in r.text and "Use this build" in r.text
    # what the browser will send: each build's link and the page title
    assert 'name="source" value="https://pobb.in/abc111"' in r.text
    assert 'name="source" value="https://pobb.in/def222"' in r.text
    assert r.text.count('name="label" value="My Guide"') == 2
    # a page without a title: named in the question, but never stored as the goal's label
    use_fetcher(owner, FakeFetcher(page_text))
    untitled = post(owner, base + "/goal", {"source": "https://www.youtube.com/watch?v=abc123"})
    assert "That page</strong> has several builds" in untitled.text
    assert 'name="label" value=""' in untitled.text
    use_fetcher(owner, fetcher)
    # choosing one stores it, labelled with the page's title
    r = post(owner, base + "/goal", {"source": "https://pobb.in/abc111", "label": "My Guide"})
    assert r.status_code == 303 and "goal_saved" in r.headers["location"]
    conn = _db(owner)
    try:
        goal = planner.get_goal(conn, planner.get_plan(conn, plan.id))
        assert goal is not None and goal.label == "My Guide"
    finally:
        conn.close()


def test_goal_player_link_paste_step(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    fetcher = FakeFetcher()
    use_fetcher(owner, fetcher)
    r = post(owner, base + "/goal", {"source": "https://poe.ninja/builds/abc"})
    assert r.status_code == 200
    assert "poe.ninja does not allow other sites to read its pages" in r.text
    assert 'name="link" value="https://poe.ninja/builds/abc"' in r.text
    assert fetcher.urls == []  # the paste step is shown without fetching
    # the code pasted next keeps the player link as the goal's source
    r = post(owner, base + "/goal", {"source": CODE, "link": "https://poe.ninja/builds/abc"})
    assert r.status_code == 303 and "goal_saved" in r.headers["location"]
    conn = _db(owner)
    try:
        goal = planner.get_goal(conn, planner.get_plan(conn, plan.id))
        assert goal is not None and goal.pob_url == "https://poe.ninja/builds/abc"
    finally:
        conn.close()


def test_goal_clear(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner, goal_text="Tanky")
    base = plan_url(plan)
    assert post(owner, base + "/goal", {"source": CODE}).status_code == 303
    r = post(owner, base + "/goal/clear")
    assert r.status_code == 303 and "goal_cleared" in r.headers["location"]
    conn = _db(owner)
    try:
        plan = planner.get_plan(conn, plan.id)
        assert planner.get_goal(conn, plan) is None
        assert plan.goal_text == "Tanky"  # the goal text stays; only the build is dropped
    finally:
        conn.close()
    page = owner.get(r.headers["location"]).text
    assert "Goal build removed" in page and "Tanky" in page


def _goal_box(html: str) -> str:
    """Content of the goal panel's textarea."""
    panel = html.split('id="goal"', 1)[1].split("</details>", 1)[0]
    return panel.split("<textarea", 1)[1].split(">", 1)[1].split("</textarea>", 1)[0]


def _goal_snapshots(client: TestClient, plan: planner.Plan) -> int:
    conn = _db(client)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM planner_snapshots WHERE plan_id = ? AND role = 'goal'",
            (plan.id,),
        ).fetchone()[0]
    finally:
        conn.close()


def test_goal_errors(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    missing = FakeEngine(available=False)
    use_engine(owner, missing)
    r = post(owner, base + "/goal", {"source": CODE})
    assert r.status_code == 503 and "PoB engine not installed" in r.text
    assert _goal_box(r.text) == CODE and _goal_snapshots(owner, plan) == 0
    use_engine(owner, engine)
    # bad input: 400, the panel reopens with the input echoed
    bad = "https://pobb.in.evil.example/abcdef1"
    r = post(owner, base + "/goal", {"source": bad})
    assert r.status_code == 400 and "That site is not supported" in r.text
    assert 'id="goal" open' in r.text and _goal_box(r.text) == bad
    assert r.text.count(bad) == 1  # the current-build form stays empty
    # limits: 429, nothing stored, the input still echoed
    _fill_budget(owner, 0)
    r = post(owner, base + "/goal", {"source": CODE})
    assert r.status_code == 429 and "30 evaluations" in r.text
    assert _goal_box(r.text) == CODE
    assert _goal_snapshots(owner, plan) == 0  # the refused goal stored nothing
    # over-long fields give FastAPI's 422, as in the import form
    assert post(owner, base + "/goal", {"source": "x" * 250_001}).status_code == 422
    assert post(owner, base + "/goal", {"link": "y" * 2001}).status_code == 422


def test_list_page_empty_and_create(owner: TestClient, engine: FakeEngine) -> None:
    with db.connect(owner.app.state.settings.db_path) as c:  # type: ignore[attr-defined]
        _league(c)
    page = owner.get(f"/l/{SLUG}/planner")
    assert page.status_code == 200 and "New plan" in page.text and "No plan yet" in page.text
    r = post(owner, f"/l/{SLUG}/planner", {"title": "First", "source": CODE})
    assert r.status_code == 303
    page = owner.get(f"/l/{SLUG}/planner")
    assert "First" in page.text and "60,000" in page.text
    assert owner.get(f"/l/{SLUG}/planner").status_code == 200
    anon = TestClient(owner.app)
    assert anon.get(f"/l/{SLUG}/planner", follow_redirects=False).status_code == 303


# --------------------------------------------------------------------------- fix round (U1-U7)

NIGHTFALL_POB = (FIXTURES / "nightfall_pob.txt").read_text()
SVALINN_GAME = (FIXTURES / "svalinn_game.txt").read_text()


def _card_html(owner: TestClient, plan: planner.Plan, text: str, slot: str = "Weapon 2") -> str:
    r = post(owner, plan_url(plan) + "/eval", {"slot": slot, "item_text": text}, headers=HX)
    assert r.status_code == 200
    return r.text


def test_pob_item_card(owner: TestClient, engine: FakeEngine) -> None:  # U1
    plan = make_plan(owner)
    full = _card_html(owner, plan, NIGHTFALL_POB)
    html = full[full.index('class="pl-itemcard"') : full.index('class="pl-delta"')]  # the card only
    assert "ModRange" not in html and "Unique ID" not in html
    assert '<span class="ic-base">Glacial Fortress</span>' in html
    assert "+40% to Cold Resistance" in html  # the roll (range 1) of +(30-40)%
    assert "13% increased Block chance" in html and "365% increased Armour" in html
    assert "Bonded: +20 to maximum Life" in html and "ic-rune" in html  # rune lines
    assert "Raise Shield" in html  # Grants Skill stays a plain note
    assert "{range" not in html and "{tags" not in html

    card = planner_view.paste_card(NIGHTFALL_POB)
    assert card is not None and card["name"] == "Nightfall" and card["rarity"] == "unique"
    assert card["base_type"] == "Glacial Fortress"
    assert "+12 to Strength" not in card["explicits"]  # that one is a rune line
    assert card["runes"][0].startswith("Bonded:")


def test_game_text_flavour_is_not_a_mod(owner: TestClient, engine: FakeEngine) -> None:  # U2
    plan = make_plan(owner)
    html = _card_html(owner, plan, SVALINN_GAME)
    assert "The priests found the Great Shield" in html
    assert 'class="ic-block ic-flavour"' in html
    assert re.search(r"ic-mod[^>]*>\s*The priests", html) is None
    assert "297(200-300)% increased Armour" in html  # real mods stay mods
    assert "Raise Shield" in html

    card = planner_view.paste_card(SVALINN_GAME)
    assert card is not None and card["name"] == "Svalinn"
    assert card["base_type"] == "Crucible Tower Shield"
    assert all("priests" not in m for m in card["explicits"] + card["implicits"])
    assert card["flavour"] and "priests" in card["flavour"][0]
    # Ctrl+C text (no "{ ... }" headers, no Alt): flavour is still recognised
    plain = "\n".join(ln for ln in SVALINN_GAME.splitlines() if not ln.strip().startswith("{"))
    plain_card = planner_view.paste_card(plain)
    assert plain_card is not None and plain_card["flavour"]
    assert all("priests" not in m for m in plain_card["explicits"] + plain_card["implicits"])


def test_before_value_stays_neutral(owner: TestClient, engine: FakeEngine) -> None:  # U4
    plan = make_plan(owner)
    html = _card_html(owner, plan, ITEM)
    rows = re.findall(r"<tr><th scope=\"row\">.*?</tr>", html, flags=re.S)
    assert rows
    for row in rows:
        cells = re.findall(r"<td class=\"([^\"]*)\">", row)
        assert "pl-d-" not in cells[0] and "pl-d-" not in cells[1]  # before / after
        assert "pl-d-" in cells[2]  # only the change is coloured
    assert '<tr class="pl-d-' not in html


def test_step_without_item_says_so(
    owner: TestClient, stranger: TestClient, engine: FakeEngine
) -> None:  # U5
    plan = make_plan(owner, steps=True)
    conn = _db(owner)
    try:
        planner.add_step(
            conn,
            engine,
            plan.id,
            _user(owner, "owner"),
            {"title": "Buy boots", "kind": "gear", "slot": "Helmet"},
        )
    finally:
        conn.close()
    html = owner.get(plan_url(plan)).text
    assert "No item yet - paste one for this step." in html
    assert html.count("No item yet") == 1  # only the step without an item
    boots = html[html.index("Buy boots") : html.index("</li>", html.index("Buy boots"))]
    assert "pl-gain" not in boots and "EHP after" not in boots
    use_engine(stranger, engine)
    assert "No item yet" in stranger.get(plan_url(plan)).text  # read-only: the hint, no link
    assert "?step=" not in stranger.get(plan_url(plan)).text


def test_extra_mod_lines_and_bought_keeps_runes(
    owner: TestClient, engine: FakeEngine
) -> None:  # U6
    plan = make_plan(owner)
    base = plan_url(plan)
    mods = "+15% of Armour also applies to Lightning Damage\n+5 to Dex"
    seen: list[tuple[int, bool]] = []
    orig = engine.evaluate

    def spy(
        pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()
    ) -> EvalResult:
        seen.append((len(custom_mods), bool(swaps and swaps[0].keep_runes)))
        return orig(pob_xml, swaps, custom_mods)

    engine.evaluate = spy  # type: ignore[method-assign]
    r = post(
        owner,
        base + "/eval",
        {"slot": "Weapon 2", "item_text": ITEM, "custom_mods": mods},
        headers=HX,
    )
    assert r.status_code == 200 and "60,020" not in r.text  # 10 per extra line on the after side
    assert seen[-1] == (2, False)
    assert 'name="custom_mods" value="+15% of Armour also applies to Lightning Damage' in r.text
    too_many = "\n".join(f"+{i} to Dex" for i in range(41))
    bad = post(
        owner,
        base + "/eval",
        {"slot": "Weapon 2", "item_text": ITEM, "custom_mods": too_many},
        headers=HX,
    )
    assert bad.status_code == 400 and "40 extra" in bad.text

    kept = post(
        owner,
        base + "/buy",
        {"slot": "Weapon 2", "item_text": ITEM, "keep_runes": "1", "custom_mods": mods},
    )
    assert kept.status_code == 303
    conn = _db(owner)
    try:
        cand = planner.list_candidates(conn, plan.id, status="bought")[0]
        assert cand.keep_runes is True and cand.custom_mods == mods.splitlines()
        # the history timeline comes from planner.list_history: two builds, newest first
        hist = planner.list_history(conn, plan.id)
        assert [s.source for s in hist] == ["code", "bought"]
    finally:
        conn.close()


def test_history_hides_goals(owner: TestClient, engine: FakeEngine) -> None:  # U6
    plan = make_plan(owner)
    conn = _db(owner)
    try:
        planner.import_snapshot(
            conn, engine, plan.id, _user(owner, "owner"), code=CODE, role="goal", label="GOALBUILD"
        )
    finally:
        conn.close()
    page = owner.get(plan_url(plan)).text
    hist = page[page.index('id="history"') :]
    assert "GOALBUILD" not in hist and "Build import" in hist


def test_targets_form_and_bars(
    owner: TestClient, stranger: TestClient, engine: FakeEngine
) -> None:  # U7
    plan = make_plan(owner)
    base = plan_url(plan)
    page = owner.get(base).text
    assert "Plan settings" in page and f"{base}/targets" in page
    # before any target the lightning bar reads against the cap
    assert "245 short of the cap" in page
    bad = post(owner, base + "/targets", {"stat": "Bogus", "op": "<=", "value": "-200"})
    assert bad.status_code == 400
    assert (
        post(
            owner, base + "/targets", {"stat": "LightningResist", "op": "<=", "value": "x"}
        ).status_code
        == 400
    )
    ok = post(
        owner,
        base + "/targets",
        {"stat": "LightningResist", "op": "<=", "value": "-200", "label": "Doryani"},
    )
    assert ok.status_code == 303
    conn = _db(owner)
    try:
        targets = planner.get_targets(conn, plan_id=plan.id)
        assert [(t.stat, t.op, t.value) for t in targets] == [("LightningResist", "<=", -200.0)]
        tid = targets[0].id
    finally:
        conn.close()
    page = owner.get(base).text
    assert "target &lt;= -200%" in page and "30 points lower to go" in page
    assert "245 short of the cap" not in page
    assert "Lightning resistance &lt;= -200%" in page  # the chip and the settings row
    # replacing the same stat keeps one row; at least / at most both work
    post(owner, base + "/targets", {"stat": "LightningResist", "op": "<=", "value": "-170"})
    page = owner.get(base).text
    assert "target reached" in page  # -170 meets "at most -170": green, not an error
    conn = _db(owner)
    try:
        assert len(planner.get_targets(conn, plan_id=plan.id)) == 1
        tid = planner.get_targets(conn, plan_id=plan.id)[0].id
    finally:
        conn.close()
    # others can not change them; removal works for the owner
    use_engine(stranger, engine)
    assert (
        post(stranger, base + "/targets", {"stat": "Life", "op": ">=", "value": "1"}).status_code
        == 403
    )
    assert post(stranger, base + f"/targets/{tid}/delete").status_code == 403
    assert post(owner, base + f"/targets/{tid + 99}/delete").status_code == 404
    assert post(owner, base + f"/targets/{tid}/delete").status_code == 303
    conn = _db(owner)
    try:
        assert planner.get_targets(conn, plan_id=plan.id) == []
    finally:
        conn.close()
    assert "Plan settings" not in stranger.get(base).text


def test_layout_css_aligns_to_start() -> None:  # U3
    css = (Path(__file__).parents[1] / "src/poe2gp/static/planner.css").read_text()
    assert re.search(r"\.pl-layout \{[^}]*align-items: start", css)


# --------------------------------------------------------------------------- R1 / R2 / R4


def _used(owner: TestClient, prefix: str = "plannereval") -> int:
    conn = _db(owner)
    try:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM login_attempts WHERE username = ?",
                (f"{prefix}:{owner.uid}",),  # type: ignore[attr-defined]
            ).fetchone()[0]
        )
    finally:
        conn.close()


def _fill_budget(owner: TestClient, left: int) -> None:
    """Pretend the user already used all but ``left`` evaluations of the window."""
    conn = _db(owner)
    try:
        key = f"plannereval:{owner.uid}"  # type: ignore[attr-defined]
        ts = auth.iso(auth.utcnow())
        with db.transaction(conn):
            for _ in range(planner_routes.EVAL_LIMIT - left):
                conn.execute(
                    "INSERT INTO login_attempts (username, ip, success, ts) VALUES (?, ?, 0, ?)",
                    (key, key, ts),
                )
    finally:
        conn.close()


def _steps(owner: TestClient, plan: planner.Plan) -> list[planner.Step]:
    conn = _db(owner)
    try:
        return planner.get_steps(conn, plan.id)
    finally:
        conn.close()


def test_step_add_is_rate_limited(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    item_step = {"title": "Nightfall", "kind": "gear", "slot": "Weapon 2", "item_text": ITEM}
    _fill_budget(owner, left=0)
    # a step with nothing to calculate costs nothing, so it still works on an empty budget
    assert post(owner, base + "/steps", {"title": "Farm", "kind": "other"}).status_code == 303
    assert post(owner, base + "/steps", item_step).status_code == 429
    assert [s.title for s in _steps(owner, plan)] == ["Farm"]
    _fill_budget(owner, left=1)
    conn = _db(owner)
    try:
        conn.execute("DELETE FROM login_attempts")
        conn.commit()
    finally:
        conn.close()
    _fill_budget(owner, left=1)
    assert post(owner, base + "/steps", item_step).status_code == 303  # the 30th evaluation
    before = engine.evaluations
    r = post(owner, base + "/steps", item_step)
    assert r.status_code == 429 and "30 evaluations" in r.text
    assert len(_steps(owner, plan)) == 2  # nothing more written
    assert engine.evaluations == before  # and no engine call
    # the existing step still has to be recalculated, so even a plain step is refused now
    assert post(owner, base + "/steps", {"title": "Farm", "kind": "other"}).status_code == 429


def test_recalc_and_import_are_rate_limited(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner, steps=True)  # 2 open steps with an effect
    base = plan_url(plan)
    _fill_budget(owner, left=1)
    r = post(owner, base + "/recalc")
    assert r.status_code == 429 and "30 evaluations" in r.text
    assert _used(owner) == planner_routes.EVAL_LIMIT - 1  # nothing charged for the refusal
    r = post(owner, base + "/import", {"source": CODE})
    assert r.status_code == 429
    conn = _db(owner)
    try:
        assert len(planner.list_snapshots(conn, plan.id)) == 1  # nothing imported
    finally:
        conn.close()
    r = post(owner, base + f"/steps/{_steps(owner, plan)[0].id}/status", {"status": "done"})
    assert r.status_code == 303  # one evaluation left, the remaining open step needs one
    r = post(owner, base + "/buy", {"slot": "Weapon 2", "item_text": ITEM}, headers=HX)
    assert r.status_code == 429
    conn = _db(owner)
    try:
        assert planner.list_candidates(conn, plan.id) == []
    finally:
        conn.close()


def test_create_plan_is_charged_and_limited(owner: TestClient, engine: FakeEngine) -> None:
    _fill_budget(owner, left=0)
    r = post(owner, f"/l/{SLUG}/planner", {"title": "New", "source": CODE})
    assert r.status_code in (404, 429)  # no league yet is also fine
    make_plan(owner)  # creates the league
    r = post(owner, f"/l/{SLUG}/planner", {"title": "New", "source": CODE})
    assert r.status_code == 429 and "30 evaluations" in r.text
    conn = _db(owner)
    try:
        assert [p.title for p in planner.list_plans(conn, _league(conn))] == ["Chrono tank"]
    finally:
        conn.close()


def test_same_slot_steps_both_show_numbers(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    for title in ("Interim shield", "Final shield"):
        r = post(
            owner,
            base + "/steps",
            {"title": title, "kind": "gear", "slot": "Weapon 2", "item_text": ITEM},
        )
        assert r.status_code == 303
    steps = _steps(owner, plan)
    assert [s.title for s in steps] == ["Interim shield", "Final shield"]
    assert all(s.expected and not s.stale for s in steps)
    page = owner.get(base).text
    assert page.count("EHP +12,000") == 1  # the second one adds nothing over the first
    assert "No numbers yet" not in page and "No item yet" not in page


def test_unknown_step_slot_is_400_and_not_saved(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner, steps=True)
    base = plan_url(plan)
    r = post(owner, base + "/steps", {"title": "Bad", "kind": "gear", "slot": "Elbow"})
    assert r.status_code == 400 and "Unknown slot" in r.text
    first = _steps(owner, plan)[0]
    r = post(
        owner, base + f"/steps/{first.id}/edit", {"title": "x", "kind": "gear", "slot": "Elbow"}
    )
    assert r.status_code == 400
    assert len(_steps(owner, plan)) == 2 and _steps(owner, plan)[0].title == "Nightfall"
    # a jewel socket of the build is a valid slot, and so is the empty slot
    ok = post(owner, base + "/steps", {"title": "Jewel", "kind": "jewel", "slot": "Jewel 7960"})
    assert ok.status_code == 303


def test_step_custom_mods_are_capped(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    r = post(
        owner,
        plan_url(plan) + "/steps",
        {"title": "Many", "kind": "tree", "custom_mods": "\n".join(["+1 to Dex"] * 41)},
    )
    assert r.status_code == 400 and "40" in r.text
    assert _steps(owner, plan) == []


def test_too_many_steps_is_a_friendly_400(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    for i in range(planner.MAX_STEPS):
        assert (
            post(owner, plan_url(plan) + "/steps", {"title": f"S{i}", "kind": "other"}).status_code
            == 303
        )
    r = post(owner, plan_url(plan) + "/steps", {"title": "One more", "kind": "other"})
    assert r.status_code == 400 and str(planner.MAX_STEPS) in r.text


def test_failed_recalc_shows_stale_notice_with_200(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    engine.fail = EngineError("lua blew up")
    r = post(
        owner,
        base + "/steps",
        {"title": "Nightfall", "kind": "gear", "slot": "Weapon 2", "item_text": ITEM},
    )
    assert r.status_code == 303 and "step_saved_norecalc" in r.headers["location"]
    page = owner.get(r.headers["location"])
    assert page.status_code == 200
    assert "Numbers not recalculated" in page.text and "numbers were not recalculated" in page.text
    assert "Out of date" in page.text
    # a later successful recalculation clears the notice
    assert post(owner, base + "/recalc").status_code == 303
    assert "Numbers not recalculated" not in owner.get(base).text


def test_busy_engine_is_not_charged_five(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    url = plan_url(plan) + "/eval"
    data = {"slot": "Weapon 2", "item_text": ITEM}
    engine.fail = EngineBusy("PoB engine busy")
    r = post(owner, url, data, headers=HX)
    assert r.status_code == 503 and "calculator is busy" in r.text
    assert _used(owner) == 1  # the one evaluation, no restart surcharge
    engine.fail = EngineError("PoB engine timed out")
    assert post(owner, url, data, headers=HX).status_code == 503
    assert _used(owner) == 1 + planner_routes.ENGINE_FAILURE_COST


def test_foreign_step_in_eval_is_404(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    other = make_plan(owner, title="Other", steps=True)
    foreign = _steps(owner, other)[0].id
    r = post(
        owner,
        plan_url(plan) + "/eval",
        {"slot": "Weapon 2", "item_text": ITEM, "step_id": str(foreign)},
        headers=HX,
    )
    assert r.status_code == 404


def test_check_messages_use_the_new_status_colours(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)
    page = owner.get(plan_url(plan)).text
    # undercap res is red ("missing"), overcap is amber ("warn")
    assert "pl-ck-missing" in page and "pl-ck-warn" in page
    assert "pl-st-missing" in page and "pl-st-warn" in page


def test_close_default_runs_on_shutdown(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from poe2gp import pob_engine
    from poe2gp.app import create_app

    calls: list[int] = []
    monkeypatch.setattr(pob_engine, "close_default", lambda: calls.append(1))
    with TestClient(create_app(settings)):
        assert calls == []
    assert calls == [1]


def test_big_plan_can_still_buy_once_per_window(
    owner: TestClient, engine: FakeEngine
) -> None:  # N1
    plan = make_plan(owner)
    conn = _db(owner)
    try:
        user = _user(owner, "owner")
        for i in range(planner.MAX_STEPS):
            planner.add_step(
                conn,
                engine,
                plan.id,
                user,
                {"title": f"S{i}", "kind": "gear", "slot": "Weapon 2", "item_text": ITEM},
            )
    finally:
        conn.close()
    data = {"slot": "Weapon 2", "item_text": ITEM}
    first = post(owner, plan_url(plan) + "/buy", data, headers=HX)
    assert first.status_code in (200, 303) and "30 evaluations" not in first.text
    assert _used(owner) == planner_routes.EVAL_LIMIT  # one big request used the window
    second = post(owner, plan_url(plan) + "/buy", data, headers=HX)
    assert second.status_code == 429


def test_recalc_over_limit_is_200_not_503(
    owner: TestClient, engine: FakeEngine, monkeypatch: pytest.MonkeyPatch
) -> None:  # N2
    plan = make_plan(owner, steps=True)
    base = plan_url(plan)
    real = planner.recalc_steps
    reason = {"text": "too many extra modifier lines (max 40)"}

    def stale_recalc(conn: sqlite3.Connection, eng: Any, plan_id: int, user: Any) -> Any:
        real(conn, eng, plan_id, user)
        conn.execute(
            "UPDATE planner_steps SET base_snapshot_id = NULL, stale_reason = ? WHERE plan_id = ?",
            (reason["text"], plan_id),
        )
        conn.commit()
        return planner.get_steps(conn, plan_id)

    monkeypatch.setattr(planner, "recalc_steps", stale_recalc)
    r = post(owner, base + "/recalc")
    assert r.status_code == 303 and "recalc_partial" in r.headers["location"]
    page = owner.get(r.headers["location"])
    assert page.status_code == 200 and "too many extra modifier lines" in page.text
    reason["text"] = planner.REASON_BUSY
    r = post(owner, base + "/recalc")
    assert r.status_code == 503 and "busy" in r.text
    reason["text"] = planner.REASON_FAILED
    r = post(owner, base + "/recalc")
    assert r.status_code == 503 and "could not finish" in r.text
    assert planner_routes._engine_unavailable(planner.REASON_UNAVAILABLE)
    assert not planner_routes._engine_unavailable(planner.REASON_TOO_MANY_SWAPS)


def test_bad_input_is_not_charged(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner, steps=True)
    base = plan_url(plan)
    sid = _steps(owner, plan)[0].id
    assert post(owner, base + f"/steps/{sid}/move", {"direction": "sideways"}).status_code == 400
    assert post(owner, base + f"/steps/{sid + 99}/move", {"direction": "up"}).status_code == 404
    assert post(owner, base + f"/steps/{sid + 99}/delete").status_code == 404
    assert _used(owner) == 0
