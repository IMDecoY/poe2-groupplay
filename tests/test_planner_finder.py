"""Upgrade advisor: levers, market sweep, carry scoring, lifecycle (spec upgrade-advisor T4).

Fast tests use a fake engine; the real-PoB ones (marked ``needs_pob``) run on the fixture builds
in tests/fixtures/pob and the recorded trade responses in tests/fixtures/trade (no network).
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from poe2gp import db, planner
from poe2gp import planner_finder as pf
from poe2gp import planner_market as pm
from poe2gp import planner_value as pv
from poe2gp.auth import User
from poe2gp.config import Settings
from poe2gp.pob_engine import PobEngine, get_engine, xml_to_code
from poe2gp.pob_engine.types import (
    EngineUnavailable,
    EquippedItem,
    EvalResult,
    Swap,
)
from poe2gp.trade_api import RateLimiter, TradeClient
from poe2gp.trade_stats import StatIndex

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).parent / "fixtures"
LEAGUE = "Conquerors of Wraeclast"
SEARCH_HEADERS = {
    "x-rate-limit-ip": "5:10:60,15:60:300",
    "x-rate-limit-ip-state": "1:10:0,1:60:0",
}
FETCH_HEADERS = {
    "x-rate-limit-ip": "12:4:10,16:12:300",
    "x-rate-limit-ip-state": "1:4:0,1:12:0",
}


def _pob_dir() -> Path | None:
    for cand in (os.environ.get("POE2GP_TEST_POB_DIR"), str(ROOT / ".cache" / "pob")):
        if cand and (Path(cand) / "src" / "HeadlessWrapper.lua").is_file():
            return Path(cand)
    return None


needs_pob = pytest.mark.skipif(
    _pob_dir() is None,
    reason="no PoB install: set POE2GP_TEST_POB_DIR or install PoB into <repo>/.cache/pob",
)

# --------------------------------------------------------------------------- shared helpers


def _seed_db(path: Path) -> sqlite3.Connection:
    conn = db.connect(path)
    db.migrate(conn)
    conn.execute(
        "INSERT INTO leagues (slug, name, status, trade_id) VALUES ('cow', ?, 'current', ?)",
        (LEAGUE, LEAGUE),
    )
    for username, admin in (("alice", 0), ("bob", 0)):
        conn.execute(
            "INSERT INTO users (username, pw_hash, is_admin) VALUES (?, 'x', ?)", (username, admin)
        )
    league_id = int(conn.execute("SELECT id FROM leagues").fetchone()["id"])
    for item_id, name, value in (
        ("chaos", "Chaos Orb", 0.05),
        ("divine", "Divine Orb", 1.0),
        ("exalted", "Exalted Orb", 0.02),
        ("esh", "Esh's Catalyst", 0.5),
    ):
        conn.execute(
            "INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at) "
            "VALUES (?, ?, ?, ?, '2026-12-22T00:00:00Z')",
            (league_id, item_id, name, value),
        )
    return conn


def _user(conn: sqlite3.Connection, name: str = "alice") -> User:
    row = conn.execute("SELECT id FROM users WHERE username = ?", (name,)).fetchone()
    return User(id=int(row["id"]), username=name, is_admin=False)


def _league_id(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT id FROM leagues").fetchone()["id"])


def _make_plan(
    conn: sqlite3.Connection, engine: Any, xml: str, *, title: str = "Plan"
) -> planner.Plan:
    user = _user(conn)
    plan = planner.create_plan(conn, league_id=_league_id(conn), user=user, title=title)
    planner.import_snapshot(conn, engine, plan.id, user, xml=xml, role="current")
    return planner.get_plan(conn, plan.id)


def _trade_client(
    sent: list[httpx.Request] | None = None,
    fetch_ids: Sequence[str] | None = None,
    on_search: Callable[[dict[str, Any]], httpx.Response | None] | None = None,
) -> TradeClient:
    search = json.loads((FIX / "trade" / "search.sanitized.json").read_text())
    fetch = json.loads((FIX / "trade" / "fetch.sanitized.json").read_text())
    for listing in fetch["result"]:  # copies with the two rune sockets the worn Howl has
        listing["item"]["sockets"] = [{"group": 0, "type": "rune"}] * 2

    def handler(request: httpx.Request) -> httpx.Response:
        if sent is not None:
            sent.append(request)
        if request.url.path.startswith("/api/trade2/search/"):
            if on_search is not None:
                custom = on_search(json.loads(request.content))
                if custom is not None:
                    return custom
            return httpx.Response(200, json=search, headers=SEARCH_HEADERS)
        return httpx.Response(200, json=fetch, headers=FETCH_HEADERS)

    return TradeClient(
        httpx.Client(transport=httpx.MockTransport(handler)),
        limiter=RateLimiter(sleep=lambda _s: None),
        sleep=lambda _s: None,
    )


def _stat_index() -> StatIndex:
    data = json.loads((FIX / "trade" / "stats.json").read_text())
    return StatIndex(data["result"])


# --------------------------------------------------------------------------- fake engine

FAKE_XML = "<PathOfBuilding2><Character Name='Fake'/></PathOfBuilding2>"
CARRY_XML = "<PathOfBuilding2><Character Name='Carry'/></PathOfBuilding2>"
HELMET = """Rarity: RARE
Test Helm
Plumed Cap
Item Level: 80
Implicits: 0
{range:0.5}+(10-30)% to Cold Resistance
{range:0.5}+(-20-20)% to Fire Resistance
"""


def _r_of(text: str, word: str) -> float:
    for line in text.splitlines():
        if word in line and line.startswith("{range:"):
            return float(line[len("{range:") : line.index("}")])
    return 0.5


class FakeEngine:
    """Engine stand-in: one rare helmet, resistances follow its two rolled lines.

    Cold = 50 + 20*r_cold, Fire = 60 + 30*r_fire (75 = capped at r 0.5), EHP follows cold.
    export_buffs says "B" for a top cold roll (buff-changing), else "A"; the carry deals 1000
    with buff set A and 2000 with B.
    """

    def __init__(self) -> None:
        self.evaluations: list[tuple[str, ...]] = []
        self.exports = 0
        self.carry_with_buffs: list[str] = []
        self.carry_plain = 0

    def available(self) -> bool:
        return True

    def close(self) -> None:
        pass

    def item_texts(self, xml: str) -> dict[str, EquippedItem]:
        return {
            "Helmet": EquippedItem(
                "Helmet",
                "1",
                HELMET,
                "Test Helm",
                "Plumed Cap",
                "RARE",
                None,
                None,
                None,
                0,
                (),
                False,
            )
        }

    def _rolls(self, swaps: Sequence[Swap]) -> tuple[float, float]:
        text = swaps[0].item_text if swaps else HELMET
        return _r_of(text, "Cold"), _r_of(text, "Fire")

    def evaluate(
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
        imported_buffs: str | None = None,
    ) -> EvalResult:
        if imported_buffs is not None:
            self.carry_with_buffs.append(imported_buffs)
            return EvalResult({"DamageDPS": 2000.0 if imported_buffs == "B" else 1000.0})
        if pob_xml == CARRY_XML:
            self.carry_plain += 1
            return EvalResult({"DamageDPS": 500.0})
        self.evaluations.append(tuple(s.slot for s in swaps))
        cold_r, fire_r = self._rolls(swaps)
        cold, fire = 50 + 20 * cold_r, 60 + 30 * fire_r
        stats: dict[str, float | None] = {
            "TotalEHP": 10_000.0 + 200 * cold,
            "PhysicalMaximumHitTaken": 6000.0,
            "FireMaximumHitTaken": 6000.0,
            "ColdMaximumHitTaken": 5000.0 + 50 * cold,
            "LightningMaximumHitTaken": 6000.0,
            "ChaosMaximumHitTaken": None,
            "ColdResist": cold,
            "ColdResistMax": 75.0,
            "ColdResistOverCap": max(0.0, cold - 75),
            "FireResist": fire,
            "FireResistMax": 75.0,
            "FireResistOverCap": max(0.0, fire - 75),
            "LightningResist": 75.0,
            "LightningResistMax": 75.0,
            "LightningResistOverCap": 0.0,
            "DamageDPS": 0.0,
        }
        return EvalResult(stats, {}, {"Helmet": "Test Helm"}, {}, {"level": "90"})

    def export_buffs(
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
    ) -> str:
        self.exports += 1
        return "B" if _r_of(swaps[0].item_text if swaps else HELMET, "Cold") >= 0.99 else "A"

    def rune_catalog(self, xml: str, slot: str) -> list[dict]:
        return []

    def rune_names(self) -> frozenset[str]:
        return frozenset()

    def tree_info(self, xml: str, max_points: int = 6) -> dict:
        return {"points_budget": 10, "points_used": 10, "allocated": [], "candidates": []}


def _env(engine: Any, **kw: Any) -> pf.FinderEnv:
    return pf.FinderEnv(
        engine=engine, league_name=LEAGUE, levers=kw.pop("levers", ("rolls",)), **kw
    )


@pytest.fixture(autouse=True)
def idle_scheduler() -> Iterator[None]:
    """The worker slots are process-wide: a test must not start while an earlier test's worker
    thread is still finishing (and counting against the cap)."""

    def wait() -> None:
        deadline = time.monotonic() + 15
        while pf.active_workers() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pf.active_workers() == 0

    wait()
    yield
    wait()
    pf._claimed.clear()  # run ids repeat from test to test (each has its own database)


@pytest.fixture()
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = _seed_db(tmp_path / "advisor.db")
    yield c
    c.close()


# --------------------------------------------------------------------------- fast tests


def test_drops_breaking_variants(conn: sqlite3.Connection) -> None:
    """T4.5: a variant that breaks a hard rule is never stored."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine))
    assert run is not None and run.status == "done", run
    sugs = pf.list_suggestions(conn, plan.id, "best")
    cold = [s for s in sugs if "Cold Resistance" in s.title]
    assert cold and cold[0].lever == "rolls"
    base = engine.evaluate(FAKE_XML).stats
    stored = conn.execute("SELECT stats_json FROM planner_suggestions").fetchall()
    assert stored
    for row in stored:
        assert pv.breaks(base, json.loads(row["stats_json"])) == []
    # the Fire roll to its minimum (r=0 -> 60, below the 75 cap that base meets) was offered
    # to the engine but dropped
    assert not any("Fire Resistance" in s["title"] for s in _all_rows(conn))


def _all_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM planner_suggestions").fetchall()


def test_roll_costs_and_gaps(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    pf.run_sync(conn, plan.id, "cli", _env(engine))
    sug = pf.list_suggestions(conn, plan.id, "best")[0]
    assert "Cold Resistance" in sug.title and sug.cost_kind == "estimate"
    assert sug.cost_div is not None and sug.cost_div > 1  # Divine estimate, not free
    assert [g["key"] for g in sug.gaps] == ["res:ColdResist"]
    assert sug.gaps[0]["closed"] is False  # 70 of 75: still 5 short
    assert sug.variant["swaps"][0]["slot"] == "Helmet"  # enough for Keep/Add without an engine
    groups = pf.gap_view(conn, plan.id)
    assert [g.key for g in groups] == ["res:ColdResist"]
    assert groups[0].options[0].id == sug.id


def test_carry_scoring(conn: sqlite3.Connection) -> None:
    """T4.7: buff-changing variants are scored by the carry; defence-only ones reuse base."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    user = _user(conn)
    carry_code = xml_to_code(CARRY_XML)
    plan = planner.link_carry(conn, engine, plan.id, user, code=carry_code, label="Monk")
    assert plan.carry_label == "Monk" and plan.has_carry
    assert planner.get_carry_code(conn, plan.id) == carry_code
    engine.carry_with_buffs.clear()
    run = pf.run_sync(conn, plan.id, "carry", _env(engine))
    assert run is not None and run.status == "done"
    assert run.base["dps"] == 1000.0 and run.base["dps_without_buffs"] == 500.0
    assert run.base["buff_gain"] == pytest.approx(1.0)
    cold = next(s for s in pf.list_suggestions(conn, plan.id, "best") if "Cold" in s.title)
    assert cold.delta["dps"] == pytest.approx(1.0)  # carry 1000 -> 2000 with the new buffs
    # base import + the one buff-changing variant; the Fire roll to max (defence only) reused it
    assert engine.carry_with_buffs == ["A", "B"]
    assert engine.exports >= 3


def test_carry_without_damage_is_refused(conn: sqlite3.Connection) -> None:
    class Dead(FakeEngine):
        def evaluate(self, pob_xml: str, *a: Any, **kw: Any) -> EvalResult:  # type: ignore[override]
            if pob_xml == CARRY_XML:
                return EvalResult({"DamageDPS": 0.0})
            return super().evaluate(pob_xml, *a, **kw)

    engine = Dead()
    plan = _make_plan(conn, engine, FAKE_XML)
    with pytest.raises(ValueError, match="shows no damage"):
        planner.link_carry(conn, engine, plan.id, _user(conn), code=xml_to_code(CARRY_XML))
    assert not planner.get_plan(conn, plan.id).has_carry
    # owner only
    with pytest.raises(PermissionError):
        planner.link_carry(
            conn, FakeEngine(), plan.id, _user(conn, "bob"), code=xml_to_code(CARRY_XML)
        )


def test_budget_and_cost_fields(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    alice, bob = _user(conn), _user(conn, "bob")
    assert planner.set_budget(conn, plan.id, alice, 12.5).budget_div == 12.5
    assert planner.set_budget(conn, plan.id, alice, None).budget_div is None
    for bad in (-1, float("inf"), "x", True):
        with pytest.raises(ValueError):
            planner.set_budget(conn, plan.id, alice, bad)  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        planner.set_budget(conn, plan.id, bob, 1.0)
    step = planner.add_step(
        conn, engine, plan.id, alice, {"title": "Aegis", "kind": "jewel", "cost_div": 58}
    )
    assert step.cost_div == 58.0
    assert (
        planner.update_step(conn, engine, plan.id, step.id, alice, cost_div=None).cost_div is None
    )
    with pytest.raises(ValueError, match="cost_div"):
        planner.update_step(conn, engine, plan.id, step.id, alice, cost_div=-3)
    with pytest.raises(ValueError, match="cost_div"):
        planner.add_step(
            conn, engine, plan.id, alice, {"title": "x", "kind": "gear", "cost_div": "a"}
        )


def test_biggest_view_uses_budget(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    pf.run_sync(conn, plan.id, "cli", _env(engine))
    assert pf.list_suggestions(conn, plan.id, "biggest")
    planner.set_budget(conn, plan.id, _user(conn), 0.5)  # every Divine estimate is above it
    assert pf.list_suggestions(conn, plan.id, "biggest") == []
    with pytest.raises(ValueError):
        pf.list_suggestions(conn, plan.id, "nope")


def test_finder_lifecycle(conn: sqlite3.Connection) -> None:
    """T4.8: one active run per plan; restart -> interrupted; stale heartbeat -> failed."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    factory = lambda _c, _p: _env(engine)  # noqa: E731
    first = pf.start_finder(conn, plan.id, "import", env_factory=factory, spawn=False)
    assert first is not None and first.status == "queued" and first.active
    again = pf.start_finder(conn, plan.id, "manual", env_factory=factory, spawn=False)
    assert again is not None and again.id == first.id  # the active run is returned
    assert conn.execute("SELECT COUNT(*) FROM planner_finder_runs").fetchone()[0] == 1
    # a restart interrupts it with a fixed text
    assert pf.sweep_stale_runs(conn, startup=True) == 1
    run = pf.get_run(conn, first.id)
    assert run.status == "interrupted" and run.error == "interrupted: server restarted"
    # a RUNNING run whose heartbeat is older than 30 minutes has died
    second = pf.start_finder(conn, plan.id, "manual", env_factory=factory, spawn=False)
    assert second is not None
    conn.execute(
        "UPDATE planner_finder_runs SET status = 'running', "
        "heartbeat_at = '2020-01-01T00:00:00Z' WHERE id = ?",
        (second.id,),
    )
    assert pf.sweep_stale_runs(conn) == 1
    failed = pf.get_run(conn, second.id)
    assert failed.status == "failed" and failed.error == "no progress for 30 minutes"
    # bad trigger / plan without a current snapshot
    with pytest.raises(ValueError):
        pf.start_finder(conn, plan.id, "nope", env_factory=factory, spawn=False)
    empty = planner.create_plan(conn, league_id=_league_id(conn), user=_user(conn), title="E")
    assert pf.start_finder(conn, empty.id, "import", env_factory=factory, spawn=False) is None


def test_finder_runs_in_background_thread(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    closed: list[bool] = []
    plan = _make_plan(conn, engine, FAKE_XML)
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])

    def factory(_c: sqlite3.Connection, _p: planner.Plan) -> pf.FinderEnv:
        return _env(engine, close=lambda: closed.append(True))

    run = pf.start_finder(
        conn, plan.id, "bought", env_factory=factory, connect=lambda: db.connect(path)
    )
    assert run is not None
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and pf.get_run(conn, run.id).active:
        time.sleep(0.05)
    done = pf.get_run(conn, run.id)
    assert done.status == "done" and done.trigger == "bought" and not done.stale
    assert closed == [True]  # the run closed its own engine
    assert pf.list_suggestions(conn, plan.id, "best")
    # a new current snapshot makes the stored results stale: nothing is shown for it
    planner.import_snapshot(
        conn, engine, plan.id, _user(conn), xml=FAKE_XML + "<!-- 2 -->", role="current"
    )
    assert pf.get_run(conn, run.id).stale
    assert pf.current_run(conn, plan.id) is None
    assert pf.list_suggestions(conn, plan.id, "best") == []
    assert pf.gap_view(conn, plan.id) == []


