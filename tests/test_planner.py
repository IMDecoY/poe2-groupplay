"""Planner domain tests: CRUD, owner checks, snapshots, steps, candidates (spec T2)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from poe2gp import db, planner
from poe2gp.auth import User
from poe2gp.planner_options import Change
from poe2gp.pob_engine.codec import xml_to_code
from poe2gp.pob_engine.types import (
    MAX_CUSTOM_MODS,
    MAX_SWAPS,
    EngineInputError,
    EngineUnavailable,
    EvalResult,
    Swap,
)
from poe2gp.pob_engine.xmledit import BuildEdits, apply_edits, attribute_nodes, skill_groups

CODE = xml_to_code("<PathOfBuilding2><Character Name='Test'/></PathOfBuilding2>")


class FakeEngine:
    """Engine protocol with canned results: TotalEHP grows per swap and custom mod."""

    def __init__(self, ehp: float = 60_000.0) -> None:
        self.ehp = ehp
        self.calls: list[tuple[str, list[Swap], tuple[str, ...]]] = []
        self.applied: list[list[Swap]] = []  # swaps passed to apply_swaps, per call

    def available(self) -> bool:
        return True

    def evaluate(
        self, pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()
    ) -> EvalResult:
        # same input rules as the real engine (pob_engine/_lua.py)
        slots = [sw.slot for sw in swaps]
        if len(set(slots)) != len(slots):
            raise EngineInputError("two swaps for one slot")
        if len(swaps) > MAX_SWAPS or len(custom_mods) > MAX_CUSTOM_MODS:
            raise EngineInputError("too many swaps or custom mods")
        self.calls.append((pob_xml, list(swaps), tuple(custom_mods)))
        total = self.ehp + 1000 * len(swaps) + 10 * len(custom_mods)
        return EvalResult(
            stats={"TotalEHP": total, "Life": 5000.0, "ReqStr": 249.0, "Str": 224.0},
            sources={"ColdResist": [("Tree: Prism Guard", 15.0)]},
            slots={"Weapon 2": f"Item-{len(swaps)}"},
            sockets={"Weapon 2": {"count": 1, "runes": []}},
            info={"className": "Monk"},
        )

    def list_slots(self, pob_xml: str) -> list[str]:
        return ["Weapon 1", "Weapon 2"]

    def apply_swaps(self, pob_xml: str, swaps: Sequence[Swap]) -> str:
        self.applied.append(list(swaps))
        return pob_xml.replace(
            "</PathOfBuilding2>", f"<Swapped n='{len(swaps)}'/></PathOfBuilding2>"
        )


# --------------------------------------------------------------------------- fixtures


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "test.db")
    db.migrate(c)
    c.execute("INSERT INTO leagues (slug, name, status) VALUES ('l', 'L', 'current')")
    for username, admin in (("alice", 0), ("bob", 0), ("admin", 1)):
        c.execute(
            "INSERT INTO users (username, pw_hash, is_admin) VALUES (?, ?, ?)",
            (username, "x", admin),
        )
    c.commit()
    yield c
    c.close()


def _uid(c: sqlite3.Connection, username: str) -> int:
    row = c.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    assert row is not None
    return int(row["id"])


def _user(c: sqlite3.Connection, username: str) -> User:
    return User(id=_uid(c, username), username=username, is_admin=username == "admin")


def _league(c: sqlite3.Connection) -> int:
    row = c.execute("SELECT id FROM leagues LIMIT 1").fetchone()
    assert row is not None
    return int(row["id"])


def _plan(c: sqlite3.Connection, engine: FakeEngine, *, username: str = "alice") -> planner.Plan:
    plan = planner.create_plan(c, league_id=_league(c), user=_user(c, username), title="Monk")
    planner.import_snapshot(c, engine, plan.id, _user(c, username), code=CODE, role="current")
    return planner.get_plan(c, plan.id)


# --------------------------------------------------------------------------- T2.5


def test_mark_bought(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [{"title": "Nightfall", "kind": "gear", "slot": "Weapon 2"}],
    )
    steps = planner.get_steps(conn, plan.id)
    result, checks = planner.evaluate_candidate(
        conn,
        engine,
        plan.id,
        alice,
        slot="Weapon 2",
        item_text="Nightfall text",
        step_id=steps[0].id,
    )
    assert result.stats["TotalEHP"] == 61_000.0
    assert checks  # before/after checks are returned
    old_id = plan.current_snapshot_id
    assert old_id is not None

    cand_id = planner.list_candidates(conn, plan.id)[0].id
    new_snap = planner.mark_bought(conn, engine, cand_id, alice)

    assert new_snap.id != old_id
    assert new_snap.source == "bought"
    plan = planner.get_plan(conn, plan.id)
    assert plan.current_snapshot_id == new_snap.id
    snaps = planner.list_snapshots(conn, plan.id)
    roles = {s.id: s.role for s in snaps}
    assert roles[old_id] == "history"  # older snapshots stay, demoted
    assert roles[new_snap.id] == "current"
    assert planner.get_steps(conn, plan.id)[0].status == "bought"  # linked step bought
    assert planner.list_candidates(conn, plan.id, status="bought")  # candidate bought
    # the bought code carries the swap
    assert "<Swapped n='1'/>" in new_snap.xml


# --------------------------------------------------------------------------- T2.6


def test_recalc_cumulative(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    steps = planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [
            {"title": "Weapon", "kind": "gear", "slot": "Weapon 2", "item_text": "W"},
            {
                "title": "Jewel",
                "kind": "jewel",
                "slot": "Jewel 1",
                "item_text": "J",
                "custom_mods": ["+27% to Cold Resistance"],
            },
            {"title": "Tree", "kind": "tree"},
        ],
    )
    # step 1: its own swap; step 2: both swaps + the mod; step 3: both (cumulative)
    assert steps[0].expected is not None and steps[0].expected["TotalEHP"] == 61_000.0
    assert steps[1].expected is not None and steps[1].expected["TotalEHP"] == 62_010.0
    assert steps[2].expected is not None and steps[2].expected["TotalEHP"] == 62_010.0
    assert steps[2].base_snapshot_id == plan.current_snapshot_id

    # a done step stops contributing
    conn.execute("UPDATE planner_steps SET status = 'done' WHERE id = ?", (steps[1].id,))
    conn.commit()
    again = planner.recalc_steps(conn, engine, plan.id, alice)
    assert again[2].expected is not None and again[2].expected["TotalEHP"] == 61_000.0


def test_set_steps_validation_path(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    with pytest.raises(ValueError, match=r"steps\[2\]\.kind"):
        planner.set_steps(
            conn,
            engine,
            plan.id,
            alice,
            [
                {"title": "A", "kind": "gear"},
                {"title": "B", "kind": "jewel"},
                {"title": "C", "kind": "nonsense"},
            ],
        )
    # nothing was stored when validation failed
    assert planner.get_steps(conn, plan.id) == []


# --------------------------------------------------------------------------- T2.7


def test_owner_only(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    bob = _user(conn, "bob")
    admin = _user(conn, "admin")
    with pytest.raises(PermissionError):
        planner.update_plan(conn, plan.id, bob, title="Nope")
    with pytest.raises(PermissionError):
        planner.import_snapshot(conn, engine, plan.id, bob, code=CODE, role="goal")
    with pytest.raises(PermissionError):
        planner.set_steps(conn, engine, plan.id, bob, [{"title": "X", "kind": "gear"}])
    with pytest.raises(PermissionError):
        planner.set_targets(conn, plan.id, bob, [{"stat": "TotalEHP", "op": ">=", "value": 1}])
    with pytest.raises(PermissionError):
        planner.delete_plan(conn, plan.id, bob)
    # reads and admin writes go through
    assert planner.get_plan(conn, plan.id).title == "Monk"
    planner.update_plan(conn, plan.id, admin, title="Admin edit")
    assert planner.get_plan(conn, plan.id).title == "Admin edit"


# --------------------------------------------------------------------------- T2.8


def test_stale(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    planner.set_steps(conn, engine, plan.id, alice, [{"title": "A", "kind": "gear"}])
    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Weapon 2", item_text="X")
    first_candidate = planner.list_candidates(conn, plan.id)[0]
    assert not first_candidate.stale

    CODE2 = xml_to_code("<PathOfBuilding2><Character Name='Two'/></PathOfBuilding2>")
    planner.import_snapshot(conn, engine, plan.id, alice, code=CODE2, role="current")

    plan = planner.get_plan(conn, plan.id)
    cand = planner.get_candidate(conn, first_candidate.id)
    assert cand.stale  # base snapshot is no longer current
    summary = planner.stale_summary(conn, plan.id)
    assert summary["candidates"] == [cand.id]
    assert summary["steps"] == [planner.get_steps(conn, plan.id)[0].id]


# --------------------------------------------------------------------------- cascade


def test_cascade_delete(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    planner.import_snapshot(conn, engine, plan.id, alice, code=CODE, role="goal")
    planner.set_targets(conn, plan.id, alice, [{"stat": "TotalEHP", "op": ">=", "value": 70_000}])
    planner.set_steps(conn, engine, plan.id, alice, [{"title": "A", "kind": "gear"}])
    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Weapon 2", item_text="X")

    planner.delete_plan(conn, plan.id, alice)

    for table in (
        "planner_plans",
        "planner_snapshots",
        "planner_steps",
        "planner_candidates",
        "planner_targets",
    ):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


# --------------------------------------------------------------------------- misc


def test_targets_and_plan_crud(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    targets = planner.set_targets(
        conn,
        plan.id,
        alice,
        [
            {"stat": "LightningResist", "op": "<=", "value": -200.0, "label": "Doryani"},
            {"stat": "TotalEHP", "op": ">=", "value": 90_000.0},
        ],
    )
    assert [(t.stat, t.op, t.value) for t in targets] == [
        ("LightningResist", "<=", -200.0),
        ("TotalEHP", ">=", 90_000.0),
    ]
    with pytest.raises(ValueError, match=r"targets\[0\]\.op"):
        planner.set_targets(conn, plan.id, alice, [{"stat": "X", "op": ">", "value": 1}])
    listed = planner.list_plans(conn, _league(conn))
    assert [p.id for p in listed] == [plan.id]
    mine = planner.list_plans(conn, _league(conn), user_id=_uid(conn, "alice"))
    assert len(mine) == 1
    assert planner.list_plans(conn, _league(conn), user_id=_uid(conn, "bob")) == []


def test_import_snapshot_roles(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    first = planner.get_current(conn, plan)
    assert first is not None and first.role == "current"

    goal = planner.import_snapshot(
        conn,
        engine,
        plan.id,
        alice,
        code=CODE,
        role="goal",
        source="pobb",
        pob_url="https://pob.example/x",
        label="Doryani",
    )
    plan = planner.get_plan(conn, plan.id)
    assert plan.goal_snapshot_id == goal.id
    assert goal.source == "pobb" and goal.pob_url == "https://pob.example/x"
    # current untouched, goal import did not demote it
    assert planner.get_current(conn, plan).id == first.id

    with pytest.raises(ValueError, match="exactly one"):
        planner.import_snapshot(conn, engine, plan.id, alice, role="current")
    with pytest.raises(ValueError):
        planner.import_snapshot(conn, engine, plan.id, alice, code=CODE, role="nope")


# --------------------------------------------------------------------------- fix round 2


class ColdFixEngine(FakeEngine):
    """Real-shaped resist stats: cold 54 under a 75 cap until a swap fixes it."""

    def evaluate(
        self, pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()
    ) -> EvalResult:
        result = super().evaluate(pob_xml, swaps, custom_mods)
        stats = dict(result.stats)
        stats.update(
            {
                "FireResist": 75.0,
                "FireResistMax": 75.0,
                "FireResistOverCap": 0.0,
                "ColdResist": 75.0 if swaps else 54.0,
                "ColdResistMax": 75.0,
                "ColdResistOverCap": 0.0,
                "LightningResist": 75.0,
                "LightningResistMax": 75.0,
                "LightningResistOverCap": 0.0,
            }
        )
        return EvalResult(
            stats=stats,
            sources=result.sources,
            slots=result.slots,
            sockets=result.sockets,
            info=result.info,
            warnings=result.warnings,
        )


class DownEngine(FakeEngine):
    """Engine that is never available (spec: recalc must survive it)."""

    def evaluate(
        self, pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()
    ) -> EvalResult:
        raise EngineUnavailable("no PoB installed")


def test_candidate_checks_judge_after(conn: sqlite3.Connection) -> None:
    """A swap that fixes an undercap must yield ok checks, not the pre-swap state."""
    engine = ColdFixEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    result, checks = planner.evaluate_candidate(
        conn, engine, plan.id, alice, slot="Weapon 2", item_text="Cold res shield"
    )
    cold = next(c for c in checks if c["kind"] == "res" and c["stat"] == "ColdResist")
    assert result.stats["ColdResist"] == 75.0
    assert cold["status"] == "ok"
    # the stored candidate carries the same post-swap checks
    cand = planner.list_candidates(conn, plan.id)[0]
    cold_stored = next(c for c in cand.checks if c["kind"] == "res" and c["stat"] == "ColdResist")
    assert cold_stored["status"] == "ok"
    # before/after still feed the delta and the socket warnings
    assert any(c["kind"] == "delta" for c in checks)


def test_mark_bought_keep_runes(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    planner.evaluate_candidate(
        conn, engine, plan.id, alice, slot="Weapon 2", item_text="Svalinn", keep_runes=True
    )
    snap = planner.mark_bought(conn, engine, planner.list_candidates(conn, plan.id)[0].id, alice)
    assert engine.applied, "apply_swaps was not called"
    assert engine.applied[0][0].keep_runes is True
    assert snap.id is not None
    # a candidate saved without keep_runes does not carry runes over
    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Ring 1", item_text="Ring")
    planner.mark_bought(conn, engine, planner.list_candidates(conn, plan.id)[1].id, alice)
    assert engine.applied[1][0].keep_runes is False


def test_step_functions(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    bob = _user(conn, "bob")

    s1 = planner.add_step(
        conn,
        engine,
        plan.id,
        alice,
        {"title": "Weapon", "kind": "gear", "slot": "Weapon 2", "item_text": "W"},
    )
    s2 = planner.add_step(conn, engine, plan.id, alice, {"title": "Jewel", "kind": "jewel"})
    assert (s1.position, s2.position) == (1, 2)
    assert s1.expected is not None and s1.expected["TotalEHP"] == 61_000.0

    up = planner.update_step(
        conn,
        engine,
        plan.id,
        s2.id,
        alice,
        title="Jewel II",
        custom_mods=["+27% to Cold Resistance"],
    )
    assert up.title == "Jewel II"
    assert up.custom_mods == ["+27% to Cold Resistance"]
    with pytest.raises(ValueError, match="unknown step fields"):
        planner.update_step(conn, engine, plan.id, s2.id, alice, position=9)
    with pytest.raises(ValueError, match=r"step\.kind"):
        planner.add_step(conn, engine, plan.id, alice, {"title": "X", "kind": "nonsense"})

    st = planner.set_step_status(conn, engine, plan.id, s2.id, alice, "done")
    assert st.status == "done"

    moved = planner.move_step(conn, engine, plan.id, s2.id, alice, "up")
    assert [s.id for s in moved] == [s2.id, s1.id]
    # no-op at the ends
    assert [s.id for s in planner.move_step(conn, engine, plan.id, s2.id, alice, "up")] == [
        s2.id,
        s1.id,
    ]

    planner.delete_step(conn, engine, plan.id, s2.id, alice)
    left = planner.get_steps(conn, plan.id)
    assert [s.id for s in left] == [s1.id]
    assert left[0].position == 1  # renumbered

    # LookupError: a step id that is not in this plan
    with pytest.raises(LookupError):
        planner.update_step(conn, engine, plan.id, s2.id, alice, title="Gone")
    with pytest.raises(LookupError):
        planner.move_step(conn, engine, plan.id, 999, alice, "up")
    with pytest.raises(LookupError):
        planner.delete_step(conn, engine, plan.id, 999, alice)
    # PermissionError: non-owner
    with pytest.raises(PermissionError):
        planner.add_step(conn, engine, plan.id, bob, {"title": "X", "kind": "gear"})
    with pytest.raises(PermissionError):
        planner.update_step(conn, engine, plan.id, s1.id, bob, title="Nope")
    with pytest.raises(PermissionError):
        planner.set_step_status(conn, engine, plan.id, s1.id, bob, "done")
    with pytest.raises(PermissionError):
        planner.move_step(conn, engine, plan.id, s1.id, bob, "up")
    with pytest.raises(PermissionError):
        planner.delete_step(conn, engine, plan.id, s1.id, bob)


def test_recalc_engine_unavailable_keeps_steps(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    planner.set_steps(conn, engine, plan.id, alice, [{"title": "A", "kind": "gear"}])
    before = planner.get_steps(conn, plan.id)
    assert before[0].expected is not None
    assert not before[0].stale

    down = DownEngine()
    new_step = planner.add_step(
        conn,
        down,
        plan.id,
        alice,
        {"title": "B", "kind": "jewel", "slot": "Jewel 1", "item_text": "J"},
    )
    assert new_step.expected is None  # never calculated
    steps = planner.get_steps(conn, plan.id)
    assert steps[0].expected == before[0].expected  # old expectation untouched
    assert all(s.stale for s in steps)  # marked stale instead of failing


def test_list_history_and_goal_roles(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)  # snapshot 1: current
    alice = _user(conn, "alice")
    g1 = planner.import_snapshot(conn, engine, plan.id, alice, code=CODE, role="goal")
    code2 = xml_to_code("<PathOfBuilding2><Character Name='Two'/></PathOfBuilding2>")
    g2 = planner.import_snapshot(conn, engine, plan.id, alice, code=code2, role="goal")

    plan = planner.get_plan(conn, plan.id)
    assert plan.goal_snapshot_id == g2.id
    # an old goal keeps role 'goal'; only old currents become history
    assert planner.get_snapshot(conn, g1.id).role == "goal"
    assert [s.id for s in planner.list_history(conn, plan.id)] == [1]

    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Weapon 2", item_text="X")
    cand_id = planner.list_candidates(conn, plan.id)[0].id
    planner.mark_bought(conn, engine, cand_id, alice)  # snapshot 4 becomes current
    hist = planner.list_history(conn, plan.id)
    assert [s.id for s in hist] == [1, 4]
    assert [s.role for s in hist] == ["history", "current"]


def test_candidate_custom_mods(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    mods = ["+10% to Cold Resistance", "+5 to Strength"]
    result, _ = planner.evaluate_candidate(
        conn, engine, plan.id, alice, slot="Weapon 2", item_text="Shield", custom_mods=mods
    )
    # passed to the engine together with the swap
    assert engine.calls[-1][2] == tuple(mods)
    assert result.stats["TotalEHP"] == 60_000.0 + 1000 + 10 * len(mods)
    # stored on the candidate as a newline list
    cand = planner.list_candidates(conn, plan.id)[0]
    assert cand.custom_mods == mods
    raw = conn.execute("SELECT custom_mods FROM planner_candidates").fetchone()
    assert raw["custom_mods"] == "\n".join(mods)
    # without custom mods: empty list
    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Ring 1", item_text="Ring")
    assert planner.list_candidates(conn, plan.id)[1].custom_mods == []
    # limits as in the engine
    with pytest.raises(ValueError, match="custom_mods"):
        planner.evaluate_candidate(
            conn, engine, plan.id, alice, slot="Ring 1", item_text="Ring", custom_mods=["x" * 201]
        )
    # mark_bought does not apply them: swap only, re-evaluated without custom mods
    planner.mark_bought(conn, engine, cand.id, alice)
    assert len(engine.applied) == 1 and len(engine.applied[0]) == 1
    assert engine.calls[-1][2] == ()


# --------------------------------------------------------------------------- final review


def _other_plan(conn: sqlite3.Connection, engine: FakeEngine) -> planner.Plan:
    """A second plan owned by bob, with one step."""
    bob = _user(conn, "bob")
    plan = planner.create_plan(conn, league_id=_league(conn), user=bob, title="Other")
    planner.import_snapshot(conn, engine, plan.id, bob, code=CODE, role="current")
    planner.set_steps(conn, engine, plan.id, bob, [{"title": "Bob step", "kind": "gear"}])
    return plan


def test_d1_step_must_belong_to_plan(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    other = _other_plan(conn, engine)
    foreign = planner.get_steps(conn, other.id)[0]
    with pytest.raises(LookupError):
        planner.evaluate_candidate(
            conn, engine, plan.id, alice, slot="Weapon 2", item_text="X", step_id=foreign.id
        )
    assert planner.list_candidates(conn, plan.id) == []
    # even a stored cross-plan link (older data) never writes into the other plan
    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Weapon 2", item_text="X")
    cand = planner.list_candidates(conn, plan.id)[0]
    conn.execute("UPDATE planner_candidates SET step_id = ? WHERE id = ?", (foreign.id, cand.id))
    planner.mark_bought(conn, engine, cand.id, alice)
    assert planner.get_steps(conn, other.id)[0].status == "planned"


def _two_step_plan(
    conn: sqlite3.Connection, engine: FakeEngine, steps: list[dict]
) -> tuple[planner.Plan, User, list[planner.Step]]:
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    return plan, alice, planner.set_steps(conn, engine, plan.id, alice, steps)


def test_d2_same_slot_later_step_replaces(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan, alice, steps = _two_step_plan(
        conn,
        engine,
        [
            {"title": "Cheap", "kind": "jewel", "slot": "Jewel 5", "item_text": "cheap"},
            {"title": "Good", "kind": "jewel", "slot": "Jewel 5", "item_text": "good"},
        ],
    )
    assert all(not s.stale for s in steps)
    # step 2 was evaluated with the later item only
    last_swaps = engine.calls[-1][1]
    assert [(sw.slot, sw.item_text) for sw in last_swaps] == [("Jewel 5", "good")]
    assert steps[1].expected is not None and steps[1].expected["TotalEHP"] == 61_000.0


def test_d2_over_limit_marks_rest_stale(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    specs = [
        {"title": f"S{i}", "kind": "gear", "slot": f"Slot {i}", "item_text": f"item {i}"}
        for i in range(MAX_SWAPS + 2)
    ]
    plan, alice, steps = _two_step_plan(conn, engine, specs)
    # steps 1..8 are calculated and distinct; 9 and 10 are not truncated copies of 8
    ehps = [s.expected["TotalEHP"] for s in steps[:MAX_SWAPS] if s.expected]
    assert ehps == [60_000.0 + 1000 * (i + 1) for i in range(MAX_SWAPS)]
    assert all(not s.stale for s in steps[:MAX_SWAPS])
    for s in steps[MAX_SWAPS:]:
        assert s.stale and s.expected is None
        assert s.stale_reason and "item swaps" in s.stale_reason

    # custom mods over the limit in total (two steps of 25 lines)
    plan2 = planner.create_plan(conn, league_id=_league(conn), user=alice, title="Mods")
    planner.import_snapshot(conn, engine, plan2.id, alice, code=CODE, role="current")
    mods = [f"+{i}% to Cold Resistance" for i in range(1, 26)]
    steps2 = planner.set_steps(
        conn,
        engine,
        plan2.id,
        alice,
        [
            {"title": "M1", "kind": "tree", "custom_mods": mods},
            {"title": "M2", "kind": "tree", "custom_mods": mods},
        ],
    )
    assert not steps2[0].stale and steps2[0].expected is not None
    assert steps2[1].stale and steps2[1].expected is None
    assert steps2[1].stale_reason and "modifier lines" in steps2[1].stale_reason


def test_recalc_skips_steps_without_effect(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    base_calls = len(engine.calls)
    steps = planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [
            {"title": "Note", "kind": "other"},
            {"title": "Item", "kind": "gear", "slot": "Weapon 2", "item_text": "W"},
            {"title": "Tree", "kind": "tree"},
            {"title": "Done", "kind": "gear", "slot": "Ring 1", "item_text": "R", "status": "done"},
        ],
    )
    assert len(engine.calls) - base_calls == 1  # only the item step hit the engine
    ehp = [s.expected["TotalEHP"] for s in steps if s.expected]
    assert ehp == [60_000.0, 61_000.0, 61_000.0, 61_000.0]
    assert all(not s.stale for s in steps)


def test_d3_write_without_current_snapshot_never_raises(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    alice = _user(conn, "alice")
    plan = planner.create_plan(conn, league_id=_league(conn), user=alice, title="Empty")
    step = planner.add_step(conn, engine, plan.id, alice, {"title": "A", "kind": "gear"})
    assert step.stale and step.stale_reason == "no current character imported"
    steps = planner.set_steps(conn, engine, plan.id, alice, [{"title": "B", "kind": "gear"}])
    assert len(steps) == 2 and all(s.stale for s in steps)
    # an explicit recalculation may raise
    with pytest.raises(KeyError):
        planner.recalc_steps(conn, engine, plan.id, alice)
    # input errors still happen before anything is written
    with pytest.raises(ValueError):
        planner.add_step(conn, engine, plan.id, alice, {"title": "X", "kind": "nope"})
    assert len(planner.get_steps(conn, plan.id)) == 2


def test_d3_engine_input_error_marks_stale(conn: sqlite3.Connection) -> None:
    class Rejecting(FakeEngine):
        def evaluate(
            self, pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()
        ) -> EvalResult:
            raise EngineInputError("slot not known")

    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    step = planner.add_step(
        conn,
        Rejecting(),
        plan.id,
        alice,
        {"title": "A", "kind": "gear", "slot": "Nope", "item_text": "x"},
    )
    assert step.stale and step.expected is None
    assert step.stale_reason and "slot not known" in step.stale_reason


def test_d4_append_positions_and_move(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    planner.set_steps(conn, engine, plan.id, alice, [{"title": "a1", "kind": "other"}])
    planner.set_steps(conn, engine, plan.id, alice, [{"title": "a2", "kind": "other"}])
    planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [{"title": "a3", "kind": "other"}, {"title": "a4", "kind": "other"}],
    )
    steps = planner.get_steps(conn, plan.id)
    assert [s.title for s in steps] == ["a1", "a2", "a3", "a4"]
    assert [s.position for s in steps] == [1, 2, 3, 4]
    # replace=True starts from 1 again
    steps = planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [{"title": "r1", "kind": "other"}, {"title": "r2", "kind": "other"}],
        replace=True,
    )
    assert [(s.title, s.position) for s in steps] == [("r1", 1), ("r2", 2)]
    # equal positions (old data) still move: dense renumbering happens first
    conn.execute("UPDATE planner_steps SET position = 5 WHERE plan_id = ?", (plan.id,))
    moved = planner.move_step(conn, engine, plan.id, steps[1].id, alice, "up")
    assert [s.title for s in moved] == ["r2", "r1"]
    assert [s.position for s in moved] == [1, 2]


class GuardEngine(FakeEngine):
    """Fails if a write transaction is open during an engine call; optional hook."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        super().__init__()
        self.conn = conn
        self.hook: Callable[[], None] | None = None

    def _guard(self) -> None:
        assert not self.conn.in_transaction, "engine call inside a write transaction"
        if self.hook is not None:
            hook, self.hook = self.hook, None
            hook()

    def evaluate(
        self, pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()
    ) -> EvalResult:
        self._guard()
        return super().evaluate(pob_xml, swaps, custom_mods)

    def apply_swaps(self, pob_xml: str, swaps: Sequence[Swap]) -> str:
        self._guard()
        return super().apply_swaps(pob_xml, swaps)


