"""Build planner domain: plans, PoB snapshots, steps, candidates, targets.

SQLite tables from ``migrations/022_build_planner.sql``. The PoB engine is injected
(``pob_engine.types.Engine`` protocol), so tests and the CLI can use a fake.

Snapshot JSON layout (documented here because the schema has no sockets column):
``stats_json``/``sources_json``/``info_json`` hold their dicts directly; ``slots_json``
holds ``{"items": {slot: name}, "sockets": {slot: {"count": n, "runes": [...]}}}`` —
the engine's ``sockets`` dict lives under the ``sockets`` key of ``slots_json``.

Every write takes an ``auth.User`` (``.id`` / ``.is_admin``) and raises
``PermissionError`` unless the user owns the plan or is an admin (crafts.py pattern).
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from . import db, kb, planner_checks
from .planner_options import Change, merge
from .pob_engine.codec import code_to_xml, xml_to_code
from .pob_engine.types import (
    MAX_CODE_CHARS,
    MAX_CUSTOM_MOD_CHARS,
    MAX_CUSTOM_MODS,
    MAX_ITEM_TEXT,
    MAX_SWAPS,
    Engine,
    EngineBusy,
    EngineError,
    EngineInputError,
    EngineUnavailable,
    EvalResult,
    Swap,
)
from .pob_engine.xmledit import (
    MAX_ATTR_NODES,
    MAX_GEM_EDITS,
    BuildEdits,
    allocated_nodes,
    apply_edits,
)
from .pob_engine.xmlswap import validate_tree

log = logging.getLogger(__name__)

ROLES = ("current", "goal", "history")
SOURCES = ("pobb", "code", "bought", "cli")
STEP_KINDS = ("gear", "jewel", "tree", "gem", "other")
STEP_STATUSES = ("planned", "next", "bought", "done", "skipped")
# steps whose item/custom mods still count for the cumulative expectation
OPEN_STEP_STATUSES = ("planned", "next", "bought")
CANDIDATE_STATUSES = ("open", "bought", "discarded")

# input limits (domain-level validation; the web/CLI layers add their own)
MAX_STEPS = 30  # steps per plan
MAX_TITLE = 200
MAX_SLOT = 100
MAX_DETAIL = 4000
MAX_TRADE_URL = 2000
MAX_EST_COST = 60
MAX_GOAL_TEXT = 10_000
MAX_LABEL = 200
MAX_URL = 2000
MAX_CHAR_NAME = 200
MAX_COST_DIV = 100_000.0  # sanity bound for a step price / budget in divines
CARRY_NO_DAMAGE = "the carry build shows no damage in PoB; set its main skill / Full DPS list"


def _clean(obj: Any) -> Any:
    """Recursively map non-finite floats (inf/nan, i.e. "infinite" in PoB) to None."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    return obj


def _dumps(obj: Any) -> str:
    """JSON for storage: never NaN/Infinity (``allow_nan=False`` is the guard)."""
    return json.dumps(_clean(obj), ensure_ascii=False, allow_nan=False)