def test_finder_failures_use_fixed_texts(conn: sqlite3.Connection) -> None:
    class Down(FakeEngine):
        def evaluate(self, *a: Any, **kw: Any) -> EvalResult:  # type: ignore[override]
            raise EngineUnavailable("/opt/pob/secret/path is missing")

    plan = _make_plan(conn, FakeEngine(), FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(Down()))
    assert run is not None and run.status == "failed"
    assert run.error == "PoB engine not available"

    class Boom(FakeEngine):
        def item_texts(self, xml: str) -> dict[str, EquippedItem]:
            raise RuntimeError("sqlite at /var/lib/x exploded")

    run = pf.run_sync(conn, plan.id, "cli", _env(Boom()))
    assert run is not None and run.status == "failed" and run.error == "the advisor run failed"


def test_finder_budget(conn: sqlite3.Connection) -> None:
    """T4.8: hitting the evaluation (or time) budget ends the run as partial."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, max_evals=3))
    assert run is not None and run.status == "done"
    assert run.budget_note == "partial: budget reached" and run.partial
    assert run.evals <= 4
    # time budget: a clock that jumps past max_seconds after the first reading
    ticks = iter(range(0, 10_000, 500))
    plan2 = _make_plan(conn, engine, FAKE_XML, title="Timed")
    timed = pf.run_sync(
        conn, plan2.id, "cli", _env(engine, max_seconds=100, clock=lambda: float(next(ticks)))
    )
    assert timed is not None and timed.partial


def test_finder_uses_own_engine(conn: sqlite3.Connection, tmp_path: Path) -> None:
    """T4.8: the production env builds a NEW PobEngine, never the process singleton."""
    settings = Settings(data_dir=tmp_path, pob_dir=tmp_path / "pob")
    stats = json.loads((FIX / "trade" / "stats.json").read_text())
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=stats)))
    plan = _make_plan(conn, FakeEngine(), FAKE_XML)
    env = pf.default_env_factory(settings, http)(conn, plan)
    try:
        assert isinstance(env.engine, PobEngine)
        assert env.engine is not get_engine(settings.pob_dir)
        assert env.league_name == LEAGUE and env.trade is not None
        assert env.stat_id("+75% to Cold Resistance", "explicit") == "explicit.stat_4220027924"
        second = pf.default_env_factory(settings, http)(conn, plan)
        assert second.engine is not env.engine  # one engine per run
        second.close and second.close()
    finally:
        assert env.close is not None
        env.close()


def test_market_res_safety_uses_pseudo_totals_and_target_slack() -> None:
    from poe2gp import planner_market as pm

    def stat_id(line: str, group: str) -> str | None:
        assert group == "pseudo"
        for el in ("Fire", "Cold", "Lightning"):
            if f"total to {el} Resistance" in line:
                return f"pseudo.{el.lower()}"
        return None

    ctx = SimpleNamespace(
        base_stats={
            "ColdResist": 54.0,
            "ColdResistOverCap": 0.0,
            "FireResist": 90.0,
            "FireResistOverCap": 15.0,
            "LightningResist": -170.0,
        },
        base_sources={
            "ColdResist": [("Item: Helm (Helmet)", 55.0)],
            "FireResist": [("Item: Helm (Helmet) (all elemental)", 20.0)],
            "LightningResist": [("Item: Helm (Helmet)", 10.0)],
        },
        targets_norm=[{"stat": "LightningResist", "op": "<=", "value": -150.0}],
    )
    filters = pm.res_requirements(ctx, "Helmet", "Helm", stat_id)
    assert {"id": "pseudo.cold", "value": {"min": 55}} in filters  # worn 55, nothing overcapped
    assert {"id": "pseudo.fire", "value": {"min": 5}} in filters  # 20 given - 15 overcap
    # lightning target <= -150 is met (-170): the item may add at most 20 more than the worn 10
    assert {"id": "pseudo.lightning", "value": {"max": 30}} in filters
    # an UNMET target gets no filter (nothing to lose)
    ctx.base_stats["LightningResist"] = -100.0
    assert not any(
        f["id"] == "pseudo.lightning" for f in pm.res_requirements(ctx, "Helmet", "Helm", stat_id)
    )
    # a >= target met with slack 5: the item may give at most 5 less than the worn 10
    ctx.targets_norm = [{"stat": "LightningResist", "op": ">=", "value": -105.0}]
    got = pm.res_requirements(ctx, "Helmet", "Helm", stat_id)
    assert {"id": "pseudo.lightning", "value": {"min": 5}} in got


def test_run_prunes_old_runs(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    for _ in range(pf.RUNS_KEPT + 2):
        pf.run_sync(conn, plan.id, "cli", _env(engine))
    ids = [r["id"] for r in conn.execute("SELECT id FROM planner_finder_runs")]
    assert len(ids) == pf.RUNS_KEPT
    # suggestions of pruned runs are gone (cascade)
    rows = conn.execute("SELECT DISTINCT run_id FROM planner_suggestions").fetchall()
    assert {r["run_id"] for r in rows} <= set(ids)
    assert conn.execute("SELECT COUNT(*) FROM planner_suggestions").fetchone()[0] <= (
        pf.MAX_STORED * pf.RUNS_KEPT
    )


def test_get_suggestion_scoped_to_plan(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    other = _make_plan(conn, engine, FAKE_XML, title="Other")
    pf.run_sync(conn, plan.id, "cli", _env(engine))
    sug = pf.list_suggestions(conn, plan.id, "best")[0]
    assert pf.get_suggestion(conn, plan.id, sug.id).id == sug.id
    with pytest.raises(LookupError):
        pf.get_suggestion(conn, other.id, sug.id)


def test_finder_budget_notes_a_capped_lever(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lever that used up its evaluation share says so (partial: <lever> capped)."""
    monkeypatch.setitem(pf.LEVER_EVAL_CAPS, "rolls", 1)
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine))
    assert run is not None and run.status == "done"
    assert "partial: rolls capped" in run.budget_note and run.partial


def test_rune_names_failure_skips_runes(conn: sqlite3.Connection) -> None:
    from poe2gp.pob_engine.types import EngineError

    class NoRunes(FakeEngine):
        def rune_names(self) -> frozenset[str]:
            raise EngineError("rune data missing")

    engine = NoRunes()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("runes", "rolls")))
    assert run is not None and run.status == "done" and run.error is None
    assert pf.list_suggestions(conn, plan.id, "best")  # the other levers still ran


def test_damage_lost_variants_are_dropped(conn: sqlite3.Connection) -> None:
    """A variant that leaves the build without damage is a hard break, however good its EHP."""

    class Damage(FakeEngine):
        lose = True

        def evaluate(self, pob_xml: str, *a: Any, **kw: Any) -> EvalResult:  # type: ignore[override]
            result = super().evaluate(pob_xml, *a, **kw)
            swaps = a[0] if a else kw.get("swaps", ())
            lost = self.lose and bool(swaps) and _r_of(swaps[0].item_text, "Cold") >= 0.99
            return dataclasses.replace(
                result, stats={**result.stats, "DamageDPS": 0.0 if lost else 1000.0}
            )

    engine = Damage()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine))
    assert run is not None and run.status == "done" and run.base["has_damage"] is True
    assert not any("Cold" in s.title for s in pf.list_suggestions(conn, plan.id, "best"))
    # control: the same variant is offered while it keeps its damage
    control = Damage()
    control.lose = False
    plan2 = _make_plan(conn, control, FAKE_XML, title="Control")
    pf.run_sync(conn, plan2.id, "cli", _env(control))
    assert any("Cold" in s.title for s in pf.list_suggestions(conn, plan2.id, "best"))