def test_d5_no_engine_call_inside_write_transaction(conn: sqlite3.Connection) -> None:
    engine = GuardEngine(conn)
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    planner.import_snapshot(conn, engine, plan.id, alice, code=CODE, role="goal")
    planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [{"title": "A", "kind": "gear", "slot": "Weapon 2", "item_text": "W"}],
    )
    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Ring 1", item_text="R")
    planner.mark_bought(conn, engine, planner.list_candidates(conn, plan.id)[0].id, alice)
    planner.recalc_steps(conn, engine, plan.id, alice)
    assert len(engine.calls) >= 5


def test_d5_current_changed_during_recalc_marks_stale(conn: sqlite3.Connection) -> None:
    engine = GuardEngine(conn)
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    code2 = xml_to_code("<PathOfBuilding2><Character Name='Two'/></PathOfBuilding2>")
    planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [{"title": "A", "kind": "gear", "slot": "Weapon 2", "item_text": "W"}],
    )

    def swap_current() -> None:
        planner.import_snapshot(conn, FakeEngine(), plan.id, alice, code=code2, role="current")

    engine.hook = swap_current
    steps = planner.recalc_steps(conn, engine, plan.id, alice)
    assert steps[0].stale and "changed" in (steps[0].stale_reason or "")


def test_d6_second_mark_bought_fails_one_current(conn: sqlite3.Connection) -> None:
    engine = GuardEngine(conn)
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Weapon 2", item_text="W")
    cand_id = planner.list_candidates(conn, plan.id)[0].id
    planner.mark_bought(conn, engine, cand_id, alice)
    with pytest.raises(ValueError, match="not open"):
        planner.mark_bought(conn, engine, cand_id, alice)
    with pytest.raises(ValueError):
        planner.discard_candidate(conn, cand_id, alice)
    roles = [s.role for s in planner.list_snapshots(conn, plan.id)]
    assert roles.count("current") == 1

    # race: the candidate is claimed by someone else while the engine runs
    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Ring 1", item_text="R")
    cand2 = planner.list_candidates(conn, plan.id, status="open")[0].id
    engine.hook = lambda: conn.execute(
        "UPDATE planner_candidates SET status = 'bought' WHERE id = ?", (cand2,)
    )
    with pytest.raises(ValueError, match="no longer open"):
        planner.mark_bought(conn, engine, cand2, alice)
    roles = [s.role for s in planner.list_snapshots(conn, plan.id)]
    assert roles.count("current") == 1 and len(roles) == 2


