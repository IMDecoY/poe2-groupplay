# ruff: noqa: F811  (fixtures imported from test_planner_routes are used as arguments)
"""Web side of the upgrade advisor: triggers, the panel, owner actions without the engine,
budget and carry forms, authorisation, step audit badges."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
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

ROOT = Path(__file__).resolve().parent.parent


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
    assert f"420/{planner_finder.MAX_EVALS}" in page and "market 6/14 slots" in page
    assert 'hx-trigger="every 3s"' in page and "part=status" in page
    assert 'hx-trigger="advisor-refresh"' in page  # one refresh of the whole panel at the end
    status = owner.get(base + "/advisor?part=status")
    assert status.status_code == 200 and f"420/{planner_finder.MAX_EVALS}" in status.text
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


# --------------------------------------------------------------------------- steps of options (B5a)

GEM_XML = (
    '<Gem nameSpec="Time Snap" gemId="Metadata/Items/Gem/SkillGemAscendancyTimeSnap"'
    ' level="21" quality="20"/>'
)
GEM_EDITS = {
    "gems": [{"group": 0, "anchor": "Time Snap", "replace": "Fireball", "gem_xml": GEM_XML}],
    "attributes": {},
}
ATTR_EDITS = {"gems": [], "attributes": {"3025": "dex", "3026": "dex"}}
TREE = {"alloc": [51052], "dealloc": [7]}
HOSTILE = "Evil <script>alert(1)</script>"


def _part(title: str, lever: str, slot: str, change: dict[str, Any], div: float | None) -> dict:
    cost = {"div": div, "kind": "trade" if div else "free", "note": "", "trade_url": None}
    base = {"lever": lever, "slot": slot, "swaps": [], "custom_mods": [], "tree": None, "meta": {}}
    return {
        "title": title,
        "lever": lever,
        "slot": slot,
        "change": {**base, **change},
        "cost": cost,
    }


ITEM_PART = _part(
    "Nightfall",
    "replace",
    "Weapon 2",
    {"swaps": [{"slot": "Weapon 2", "item_text": SWAP_ITEM, "keep_runes": True}]},
    4.0,
)
ATTR_PART = _part(
    "Switch 2 attribute nodes",
    "combo",
    "Passive tree",
    {"edits": ATTR_EDITS, "meta": {"switch": True}},
    0.0,
)


def _variant(lever: str, slot: str, change: dict[str, Any]) -> str:
    base = {"lever": lever, "slot": slot, "swaps": [], "custom_mods": [], "meta": {}}
    return json.dumps({**base, **change})


def _steps(owner: TestClient, plan: planner.Plan) -> list[planner.Step]:
    conn = _db(owner)
    try:
        return planner.get_steps(conn, plan.id)
    finally:
        conn.close()


def _add_step(owner: TestClient, plan: planner.Plan, sid: int) -> Any:
    return post(owner, plan_url(plan) + f"/suggestions/{sid}/step")


def test_an_item_option_becomes_one_step_with_its_runes_and_price(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan)
    sid = seed_suggestion(
        owner,
        plan,
        run,
        title=HOSTILE,
        variant_json=_variant(
            "replace",
            "Weapon 2",
            {"swaps": ITEM_PART["change"]["swaps"], "custom_mods": ["+5 to Dex"]},
        ),
    )
    assert "suggestion_step" in _add_step(owner, plan, sid).headers["location"]
    [step] = _steps(owner, plan)
    assert (step.kind, step.slot, step.item_text) == ("gear", "Weapon 2", SWAP_ITEM)
    assert step.keep_runes is True and step.custom_mods == ["+5 to Dex"]
    assert step.title == HOSTILE  # stored as text; every page escapes it
    assert step.cost_div == 4.0 and step.est_cost == "4 div"
    assert step.trade_url == "https://www.pathofexile.com/trade2/search/x"
    assert step.stale and step.expected is None  # no engine call here


def test_gem_attribute_and_tree_options_keep_their_edits(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan)
    common = {"cost_div": None, "cost_kind": "unknown", "trade_url": None}
    gem = seed_suggestion(
        owner,
        plan,
        run,
        lever="goal",
        slot="Skill gems",
        title="Add Time Snap",
        variant_json=_variant("goal", "Skill gems", {"edits": GEM_EDITS}),
        **common,
    )
    attr = seed_suggestion(
        owner,
        plan,
        run,
        lever="combo",
        slot="Passive tree",
        title="Switch nodes",
        variant_json=_variant("combo", "Passive tree", {"edits": ATTR_EDITS}),
        **common,
    )
    tree = seed_suggestion(
        owner,
        plan,
        run,
        lever="tree",
        slot="Passive tree",
        title="Respec",
        variant_json=_variant(
            "tree",
            "Passive tree",
            {"tree": TREE, "tree_delta": {"added": [1, 2, 3], "removed": [7]}},
        ),
        **common,
    )
    for sid in (gem, attr, tree):
        assert "suggestion_step" in _add_step(owner, plan, sid).headers["location"]
    by_title = {s.title: s for s in _steps(owner, plan)}
    g, a, t = by_title["Add Time Snap"], by_title["Switch nodes"], by_title["Respec"]
    assert (g.kind, g.slot, g.item_text) == ("gem", None, None)
    assert g.edits is not None and g.edits["gems"][0]["gem_xml"] == GEM_XML
    assert (a.kind, a.slot) == ("tree", None)
    assert a.edits == ATTR_EDITS
    assert (t.kind, t.slot) == ("tree", None)
    assert t.edits == {"tree": TREE}  # what the lever asked for, not PoB's path (tree_delta)
    assert _add_step(owner, plan, tree).headers["location"].count("suggestion_step_exists")


def test_a_combination_is_one_step_per_part_with_part_prices(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan)
    combo = seed_suggestion(
        owner,
        plan,
        run,
        lever="combo",
        title="Nightfall + Switch 2 attribute nodes",
        detail="Nightfall: best listing\nSwitch 2 attribute nodes: 2 nodes become Dexterity nodes",
        cost_div=4.0,
        variant_json=_variant(
            "combo",
            "Weapon 2",
            {
                "swaps": ITEM_PART["change"]["swaps"],
                "edits": ATTR_EDITS,
                "meta": {"parts": [ITEM_PART, ATTR_PART]},
            },
        ),
    )
    assert "suggestion_step" in _add_step(owner, plan, combo).headers["location"]
    first, second = _steps(owner, plan)
    assert (first.title, first.slot, first.keep_runes, first.cost_div) == (
        "Nightfall",
        "Weapon 2",
        True,
        4.0,
    )
    assert first.edits is None and "best listing" in first.detail
    assert (second.title, second.kind, second.cost_div) == (
        "Switch 2 attribute nodes",
        "tree",
        0.0,
    )
    assert second.edits == ATTR_EDITS
    assert "2 nodes become Dexterity nodes" in second.detail


def test_only_the_missing_parts_of_a_combination_are_added(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan)
    part_id = seed_suggestion(
        owner,
        plan,
        run,
        title="Nightfall",
        variant_json=_variant("replace", "Weapon 2", {"swaps": ITEM_PART["change"]["swaps"]}),
    )
    combo = seed_suggestion(
        owner,
        plan,
        run,
        lever="combo",
        title="Both",
        variant_json=_variant("combo", "Weapon 2", {"meta": {"parts": [ITEM_PART, ATTR_PART]}}),
    )
    assert "suggestion_step" in _add_step(owner, plan, part_id).headers["location"]
    assert "suggestion_step" in _add_step(owner, plan, combo).headers["location"]
    titles = [s.title for s in _steps(owner, plan)]
    assert titles == ["Nightfall", "Switch 2 attribute nodes"]  # the item was not added twice
    assert "suggestion_step_exists" in _add_step(owner, plan, combo).headers["location"]
    assert len(_steps(owner, plan)) == 2


def test_a_done_step_does_not_count_as_already_in_the_plan(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    sid = seed_suggestion(owner, plan, seed_run(owner, plan))
    assert "suggestion_step" in _add_step(owner, plan, sid).headers["location"]
    conn = _db(owner)
    try:
        conn.execute("UPDATE planner_steps SET status = 'done'")
        conn.commit()
    finally:
        conn.close()
    assert "suggestion_step_exists" not in _add_step(owner, plan, sid).headers["location"]
    assert len(_steps(owner, plan)) == 2


def test_you_decide_rows_become_steps_with_the_reason_and_without_custom_mods(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan)
    reason = "only works while the charm is active; PoB counts it as always active"
    swaps = [{"slot": "Charm 1", "item_text": SWAP_ITEM, "keep_runes": False}]
    charm = seed_suggestion(
        owner,
        plan,
        run,
        lever="goal",
        slot="Charm 1",
        title="Charm in Charm 1",
        detail="a charm from your goal build",
        variant_json=_variant(
            "goal",
            "Charm 1",
            {"swaps": swaps, "custom_mods": ["+5 to Dex"], "meta": {"decide": reason}},
        ),
    )
    gem = seed_suggestion(
        owner,
        plan,
        run,
        lever="goal",
        slot="Skill gems",
        title="Use Time Snap instead of Fireball",
        variant_json=_variant(
            "goal",
            "Skill gems",
            {"edits": GEM_EDITS, "meta": {"decide": "Fireball is lost"}},
        ),
    )
    assert "suggestion_step" in _add_step(owner, plan, charm).headers["location"]
    assert "suggestion_step" in _add_step(owner, plan, gem).headers["location"]
    c, g = _steps(owner, plan)
    assert c.detail.startswith(reason) and c.item_text == SWAP_ITEM and c.custom_mods == []
    assert g.detail.startswith("Fireball is lost") and g.kind == "gem" and g.edits is not None
    # they are not ranked options: the panel lists them in their own block data only
    conn = _db(owner)
    try:
        assert planner_finder.list_suggestions(conn, plan.id, "best") == []
    finally:
        conn.close()


def test_keep_as_candidate_only_for_exactly_one_item_swap(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    from poe2gp.web import planner_advisor_view as av

    plan = make_plan(owner)
    run = seed_run(owner, plan)
    swaps = ITEM_PART["change"]["swaps"]
    other = [{"slot": "Weapon 1", "item_text": SWAP_ITEM, "keep_runes": False}]
    variants = {
        "item": {"swaps": swaps},
        "edits": {"swaps": swaps, "edits": ATTR_EDITS},
        "tree": {"swaps": swaps, "tree": TREE},
        "parts": {"swaps": swaps, "meta": {"parts": [ITEM_PART]}},
        "two swaps": {"swaps": swaps + other},
        "decide": {"swaps": swaps, "meta": {"decide": "x"}},
    }
    ids = {
        name: seed_suggestion(
            owner,
            plan,
            run,
            title=name,
            variant_json=_variant("replace", "Weapon 2", change),
        )
        for name, change in variants.items()
    }
    conn = _db(owner)
    try:
        can = {
            name: av.row_view(planner_finder.get_suggestion(conn, plan.id, sid), carry=False)[
                "can_keep"
            ]
            for name, sid in ids.items()
        }
    finally:
        conn.close()
    assert can == {
        "item": True,
        "edits": False,
        "tree": False,
        "parts": False,
        "two swaps": False,
        "decide": False,
    }
    for name, sid in ids.items():
        r = post(owner, plan_url(plan) + f"/suggestions/{sid}/keep")
        if name == "item":
            assert r.status_code == 303 and "suggestion_kept" in r.headers["location"]
        else:
            assert r.status_code == 400 and "Add it as a step" in r.text, name
    conn = _db(owner)
    try:
        assert len(planner.list_candidates(conn, plan.id)) == 1
    finally:
        conn.close()


def test_show_handles_combinations_slotless_rows_and_several_swaps(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan)
    two = [
        {"slot": "Weapon 2", "item_text": SWAP_ITEM, "keep_runes": False},
        {"slot": "Weapon 1", "item_text": SWAP_ITEM.replace("Nightfall", "Dawn"), "keep_runes": 0},
    ]
    many = seed_suggestion(
        owner,
        plan,
        run,
        lever="combo",
        slot="",
        title="Two items",
        variant_json=_variant("combo", "", {"swaps": two, "meta": {"parts": [ITEM_PART]}}),
    )
    gem = seed_suggestion(
        owner,
        plan,
        run,
        lever="goal",
        slot="",
        title="A gem",
        variant_json=_variant("goal", "", {"edits": GEM_EDITS, "meta": {"decide": "r"}}),
    )
    for sid in (many, gem):
        r = post(owner, plan_url(plan) + f"/suggestions/{sid}/show", headers=HX)
        assert r.status_code == 200, sid
    conn = _db(owner)
    try:
        sug = planner_finder.get_suggestion(conn, plan.id, many)
        from poe2gp.web import planner_advisor_routes as routes

        view = routes._show_view(conn, planner.get_plan(conn, plan.id), sug)
    finally:
        conn.close()
    assert len(view["pairs"]) == 2 and view["pair"] is view["pairs"][0]
    assert [p["slot"] for p in view["pairs"]] == ["Weapon 2", "Weapon 1"]
    assert view["parts"][0]["title"] == "Nightfall"


# --------------------------------------------------------------------------- the route (B5a)


def _stats(ehp: float | None, **more: float | None) -> dict[str, float | None]:
    return {"TotalEHP": ehp, "Armour": 1000.0, "EnergyShield": 50.0, "ColdResist": 60.0, **more}


def route_json(**over: Any) -> dict[str, Any]:
    step1 = {
        "title": HOSTILE,
        "suggestion_key": None,
        "parts": [ITEM_PART],
        "cost": ITEM_PART["cost"],
        "total_cost_div": 4.0,
        "stats": _stats(66000.0, ColdResist=75.0),
        "value_u": 0.1,
        "carry_dps": 120_000.0,
        "goal": {"TotalEHP": 0.66, "Armour": 1.2, "EnergyShield": None},
    }
    step2 = {
        **step1,
        "title": "Switch nodes",
        "parts": [ATTR_PART],
        "cost": ATTR_PART["cost"],
        "total_cost_div": 4.0,
        "stats": _stats(70000.0, ColdResist=75.0),
        "carry_dps": 130_000.0,
        "goal": {"TotalEHP": 1.4, "Armour": 1.2, "EnergyShield": None},
    }
    route = {
        "steps": [step1, step2],
        "goal": {"TotalEHP": 0.6, "Armour": 1.0, "EnergyShield": None},
        "start": {**_stats(60000.0, ColdResist=60.0), "carry_dps": 100_000.0},
        "not_reached": [{"title": "Mageblood <b>", "reason": "price unknown"}],
        "partial": False,
    }
    return {**route, **over}


@pytest.fixture
def routed(owner: TestClient, engine: FakeEngine, started: Any) -> tuple[planner.Plan, int]:
    plan = make_plan(owner)
    run = seed_run(owner, plan, route_json=json.dumps(route_json()))
    return plan, run


def _route_post(owner: TestClient, plan: planner.Plan, index: int, run_id: Any, **kw: Any) -> Any:
    url = plan_url(plan) + f"/route/{index}/step"
    return post(owner, url, {"run_id": str(run_id)}, **kw)


def test_route_step_adds_steps_one_to_index_in_order(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, run = routed
    assert "suggestion_step" in _route_post(owner, plan, 2, run).headers["location"]
    first, second = _steps(owner, plan)
    assert (first.title, first.slot, first.keep_runes) == ("Nightfall", "Weapon 2", True)
    assert (second.title, second.edits) == ("Switch 2 attribute nodes", ATTR_EDITS)
    assert first.detail.startswith("Step 1 of the route to your goal.")
    # again, and a smaller index: nothing is missing
    assert "suggestion_step_exists" in _route_post(owner, plan, 2, run).headers["location"]
    assert "suggestion_step_exists" in _route_post(owner, plan, 1, run).headers["location"]
    assert len(_steps(owner, plan)) == 2


def test_route_step_adds_only_what_is_missing(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, run = routed
    assert _route_post(owner, plan, 1, run).status_code == 303
    assert [s.title for s in _steps(owner, plan)] == ["Nightfall"]
    assert "suggestion_step" in _route_post(owner, plan, 2, run).headers["location"]
    assert [s.title for s in _steps(owner, plan)] == ["Nightfall", "Switch 2 attribute nodes"]


def test_a_missing_earlier_route_step_goes_before_the_later_one_already_in_the_plan(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, run = routed
    assert _route_post(owner, plan, 2, run).status_code == 303
    conn = _db(owner)
    try:
        conn.execute("DELETE FROM planner_steps WHERE title = ?", ("Nightfall",))
        conn.commit()
    finally:
        conn.close()
    # asking for step 2 again adds the missing step 1 BEFORE step 2 (the route order)
    assert "suggestion_step" in _route_post(owner, plan, 2, run).headers["location"]
    assert [s.title for s in _steps(owner, plan)] == ["Nightfall", "Switch 2 attribute nodes"]
    assert [s.position for s in _steps(owner, plan)] == [1, 2]


@pytest.mark.parametrize("held", [(2,), (1,), (3,), (1, 3), (2, 3), ()])
def test_missing_route_steps_each_go_to_their_own_place(
    owner: TestClient, engine: FakeEngine, started: Any, held: tuple[int, ...]
) -> None:
    """Whatever part of the route the plan holds: "Add steps 1-3" ends in the route's order."""
    plan = make_plan(owner)
    route = route_json()
    third = json.loads(json.dumps(route["steps"][0]))
    third["title"] = "Third"
    third["parts"][0]["title"] = "Third"
    third["parts"][0]["change"]["swaps"][0].update(slot="Helmet", item_text="Third helmet")
    route["steps"].append(third)
    run = seed_run(owner, plan, route_json=json.dumps(route))
    assert _route_post(owner, plan, 3, run).status_code == 303
    want = [(s.slot, s.item_text) for s in _steps(owner, plan)]
    assert len(want) == 3
    conn = _db(owner)
    try:
        for step in _steps(owner, plan):
            if step.position not in held:
                conn.execute("DELETE FROM planner_steps WHERE id = ?", (step.id,))
        conn.commit()
    finally:
        conn.close()
    assert _route_post(owner, plan, 3, run).status_code == 303
    assert [(s.slot, s.item_text) for s in _steps(owner, plan)] == want