def test_trigger_during_a_run_queues_a_follow_up(conn: sqlite3.Connection) -> None:
    """A trigger that meets an active run flags it; a follow-up run starts when it ends."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    factory = lambda _c, _p: _env(engine)  # noqa: E731
    first = pf.start_finder(conn, plan.id, "import", env_factory=factory, spawn=False)
    assert first is not None and not first.rerun
    again = pf.start_finder(conn, plan.id, "bought", env_factory=factory, spawn=False)
    assert again is not None and again.id == first.id and again.rerun
    pf.execute_run(conn, first.id, _env(engine))
    follow = pf._followup(conn, first.id, 1500)
    assert follow is not None and follow != first.id
    row = conn.execute("SELECT trigger, status FROM planner_finder_runs WHERE id = ?", (follow,))
    assert tuple(row.fetchone()) == ("bought", "queued")
    # nothing flagged, nothing moved: no follow-up
    pf.execute_run(conn, follow, _env(engine))
    assert pf._followup(conn, follow, 1500) is None


def test_manual_trigger_during_a_run_needs_no_follow_up(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    factory = lambda _c, _p: _env(engine)  # noqa: E731
    first = pf.start_finder(conn, plan.id, "import", env_factory=factory, spawn=False)
    assert first is not None
    for trigger in ("manual", "cli"):
        again = pf.start_finder(conn, plan.id, trigger, env_factory=factory, spawn=False)
        assert again is not None and again.id == first.id and not again.rerun
    pf.execute_run(conn, first.id, _env(engine))
    assert pf._followup(conn, first.id, 1500) is None  # nothing moved, nothing worth rerunning
    # a changed-inputs trigger still queues one
    second = pf.start_finder(conn, plan.id, "manual", env_factory=factory, spawn=False)
    assert second is not None
    assert pf.start_finder(conn, plan.id, "carry", env_factory=factory, spawn=False).rerun
    pf.execute_run(conn, second.id, _env(engine))
    follow = pf._followup(conn, second.id, 1500)
    assert follow is not None


def test_a_run_that_is_no_longer_queued_is_not_started(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    queued = pf.start_finder(
        conn, plan.id, "import", env_factory=lambda _c, _p: _env(engine), spawn=False
    )
    assert queued is not None
    pf.sweep_stale_runs(conn, startup=True)  # interrupted before its worker got going
    out = pf.execute_run(conn, queued.id, _env(engine))
    assert out.status == "interrupted" and out.evals == 0 and out.started_at is None
    # the lock is free, so a new run can start without an IntegrityError
    assert pf.start_finder(
        conn, plan.id, "import", env_factory=lambda _c, _p: _env(engine), spawn=False
    )


def test_run_uses_the_snapshot_it_was_queued_for(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    factory = lambda _c, _p: _env(engine)  # noqa: E731
    queued = pf.start_finder(conn, plan.id, "import", env_factory=factory, spawn=False)
    assert queued is not None
    old_snapshot = queued.snapshot_id
    planner.import_snapshot(
        conn, engine, plan.id, _user(conn), xml=FAKE_XML + "<!-- 2 -->", role="current"
    )
    done = pf.execute_run(conn, queued.id, _env(engine))
    assert done.status == "done" and done.snapshot_id == old_snapshot and done.stale
    assert pf.current_run(conn, plan.id) is None  # stale: nothing shown for the new snapshot
    follow = pf._followup(conn, queued.id, 1500)
    assert follow is not None
    fresh = pf.execute_run(conn, follow, _env(engine))
    assert not fresh.stale and fresh.snapshot_id != old_snapshot
    assert pf.current_run(conn, plan.id) is not None
    # a carry linked after queueing supersedes the run (it would be scored without it)
    queued2 = pf.start_finder(conn, plan.id, "manual", env_factory=factory, spawn=False)
    assert queued2 is not None
    planner.link_carry(conn, engine, plan.id, _user(conn), code=xml_to_code(CARRY_XML))
    out = pf.execute_run(conn, queued2.id, _env(engine))
    assert out.status == "interrupted" and out.error == pf.ERR_SUPERSEDED
    assert pf._followup(conn, queued2.id, 1500) is not None


def test_worker_chains_the_follow_up(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    gate = threading.Event()
    envs: list[int] = []

    def factory(_c: sqlite3.Connection, _p: planner.Plan) -> pf.FinderEnv:
        gate.wait(10)
        envs.append(1)
        return _env(engine, close=lambda: envs.append(-1))

    first = pf.start_finder(
        conn, plan.id, "import", env_factory=factory, connect=lambda: db.connect(path)
    )
    assert first is not None
    again = pf.start_finder(conn, plan.id, "bought", env_factory=factory)
    assert again is not None and again.id == first.id and again.rerun
    gate.set()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        done = conn.execute("SELECT COUNT(*) FROM planner_finder_runs WHERE status='done'")
        if done.fetchone()[0] >= 2:
            break
        time.sleep(0.05)
    triggers = [r[0] for r in conn.execute("SELECT trigger FROM planner_finder_runs ORDER BY id")]
    assert triggers == ["import", "bought"]
    assert sorted(envs) == [-1, -1, 1, 1]  # each run had its own env and closed it


def test_finish_does_not_overwrite_a_swept_run(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.start_finder(
        conn, plan.id, "import", env_factory=lambda _c, _p: _env(engine), spawn=False
    )
    assert run is not None
    pf.sweep_stale_runs(conn, startup=True)
    pf._finish(conn, run.id, "done", note="late")  # the worker ends after the sweep
    after = pf.get_run(conn, run.id)
    assert after.status == "interrupted" and after.error == pf.ERR_INTERRUPTED


def test_connect_failure_marks_the_run_failed(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)

    def broken() -> sqlite3.Connection:
        raise sqlite3.OperationalError("unable to open database file")

    run = pf.start_finder(
        conn, plan.id, "import", env_factory=lambda _c, _p: _env(engine), connect=broken
    )
    assert run is not None and run.status == "failed" and run.error == pf.ERR_FAILED
    # the lock is free again
    assert pf.start_finder(
        conn, plan.id, "import", env_factory=lambda _c, _p: _env(engine), spawn=False
    )


def test_run_sync_closes_the_env_on_every_path(conn: sqlite3.Connection) -> None:
    closed: list[str] = []
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    queued = pf.start_finder(
        conn, plan.id, "import", env_factory=lambda _c, _p: _env(engine), spawn=False
    )
    assert queued is not None  # an active run exists
    out = pf.run_sync(conn, plan.id, "cli", _env(engine, close=lambda: closed.append("active")))
    assert out is not None and out.id == queued.id
    with pytest.raises(ValueError):
        pf.run_sync(conn, plan.id, "nope", _env(engine, close=lambda: closed.append("trigger")))
    empty = planner.create_plan(conn, league_id=_league_id(conn), user=_user(conn), title="E")
    assert (
        pf.run_sync(conn, empty.id, "cli", _env(engine, close=lambda: closed.append("e"))) is None
    )
    # _create_run raising
    conn.execute("DROP INDEX planner_finder_runs_active_idx")
    conn.execute("DROP TABLE planner_suggestions")
    conn.execute("ALTER TABLE planner_finder_runs RENAME TO gone")
    with pytest.raises(sqlite3.Error):
        pf.run_sync(conn, plan.id, "cli", _env(engine, close=lambda: closed.append("create")))
    assert closed == ["active", "trigger", "e", "create"]


def test_env_factory_closes_the_engine_when_setup_fails(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[str] = []
    monkeypatch.setattr(PobEngine, "close", lambda self: closed.append("engine"))

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("no trade client")

    monkeypatch.setattr(pf, "TradeClient", boom)
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    plan = _make_plan(conn, FakeEngine(), FAKE_XML)
    settings = Settings(data_dir=tmp_path, pob_dir=tmp_path / "pob")
    with pytest.raises(RuntimeError):
        pf.default_env_factory(settings, http)(conn, plan)
    assert closed == ["engine"] and http.is_closed


def test_trade_client_is_told_the_time_left(conn: sqlite3.Connection) -> None:
    now = [0.0]
    trade = SimpleNamespace(max_wait_s=None, searches=0)
    env = _env(FakeEngine(), trade=trade, max_seconds=100, clock=lambda: now[0])
    runner = pf.Runner(conn, 1, None, env)  # type: ignore[arg-type]
    now[0] = 30.0
    assert runner.trade_client() is trade and trade.max_wait_s == pytest.approx(70.0)
    now[0] = 99.9
    runner.trade_client()
    assert trade.max_wait_s >= 1.0  # never zero: the budget check ends the run, not the wait


def test_tree_removal_needs_every_line_to_be_overcapped_res() -> None:
    over = {"FireResist", "ColdResist"}
    assert pf._only_overcapped_res(["+10% to Fire Resistance"], over)
    assert pf._only_overcapped_res(["+10% to Fire Resistance", "+5% to Cold Resistance"], over)
    # a second stat on the node: removing it would cost that stat too
    assert not pf._only_overcapped_res(["+10% to Fire Resistance", "+20 to Strength"], over)
    assert not pf._only_overcapped_res(["+10% to Fire Resistance", "10% increased Life"], over)
    assert not pf._only_overcapped_res(["+10% to Lightning Resistance"], over)  # not overcapped
    # all elemental resistances need all three elements over the cap
    assert not pf._only_overcapped_res(["+8% to all Elemental Resistances"], over)
    assert pf._only_overcapped_res(
        ["+8% to all Elemental Resistances"], {"FireResist", "ColdResist", "LightningResist"}
    )
    assert not pf._only_overcapped_res([], over)


# --- unique rolls priced by real copies (spec 4.2) ------------------------------------------

RING = """Rarity: UNIQUE
Ventor's Gamble
Ruby Ring
Item Level: 80
Implicits: 0
{range:0.2}+(20-40)% to Cold Resistance
{range:0.5}+(-20-20)% to Lightning Resistance
"""
_RES_LINE = re.compile(r"\+\((-?\d+)-(-?\d+)\)% to (\w+) Resistance")


def _ring(cold: int, lightning: int) -> str:
    return (
        "Rarity: UNIQUE\nVentor's Gamble\nRuby Ring\nItem Level: 80\nImplicits: 0\n"
        f"{{range:0.5}}+({cold}-{cold})% to Cold Resistance\n"
        f"{{range:0.5}}+({lightning}-{lightning})% to Lightning Resistance\n"
    )


class RingEngine(FakeEngine):
    """One worn Ventor's Gamble; resistances are read from the ring text."""

    LISTINGS = {  # id -> (chaos price, cold, lightning)
        "A": (5, 40, 40),  # +40 lightning: breaks a lightning target
        "B": (6, 40, 0),
        "C": (7, 40, -10),
        "D": (8, 30, -20),
        "E": (9, 24, -25),
    }

    def item_texts(self, xml: str) -> dict[str, EquippedItem]:
        return {
            "Ring 1": EquippedItem(
                "Ring 1",
                "1",
                RING,
                "Ventor's Gamble",
                "Ruby Ring",
                "UNIQUE",
                None,
                None,
                None,
                0,
                (),
                False,
            )
        }

    def item_texts_from_trade(self, listings: Sequence[dict]) -> list[str]:
        return [_ring(*self.LISTINGS[str(lst["id"])][1:]) for lst in listings]

    def evaluate(self, pob_xml: str, swaps: Sequence[Swap] = (), *a: Any, **kw: Any) -> EvalResult:  # type: ignore[override]
        text = swaps[0].item_text if swaps else RING
        vals = {}
        for line in text.splitlines():
            m = _RES_LINE.search(line)
            if m:
                lo, hi = int(m.group(1)), int(m.group(2))
                r = float(line[len("{range:") : line.index("}")])
                vals[m.group(3)] = round(lo + r * (hi - lo))
        cold, light = 30 + vals["Cold"], -170 + vals["Lightning"]
        stats: dict[str, float | None] = {
            "TotalEHP": 10_000.0 + 100 * cold,
            "PhysicalMaximumHitTaken": 6000.0,
            "FireMaximumHitTaken": 6000.0,
            "ColdMaximumHitTaken": 6000.0,
            "LightningMaximumHitTaken": 6000.0,
            "ChaosMaximumHitTaken": None,
            "ColdResist": float(cold),
            "ColdResistMax": 75.0,
            "ColdResistOverCap": 0.0,
            "FireResist": 75.0,
            "FireResistMax": 75.0,
            "FireResistOverCap": 0.0,
            "LightningResist": float(light),
            "LightningResistMax": 75.0,
            "LightningResistOverCap": 0.0,
            "DamageDPS": 0.0,
        }
        return EvalResult(stats, {}, {"Ring 1": "Ventor's Gamble"}, {}, {"level": "90"})


def _ring_listings() -> dict[str, dict[str, Any]]:
    return {
        key: {
            "id": key,
            "item": {"name": "Ventor's Gamble", "typeLine": "Ruby Ring", "rarity": "Unique"},
            "listing": {
                "method": "psapi",
                "price": {"type": "~b/o", "amount": price, "currency": "chaos"},
            },
        }
        for key, (price, _c, _l) in RingEngine.LISTINGS.items()
    }


def _ring_trade(bodies: list[dict[str, Any]]) -> TradeClient:
    listings = _ring_listings()
    answers: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = json.loads(request.content)
            bodies.append(body)
            filters = body["query"]["stats"][0]["filters"]
            lowering = any(
                f["id"] == "explicit.lightning" and "max" in f["value"] and f["value"]["max"] < 0
                for f in filters
            )
            ids = ["D", "E"] if lowering else ["A", "B", "C"]
            answers["last"] = ids
            return httpx.Response(
                200,
                json={"id": f"s{len(bodies)}", "result": ids, "total": len(ids)},
                headers=SEARCH_HEADERS,
            )
        asked = request.url.path.rsplit("/", 1)[-1].split(",")
        return httpx.Response(
            200, json={"result": [listings[i] for i in asked]}, headers=FETCH_HEADERS
        )

    return TradeClient(
        httpx.Client(transport=httpx.MockTransport(handler)),
        limiter=RateLimiter(sleep=lambda _s: None),
        sleep=lambda _s: None,
    )


def _ring_stat_id(line: str, group: str) -> str | None:
    if "Cold" in line:
        return "explicit.cold"
    return "explicit.lightning" if "Lightning" in line else None


def _ring_run(
    conn: sqlite3.Connection, targets: list[dict[str, Any]]
) -> tuple[planner.Plan, list[dict[str, Any]]]:
    engine = RingEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    planner.set_targets(conn, plan.id, _user(conn), targets)
    bodies: list[dict[str, Any]] = []
    env = pf.FinderEnv(
        engine=engine,
        league_name=LEAGUE,
        trade=_ring_trade(bodies),
        stat_id=_ring_stat_id,
        levers=("rolls",),
    )
    run = pf.run_sync(conn, plan.id, "cli", env)
    assert run is not None and run.status == "done", run
    return plan, bodies


def test_unique_roll_is_priced_by_a_real_safe_copy(conn: sqlite3.Connection) -> None:
    """A +40 cold copy that also has +40 lightning breaks a lightning target: the cheaper
    listing A is skipped and the cheapest SAFE copy (B) is priced and stored as the swap."""
    plan, bodies = _ring_run(conn, [{"stat": "LightningResist", "op": "<=", "value": -150.0}])
    cold = next(
        s for s in pf.list_suggestions(conn, plan.id, "best") if "roll +40% to Cold" in s.title
    )
    assert cold.cost_kind == "trade" and cold.cost_div == pytest.approx(6 * 0.05)  # B, not A
    assert (
        cold.variant["meta"]["real_listing"] is True and cold.variant["meta"]["listing_id"] == "B"
    )
    swap = cold.variant["swaps"][0]
    assert "(40-40)% to Cold Resistance" in swap["item_text"]  # the real copy, not the idealised
    assert "(0-0)% to Lightning Resistance" in swap["item_text"]
    # the search kept every other rolled line: lightning (a <= target) capped at its current 0
    filters = bodies[0]["query"]["stats"][0]["filters"]
    assert {"id": "explicit.cold", "value": {"min": 40.0}} in filters
    assert {"id": "explicit.lightning", "value": {"max": 0.0}} in filters
    assert bodies[0]["query"]["name"] == "Ventor's Gamble"
    # the dropped copy is not stored anywhere
    assert "A" not in {
        json.loads(r["variant_json"])["meta"].get("listing_id") for r in _all_rows(conn)
    }


def test_unique_roll_lower_direction_uses_max_filters(conn: sqlite3.Connection) -> None:
    """r = 0 (Ventor's lightning down for a <= target): priced by a real copy through a ``max``
    filter on the line and a ``min`` on the lines held (cold stays >= its current value)."""
    plan, bodies = _ring_run(conn, [{"stat": "LightningResist", "op": "<=", "value": -200.0}])
    light = next(
        s
        for s in pf.list_suggestions(conn, plan.id, "best", limit=60)
        if "roll +-20% to Lightning" in s.title or "roll -20% to Lightning" in s.title
    )
    assert light.cost_kind == "trade"
    assert light.cost_div == pytest.approx(8 * 0.05)  # D: cold 30 >= 24 held, lightning -20
    assert light.variant["meta"]["listing_id"] == "D"
    lowering = next(
        b
        for b in bodies
        if {"id": "explicit.lightning", "value": {"max": -20.0}}
        in b["query"]["stats"][0]["filters"]
    )
    assert {"id": "explicit.cold", "value": {"min": 24.0}} in lowering["query"]["stats"][0][
        "filters"
    ]


def test_unique_roll_without_a_safe_copy_is_not_an_option(conn: sqlite3.Connection) -> None:
    class OnlyBreaking(RingEngine):
        LISTINGS = {"A": (5, 40, 40), "B": (6, 40, 30), "C": (7, 40, 25)}

    engine = OnlyBreaking()
    plan = _make_plan(conn, engine, FAKE_XML)
    planner.set_targets(
        conn, plan.id, _user(conn), [{"stat": "LightningResist", "op": "<=", "value": -150.0}]
    )
    env = pf.FinderEnv(
        engine=engine,
        league_name=LEAGUE,
        trade=_ring_trade([]),
        stat_id=_ring_stat_id,
        levers=("rolls",),
    )
    run = pf.run_sync(conn, plan.id, "cli", env)
    assert run is not None and run.status == "done"
    assert not any("Cold" in s.title for s in pf.list_suggestions(conn, plan.id, "best", limit=60))


def test_unique_roll_without_trade_is_a_joint_estimate(conn: sqlite3.Connection) -> None:
    """No trade client: a unique's Divine Orb rerolls EVERY line, so the odds are joint."""
    engine = RingEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    env = pf.FinderEnv(
        engine=engine, league_name=LEAGUE, trade=None, stat_id=_ring_stat_id, levers=("rolls",)
    )
    run = pf.run_sync(conn, plan.id, "cli", env)
    assert run is not None and run.status == "done"
    cold = next(s for s in pf.list_suggestions(conn, plan.id, "best") if "roll +40%" in s.title)
    assert cold.cost_kind == "estimate" and "rerolls every line" in cold.cost_note
    # cold 40 of 20..40 (1 in 21) and lightning at least where it is now (0 of -20..20: 21/41)
    assert cold.cost_div == pytest.approx(1 / ((1 / 21) * (21 / 41)), rel=0.02)