def test_d7_step_validation(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    base = {"title": "T", "kind": "gear"}
    bad: list[tuple[dict, str]] = [
        ({"title": 5}, r"step\.title"),
        ({"title": "x" * 201}, r"step\.title"),
        ({"slot": 5}, r"step\.slot"),
        ({"slot": "s" * 101}, r"step\.slot"),
        ({"detail": "d" * 4001}, r"step\.detail"),
        ({"detail": {"a": 1}}, r"step\.detail"),
        ({"item_text": "i" * 6001}, r"step\.item_text"),
        ({"item_text": 5}, r"step\.item_text"),
        ({"trade_url": {"a": 1}}, r"step\.trade_url"),
        ({"trade_url": "javascript:alert(1)"}, r"step\.trade_url"),
        ({"trade_url": "https://x/" + "a" * 2000}, r"step\.trade_url"),
        ({"est_cost": "9" * 61}, r"step\.est_cost"),
        ({"est_cost": 18}, r"step\.est_cost"),
        ({"position": True}, r"step\.position"),
        ({"custom_mods": ["m"] * 41}, r"step\.custom_mods"),
        ({"custom_mods": [5]}, r"step\.custom_mods"),
        ({"custom_mods": ["x" * 201]}, r"step\.custom_mods"),
    ]
    for extra, pattern in bad:
        with pytest.raises(ValueError, match=pattern):
            planner.add_step(conn, engine, plan.id, alice, {**base, **extra})
    assert planner.get_steps(conn, plan.id) == []
    with pytest.raises(ValueError, match=r"steps\[1\]\.trade_url"):
        planner.set_steps(conn, engine, plan.id, alice, [base, {**base, "trade_url": {"a": 1}}])
    ok = planner.add_step(
        conn, engine, plan.id, alice, {**base, "trade_url": "https://pathofexile.com/trade2/x"}
    )
    assert ok.trade_url == "https://pathofexile.com/trade2/x"
    # plan / snapshot inputs
    with pytest.raises(ValueError, match="goal_text"):
        planner.update_plan(conn, plan.id, alice, goal_text="g" * 10_001)
    with pytest.raises(ValueError, match="goal_text"):
        planner.create_plan(
            conn, league_id=_league(conn), user=alice, title="x", goal_text="g" * 10_001
        )
    with pytest.raises(ValueError, match="label"):
        planner.import_snapshot(conn, engine, plan.id, alice, code=CODE, label="l" * 201)
    with pytest.raises(ValueError, match="pob_url"):
        planner.import_snapshot(conn, engine, plan.id, alice, code=CODE, pob_url="ftp://x")
    with pytest.raises(ValueError, match="code"):
        planner.import_snapshot(conn, engine, plan.id, alice, code="A" * 256_001)


def test_d8_non_finite_numbers_stored_as_null(conn: sqlite3.Connection) -> None:
    class InfEngine(FakeEngine):
        def evaluate(
            self, pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()
        ) -> EvalResult:
            res = super().evaluate(pob_xml, swaps, custom_mods)
            res.stats["ChaosMaximumHitTaken"] = float("inf")
            res.stats["Weird"] = float("nan")
            return res

    engine = InfEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [{"title": "A", "kind": "gear", "slot": "Weapon 2", "item_text": "W"}],
    )
    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Weapon 2", item_text="W")
    for table, col in (
        ("planner_snapshots", "stats_json"),
        ("planner_steps", "expected_json"),
        ("planner_candidates", "result_json"),
    ):
        raw = conn.execute(f"SELECT {col} FROM {table}").fetchone()[0]
        assert "Infinity" not in raw and "NaN" not in raw
    snap = planner.get_current(conn, plan)
    assert snap is not None and snap.stats["ChaosMaximumHitTaken"] is None
    for bad in (float("inf"), float("-inf"), float("nan")):
        with pytest.raises(ValueError, match="value"):
            planner.set_targets(
                conn, plan.id, alice, [{"stat": "TotalEHP", "op": ">=", "value": bad}]
            )