def _check_text(value: Any, name: str, max_len: int, *, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be text")
    if len(value) > max_len:
        raise ValueError(f"{name} must be at most {max_len} characters")
    if not allow_empty and not value.strip():
        raise ValueError(f"{name} must not be empty")
    return value


def _check_url(value: Any, name: str, max_len: int) -> str | None:
    """None/empty -> None; otherwise http(s) text up to ``max_len``."""
    if value is None or value == "":
        return None
    text = _check_text(value, name, max_len)
    if not text.lower().startswith(("http://", "https://")):
        raise ValueError(f"{name} must be an http(s) URL")
    return text


# --------------------------------------------------------------------------- dataclasses


@dataclass
class Target:
    id: int
    plan_id: int
    stat: str
    op: str  # ">=" | "<="
    value: float
    label: str = ""


@dataclass
class Snapshot:
    id: int
    plan_id: int
    role: str
    source: str
    label: str
    pob_url: str | None
    pob_code: str
    stats: dict[str, float | None]
    sources: dict[str, list[tuple[str, float]]]
    slots: dict[str, str]
    sockets: dict[str, dict]
    info: dict[str, str]
    created_by: int
    created_at: str

    @property
    def xml(self) -> str:
        """Decode the stored PoB code on demand."""
        return code_to_xml(self.pob_code)


@dataclass
class Step:
    id: int
    plan_id: int
    position: int
    title: str
    kind: str
    slot: str | None
    detail: str
    item_text: str | None
    custom_mods: list[str]
    trade_url: str | None
    est_cost: str | None
    status: str
    expected: dict[str, float | None] | None
    base_snapshot_id: int | None
    updated_at: str
    stale: bool = False
    stale_reason: str | None = None  # why the last recalculation left it stale
    cost_div: float | None = None  # owner-set price in divines; None = unknown
    # gem/attribute/tree edits ({gems, attributes, tree}, every key optional); None = none
    edits: dict[str, Any] | None = None
    # the worn item's runes move to this step's item (as in the market option it came from)
    keep_runes: bool = False


@dataclass
class Candidate:
    id: int
    plan_id: int
    step_id: int | None
    slot: str
    item_text: str
    item_name: str
    result: EvalResult
    checks: list[dict[str, Any]]
    base_snapshot_id: int
    status: str
    created_by: int
    created_at: str
    keep_runes: bool = False
    custom_mods: list[str] = field(default_factory=list)
    stale: bool = False


@dataclass
class Plan:
    id: int
    league_id: int
    user_id: int
    title: str
    char_name: str
    goal_text: str
    overcap_warn: int
    current_snapshot_id: int | None
    goal_snapshot_id: int | None
    created_at: str
    updated_at: str
    budget_div: float | None = None  # advisor budget filter (divines); None = no limit
    carry_label: str | None = None  # linked carry build (support plans); None = none
    carry_imported_at: str | None = None
    # PoB config options (e.g. "companionInPresence") the owner confirmed hold for the build;
    # the advisor assumes every other default-ON option is off (spec planner-visuals V-9/V-10)
    confirmed_conditions: list[str] = field(default_factory=list)

    @property
    def has_carry(self) -> bool:
        return self.carry_label is not None


# --------------------------------------------------------------------------- row mapping


def _slots_json(slots: dict[str, str], sockets: dict[str, dict]) -> str:
    return _dumps({"items": slots, "sockets": sockets})


def _read_slots(raw: str | None) -> tuple[dict[str, str], dict[str, dict]]:
    data = json.loads(raw) if raw else {}
    items = data.get("items") or {}
    sockets = data.get("sockets") or {}
    return {str(k): str(v) for k, v in items.items()}, {str(k): v for k, v in sockets.items()}


def _snapshot(row: sqlite3.Row) -> Snapshot:
    slots, sockets = _read_slots(row["slots_json"])
    return Snapshot(
        id=int(row["id"]),
        plan_id=int(row["plan_id"]),
        role=str(row["role"]),
        source=str(row["source"]),
        label=str(row["label"]),
        pob_url=row["pob_url"],
        pob_code=str(row["pob_code"]),
        stats=json.loads(row["stats_json"]),
        sources={
            k: [(str(a), float(b)) for a, b in v]
            for k, v in json.loads(row["sources_json"]).items()
        },
        slots=slots,
        sockets=sockets,
        info=json.loads(row["info_json"]),
        created_by=int(row["created_by"]),
        created_at=str(row["created_at"]),
    )


def _read_conditions(raw: str | None) -> list[str]:
    try:
        data = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [str(v) for v in data] if isinstance(data, list) else []


def _plan(row: sqlite3.Row) -> Plan:
    return Plan(
        id=int(row["id"]),
        league_id=int(row["league_id"]),
        user_id=int(row["user_id"]),
        title=str(row["title"]),
        char_name=str(row["char_name"]),
        goal_text=str(row["goal_text"]),
        overcap_warn=int(row["overcap_warn"]),
        current_snapshot_id=row["current_snapshot_id"],
        goal_snapshot_id=row["goal_snapshot_id"],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        budget_div=None if row["budget_div"] is None else float(row["budget_div"]),
        carry_label=row["carry_label"] if row["carry_snapshot"] else None,
        carry_imported_at=row["carry_imported_at"] if row["carry_snapshot"] else None,
        confirmed_conditions=_read_conditions(row["confirmed_conditions"]),
    )


def _target(row: sqlite3.Row) -> Target:
    return Target(
        id=int(row["id"]),
        plan_id=int(row["plan_id"]),
        stat=str(row["stat"]),
        op=str(row["op"]),
        value=float(row["value"]),
        label=str(row["label"]),
    )


def _step(row: sqlite3.Row, plan: Plan) -> Step:
    mods = row["custom_mods"]
    return Step(
        id=int(row["id"]),
        plan_id=int(row["plan_id"]),
        position=int(row["position"]),
        title=str(row["title"]),
        kind=str(row["kind"]),
        slot=row["slot"],
        detail=str(row["detail"]),
        item_text=row["item_text"],
        custom_mods=[m for m in (mods or "").splitlines() if m.strip()],
        trade_url=row["trade_url"],
        est_cost=row["est_cost"],
        status=str(row["status"]),
        expected=json.loads(row["expected_json"]) if row["expected_json"] else None,
        base_snapshot_id=row["base_snapshot_id"],
        updated_at=str(row["updated_at"]),
        stale=_is_stale(row["base_snapshot_id"], plan),
        stale_reason=row["stale_reason"] if _is_stale(row["base_snapshot_id"], plan) else None,
        cost_div=None if row["cost_div"] is None else float(row["cost_div"]),
        edits=json.loads(row["edits_json"]) if row["edits_json"] else None,
        keep_runes=bool(row["keep_runes"]),
    )


def _is_stale(base_snapshot_id: Any, plan: Plan) -> bool:
    # None = never calculated against the current snapshot (or recalc failed): stale.
    return base_snapshot_id is None or int(base_snapshot_id) != plan.current_snapshot_id


def _candidate(row: sqlite3.Row, plan: Plan) -> Candidate:
    result = EvalResult(**json.loads(row["result_json"]))
    return Candidate(
        id=int(row["id"]),
        plan_id=int(row["plan_id"]),
        step_id=row["step_id"],
        slot=str(row["slot"]),
        item_text=str(row["item_text"]),
        item_name=str(row["item_name"]),
        result=result,
        checks=json.loads(row["checks_json"]),
        base_snapshot_id=int(row["base_snapshot_id"]),
        status=str(row["status"]),
        keep_runes=bool(row["keep_runes"]),
        custom_mods=[m for m in (row["custom_mods"] or "").splitlines() if m.strip()],
        created_by=int(row["created_by"]),
        created_at=str(row["created_at"]),
        stale=_is_stale(row["base_snapshot_id"], plan),
    )


# --------------------------------------------------------------------------- access


@dataclass
class _User:
    """What the planner needs from ``auth.User`` (duck-typed for tests/CLI)."""

    id: int
    is_admin: bool


def _require_owner(conn: sqlite3.Connection, plan_id: int, user: _User) -> Plan:
    row = conn.execute("SELECT * FROM planner_plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        raise KeyError(f"plan {plan_id} not found")
    plan = _plan(row)
    if not user.is_admin and plan.user_id != user.id:
        raise PermissionError(f"user {user.id} does not own plan {plan_id}")
    return plan


def _touch(conn: sqlite3.Connection, plan_id: int) -> None:
    conn.execute("UPDATE planner_plans SET updated_at = ? WHERE id = ?", (kb.now_iso(), plan_id))


def get_plan(conn: sqlite3.Connection, plan_id: int) -> Plan:
    row = conn.execute("SELECT * FROM planner_plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        raise KeyError(f"plan {plan_id} not found")
    return _plan(row)


def create_plan(
    conn: sqlite3.Connection,
    *,
    league_id: int,
    user: _User,
    title: str,
    char_name: str = "",
    goal_text: str = "",
    overcap_warn: int = 10,
) -> Plan:
    title = _check_text(title, "title", MAX_TITLE, allow_empty=False).strip()
    _check_text(char_name, "char_name", MAX_CHAR_NAME)
    _check_text(goal_text, "goal_text", MAX_GOAL_TEXT)
    if isinstance(overcap_warn, bool) or not 0 <= overcap_warn <= 100:
        raise ValueError("overcap_warn must be 0..100")
    now = kb.now_iso()
    with db.transaction(conn):
        cur = conn.execute(
            """INSERT INTO planner_plans
                   (league_id, user_id, title, char_name, goal_text, overcap_warn,
                    created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (league_id, user.id, title, char_name, goal_text, overcap_warn, now, now),
        )
        plan_id = int(cur.lastrowid or 0)
    log.info("planner plan %s created by user %s in league %s", plan_id, user.id, league_id)
    return get_plan(conn, plan_id)


def list_plans(
    conn: sqlite3.Connection, league_id: int, *, user_id: int | None = None
) -> list[Plan]:
    """Plans of a league, newest updated first; ``user_id`` filters to one member."""
    sql = "SELECT * FROM planner_plans WHERE league_id = ?"
    args: list[Any] = [league_id]
    if user_id is not None:
        sql += " AND user_id = ?"
        args.append(user_id)
    sql += " ORDER BY updated_at DESC, id DESC"
    return [_plan(r) for r in conn.execute(sql, args).fetchall()]


def update_plan(
    conn: sqlite3.Connection,
    plan_id: int,
    user: _User,
    *,
    title: str | None = None,
    char_name: str | None = None,
    goal_text: str | None = None,
    overcap_warn: int | None = None,
) -> Plan:
    _require_owner(conn, plan_id, user)
    if title is not None:
        _check_text(title, "title", MAX_TITLE, allow_empty=False)
    if char_name is not None:
        _check_text(char_name, "char_name", MAX_CHAR_NAME)
    if goal_text is not None:
        _check_text(goal_text, "goal_text", MAX_GOAL_TEXT)
    if overcap_warn is not None and (
        isinstance(overcap_warn, bool) or not 0 <= overcap_warn <= 100
    ):
        raise ValueError("overcap_warn must be 0..100")
    with db.transaction(conn):
        if title is not None:
            conn.execute(
                "UPDATE planner_plans SET title = ? WHERE id = ?", (title.strip(), plan_id)
            )
        if char_name is not None:
            conn.execute(
                "UPDATE planner_plans SET char_name = ? WHERE id = ?", (char_name, plan_id)
            )
        if goal_text is not None:
            conn.execute(
                "UPDATE planner_plans SET goal_text = ? WHERE id = ?", (goal_text, plan_id)
            )
        if overcap_warn is not None:
            conn.execute(
                "UPDATE planner_plans SET overcap_warn = ? WHERE id = ?", (overcap_warn, plan_id)
            )
        _touch(conn, plan_id)
    log.info("planner plan %s updated by user %s", plan_id, user.id)
    return get_plan(conn, plan_id)


def clear_goal(conn: sqlite3.Connection, plan_id: int, user: _User) -> Plan:
    """Detach the goal build; its snapshot stays stored with role 'goal'."""
    _require_owner(conn, plan_id, user)
    with db.transaction(conn):
        conn.execute("UPDATE planner_plans SET goal_snapshot_id = NULL WHERE id = ?", (plan_id,))
        _touch(conn, plan_id)
    log.info("planner plan %s goal cleared by user %s", plan_id, user.id)
    return get_plan(conn, plan_id)


def delete_plan(conn: sqlite3.Connection, plan_id: int, user: _User) -> None:
    """Delete a plan; snapshots/steps/candidates/targets cascade (T2)."""
    _require_owner(conn, plan_id, user)
    with db.transaction(conn):
        conn.execute("DELETE FROM planner_plans WHERE id = ?", (plan_id,))
    log.info("planner plan %s deleted by user %s", plan_id, user.id)


def set_budget(
    conn: sqlite3.Connection, plan_id: int, user: _User, budget_div: float | None
) -> Plan:
    """Set the advisor budget in divines (``None`` removes it). Owner only."""
    _require_owner(conn, plan_id, user)
    if budget_div is not None:
        if isinstance(budget_div, bool) or not isinstance(budget_div, int | float):
            raise ValueError("budget must be a number of divines")
        if not math.isfinite(budget_div) or not 0 <= budget_div <= MAX_COST_DIV:
            raise ValueError(f"budget must be 0..{MAX_COST_DIV:g} divines")
        budget_div = float(budget_div)
    with db.transaction(conn):
        conn.execute("UPDATE planner_plans SET budget_div = ? WHERE id = ?", (budget_div, plan_id))
        _touch(conn, plan_id)
    return get_plan(conn, plan_id)


_CONDITION_VAR = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
MAX_CONFIRMED_CONDITIONS = 20


def set_confirmed_conditions(
    conn: sqlite3.Connection, plan_id: int, user: _User, config_vars: Sequence[str]
) -> Plan:
    """Set the PoB config options the owner confirms hold for the build (a JSON list of
    variable names such as ``companionInPresence``; ``[]`` clears). Owner only.

    The advisor then scores with these options ON instead of assuming PoB's default-ON ones are
    off. Names are checked for shape only (the engine lists the valid ones); an unknown name is
    simply never matched.
    """
    _require_owner(conn, plan_id, user)
    if isinstance(config_vars, str) or not isinstance(config_vars, Sequence):
        raise ValueError("conditions must be a list of config option names")
    names: list[str] = []
    for name in config_vars:
        if not isinstance(name, str) or not _CONDITION_VAR.match(name):
            raise ValueError(f"invalid config option name {name!r}")
        if name not in names:
            names.append(name)
    if len(names) > MAX_CONFIRMED_CONDITIONS:
        raise ValueError(f"at most {MAX_CONFIRMED_CONDITIONS} conditions")
    with db.transaction(conn):
        conn.execute(
            "UPDATE planner_plans SET confirmed_conditions = ? WHERE id = ?",
            (_dumps(sorted(names)), plan_id),
        )
        _touch(conn, plan_id)
    return get_plan(conn, plan_id)


def link_carry(
    conn: sqlite3.Connection,
    engine: Engine,
    plan_id: int,
    user: _User,
    *,
    code: str,
    label: str = "",
) -> Plan:
    """Link (or re-import) the carry build of a support plan. Owner only.

    The carry is a PoB code (same limits as a snapshot). It must show damage in PoB
    (``DamageDPS`` > 0), else ValueError(``CARRY_NO_DAMAGE``). Nothing is stored on failure.
    """
    _require_owner(conn, plan_id, user)
    _check_text(label, "label", MAX_LABEL)
    _check_text(code, "code", MAX_CODE_CHARS, allow_empty=False)
    carry_xml = code_to_xml(code)
    stats = engine.evaluate(carry_xml).stats
    dps = stats.get("DamageDPS")
    if dps is None:
        dps = stats.get("FullDPS") or stats.get("CombinedDPS")
    if not isinstance(dps, int | float) or not dps > 0:
        raise ValueError(CARRY_NO_DAMAGE)
    with db.transaction(conn):
        conn.execute(
            "UPDATE planner_plans SET carry_snapshot = ?, carry_label = ?, "
            "carry_imported_at = ? WHERE id = ?",
            (code, label.strip() or "Carry", kb.now_iso(), plan_id),
        )
        _touch(conn, plan_id)
    log.info("planner plan %s: carry linked by user %s", plan_id, user.id)
    return get_plan(conn, plan_id)


def unlink_carry(conn: sqlite3.Connection, plan_id: int, user: _User) -> bool:
    """Remove the linked carry; True only if one was actually linked (so callers re-run the
    advisor only when something changed)."""
    _require_owner(conn, plan_id, user)
    with db.transaction(conn):
        cur = conn.execute(
            "UPDATE planner_plans SET carry_snapshot = NULL, carry_label = NULL, "
            "carry_imported_at = NULL WHERE id = ? AND carry_snapshot IS NOT NULL",
            (plan_id,),
        )
        removed = cur.rowcount > 0
        if removed:
            _touch(conn, plan_id)
    return removed


def get_carry_code(conn: sqlite3.Connection, plan_id: int) -> str | None:
    """The linked carry's PoB code (kept out of ``Plan``: it is large), or None."""
    row = conn.execute(
        "SELECT carry_snapshot FROM planner_plans WHERE id = ?", (plan_id,)
    ).fetchone()
    if row is None:
        raise KeyError(f"plan {plan_id} not found")
    return row["carry_snapshot"] or None


# --------------------------------------------------------------------------- snapshots


def get_snapshot(conn: sqlite3.Connection, snapshot_id: int) -> Snapshot:
    row = conn.execute("SELECT * FROM planner_snapshots WHERE id = ?", (snapshot_id,)).fetchone()
    if row is None:
        raise KeyError(f"snapshot {snapshot_id} not found")
    return _snapshot(row)


def get_current(conn: sqlite3.Connection, plan: Plan) -> Snapshot | None:
    if plan.current_snapshot_id is None:
        return None
    return get_snapshot(conn, plan.current_snapshot_id)


def get_goal(conn: sqlite3.Connection, plan: Plan) -> Snapshot | None:
    if plan.goal_snapshot_id is None:
        return None
    return get_snapshot(conn, plan.goal_snapshot_id)


def list_snapshots(conn: sqlite3.Connection, plan_id: int) -> list[Snapshot]:
    rows = conn.execute(
        "SELECT * FROM planner_snapshots WHERE plan_id = ? ORDER BY id", (plan_id,)
    ).fetchall()
    return [_snapshot(r) for r in rows]


def list_history(conn: sqlite3.Connection, plan_id: int) -> list[Snapshot]:
    """Current + history snapshots in time order; goal snapshots excluded."""
    rows = conn.execute(
        "SELECT * FROM planner_snapshots "
        "WHERE plan_id = ? AND role IN ('current','history') ORDER BY id",
        (plan_id,),
    ).fetchall()
    return [_snapshot(r) for r in rows]


def _insert_snapshot(
    conn: sqlite3.Connection,
    plan_id: int,
    *,
    role: str,
    source: str,
    label: str,
    pob_url: str | None,
    pob_code: str,
    result: EvalResult,
    user: _User,
) -> int:
    """Insert one snapshot row; the caller owns the transaction."""
    cur = conn.execute(
        """INSERT INTO planner_snapshots
               (plan_id, role, source, label, pob_url, pob_code,
                stats_json, sources_json, slots_json, info_json, created_by, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            plan_id,
            role,
            source,
            label,
            pob_url,
            pob_code,
            _dumps(result.stats),
            _dumps({k: [[a, b] for a, b in v] for k, v in result.sources.items()}),
            _slots_json(result.slots, result.sockets),
            _dumps(result.info),
            user.id,
            kb.now_iso(),
        ),
    )
    snapshot_id = int(cur.lastrowid or 0)
    _touch(conn, plan_id)
    return snapshot_id


def import_snapshot(
    conn: sqlite3.Connection,
    engine: Engine,
    plan_id: int,
    user: _User,
    *,
    code: str | None = None,
    xml: str | None = None,
    pob_url: str | None = None,
    role: str = "current",
    source: str = "code",
    label: str = "",
) -> Snapshot:
    """Decode a PoB code (or raw XML), evaluate it, store one snapshot.

    ``role='current'`` demotes the previous current snapshot to 'history' and points
    ``current_snapshot_id`` at the new one. Goals keep role 'goal' (several may
    exist); ``goal_snapshot_id`` points at the active one.
    """
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    if source not in SOURCES:
        raise ValueError(f"source must be one of {SOURCES}")
    if (code is None) == (xml is None):
        raise ValueError("import_snapshot needs exactly one of code= or xml=")
    _require_owner(conn, plan_id, user)
    _check_text(label, "label", MAX_LABEL)
    pob_url = _check_url(pob_url, "pob_url", MAX_URL)
    if code is not None:
        _check_text(code, "code", MAX_CODE_CHARS, allow_empty=False)
        pob_xml = code_to_xml(code)
        pob_code = code
    else:
        pob_xml = xml or ""
        pob_code = xml_to_code(pob_xml)
    result = engine.evaluate(pob_xml)  # no write transaction is open during the engine call
    with db.transaction(conn):
        snapshot_id = _insert_snapshot(
            conn,
            plan_id,
            role=role,
            source=source,
            label=label,
            pob_url=pob_url,
            pob_code=pob_code,
            result=result,
            user=user,
        )
        if role == "current":
            conn.execute(
                "UPDATE planner_snapshots SET role = 'history' "
                "WHERE plan_id = ? AND role = 'current' AND id != ?",
                (plan_id, snapshot_id),
            )
            conn.execute(
                "UPDATE planner_plans SET current_snapshot_id = ? WHERE id = ?",
                (snapshot_id, plan_id),
            )
        elif role == "goal":
            # several goals may exist, all keeping role 'goal'; the plan points
            # at the active one. 'history' is only for old 'current' snapshots.
            conn.execute(
                "UPDATE planner_plans SET goal_snapshot_id = ? WHERE id = ?", (snapshot_id, plan_id)
            )
    log.info("planner plan %s imported snapshot %s (%s)", plan_id, snapshot_id, role)
    return get_snapshot(conn, snapshot_id)


# --------------------------------------------------------------------------- candidates


def _clean_mods(raw: Any, name: str) -> list[str]:
    """Custom mod lines: list of text lines (or one multi-line text), blanks dropped."""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = raw.splitlines()
    if not isinstance(raw, Sequence):
        raise ValueError(f"{name} must be a list of lines")
    out: list[str] = []
    for i, line in enumerate(raw):
        if not isinstance(line, str):
            raise ValueError(f"{name}[{i}] must be text")
        if "\n" in line or "\r" in line:
            raise ValueError(f"{name}[{i}] must be a single line")
        if not line.strip():
            continue
        if len(line) > MAX_CUSTOM_MOD_CHARS:
            raise ValueError(f"{name}[{i}] must be at most {MAX_CUSTOM_MOD_CHARS} characters")
        out.append(line)
    if len(out) > MAX_CUSTOM_MODS:
        raise ValueError(f"{name}: at most {MAX_CUSTOM_MODS} lines")
    return out


def _candidate_checks(
    conn: sqlite3.Connection, plan: Plan, before: Snapshot, after: EvalResult, slot: str
) -> list[dict[str, Any]]:
    goal = get_goal(conn, plan) if plan.goal_snapshot_id else None
    targets = [
        {"stat": t.stat, "op": t.op, "value": t.value, "label": t.label}
        for t in active_targets(conn, plan)
    ]
    # the checks judge the build AFTER the swap; before/after only feed the
    # delta and empty-socket parts
    return planner_checks.all_checks(
        after, goal, targets, plan.overcap_warn, before=before, after=after, slot=slot
    )


def evaluate_candidate(
    conn: sqlite3.Connection,
    engine: Engine,
    plan_id: int,
    user: _User,
    *,
    slot: str,
    item_text: str,
    step_id: int | None = None,
    keep_runes: bool = False,
    save: bool = True,
    custom_mods: Sequence[str] = (),
) -> tuple[EvalResult, list[dict[str, Any]]]:
    """Evaluate one item swap on the current snapshot; optionally store a candidate.

    ``custom_mods`` are hypothetical extra tree/config lines passed to the engine
    and stored on the candidate. ``mark_bought`` does NOT apply them: they are not
    part of the bought item, so the new current snapshot has the item swap only.
    """
    plan = _require_owner(conn, plan_id, user)
    _check_text(slot, "slot", MAX_SLOT, allow_empty=False)
    _check_text(item_text, "item_text", MAX_ITEM_TEXT, allow_empty=False)
    mods = _clean_mods(custom_mods, "custom_mods")
    if step_id is not None:
        _get_step_row(conn, plan_id, step_id)  # LookupError for another plan's step
    before = get_current(conn, plan)
    if before is None:
        raise KeyError(f"plan {plan_id} has no current snapshot")
    result = engine.evaluate(
        before.xml, [Swap(slot=slot, item_text=item_text, keep_runes=keep_runes)], mods
    )
    checks = _candidate_checks(conn, plan, before, result, slot)
    if save:
        with db.transaction(conn):
            conn.execute(
                """INSERT INTO planner_candidates
                       (plan_id, step_id, slot, item_text, item_name, result_json,
                        checks_json, base_snapshot_id, status, keep_runes,
                        custom_mods, created_by, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)""",
                (
                    plan_id,
                    step_id,
                    slot,
                    item_text,
                    result.slots.get(slot, ""),
                    _dumps(_result_dict(result)),
                    _dumps(checks),
                    before.id,
                    int(keep_runes),
                    "\n".join(mods),
                    user.id,
                    kb.now_iso(),
                ),
            )
            _touch(conn, plan_id)
    return result, checks


class SnapshotChanged(ValueError):
    """Stored numbers were measured on a snapshot that is no longer the current one."""


MAX_STORED_STATS = 500
MAX_STORED_DELTA_CHARS = 20_000


def keep_candidate_from_stored(
    conn: sqlite3.Connection,
    plan_id: int,
    user: _User,
    *,
    slot: str,
    item_text: str,
    stats: dict[str, float | None],
    delta: dict[str, Any] | None = None,
    label: str,
    keep_runes: bool = False,
    custom_mods: Sequence[str] = (),
    base_snapshot_id: int | None = None,
) -> Candidate:
    """Store a candidate from numbers that were already measured (an advisor suggestion), with
    no engine call. ``stats`` are the PoB stats of the swap on the current snapshot, ``delta``
    the advisor's breakdown, ``label`` the item name shown. Owner only; the checks are computed
    from ``stats`` exactly as for an evaluated candidate.

    ``custom_mods`` are the option's extra hypothetical lines (stored like
    ``evaluate_candidate`` does). ``base_snapshot_id`` is the snapshot the numbers were measured
    on (the suggestion's run); ``SnapshotChanged`` (a ValueError) when it is not the plan's
    current snapshot any more, checked inside the write transaction."""
    plan = _require_owner(conn, plan_id, user)
    _check_text(slot, "slot", MAX_SLOT, allow_empty=False)
    _check_text(item_text, "item_text", MAX_ITEM_TEXT, allow_empty=False)
    _check_text(label, "label", MAX_LABEL, allow_empty=False)
    if not isinstance(stats, dict) or not stats or len(stats) > MAX_STORED_STATS:
        raise ValueError(f"stats must be an object with 1..{MAX_STORED_STATS} entries")
    clean: dict[str, float | None] = {}
    for key, value in stats.items():
        if not isinstance(key, str) or not 1 <= len(key) <= 100:
            raise ValueError("stats keys must be short text")
        if value is not None and (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
        ):
            raise ValueError(f"stats.{key} must be a finite number or null")
        clean[key] = None if value is None else float(value)
    if delta is not None and not isinstance(delta, dict):
        raise ValueError("delta must be an object or null")
    mods = _clean_mods(custom_mods, "custom_mods")
    delta_json = _dumps(delta or {})
    if len(delta_json) > MAX_STORED_DELTA_CHARS:
        raise ValueError("delta is too large")
    before = get_current(conn, plan)
    if before is None:
        raise KeyError(f"plan {plan_id} has no current snapshot")
    result = EvalResult(
        stats=clean, slots={slot: label.strip()}, info={"advisor_delta": json.loads(delta_json)}
    )
    checks = _candidate_checks(conn, plan, before, result, slot)
    with db.transaction(conn):
        now_current = conn.execute(
            "SELECT current_snapshot_id FROM planner_plans WHERE id = ?", (plan_id,)
        ).fetchone()
        current_id = None if now_current is None else now_current["current_snapshot_id"]
        if current_id != before.id or (
            base_snapshot_id is not None and int(base_snapshot_id) != before.id
        ):
            raise SnapshotChanged("the build changed since these numbers were measured")
        cur = conn.execute(
            """INSERT INTO planner_candidates
                   (plan_id, step_id, slot, item_text, item_name, result_json,
                    checks_json, base_snapshot_id, status, keep_runes,
                    custom_mods, created_by, created_at)
               VALUES (?, NULL, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)""",
            (
                plan_id,
                slot,
                item_text,
                label.strip(),
                _dumps(_result_dict(result)),
                _dumps(checks),
                before.id,
                int(keep_runes),
                "\n".join(mods),
                user.id,
                kb.now_iso(),
            ),
        )
        candidate_id = int(cur.lastrowid or 0)
        _touch(conn, plan_id)
    return get_candidate(conn, candidate_id)


def _result_dict(result: EvalResult) -> dict[str, Any]:
    return {
        "stats": result.stats,
        "sources": {k: [list(pair) for pair in v] for k, v in result.sources.items()},
        "slots": result.slots,
        "sockets": result.sockets,
        "info": result.info,
        "warnings": result.warnings,
    }


def get_candidate(conn: sqlite3.Connection, candidate_id: int) -> Candidate:
    row = conn.execute("SELECT * FROM planner_candidates WHERE id = ?", (candidate_id,)).fetchone()
    if row is None:
        raise KeyError(f"candidate {candidate_id} not found")
    plan = get_plan(conn, int(row["plan_id"]))
    return _candidate(row, plan)


def list_candidates(
    conn: sqlite3.Connection, plan_id: int, *, status: str | None = None
) -> list[Candidate]:
    plan = get_plan(conn, plan_id)
    sql = "SELECT * FROM planner_candidates WHERE plan_id = ?"
    args: list[Any] = [plan_id]
    if status is not None:
        if status not in CANDIDATE_STATUSES:
            raise ValueError(f"status must be one of {CANDIDATE_STATUSES}")
        sql += " AND status = ?"
        args.append(status)
    sql += " ORDER BY id"
    return [_candidate(r, plan) for r in conn.execute(sql, args).fetchall()]


def discard_candidate(conn: sqlite3.Connection, candidate_id: int, user: _User) -> None:
    cand = get_candidate(conn, candidate_id)
    _require_owner(conn, cand.plan_id, user)
    if cand.status != "open":
        raise ValueError(f"candidate {candidate_id} is {cand.status}, not open")
    with db.transaction(conn):
        cur = conn.execute(
            "UPDATE planner_candidates SET status = 'discarded' WHERE id = ? AND status = 'open'",
            (candidate_id,),
        )
        if cur.rowcount != 1:
            raise ValueError(f"candidate {candidate_id} is no longer open")
        _touch(conn, cand.plan_id)
    log.info("planner candidate %s discarded by user %s", candidate_id, user.id)


def mark_bought(
    conn: sqlite3.Connection, engine: Engine, candidate_id: int, user: _User
) -> Snapshot:
    """Apply a candidate to the build: new current snapshot, old current -> history.

    The linked step (if any) becomes 'bought'; the candidate becomes 'bought'.
    Returns the new current snapshot. Raises ValueError if the candidate was already
    bought/discarded (also under a race) or the current snapshot changed meanwhile.
    No engine call happens inside the write transaction.
    """
    cand = get_candidate(conn, candidate_id)
    plan = _require_owner(conn, cand.plan_id, user)
    if cand.status != "open":
        raise ValueError(f"candidate {candidate_id} is {cand.status}, not open")
    before = get_current(conn, plan)
    if before is None:
        raise KeyError(f"plan {plan.id} has no current snapshot")
    new_xml = engine.apply_swaps(
        before.xml, [Swap(slot=cand.slot, item_text=cand.item_text, keep_runes=cand.keep_runes)]
    )
    new_code = xml_to_code(new_xml)
    result = engine.evaluate(new_xml)
    with db.transaction(conn):
        # claim the candidate first: only one of two concurrent POSTs gets rowcount 1
        claimed = conn.execute(
            "UPDATE planner_candidates SET status = 'bought' WHERE id = ? AND status = 'open'",
            (candidate_id,),
        )
        if claimed.rowcount != 1:
            raise ValueError(f"candidate {candidate_id} is no longer open")
        now_current = conn.execute(
            "SELECT current_snapshot_id FROM planner_plans WHERE id = ?", (plan.id,)
        ).fetchone()
        if now_current is None or now_current["current_snapshot_id"] != before.id:
            raise ValueError("the current build changed while buying; evaluate the item again")
        snapshot_id = _insert_snapshot(
            conn,
            plan.id,
            role="current",
            source="bought",
            label=cand.item_name,
            pob_url=None,
            pob_code=new_code,
            result=result,
            user=user,
        )
        conn.execute(
            "UPDATE planner_snapshots SET role = 'history' "
            "WHERE plan_id = ? AND role = 'current' AND id != ?",
            (plan.id, snapshot_id),
        )
        conn.execute(
            "UPDATE planner_plans SET current_snapshot_id = ? WHERE id = ?", (snapshot_id, plan.id)
        )
        if cand.step_id is not None:
            conn.execute(
                "UPDATE planner_steps SET status = 'bought', updated_at = ? "
                "WHERE id = ? AND plan_id = ?",
                (kb.now_iso(), cand.step_id, plan.id),
            )
    log.info("planner candidate %s bought in plan %s by user %s", candidate_id, plan.id, user.id)
    return get_snapshot(conn, snapshot_id)


# --------------------------------------------------------------------------- steps


def get_steps(conn: sqlite3.Connection, plan_id: int) -> list[Step]:
    plan = get_plan(conn, plan_id)
    rows = conn.execute(
        "SELECT * FROM planner_steps WHERE plan_id = ? ORDER BY position, id", (plan_id,)
    ).fetchall()
    return [_step(r, plan) for r in rows]


def _validate_step(raw: dict[str, Any], index: int | None) -> dict[str, Any]:
    """One step dict -> validated values; ValueError carries the field path.

    ``index`` is the position in a ``set_steps`` list (path ``steps[i].<field>``);
    ``None`` is a single step (``add_step``/``update_step``, path ``step.<field>``).
    """
    where = "step" if index is None else f"steps[{index}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object")
    title = raw.get("title", "")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= MAX_TITLE:
        raise ValueError(f"{where}.title must be 1..{MAX_TITLE} characters")
    kind = raw.get("kind", "")
    if not isinstance(kind, str) or kind not in STEP_KINDS:
        raise ValueError(f"{where}.kind must be one of {STEP_KINDS}")
    status = raw.get("status", "planned")
    if not isinstance(status, str) or status not in STEP_STATUSES:
        raise ValueError(f"{where}.status must be one of {STEP_STATUSES}")
    slot = raw.get("slot")
    if slot is not None:
        if not isinstance(slot, str) or not 1 <= len(slot.strip()) <= MAX_SLOT:
            raise ValueError(f"{where}.slot must be 1..{MAX_SLOT} characters or null")
    detail = raw.get("detail")
    detail = "" if detail is None else _check_text(detail, f"{where}.detail", MAX_DETAIL)
    item_text = raw.get("item_text")
    if item_text is not None:
        _check_text(item_text, f"{where}.item_text", MAX_ITEM_TEXT)
    trade_url = _check_url(raw.get("trade_url"), f"{where}.trade_url", MAX_TRADE_URL)
    est_cost = raw.get("est_cost")
    if est_cost is not None:
        _check_text(est_cost, f"{where}.est_cost", MAX_EST_COST)
    cost_div = raw.get("cost_div")
    if cost_div is not None:
        if isinstance(cost_div, bool) or not isinstance(cost_div, int | float):
            raise ValueError(f"{where}.cost_div must be a number of divines or null")
        if not math.isfinite(cost_div) or not 0 <= cost_div <= MAX_COST_DIV:
            raise ValueError(f"{where}.cost_div must be 0..{MAX_COST_DIV:g}")
        cost_div = float(cost_div)
    mods = _clean_mods(raw.get("custom_mods"), f"{where}.custom_mods")
    position = raw.get("position", (index or 0) + 1)
    if isinstance(position, bool) or not isinstance(position, int) or position < 0:
        raise ValueError(f"{where}.position must be an integer >= 0")
    edits = _validate_edits(raw.get("edits"), f"{where}.edits")
    keep_runes = raw.get("keep_runes", False)
    if keep_runes is None:
        keep_runes = False
    if not isinstance(keep_runes, bool):
        raise ValueError(f"{where}.keep_runes must be true or false")
    return {
        "title": title.strip(),
        "kind": kind,
        "slot": slot,
        "detail": detail,
        "item_text": item_text,
        "custom_mods": mods,
        "trade_url": trade_url,
        "est_cost": est_cost or None,
        "cost_div": cost_div,
        "status": status,
        "position": position,
        "edits": edits,
        "keep_runes": keep_runes,
    }


MAX_EDITS_JSON = 20_000


def _validate_edits(raw: Any, name: str) -> dict[str, Any] | None:
    """Step edits (gems/attributes/tree) -> the canonical stored dict, or None.

    The gem XML is checked here but stored as given (``apply_edits`` rebuilds it when it is
    used); node ids are sorted and deduplicated. An empty result becomes None: the step then
    behaves like a step without edits. Error text is our own (no raw paths).
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{name} must be an object or null")
    unknown = set(raw) - {"gems", "attributes", "tree"}
    if unknown:
        raise ValueError(f"{name}: unknown key {sorted(unknown)[0]!r}")
    edits_raw = {key: raw[key] for key in ("gems", "attributes") if key in raw}
    try:
        edits = BuildEdits.from_json(edits_raw)
        tree = validate_tree(raw.get("tree"))
    except EngineInputError as exc:
        text = _safe_input_reason(exc).removeprefix("PoB rejected the input: ")
        raise ValueError(f"{name}: {text}") from exc
    out: dict[str, Any] = {}
    if edits:
        out.update(edits.as_json())
    if tree is not None:
        out["tree"] = tree
    if not out:
        return None
    if len(_dumps(out)) > MAX_EDITS_JSON:
        raise ValueError(f"{name} must be at most {MAX_EDITS_JSON} characters")
    return out


_INSERT_STEP = """INSERT INTO planner_steps
       (plan_id, position, title, kind, slot, detail, item_text,
        custom_mods, trade_url, est_cost, cost_div, status, updated_at, edits_json, keep_runes)
   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""


def _insert_step(conn: sqlite3.Connection, plan_id: int, v: dict[str, Any], position: int) -> int:
    cur = conn.execute(
        _INSERT_STEP,
        (
            plan_id,
            position,
            v["title"],
            v["kind"],
            v["slot"],
            v["detail"],
            v["item_text"],
            "\n".join(v["custom_mods"]),
            v["trade_url"],
            v["est_cost"],
            v["cost_div"],
            v["status"],
            kb.now_iso(),
            _dumps(v["edits"]) if v["edits"] is not None else None,
            int(v["keep_runes"]),
        ),
    )
    return int(cur.lastrowid or 0)


def _step_count_and_max(conn: sqlite3.Connection, plan_id: int) -> tuple[int, int]:
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(MAX(position), 0) AS top FROM planner_steps "
        "WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()
    return int(row["n"]), int(row["top"])


def _renumber(conn: sqlite3.Connection, plan_id: int) -> list[int]:
    """Dense positions 1..n in (position, id) order; returns the step ids in order."""
    rows = conn.execute(
        "SELECT id, position FROM planner_steps WHERE plan_id = ? ORDER BY position, id",
        (plan_id,),
    ).fetchall()
    for new_position, row in enumerate(rows, start=1):
        if int(row["position"]) != new_position:
            conn.execute(
                "UPDATE planner_steps SET position = ? WHERE id = ?", (new_position, int(row["id"]))
            )
    return [int(r["id"]) for r in rows]


def _too_many_steps() -> ValueError:
    return ValueError(f"a plan can have at most {MAX_STEPS} steps")


def validate_steps(raw: Any) -> list[dict[str, Any]]:
    """Validate a list of step dicts without touching the DB or the engine.

    Same checks and messages as ``set_steps`` (``steps[i].<field>``), including the
    ``MAX_STEPS`` limit. Returns the normalized step dicts (title, kind, slot, detail,
    item_text, custom_mods list, trade_url, est_cost, status, position, edits); raises
    ``ValueError``.
    """
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError("steps must be a list of objects")
    validated = [_validate_step(s, i) for i, s in enumerate(raw)]
    if len(validated) > MAX_STEPS:
        raise _too_many_steps()
    return validated


def _write_steps(
    conn: sqlite3.Connection, plan_id: int, validated: list[dict[str, Any]], *, replace: bool
) -> list[int]:
    """Insert validated steps after the current last one (the caller owns the transaction).

    WHY one helper: ``set_steps`` and ``add_steps`` must apply the same limit and ordering
    rules; the ``MAX_STEPS`` error rolls the caller's transaction back, so nothing is kept.
    Returns the new step ids in list order.
    """
    if replace:
        conn.execute("DELETE FROM planner_steps WHERE plan_id = ?", (plan_id,))
    count, top = _step_count_and_max(conn, plan_id)
    if count + len(validated) > MAX_STEPS:
        raise _too_many_steps()
    ids = [_insert_step(conn, plan_id, v, top + v["position"]) for v in validated]
    _renumber(conn, plan_id)
    _touch(conn, plan_id)
    return ids


def set_steps(
    conn: sqlite3.Connection,
    engine: Engine,
    plan_id: int,
    user: _User,
    steps: list[dict[str, Any]],
    replace: bool = False,
) -> list[Step]:
    """Append steps (default) or replace them all (``replace=True``), then recalculate.

    Validation errors name the field path, e.g. ``"steps[2].kind"``, and happen before
    anything is written (also the ``MAX_STEPS`` limit). Appended steps go after the
    current last step, in list order (an explicit ``position`` only orders within the
    batch). The recalculation never raises: problems leave the steps stale.
    """
    _require_owner(conn, plan_id, user)
    validated = validate_steps(steps)
    with db.transaction(conn):
        _write_steps(conn, plan_id, validated, replace=replace)
    log.info(
        "planner plan %s: %d steps set (replace=%s) by user %s",
        plan_id,
        len(validated),
        replace,
        user.id,
    )
    return _recalc_quiet(conn, engine, plan_id)


def add_steps(
    conn: sqlite3.Connection,
    plan_id: int,
    user: _User,
    steps: list[dict[str, Any]],
    before: Sequence[int | None] | None = None,
) -> list[Step]:
    """Append several steps in order, all or nothing, without numbers (no engine).

    WHY: one option can be several steps (a combination's parts); if the 3rd failed after
    two were stored, the plan would hold half an option. Every step is validated first and
    the inserts share one transaction, so a bad value or the ``MAX_STEPS`` limit leaves the
    plan untouched. Like ``add_step(recalc=False)`` the steps are marked "not calculated yet".

    ``before``: per step the id of the plan step it goes right before (None: the end), so
    steps can fill several holes at once (same transaction, dense renumbering). Every old step
    after the first new one is marked stale, like after a move, because its numbers depend on
    what comes before. Unknown id: ``LookupError``, nothing is written.
    """
    _require_owner(conn, plan_id, user)
    validated = validate_steps(steps)
    if before is not None and len(before) != len(validated):
        raise ValueError("one place per step is needed")
    with db.transaction(conn):
        later: list[int] = []
        if before is None or not any(before):
            ids = _write_steps(conn, plan_id, validated, replace=False)
        else:
            for anchor in {b for b in before if b is not None}:
                _get_step_row(conn, plan_id, anchor)
            old = _renumber(conn, plan_id)
            if len(old) + len(validated) > MAX_STEPS:
                raise _too_many_steps()
            ids = [
                _insert_step(conn, plan_id, v, len(old) + n)
                for n, v in enumerate(validated, start=1)
            ]
            order = list(old)
            for new_id, anchor in zip(ids, before, strict=True):
                order.insert(len(order) if anchor is None else order.index(anchor), new_id)
            conn.executemany(
                "UPDATE planner_steps SET position = ? WHERE id = ? AND plan_id = ?",
                [(n, step_id, plan_id) for n, step_id in enumerate(order, start=1)],
            )
            first = min(order.index(new_id) for new_id in ids)
            later = [step_id for step_id in order[first:] if step_id not in ids]
            _touch(conn, plan_id)
        _mark_stale_rows(conn, plan_id, STEP_NOT_CALCULATED, ids)
        if later:
            _mark_stale_rows(conn, plan_id, REASON_STEPS_BEFORE, later)
    log.info("planner plan %s: %d steps added by user %s", plan_id, len(ids), user.id)
    by_id = {s.id: s for s in get_steps(conn, plan_id)}
    return [by_id[i] for i in ids]


def _mark_stale_rows(
    conn: sqlite3.Connection, plan_id: int, reason: str, step_ids: Sequence[int] | None = None
) -> None:
    """Clear the base snapshot (= stale) and record why; ``expected_json`` is kept.

    The caller owns the transaction.
    """
    reason = reason[:300]
    if step_ids is None:
        conn.execute(
            "UPDATE planner_steps SET base_snapshot_id = NULL, stale_reason = ? WHERE plan_id = ?",
            (reason, plan_id),
        )
        return
    for step_id in step_ids:
        conn.execute(
            "UPDATE planner_steps SET base_snapshot_id = NULL, stale_reason = ? "
            "WHERE id = ? AND plan_id = ?",
            (reason, step_id, plan_id),
        )


def _mark_stale(conn: sqlite3.Connection, plan_id: int, reason: str) -> None:
    with db.transaction(conn):
        _mark_stale_rows(conn, plan_id, reason)
        _touch(conn, plan_id)


class NoCurrentSnapshot(KeyError):
    """The plan has no current snapshot (nothing to calculate steps against)."""


# Fixed player-facing stale reasons: raw exception text (Lua/sqlite errors, server paths)
# is only logged, never stored.
REASON_NO_CURRENT = "no current character imported"
REASON_UNAVAILABLE = "PoB engine not available"
REASON_BUSY = "PoB engine busy, try again"
REASON_FAILED = "PoB could not calculate this step"
REASON_TOO_MANY_SWAPS = f"too many item swaps for one calculation (max {MAX_SWAPS})"
REASON_TOO_MANY_MODS = f"too many extra modifier lines (max {MAX_CUSTOM_MODS})"
REASON_TOO_MANY_GEMS = f"too many gem changes for one calculation (max {MAX_GEM_EDITS})"
REASON_TOO_MANY_ATTRS = f"too many attribute nodes for one calculation (max {MAX_ATTR_NODES})"
REASON_BUILD_CHANGED = "the current build changed during recalculation"
REASON_STEPS_BEFORE = "steps were added before this one: recalculate"

_PATH_LIKE = re.compile(r"\S*[/\\]\S*")


def _safe_input_reason(exc: BaseException) -> str:
    """Our own EngineInputError text, without paths/control characters, <= 120 chars."""
    text = _PATH_LIKE.sub("<path>", str(exc))
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return f"PoB rejected the input: {text}"[:120] if text else REASON_FAILED


def _engine_reason(exc: BaseException) -> str:
    if isinstance(exc, EngineUnavailable):
        return REASON_UNAVAILABLE
    if isinstance(exc, EngineBusy):
        return REASON_BUSY
    if isinstance(exc, EngineInputError):
        return _safe_input_reason(exc)
    return REASON_FAILED


def _fingerprint(steps: Sequence[Step]) -> list[tuple[Any, ...]]:
    """What a recalculation's numbers depend on: the step set and its inputs."""
    # edits are part of the input: a recalculation of a step set whose edits changed
    # meanwhile must not overwrite the newer numbers (sort_keys: dict order is not content)
    return [
        (
            s.id,
            s.position,
            s.status,
            s.slot,
            s.item_text,
            tuple(s.custom_mods),
            s.keep_runes,
            json.dumps(s.edits, sort_keys=True) if s.edits else None,
        )
        for s in steps
    ]


def _step_change(step: Step, xml: str, so_far: Change | None = None) -> Change:
    """What one open step does to the build (an item swap only with item text + slot).

    A bought step may already be in the build the player re-imported: nodes it drops and that
    are gone are left out (PoB refuses to drop them again); its other edits are no-ops then.

    ``so_far`` holds the open steps before it. WHY: ``merge`` cancels a taken and a dropped
    node, which is only right when the build did not have the node: so a node the build has
    already is not taken again, and a drop stays when an earlier step takes the node.
    """
    swaps = ()
    if step.item_text and step.slot:
        swaps = (Swap(slot=step.slot, item_text=step.item_text, keep_runes=step.keep_runes),)
    tree: dict[str, list[int]] | None = None
    edits = BuildEdits()
    if step.edits:
        edits = BuildEdits.from_json({k: v for k, v in step.edits.items() if k != "tree"})
        tree = validate_tree(step.edits.get("tree"))
        if tree is not None:
            have = allocated_nodes(xml)
            before = (so_far.tree if so_far is not None else None) or {}
            taken, dropped = set(before.get("alloc", ())), set(before.get("dealloc", ()))
            alloc = [n for n in tree["alloc"] if n not in have or n in dropped]
            dealloc = tree["dealloc"]
            if step.status == "bought":
                dealloc = [n for n in dealloc if n in have or n in taken]
            tree = {"alloc": alloc, "dealloc": dealloc}
    return Change(swaps=swaps, custom_mods=tuple(step.custom_mods), edits=edits, tree=tree)


def _recalc(conn: sqlite3.Connection, engine: Engine, plan_id: int) -> None:
    """Cumulative expectation: step n = evaluate(current, all edits of open steps 1..n).

    Inputs of a step: item text + slot (an item swap), custom mods, gem edits, attribute
    edits and a tree edit. The open steps are folded with ``planner_options.merge``
    (same rules as combinations and the route); the folded ``Change`` is evaluated on
    the snapshot XML with every edit so far spliced in.

    - Per slot, a later step replaces an earlier one (interim item -> final item).
    - A step that adds nothing (no item+slot, no custom mods, no edits, or done/skipped)
      reuses the previous step's stats without an engine call; the first one reuses the
      snapshot's.
    - All engine calls run BEFORE the write transaction (no DB write lock while PoB runs);
      then the results are written at once, unless the current snapshot changed meanwhile.
    - Engine trouble marks every step stale (expected unchanged). Exceeding the swap or
      custom-mod limit marks the remaining steps stale with the reason; no truncation.
    - An edit that no longer applies (``apply_edits`` or the engine rejects it) breaks like
      the swap limit does: that step and all later ones go stale with the reason, the
      earlier ones keep their new numbers (the build simply moved on from them).
    - Before writing, the step set (id, position, status, slot, item, mods, edits) is
      re-read; if it differs from what the numbers came from, nothing is written (a newer
      recalc wins).
    Raises ``NoCurrentSnapshot`` (a ``KeyError``) only when the plan has no current snapshot.
    """
    plan = get_plan(conn, plan_id)
    steps = get_steps(conn, plan_id)
    if not steps:
        return
    before = get_current(conn, plan)
    if before is None:
        raise NoCurrentSnapshot(f"plan {plan_id} has no current snapshot")
    fingerprint = _fingerprint(steps)
    xml = before.xml
    change = Change()
    stats: dict[str, float | None] = before.stats
    computed: list[tuple[int, dict[str, float | None]]] = []
    over_limit_from: int | None = None
    reason = ""
    try:
        for i, step in enumerate(steps):
            try:
                step_change = Change()
                if step.status in OPEN_STEP_STATUSES:
                    step_change = _step_change(step, xml, change)
                if step_change:
                    change = merge(change, step_change)
                if len(change.swaps) > MAX_SWAPS:
                    reason = REASON_TOO_MANY_SWAPS
                elif len(change.custom_mods) > MAX_CUSTOM_MODS:
                    reason = REASON_TOO_MANY_MODS
                elif len(change.edits.gems) > MAX_GEM_EDITS:
                    reason = REASON_TOO_MANY_GEMS
                elif len(change.edits.attributes) > MAX_ATTR_NODES:
                    reason = REASON_TOO_MANY_ATTRS
                elif step_change:
                    # always from the snapshot XML: the folded change holds every edit so far
                    # tree= only with a tree edit: engines without that parameter still work
                    extra = {"tree": change.tree} if change.tree is not None else {}
                    stats = engine.evaluate(
                        apply_edits(xml, change.edits),
                        list(change.swaps),
                        list(change.custom_mods),
                        **extra,
                    ).stats
            except EngineInputError as exc:
                if not step.edits:
                    raise
                log.info("planner plan %s: step %s no longer applies: %s", plan_id, step.id, exc)
                reason = _safe_input_reason(exc)
            if reason:
                over_limit_from = i
                break
            computed.append((step.id, stats))
    except (EngineError, EngineInputError) as exc:
        log.warning("planner plan %s: recalculation skipped (%s); steps stay stale", plan_id, exc)
        with db.transaction(conn):
            if _fingerprint(get_steps(conn, plan_id)) == fingerprint:
                _mark_stale_rows(conn, plan_id, _engine_reason(exc))
                _touch(conn, plan_id)
        return
    now = kb.now_iso()
    with db.transaction(conn):
        row = conn.execute(
            "SELECT current_snapshot_id FROM planner_plans WHERE id = ?", (plan_id,)
        ).fetchone()
        if row is None:
            return
        if _fingerprint(get_steps(conn, plan_id)) != fingerprint:
            return  # steps changed meanwhile: the newer recalculation writes the numbers
        if row["current_snapshot_id"] != before.id:
            _mark_stale_rows(conn, plan_id, REASON_BUILD_CHANGED)
            return
        for step_id, step_stats in computed:
            conn.execute(
                "UPDATE planner_steps SET expected_json = ?, base_snapshot_id = ?, "
                "stale_reason = NULL, updated_at = ? WHERE id = ? AND plan_id = ?",
                (_dumps(step_stats), before.id, now, step_id, plan_id),
            )
        if over_limit_from is not None:
            _mark_stale_rows(conn, plan_id, reason, [s.id for s in steps[over_limit_from:]])
        _touch(conn, plan_id)


def _recalc_quiet(conn: sqlite3.Connection, engine: Engine, plan_id: int) -> list[Step]:
    """Recalculate after a write: never raises, leaves the steps stale on any problem."""
    try:
        _recalc(conn, engine, plan_id)
    except Exception as exc:  # the write is already stored; report via stale_reason
        log.warning(
            "planner plan %s: recalculation failed (%s); steps stay stale",
            plan_id,
            exc,
            exc_info=not isinstance(exc, NoCurrentSnapshot),
        )
        reason = REASON_NO_CURRENT if isinstance(exc, NoCurrentSnapshot) else REASON_FAILED
        try:
            _mark_stale(conn, plan_id, reason)
        except Exception:
            log.exception("planner plan %s: could not mark steps stale", plan_id)
    return get_steps(conn, plan_id)


def recalc_steps(conn: sqlite3.Connection, engine: Engine, plan_id: int, user: _User) -> list[Step]:
    """Explicit recalculation (see ``_recalc``). Engine trouble leaves steps stale
    (reason in ``Step.stale_reason``); raises ``KeyError`` if the plan has no current
    snapshot. The write functions use a quiet variant that never raises."""
    _require_owner(conn, plan_id, user)
    _recalc(conn, engine, plan_id)
    return get_steps(conn, plan_id)


# --------------------------------------------------------------------------- single steps


_STEP_UPDATE_FIELDS = (
    "title",
    "kind",
    "slot",
    "detail",
    "item_text",
    "custom_mods",
    "trade_url",
    "est_cost",
    "cost_div",
    "status",
    "edits",
    "keep_runes",
)


def _get_step_row(conn: sqlite3.Connection, plan_id: int, step_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM planner_steps WHERE id = ?", (step_id,)).fetchone()
    if row is None or int(row["plan_id"]) != plan_id:
        raise LookupError(f"step {step_id} not found in plan {plan_id}")
    return row


def _step_from_id(conn: sqlite3.Connection, plan_id: int, step_id: int) -> Step:
    for step in get_steps(conn, plan_id):
        if step.id == step_id:
            return step
    raise LookupError(f"step {step_id} not found in plan {plan_id}")


STEP_NOT_CALCULATED = "not calculated yet"


def add_step(
    conn: sqlite3.Connection,
    engine: Engine | None,
    plan_id: int,
    user: _User,
    step: dict[str, Any],
    *,
    recalc: bool = True,
) -> Step:
    """Append one validated step (same rules as ``set_steps``), then recalculate (quietly).

    A step dict holds title, kind, slot, detail, item_text, custom_mods, trade_url,
    est_cost, cost_div, status, position and ``edits`` (gem/attribute/tree edits, or null).

    ``recalc=False`` needs no engine: the step is stored as given (item text, custom mods,
    edits, ``tree`` detail, cost) and marked not calculated (stale, reason "not calculated
    yet"); a later ``recalc_steps`` or any step change calculates it.
    """
    _require_owner(conn, plan_id, user)
    values = _validate_step(step, None)
    if recalc and engine is None:
        raise ValueError("an engine is needed to recalculate the step (or pass recalc=False)")
    with db.transaction(conn):
        count, top = _step_count_and_max(conn, plan_id)
        if count + 1 > MAX_STEPS:
            raise _too_many_steps()
        step_id = _insert_step(conn, plan_id, values, top + 1)
        if not recalc:
            _mark_stale_rows(conn, plan_id, STEP_NOT_CALCULATED, [step_id])
        _touch(conn, plan_id)
    if recalc and engine is not None:
        _recalc_quiet(conn, engine, plan_id)
    return _step_from_id(conn, plan_id, step_id)


def _same_text(value: Any) -> str:
    """For comparing only: a web form sends the text stripped and with its own line ends."""
    return str(value or "").replace("\r\n", "\n").strip()


def update_step(
    conn: sqlite3.Connection,
    engine: Engine,
    plan_id: int,
    step_id: int,
    user: _User,
    **fields: Any,
) -> Step:
    """Change fields of one step (title/kind/slot/detail/item_text/custom_mods/
    trade_url/est_cost/status/edits), revalidate, then recalculate (quietly).

    The stored fields are merged first, so changing e.g. the title keeps the step's edits;
    ``edits=None`` (or an empty edit set) clears them."""
    _require_owner(conn, plan_id, user)
    row = _get_step_row(conn, plan_id, step_id)
    unknown = sorted(set(fields) - set(_STEP_UPDATE_FIELDS))
    if unknown:
        raise ValueError(f"unknown step fields: {', '.join(unknown)}")
    merged: dict[str, Any] = {
        "title": row["title"],
        "kind": row["kind"],
        "slot": row["slot"],
        "detail": row["detail"],
        "item_text": row["item_text"],
        "custom_mods": [m for m in (row["custom_mods"] or "").splitlines() if m.strip()],
        "trade_url": row["trade_url"],
        "est_cost": row["est_cost"],
        "cost_div": row["cost_div"],
        "status": row["status"],
        "edits": json.loads(row["edits_json"]) if row["edits_json"] else None,
        "keep_runes": bool(row["keep_runes"]),
    }
    if any(
        key in fields and _same_text(fields[key]) != _same_text(row[key])
        for key in ("item_text", "slot")
    ):
        # a pasted item has its own runes, and another slot has other ones, unless the caller says
        merged["keep_runes"] = False
    merged.update(fields)
    values = _validate_step(merged, None)
    with db.transaction(conn):
        conn.execute(
            "UPDATE planner_steps SET title = ?, kind = ?, slot = ?, detail = ?, "
            "item_text = ?, custom_mods = ?, trade_url = ?, est_cost = ?, cost_div = ?, "
            "status = ?, updated_at = ?, edits_json = ?, keep_runes = ? "
            "WHERE id = ? AND plan_id = ?",
            (
                values["title"],
                values["kind"],
                values["slot"],
                values["detail"],
                values["item_text"],
                "\n".join(values["custom_mods"]),
                values["trade_url"],
                values["est_cost"],
                values["cost_div"],
                values["status"],
                kb.now_iso(),
                _dumps(values["edits"]) if values["edits"] is not None else None,
                int(values["keep_runes"]),
                step_id,
                plan_id,
            ),
        )
        _touch(conn, plan_id)
    _recalc_quiet(conn, engine, plan_id)
    return _step_from_id(conn, plan_id, step_id)


def set_step_status(
    conn: sqlite3.Connection, engine: Engine, plan_id: int, step_id: int, user: _User, status: str
) -> Step:
    return update_step(conn, engine, plan_id, step_id, user, status=status)


def move_step(
    conn: sqlite3.Connection,
    engine: Engine,
    plan_id: int,
    step_id: int,
    user: _User,
    direction: str,
) -> list[Step]:
    """Swap a step with its neighbour; a no-op (returns the steps) at the ends.

    Positions are renumbered densely (1..n) first, so equal/gapped positions never
    make the move a silent no-op.
    """
    _require_owner(conn, plan_id, user)
    if direction not in ("up", "down"):
        raise ValueError("direction must be 'up' or 'down'")
    _get_step_row(conn, plan_id, step_id)
    swapped = False
    with db.transaction(conn):
        order = _renumber(conn, plan_id)
        if step_id not in order:
            raise LookupError(f"step {step_id} not found in plan {plan_id}")
        index = order.index(step_id)
        other = index - 1 if direction == "up" else index + 1
        if 0 <= other < len(order):
            conn.execute("UPDATE planner_steps SET position = ? WHERE id = ?", (other + 1, step_id))
            conn.execute(
                "UPDATE planner_steps SET position = ? WHERE id = ?", (index + 1, order[other])
            )
            _touch(conn, plan_id)
            swapped = True
    if swapped:
        return _recalc_quiet(conn, engine, plan_id)
    return get_steps(conn, plan_id)


def delete_step(
    conn: sqlite3.Connection, engine: Engine, plan_id: int, step_id: int, user: _User
) -> None:
    """Delete one step and renumber the remaining positions, then recalculate (quietly)."""
    _require_owner(conn, plan_id, user)
    _get_step_row(conn, plan_id, step_id)
    with db.transaction(conn):
        conn.execute("DELETE FROM planner_steps WHERE id = ? AND plan_id = ?", (step_id, plan_id))
        _renumber(conn, plan_id)
        _touch(conn, plan_id)
    _recalc_quiet(conn, engine, plan_id)


# --------------------------------------------------------------------------- targets


def get_targets(conn: sqlite3.Connection, *, plan_id: int) -> list[Target]:
    rows = conn.execute(
        "SELECT * FROM planner_targets WHERE plan_id = ? ORDER BY id", (plan_id,)
    ).fetchall()
    return [_target(r) for r in rows]


# the campaign's penalty alone puts a resistance at -60: a goal build below that wants it negative
GOAL_NEGATIVE_RES = -60.0
_GOAL_RES = ("FireResist", "ColdResist", "LightningResist")


def active_targets(conn: sqlite3.Connection, plan: Plan) -> list[Target]:
    """The targets every check and the advisor work with.

    With a goal build they come from it: an elemental resistance the goal keeps deliberately
    negative (Doryani's Prototype) must go at least that low instead of up to its cap. The
    stored targets (``planner target``) only count for a plan without a goal build.
    """
    goal = get_goal(conn, plan)
    if goal is None:
        return get_targets(conn, plan_id=plan.id)
    out: list[Target] = []
    for stat in _GOAL_RES:
        value = goal.stats.get(stat)
        if value is not None and value < GOAL_NEGATIVE_RES:
            out.append(Target(0, plan.id, stat, "<=", float(value), "from the goal build"))
    return out


def set_targets(
    conn: sqlite3.Connection, plan_id: int, user: _User, targets: list[dict[str, Any]]
) -> list[Target]:
    """Replace all targets of a plan. Each dict: stat, op (>=|<=), value, label?."""
    _require_owner(conn, plan_id, user)
    if not isinstance(targets, Sequence) or isinstance(targets, (str, bytes)):
        raise ValueError("targets must be a list of objects")
    validated: list[tuple[str, str, float, str]] = []
    for i, t in enumerate(targets):
        if not isinstance(t, dict):
            raise ValueError(f"targets[{i}] must be an object")
        stat = str(t.get("stat", "")).strip()
        if not 1 <= len(stat) <= 64:
            raise ValueError(f"targets[{i}].stat must be 1..64 characters")
        op = str(t.get("op", ">="))
        if op not in (">=", "<="):
            raise ValueError(f"targets[{i}].op must be '>=' or '<='")
        raw_value = t.get("value")
        if isinstance(raw_value, bool) or raw_value is None:
            raise ValueError(f"targets[{i}].value must be a number")
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            raise ValueError(f"targets[{i}].value must be a number") from None
        if not math.isfinite(value):
            raise ValueError(f"targets[{i}].value must be a finite number")
        label = t.get("label") or ""
        validated.append((stat, op, value, _check_text(label, f"targets[{i}].label", MAX_LABEL)))
    with db.transaction(conn):
        conn.execute("DELETE FROM planner_targets WHERE plan_id = ?", (plan_id,))
        for stat, op, value, label in validated:
            conn.execute(
                "INSERT INTO planner_targets (plan_id, stat, op, value, label) "
                "VALUES (?, ?, ?, ?, ?)",
                (plan_id, stat, op, value, label),
            )
        _touch(conn, plan_id)
    log.info("planner plan %s: %d targets set by user %s", plan_id, len(validated), user.id)
    return get_targets(conn, plan_id=plan_id)


# --------------------------------------------------------------------------- stale view


def stale_summary(conn: sqlite3.Connection, plan_id: int) -> dict[str, list[int]]:
    """Ids of open candidates and unfinished steps whose base snapshot is no longer current."""
    return {
        "candidates": [c.id for c in list_candidates(conn, plan_id, status="open") if c.stale],
        "steps": [
            s.id for s in get_steps(conn, plan_id) if s.stale and s.status in OPEN_STEP_STATUSES
        ],
    }