def test_waiting_queued_run_is_not_failed_by_the_sweep(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    queued = pf.start_finder(
        conn, plan.id, "manual", env_factory=lambda _c, _p: _env(engine), spawn=False
    )
    assert queued is not None and queued.waiting and pf.queue_position(conn, queued.id) == 1
    # an hour in the waiting line (no heartbeat ever): still legitimately waiting
    conn.execute(
        "UPDATE planner_finder_runs SET created_at = ?, heartbeat_at = NULL WHERE id = ?",
        (pf._iso(-3600), queued.id),
    )
    assert pf.sweep_stale_runs(conn) == 0
    assert pf.get_run(conn, queued.id).status == "queued"
    # past the waiting limit it fails with a fixed text
    conn.execute(
        "UPDATE planner_finder_runs SET created_at = ? WHERE id = ?",
        (pf._iso(-pf.QUEUED_MAX_WAIT_S - 60), queued.id),
    )
    assert pf.sweep_stale_runs(conn) == 1
    gone = pf.get_run(conn, queued.id)
    assert gone.status == "failed" and gone.error == pf.ERR_QUEUE_TIMEOUT
    assert pf.queue_position(conn, queued.id) is None


def test_server_wide_cap_queues_the_third_run(conn: sqlite3.Connection) -> None:
    """3 plans started at once: at most MAX_ACTIVE_RUNS (2) run, the third waits queued and
    runs when a worker is free (same thread, fresh env)."""
    engine = FakeEngine()
    plans = [_make_plan(conn, engine, FAKE_XML, title=f"P{i}") for i in range(3)]
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    lock = threading.Lock()
    running = [0]
    peak = [0]
    started = {p.id: threading.Event() for p in plans}
    gates = {p.id: threading.Event() for p in plans}

    def factory(_c: sqlite3.Connection, plan: planner.Plan) -> pf.FinderEnv:
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        started[plan.id].set()
        gates[plan.id].wait(30)

        def close() -> None:
            with lock:
                running[0] -= 1

        return _env(engine, close=close)

    assert pf.MAX_ACTIVE_RUNS == 2
    runs = [
        pf.start_finder(conn, p.id, "import", env_factory=factory, connect=lambda: db.connect(path))
        for p in plans
    ]
    assert all(r is not None for r in runs)
    third = runs[2]
    assert third is not None and third.status == "queued" and third.waiting
    assert started[plans[0].id].wait(10) and started[plans[1].id].wait(10)
    assert not started[plans[2].id].wait(0.5)  # no free slot
    assert pf.active_workers() == 2 and pf.queue_position(conn, third.id) == 1
    assert pf.get_run(conn, third.id).status == "queued"
    gates[plans[0].id].set()  # one worker finishes its run ...
    assert started[plans[2].id].wait(20)  # ... and takes the waiting one
    for gate in gates.values():
        gate.set()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        n = conn.execute("SELECT COUNT(*) FROM planner_finder_runs WHERE status='done'")
        if n.fetchone()[0] == 3 and pf.active_workers() == 0:
            break
        time.sleep(0.05)
    assert peak[0] == 2
    assert pf.active_workers() == 0 and running[0] == 0
    statuses = [r["status"] for r in conn.execute("SELECT status FROM planner_finder_runs")]
    assert statuses == ["done"] * 3


def test_unlink_carry_reports_whether_it_removed_one(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    alice = _user(conn)
    assert planner.unlink_carry(conn, plan.id, alice) is False  # nothing linked
    planner.link_carry(conn, engine, plan.id, alice, code=xml_to_code(CARRY_XML), label="M")
    assert planner.unlink_carry(conn, plan.id, alice) is True
    assert not planner.get_plan(conn, plan.id).has_carry
    assert planner.unlink_carry(conn, plan.id, alice) is False
    with pytest.raises(PermissionError):
        planner.unlink_carry(conn, plan.id, _user(conn, "bob"))


def test_store_persists_which_alternatives_only_partly_close(conn: sqlite3.Connection) -> None:
    from poe2gp.planner_options import Option, Variant

    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    planner.add_step(
        conn,
        None,
        plan.id,
        _user(conn),
        {"title": "Greater Aegis", "kind": "jewel", "slot": "Jewel 5", "cost_div": 58},
        recalc=False,
    )
    run = pf.start_finder(
        conn, plan.id, "manual", env_factory=lambda _c, _p: _env(engine), spawn=False
    )
    assert run is not None

    def option(slot: str, title: str, cost: float, fraction: float) -> Option:
        gap = {"key": "res:ColdResist", "label": "Cold", "closed": fraction >= 1.0}
        gap.update(fraction=fraction, before=20.0)
        return Option(
            Variant("replace", slot, title, f"k:{title}"),
            {},
            pv.Breakdown(0.05, 0.0, 0.0, None, 0.0),
            pf.costs.Cost(cost, "trade", "x"),
            [gap],
        )

    patchy = option("Jewel 5", "Pale Sovereign", 18.0, 1.0)
    whole = option("Helmet", "Full roll", 0.3, 1.0)
    half = option("Gloves", "Half roll", 0.2, 0.6)
    ctx = SimpleNamespace(
        plan=planner.get_plan(conn, plan.id),
        steps=planner.get_steps(conn, plan.id),
        gaps=[],
    )
    runner = pf.Runner(conn, run.id, ctx, _env(engine))  # type: ignore[arg-type]
    for opt in (patchy, whole, half):
        runner.options[opt.variant.key] = opt
    pf._store(conn, runner, run.id)
    stored = {s.title: s for s in pf._all_suggestions(conn, run.id)}
    sug = stored["Pale Sovereign"]
    assert sug.alternative_ids == [stored["Full roll"].id, stored["Half roll"].id]
    assert sug.alternative_partly_ids == [stored["Half roll"].id]
    assert "partly" in sug.patch_warning
    # rows written before the key existed read as "none partly"
    old = dict(sug.patch)
    del old["alternative_partly_ids"]
    sug.patch = old
    assert sug.alternative_partly_ids == [] and len(sug.alternative_ids) == 2


# --------------------------------------------------------------------------- real PoB

PLAN_XML = (FIX / "pob" / "planner_build.xml").read_text()
CARRY_REAL = (FIX / "pob" / "carry_build.xml").read_text()


def _rare_helmet_xml() -> str:
    """PLAN_XML with the worn Alpha's Howl turned into a plain rare (worn uniques are never
    replaced); lines are swapped one for one, the item's roll ranges are stored by line."""
    head, sep, rest = PLAN_XML.partition('<Item id="13">')
    item, end, tail = rest.partition("</Item>")
    assert sep and "Alpha&apos;s Howl" in item
    for old, new in (
        ("Rarity: UNIQUE", "Rarity: RARE"),
        ("Alpha&apos;s Howl", "Grim Crown"),
        ("+60 to Spirit", "+10 to maximum Mana"),
        ("Presence Radius is doubled", "+10 to Strength"),
        ("Packleader", "+10 to Dexterity"),
    ):
        assert old in item
        item = item.replace(old, new)
    return head + sep + item + end + tail


@pytest.fixture(scope="module")
def real_engine() -> Iterator[PobEngine]:
    pob = _pob_dir()
    if pob is None:
        pytest.skip("no PoB install (POE2GP_TEST_POB_DIR or <repo>/.cache/pob)")
    engine = PobEngine(pob, timeout=120)
    yield engine
    engine.close()


@pytest.fixture(scope="module")
def scenario(real_engine: PobEngine, tmp_path_factory: pytest.TempPathFactory) -> Any:
    """The user's old build, lightning target <= -200, the 18 div jewel step followed by the
    58 div one; rolls + catalysts measured in real PoB with the recorded trade fixtures."""
    conn = _seed_db(tmp_path_factory.mktemp("adv") / "real.db")
    user = _user(conn)
    plan = _make_plan(conn, real_engine, PLAN_XML)
    planner.set_targets(
        conn, plan.id, user, [{"stat": "LightningResist", "op": "<=", "value": -200.0}]
    )
    planner.set_steps(
        conn,
        real_engine,
        plan.id,
        user,
        [
            {
                "title": "Pale Sovereign 18 div",
                "kind": "jewel",
                "slot": "Jewel 50864",
                "custom_mods": ["+21% to Cold Resistance"],
                "cost_div": 18,
            },
            {
                "title": "Greater Aegis 58 div",
                "kind": "jewel",
                "slot": "Jewel 50864",
                "cost_div": 58,
            },
        ],
    )
    sent: list[httpx.Request] = []
    env = pf.FinderEnv(
        engine=real_engine,
        league_name=LEAGUE,
        trade=_trade_client(sent),
        stat_id=_stat_index().stat_id_for,
        levers=("rolls", "catalyst"),
        max_seconds=900,
    )
    run = pf.run_sync(conn, plan.id, "cli", env)
    yield SimpleNamespace(conn=conn, plan=plan, user=user, run=run, sent=sent)
    conn.close()


@needs_pob
def test_finds_helmet_roll(scenario: Any) -> None:
    """T4.2: the Alpha's Howl top roll is in the top 3 of Best value and under Fix gaps -> Cold."""
    conn, plan = scenario.conn, scenario.plan
    assert scenario.run is not None and scenario.run.status == "done", scenario.run
    best = pf.list_suggestions(conn, plan.id, "best")
    ranks = [
        i
        for i, s in enumerate(best)
        if s.lever == "rolls" and s.slot == "Helmet" and "Cold Resistance" in s.title
    ]
    assert ranks and ranks[0] < 3, [(s.lever, s.title) for s in best[:6]]
    helmet = best[ranks[0]]
    assert "+75% to Cold Resistance" in helmet.title  # (50-75)% at its top roll
    assert helmet.cost_kind == "trade" and helmet.cost_div == pytest.approx(0.25)
    # the weakest hit is not a cold hit, so U comes from EHP; the cold gap is closed
    assert helmet.delta["ehp"] > 0 and helmet.value_u >= pv.MIN_VALUE
    assert [(g["key"], g["before"], g["after"]) for g in helmet.gaps] == [("res:ColdResist", 21, 1)]
    cold = next(g for g in pf.gap_view(conn, plan.id) if g.key == "res:ColdResist")
    assert helmet.id in [o.id for o in cold.options]
    costs_known = [o.cost_div for o in cold.options if o.cost_div is not None]
    assert costs_known == sorted(costs_known)  # cheapest first
    # the search for the price asked for the top roll of that line
    bodies = [json.loads(r.content) for r in scenario.sent if r.method == "POST"]
    assert any(
        f["id"] == "explicit.stat_4220027924" and f["value"]["min"] == 75
        for b in bodies
        for g in b["query"].get("stats", [])
        for f in g["filters"]
    )
    assert scenario.run.evals > 0 and scenario.run.searches >= 1


@needs_pob
def test_finds_esh_catalyst(scenario: Any) -> None:
    """T4.3: with a LightningResist <= -200 target, Esh's Catalyst on the Ventor's Gambles."""
    conn, plan = scenario.conn, scenario.plan
    rows = [
        s
        for s in pf.list_suggestions(conn, plan.id, "best", limit=60)
        if s.lever == "catalyst" and "Esh's" in s.title
    ]
    assert {s.slot for s in rows} == {"Ring 1", "Ring 2"}
    for s in rows:
        assert "Ventor's Gamble" in s.title
        assert "target:LightningResist" in s.gap_keys
        assert s.cost_div == pytest.approx(costs_catalyst())
        assert "assumed" in s.cost_note
        assert s.delta["target_progress"] > 0


def costs_catalyst() -> float:
    from poe2gp import planner_costs

    return planner_costs.CATALYST_USES_TO_MAX * 0.5


@needs_pob
def test_patch_warning_jewel_case(scenario: Any) -> None:
    """T4.4: the 18 div jewel step is a patch for the 58 div one in the same socket; the cheap
    helmet roll closes the same cold gap."""
    conn, plan = scenario.conn, scenario.plan
    audits = pf.audit(conn, plan.id)
    first, second = audits
    assert first.gap_keys == ["res:ColdResist"]
    assert first.temporary_until is not None and first.temporary_until["step_position"] == 2
    assert "Temporary until step 2" in first.patch_warning
    assert (
        "18 div" in first.patch_warning.replace("about 18", "18 div") or "18" in first.patch_warning
    )
    assert first.cheaper_alternative
    helmet = next(
        s
        for s in pf.list_suggestions(conn, plan.id, "best", limit=60)
        if s.slot == "Helmet" and s.lever == "rolls" and "Cold Resistance" in s.title
    )
    assert helmet.id in first.alternative_ids
    assert first.value_per_div is not None and first.u is not None and first.u > 0
    assert second.patch_warning == "" and second.temporary_until is None
    # the stored helmet roll is a permanent option (nothing later touches the Helmet)
    assert helmet.temporary_step_id is None


@needs_pob
def test_run_state_matches_snapshot(scenario: Any) -> None:
    conn, plan = scenario.conn, scenario.plan
    run = pf.current_run(conn, plan.id)
    assert run is not None and run.id == scenario.run.id and not run.stale
    assert run.base["gaps"] and run.base["has_damage"] is False
    assert conn.execute("SELECT COUNT(*) FROM planner_suggestions").fetchone()[0] <= pf.MAX_STORED
    # the finder never writes steps or candidates
    assert len(planner.get_steps(conn, plan.id)) == 2
    assert planner.list_candidates(conn, plan.id) == []


@needs_pob
def test_market_sweep_fixture(real_engine: PobEngine, tmp_path: Path) -> None:
    """T4.6: recorded trade fixtures, real PoB: every fetched item is evaluated, the best
    3 per slot are kept, the price budget and the resistance-safety filter are in the query."""
    conn = _seed_db(tmp_path / "market.db")
    xml = _rare_helmet_xml()
    plan = _make_plan(conn, real_engine, xml)
    planner.set_budget(conn, plan.id, _user(conn), 10.0)
    sent: list[httpx.Request] = []
    env = pf.FinderEnv(
        engine=real_engine,
        league_name=LEAGUE,
        trade=_trade_client(sent),
        stat_id=_stat_index().stat_id_for,
        levers=("replace",),
        market_slots=["Helmet"],
        max_seconds=300,
    )
    run = pf.run_sync(conn, plan.id, "manual", env)
    assert run is not None and run.status == "done", run
    searches = [json.loads(r.content) for r in sent if r.method == "POST"]
    assert len(searches) == 1  # a rare is searched by its slot only
    weighted = searches[0]["query"]
    groups = weighted["stats"]
    # PoB's weights as a count group (anonymous searches refuse "weight" groups)
    assert groups[0]["type"] == "count" and groups[0]["value"] == {"min": pm.COUNT_MIN}
    assert 0 < len(groups[0]["filters"]) <= pm.COUNT_STATS
    assert all(set(f) == {"id"} for f in groups[0]["filters"])
    assert not any(g["type"] == "weight" for g in groups)
    assert weighted["status"] == {"option": "securable"}
    # no currency named (that would drop every chaos / exalt listing): exalted-orb equivalent
    # of 10 div at 0.02 div per exalt; the exact divine check runs after the fetch
    assert weighted["filters"]["trade_filters"]["filters"]["price"] == {"max": 500.0}
    assert weighted["filters"]["req_filters"]["filters"]["lvl"] == {"max": 94}
    assert weighted["filters"]["type_filters"]["filters"]["category"]["option"] == "armour.helmet"
    safety = groups[-1]["filters"]  # the helmet gives 55% cold: replacements must too
    assert {"id": "pseudo.pseudo_total_cold_resistance", "value": {"min": 55}} in safety
    assert searches[0]["sort"] == {"price": "asc"}
    # every priced listing went through PoB (2 listings per search in the fixture)
    rows = conn.execute("SELECT * FROM planner_suggestions").fetchall()
    kept = [r for r in rows if r["lever"] == "replace"]
    assert len(kept) <= 4  # 3 best per slot + best overall
    for r in kept:
        assert r["slot"] == "Helmet" and r["cost_kind"] == "trade"
        assert r["cost_div"] == pytest.approx(0.25) and r["trade_url"]
        assert (
            pv.breaks(
                json.loads(json.dumps(run.base and _base_stats(real_engine, xml))),
                json.loads(r["stats_json"]),
            )
            == []
        )
    # a budget below the listing price filters everything out of the evaluation
    planner.set_budget(conn, plan.id, _user(conn), 0.2)
    env2 = pf.FinderEnv(
        engine=real_engine,
        league_name=LEAGUE,
        trade=_trade_client(),
        stat_id=_stat_index().stat_id_for,
        levers=("replace",),
        market_slots=["Helmet"],
        max_seconds=300,
    )
    run2 = pf.run_sync(conn, plan.id, "manual", env2)
    assert run2 is not None and run2.status == "done"
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM planner_suggestions WHERE run_id = ?", (run2.id,)
        ).fetchone()[0]
        == 0
    )


def _base_stats(engine: PobEngine, xml: str = PLAN_XML) -> dict[str, float | None]:
    return engine.evaluate(xml).stats


@needs_pob
def test_real_carry_base(real_engine: PobEngine, tmp_path: Path) -> None:
    """The support's buffs lift the real carry (spec T2.1) and the run records both numbers."""
    conn = _seed_db(tmp_path / "carry.db")
    plan = _make_plan(conn, real_engine, PLAN_XML)
    planner.link_carry(
        conn, real_engine, plan.id, _user(conn), code=xml_to_code(CARRY_REAL), label="Monk"
    )
    env = pf.FinderEnv(engine=real_engine, league_name=LEAGUE, levers=(), max_seconds=300)
    run = pf.run_sync(conn, plan.id, "carry", env)
    assert run is not None and run.status == "done"
    assert run.base["dps_without_buffs"] == pytest.approx(374_069, rel=0.01)
    assert run.base["dps"] == pytest.approx(870_674, rel=0.01)
    assert run.base["buff_gain"] == pytest.approx(1.33, abs=0.05)
    assert run.base["carry_label"] == "Monk" and run.base["has_damage"] is True


