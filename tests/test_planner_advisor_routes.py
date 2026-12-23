# ruff: noqa: F811  (fixtures imported from test_planner_routes are used as arguments)
"""Web side of the upgrade advisor: triggers, the panel, owner actions without the engine,
budget and carry forms, authorisation, step audit badges."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_planner_routes import (  # noqa: F401  (fixtures are imported on purpose)
    CODE,
    HX,
    ITEM,
    PAGE_CODE,
    SLUG,
    FakeEngine,
    FakeFetcher,
    _db,
    _league,
    _user,
    engine,
    make_plan,
    owner,
    plan_url,
    post,
    stranger,
    use_engine,
    use_fetcher,
)

from poe2gp import auth, db, planner, planner_finder
from poe2gp.config import Settings
from poe2gp.pob_engine.types import EvalResult
from poe2gp.web import planner_routes


class DpsEngine(FakeEngine):
    """FakeEngine whose builds show damage (a carry needs that)."""

    def evaluate(self, pob_xml: str, swaps: Any = (), custom_mods: Any = ()) -> EvalResult:  # type: ignore[override]
        result = super().evaluate(pob_xml, swaps, custom_mods)
        result.stats["DamageDPS"] = 123_000.0
        return result


Starter = Callable[[sqlite3.Connection, int, str], Any]


@pytest.fixture
def started(owner: TestClient) -> list[tuple[int, str]]:
    """Replace the run starter: records (plan id, trigger) and only queues the row."""
    calls: list[tuple[int, str]] = []

    def start(conn: sqlite3.Connection, plan_id: int, trigger: str) -> Any:
        calls.append((plan_id, trigger))
        return planner_finder.start_finder(
            conn, plan_id, trigger, env_factory=lambda c, p: None, spawn=False
        )

    owner.app.dependency_overrides[planner_routes.finder_start] = lambda: start  # type: ignore[attr-defined]
    return calls


def _finish_runs(owner: TestClient, status: str = "failed") -> None:
    conn = _db(owner)
    try:
        conn.execute(
            "UPDATE planner_finder_runs SET status = ?, finished_at = created_at "
            "WHERE status IN ('queued','running')",
            (status,),
        )
        conn.commit()
    finally:
        conn.close()


SWAP_ITEM = (
    "Item Class: Shields\nRarity: Unique\nNightfall\nGlacial Fortress\n--------\n"
    "Item Level: 82\n--------\n+12 to Strength\n15% increased Block chance\n"
)


def seed_run(
    owner: TestClient,
    plan: planner.Plan,
    *,
    status: str = "done",
    base: dict[str, Any] | None = None,
    **cols: Any,
) -> int:
    conn = _db(owner)
    try:
        fresh = planner.get_plan(conn, plan.id)
        carry = planner_finder._carry_hash(planner.get_carry_code(conn, plan.id))
        values = {
            "plan_id": plan.id,
            "snapshot_id": fresh.current_snapshot_id,
            "carry_hash": carry,
            "trigger": "import",
            "status": status,
            "phase": "",
            "evals": 0,
            "max_evals": 1500,
            "base_json": json.dumps(base or {"has_damage": False, "gaps": []}),
            "created_at": "2026-12-22T10:00:00Z",
            "finished_at": "2026-12-22T10:03:00Z" if status == "done" else None,
            "heartbeat_at": "2026-12-22T10:03:00Z",
        }
        values.update(cols)
        keys = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        cur = conn.execute(
            f"INSERT INTO planner_finder_runs ({keys}) VALUES ({marks})",  # noqa: S608
            list(values.values()),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def seed_suggestion(owner: TestClient, plan: planner.Plan, run_id: int, **cols: Any) -> int:
    swap = [{"slot": "Weapon 2", "item_text": SWAP_ITEM, "keep_runes": False}]
    values: dict[str, Any] = {
        "run_id": run_id,
        "plan_id": plan.id,
        "lever": "replace",
        "slot": "Weapon 2",
        "title": "Nightfall from trade",
        "detail": "best listing in budget",
        "variant_json": json.dumps(
            {"lever": "replace", "slot": "Weapon 2", "swaps": swap, "custom_mods": ["+5 to Dex"]}
        ),
        "stats_json": json.dumps({"TotalEHP": 72000.0, "Life": 5100.0, "ColdResist": 75.0}),
        "delta_json": json.dumps(
            {"u": 0.21, "ehp": 0.2, "hit": 0.05, "dps": None, "target_progress": 0.0, "targets": []}
        ),
        "value_u": 0.21,
        "cost_div": 4.0,
        "net_cost_div": None,
        "cost_kind": "trade",
        "cost_note": "instant buyout",
        "gaps_json": json.dumps([{"key": "res:ColdResist", "label": "Cold resistance"}]),
        "trade_url": "https://www.pathofexile.com/trade2/search/x",
    }
    values.update(cols)
    conn = _db(owner)
    try:
        keys = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        cur = conn.execute(
            f"INSERT INTO planner_suggestions ({keys}) VALUES ({marks})",  # noqa: S608
            list(values.values()),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def tree_variant() -> str:
    return json.dumps(
        {
            "lever": "tree",
            "slot": "Passive tree",
            "swaps": [],
            "custom_mods": [],
            "tree": {"dealloc": [1]},
            "meta": {"dealloc": ["Overcap node"], "points": 1},
        }
    )


# --------------------------------------------------------------------------- T5.1


def test_advisor_triggered(
    owner: TestClient, engine: FakeEngine, started: list[tuple[int, str]]
) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    # import
    assert post(owner, base + "/import", {"source": CODE}).status_code == 303
    assert started == [(plan.id, "import")]
    # a new plan from the list page
    r = post(owner, f"/l/{SLUG}/planner", {"title": "Second", "source": CODE})
    assert r.status_code == 303 and started[-1][1] == "import" and started[-1][0] != plan.id
    # Bought (fresh result) and "Bought" on a kept candidate
    _finish_runs(owner)
    r = post(owner, base + "/buy", {"slot": "Weapon 2", "item_text": ITEM})
    assert r.status_code == 303 and started[-1] == (plan.id, "bought")
    r = post(owner, base + "/candidates", {"slot": "Weapon 2", "item_text": ITEM})
    assert r.status_code == 303
    conn = _db(owner)
    try:
        cid = planner.list_candidates(conn, plan.id, status="open")[0].id
    finally:
        conn.close()
    _finish_runs(owner)
    n = len(started)
    assert post(owner, base + f"/candidates/{cid}/bought").status_code == 303
    assert len(started) == n + 1 and started[-1] == (plan.id, "bought")
    # carry link
    use_engine(owner, DpsEngine())
    _finish_runs(owner)
    r = post(owner, base + "/carry", {"source": CODE, "label": "Oil Barrage Monk"})
    assert r.status_code == 303 and started[-1] == (plan.id, "carry")
    # the panel shows progress while the run is active ...
    conn = _db(owner)
    try:
        conn.execute(
            "UPDATE planner_finder_runs SET status = 'running', phase = 'replace', evals = 420, "
            "market_done = 6, market_total = 14 WHERE status IN ('queued','running')"
        )
        conn.commit()
    finally:
        conn.close()
    page = owner.get(base).text
    assert "420/1500" in page and "market 6/14 slots" in page
    assert 'hx-trigger="every 3s"' in page and "part=status" in page
    assert 'hx-trigger="advisor-refresh"' in page  # one refresh of the whole panel at the end
    status = owner.get(base + "/advisor?part=status")
    assert status.status_code == 200 and "420/1500" in status.text
    assert "hx-trigger" in status.text and "HX-Trigger" not in status.headers
    assert 'id="advisor"' not in status.text  # only the status piece, forms stay untouched
    frag = owner.get(base + "/advisor")
    assert frag.status_code == 200 and frag.headers.get("x-planner-fragment") == "1"
    assert 'id="advisor"' in frag.text and "<html" not in frag.text
    # ... and the three tabs with rows once it has finished
    _finish_runs(owner, "done")
    conn = _db(owner)
    try:
        conn.execute("UPDATE planner_finder_runs SET status = 'failed'")
        conn.commit()
    finally:
        conn.close()
    run_id = seed_run(
        owner,
        plan,
        base={
            "has_damage": True,
            "dps": 150000.0,
            "dps_without_buffs": 100000.0,
            "buff_gain": 0.5,
            "gaps": [{"key": "res:ColdResist", "label": "Cold resistance"}],
        },
    )
    seed_suggestion(owner, plan, run_id)
    best = owner.get(base).text
    assert 'hx-trigger="every 3s"' not in best
    for label in ("Best value", "Biggest upgrades", "Fix gaps"):
        assert label in best
    assert "Nightfall from trade" in best and "4 div" in best and "instant buyout" in best
    assert "EHP" in best and "+20.0%" in best
    assert "your buffs add +50.0% damage" in best
    assert "Cold resistance" in owner.get(base + "/advisor?tab=gaps").text
    assert "Nightfall from trade" in owner.get(base + "/advisor?tab=biggest").text
    assert "{{" not in best and "{%" not in best


def test_check_again_rate_limit_and_active_run(
    owner: TestClient, engine: FakeEngine, started: list[tuple[int, str]]
) -> None:
    plan = make_plan(owner)
    url = plan_url(plan) + "/advisor/check"
    assert post(owner, url).status_code == 303
    assert started == [(plan.id, "manual")]
    # the run is still active: no second run, not charged
    again = post(owner, url)
    assert again.status_code == 303 and "advisor_running" in again.headers["location"]
    assert len(started) == 1
    for i in range(5):  # 6 runs per plan per hour
        _finish_runs(owner)
        assert post(owner, url).status_code == 303, i
    _finish_runs(owner)
    r = post(owner, url)
    assert r.status_code == 429 and "6 upgrade checks" in r.text
    assert len(started) == 6
    # another plan has its own limit
    other = make_plan(owner, title="Other")
    assert post(owner, plan_url(other) + "/advisor/check").status_code == 303


def test_advisor_without_engine(owner: TestClient, engine: FakeEngine, started: Any) -> None:
    plan = make_plan(owner)
    use_engine(owner, FakeEngine(available=False))
    page = owner.get(plan_url(plan))
    assert page.status_code == 200 and "Upgrade advisor" in page.text
    r = post(owner, plan_url(plan) + "/advisor/check")
    assert r.status_code == 503 and "PoB engine not installed" in r.text
    assert started == []
    # an import still works for the data it can reach but starts no run without an engine
    r = post(owner, plan_url(plan) + "/carry", {"source": CODE})
    assert r.status_code == 503


# --------------------------------------------------------------------------- T5.2


def test_suggestion_actions_no_engine(owner: TestClient, engine: FakeEngine, started: Any) -> None:
    plan = make_plan(owner)
    run_id = seed_run(owner, plan)
    item_id = seed_suggestion(owner, plan, run_id)
    tree_id = seed_suggestion(
        owner,
        plan,
        run_id,
        lever="tree",
        slot="Passive tree",
        title="Respec: drop Overcap node",
        variant_json=tree_variant(),
        cost_div=0.0,
        cost_kind="respec",
        cost_note="respec, 1 point",
        trade_url=None,
        stats_json=json.dumps({"TotalEHP": 61000.0}),
        gaps_json="[]",
    )
    base = plan_url(plan)
    before = engine.evaluations

    shown = post(owner, base + f"/suggestions/{item_id}/show", headers=HX)
    assert shown.status_code == 200 and shown.headers.get("x-planner-fragment") == "1"
    assert "Nightfall" in shown.text and "Before" in shown.text and "stored check" in shown.text
    tree_shown = post(owner, base + f"/suggestions/{tree_id}/show", headers=HX)
    assert tree_shown.status_code == 200 and "Overcap node" in tree_shown.text
    # without htmx the same card comes inside the whole page
    full = post(owner, base + f"/suggestions/{item_id}/show")
    assert full.status_code == 200 and "<html" in full.text and "stored check" in full.text

    kept = post(owner, base + f"/suggestions/{item_id}/keep")
    assert kept.status_code == 303 and "suggestion_kept" in kept.headers["location"]
    again = post(owner, base + f"/suggestions/{item_id}/keep")
    assert "suggestion_exists" in again.headers["location"]
    no_tree = post(owner, base + f"/suggestions/{tree_id}/keep")
    assert no_tree.status_code == 400 and "Add it as a step" in no_tree.text

    added = post(owner, base + f"/suggestions/{item_id}/step")
    assert added.status_code == 303 and "suggestion_step" in added.headers["location"]
    assert (
        "suggestion_step_exists"
        in post(owner, base + f"/suggestions/{item_id}/step").headers["location"]
    )
    assert post(owner, base + f"/suggestions/{tree_id}/step").status_code == 303

    conn = _db(owner)
    try:
        cands = planner.list_candidates(conn, plan.id, status="open")
        steps = planner.get_steps(conn, plan.id)
    finally:
        conn.close()
    assert (
        len(cands) == 1
        and cands[0].slot == "Weapon 2"
        and cands[0].result.stats["TotalEHP"] == 72000.0
    )
    assert cands[0].item_name == "Nightfall" and cands[0].keep_runes is False
    assert cands[0].custom_mods == ["+5 to Dex"]
    by_title = {s.title: s for s in steps}
    gear = by_title["Nightfall from trade"]
    assert gear.kind == "gear" and gear.slot == "Weapon 2" and gear.cost_div == 4.0
    assert gear.item_text and gear.trade_url and gear.est_cost == "4 div"
    assert gear.custom_mods == ["+5 to Dex"] and gear.stale
    assert gear.stale_reason == planner.STEP_NOT_CALCULATED
    tree = by_title["Respec: drop Overcap node"]
    assert tree.kind == "tree" and "Overcap node" in tree.detail and tree.cost_div == 0.0
    assert engine.evaluations == before  # nothing was calculated
    page = owner.get(base).text
    assert "Nightfall" in page and "{{" not in page


def test_suggestion_ids_and_freshness(owner: TestClient, engine: FakeEngine, started: Any) -> None:
    plan = make_plan(owner)
    other = make_plan(owner, title="Other")
    run_id = seed_run(owner, plan)
    sid = seed_suggestion(owner, plan, run_id)
    other_sid = seed_suggestion(owner, other, seed_run(owner, other))
    base = plan_url(plan)
    for action in ("show", "keep", "step"):
        assert post(owner, base + f"/suggestions/{other_sid}/{action}").status_code == 404, action
        assert post(owner, base + f"/suggestions/{sid + 999}/{action}").status_code == 404, action
    assert post(owner, plan_url(plan, "elsewhere") + f"/suggestions/{sid}/show").status_code == 404
    # a result of an older build is refused
    conn = _db(owner)
    try:
        user = _user(owner, "owner")
        planner.import_snapshot(conn, FakeEngine(), plan.id, user, code=CODE, role="current")
    finally:
        conn.close()
    for action in ("show", "keep", "step"):
        r = post(owner, base + f"/suggestions/{sid}/{action}")
        assert r.status_code == 400 and "out of date" in r.text, action
    assert "Nightfall from trade" not in owner.get(base).text  # stale results are not listed


# --------------------------------------------------------------------------- T5.3


def test_advisor_authz(
    owner: TestClient, stranger: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    sid = seed_suggestion(owner, plan, seed_run(owner, plan))
    use_engine(stranger, engine)
    base = plan_url(plan)
    forms = (
        (base + "/advisor/check", {}),
        (base + "/budget", {"budget": "10"}),
        (base + "/carry", {"source": CODE}),
        (base + "/carry/unlink", {}),
        (base + f"/suggestions/{sid}/show", {}),
        (base + f"/suggestions/{sid}/keep", {}),
        (base + f"/suggestions/{sid}/step", {}),
    )
    for url, data in forms:
        assert post(stranger, url, data).status_code == 403, url
        # CSRF is required for the owner too
        assert owner.post(url, data=data, follow_redirects=False).status_code == 403, url
    conn = _db(owner)
    try:
        assert planner.get_plan(conn, plan.id).budget_div is None
        assert planner.get_steps(conn, plan.id) == []
        assert planner.list_candidates(conn, plan.id) == []
    finally:
        conn.close()
    assert started == []
    # a viewer sees the results but no buttons or forms
    mine = owner.get(base).text
    theirs = stranger.get(base)
    assert theirs.status_code == 200 and "Nightfall from trade" in theirs.text
    for label in ("Check again", "Keep as candidate", "Add as step", "Save budget", "Link carry"):
        assert label in mine, label
        assert label not in theirs.text, label
    assert f"/suggestions/{sid}/show" not in theirs.text
    # the polling fragment is readable by members
    assert stranger.get(base + "/advisor").status_code == 200
    assert stranger.get(plan_url(plan, "elsewhere") + "/advisor").status_code == 404


# --------------------------------------------------------------------------- budget and carry


def test_budget_form(owner: TestClient, engine: FakeEngine, started: Any) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    assert post(owner, base + "/budget", {"budget": "30"}).status_code == 303
    conn = _db(owner)
    try:
        assert planner.get_plan(conn, plan.id).budget_div == 30.0
    finally:
        conn.close()
    page = owner.get(base).text
    assert "Budget:" in page and "30 div" in page
    for bad in ("abc", "-5", "nan", "inf", "1e9"):
        r = post(owner, base + "/budget", {"budget": bad})
        assert r.status_code == 400 and "number of divines" in r.text, bad
    assert post(owner, base + "/budget", {"budget": ""}).status_code == 303
    conn = _db(owner)
    try:
        assert planner.get_plan(conn, plan.id).budget_div is None
    finally:
        conn.close()


def test_carry_link_forms(owner: TestClient, engine: FakeEngine, started: Any) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    # no damage in the carry: a friendly 400 with the domain text, nothing stored
    r = post(owner, base + "/carry", {"source": CODE})
    assert r.status_code == 400 and planner.CARRY_NO_DAMAGE in r.text
    assert started == []
    use_engine(owner, DpsEngine())
    fetcher = FakeFetcher()
    use_fetcher(owner, fetcher)
    bad = post(owner, base + "/carry", {"source": "https://evil.example/abc"})
    assert bad.status_code in (400, 404) and fetcher.urls == []
    ok = post(owner, base + "/carry", {"source": "https://pobb.in/abcdef1", "label": "Oil Monk"})
    assert ok.status_code == 303 and fetcher.urls == ["https://pobb.in/abcdef1"]
    assert started == [(plan.id, "carry")]
    conn = _db(owner)
    try:
        fresh = planner.get_plan(conn, plan.id)
        assert fresh.has_carry and fresh.carry_label == "Oil Monk"
    finally:
        conn.close()
    page = owner.get(base).text
    assert "Carry: Oil Monk" in page and "Re-import" in page and "Unlink the carry build" in page
    assert post(owner, base + "/carry", {"source": CODE, "label": "Again"}).status_code == 303
    assert post(owner, base + "/carry/unlink").status_code == 303
    assert started[-1] == (plan.id, "carry")
    conn = _db(owner)
    try:
        assert not planner.get_plan(conn, plan.id).has_carry
    finally:
        conn.close()
    assert "Link your carry" in owner.get(base).text


def test_carry_link_is_charged(owner: TestClient, engine: FakeEngine, started: Any) -> None:
    plan = make_plan(owner)
    use_engine(owner, DpsEngine())
    conn = _db(owner)
    try:
        key = f"plannereval:{owner.uid}"  # type: ignore[attr-defined]
        ts = auth.iso(auth.utcnow())
        with db.transaction(conn):
            for _ in range(planner_routes.EVAL_LIMIT):
                conn.execute(
                    "INSERT INTO login_attempts (username, ip, success, ts) VALUES (?, ?, 0, ?)",
                    (key, key, ts),
                )
    finally:
        conn.close()
    r = post(owner, plan_url(plan) + "/carry", {"source": CODE})
    assert r.status_code == 429 and "30 evaluations" in r.text
    assert started == []


# --------------------------------------------------------------------------- step prices and audit


def test_step_cost_div_field(owner: TestClient, engine: FakeEngine, started: Any) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    r = post(owner, base + "/steps", {"title": "Aegis", "kind": "jewel", "cost_div": "58"})
    assert r.status_code == 303
    for bad in ("abc", "-1", "nan"):
        r = post(owner, base + "/steps", {"title": "Bad", "kind": "gear", "cost_div": bad})
        assert r.status_code == 400 and "price in divines" in r.text, bad
    conn = _db(owner)
    try:
        step = planner.get_steps(conn, plan.id)[0]
    finally:
        conn.close()
    assert step.cost_div == 58.0
    r = post(
        owner,
        base + f"/steps/{step.id}/edit",
        {"title": "Aegis", "kind": "jewel", "cost_div": "60.5"},
    )
    assert r.status_code == 303
    conn = _db(owner)
    try:
        assert planner.get_steps(conn, plan.id)[0].cost_div == 60.5
    finally:
        conn.close()
    assert "Price 60.5 div" in owner.get(base).text


def test_step_audit_badges(owner: TestClient, engine: FakeEngine, started: Any) -> None:
    plan = make_plan(owner)
    conn = _db(owner)
    try:
        user = _user(owner, "owner")
        planner.add_step(
            conn,
            engine,
            plan.id,
            user,
            {"title": "Stopgap jewel", "kind": "jewel", "slot": "Jewel 7960", "cost_div": 18},
        )
        planner.add_step(
            conn,
            engine,
            plan.id,
            user,
            {"title": "Greater Aegis", "kind": "jewel", "slot": "Jewel 7960", "cost_div": 58},
        )
    finally:
        conn.close()
    page = owner.get(plan_url(plan)).text
    assert "Patch: replaced by step 2" in page and "Greater Aegis" in page
    assert "Patch warning." in page and "Save instead" in page
    assert "Price 18 div" in page
    assert "{{" not in page
    # members see the same badges, read only
    # (the warning is on the step it concerns, not only in the advisor panel)
    first = page.index("Stopgap jewel")
    second = page.index("Greater Aegis", first)
    assert first < page.index("Patch warning.", first) < second + 4000


def test_startup_sweep_interrupts_active_runs(settings: Settings, owner: TestClient) -> None:
    from poe2gp.app import create_app

    plan = make_plan(owner)
    run_id = seed_run(owner, plan, status="running")
    with TestClient(create_app(settings)):  # starting the site marks it interrupted
        pass
    conn = _db(owner)
    try:
        row = conn.execute(
            "SELECT status, error FROM planner_finder_runs WHERE id = ?", (run_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row["status"] == "interrupted" and row["error"] == planner_finder.ERR_INTERRUPTED
    page = owner.get(plan_url(plan)).text
    assert "interrupted" in page and "server restarted" in page


def test_market_listing_keeps_its_runes_and_text(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    swap = [{"slot": "Weapon 2", "item_text": SWAP_ITEM, "keep_runes": True}]
    sid = seed_suggestion(
        owner,
        plan,
        seed_run(owner, plan),
        variant_json=json.dumps(
            {
                "lever": "replace",
                "slot": "Weapon 2",
                "swaps": swap,
                "custom_mods": [],
                "meta": {"real_listing": True},
            }
        ),
    )
    assert post(owner, plan_url(plan) + f"/suggestions/{sid}/keep").status_code == 303
    conn = _db(owner)
    try:
        cand = planner.list_candidates(conn, plan.id, status="open")[0]
    finally:
        conn.close()
    assert cand.keep_runes is True and cand.item_text == SWAP_ITEM and cand.slot == "Weapon 2"


def test_row_texts_unknown_price_fulfils_and_rerun(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    rid = seed_run(owner, plan, rerun=1, status="running", phase="rolls", evals=3)
    page = owner.get(plan_url(plan)).text
    assert "will check again after this run" in page
    _finish_runs(owner, "done")
    seed_suggestion(
        owner,
        plan,
        rid,
        title="Unpriced idea",
        cost_div=None,
        cost_kind="unknown",
        cost_note="no instant-buyout listing found",
        value_u=0.3,
    )
    seed_suggestion(
        owner,
        plan,
        rid,
        title="Plan item",
        cost_div=5.0,
        patch_json=json.dumps({"fulfils_step_id": 1, "text": "fulfils step 2 (Greater Aegis)"}),
    )
    html = owner.get(plan_url(plan)).text
    unpriced = html[html.index("Unpriced idea") :].split("pl-adv-row")[0]
    assert "price unknown" in unpriced and "per div" not in unpriced
    fits = html[html.index("Plan item") :].split("pl-adv-row")[0]
    assert "fulfils step 2 (Greater Aegis)" in fits and "Patch warning" not in fits
    assert "Temporary" not in fits


def test_keep_refuses_when_the_build_moved_on_meanwhile(
    owner: TestClient, engine: FakeEngine, started: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = make_plan(owner)
    sid = seed_suggestion(owner, plan, seed_run(owner, plan))
    real = planner.keep_candidate_from_stored
    seen: dict[str, Any] = {}

    def moved(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        raise planner.SnapshotChanged("changed")

    monkeypatch.setattr(planner, "keep_candidate_from_stored", moved)
    r = post(owner, plan_url(plan) + f"/suggestions/{sid}/keep")
    assert r.status_code == 400 and "out of date" in r.text
    assert seen["base_snapshot_id"] == plan.current_snapshot_id
    assert seen["custom_mods"] == ["+5 to Dex"]
    monkeypatch.setattr(planner, "keep_candidate_from_stored", real)
    conn = _db(owner)
    try:
        assert planner.list_candidates(conn, plan.id) == []
    finally:
        conn.close()


def test_status_part_ends_with_one_refresh(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    run_id = seed_run(owner, plan, status="queued", finished_at=None)
    queued = owner.get(base + "/advisor?part=status")
    assert "Waiting for a free slot" in queued.text and "every 3s" in queued.text
    assert "HX-Trigger" not in queued.headers
    _finish_runs(owner, "done")
    done = owner.get(base + "/advisor?part=status")
    assert done.headers.get("HX-Trigger") == "advisor-refresh" and "every 3s" not in done.text
    assert run_id


def test_unlink_runs_only_when_a_carry_was_removed(
    owner: TestClient, engine: FakeEngine, started: list[tuple[int, str]]
) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    use_engine(owner, DpsEngine())
    assert post(owner, base + "/carry", {"source": CODE}).status_code == 303
    assert len(started) == 1
    _finish_runs(owner)
    for _ in range(4):  # a second unlink changes nothing and starts nothing
        assert post(owner, base + "/carry/unlink").status_code == 303
    assert len(started) == 2 and started[-1] == (plan.id, "carry")


def test_carry_changes_share_the_check_limit(
    owner: TestClient, engine: FakeEngine, started: list[tuple[int, str]]
) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    use_engine(owner, DpsEngine())
    for _ in range(3):  # link + unlink = 2 runs each time
        _finish_runs(owner)
        assert post(owner, base + "/carry", {"source": CODE}).status_code == 303
        _finish_runs(owner)
        r = post(owner, base + "/carry/unlink")
    assert len(started) == 6
    _finish_runs(owner)
    r = post(owner, base + "/carry", {"source": CODE})
    assert r.status_code == 303 and "nocheck" in r.headers["location"]
    assert len(started) == 6  # linked, but no run started
    conn = _db(owner)
    try:
        assert planner.get_plan(conn, plan.id).has_carry
    finally:
        conn.close()
    assert "Check again later" in owner.get(r.headers["location"]).text


def test_failed_start_refunds_the_check(owner: TestClient, engine: FakeEngine) -> None:
    plan = make_plan(owner)

    def boom(conn: sqlite3.Connection, plan_id: int, trigger: str) -> Any:
        raise RuntimeError("no thread")

    owner.app.dependency_overrides[planner_routes.finder_start] = lambda: boom  # type: ignore[attr-defined]
    r = post(owner, plan_url(plan) + "/advisor/check")
    assert r.status_code == 503
    conn = _db(owner)
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = ?", (f"plannerfind:{plan.id}",)
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 0


def test_trade_links_only_to_the_trade_site(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run_id = seed_run(owner, plan)
    seed_suggestion(owner, plan, run_id, title="Good link")
    seed_suggestion(
        owner, plan, run_id, title="Evil link", trade_url="https://evil.example/trade2/search/x"
    )
    seed_suggestion(
        owner,
        plan,
        run_id,
        title="Userinfo link",
        trade_url="https://www.pathofexile.com@evil.example/x",
    )
    page = owner.get(plan_url(plan)).text
    good = page[page.index("Good link") :].split("pl-adv-row")[0]
    evil = page[page.index("Evil link") :].split("pl-adv-row")[0]
    userinfo = page[page.index("Userinfo link") :].split("pl-adv-row")[0]
    assert 'href="https://www.pathofexile.com/trade2/search/x"' in good
    assert "Search on trade" not in evil and "Search on trade" not in userinfo
    # a step's own trade link is held to the same rule
    conn = _db(owner)
    try:
        planner.add_step(
            conn,
            engine,
            plan.id,
            _user(owner, "owner"),
            {"title": "Odd", "kind": "gear", "trade_url": "https://example.org/t"},
        )
    finally:
        conn.close()
    assert 'href="https://example.org' not in owner.get(plan_url(plan)).text


def test_show_scores_damage_through_the_carry_only_with_damage(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    use_engine(owner, DpsEngine())
    assert post(owner, plan_url(plan) + "/carry", {"source": CODE}).status_code == 303
    run_id = seed_run(owner, plan, base={"has_damage": True, "gaps": []})
    sid = seed_suggestion(
        owner,
        plan,
        run_id,
        delta_json=json.dumps({"ehp": 0.1, "hit": 0.0, "dps": 0.3, "targets": []}),
    )
    shown = post(owner, plan_url(plan) + f"/suggestions/{sid}/show", headers=HX)
    assert "Carry damage" in shown.text
    conn = _db(owner)
    try:
        conn.execute(
            "UPDATE planner_finder_runs SET base_json = ? WHERE id = ?",
            (json.dumps({"has_damage": False, "gaps": []}), run_id),
        )
        conn.commit()
    finally:
        conn.close()
    shown = post(owner, plan_url(plan) + f"/suggestions/{sid}/show", headers=HX)
    assert "Carry damage" not in shown.text and "Damage" in shown.text


def test_patch_text_alternatives_and_gap_ids(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    conn = _db(owner)
    try:
        user = _user(owner, "owner")
        planner.add_step(
            conn,
            engine,
            plan.id,
            user,
            {"title": "Aegis", "kind": "jewel", "slot": "Jewel 7960", "cost_div": 58},
        )
        step_id = planner.get_steps(conn, plan.id)[0].id
    finally:
        conn.close()
    run_id = seed_run(
        owner,
        plan,
        base={"has_damage": False, "gaps": [{"key": "res:ColdResist", "label": "Cold resistance"}]},
    )
    cheap = seed_suggestion(
        owner,
        plan,
        run_id,
        title="Cheap roll",
        lever="rolls",
        cost_div=0.05,
        cost_kind="estimate",
        value_u=0.07,
    )
    seed_suggestion(
        owner,
        plan,
        run_id,
        title="Stopgap jewel",
        slot="Jewel 7960",
        cost_div=18.0,
        net_cost_div=7.2,
        temporary_step_id=step_id,
        patch_warning="Temporary until step 1 ...",
        patch_json=json.dumps(
            {
                "text": "temporary until step 1 (Aegis, about 58 div)",
                "alternative_ids": [cheap],
                "alternative_partly_ids": [cheap],
            }
        ),
    )
    page = owner.get(plan_url(plan)).text
    assert "Temporary until step 1 (Aegis, about 58 div)" in page
    assert "temporary until step 1" not in page and "Temporary:" not in page
    assert "Cheap roll" in page and "partly closes the gap" in page
    # the same option in two gap groups gets distinct element ids
    gaps = owner.get(plan_url(plan) + "/advisor?tab=gaps").text
    assert f'id="sug-{cheap}-g1"' in gaps and f'id="adv-show-{cheap}-g1"' in gaps


def test_queued_run_texts(owner: TestClient, engine: FakeEngine, started: Any) -> None:
    plan = make_plan(owner)
    base = plan_url(plan)
    seed_run(owner, plan, status="queued", phase="", finished_at=None)
    waiting = owner.get(base + "/advisor?part=status").text
    assert "Waiting for a free slot" in waiting
    assert "(position 1)" in waiting  # the only run in the waiting line
    _finish_runs(owner)
    seed_run(owner, plan, status="queued", phase="starting", finished_at=None)
    taken = owner.get(base + "/advisor?part=status").text
    assert "Starting" in taken and "Waiting for a free slot" not in taken