def test_a_step_deleted_in_the_same_moment_is_a_message_not_an_error(
    owner: TestClient, routed: tuple[planner.Plan, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, run = routed

    def gone(*_a: Any, **_k: Any) -> None:
        raise LookupError("no such step")

    monkeypatch.setattr(planner, "add_steps", gone)
    answer = _route_post(owner, plan, 2, run)
    assert answer.status_code == 409
    assert "Nothing was added" in answer.text


def test_route_step_checks_owner_csrf_run_index_and_league(
    owner: TestClient,
    stranger: TestClient,
    engine: FakeEngine,
    routed: tuple[planner.Plan, int],
) -> None:
    plan, run = routed
    use_engine(stranger, engine)
    url = plan_url(plan) + "/route/1/step"
    assert post(stranger, url, {"run_id": str(run)}).status_code == 403
    assert owner.post(url, data={"run_id": str(run)}, follow_redirects=False).status_code == 403
    for bad in ("", "abc", "-1", str(run + 99), " "):
        r = post(owner, url, {"run_id": bad})
        assert r.status_code == 400 and "out of date" in r.text, bad
    for index in (0, 3, 99):
        assert _route_post(owner, plan, index, run).status_code == 404, index
    elsewhere = plan_url(plan, "elsewhere") + "/route/1/step"
    assert post(owner, elsewhere, {"run_id": str(run)}).status_code == 404
    assert _steps(owner, plan) == []


def test_route_step_refuses_a_stale_run_and_another_plans_run(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    old = seed_run(owner, plan, route_json=json.dumps(route_json()))
    fresh = seed_run(owner, plan, route_json=json.dumps(route_json()))
    # the newest run is the one that counts: an older run id is out of date
    r = _route_post(owner, plan, 1, old)
    assert fresh > old and r.status_code == 400 and "out of date" in r.text
    assert _route_post(owner, plan, 1, fresh).status_code == 303
    other = make_plan(owner, title="Other")
    other_run = seed_run(owner, other, route_json=json.dumps(route_json()))
    r = _route_post(owner, plan, 1, other_run)
    assert r.status_code == 400  # another plan's run is not this plan's current run
    # the plan changed since the run: it is stale
    conn = _db(owner)
    try:
        conn.execute("UPDATE planner_finder_runs SET snapshot_id = NULL WHERE id = ?", (fresh,))
        conn.commit()
    finally:
        conn.close()
    assert _route_post(owner, plan, 1, fresh).status_code == 400


def test_route_step_without_a_route_or_with_a_broken_one_is_404(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan)  # no route
    assert _route_post(owner, plan, 1, run).status_code == 404
    conn = _db(owner)
    try:
        conn.execute("UPDATE planner_finder_runs SET route_json = '{\"steps\": 5'")
        conn.commit()
    finally:
        conn.close()
    assert _route_post(owner, plan, 1, run).status_code == 404
    assert owner.get(plan_url(plan) + "/route/1/show").status_code == 404


def test_route_step_is_all_or_nothing_when_the_plan_is_full(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, run = routed
    conn = _db(owner)
    try:
        user = _user(owner, "owner")
        filler = [{"title": f"S{i}", "kind": "other"} for i in range(planner.MAX_STEPS - 1)]
        planner.add_steps(conn, plan.id, user, filler)
    finally:
        conn.close()
    r = _route_post(owner, plan, 2, run)
    assert r.status_code == 400 and "at most" in r.text
    assert len(_steps(owner, plan)) == planner.MAX_STEPS - 1  # neither of the two was added


def test_route_show_is_readable_by_members_and_escapes_the_title(
    owner: TestClient, stranger: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, _run = routed
    for client in (owner, stranger):
        r = client.get(plan_url(plan) + "/route/1/show")
        assert r.status_code == 200
        assert "&lt;script&gt;" in r.text and "<script>alert(1)" not in r.text
    assert owner.get(plan_url(plan) + "/route/9/show").status_code == 404
    assert owner.get(plan_url(plan) + "/route/0/show").status_code == 404
    assert owner.get(plan_url(plan, "elsewhere") + "/route/1/show").status_code == 404


# --------------------------------------------------------------------------- route view model


def _view(owner: TestClient, plan: planner.Plan, **kw: Any) -> dict[str, Any] | None:
    from poe2gp.web import planner_advisor_view as av

    conn = _db(owner)
    try:
        run = planner_finder.current_run(conn, plan.id)
        return av.route_view(conn, planner.get_plan(conn, plan.id), run, **kw)
    finally:
        conn.close()


def test_route_view_numbers_shares_and_in_plan(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, run = routed
    view = _view(owner, plan)
    assert view is not None and [s["number"] for s in view["steps"]] == [1, 2]
    s1, s2 = view["steps"]
    assert s1["title"] == HOSTILE and s1["parts"][0]["kind"] == "item"
    assert s1["parts"][0]["slot"] == "Weapon 2" and s1["parts"][0]["lever"] == "Replace"
    assert s2["parts"][0]["kind"] == "attribute" and "2 attribute nodes" in s2["parts"][0]["text"]
    assert (s1["ehp"]["before"], s1["ehp"]["after"]) == ("60,000", "66,000")
    assert (s1["ehp"]["diff"], s1["ehp"]["pct"], s1["ehp"]["cls"]) == ("+6,000", "+10.0%", "up")
    assert (s2["ehp"]["before"], s2["ehp"]["after"]) == ("66,000", "70,000")  # previous step
    assert [r["label"] for r in s1["res"]] == ["Fire", "Cold", "Lightning", "Chaos"]
    cold = s1["res"][1]
    assert (cold["before"], cold["after"], cold["diff"]) == ("60%", "75%", "+15%")
    assert s1["total"] == {"div": 4.0, "text": "4 div"} and s1["cost"]["text"] == "4 div"
    assert s2["cost"]["text"] == "free" and s2["total"]["text"] == "4 div"
    # shares: 0..100 bar, text may pass 100
    assert s2["goal"]["ehp"]["before"]["text"] == "66%"
    over = s2["goal"]["ehp"]["after"]
    assert (over["text"], over["bar"], over["over"], over["value"]) == ("140%", 100.0, True, 140.0)
    assert s1["goal"]["es"]["after"] is None  # the goal has no such value
    assert view["start"]["goal"]["ehp"]["text"] == "60%"
    assert view["not_reached"] == [{"title": "Mageblood <b>", "reason": "price unknown"}]
    assert view["partial"] is False and s1["carry"] is None  # no carry: no damage line
    assert (s1["in_plan"], s2["in_plan"], s1["suggestion_id"]) == (False, False, None)
    assert _route_post(owner, plan, 1, run).status_code == 303
    view = _view(owner, plan)
    assert view is not None
    assert [s["in_plan"] for s in view["steps"]] == [True, False]
    conn = _db(owner)
    try:
        conn.execute("UPDATE planner_steps SET status = 'skipped'")
        conn.commit()
    finally:
        conn.close()
    view = _view(owner, plan)
    assert view is not None and view["steps"][0]["in_plan"] is False


def test_route_view_shows_carry_damage_only_with_a_carry(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    from poe2gp.web import planner_advisor_view as av

    route = route_json()
    with_carry = av.build_route(route, carry=True)
    assert with_carry is not None
    carry = with_carry["steps"][0]["carry"]
    assert (carry["before"], carry["after"], carry["pct"]) == ("100,000", "120,000", "+20.0%")
    without = av.build_route(route, carry=False)
    assert without is not None and without["steps"][0]["carry"] is None


def test_route_view_keeps_the_price_labels_of_made_up_prices(
    owner: TestClient, engine: FakeEngine
) -> None:
    from poe2gp.web import planner_advisor_view as av

    route = route_json()
    route["steps"][0]["cost"] = {"div": 12.0, "kind": "estimate", "note": "a guess"}
    route["steps"][1]["cost"] = {"div": None, "kind": "unknown", "note": ""}
    view = av.build_route(route)
    assert view is not None
    assert view["steps"][0]["cost"]["kind"] == "estimate"
    assert view["steps"][0]["cost"]["text"] == "12 div"
    assert view["steps"][1]["cost"]["text"] == "price unknown"
    assert view["steps"][1]["cost"]["kind"] == ""


@pytest.mark.parametrize(
    "route",
    [
        None,
        [],
        "x",
        {},
        {"steps": 5, "start": {}},
        {"steps": [1], "start": {}},
        {"steps": [], "start": []},
        {"steps": []},
    ],
)
def test_route_view_has_no_view_without_a_valid_shape(route: Any) -> None:
    from poe2gp.web import planner_advisor_view as av

    assert av.build_route(route) is None


def test_route_view_survives_missing_keys_and_null_stats() -> None:
    from poe2gp.web import planner_advisor_view as av

    hollow = {"steps": [{}, {"stats": None, "parts": [1, {"change": 5}, {"title": 3}]}]}
    view = av.build_route({**hollow, "start": {}, "not_reached": [None, {"title": 1}]})
    assert view is not None and len(view["steps"]) == 2
    step = view["steps"][0]
    assert step["ehp"]["after"] == "?" and step["ehp"]["diff"] == "" and step["title"] == ""
    assert step["cost"]["text"] == "price unknown" and step["total"]["text"] == "?"
    assert step["goal"]["ehp"] == {"before": None, "after": None}
    assert view["steps"][1]["parts"][1]["kind"] == "other"
    assert view["not_reached"] == [{"title": "1", "reason": ""}]
    junk = {"steps": [{"stats": {"TotalEHP": float("nan"), "ColdResist": "x"}}], "start": {}}
    assert av.build_route(junk) is not None


def test_route_view_is_none_for_broken_stored_json(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    seed_run(owner, plan, route_json="not json at all")
    assert _view(owner, plan) is None
    conn = _db(owner)
    try:
        conn.execute("UPDATE planner_finder_runs SET route_json = '[1, 2]'")
        conn.commit()
    finally:
        conn.close()
    assert _view(owner, plan) is None


def test_decide_rows_carry_their_reason(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    from poe2gp.web import planner_advisor_view as av

    plan = make_plan(owner)
    run = seed_run(owner, plan)
    seed_suggestion(
        owner,
        plan,
        run,
        lever="goal",
        title=HOSTILE,
        variant_json=_variant("goal", "Weapon 2", {"meta": {"decide": "it is lost <b>"}}),
    )
    seed_suggestion(owner, plan, run, title="Ranked")
    conn = _db(owner)
    try:
        rows = av.decide_rows(conn, planner.get_plan(conn, plan.id))
        ranked = [s.title for s in planner_finder.list_suggestions(conn, plan.id, "best")]
    finally:
        conn.close()
    assert [r["reason"] for r in rows] == ["it is lost <b>"] and rows[0]["sug"].title == HOSTILE
    assert ranked == ["Ranked"]  # a "You decide" row is never ranked


# --------------------------------------------------------------------------- tabs


def _ctx(owner: TestClient, plan: planner.Plan, tab: str = "") -> dict[str, Any]:
    from poe2gp.web import planner_advisor_view as av

    conn = _db(owner)
    try:
        return av.advisor_context(conn, planner.get_plan(conn, plan.id), tab)
    finally:
        conn.close()


def test_the_route_tab_is_first_and_the_default_when_a_route_exists(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, _run = routed
    ctx = _ctx(owner, plan)
    assert ctx["tab"] == "route" and ctx["tabs"][0] == ("route", "Route to goal")
    assert [k for k, _ in ctx["tabs"]] == ["route", "best", "biggest", "gaps"]
    assert ctx["route"] is not None and ctx["counts"]["route"] == 2
    assert _ctx(owner, plan, "best")["tab"] == "best"  # an explicit tab wins
    assert _ctx(owner, plan, "gaps")["tab"] == "gaps"
    assert _ctx(owner, plan, "bogus")["tab"] == "route"  # unknown: the default, no error
    panel = owner.get(plan_url(plan) + "/advisor")
    assert panel.status_code == 200
    assert owner.get(plan_url(plan) + "/advisor?tab=nonsense").status_code == 200


def test_without_a_route_there_is_no_route_tab_and_best_is_the_default(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan)
    seed_suggestion(owner, plan, run)
    ctx = _ctx(owner, plan)
    assert ctx["tab"] == "best" and [k for k, _ in ctx["tabs"]] == ["best", "biggest", "gaps"]
    assert ctx["route"] is None and ctx["decide"] == []
    assert _ctx(owner, plan, "route")["tab"] == "best"  # a tab the plan does not have
    assert owner.get(plan_url(plan) + "/advisor?tab=route").status_code == 200


def test_context_without_a_run_or_a_build_has_empty_route_data(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    ctx = _ctx(owner, plan)
    assert ctx["route"] is None and ctx["decide"] == [] and ctx["tab"] == "best"


def test_a_stale_run_shows_no_route(owner: TestClient, routed: tuple[planner.Plan, int]) -> None:
    plan, run = routed
    conn = _db(owner)
    try:
        conn.execute("UPDATE planner_finder_runs SET snapshot_id = NULL WHERE id = ?", (run,))
        conn.commit()
    finally:
        conn.close()
    ctx = _ctx(owner, plan)
    assert ctx["route"] is None and ctx["tab"] == "best"


# --------------------------------------------------------------------------- A9, real engine

REAL_XML = (Path(__file__).parent / "fixtures" / "pob" / "planner_build.xml").read_text()
NEW_HELM = (
    "Rarity: RARE\nTest Helm\nPlumed Cap\nItem Level: 80\nSockets: S S\nRune: None\nRune: None\n"
    "LevelReq: 61\nImplicits: 0\n+90 to maximum Life\n"
)


@pytest.fixture(scope="module")
def real_engine() -> Iterator[Any]:
    import os

    pob = None
    for cand in (os.environ.get("POE2GP_TEST_POB_DIR"), str(ROOT / ".cache" / "pob")):
        if cand and (Path(cand) / "src" / "HeadlessWrapper.lua").is_file():
            pob = Path(cand)
            break
    if pob is None:
        pytest.skip("no PoB install (POE2GP_TEST_POB_DIR or <repo>/.cache/pob)")
    from poe2gp.pob_engine import PobEngine

    engine = PobEngine(pob, timeout=120)
    yield engine
    engine.close()


def test_a_combination_added_as_steps_has_the_numbers_of_the_combination(
    owner: TestClient, real_engine: Any, started: Any
) -> None:
    """A9: a market-like item (its runes move over) + attribute switches, added as steps and
    recalculated: the last step is ONE evaluation of the folded parts, and the first step is
    the item alone. Without keep_runes the numbers would differ."""
    from poe2gp import planner_combos as pc
    from poe2gp import planner_costs as costs
    from poe2gp.planner_options import Variant
    from poe2gp.pob_engine import xmledit
    from poe2gp.pob_engine.types import Swap
    from poe2gp.pob_engine.xmledit import BuildEdits, apply_edits

    use_engine(owner, real_engine)
    conn = _db(owner)
    try:
        user = _user(owner, "owner")
        plan = planner.create_plan(conn, league_id=_league(conn), user=user, title="Real")
        planner.import_snapshot(conn, real_engine, plan.id, user, xml=REAL_XML, role="current")
        plan = planner.get_plan(conn, plan.id)
    finally:
        conn.close()
    nodes = [n for n, a in xmledit.attribute_nodes(REAL_XML).items() if a == "str"][:2]
    assert len(nodes) == 2
    item = Variant(
        "replace", "Helmet", "Test Helm", "replace:Helmet:x",
        swaps=[Swap("Helmet", NEW_HELM, keep_runes=True)],
    )  # fmt: skip
    switch = Variant(
        "combo", "Passive tree", "Switch 2 attribute nodes", "combo:attr",
        edits=BuildEdits(attributes={n: "int" for n in nodes}), meta={"switch": True},
    )  # fmt: skip
    combo = pc.combine([pc.Part(item, costs.Cost(3.0, "trade", "")), pc.Part(switch, costs.free())])
    run = seed_run(owner, plan)
    sid = seed_suggestion(
        owner,
        plan,
        run,
        lever="combo",
        slot="Helmet",
        title=combo.title,
        detail=combo.detail,
        variant_json=json.dumps(combo.as_json()),
        cost_div=3.0,
        trade_url=None,
    )
    assert "suggestion_step" in _add_step(owner, plan, sid).headers["location"]
    conn = _db(owner)
    try:
        steps = planner.recalc_steps(conn, real_engine, plan.id, _user(owner, "owner"))
    finally:
        conn.close()
    assert [s.keep_runes for s in steps] == [True, False] and not any(s.stale for s in steps)
    alone = real_engine.evaluate(REAL_XML, [Swap("Helmet", NEW_HELM, keep_runes=True)]).stats
    folded = real_engine.evaluate(
        apply_edits(REAL_XML, combo.edits), [Swap("Helmet", NEW_HELM, keep_runes=True)]
    ).stats
    assert steps[0].expected == alone and steps[1].expected == folded
    without = real_engine.evaluate(
        apply_edits(REAL_XML, combo.edits), [Swap("Helmet", NEW_HELM, keep_runes=False)]
    ).stats
    assert without != folded  # the flag matters: this is what the step now keeps


# --------------------------------------------------------------------------- the page (B5b)


def _panel(client: TestClient, plan: planner.Plan, tab: str = "") -> str:
    url = plan_url(plan) + "/advisor" + (f"?tab={tab}" if tab else "")
    r = client.get(url)
    assert r.status_code == 200
    return r.text


def test_route_tab_is_first_and_shows_steps_progress_and_buttons_to_the_owner(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, run = routed
    html = _panel(owner, plan)
    assert html.index("Route to goal") < html.index("Best value")
    assert "Follow the steps in this order: each one works on top of the ones before." in html
    assert "How far the route gets you" in html
    assert html.count('class="pl-goal-line"') == 2  # Effective HP and armour; ES is unknown
    assert '<progress class="pl-goal-bar' in html and "goal passed after the route" in html
    assert html.count('id="route-step-') == 2 and "Of your goal after this step" in html
    assert "60,000" in html and "66,000" in html and "Total so far: 4 div" in html
    assert "Mageblood &lt;b&gt;" in html and "Not reached (1)" in html
    assert "Add to my plan" in html and "Add steps 1-2 to my plan" in html
    assert f'name="run_id" value="{run}"' in html and "/route/2/step" in html
    assert 'href="' + plan_url(plan) + '/route/1/show"' in html and 'rel="nofollow"' in html
    assert "Cold resistance" in html and "Fire resistance" not in html  # only what changes


def test_route_tab_others_see_details_but_no_add_button(
    owner: TestClient, stranger: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, _run = routed
    html = _panel(stranger, plan)
    assert "/route/1/show" in html and "/route/1/step" not in html
    assert "Add to my plan" not in html and "run_id" not in html


def test_route_tab_marks_steps_in_the_plan(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, run = routed
    assert "suggestion_step" in _route_post(owner, plan, 1, run).headers["location"]
    html = _panel(owner, plan)
    assert html.count("In your plan") == 1 and "/route/1/step" not in html
    assert "/route/2/step" in html and "Add to my plan" in html  # step 1 is there: no "1-2"
    assert "Add steps 1-2" not in html


def test_route_tab_without_steps_or_partial_or_without_a_goal(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    seed_run(owner, plan, route_json=json.dumps(route_json(steps=[], partial=True)))
    html = _panel(owner, plan)
    assert "No step gets you closer within your budget and the rules." in html
    assert '<details class="pl-notreached" open>' in html  # the list is open without steps
    assert "ran out of time" in html and "pl-rt-step" not in html
    plain = make_plan(owner)
    seed_run(owner, plain)
    html = _panel(owner, plain)
    assert "Route to goal" not in html and "pl-rt" not in html
    assert "Route to goal" not in _panel(owner, plain, "route")


def test_you_decide_block_is_outside_the_ranked_list(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, run = routed
    sid = seed_suggestion(
        owner,
        plan,
        run,
        lever="goal",
        title="Odd <i>one</i>",
        variant_json=_variant("goal", "Weapon 2", {"meta": {"decide": "it is lost <b>"}}),
    )
    ranked = seed_suggestion(owner, plan, run, title="Ranked one")
    for tab in ("route", "best", "biggest", "gaps"):
        html = _panel(owner, plan, tab)
        assert "PoB cannot judge these fairly, so they are not ranked." in html
        assert f'id="sug-{sid}-d"' in html and "Odd &lt;i&gt;one&lt;/i&gt;" in html
        assert "it is lost &lt;b&gt;" in html and "Why it is not ranked" in html
        assert '<details class="pl-decide" id="adv-decide">' in html  # closed: a route exists
    best = _panel(owner, plan, "best")
    assert f'id="sug-{ranked}"' in best and f'id="sug-{sid}"' not in best
    assert best.index("Ranked one") < best.index("You decide")
    assert "From your goal" in best


def test_you_decide_is_open_without_a_route(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan)
    seed_suggestion(
        owner,
        plan,
        run,
        lever="goal",
        variant_json=_variant("goal", "Weapon 2", {"meta": {"decide": "why"}}),
    )
    assert '<details class="pl-decide" id="adv-decide" open>' in _panel(owner, plan)


def test_a_combination_lists_its_parts_and_adds_as_several_steps(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan)
    seed_suggestion(
        owner,
        plan,
        run,
        lever="combo",
        slot="",
        title="Nightfall plus nodes",
        variant_json=_variant("combo", "", {"meta": {"parts": [ITEM_PART, ATTR_PART]}}),
    )
    html = _panel(owner, plan, "best")
    assert "Add as 2 steps" in html and 'class="pl-parts"' in html
    assert html.count('class="pl-part ') == 2 and "pl-adv-combo" in html
    assert "Switch 2 attribute nodes" in html and "4 div" in html and "free" in html
    assert 'class="pl-slot-tag"></span>' not in html  # no empty slot tag
    single = seed_suggestion(owner, plan, run, title="Single")
    assert "Add as step" in _panel(owner, plan, "best") and single


def test_route_show_fragment_and_plain_link_both_work(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, _run = routed
    frag = owner.get(plan_url(plan) + "/route/2/show", headers=HX)
    assert frag.status_code == 200 and "<html" not in frag.text
    assert 'id="route-show-2"' in frag.text and "Stats before and after step 2" in frag.text
    assert "70,000" in frag.text and "Cold resistance" not in frag.text  # unchanged at step 2
    first = owner.get(plan_url(plan) + "/route/1/show", headers=HX)
    assert "Cold resistance" in first.text and "&lt;script&gt;alert(1)" in first.text
    plain = owner.get(plan_url(plan) + "/route/1/show")
    assert plain.status_code == 200 and "<html" in plain.text
    assert 'id="route-page-1"' in plain.text and "Back to the route" in plain.text
    assert "Follow the steps in this order" in plain.text  # the panel is on the page too


def test_page_ids_are_unique_and_new_tabs_links_have_rel(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    import re

    plan, _run = routed
    seed_suggestion(
        owner,
        plan,
        routed[1],
        lever="goal",
        variant_json=_variant("goal", "Weapon 2", {"meta": {"decide": "why"}}),
    )
    html = _panel(owner, plan)
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids)), [i for i in ids if ids.count(i) > 1]
    for tag in re.findall(r"<a [^>]*>", html):
        if 'target="_blank"' in tag:
            assert "noopener" in tag and "noreferrer" in tag


def test_tree_partial_marks_switched_attribute_nodes() -> None:
    from jinja2 import Environment, FileSystemLoader

    root = Path(__file__).parent.parent / "src" / "poe2gp" / "templates"
    env = Environment(loader=FileSystemLoader(root), autoescape=True)
    macro = env.get_template("_tree.html").module.passive_tree
    base = {
        "added": [],
        "removed": [],
        "focus": [5, 6],
        "added_rows": [],
        "removed_rows": [],
        "exact": True,
    }
    sw = [
        {"id": 5, "name": "Attribute", "from": "str", "to": "int"},
        {"id": 6, "name": "Attri<b>", "from": "", "to": "dex"},
    ]
    html = str(macro("0_5", [1], "", "Monk", [], {**base, "switched": sw}))
    assert 'data-switched="5:str:int,6::dex"' in html
    assert "Switch to another attribute (2)" in html and "Strength" in html
    assert "pt-sw-sw" in html and "names no passive to remove" not in html
    plain = str(macro("0_5", [1], "", "Monk", [], {**base, "switched": []}))
    assert "data-switched" not in plain and "pt-sw-sw" not in plain
    assert "names no passive to remove" in plain
    root = Path(__file__).parent.parent / "src" / "poe2gp" / "static"
    js, css = (root / "tree.js").read_text(), (root / "tree.css").read_text()
    assert "data-switched" in js and "pt-mark-sw" in css and "pt-glyph-sw" in css


# --------------------------------------------------------------------------- fix round 1 (B5)


def _decide_option(owner: TestClient, plan: planner.Plan, run: int, **cols: Any) -> int:
    return seed_suggestion(
        owner,
        plan,
        run,
        lever="goal",
        variant_json=_variant("goal", "Weapon 2", {"meta": {"decide": "why"}}),
        **cols,
    )


def test_f1_hide_in_you_decide_targets_its_own_box(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, run = routed
    sid = _decide_option(owner, plan, run)
    html = _panel(owner, plan, "best")
    assert f'hx-target="#adv-show-{sid}-d"' in html
    r = post(
        owner,
        plan_url(plan) + f"/suggestions/{sid}/show",
        {"box": f"adv-show-{sid}-d"},
        headers=HX,
    )
    assert r.status_code == 200 and f'data-pl-dismiss="#adv-show-{sid}-d"' in r.text


def test_f2_a_panel_opened_before_the_first_check_lands_on_the_route_later(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    import re

    plan = make_plan(owner)
    first = _panel(owner, plan)
    assert "advisor?tab=" not in first  # no tab was picked: none is written into the address
    seed_run(owner, plan, route_json=json.dumps(route_json()))
    addr = re.search(r'hx-get="([^"]+/advisor[^"]*)" hx-trigger="advisor-refresh"', first)
    assert addr is not None
    later = owner.get(addr.group(1).replace("&amp;", "&"), headers=HX)
    assert later.status_code == 200 and 'aria-current="page"' in later.text
    assert 'class="pl-tab pl-tab-on" aria-current="page"' in later.text
    assert "Route to goal" in later.text and "pl-rt-step" in later.text
    picked = _panel(owner, plan, "biggest")
    assert 'advisor?tab=biggest" hx-trigger="advisor-refresh"' in picked


def test_f2_the_status_poll_does_not_pin_a_tab(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    seed_run(owner, plan, status="running")
    html = _panel(owner, plan)
    assert "part=status" in html and "part=status&amp;tab=" not in html
    assert "part=status&amp;tab=gaps" in _panel(owner, plan, "gaps").replace("&amp;amp;", "&amp;")


def test_f3_add_as_n_steps_counts_the_steps_that_are_really_added(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan)
    two = [
        {"slot": "Weapon 2", "item_text": SWAP_ITEM, "keep_runes": False},
        {"slot": "Weapon 1", "item_text": SWAP_ITEM.replace("Nightfall", "Dawn"), "keep_runes": 0},
    ]
    both = _part("Two items", "replace", "Weapon 2", {"swaps": two}, 4.0)
    sid = seed_suggestion(
        owner,
        plan,
        run,
        lever="combo",
        slot="",
        title="Two parts",
        variant_json=_variant("combo", "", {"meta": {"parts": [both, ATTR_PART]}}),
    )
    assert "Add as 3 steps" in _panel(owner, plan, "best")  # 2 parts, 3 steps
    assert (
        "suggestion_step"
        in post(owner, plan_url(plan) + f"/suggestions/{sid}/step").headers["location"]
    )
    assert len(_steps(owner, plan)) == 3


def test_f4_the_same_item_with_another_runes_flag_is_another_step(
    owner: TestClient, routed: tuple[planner.Plan, int]
) -> None:
    plan, run = routed
    _route_post(owner, plan, 1, run)
    conn = _db(owner)
    try:
        conn.execute("UPDATE planner_steps SET keep_runes = 0")
        conn.commit()
    finally:
        conn.close()
    assert "suggestion_step" in _route_post(owner, plan, 1, run).headers["location"]
    assert [s.keep_runes for s in _steps(owner, plan)] == [False, True]


def _damaged_route() -> dict[str, Any]:
    route = route_json()
    route["steps"][1] = {**route["steps"][1], "parts": [{"title": "x", "change": "broken"}]}
    return route


def test_f5_a_damaged_step_does_not_hide_the_route(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = make_plan(owner)
    run = seed_run(owner, plan, route_json=json.dumps(_damaged_route()))
    view = _view(owner, plan)
    assert view is not None and [s["number"] for s in view["steps"]] == [1, 2]
    assert [s["addable"] for s in view["steps"]] == [True, False]
    assert view["steps"][1]["in_plan"] is False
    html = _panel(owner, plan)
    assert "/route/1/step" in html and "/route/2/step" not in html and "pl-rt-step" in html
    r = _route_post(owner, plan, 2, run)
    assert r.status_code == 400 and "cannot be added" in r.text
    assert _steps(owner, plan) == []  # not even step 1


def test_f8_the_header_slot_belongs_to_the_item_named_next_to_it(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    from poe2gp.web import planner_advisor_routes as routes

    plan = make_plan(owner)
    run = seed_run(owner, plan)
    two = [
        {"slot": "Weapon 2", "item_text": SWAP_ITEM, "keep_runes": False},
        {"slot": "Weapon 1", "item_text": SWAP_ITEM.replace("Nightfall", "Dawn"), "keep_runes": 0},
    ]
    sid = seed_suggestion(
        owner,
        plan,
        run,
        lever="combo",
        slot="Belt",
        variant_json=_variant("combo", "Belt", {"swaps": two}),
    )
    conn = _db(owner)
    try:
        sug = planner_finder.get_suggestion(conn, plan.id, sid)
        view = routes._show_view(conn, planner.get_plan(conn, plan.id), sug)
    finally:
        conn.close()
    assert view["slot"] == "Weapon 2" and view["new_name"] == "Nightfall"


def test_f9_f11_f12_page_details(owner: TestClient, routed: tuple[planner.Plan, int]) -> None:
    import re

    plan, run = routed
    _decide_option(owner, plan, run)
    seed_suggestion(owner, plan, run)
    assert '<h3 class="pl-adv-title">' in _panel(owner, plan, "best")
    assert '<h3 class="pl-adv-title">' in _panel(owner, plan, "route")  # "You decide" rows
    assert '<h4 class="pl-adv-title">' in _panel(owner, plan, "gaps")  # below their h3
    assert '<h4 class="pl-adv-title">' not in _panel(owner, plan, "best")
    plain = owner.get(plan_url(plan) + "/route/1/show").text
    frag = owner.get(plan_url(plan) + "/route/1/show", headers=HX).text
    ids = re.findall(r'\bid="([^"]+)"', plain)
    assert len(ids) == len(set(ids)), [i for i in ids if ids.count(i) > 1]
    assert 'id="route-page-1"' in plain and 'id="route-show-1"' in frag
    inner = re.findall(r'\bid="([^"]+)"', frag)
    assert not set(inner) & {i for i in ids if i.startswith("tip-")}  # page vs opened box


def test_f9_carry_row_only_when_it_changes() -> None:
    from jinja2 import Environment, FileSystemLoader

    root = Path(__file__).parent.parent / "src" / "poe2gp" / "templates"
    env = Environment(loader=FileSystemLoader(root), autoescape=True)
    env.filters["trade_href"] = lambda v: v
    from poe2gp.web import planner_advisor_view as av

    def render(before: float, after: float) -> str:
        m = av.metric(before, after)
        rt = {
            "number": 1,
            "title": "t",
            "ehp": m,
            "armour": m,
            "es": m,
            "res": [],
            "carry": av.metric(before, after),
        }
        return env.get_template("_planner_route_show.html").render(rt=rt)

    assert "Carry damage" not in render(100.0, 100.0)
    assert "Carry damage" in render(100.0, 200.0)


def test_an_option_that_widens_an_open_gap_says_so(owner: TestClient) -> None:
    """Fire is 7 % under its cap today: an option that takes 11 % more must not look like a
    pure gain, in the list, in "You decide" and in its details."""
    plan = make_plan(owner)
    gap = {"key": "res:FireResist", "label": "Missing 7% Fire resistance."}
    gap |= {"kind": "res", "stat": "FireResist", "deficit": 7.0}
    run_id = seed_run(owner, plan, base={"has_damage": False, "gaps": [gap]})
    worse = {"TotalEHP": 72000.0, "FireResist": 57.0, "FireResistMax": 75.0}
    ranked = seed_suggestion(owner, plan, run_id, stats_json=json.dumps(worse))
    text = "Fire resistance: 18% under its cap instead of 7%"
    page = owner.get(f"{plan_url(plan)}/advisor?tab=best").text
    assert text in page
    assert text in post(owner, f"{plan_url(plan)}/suggestions/{ranked}/show", headers=HX).text


@pytest.mark.parametrize(
    ("fire", "expected"),
    [(57.0, True), (68.0, False), (70.0, False), (75.0, False), (None, False)],
)
def test_widened_gaps_only_names_what_gets_worse(fire: float | None, expected: bool) -> None:
    from types import SimpleNamespace

    from poe2gp.web import planner_advisor_view as adv

    gap = {"key": "res:FireResist", "kind": "res", "stat": "FireResist", "deficit": 7.0}
    sug: Any = SimpleNamespace(stats={"FireResist": fire, "FireResistMax": 75.0})
    assert bool(adv.widened_gaps(sug, {"gaps": [gap, "damaged"]})) is expected
    assert adv.widened_gaps(sug, None) == []