_: Callable[..., Any] = _stat_index  # keep the helper referenced for tooling


def test_claim_slot_refuses_a_run_already_claimed() -> None:
    assert pf._claim_slot(9001)
    try:
        assert not pf._claim_slot(9001)  # a finishing worker took it: no second slot
        assert pf.active_workers() == 1
    finally:
        pf._release_slot()
        pf._claimed.discard(9001)


def test_thread_start_failure_gives_the_slot_back(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)

    def boom(self: object) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(pf.threading.Thread, "start", boom)
    run = pf.start_finder(
        conn,
        plan.id,
        "manual",
        env_factory=lambda _c, _p: _env(engine),
        connect=lambda: sqlite3.connect(":memory:", check_same_thread=False),
    )
    assert run is not None and run.status == "failed" and run.error == pf.ERR_FAILED
    assert pf.active_workers() == 0


# --------------------------------------------------------------------------- anonymous trade


def test_count_group_takes_the_top_positive_weights() -> None:
    stats = [
        {
            "type": "weight",
            "filters": [
                {"id": f"explicit.stat_{i}", "value": {"weight": float(i)}} for i in range(1, 13)
            ]
            + [{"id": "explicit.stat_neg", "value": {"weight": -5.0}}],
        },
        {"type": "and", "filters": []},
        {"type": "not", "filters": []},
    ]
    (group,) = pm.count_group(stats)
    ids = [f["id"] for f in group["filters"]]
    assert ids == [f"explicit.stat_{i}" for i in range(12, 12 - pm.COUNT_STATS, -1)]
    assert group == {"type": "count", "filters": group["filters"], "value": {"min": pm.COUNT_MIN}}
    two = [
        {
            "type": "weight",
            "filters": [{"id": "a", "value": {"weight": 1}}, {"id": "b", "value": {"weight": 2}}],
        }
    ]
    assert pm.count_group(two)[0]["value"] == {"min": 2}  # never more than there are stats
    assert pm.count_group(two, 0)[0]["value"] == {"min": 1}
    assert pm.count_group([{"type": "weight", "filters": []}]) == []
    assert (
        pm.count_group([{"type": "weight", "filters": [{"id": "x", "value": {"weight": -1}}]}])
        == []
    )


def _market_env(
    real_engine: PobEngine, trade: TradeClient, slots: tuple[str, ...] = ("Gloves", "Helmet")
) -> pf.FinderEnv:
    return pf.FinderEnv(
        engine=real_engine,
        league_name=LEAGUE,
        trade=trade,
        stat_id=_stat_index().stat_id_for,
        levers=("replace",),
        market_slots=list(slots),
        max_seconds=300,
    )


@needs_pob
def test_worn_unique_is_only_compared_with_itself(real_engine: PobEngine, tmp_path: Path) -> None:
    """Alpha's Howl is worn because it doubles the Presence radius, not for its EHP: the sweep
    searches better copies of it and never a different helmet."""
    conn = _seed_db(tmp_path / "unique.db")
    plan = _make_plan(conn, real_engine, PLAN_XML)
    sent: list[httpx.Request] = []
    env = _market_env(real_engine, _trade_client(sent), slots=("Helmet",))
    run = pf.run_sync(conn, plan.id, "manual", env)
    assert run is not None and run.status == "done", run
    assert run.market_total == run.market_done == 1
    searches = [json.loads(r.content) for r in sent if r.method == "POST"]
    assert [b["query"].get("name") for b in searches] == ["Alpha's Howl"]


@needs_pob
def test_market_lowers_the_count_once_when_nothing_matches(
    real_engine: PobEngine, tmp_path: Path
) -> None:
    conn = _seed_db(tmp_path / "count.db")
    plan = _make_plan(conn, real_engine, PLAN_XML)
    sent: list[httpx.Request] = []

    def empty_first(body: dict[str, Any]) -> httpx.Response | None:
        count = next((g for g in body["query"].get("stats", []) if g["type"] == "count"), None)
        if count is not None and count["value"]["min"] == pm.COUNT_MIN:
            empty = {"id": "EmptyId", "result": [], "total": 0}
            return httpx.Response(200, json=empty, headers=SEARCH_HEADERS)
        return None

    run = pf.run_sync(
        conn,
        plan.id,
        "manual",
        _market_env(real_engine, _trade_client(sent, on_search=empty_first)),
    )
    assert run is not None and run.status == "done", run
    searches = [json.loads(r.content) for r in sent if r.method == "POST"]
    counts = [
        g["value"]["min"]
        for b in searches
        for g in b["query"].get("stats", [])
        if g["type"] == "count"
    ]
    assert counts == [pm.COUNT_MIN, pm.COUNT_MIN - 1]  # one retry, one step lower
    assert searches[-1]["query"]["name"] == "Alpha's Howl"  # the unique search still ran


@needs_pob
def test_refused_slot_search_skips_only_that_slot(real_engine: PobEngine, tmp_path: Path) -> None:
    conn = _seed_db(tmp_path / "refused.db")
    plan = _make_plan(conn, real_engine, PLAN_XML)
    sent: list[httpx.Request] = []
    too_complex = {"error": {"code": 2, "message": "Query is too complex."}}

    def refuse_slot(body: dict[str, Any]) -> httpx.Response | None:
        if "name" not in body["query"]:
            return httpx.Response(400, json=too_complex, headers=SEARCH_HEADERS)
        return None

    run = pf.run_sync(
        conn,
        plan.id,
        "manual",
        _market_env(real_engine, _trade_client(sent, on_search=refuse_slot)),
    )
    assert run is not None and run.status == "done", run
    searches = [json.loads(r.content) for r in sent if r.method == "POST"]
    assert len(searches) == 2 and searches[1]["query"]["name"] == "Alpha's Howl"
    assert pm.NOTE_TRADE_REJECTED in run.budget_note
    assert pm.NOTE_TRADE_DOWN not in run.budget_note


class TreeEngine(FakeEngine):
    """FakeEngine plus a tree: PoB believes in 3 unspent points; a fire node that is overcapped
    and a filler (dropping either changes nothing), "Near" (2 points) and "Far" (4 points); each
    allocated notable adds 1000 EHP."""

    def tree_info(self, xml: str, max_points: int = 6) -> dict:
        return {
            "points_budget": 13,
            "points_used": 10,
            "allocated": [
                {
                    "id": 1,
                    "name": "Fire Node",
                    "type": "Normal",
                    "depends": 1,
                    "stats": ["+10% to Fire Resistance"],
                },
                {
                    "id": 2,
                    "name": "Fire Tattoo of Ngamahu",
                    "type": "Normal",
                    "depends": 1,
                    "free": True,  # quest reward: no point to free
                    "stats": ["+5% to Fire Resistance"],
                },
                {"id": 3, "name": "Filler", "type": "Normal", "depends": 1, "stats": ["z"]},
                {"id": 4, "name": "Trunk", "type": "Normal", "depends": 3, "stats": ["z"]},
            ],
            "candidates": [
                {"id": 100, "name": "Near", "type": "Notable", "path_length": 2, "stats": ["x"]},
                {"id": 200, "name": "Far", "type": "Notable", "path_length": 4, "stats": ["y"]},
            ],
        }

    # PoB's path nodes per candidate (the small passives on the way, then the candidate itself)
    TREE_PATHS = {100: [99, 100], 200: [197, 198, 199, 200]}

    def evaluate(
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
        imported_buffs: str | None = None,
    ) -> EvalResult:
        result = super().evaluate(
            pob_xml, swaps, custom_mods, tree=tree, imported_buffs=imported_buffs
        )
        stats = dict(result.stats)
        stats["FireResist"], stats["FireResistOverCap"] = 75.0, 15.0  # overcapped either way
        stats["TotalEHP"] = float(stats["TotalEHP"] or 0) + 1000 * len(
            (tree or {}).get("alloc", [])
        )
        info = dict(result.info)
        if tree is not None:
            added = [
                i for a in tree.get("alloc", []) for i in self.TREE_PATHS.get(int(a), [int(a)])
            ]
            removed = [int(i) for i in tree.get("dealloc", [])]
            info["tree_delta"] = {
                "added": added,
                "removed": removed,
                "points_delta": len(added) - len(removed),
            }
        return dataclasses.replace(result, stats=stats, info=info)


def test_every_passive_to_take_comes_with_the_ones_to_remove(conn: sqlite3.Connection) -> None:
    engine = TreeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("tree",)))
    assert run is not None and run.status == "done", run
    rows = [r for r in _all_rows(conn) if r["lever"] == "tree"]
    titles = {r["title"] for r in rows}
    # "Near" takes 2 points, so two end passives go; quest rewards and trunk nodes never do
    assert titles == {"Take Near (2 points), drop Fire Node, Filler"}
    # PoB's 3 "unspent" points are not trusted: nothing is offered without a removal, and "Far"
    # (4 points) has too few passives to give back
    for row in rows:
        delta = json.loads(row["variant_json"])["tree_delta"]
        assert len(delta["removed"]) >= len(delta["added"]) > 0


def test_a_removal_on_the_way_is_replaced_by_another(conn: sqlite3.Connection) -> None:
    """PoB keeps a dropped passive that the path to the notable needs: another one goes."""

    class OnTheWay(TreeEngine):
        def tree_info(self, xml: str, max_points: int = 6) -> dict:
            info = super().tree_info(xml, max_points)
            info["allocated"].append(
                {"id": 5, "name": "Spare", "type": "Normal", "depends": 1, "stats": ["z"]}
            )
            return info

        def evaluate(self, *args: Any, tree: dict | None = None, **kw: Any) -> EvalResult:
            if tree and tree.get("alloc") and 1 in tree.get("dealloc", []):
                tree = {**tree, "dealloc": [n for n in tree["dealloc"] if n != 1]}
            return super().evaluate(*args, tree=tree, **kw)

    engine = OnTheWay()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("tree",)))
    assert run is not None and run.status == "done", run
    titles = {r["title"] for r in _all_rows(conn) if r["lever"] == "tree"}
    assert titles == {"Take Near (2 points), drop Filler, Spare"}


def test_tree_suggestion_stores_the_engine_path_delta(conn: sqlite3.Connection) -> None:
    """V-5: the stored variant_json carries PoB's actual path nodes (tree_delta), not just
    the target the lever asked for."""
    engine = TreeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("tree",)))
    assert run is not None and run.status == "done", run
    rows = [r for r in _all_rows(conn) if r["lever"] == "tree"]
    near = next(r for r in rows if r["title"].startswith("Take Near"))
    delta = json.loads(near["variant_json"])["tree_delta"]
    # the path PoB takes, including the small passive on the way
    assert delta == {"added": [99, 100], "removed": [1, 3]}
    assert near["cost_kind"] == "respec" and near["cost_note"] == "respec, 4 points"
    # non-tree suggestions carry no tree_delta
    plan2 = _make_plan(conn, FakeEngine(), FAKE_XML, title="NoTree")
    run2 = pf.run_sync(conn, plan2.id, "cli", _env(FakeEngine()))
    assert run2 is not None and run2.status == "done"
    assert any(r["lever"] == "rolls" for r in _all_rows(conn))
    assert all(
        "tree_delta" not in json.loads(r["variant_json"])
        for r in _all_rows(conn)
        if r["lever"] != "tree"
    )


# --- conditions (spec planner-visuals V-9 / V-10) ---------------------------------------------

COMPANION_LINE = "(20-40)% increased Armour while your Companion is in your Presence"
LEECH_LINE = "(10-20)% increased Damage while Leeching"
COND_HELMET = f"""Rarity: RARE
Test Helm
Plumed Cap
Item Level: 80
Implicits: 0
{{range:1.0}}+(10-30)% to Cold Resistance
{{range:0.5}}+(-20-20)% to Fire Resistance
{{range:0.5}}{COMPANION_LINE}
{{range:0.5}}{LEECH_LINE}
"""
WOLF_HELMET = COND_HELMET + "Grants Skill: Level 15 Werewolf Pack\n"


def _cond_row(slot: str, line: str, var: str, config_var: str | None) -> dict[str, Any]:
    cond: dict[str, Any] = {"type": "Condition", "var": var}
    if config_var:
        cond["config_var"] = config_var
    row: dict[str, Any] = {
        "slot": slot,
        "line": line,
        "kind": "explicitModLines",
        "range": 0.5,
        "conditions": [cond],
    }
    if config_var:
        row["config_var"] = config_var
    return row


class ConditionEngine(FakeEngine):
    """FakeEngine plus the PoB config API. The companion option is default ON: with it on every
    build gets +1000 EHP (so forcing it off changes the base) and an item with the companion line
    another +5000. Leeching is a default-off option the engine ignores (no effect on numbers)."""

    def __init__(self) -> None:
        super().__init__()
        self.overrides_seen: list[dict[str, bool] | None] = []

    def config_options(self) -> list[dict]:
        return [
            {
                "var": "companionInPresence",
                "type": "check",
                "label": "Is a Companion in your Presence?",
                "default": True,
                "conditions": ["CompanionInPresence"],
            },
            {
                "var": "conditionLeeching",
                "type": "check",
                "label": "Are you Leeching?",
                "default": False,
                "conditions": ["Leeching"],
            },
        ]

    def default_on_config(self, xml: str) -> list[dict]:
        return [
            {
                "var": "companionInPresence",
                "label": "Is a Companion in your Presence?",
                "explicit": False,
                "value": True,
            }
        ]

    def conditional_lines(self, xml: str, swaps: Sequence[Swap] = (), slots: Any = None) -> dict:
        return {}  # the worn helmet has no conditional line

    def condition_sources(self, xml: str) -> dict[str, list[dict]]:
        return {
            "companionInPresence": [
                {"skill": "Werewolf Pack", "item": "Alpha's Howl, Plumed Cap", "slot": "Helmet"}
            ]
        }

    def evaluate(
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
        imported_buffs: str | None = None,
        config_overrides: dict[str, bool] | None = None,
    ) -> EvalResult:
        result = super().evaluate(
            pob_xml, swaps, custom_mods, tree=tree, imported_buffs=imported_buffs
        )
        if imported_buffs is not None or pob_xml == CARRY_XML:
            return result
        self.overrides_seen.append(dict(config_overrides) if config_overrides else None)
        companion = (config_overrides or {}).get("companionInPresence", True)
        stats = dict(result.stats)
        bonus = 0.0
        if companion:
            bonus = 1000.0
            if swaps and "Companion is in your Presence" in swaps[0].item_text:
                bonus += 5000.0
        stats["TotalEHP"] = float(stats["TotalEHP"] or 0) + bonus
        rows: list[dict[str, Any]] = []
        if swaps and "Companion is in your Presence" in swaps[0].item_text:
            slot = swaps[0].slot
            rows.append(
                _cond_row(slot, COMPANION_LINE, "CompanionInPresence", "companionInPresence")
            )
            rows.append(_cond_row(slot, LEECH_LINE, "Leeching", "conditionLeeching"))
            rows.append(_cond_row(slot, "Enemies in your Presence do x", "EnemyInPresence", None))
        return dataclasses.replace(result, stats=stats, conditions=rows)

    def export_buffs(
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
        config_overrides: dict[str, bool] | None = None,
    ) -> str:  # noqa: E501
        return super().export_buffs(pob_xml, swaps, custom_mods, tree=tree)