def test_d9_owner_checks_candidates(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    bob = _user(conn, "bob")
    with pytest.raises(PermissionError):
        planner.evaluate_candidate(conn, engine, plan.id, bob, slot="Weapon 2", item_text="X")
    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Weapon 2", item_text="X")
    cand_id = planner.list_candidates(conn, plan.id)[0].id
    with pytest.raises(PermissionError):
        planner.mark_bought(conn, engine, cand_id, bob)
    with pytest.raises(PermissionError):
        planner.discard_candidate(conn, cand_id, bob)
    assert planner.get_candidate(conn, cand_id).status == "open"
    planner.discard_candidate(conn, cand_id, _user(conn, "admin"))
    assert planner.get_candidate(conn, cand_id).status == "discarded"


def test_max_steps(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    many = [{"title": f"S{i}", "kind": "other"} for i in range(planner.MAX_STEPS)]
    planner.set_steps(conn, engine, plan.id, alice, many)
    assert len(planner.get_steps(conn, plan.id)) == planner.MAX_STEPS == 30
    with pytest.raises(ValueError, match="at most 30 steps"):
        planner.add_step(conn, engine, plan.id, alice, {"title": "one more", "kind": "other"})
    with pytest.raises(ValueError, match="at most 30 steps"):
        planner.set_steps(conn, engine, plan.id, alice, [{"title": "x", "kind": "other"}])
    with pytest.raises(ValueError, match="at most 30 steps"):
        planner.set_steps(conn, engine, plan.id, alice, [*many, many[0]], replace=True)
    assert len(planner.get_steps(conn, plan.id)) == 30  # nothing written by the failures
    # replace with a full list is fine
    planner.set_steps(conn, engine, plan.id, alice, many, replace=True)
    assert len(planner.get_steps(conn, plan.id)) == 30


def test_validate_steps_is_public_and_pure(conn: sqlite3.Connection) -> None:
    out = planner.validate_steps(
        [{"title": " A ", "kind": "gear", "custom_mods": "+1 to Strength\n\n+2 to Dexterity"}]
    )
    assert out[0]["title"] == "A"
    assert out[0]["custom_mods"] == ["+1 to Strength", "+2 to Dexterity"]
    assert out[0]["status"] == "planned" and out[0]["position"] == 1
    with pytest.raises(ValueError, match=r"steps\[1\]\.kind"):
        planner.validate_steps([{"title": "A", "kind": "gear"}, {"title": "B", "kind": "x"}])
    with pytest.raises(ValueError, match="steps must be a list"):
        planner.validate_steps("nope")
    with pytest.raises(ValueError, match="at most 30 steps"):
        planner.validate_steps([{"title": "A", "kind": "gear"}] * (planner.MAX_STEPS + 1))
    assert planner.validate_steps([]) == []


def test_m1_overlapping_recalc_newer_wins(conn: sqlite3.Connection) -> None:
    engine = GuardEngine(conn)
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    steps = planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [{"title": "A", "kind": "gear", "slot": "Weapon 2", "item_text": "W"}],
    )
    assert steps[0].expected is not None and steps[0].expected["TotalEHP"] == 61_000.0

    def edit_mid_recalc() -> None:
        # a newer write + recalc commits while the older recalculation is calculating
        planner.update_step(
            conn, FakeEngine(), plan.id, steps[0].id, alice, custom_mods=["+5 to Strength"]
        )

    engine.hook = edit_mid_recalc
    planner.recalc_steps(conn, engine, plan.id, alice)
    step = planner.get_steps(conn, plan.id)[0]
    assert step.expected is not None
    assert step.expected["TotalEHP"] == 61_010.0  # the newer numbers, not the old 61,000
    assert not step.stale and step.stale_reason is None


def test_m2_stale_reasons_never_leak_exception_text(conn: sqlite3.Connection) -> None:
    secret = "/opt/pob/src/Modules/Calcs.lua:123: attempt to index nil"

    def reason_for(exc: Exception) -> str | None:
        class Failing(FakeEngine):
            def evaluate(
                self, pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()
            ) -> EvalResult:
                raise exc

        plan = _plan(conn, FakeEngine())
        step = planner.add_step(
            conn,
            Failing(),
            plan.id,
            _user(conn, "alice"),
            {"title": "A", "kind": "gear", "slot": "Weapon 2", "item_text": "x"},
        )
        assert step.stale and step.expected is None
        return step.stale_reason

    from poe2gp.pob_engine.types import EngineBusy, EngineError

    assert reason_for(EngineUnavailable(secret)) == "PoB engine not available"
    assert reason_for(EngineBusy(secret)) == "PoB engine busy, try again"
    assert reason_for(EngineError(secret)) == "PoB could not calculate this step"
    assert reason_for(RuntimeError(secret)) == "PoB could not calculate this step"
    own = reason_for(EngineInputError(f"unknown slot 'Nope' in {secret}"))
    assert own is not None and "unknown slot" in own and len(own) <= 120
    for text in (own,):
        assert "/opt" not in text and ".lua" not in text
    # limits use fixed wording too
    plan = _plan(conn, FakeEngine())
    specs = [
        {"title": f"S{i}", "kind": "gear", "slot": f"Slot {i}", "item_text": "i"}
        for i in range(MAX_SWAPS + 1)
    ]
    steps = planner.set_steps(conn, FakeEngine(), plan.id, _user(conn, "alice"), specs)
    assert steps[-1].stale_reason == f"too many item swaps for one calculation (max {MAX_SWAPS})"


def test_m3_current_changed_during_mark_bought(conn: sqlite3.Connection) -> None:
    engine = GuardEngine(conn)
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    planner.evaluate_candidate(conn, engine, plan.id, alice, slot="Weapon 2", item_text="W")
    cand_id = planner.list_candidates(conn, plan.id)[0].id
    code2 = xml_to_code("<PathOfBuilding2><Character Name='Two'/></PathOfBuilding2>")
    engine.hook = lambda: planner.import_snapshot(
        conn, FakeEngine(), plan.id, alice, code=code2, role="current"
    )
    with pytest.raises(ValueError, match="current build changed"):
        planner.mark_bought(conn, engine, cand_id, alice)
    assert planner.get_candidate(conn, cand_id).status == "open"
    snaps = planner.list_snapshots(conn, plan.id)
    assert [s.role for s in snaps].count("current") == 1 and len(snaps) == 2
    assert planner.get_plan(conn, plan.id).current_snapshot_id == snaps[-1].id


# --------------------------------------------------------------------------- advisor helpers


def test_add_step_without_recalc_needs_no_engine(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice, bob = _user(conn, "alice"), _user(conn, "bob")
    step = planner.add_step(
        conn,
        None,
        plan.id,
        alice,
        {
            "title": "Greater Aegis",
            "kind": "jewel",
            "slot": "Jewel 5",
            "item_text": "Rarity: UNIQUE\nGreater Aegis",
            "custom_mods": ["+10% to Cold Resistance"],
            "cost_div": 58,
        },
        recalc=False,
    )
    assert step.position == 1 and step.cost_div == 58.0
    assert step.item_text and step.custom_mods == ["+10% to Cold Resistance"]
    assert step.stale and step.stale_reason == planner.STEP_NOT_CALCULATED
    assert step.expected is None
    # owner and validation rules are the same as for the calculating variant
    with pytest.raises(PermissionError):
        planner.add_step(conn, None, plan.id, bob, {"title": "x", "kind": "gear"}, recalc=False)
    with pytest.raises(ValueError, match="step.kind"):
        planner.add_step(conn, None, plan.id, alice, {"title": "x", "kind": "nope"}, recalc=False)
    with pytest.raises(ValueError, match="engine"):
        planner.add_step(conn, None, plan.id, alice, {"title": "x", "kind": "gear"})
    # a later recalculation calculates it
    planner.recalc_steps(conn, engine, plan.id, alice)
    assert not planner.get_steps(conn, plan.id)[0].stale


def test_keep_candidate_from_stored(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice, bob = _user(conn, "alice"), _user(conn, "bob")
    stats = {"ColdResist": 74.0, "ColdResistMax": 75.0, "TotalEHP": 66_000.0, "ChaosResist": None}
    cand = planner.keep_candidate_from_stored(
        conn,
        plan.id,
        alice,
        slot="Helmet",
        item_text="Rarity: UNIQUE\nAlpha's Howl",
        stats=stats,
        delta={"u": 0.03, "ehp": 0.08},
        label="Alpha's Howl",
        keep_runes=True,
    )
    assert cand.status == "open" and cand.slot == "Helmet" and cand.item_name == "Alpha's Howl"
    assert cand.keep_runes and not cand.stale and cand.created_by == alice.id
    assert cand.result.stats["ColdResist"] == 74.0 and cand.result.stats["ChaosResist"] is None
    assert cand.result.info["advisor_delta"] == {"u": 0.03, "ehp": 0.08}
    assert cand.checks  # judged from the stored stats
    assert [c.id for c in planner.list_candidates(conn, plan.id)] == [cand.id]
    for bad in (
        {"stats": {}},
        {"stats": {"x": float("nan")}},
        {"stats": {"x": True}},
        {"stats": {"x": "1"}},
        {"label": ""},
        {"item_text": ""},
        {"slot": ""},
        {"delta": []},
    ):
        kwargs: dict[str, Any] = {
            "slot": "Helmet",
            "item_text": "T",
            "stats": stats,
            "delta": None,
            "label": "L",
            **bad,
        }
        with pytest.raises(ValueError):
            planner.keep_candidate_from_stored(conn, plan.id, alice, **kwargs)
    with pytest.raises(PermissionError):
        planner.keep_candidate_from_stored(
            conn, plan.id, bob, slot="Helmet", item_text="T", stats=stats, label="L"
        )
    empty = planner.create_plan(conn, league_id=_league(conn), user=alice, title="Empty")
    with pytest.raises(KeyError):
        planner.keep_candidate_from_stored(
            conn, empty.id, alice, slot="Helmet", item_text="T", stats=stats, label="L"
        )
    assert len(planner.list_candidates(conn, plan.id)) == 1


def test_keep_candidate_from_stored_mods_and_snapshot_guard(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    stats: dict[str, float | None] = {"ColdResist": 74.0, "TotalEHP": 66_000.0}
    snapshot_id = planner.get_plan(conn, plan.id).current_snapshot_id
    cand = planner.keep_candidate_from_stored(
        conn,
        plan.id,
        alice,
        slot="Jewel 5",
        item_text="Rarity: UNIQUE\nGreater Aegis",
        stats=stats,
        label="Greater Aegis",
        custom_mods=["+21% to Cold Resistance", "  ", "10% increased Life"],
        base_snapshot_id=snapshot_id,
    )
    assert cand.custom_mods == ["+21% to Cold Resistance", "10% increased Life"]
    assert cand.base_snapshot_id == snapshot_id
    with pytest.raises(ValueError, match="custom_mods"):
        planner.keep_candidate_from_stored(
            conn,
            plan.id,
            alice,
            slot="S",
            item_text="T",
            stats=stats,
            label="L",
            custom_mods=["two\nlines"],
        )
    # numbers measured on an older snapshot are refused (the build moved on)
    with pytest.raises(planner.SnapshotChanged):
        planner.keep_candidate_from_stored(
            conn,
            plan.id,
            alice,
            slot="S",
            item_text="T",
            stats=stats,
            label="L",
            base_snapshot_id=(snapshot_id or 0) + 99,
        )
    assert len(planner.list_candidates(conn, plan.id)) == 1


def test_clear_goal(conn: sqlite3.Connection) -> None:
    engine = FakeEngine()
    plan = _plan(conn, engine)
    alice = _user(conn, "alice")
    g = planner.import_snapshot(conn, engine, plan.id, alice, code=CODE, role="goal")
    planner.update_plan(conn, plan.id, alice, goal_text="Kill Uul-Netol")
    plan = planner.get_plan(conn, plan.id)
    assert plan.goal_snapshot_id == g.id

    plan = planner.clear_goal(conn, plan.id, alice)
    assert plan.goal_snapshot_id is None
    assert plan.goal_text == "Kill Uul-Netol"  # the goal text stays
    assert planner.get_snapshot(conn, g.id).role == "goal"  # snapshot stays stored

    with pytest.raises(PermissionError):  # non-owner refused, like update_plan
        planner.clear_goal(conn, plan.id, _user(conn, "bob"))


# --------------------------------------------------------------------------- step edits (B2)

PLAN_XML = (Path(__file__).parent / "fixtures" / "pob" / "planner_build.xml").read_text()
GEM_XML = (
    '<Gem nameSpec="Time Snap" gemId="Metadata/Items/Gem/SkillGemAscendancyTimeSnap"'
    ' level="21" quality="20"/>'
)
GEM_EDIT = {
    "gems": [
        {
            "group": 0,
            "anchor": "Time Snap",
            "replace": "Time Snap",
            "gem_xml": GEM_XML,
        }
    ]
}
ATTR_EDIT = {"attributes": {"3025": "dex"}}
NEW_NODE = 51053  # not in planner_build.xml: taking a node the build has is no change
TREE_EDIT = {"tree": {"alloc": [NEW_NODE], "dealloc": []}}


class RecordingEngine(FakeEngine):
    """FakeEngine that records the XML and the tree kwarg of every call.

    ``reject_from_call`` (1-based) makes every call from that index on fail: used to test
    that an edit which no longer applies leaves the earlier steps' numbers alone.
    """

    reject_from_call: int = 99

    def __init__(self) -> None:
        super().__init__()
        self.xmls: list[str] = []
        self.trees: list[dict | None] = []
        self.calls_seen = 0

    def evaluate(
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
    ) -> EvalResult:
        self.xmls.append(pob_xml)
        self.trees.append(tree)
        self.calls_seen += 1
        if self.calls_seen >= self.reject_from_call:
            raise EngineInputError("attribute node 3025 is not allocated in the active spec")
        return super().evaluate(pob_xml, swaps, custom_mods)


def _edit_plan(
    conn: sqlite3.Connection, engine: FakeEngine
) -> tuple[planner.Plan, User, list[planner.Step]]:
    plan = planner.create_plan(conn, league_id=_league(conn), user=_user(conn, "alice"), title="E")
    planner.import_snapshot(
        conn, engine, plan.id, _user(conn, "alice"), xml=PLAN_XML, role="current"
    )
    return plan, _user(conn, "alice"), planner.get_steps(conn, plan.id)


def test_step_gem_edit_reaches_engine(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    steps = planner.set_steps(
        conn, engine, plan.id, alice, [{"title": "G", "kind": "gem", "edits": GEM_EDIT}]
    )
    assert not steps[0].stale and steps[0].expected is not None
    assert steps[0].edits == {"gems": GEM_EDIT["gems"], "attributes": {}}
    xml = engine.xmls[-1]
    assert 'level="21"' in xml  # the gem edit was spliced into the evaluated XML
    assert engine.trees[-1] is None


def test_step_attribute_edit(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    steps = planner.set_steps(
        conn, engine, plan.id, alice, [{"title": "A", "kind": "tree", "edits": ATTR_EDIT}]
    )
    assert not steps[0].stale
    assert steps[0].edits == {"gems": [], "attributes": {"3025": "dex"}}
    assert attribute_nodes(PLAN_XML)[3025] == "str"
    assert attribute_nodes(engine.xmls[-1])[3025] == "dex"


def test_step_tree_edit_passes_tree_kwarg(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    steps = planner.set_steps(
        conn, engine, plan.id, alice, [{"title": "T", "kind": "tree", "edits": TREE_EDIT}]
    )
    assert not steps[0].stale
    assert engine.trees[-1] == {"alloc": [NEW_NODE], "dealloc": []}
    # the XML itself carries no splice: the tree goes to the engine as a tree edit
    assert engine.xmls[-1] == PLAN_XML


def test_step_without_edits_no_tree_kwarg(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    steps = planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [{"title": "W", "kind": "gear", "slot": "Weapon 2", "item_text": "W"}],
    )
    assert not steps[0].stale
    assert engine.trees[-1] is None
    assert engine.xmls[-1] == PLAN_XML


def test_two_edits_fold_and_earlier_numbers_kept(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    steps = planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [
            {"title": "A", "kind": "tree", "edits": ATTR_EDIT},
            {"title": "T", "kind": "tree", "edits": TREE_EDIT},
        ],
    )
    assert all(not s.stale for s in steps)
    assert steps[0].expected is not None and steps[1].expected is not None
    # both edits applied to the snapshot XML in the second call, tree kwarg only for the second
    xml = engine.xmls[-1]
    assert 'strNodes="3025' not in xml
    assert engine.trees[-1] == {"alloc": [NEW_NODE], "dealloc": []}
    assert engine.trees[0] is None


def test_edit_that_no_longer_applies_marks_later_steps_stale(
    conn: sqlite3.Connection,
) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    gone = {"attributes": {"999999": "int"}}  # valid shape, but no such node in this build
    steps = planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [
            {"title": "First", "kind": "tree", "edits": ATTR_EDIT},
            {"title": "Gone", "kind": "tree", "edits": gone},
            {"title": "Later", "kind": "gear", "slot": "Ring 1", "item_text": "ring"},
        ],
    )
    assert not steps[0].stale and steps[0].expected is not None
    for step in steps[1:]:
        assert step.stale and step.expected is None
        assert step.stale_reason and "999999" in step.stale_reason


def test_engine_rejecting_an_edit_keeps_the_earlier_steps(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    engine.reject_from_call = engine.calls_seen + 2
    steps = planner.set_steps(
        conn,
        engine,
        plan.id,
        alice,
        [
            {"title": "First", "kind": "tree", "edits": ATTR_EDIT},
            {"title": "Second", "kind": "tree", "edits": {"tree": {"alloc": [5]}}},
        ],
    )
    assert not steps[0].stale
    assert steps[1].stale and "PoB rejected the input" in (steps[1].stale_reason or "")


def test_bought_step_already_in_the_new_build(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    edits = {**GEM_EDIT, "tree": {"dealloc": [3025, 999999]}}
    step = {"title": "S", "kind": "gem", "status": "bought", "edits": edits}
    done_xml = apply_edits(PLAN_XML, BuildEdits.from_json(GEM_EDIT))
    planner.import_snapshot(conn, engine, plan.id, alice, xml=done_xml, role="current")
    steps = planner.set_steps(conn, engine, plan.id, alice, [step])
    assert not steps[0].stale
    assert engine.xmls[-1] == done_xml  # the gem is not put in a second time
    assert engine.trees[-1] == {"alloc": [], "dealloc": [3025]}  # 999999 is gone already


def test_gem_edits_chain_over_steps(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)

    def swap(old: str, new: str) -> dict[str, Any]:
        xml = f'<Gem nameSpec="{new}" gemId="Metadata/{new}"/>'
        gem = {"group": 0, "anchor": "Time Snap", "replace": old, "gem_xml": xml}
        return {"title": new, "kind": "gem", "edits": {"gems": [gem]}}

    steps = planner.set_steps(
        conn, engine, plan.id, alice, [swap("Second Wind III", "B"), swap("B", "C")]
    )
    assert not any(s.stale for s in steps)
    names = [g.name for g in skill_groups(engine.xmls[-1])[0].gems]
    assert "C" in names and "B" not in names and "Second Wind III" not in names


def test_update_step_title_keeps_edits(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    steps = planner.set_steps(
        conn, engine, plan.id, alice, [{"title": "G", "kind": "gem", "edits": GEM_EDIT}]
    )
    updated = planner.update_step(conn, engine, plan.id, steps[0].id, alice, title="Renamed")
    assert updated.title == "Renamed"
    assert updated.edits == steps[0].edits


def test_update_step_edits_none_clears(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    steps = planner.set_steps(
        conn, engine, plan.id, alice, [{"title": "G", "kind": "gem", "edits": GEM_EDIT}]
    )
    cleared = planner.update_step(conn, engine, plan.id, steps[0].id, alice, edits=None)
    assert cleared.edits is None
    raw = conn.execute(
        "SELECT edits_json FROM planner_steps WHERE id = ?", (cleared.id,)
    ).fetchone()
    assert raw["edits_json"] is None


def test_invalid_edits_valueerror(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    with pytest.raises(ValueError, match=r"step\.edits"):
        planner.add_step(conn, engine, plan.id, alice, {"title": "X", "kind": "gem", "edits": 5})
    with pytest.raises(ValueError, match=r"step\.edits"):
        planner.add_step(
            conn,
            engine,
            plan.id,
            alice,
            {"title": "X", "kind": "gem", "edits": {"gems": [{"group": 0}]}},
        )
    with pytest.raises(ValueError, match=r"step\.edits"):
        planner.add_step(
            conn, engine, plan.id, alice, {"title": "X", "kind": "gem", "edits": {"tree": [1]}}
        )
    with pytest.raises(ValueError, match=r"step\.edits"):
        planner.add_step(
            conn, engine, plan.id, alice, {"title": "X", "kind": "gem", "edits": {"gems": ["nope"]}}
        )


def test_edits_change_the_fingerprint(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    steps = planner.set_steps(
        conn, engine, plan.id, alice, [{"title": "G", "kind": "gem", "edits": GEM_EDIT}]
    )
    before = planner._fingerprint(steps)
    planner.update_step(conn, engine, plan.id, steps[0].id, alice, edits=TREE_EDIT)
    after = planner._fingerprint(planner.get_steps(conn, plan.id))
    assert before != after
    assert after[0][-1] is not None and "alloc" in after[0][-1]


# --------------------------------------------------------------------------- keep_runes, add_steps

HELM = {"title": "Helm", "kind": "gear", "slot": "Helmet", "item_text": "Helm text"}


def _last_swaps(engine: FakeEngine) -> list[Swap]:
    return engine.calls[-1][1]


def test_keep_runes_round_trip_and_reaches_the_engine(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    steps = planner.set_steps(conn, engine, plan.id, alice, [{**HELM, "keep_runes": True}])
    assert steps[0].keep_runes is True
    assert planner.get_steps(conn, plan.id)[0].keep_runes is True
    assert _last_swaps(engine) == [Swap("Helmet", "Helm text", keep_runes=True)]


def test_a_step_without_the_flag_gives_todays_swap(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    steps = planner.set_steps(conn, engine, plan.id, alice, [HELM])
    assert steps[0].keep_runes is False
    assert _last_swaps(engine) == [Swap("Helmet", "Helm text")]  # keep_runes defaults to False


def test_keep_runes_must_be_a_boolean(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    with pytest.raises(ValueError, match=r"steps\[0\]\.keep_runes"):
        planner.set_steps(conn, engine, plan.id, alice, [{**HELM, "keep_runes": "yes"}])
    with pytest.raises(ValueError, match=r"step\.keep_runes"):
        planner.add_step(conn, None, plan.id, alice, {**HELM, "keep_runes": 1}, recalc=False)
    assert planner.get_steps(conn, plan.id) == []


def test_update_keeps_the_flag_unless_a_new_item_comes(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    [step] = planner.set_steps(conn, engine, plan.id, alice, [{**HELM, "keep_runes": True}])

    def flag(**fields: Any) -> bool:
        return planner.update_step(conn, engine, plan.id, step.id, alice, **fields).keep_runes

    assert flag(title="Renamed") is True  # other fields: kept
    assert flag(item_text="Helm text") is True  # the same item text is not a new item
    assert flag(item_text="Other helm", keep_runes=True) is True  # explicit flag wins
    assert flag(item_text="Third helm") is False  # a pasted item has its own runes
    assert flag(keep_runes=True) is True  # explicit change without a new item
    assert flag(keep_runes=False) is False
    assert flag(keep_runes=True, title="Again") is True


def test_the_flag_is_part_of_what_numbers_depend_on(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    [step] = planner.set_steps(conn, engine, plan.id, alice, [HELM])
    before = planner._fingerprint([step])
    after = planner._fingerprint(
        [planner.update_step(conn, engine, plan.id, step.id, alice, keep_runes=True)]
    )
    assert before != after


def test_add_steps_appends_in_order_without_an_engine(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    planner.set_steps(conn, engine, plan.id, alice, [{"title": "First", "kind": "gear"}])
    calls = len(engine.calls)
    added = planner.add_steps(
        conn,
        plan.id,
        alice,
        [{**HELM, "keep_runes": True}, {"title": "Tree", "kind": "tree", "edits": TREE_EDIT}],
    )
    assert [s.title for s in added] == ["Helm", "Tree"]
    assert [s.position for s in planner.get_steps(conn, plan.id)] == [1, 2, 3]
    assert all(s.stale and s.stale_reason == planner.STEP_NOT_CALCULATED for s in added)
    assert added[0].keep_runes is True
    assert added[1].edits == TREE_EDIT
    assert len(engine.calls) == calls  # nothing was calculated


def test_add_steps_is_all_or_nothing(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    with pytest.raises(ValueError, match=r"steps\[1\]\.kind"):
        planner.add_steps(conn, plan.id, alice, [HELM, {"title": "Bad", "kind": "nope"}])
    assert planner.get_steps(conn, plan.id) == []
    filler = [{"title": f"S{i}", "kind": "other"} for i in range(planner.MAX_STEPS - 1)]
    planner.add_steps(conn, plan.id, alice, filler)
    with pytest.raises(ValueError, match="at most"):
        planner.add_steps(conn, plan.id, alice, [HELM, HELM])  # 2 more: one would fit
    assert len(planner.get_steps(conn, plan.id)) == planner.MAX_STEPS - 1


def test_add_steps_before_a_step_renumbers_and_marks_the_later_ones_stale(
    conn: sqlite3.Connection,
) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    planner.add_steps(
        conn,
        plan.id,
        alice,
        [{"title": "A", "kind": "other"}, {"title": "B", "kind": "other"}],
    )
    first, second = planner.get_steps(conn, plan.id)
    planner.recalc_steps(conn, engine, plan.id, alice) if hasattr(planner, "recalc_steps") else None
    added = planner.add_steps(
        conn,
        plan.id,
        alice,
        [{"title": "X", "kind": "other"}, {"title": "Y", "kind": "other"}],
        before=[second.id, second.id],
    )
    steps = planner.get_steps(conn, plan.id)
    assert [s.title for s in steps] == ["A", "X", "Y", "B"]
    assert [s.position for s in steps] == [1, 2, 3, 4]
    assert [s.id for s in added] == [steps[1].id, steps[2].id]
    assert steps[3].stale and steps[3].stale_reason == planner.REASON_STEPS_BEFORE
    assert steps[1].stale_reason == planner.STEP_NOT_CALCULATED
    assert first.id == steps[0].id
    with pytest.raises(LookupError):
        planner.add_steps(conn, plan.id, alice, [HELM], before=[99999])
    assert len(planner.get_steps(conn, plan.id)) == 4  # nothing was written


def test_add_steps_fills_several_holes_at_once(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)

    def other(title: str) -> dict[str, Any]:
        return {"title": title, "kind": "other"}

    b, d = planner.add_steps(conn, plan.id, alice, [other("B"), other("D")])
    places = [b.id, d.id, None]
    planner.add_steps(conn, plan.id, alice, [other("A"), other("C"), other("E")], before=places)
    steps = planner.get_steps(conn, plan.id)
    assert [s.title for s in steps] == ["A", "B", "C", "D", "E"]
    assert [s.position for s in steps] == [1, 2, 3, 4, 5]
    with pytest.raises(ValueError, match="one place per step"):
        planner.add_steps(conn, plan.id, alice, [other("X")], before=[b.id, None])
    many = [other("X")] * (planner.MAX_STEPS - 4)
    with pytest.raises(ValueError):  # the limit holds in the middle too
        planner.add_steps(conn, plan.id, alice, many, before=[b.id] * len(many))
    assert len(planner.get_steps(conn, plan.id)) == 5


def test_add_steps_needs_the_owner(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, _alice, _ = _edit_plan(conn, engine)
    with pytest.raises(PermissionError):
        planner.add_steps(conn, plan.id, _user(conn, "bob"), [HELM])
    assert planner.get_steps(conn, plan.id) == []


def _tree_step(sid: int, status: str, **tree: list[int]) -> planner.Step:
    edits = {"tree": {"alloc": tree.get("alloc", []), "dealloc": tree.get("dealloc", [])}}
    return planner.Step(
        id=sid,
        plan_id=1,
        position=sid,
        title="T",
        kind="tree",
        slot=None,
        detail="",
        item_text=None,
        custom_mods=[],
        trade_url=None,
        est_cost=None,
        status=status,
        expected=None,
        base_snapshot_id=None,
        updated_at="",
        edits=edits,
    )


@pytest.mark.parametrize("status", ["planned", "bought"])
def test_a_later_step_drops_a_node_an_earlier_open_step_takes(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """The build does not have the node: taking and dropping it leaves it alone, also when the
    dropping step is already bought."""
    monkeypatch.setattr(planner, "allocated_nodes", lambda _xml: {1})
    first = planner._step_change(_tree_step(1, "planned", alloc=[7]), "<x/>", Change())
    second = planner._step_change(_tree_step(2, status, dealloc=[7]), "<x/>", first)
    assert planner.merge(first, second).tree is None


def test_a_node_the_build_has_already_is_dropped_by_a_later_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first step is in the re-imported build: its node is there, so the drop is real. A
    node that was dropped before can still be taken back."""
    monkeypatch.setattr(planner, "allocated_nodes", lambda _xml: {7})
    first = planner._step_change(_tree_step(1, "bought", alloc=[7]), "<x/>", Change())
    second = planner._step_change(_tree_step(2, "planned", dealloc=[7]), "<x/>", first)
    both = planner.merge(first, second)
    assert both.tree == {"alloc": [], "dealloc": [7]}
    third = planner._step_change(_tree_step(3, "planned", alloc=[7]), "<x/>", both)
    assert planner.merge(both, third).tree is None


def test_another_slot_does_not_keep_the_runes(conn: sqlite3.Connection) -> None:
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    step = planner.add_steps(conn, plan.id, alice, [{**HELM, "keep_runes": True}])[0]
    same = planner.update_step(conn, engine, plan.id, step.id, alice, slot="Helmet", title="H")
    assert same.keep_runes is True
    assert (
        planner.update_step(conn, engine, plan.id, step.id, alice, slot="Gloves").keep_runes
        is False
    )


def test_a_rename_in_the_form_keeps_the_runes(conn: sqlite3.Connection) -> None:
    """The form sends the item text stripped: that is not another item."""
    engine = RecordingEngine()
    plan, alice, _ = _edit_plan(conn, engine)
    raw = {**HELM, "item_text": "Helm\r\ntext\n", "keep_runes": True}
    step = planner.add_steps(conn, plan.id, alice, [raw])[0]
    same = planner.update_step(
        conn, engine, plan.id, step.id, alice, title="New", item_text="Helm\ntext"
    )
    assert same.keep_runes is True


def test_a_path_in_the_engines_message_never_reaches_the_reason() -> None:
    text = planner._safe_input_reason(EngineInputError("bad gem in /home/someone/pob/x.lua"))
    assert "/home" not in text and "<path>" in text


def test_a_gap_whose_value_is_missing_counts_as_unchanged() -> None:
    """Only a number can close a gap: without one the route must not take it for closed."""
    from types import SimpleNamespace

    from poe2gp import planner_combos as pc

    gap = {
        "key": "attr:Int",
        "label": "Intelligence",
        "kind": "attr",
        "stat": "Int",
        "deficit": 8.0,
    }
    builder = SimpleNamespace(open_gaps=[gap], targets=[])
    moves = pc._RouteBuilder._gap_moves(builder, {"ReqInt": 60.0})  # type: ignore[arg-type]
    assert moves == {"Intelligence": 0.0}