def _cond_lever(variants: list[tuple[str, str]]) -> Callable[[pf.Runner], None]:
    """A lever that scores the given (title, helmet text) variants as swaps of the Helmet."""
    from poe2gp import planner_costs
    from poe2gp.planner_options import Variant

    def lever(runner: pf.Runner) -> None:
        runner.lever = "rolls"
        for title, text in variants:
            variant = Variant(
                "rolls", "Helmet", title, f"Helmet|{title}", swaps=[Swap("Helmet", text)]
            )
            option = runner.score(variant, planner_costs.free())
            if option is not None:
                runner.collect(option)

    return lever


def _cond_run(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    variants: list[tuple[str, str]],
    *,
    confirm: bool = False,
) -> tuple[ConditionEngine, planner.Plan, pf.FinderRun]:
    engine = ConditionEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    if confirm:
        plan = planner.set_confirmed_conditions(
            conn, plan.id, _user(conn), ["companionInPresence", "bogus_unknown"]
        )
    monkeypatch.setitem(pf._LEVER_FUNCS, "rolls", _cond_lever(variants))
    run = pf.run_sync(conn, plan.id, "cli", _env(engine))
    assert run is not None and run.status == "done", run
    return engine, plan, run


def _variant_json(conn: sqlite3.Connection, title: str) -> tuple[dict[str, Any], float]:
    row = conn.execute(
        "SELECT variant_json, value_u FROM planner_suggestions WHERE title = ?", (title,)
    ).fetchone()
    assert row is not None, title
    return json.loads(row["variant_json"]), float(row["value_u"])


def test_conditional_variant_is_ranked_by_its_condition_off_value(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """V-9: the value is the conservative one; `needs` carries both values and the source."""
    engine, _plan, _run = _cond_run(conn, monkeypatch, [("cond", COND_HELMET)])
    data, value_u = _variant_json(conn, "cond")
    assert [n["config_var"] for n in data["needs"]] == [
        "companionInPresence"
    ]  # Leeching: no effect
    need = data["needs"][0]
    assert need["text"] == "a Companion in your Presence"
    assert need["source"] == "Werewolf Pack (from Alpha's Howl)"
    assert need["confirmed"] is False
    assert need["value_off"] == pytest.approx(value_u)  # what the suggestion is ranked by
    assert need["value_on"] > need["value_off"] + 0.01
    # every evaluation of the run had the companion option forced off, except the "on" ones
    assert [o for o in engine.overrides_seen if o][0] == {"companionInPresence": False}  # base
    assert {"companionInPresence": True} in engine.overrides_seen  # the on value


def test_confirmed_condition_uses_the_on_value(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _e, _p, _r = _cond_run(conn, monkeypatch, [("cond", COND_HELMET)])
    _data, off_value = _variant_json(conn, "cond")
    conn.execute("DELETE FROM planner_finder_runs")
    engine, plan, _run = _cond_run(conn, monkeypatch, [("cond", COND_HELMET)], confirm=True)
    assert plan.confirmed_conditions == ["bogus_unknown", "companionInPresence"]
    data, value_u = _variant_json(conn, "cond")
    need = data["needs"][0]
    assert need["confirmed"] is True
    assert need["value_on"] == pytest.approx(value_u)  # ranked by the on value
    assert need["value_off"] < need["value_on"]
    assert value_u > off_value + 0.01
    # the unknown name never reaches the engine; the confirmed option is on in the base
    assert [o for o in engine.overrides_seen if o][0] == {"companionInPresence": True}


def test_base_run_records_the_forced_off_options(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """V-10: the base is measured with the default-ON option off and the run says so."""
    _engine, plan, run = _cond_run(conn, monkeypatch, [("cond", COND_HELMET)])
    assumed = run.base["forced_off"]
    assert [a["config_var"] for a in assumed] == ["companionInPresence"]
    assert assumed[0]["text"] == "a Companion in your Presence"
    assert assumed[0]["source"] == "Werewolf Pack (from Alpha's Howl)"
    assert assumed[0]["ehp_gain"] == pytest.approx(1000 / 22_000, rel=0.01)
    assert run.base["confirmed_on"] == []
    # the base numbers are the forced-off ones (no +1000 companion bonus)
    assert run.base["ehp"] == pytest.approx(10_000 + 200 * 60)
    conn.execute("DELETE FROM planner_finder_runs")
    _e, _p, confirmed = _cond_run(conn, monkeypatch, [("cond", COND_HELMET)], confirm=True)
    assert confirmed.base["forced_off"] == []
    assert [c["config_var"] for c in confirmed.base["confirmed_on"]] == ["companionInPresence"]
    assert confirmed.base["ehp"] == pytest.approx(10_000 + 200 * 60 + 1000)


def test_variant_that_removes_the_granting_item_says_what_is_lost(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _engine, _plan, _run = _cond_run(
        conn, monkeypatch, [("replace", COND_HELMET), ("keeps", WOLF_HELMET)]
    )
    replaced, _ = _variant_json(conn, "replace")
    assert replaced["loses"] == ["Werewolf Pack (Companion)"]
    kept, _ = _variant_json(conn, "keeps")
    assert "loses" not in kept  # the new helmet still grants the skill


def test_unconditional_variant_costs_no_extra_evaluation(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = HELMET.replace("{range:0.5}+(10-30)", "{range:1.0}+(10-30)") + (
        "Grants Skill: Level 15 Werewolf Pack\n"
    )
    engine, _plan, _run = _cond_run(conn, monkeypatch, [("plain", plain)])
    data, _ = _variant_json(conn, "plain")
    assert "needs" not in data and "loses" not in data
    assert {"companionInPresence": True} not in engine.overrides_seen  # no on/off re-scoring


def test_run_without_the_condition_api_uses_pob_defaults(conn: sqlite3.Connection) -> None:
    """An engine without the config API (older fakes) evaluates without overrides."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine))
    assert run is not None and run.status == "done"
    assert run.base["forced_off"] == [] and run.base["confirmed_on"] == []


def test_confirmed_conditions_setter(conn: sqlite3.Connection) -> None:
    plan = _make_plan(conn, FakeEngine(), FAKE_XML)
    alice, bob = _user(conn), _user(conn, "bob")
    assert plan.confirmed_conditions == []
    done = planner.set_confirmed_conditions(
        conn, plan.id, alice, ["companionInPresence", "companionInPresence", "conditionLeeching"]
    )
    assert done.confirmed_conditions == ["companionInPresence", "conditionLeeching"]
    assert planner.set_confirmed_conditions(conn, plan.id, alice, []).confirmed_conditions == []
    for bad in (["no spaces"], [5], "companionInPresence", ["a" * 41]):
        with pytest.raises(ValueError):
            planner.set_confirmed_conditions(conn, plan.id, alice, bad)  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        planner.set_confirmed_conditions(conn, plan.id, bob, ["companionInPresence"])
    admin = User(id=bob.id, username="bob", is_admin=True)
    assert planner.set_confirmed_conditions(conn, plan.id, admin, ["x"]).confirmed_conditions == [
        "x"
    ]
    with pytest.raises(KeyError):
        planner.set_confirmed_conditions(conn, 999, alice, [])


LEECH_XML = (
    "<PathOfBuilding2><Character Name='Fake'/><Config activeConfigSet='1'>"
    "<ConfigSet id='1' title='Default'><Input name='conditionLeeching' boolean='true'/>"
    "</ConfigSet></Config></PathOfBuilding2>"
)


class LeechEngine(ConditionEngine):
    """The player ticked "Are you Leeching?" in PoB (an explicit input of the export): an item
    with the leech line gains +3000 EHP while the option is on."""

    def evaluate(self, pob_xml: str, swaps: Sequence[Swap] = (), *args: Any, **kw: Any) -> Any:
        overrides = kw.get("config_overrides") or {}
        result = super().evaluate(pob_xml, swaps, *args, **kw)
        leech = overrides.get("conditionLeeching", "conditionLeeching' boolean='true'" in pob_xml)
        if leech and swaps and "while Leeching" in swaps[0].item_text:
            stats = dict(result.stats)
            stats["TotalEHP"] = float(stats["TotalEHP"] or 0) + 3000.0
            return dataclasses.replace(result, stats=stats)
        return result


def test_option_the_player_set_in_pob_counts_as_confirmed(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit default-OFF option is ON in every evaluation: ranked by its on value, still
    listed with both values and marked as set in the player's PoB."""
    engine = LeechEngine()
    plan = _make_plan(conn, engine, LEECH_XML)
    monkeypatch.setitem(pf._LEVER_FUNCS, "rolls", _cond_lever([("cond", COND_HELMET)]))
    run = pf.run_sync(conn, plan.id, "cli", _env(engine))
    assert run is not None and run.status == "done", run
    data, value_u = _variant_json(conn, "cond")
    by_var = {n["config_var"]: n for n in data["needs"]}
    leech = by_var["conditionLeeching"]
    assert leech["origin"] == "pob" and leech["confirmed"] is True
    assert "set in your PoB" in leech["source"]
    assert leech["value_on"] > leech["value_off"] + 0.005  # the flip to off was measured
    # the companion option is still only assumed (forced off): ranked by the off value
    comp = by_var["companionInPresence"]
    assert comp["origin"] == "" and comp["confirmed"] is False
    assert comp["value_off"] == pytest.approx(leech["value_on"])
    assert comp["value_off"] == pytest.approx(value_u)
    assert run.base["confirmed_on"] == []  # only the plan owner's options are listed there


def test_flipped_rescoring_does_not_duplicate_dropped_keys(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A variant that breaks a hard rule only under the flipped option is not reported as
    dropped (it was kept under the run's config)."""

    class BreakingEngine(ConditionEngine):
        def evaluate(self, pob_xml: str, swaps: Sequence[Swap] = (), *a: Any, **kw: Any) -> Any:
            result = super().evaluate(pob_xml, swaps, *a, **kw)
            on = (kw.get("config_overrides") or {}).get("companionInPresence", True)
            if on and swaps and "Companion is in your Presence" in swaps[0].item_text:
                return dataclasses.replace(result, stats={**result.stats, "FireResist": 60.0})
            return result

    engine = BreakingEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    seen: list[pf.Runner] = []
    lever = _cond_lever([("cond", COND_HELMET)])

    def capture(runner: pf.Runner) -> None:
        seen.append(runner)
        lever(runner)

    monkeypatch.setitem(pf._LEVER_FUNCS, "rolls", capture)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine))
    assert run is not None and run.status == "done", run
    data, _ = _variant_json(conn, "cond")
    need = next(n for n in data["needs"] if n["config_var"] == "companionInPresence")
    assert need["value_on"] is None  # the on-scoring broke the cap rule
    assert seen[0].dropped == []


def test_config_plan_states_and_trade_weight_xml() -> None:
    """The state covers every check option (an explicit default-OFF one is on); the trade weights
    get the run's config written into the XML."""
    from poe2gp import planner_conditions as pc
    from poe2gp.pob_engine import xmlswap

    plan = pc.build_config(ConditionEngine(), LEECH_XML, ["conditionLeeching"])
    assert plan.state("conditionLeeching") and plan.origin("conditionLeeching") == "plan"
    assert not plan.state("companionInPresence")  # forced off
    plan = pc.build_config(ConditionEngine(), LEECH_XML, [])
    assert plan.state("conditionLeeching") and plan.origin("conditionLeeching") == "pob"
    assert plan.overrides == {"companionInPresence": False}
    assert pc.need_source("", "pob") == "set in your PoB"
    assert pc.need_source("Pack (from Howl)", "pob") == "Pack (from Howl); set in your PoB"
    assert pc.need_source("x", "plan") == "x"
    xml = pc.with_config(FAKE_XML, plan.overrides)
    assert xmlswap.config_inputs(xml) == {"companionInPresence": False}
    assert pc.with_config(FAKE_XML, {}) == FAKE_XML


# --------------------------------------------------------------- near misses (spec 2026-12-25 §4.3)

_FIRE_LINE = "{range:0.5}+(-20-20)% to Fire Resistance"
FIRE_MIN = HELMET.replace(_FIRE_LINE, "{range:0}+(-20-20)% to Fire Resistance")
PRESENCE_MIN = HELMET + "\nPresence shrinks\n"


class NearEngine(FakeEngine):
    """FakeEngine that records every engine call and shrinks the Presence radius (100 -> 50)
    on a swap whose item text says "shrink"; the base build (no swap) keeps 100."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    def evaluate(  # type: ignore[override]
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
        imported_buffs: str | None = None,
    ) -> EvalResult:
        self.calls.append("evaluate")
        result = super().evaluate(
            pob_xml, swaps, custom_mods, tree=tree, imported_buffs=imported_buffs
        )
        text = swaps[0].item_text if swaps else ""
        stats = {**result.stats, "PresenceRadius": 50.0 if "shrink" in text else 100.0}
        return dataclasses.replace(result, stats=stats)

    def export_buffs(  # type: ignore[override]
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
    ) -> str:
        self.calls.append("export")
        return super().export_buffs(pob_xml, swaps, custom_mods, tree=tree)


def _spy_rolls(monkeypatch: pytest.MonkeyPatch, seen: list[pf.Runner]) -> None:
    """Replace the rolls lever with one that only captures the runner: the tests score
    hand-picked variants themselves instead of going through the lever's own candidates."""

    def spy(runner: pf.Runner) -> None:
        runner.lever = "rolls"
        seen.append(runner)

    monkeypatch.setitem(pf._LEVER_FUNCS, "rolls", spy)


def _run_with_spy(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    engine: NearEngine,
    xml: str = FAKE_XML,
    *,
    carry: bool = False,
) -> pf.Runner:
    plan = _make_plan(conn, engine, xml)
    if carry:
        code = xml_to_code(CARRY_XML)
        planner.link_carry(conn, engine, plan.id, _user(conn), code=code, label="M")
    seen: list[pf.Runner] = []
    _spy_rolls(monkeypatch, seen)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("rolls",)))
    assert run is not None and run.status == "done", run
    assert seen
    return seen[0]


def test_near_miss_keeps_fixable_drops(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A variant dropped for a fixable reason is a near miss: in ``near`` with its reasons,
    its option carries the evaluated stats and a U, ``score`` still returns None, and the
    engine is called exactly as often as for a drop that is not fixable (with a linked carry:
    neither its buffs nor its damage are calculated)."""
    engine = NearEngine()
    runner = _run_with_spy(conn, monkeypatch, engine, carry=True)
    assert runner.ctx.carry_xml is not None

    cap = pf.Variant(
        "rolls", "Helmet", "Fire roll to min", "rolls:cap", swaps=[pf.Swap("Helmet", FIRE_MIN)]
    )
    before = len(engine.calls)
    assert runner.score(cap, pf.costs.free()) is None  # a dropped variant scores nothing
    assert len(engine.calls) - before == 1  # the variant evaluation only: no carry re-scoring
    near = runner.near["rolls:cap"]
    assert near.reasons == ["Fire resistance cap no longer met"]
    assert near.option.stats["FireResist"] == 60.0  # the stats of that evaluation
    assert isinstance(near.option.value_u, float)
    assert ("rolls:cap", ["Fire resistance cap no longer met"]) in runner.dropped

    # the same drop as a "You decide" idea is no near miss: those feed the ranked combinations
    decide = pf.Variant(
        "goal",
        "Helmet",
        "A charm",
        "goal:decide",
        swaps=[pf.Swap("Helmet", FIRE_MIN)],
        meta={"decide": "only works while active"},
    )
    assert runner.score(decide, pf.costs.free()) is None
    assert "goal:decide" not in runner.near

    pres = pf.Variant(
        "rolls", "Helmet", "Presence shrinks", "rolls:pres", swaps=[pf.Swap("Helmet", PRESENCE_MIN)]
    )
    before = len(engine.calls)
    assert runner.score(pres, pf.costs.free()) is None
    assert len(engine.calls) - before == 1  # a not-fixable drop costs exactly the same
    assert ("rolls:pres", ["Presence radius shrinks from 100 to 50"]) in runner.dropped
    assert "rolls:pres" not in runner.near  # Presence is never a near miss


class DamageEngine(NearEngine):
    """NearEngine with an own damage of 1000, none when the swapped text says "nodamage"."""

    def evaluate(self, pob_xml, swaps=(), custom_mods=(), **kw):  # type: ignore[no-untyped-def,override]
        result = super().evaluate(pob_xml, swaps, custom_mods, **kw)
        dead = any("nodamage" in s.item_text for s in swaps)
        stats = {**result.stats, "DamageDPS": 0.0 if dead else 1000.0}
        return dataclasses.replace(result, stats=stats)


def test_a_drop_that_also_loses_the_damage_is_no_near_miss(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a linked carry the build's own damage is the damage: a fixable break (here the
    fire cap) that also takes all damage away is never repaired by another change."""
    runner = _run_with_spy(conn, monkeypatch, DamageEngine())
    assert runner.ctx.carry_xml is None and runner.ctx.base.dps == 1000.0
    kept = pf.Variant(
        "rolls", "Helmet", "Fire min", "rolls:cap", swaps=[pf.Swap("Helmet", FIRE_MIN)]
    )
    lost = pf.Variant(
        "rolls",
        "Helmet",
        "Fire min, no damage",
        "rolls:lost",
        swaps=[pf.Swap("Helmet", FIRE_MIN + "\nnodamage\n")],
    )
    assert runner.score(kept, pf.costs.free()) is None
    assert runner.score(lost, pf.costs.free()) is None
    assert "rolls:cap" in runner.near and "rolls:lost" not in runner.near
    assert any(key == "rolls:lost" for key, _ in runner.dropped)  # still recorded as dropped


def _near_opt(slot: str, key: str, u: float) -> pf.Option:
    """A hand-made near-miss option: only its slot, key and U matter to ``_keep_near``."""
    variant = pf.Variant("rolls", slot, key, key)
    breakdown = pv.Breakdown(u=u, d_ehp=0.0, d_hit=0.0, d_dps=None, target_progress=0.0)
    return pf.Option(variant, {"TotalEHP": 1.0}, breakdown, pf.costs.free())


def test_near_caps_per_slot_and_keeps_the_better_key(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At most NEAR_PER_SLOT near misses per slot survive (the highest-U ones); another slot
    is not affected; the same key keeps the better one."""
    engine = NearEngine()
    runner = _run_with_spy(conn, monkeypatch, engine)
    for i in range(pf.NEAR_PER_SLOT + 2):
        runner._keep_near(
            _near_opt("Helmet", f"h{i}", float(i)), ["Fire resistance cap no longer met"]
        )
    helmet = {k for k, n in runner.near.items() if n.option.variant.slot == "Helmet"}
    assert helmet == {"h2", "h3", "h4", "h5", "h6"}  # the highest U survive, the rest go

    runner._keep_near(_near_opt("Gloves", "g0", -1.0), ["Spirit no longer covers the reservations"])
    assert "g0" in runner.near  # another slot is not affected by the cap

    runner._keep_near(_near_opt("Boots", "b0", 1.0), ["r"])
    runner._keep_near(_near_opt("Boots", "b0", 99.0), ["r"])
    assert runner.near["b0"].option.value_u == 99.0  # the same key keeps the better one
    runner._keep_near(_near_opt("Boots", "b0", 2.0), ["r"])
    assert runner.near["b0"].option.value_u == 99.0  # ... and a worse one does not replace it


def test_record_drops_false_records_nothing(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-scoring under a flipped config (``record_drops=False``) lists the variant in
    neither ``dropped`` nor ``near``; the default records both."""
    engine = NearEngine()
    runner = _run_with_spy(conn, monkeypatch, engine)
    cap = pf.Variant(
        "rolls", "Helmet", "Fire roll to min", "rolls:cap", swaps=[pf.Swap("Helmet", FIRE_MIN)]
    )
    cfg = runner.ctx.config.overrides
    assert runner._score_with(cap, pf.costs.free(), cfg, record_drops=False) is None
    assert runner.dropped == [] and runner.near == {}
    assert runner._score_with(cap, pf.costs.free(), cfg) is None  # the default records
    assert runner.dropped == [("rolls:cap", ["Fire resistance cap no longer met"])]
    assert "rolls:cap" in runner.near


# --------------------------------------------------------------------------- variant edits


class EditEngine(FakeEngine):
    """FakeEngine that records the build XML of every evaluate/export call."""

    def __init__(self) -> None:
        super().__init__()
        self.seen_xml: list[str] = []

    def evaluate(  # type: ignore[override]
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
        imported_buffs: str | None = None,
    ) -> EvalResult:
        self.seen_xml.append(pob_xml)
        return super().evaluate(
            pob_xml, swaps, custom_mods, tree=tree, imported_buffs=imported_buffs
        )

    def export_buffs(  # type: ignore[override]
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
    ) -> str:
        self.seen_xml.append(pob_xml)
        return super().export_buffs(pob_xml, swaps, custom_mods, tree=tree)


def test_variant_edits_reach_evaluate_and_export(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_evaluate`` and (with a linked carry) ``export_buffs`` measure the variant on the
    run's XML with the variant's edits applied -- here an attribute move, checked against
    ``xmledit.attribute_nodes``."""
    from poe2gp.pob_engine.xmledit import BuildEdits, attribute_nodes

    engine = EditEngine()
    plan = _make_plan(conn, engine, PLAN_XML)
    planner.link_carry(conn, engine, plan.id, _user(conn), code=xml_to_code(CARRY_XML), label="M")
    seen: list[pf.Runner] = []
    _spy_rolls(monkeypatch, seen)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("rolls",)))
    assert run is not None and run.status == "done", run
    runner = seen[0]
    assert runner.ctx.carry_xml is not None  # the carry is linked: export_buffs is used

    nodes = attribute_nodes(PLAN_XML)
    assert nodes, "the fixture build has no attribute nodes"
    node = next(iter(nodes))
    target = "dex" if nodes[node] != "dex" else "str"
    edits = BuildEdits(attributes={node: target})
    variant = pf.Variant("rolls", "Helmet", "move a node", "rolls:attr", edits=edits)
    edited = pf.apply_edits(PLAN_XML, edits)
    assert attribute_nodes(edited)[node] == target  # the edit really applied

    engine.seen_xml.clear()
    assert runner._evaluate(variant) is not None
    assert engine.seen_xml[-1] == edited  # the evaluation got the edited XML

    engine.seen_xml.clear()
    runner._dps(
        variant,
        dict(runner.ctx.base_stats),
        runner.ctx.config.overrides,
        runner.ctx.base,
        runner.ctx.base_buffs,
    )
    assert engine.seen_xml == [edited]  # export_buffs got the edited XML


def test_an_edit_that_does_not_apply_rejects_the_variant(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit the engine cannot apply rejects the variant (``score`` -> None) without
    counting as an engine error: the build is fine, the variant is not."""
    from poe2gp.pob_engine.xmledit import BuildEdits

    engine = EditEngine()
    runner = _run_with_spy(conn, monkeypatch, engine)
    bad = pf.Variant(
        "rolls", "Helmet", "bad node", "rolls:bad", edits=BuildEdits(attributes={999999: "str"})
    )
    assert runner._evaluate(bad) is None
    assert runner.engine_errors == 0
    assert runner.score(bad, pf.costs.free()) is None
    assert runner.engine_errors == 0 and runner.dropped == []


# --------------------------------------------------------------------------- budget reserves


def _spending_lever(
    seen: dict[str, float],
    *,
    reserves: dict[str, tuple[int, float]] | None = None,
    clock: list[float] | None = None,
    trade: TradeClient | None = None,
    key: str,
) -> Callable[[pf.Runner], None]:
    """A lever that spends one evaluation at a time until ``BudgetReached``, advancing the
    fake ``clock`` when given. Records where it stopped in ``seen[key]`` (the clock value or
    the run's evaluations); with ``reserves`` also the reserves and the evaluations at its
    start; with ``trade`` the ``max_wait_s`` of its first call. WHY a factory: the rolls and
    combo levers of a test differ only in the key they report under."""

    def lever(runner: pf.Runner) -> None:
        runner.lever = key
        if reserves is not None:
            reserves[key] = (runner.reserve_evals, runner.reserve_s)
            seen[key + "_at_start"] = float(runner.evals)
        first = trade is not None
        try:
            while True:
                if clock is not None:
                    clock[0] += 10.0
                if first and trade is not None:
                    runner.trade_client()
                    seen["trade_wait"] = float(trade.max_wait_s)
                    first = False
                runner.spend(1)
        except pf.BudgetReached:
            seen[key] = clock[0] if clock is not None else float(runner.evals)
            raise

    return lever


def test_reserve_evals_split_between_rolls_and_combo(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With "combo" configured, the early levers stop at ``max_evals - RESERVE_EVALS`` and
    "combo" then runs with the whole rest; the budget note appears once."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    seen: dict[str, float] = {}
    reserves: dict[str, tuple[int, float]] = {}
    monkeypatch.setitem(
        pf._LEVER_FUNCS, "rolls", _spending_lever(seen, reserves=reserves, key="rolls")
    )
    monkeypatch.setitem(
        pf._LEVER_FUNCS, "combo", _spending_lever(seen, reserves=reserves, key="combo")
    )
    run = pf.run_sync(
        conn,
        plan.id,
        "cli",
        _env(engine, levers=("rolls", "combo"), max_evals=1000, max_seconds=10_000),
    )
    assert run is not None and run.status == "done", run
    assert seen["rolls"] == 1000 - pf.RESERVE_EVALS  # the reserve is held back
    assert reserves["combo"] == (0, 0.0)  # combo runs without a reserve ...
    assert seen["combo_at_start"] == 1000 - pf.RESERVE_EVALS  # ... at the rest of the budget
    assert seen["combo"] == 1000  # ... and can spend up to the full budget
    assert run.budget_note.count(pf.NOTE_BUDGET) == 1


def test_rolls_without_combo_get_the_whole_budget(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No "combo" configured: no reserve, the single lever spends the whole budget."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    seen: dict[str, float] = {}
    monkeypatch.setitem(pf._LEVER_FUNCS, "rolls", _spending_lever(seen, key="rolls"))
    run = pf.run_sync(
        conn, plan.id, "cli", _env(engine, levers=("rolls",), max_evals=1000, max_seconds=10_000)
    )
    assert run is not None and run.status == "done", run
    assert seen["rolls"] == 1000
    assert run.budget_note == pf.NOTE_BUDGET


def test_a_tiny_budget_runs_without_reserve(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``max_evals <= 2 * RESERVE_EVALS``: the reserve would eat the whole budget, so the
    run keeps none and both levers spend to the cap."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    seen: dict[str, float] = {}
    reserves: dict[str, tuple[int, float]] = {}
    monkeypatch.setitem(
        pf._LEVER_FUNCS, "rolls", _spending_lever(seen, reserves=reserves, key="rolls")
    )
    monkeypatch.setitem(
        pf._LEVER_FUNCS, "combo", _spending_lever(seen, reserves=reserves, key="combo")
    )
    run = pf.run_sync(
        conn,
        plan.id,
        "cli",
        _env(engine, levers=("rolls", "combo"), max_evals=100, max_seconds=10_000),
    )
    assert run is not None and run.status == "done", run
    assert seen["rolls"] == 100  # no reserve: the full (tiny) budget
    assert reserves["combo"] == (0, 0.0)
    assert seen["combo"] == 100


def test_reserve_time_and_trade_wait(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same split for time on a fake clock: the early lever stops at ``max_seconds -
    RESERVE_S``, combo runs to ``max_seconds``, and ``trade_client().max_wait_s`` respects
    the reserve while the early lever runs."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    clock = [0.0]
    seen: dict[str, float] = {}
    reserves: dict[str, tuple[int, float]] = {}
    trade = _trade_client()
    monkeypatch.setitem(
        pf._LEVER_FUNCS,
        "rolls",
        _spending_lever(seen, reserves=reserves, clock=clock, trade=trade, key="rolls"),
    )
    monkeypatch.setitem(
        pf._LEVER_FUNCS, "combo", _spending_lever(seen, reserves=reserves, clock=clock, key="combo")
    )
    run = pf.run_sync(
        conn,
        plan.id,
        "cli",
        _env(
            engine,
            levers=("rolls", "combo"),
            trade=trade,
            max_evals=100_000,
            max_seconds=1000.0,
            clock=lambda: clock[0],
        ),
    )
    assert run is not None and run.status == "done", run
    assert seen["rolls"] == 1000.0 - pf.RESERVE_S + 10.0  # the first tick past the reserve
    assert seen["trade_wait"] == pytest.approx(1000.0 - pf.RESERVE_S - 10.0)
    assert reserves["combo"] == (0, 0.0)
    assert seen["combo"] == 1000.0 + 10.0  # combo runs to the full max_seconds
    assert run.budget_note.count(pf.NOTE_BUDGET) == 1


# --------------------------------------------------------------------------- "You decide"


def _decide_opt(key: str, reason: str, u: float, gap: str = "") -> pf.Option:
    """A hand-made option; ``reason`` is its "You decide" text ("" makes it a ranked one)."""
    meta: dict[str, Any] = {"decide": reason} if reason else {}
    variant = pf.Variant("rolls", "Charm", key, key, meta=meta)
    breakdown = pv.Breakdown(u=u, d_ehp=0.0, d_hit=0.0, d_dps=None, target_progress=0.0)
    closed = {"label": "a gap", "closed": True, "fraction": 1.0, "after": 0.0}
    gaps = [{"key": gap, **closed}] if gap else []
    return pf.Option(variant, {"TotalEHP": 1.0}, breakdown, pf.costs.free(), gaps)


def _decide_lever(options: list[pf.Option], ranked: pf.Option) -> Callable[[pf.Runner], None]:
    """A lever that puts ``options`` into the runner's "You decide" list and collects the
    one ranked option the normal way."""

    def lever(runner: pf.Runner) -> None:
        runner.lever = "rolls"
        for opt in options:
            runner.decide.append(opt)
        runner.collect(ranked)

    return lever


def test_decide_options_are_stored_and_shown_separately(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "You decide" options: stored, but never ranked (list_suggestions, gap_view, audit);
    they appear in decide_view highest-U first and in get_suggestion. More than MAX_DECIDE
    are kept as MAX_DECIDE; one without a reason is not stored."""
    engine = FakeEngine()
    user = _user(conn)
    plan = _make_plan(conn, engine, FAKE_XML)
    planner.set_targets(
        conn, plan.id, user, [{"stat": "LightningResist", "op": "<=", "value": -200.0}]
    )
    planner.set_steps(
        conn,
        engine,
        plan.id,
        user,
        [
            {
                "title": "Step",
                "kind": "jewel",
                "slot": "Jewel 50864",
                "custom_mods": ["+21% to Cold Resistance"],
                "cost_div": 5.0,
            }
        ],
    )
    gap = "target:LightningResist"
    # 12 with a reason (U 0..11), one without (U 50, not stored),
    # and one ranked option sharing the gap for contrast
    # (the reasoned ones close what the open step closes, so only the filter keeps them out of
    # its alternatives)
    cold = "res:ColdResist"
    decides = [_decide_opt(f"d{i}", f"charm {i}", float(i), cold) for i in range(12)]
    ranked = _decide_opt("ranked", "", 5.0, gap)
    monkeypatch.setitem(
        pf._LEVER_FUNCS,
        "rolls",
        _decide_lever(decides + [_decide_opt("nod", "", 50.0)], ranked),
    )
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("rolls",)))
    assert run is not None and run.status == "done", run

    view = pf.decide_view(conn, plan.id)
    decide_ids = {s.id for s in view}
    assert len(view) == pf.MAX_DECIDE  # "nod" does not use up a place
    assert [s.value_u for s in view] == [float(i) for i in range(11, 11 - len(view), -1)]
    assert all(s.decide for s in view)  # every stored row has its reason
    assert "nod" not in {s.title for s in pf._all_suggestions(conn, run.id)}

    # ranked views: only the ranked option
    assert [s.title for s in pf.list_suggestions(conn, plan.id, "best")] == ["ranked"]
    assert [s.title for s in pf.list_suggestions(conn, plan.id, "biggest")] == ["ranked"]
    groups = {g.key: g for g in pf.gap_view(conn, plan.id)}
    assert set(groups) == {"res:ColdResist", gap}  # the base res gap plus the target one
    assert [s.id for s in groups[gap].options] == [ranked.suggestion_id]
    assert groups["res:ColdResist"].options == []  # no ranked option closes it
    # the fake engine ignores the step's line: give the step numbers that close the cold gap
    base = planner.get_current(conn, plan)
    assert base is not None
    fixed = {**base.stats, "ColdResist": base.stats["ColdResistMax"]}
    conn.execute(
        "UPDATE planner_steps SET expected_json = ?, base_snapshot_id = ? WHERE plan_id = ?",
        (json.dumps(fixed), base.id, plan.id),
    )
    audit = pf.audit(conn, plan.id)
    assert audit[0].gap_keys == [cold]
    assert audit and all(
        set(row.alternative_ids).isdisjoint(decide_ids) for row in audit
    )  # decide never audits as an alternative

    sug = view[0]
    got = pf.get_suggestion(conn, plan.id, sug.id)
    assert got.decide == sug.decide and got.title == sug.title

    # a second plan with more than MAX_DECIDE options and no reason-less one: exactly MAX_DECIDE
    plan2 = _make_plan(conn, FakeEngine(), FAKE_XML, title="Decide cap")
    many = [_decide_opt(f"m{i}", f"charm {i}", float(i), gap) for i in range(10)]
    monkeypatch.setitem(
        pf._LEVER_FUNCS, "rolls", _decide_lever(many, _decide_opt("r2", "", 1.0, gap))
    )
    run2 = pf.run_sync(conn, plan2.id, "cli", _env(FakeEngine(), levers=("rolls",)))
    assert run2 is not None and run2.status == "done", run2
    view2 = pf.decide_view(conn, plan2.id)
    assert len(view2) == pf.MAX_DECIDE
    assert [s.value_u for s in view2] == [float(i) for i in range(9, 9 - pf.MAX_DECIDE, -1)]


# --------------------------------------------------------------------------- the goal (G0)

GOAL_XML = "<PathOfBuilding2><Character Name='Goal'/></PathOfBuilding2>"


class GoallessEngine(FakeEngine):
    """FakeEngine that refuses the goal build: its item texts raise EngineError for it."""

    def item_texts(self, xml: str) -> dict[str, EquippedItem]:
        if "Goal" in xml:
            from poe2gp.pob_engine.types import EngineError

            raise EngineError("the goal build is refused")
        return super().item_texts(xml)


def _make_goal_plan(
    conn: sqlite3.Connection, engine: Any, *, goal_xml: str = GOAL_XML
) -> planner.Plan:
    """A plan whose goal snapshot is ``goal_xml`` (role 'goal' makes goal_snapshot_id point
    at it); re-read so the caller sees the plan that now has the goal."""
    plan = _make_plan(conn, engine, FAKE_XML)
    planner.import_snapshot(conn, engine, plan.id, _user(conn), xml=goal_xml, role="goal")
    return planner.get_plan(conn, plan.id)


def _goal_lever(
    monkeypatch: pytest.MonkeyPatch, seen: list[pf.Context], stubs: list[pf.Runner] | None = None
) -> None:
    """Wrap the goal lever so the context it is handed is recorded, and (with ``stubs``) so the
    goal module's own stub is seen. WHY: the lever is a stub until batch B3b, so these tests
    read what ``_context`` prepared for it rather than its variants."""
    real = pf._LEVER_FUNCS["goal"]

    def lever(runner: pf.Runner) -> None:
        seen.append(runner.ctx)
        real(runner)

    monkeypatch.setitem(pf._LEVER_FUNCS, "goal", lever)
    if stubs is not None:
        monkeypatch.setattr(pf.planner_goal, "lever_goal", stubs.append)


def test_goal_snapshot_reaches_the_run_context(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G0-9: a plan with a goal snapshot hands the run the goal's XML, the items the engine
    reads out of it and the stats stored with it; the "goal" lever sees all three."""
    engine = FakeEngine()
    plan = _make_goal_plan(conn, engine)
    goal = planner.get_goal(conn, plan)
    assert goal is not None and goal.role == "goal"
    seen: list[pf.Context] = []
    stubs: list[pf.Runner] = []
    _goal_lever(monkeypatch, seen, stubs)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("goal",)))
    assert run is not None and run.status == "done", run
    assert len(stubs) == 1  # the lever reached the goal module
    ctx = seen[0]
    assert ctx.goal_xml == goal.xml
    assert ctx.goal_items == engine.item_texts(goal.xml)
    assert ctx.goal_stats == goal.stats  # the snapshot's stored stats, not a re-measurement
    assert ctx.items == engine.item_texts(FAKE_XML)  # the current build is read as it was


def test_without_a_goal_the_goal_lever_does_nothing(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G0-9: no goal snapshot -> nothing goal-shaped on the context, and the "goal" lever
    returns before the goal module: there is nothing to move toward."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    seen: list[pf.Context] = []
    stubs: list[pf.Runner] = []
    _goal_lever(monkeypatch, seen, stubs)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("goal",)))
    assert run is not None and run.status == "done", run
    ctx = seen[0]
    assert ctx.goal_xml is None and ctx.goal_items == {} and ctx.goal_stats == {}
    assert stubs == []  # the lever stopped at the missing goal
    assert ctx.items  # the current build was still read


def test_a_refused_goal_build_leaves_the_goal_unset(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G0-9: an engine that refuses the goal's XML ends the run "done" with the goal unset —
    the goal is an extra, never a reason to fail the whole run."""
    engine = GoallessEngine()
    plan = _make_goal_plan(conn, engine)
    seen: list[pf.Context] = []
    stubs: list[pf.Runner] = []
    _goal_lever(monkeypatch, seen, stubs)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("goal",)))
    assert run is not None and run.status == "done" and run.error is None, run
    ctx = seen[0]
    assert ctx.goal_xml is None and ctx.goal_items == {} and ctx.goal_stats == {}
    assert stubs == []  # the goal module is not asked about a goal that was refused
    assert ctx.items  # the current build was still read


def test_the_goal_lever_grows_the_trade_budget(conn: sqlite3.Connection) -> None:
    """G0-10: the goal lever gets its own share of the trade budget on top of the rest's
    (spec 2026-12-25 §4.5); a plan without a goal leaves the client's budget alone."""
    engine = FakeEngine()
    plan = _make_goal_plan(conn, engine)
    trade = _trade_client()
    before = (trade.max_searches, trade.max_fetches)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("goal",), trade=trade))
    assert run is not None and run.status == "done", run
    assert (trade.max_searches, trade.max_fetches) == (
        before[0] + pf.GOAL_SEARCHES,
        before[1] + pf.GOAL_FETCHES,
    )


def test_without_a_goal_the_trade_budget_stays(conn: sqlite3.Connection) -> None:
    """G0-10: no goal snapshot -> no extra searches or fetches are handed to the run."""
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    trade = _trade_client()
    before = (trade.max_searches, trade.max_fetches)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("goal",), trade=trade))
    assert run is not None and run.status == "done", run
    assert (trade.max_searches, trade.max_fetches) == before


# --------------------------------------------------------------------------- combinations, route


def _single(i: int, lever: str = "rolls", u: float = 0.05) -> pf.Option:
    """A hand-made ranked option (``lever`` "combo": a combination)."""
    key = f"{lever}:{i}"
    variant = pf.Variant(lever, f"Slot {i}", key, key)
    breakdown = pv.Breakdown(u=u, d_ehp=0.0, d_hit=0.0, d_dps=None, target_progress=0.0)
    return pf.Option(variant, {"TotalEHP": 1.0}, breakdown, pf.costs.free(), [])


def _old_select(
    options: Sequence[pf.Option],
    budget_div: float | None,
    gaps: list[dict[str, Any]],
    places: int = 60,
) -> list[pf.Option]:
    """``select_options`` as it was before the combinations (A10), for ``places`` rows."""
    chosen: list[pf.Option] = []

    def add(opt: pf.Option) -> None:
        if opt not in chosen and len(chosen) < places:
            chosen.append(opt)

    best = pv.rank_best_value(options)[: pf.TOP_PER_VIEW]
    big = pv.rank_biggest(options, budget_div)[: pf.TOP_PER_VIEW]
    for opt in [*best, *big]:
        for alt in opt.alternatives:
            add(alt)
    for opt in [*best, *big]:
        add(opt)
    for gap in gaps:
        closing = sorted(
            (o for o in options if str(gap["key"]) in o.gap_keys and o.value_u >= pv.MIN_VALUE),
            key=lambda o: (o.cost.div is None, o.cost.div or 0.0, -o.value_u),
        )
        for opt in closing[: pf.GAP_OPTIONS]:
            add(opt)
    return chosen


GAPS = [{"key": f"res:G{g}"} for g in range(6)]


def _many_singles() -> list[pf.Option]:
    """70 ranked singles: the best 30 fill both views, 6 gaps have 5+ closers each, so the old
    selection fills all 60 places."""
    singles = [_single(i, u=0.2 - 0.001 * i) for i in range(70)]
    for opt in singles[40:]:
        g = int(opt.variant.key.split(":")[1]) % 6
        opt.gaps = [{"key": f"res:G{g}", "closed": True, "label": "x"}]
    return singles


def test_select_options_without_combinations_is_unchanged() -> None:
    singles = _many_singles()
    for budget in (None, 5.0):
        assert pf.select_options(singles, budget, GAPS) == _old_select(singles, budget, GAPS)
    assert len(pf.select_options(singles, None, GAPS)) == pf.MAX_STORED
    assert pf.select_options(singles, None, []) == _old_select(singles, None, [])


def test_sixty_singles_do_not_crowd_out_the_combinations() -> None:
    singles = _many_singles()
    combos = [_single(i, "combo", u=0.0051 + 0.0001 * i) for i in range(12)]  # worse than singles
    chosen = pf.select_options([*singles, *combos], None, GAPS)
    assert len(chosen) == pf.MAX_STORED
    stored_combos = [o for o in chosen if o.lever == "combo"]
    assert stored_combos == sorted(combos, key=lambda o: -o.value_u)[:10]  # the best ten
    assert pf.COMBO_PLACES == 10
    rest = [o for o in chosen if o.lever != "combo"]
    assert rest == _old_select(singles, None, GAPS, places=50)


def test_unused_combination_places_go_to_the_singles() -> None:
    singles = _many_singles()
    combos = [_single(i, "combo") for i in range(3)]
    chosen = pf.select_options([*singles, *combos], None, GAPS)
    assert len(chosen) == pf.MAX_STORED
    assert sum(o.lever == "combo" for o in chosen) == 3
    assert [o for o in chosen if o.lever != "combo"] == _old_select(singles, None, GAPS, 57)


def test_a_combination_as_a_patch_alternative_does_not_use_a_single_place() -> None:
    singles = _many_singles()
    combo = _single(0, "combo")
    singles[0].alternatives = [combo]
    chosen = pf.select_options([*singles, combo], None, GAPS)
    assert chosen.count(combo) == 1 and len(chosen) == pf.MAX_STORED


def _route_lever(route: dict[str, Any] | None, options: list[pf.Option]) -> Callable[..., None]:
    def lever(runner: pf.Runner) -> None:
        runner.lever = "combo"
        for opt in options:
            runner.collect(opt)
        runner.route = route

    return lever


def test_the_route_is_stored_with_the_suggestions_and_read_back(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    stored = _single(1, "combo", u=0.3)
    route = {
        "steps": [
            {"title": "A", "suggestion_key": stored.variant.key, "cost": {"div": 0.0}},
            {"title": "B", "suggestion_key": "not:stored", "cost": {"div": 1.0}},
        ],
        "goal": {"TotalEHP": 0.5},
        "start": {"TotalEHP": 100.0},
        "not_reached": [{"title": "C", "reason": "price unknown"}],
        "partial": False,
    }
    monkeypatch.setitem(pf._LEVER_FUNCS, "combo", _route_lever(route, [stored]))
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("combo",)))
    assert run is not None and run.status == "done", run
    again = pf.get_run(conn, run.id)
    assert again.route is not None
    row = conn.execute(
        "SELECT id FROM planner_suggestions WHERE run_id = ? AND lever = 'combo'", (run.id,)
    ).fetchone()
    assert [s.get("suggestion_id") for s in again.route["steps"]] == [row["id"], None]
    assert again.route["not_reached"] == route["not_reached"] and again.route["partial"] is False
    assert again.route["steps"][0]["title"] == "A"


def test_an_invalid_stored_route_reads_as_none(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("rolls",)))
    assert run is not None and run.route is None  # no route written
    for text in ("{not json", "[1, 2]", '"text"', ""):
        conn.execute("UPDATE planner_finder_runs SET route_json = ? WHERE id = ?", (text, run.id))
        assert pf.get_run(conn, run.id).route is None
    conn.execute(
        "UPDATE planner_finder_runs SET route_json = '{\"steps\": []}' WHERE id = ?", (run.id,)
    )
    assert pf.get_run(conn, run.id).route == {"steps": []}


def test_the_real_combo_lever_runs_in_a_run_without_a_goal(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _make_plan(conn, engine, FAKE_XML)
    run = pf.run_sync(conn, plan.id, "cli", _env(engine, levers=("rolls", "combo")))
    assert run is not None and run.status == "done", run
    assert run.route is None  # A6: no route without a goal
    assert pf.LEVERS[-1] == "combo" and "combo" in pf._LEVER_FUNCS


def test_weaker_curses_and_small_damage_losses_are_listed(conn: sqlite3.Connection) -> None:
    """A roll that costs the curses strength says so, although no percentage shows it."""

    class Curses(FakeEngine):
        def evaluate(self, pob_xml: str, *a: Any, **kw: Any) -> EvalResult:  # type: ignore[override]
            result = super().evaluate(pob_xml, *a, **kw)
            swaps = a[0] if a else kw.get("swaps", ())
            top = bool(swaps) and _r_of(swaps[0].item_text, "Cold") >= 0.99
            extra = {"CurseMagnitudeMod": 1.9 if top else 2.0, "DamageDPS": 997.0 if top else 1e3}
            return dataclasses.replace(result, stats={**result.stats, **extra})

    engine = Curses()
    plan = _make_plan(conn, engine, FAKE_XML)
    pf.run_sync(conn, plan.id, "cli", _env(engine))
    cold = next(s for s in pf.list_suggestions(conn, plan.id, "best") if "Cold" in s.title)
    assert cold.variant["loses"] == ["0.3% of your damage", "5.0% curse strength"]
