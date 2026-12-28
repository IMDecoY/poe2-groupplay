"""Upgrade advisor: generate variants of the current build, measure them in PoB, price them,
rank them, run the patch check and store the result (spec 2026-12-22-upgrade-advisor).

Public API (everything else is private)::

    start_finder(conn, plan_id, trigger, *, env_factory, connect=None, spawn=True)
    run_sync(conn, plan_id, trigger, env) -> FinderRun             # CLI / tests
    execute_run(conn, run_id, env) -> FinderRun                    # the worker body
    sweep_stale_runs(conn) -> int                                  # startup sweep + heartbeat sweep
    default_env_factory(settings) -> EnvFactory                    # own PobEngine per run
    get_run / latest_run / current_run(conn, plan_id) -> FinderRun | None
    list_suggestions(conn, plan_id, view="best"|"biggest", run_id=None) -> list[Suggestion]
    get_suggestion(conn, plan_id, suggestion_id) -> Suggestion
    gap_view(conn, plan_id) -> list[GapGroup]
    audit(conn, plan_id) -> list[planner_patch.StepAudit]

The finder only reads the plan's current snapshot (and the linked carry); it never writes
steps or candidates. Every run uses its OWN ``PobEngine`` (spec 4.7), so the user's paste
evaluation never meets "engine busy". Error texts stored for users are fixed strings.

Deployment assumption: ONE uvicorn worker. ``sweep_stale_runs(startup=True)`` at site start
marks every queued/running run "interrupted" (their threads died with the process); with
several workers a starting worker would interrupt the runs of the others.

A trigger that arrives while a run is active is not lost: it sets the active run's ``rerun``
flag, and when that run ends (or ends stale, because the snapshot / carry moved on) one
follow-up run is started for the current state.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import db, planner, planner_combos, planner_goal, planner_market, planner_patch
from . import planner_conditions as conds
from . import planner_costs as costs
from . import planner_support as support
from . import planner_value as pv
from .planner_options import LEVERS, Near, Option, Variant
from .pob_engine import variants as pv_variants
from .pob_engine.codec import code_to_xml
from .pob_engine.types import (
    EngineError,
    EngineInputError,
    EngineUnavailable,
    EquippedItem,
    EvalResult,
    Swap,
)
from .pob_engine.xmledit import apply_edits
from .trade_api import TradeBudgetExceeded, TradeClient, TradeError, TradeRateLimited

if TYPE_CHECKING:
    import httpx

    from .config import Settings

log = logging.getLogger(__name__)

TRIGGERS = ("import", "bought", "carry", "manual", "cli")
RERUN_TRIGGERS = ("import", "bought", "carry")  # absorbed by an active run: queue a follow-up
MAX_EVALS = 1900
MAX_SECONDS = 30 * 60
# of those, held back for combinations and the route (spec 2026-12-25 §4.5): the early levers
# stop there, "combo" then runs with the whole rest
RESERVE_EVALS = 300
RESERVE_S = 480.0
# the goal lever gets a share of the trade budget on top of the others' 20 searches
GOAL_SEARCHES = 8
GOAL_FETCHES = 16
MAX_TRADE_WAIT_S = 20 * 60.0  # one wait for the trade rate limit, below STALE_HEARTBEAT_S
MAX_DECIDE = 8  # "You decide" options kept per run (spec §4.2)
NEAR_PER_SLOT = 5  # near misses kept per slot (spec 2026-12-25 §4.3)
MAX_STORED = 60
COMBO_PLACES = 10  # of the MAX_STORED rows, kept for combinations (spec 2026-12-25 §4.6)
TOP_PER_VIEW = 30
GAP_OPTIONS = 5
RUNS_KEPT = 3
HEARTBEAT_EVERY_S = 10.0
STALE_HEARTBEAT_S = 30 * 60  # a RUNNING run without heartbeat this long has died
# server-wide cap on runs executing at once (each is a thread plus its own PoB process); a run
# over the cap stays "queued" until a finishing worker takes it
MAX_ACTIVE_RUNS = 2
QUEUED_MAX_WAIT_S = 2 * 60 * 60  # a run that waited this long for a slot is failed
ENGINE_ERRORS_MAX = 25
NEEDS_EVALS = 90  # extra evaluations for the condition on/off values of the stored options
EFFECT_EVALS = 80  # extra evaluations to measure what the given-up item lines do
NEEDS_SECONDS = 90.0
PRICED_UNIQUE_ROLLS = 4  # trade searches spent on roll prices (the run has 20 in total)

# per-lever caps on engine calls, so one lever cannot starve the others
LEVER_EVAL_CAPS = {"rolls": 250, "quality": 60, "catalyst": 120, "runes": 400, "tree": 300}
RUNES_PER_SLOT = 3
# respecs: end passives probed, notables tried, and the longest path (points) to one
RESPEC_DROPS = 60
RESPEC_TAKES = 60
RESPEC_POINTS = 4
RESPEC_TRIES = 3  # other passives to give back when one of them is on the way

# fixed user-facing texts (never raw exception text)
ERR_NO_CURRENT = "no current character imported"
ERR_ENGINE = "PoB engine not available"
ERR_FAILED = "the advisor run failed"
ERR_INTERRUPTED = "interrupted: server restarted"
ERR_STALE = "no progress for 30 minutes"
NOTE_BUDGET = "partial: budget reached"
ERR_QUEUE_TIMEOUT = "waited more than 2 hours for a free slot"
ERR_SUPERSEDED = "superseded: the build or carry changed during the run"
FOLLOWUPS_MAX = 2  # follow-up runs one worker thread chains after a stale / rerun-flagged run
ROLL_LISTINGS = 5  # real copies fetched to price a unique roll
ROLL_U_TOLERANCE = 5e-4  # a real copy may score this much under the idealised roll

_EQUIPMENT_SKIP = ("Flask", "Charm", "Arm ", "Leg ", "Prospero")
_QUALITY_SLOTS = ("Weapon 1", "Weapon 2", "Helmet", "Body Armour", "Gloves", "Boots")
_RES_WORDS = {
    "FireResist": "Fire Resistance",
    "ColdResist": "Cold Resistance",
    "LightningResist": "Lightning Resistance",
    "ChaosResist": "Chaos Resistance",
}


class BudgetReached(Exception):
    """The run used up its evaluations or its time."""


def _cfg_kwargs(cfg: dict[str, bool]) -> dict[str, Any]:
    """``config_overrides`` for the engine call; nothing when empty (a fake engine and an
    unconfigured run share one call shape)."""
    return {"config_overrides": cfg} if cfg else {}


# --------------------------------------------------------------------------- environment


@dataclass
class FinderEnv:
    """Everything a run needs from outside. ``engine`` is used and closed by the run (via
    ``close``); ``trade`` is None when the trade site is not reachable (no market, no roll
    prices from trade). ``stat_id(line, group)`` maps a modifier line to a trade stat id."""

    engine: Any
    league_name: str
    trade: TradeClient | None = None
    stat_id: Callable[[str, str], str | None] = lambda line, group: None
    max_evals: int = MAX_EVALS
    max_seconds: float = MAX_SECONDS
    clock: Callable[[], float] = time.monotonic
    levers: Sequence[str] = LEVERS
    market_slots: Sequence[str] | None = None
    close: Callable[[], None] | None = None


EnvFactory = Callable[[sqlite3.Connection, "planner.Plan"], FinderEnv]


def default_env_factory(settings: Settings, http_client: httpx.Client | None = None) -> EnvFactory:
    """The production environment: a NEW ``PobEngine`` (not the process singleton), a trade
    client with the per-run budgets, and the trade stat-id map (cached 24 h). ``http_client``
    replaces the HTTP client (tests); it is closed with the environment."""

    def factory(conn: sqlite3.Connection, plan: planner.Plan) -> FinderEnv:
        import httpx

        from . import trade_stats
        from .pob_engine import PobEngine

        row = conn.execute("SELECT name FROM leagues WHERE id = ?", (plan.league_id,)).fetchone()
        engine = PobEngine(settings.pob_dir)
        http: httpx.Client | None = None
        try:
            http = http_client or httpx.Client()
            stat_id: Callable[[str, str], str | None] = lambda line, group: None  # noqa: E731
            try:
                trade_stats.load_stats(http, data_dir=settings.data_dir)
                stat_id = trade_stats.stat_id_for
            except Exception:  # the map is optional: roll prices fall back to estimates
                log.warning("advisor: trade stat map unavailable", exc_info=True)
            trade = TradeClient(http)
        except BaseException:
            engine.close()
            if http is not None:
                http.close()
            raise
        client = http

        def close() -> None:
            engine.close()
            client.close()

        return FinderEnv(
            engine=engine,
            league_name=str(row["name"]) if row else "",
            trade=trade,
            stat_id=stat_id,
            close=close,
        )

    return factory


# --------------------------------------------------------------------------- read models


@dataclass
class FinderRun:
    id: int
    plan_id: int
    snapshot_id: int | None
    carry_hash: str
    trigger: str
    status: str
    phase: str
    evals: int
    max_evals: int
    searches: int
    market_done: int
    market_total: int
    budget_note: str
    error: str | None
    base: dict[str, Any]
    created_at: str
    started_at: str | None
    finished_at: str | None
    heartbeat_at: str | None
    stale: bool = False  # the plan's current snapshot or carry moved on since this run
    rerun: bool = False  # a trigger arrived meanwhile: a follow-up run starts when this ends
    route: dict[str, Any] | None = None  # the route to the goal (planner_combos), if one was made

    @property
    def active(self) -> bool:
        return self.status in ("queued", "running")

    @property
    def waiting(self) -> bool:
        """Queued and no worker has taken it yet: waiting for a free slot (see
        ``queue_position``)."""
        return self.status == "queued" and not self.phase

    @property
    def partial(self) -> bool:
        return self.status == "done" and self.budget_note.startswith("partial")


@dataclass
class Suggestion:
    id: int
    run_id: int
    plan_id: int
    lever: str
    slot: str
    title: str
    detail: str
    variant: dict[str, Any]
    stats: dict[str, float | None]
    delta: dict[str, Any]
    value_u: float
    cost_div: float | None
    net_cost_div: float | None
    cost_kind: str
    cost_note: str
    temporary_step_id: int | None
    patch_warning: str
    patch: dict[str, Any]
    gaps: list[dict[str, Any]]
    trade_url: str | None

    @property
    def gap_keys(self) -> set[str]:
        return {str(g["key"]) for g in self.gaps}

    @property
    def alternative_ids(self) -> list[int]:
        """Cheaper permanent options the patch check names (empty for rows written before)."""
        return [int(i) for i in self.patch.get("alternative_ids", [])]

    @property
    def alternative_partly_ids(self) -> list[int]:
        """The subset of ``alternative_ids`` that only partly close the gap ([] on old rows)."""
        return [int(i) for i in self.patch.get("alternative_partly_ids", [])]

    @property
    def decide(self) -> str:
        """The reason a "You decide" option is shown with ("" for a ranked one)."""
        return str(self.variant.get("meta", {}).get("decide") or "")

    @property
    def title_(self) -> str:  # pragma: no cover - alias for readability in templates
        return self.title


@dataclass
class GapGroup:
    key: str
    label: str
    options: list[Suggestion] = field(default_factory=list)  # cheapest first


def _carry_hash(code: str | None) -> str:
    return hashlib.sha256(code.encode()).hexdigest()[:16] if code else ""


def _route_of(text: str | None) -> dict[str, Any] | None:
    """The stored route; None when there is none or the text is not a JSON object."""
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        log.warning("advisor: a stored route is not valid JSON")
        return None
    return data if isinstance(data, dict) else None


def _run(row: sqlite3.Row, plan: planner.Plan | None, carry_hash: str) -> FinderRun:
    stale = False
    if plan is not None:
        stale = row["snapshot_id"] != plan.current_snapshot_id or row["carry_hash"] != carry_hash
    return FinderRun(
        id=int(row["id"]),
        plan_id=int(row["plan_id"]),
        snapshot_id=row["snapshot_id"],
        carry_hash=str(row["carry_hash"]),
        trigger=str(row["trigger"]),
        status=str(row["status"]),
        phase=str(row["phase"]),
        evals=int(row["evals"]),
        max_evals=int(row["max_evals"]),
        searches=int(row["searches"]),
        market_done=int(row["market_done"]),
        market_total=int(row["market_total"]),
        budget_note=str(row["budget_note"]),
        error=row["error"],
        base=json.loads(row["base_json"] or "{}"),
        created_at=str(row["created_at"]),
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        heartbeat_at=row["heartbeat_at"],
        stale=stale,
        rerun=bool(row["rerun"]),
        route=_route_of(row["route_json"]),
    )


def get_run(conn: sqlite3.Connection, run_id: int) -> FinderRun:
    row = conn.execute("SELECT * FROM planner_finder_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise KeyError(f"finder run {run_id} not found")
    plan = planner.get_plan(conn, int(row["plan_id"]))
    return _run(row, plan, _carry_hash(planner.get_carry_code(conn, plan.id)))


def latest_run(conn: sqlite3.Connection, plan_id: int) -> FinderRun | None:
    """The newest run of the plan (any status), with ``stale`` set; None if there is none."""
    row = conn.execute(
        "SELECT id FROM planner_finder_runs WHERE plan_id = ? ORDER BY id DESC LIMIT 1", (plan_id,)
    ).fetchone()
    return get_run(conn, int(row["id"])) if row else None


def current_run(conn: sqlite3.Connection, plan_id: int) -> FinderRun | None:
    """The newest finished run that matches the plan's current snapshot and carry, else None.
    Only its suggestions are shown."""
    rows = conn.execute(
        "SELECT id FROM planner_finder_runs WHERE plan_id = ? AND status = 'done' "
        "ORDER BY id DESC LIMIT ?",
        (plan_id, RUNS_KEPT),
    ).fetchall()
    for row in rows:
        run = get_run(conn, int(row["id"]))
        if not run.stale:
            return run
    return None


def _suggestion(row: sqlite3.Row) -> Suggestion:
    return Suggestion(
        id=int(row["id"]),
        run_id=int(row["run_id"]),
        plan_id=int(row["plan_id"]),
        lever=str(row["lever"]),
        slot=str(row["slot"]),
        title=str(row["title"]),
        detail=str(row["detail"]),
        variant=json.loads(row["variant_json"]),
        stats=json.loads(row["stats_json"]),
        delta=json.loads(row["delta_json"]),
        value_u=float(row["value_u"]),
        cost_div=row["cost_div"],
        net_cost_div=row["net_cost_div"],
        cost_kind=str(row["cost_kind"]),
        cost_note=str(row["cost_note"]),
        temporary_step_id=row["temporary_step_id"],
        patch_warning=str(row["patch_warning"]),
        patch=json.loads(row["patch_json"]),
        gaps=json.loads(row["gaps_json"]),
        trade_url=row["trade_url"],
    )


def _all_suggestions(conn: sqlite3.Connection, run_id: int) -> list[Suggestion]:
    rows = conn.execute(
        "SELECT * FROM planner_suggestions WHERE run_id = ? ORDER BY id", (run_id,)
    ).fetchall()
    return [_suggestion(r) for r in rows]


def _ranked_suggestions(conn: sqlite3.Connection, run_id: int) -> list[Suggestion]:
    """The stored rows that are ranked options (a "You decide" row has ``meta.decide``)."""
    return [s for s in _all_suggestions(conn, run_id) if not s.decide]


def decide_view(conn: sqlite3.Connection, plan_id: int) -> list[Suggestion]:
    """The "You decide" options of the current, fresh run (highest U first); [] without one."""
    run = current_run(conn, plan_id)
    if run is None:
        return []
    decide = [s for s in _all_suggestions(conn, run.id) if s.decide]
    decide.sort(key=lambda s: -s.value_u)
    return decide


def list_suggestions(
    conn: sqlite3.Connection,
    plan_id: int,
    view: str = "best",
    *,
    run_id: int | None = None,
    limit: int = TOP_PER_VIEW,
) -> list[Suggestion]:
    """The ranked rows of a view: ``"best"`` (value per div, free first) or ``"biggest"``
    (largest U within the plan budget). Without ``run_id`` only the current, fresh run counts;
    a stale or missing run gives an empty list."""
    if view not in ("best", "biggest"):
        raise ValueError("view must be 'best' or 'biggest'")
    run = get_run(conn, run_id) if run_id is not None else current_run(conn, plan_id)
    if run is None or run.plan_id != plan_id:
        return []
    rows = _ranked_suggestions(conn, run.id)
    plan = planner.get_plan(conn, plan_id)
    if view == "best":
        return pv.rank_best_value(rows)[:limit]
    return pv.rank_biggest(rows, plan.budget_div)[:limit]


def get_suggestion(conn: sqlite3.Connection, plan_id: int, suggestion_id: int) -> Suggestion:
    """One stored suggestion of the plan (LookupError for another plan's id)."""
    row = conn.execute(
        "SELECT * FROM planner_suggestions WHERE id = ? AND plan_id = ?", (suggestion_id, plan_id)
    ).fetchone()
    if row is None:
        raise LookupError(f"suggestion {suggestion_id} not found in plan {plan_id}")
    return _suggestion(row)


def gap_view(conn: sqlite3.Connection, plan_id: int) -> list[GapGroup]:
    """ "Fix gaps": per failing check, every stored way to improve it, cheapest first (unknown
    prices last). Gaps with no option appear with an empty list."""
    run = current_run(conn, plan_id)
    if run is None:
        return []
    groups: dict[str, GapGroup] = {
        str(g["key"]): GapGroup(str(g["key"]), str(g["label"])) for g in run.base.get("gaps", [])
    }
    for sug in _ranked_suggestions(conn, run.id):
        for gap in sug.gaps:
            key = str(gap["key"])
            group = groups.setdefault(key, GapGroup(key, str(gap.get("label", key))))
            group.options.append(sug)
    for group in groups.values():
        group.options.sort(
            key=lambda s: (
                s.cost_div is None,
                s.net_cost_div if s.net_cost_div is not None else (s.cost_div or 0.0),
                -s.value_u,
            )
        )
    return list(groups.values())


def audit(conn: sqlite3.Connection, plan_id: int) -> list[planner_patch.StepAudit]:
    """Step audit badges (value per div, patch, cheaper alternative) from the stored run;
    no engine call. Without a fresh run the steps are still checked for patches (no
    alternatives)."""
    plan = planner.get_plan(conn, plan_id)
    snap = planner.get_current(conn, plan)
    if snap is None:
        return []
    run = current_run(conn, plan_id)
    stored = _ranked_suggestions(conn, run.id) if run else []
    targets = planner.active_targets(conn, plan)
    return planner_patch.audit_steps(
        planner.get_steps(conn, plan_id),
        snap.stats,
        [_as_stored(s) for s in stored],
        [{"stat": t.stat, "op": t.op, "value": t.value, "label": t.label} for t in targets],
    )


@dataclass
class _Stored:
    id: int
    title: str
    cost_div: float | None
    gap_keys: set[str]
    temporary_step_id: int | None
    gaps: list[dict[str, Any]] = field(default_factory=list)


def _as_stored(sug: Suggestion) -> _Stored:
    return _Stored(
        sug.id, sug.title, sug.cost_div, sug.gap_keys, sug.temporary_step_id, list(sug.gaps)
    )


# --------------------------------------------------------------------------- lifecycle


def _iso(delta_s: float = 0.0) -> str:
    return (datetime.now(UTC) + timedelta(seconds=delta_s)).strftime("%Y-%m-%dT%H:%M:%SZ")


def sweep_stale_runs(conn: sqlite3.Connection, *, startup: bool = False) -> int:
    """Fail runs that cannot finish any more. A RUNNING run whose heartbeat is older than 30
    min has died; a QUEUED run is legitimately waiting for a free slot (no heartbeat) and only
    fails after ``QUEUED_MAX_WAIT_S``. With ``startup=True`` (site start) every queued/running
    run is marked interrupted instead: its thread died with the process, and a queued run's
    waiting list lived in memory (a new trigger starts a fresh run)."""
    n = 0
    if startup:
        cur = conn.execute(
            "UPDATE planner_finder_runs SET status = 'interrupted', error = ?, finished_at = ? "
            "WHERE status IN ('queued','running')",
            (ERR_INTERRUPTED, _iso()),
        )
        n += cur.rowcount
    cur = conn.execute(
        "UPDATE planner_finder_runs SET status = 'failed', error = ?, finished_at = ? "
        "WHERE status = 'running' AND COALESCE(heartbeat_at, created_at) < ?",
        (ERR_STALE, _iso(), _iso(-STALE_HEARTBEAT_S)),
    )
    n += cur.rowcount
    cur = conn.execute(
        "UPDATE planner_finder_runs SET status = 'failed', error = ?, finished_at = ? "
        "WHERE status = 'queued' AND created_at < ?",
        (ERR_QUEUE_TIMEOUT, _iso(), _iso(-QUEUED_MAX_WAIT_S)),
    )
    return n + cur.rowcount


def queue_position(conn: sqlite3.Connection, run_id: int) -> int | None:
    """1-based place of a queued run in the server-wide waiting line (None when it is not
    queued). A queued run "waits for a free slot" while ``MAX_ACTIVE_RUNS`` runs are busy."""
    row = conn.execute(
        "SELECT status, phase FROM planner_finder_runs WHERE id = ?", (run_id,)
    ).fetchone()
    if row is None or row["status"] != "queued" or row["phase"]:
        return None  # not queued, or a worker already took it (phase "starting")
    ahead = conn.execute(
        "SELECT COUNT(*) FROM planner_finder_runs WHERE status = 'queued' AND phase = '' "
        "AND id < ?",
        (run_id,),
    ).fetchone()[0]
    return int(ahead) + 1


# the in-process scheduler (a single uvicorn worker is assumed): how many worker threads are
# busy and which queued runs a thread has already taken
_SCHED = threading.Lock()
_workers_active = 0
_claimed: set[int] = set()


def active_workers() -> int:
    """Worker threads busy right now (at most ``MAX_ACTIVE_RUNS``)."""
    with _SCHED:
        return _workers_active


def _claim_slot(run_id: int) -> bool:
    global _workers_active
    with _SCHED:
        if run_id in _claimed or _workers_active >= MAX_ACTIVE_RUNS:
            return False  # already taken by a finishing worker, or no free slot
        _workers_active += 1
        _claimed.add(run_id)
        return True


def _release_slot() -> None:
    global _workers_active
    with _SCHED:
        _workers_active = max(0, _workers_active - 1)


def _create_run(
    conn: sqlite3.Connection, plan: planner.Plan, trigger: str, max_evals: int
) -> tuple[int, bool]:
    """Insert a queued run; (run id, created). An active run of the plan is returned as is."""
    code = planner.get_carry_code(conn, plan.id)
    now = _iso()
    try:
        with db.transaction(conn):
            cur = conn.execute(
                "INSERT INTO planner_finder_runs (plan_id, snapshot_id, carry_hash, trigger, "
                "status, max_evals, created_at, heartbeat_at) "
                "VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)",
                (
                    plan.id,
                    plan.current_snapshot_id,
                    _carry_hash(code),
                    trigger,
                    max_evals,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid or 0), True
    except sqlite3.IntegrityError:
        row = conn.execute(
            "SELECT id FROM planner_finder_runs "
            "WHERE plan_id = ? AND status IN ('queued','running')",
            (plan.id,),
        ).fetchone()
        if row is None:
            raise
        # the trigger is not lost: the active run queues one follow-up when it ends. Only a
        # trigger that says "the inputs changed" counts; a manual / cli request for a run that
        # is already working on the current state needs no second run
        if trigger in RERUN_TRIGGERS:
            conn.execute(
                "UPDATE planner_finder_runs SET rerun = 1, rerun_trigger = ? WHERE id = ?",
                (trigger, int(row["id"])),
            )
        return int(row["id"]), False


def _db_path(conn: sqlite3.Connection) -> Path | None:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return Path(row[2])
    return None


def start_finder(
    conn: sqlite3.Connection,
    plan_id: int,
    trigger: str,
    *,
    env_factory: EnvFactory,
    connect: Callable[[], sqlite3.Connection] | None = None,
    spawn: bool = True,
    max_evals: int = MAX_EVALS,
) -> FinderRun | None:
    """Start a background run for the plan (no ownership check: routes decide who may).

    One active run per plan (the partial unique index is the lock): if one is active, that run
    is returned and nothing starts. None when the plan has no current snapshot. The worker is a
    daemon thread with its own DB connection (``connect``, default: the same database file)
    and its own engine (``env_factory``). ``spawn=False`` creates the queued row only.
    """
    if trigger not in TRIGGERS:
        raise ValueError(f"trigger must be one of {TRIGGERS}")
    plan = planner.get_plan(conn, plan_id)
    if plan.current_snapshot_id is None:
        return None
    sweep_stale_runs(conn)
    run_id, created = _create_run(conn, plan, trigger, max_evals)
    if created and spawn and _claim_slot(run_id):
        # a free slot: start the worker now (over the cap the run stays queued and a
        # finishing worker takes it, see _worker)
        try:
            opener = connect
            if opener is None:
                path = _db_path(conn)
                if path is None:
                    raise ValueError("start_finder needs connect= for an in-memory database")
                opener = lambda: db.connect(path)  # noqa: E731
            # opened here, used by the worker thread (connections allow cross-thread use)
            worker_conn = opener()
        except ValueError:
            _abandon(conn, run_id)
            raise
        except Exception:
            log.exception("planner finder: cannot open the worker's database connection")
            _abandon(conn, run_id)
            return get_run(conn, run_id)
        thread = threading.Thread(
            target=_worker,
            args=(worker_conn, run_id, plan_id, env_factory, max_evals),
            daemon=True,
            name=f"planner-finder-{plan_id}",
        )
        try:
            thread.start()
        except RuntimeError:
            log.exception("planner finder: cannot start the worker thread")
            worker_conn.close()
            _abandon(conn, run_id)
    return get_run(conn, run_id)


def _abandon(conn: sqlite3.Connection, run_id: int) -> None:
    """The worker could not start: give the slot back and fail the run."""
    _release_slot()
    with _SCHED:
        _claimed.discard(run_id)
    _finish(conn, run_id, "failed", error=ERR_FAILED)


def _run_once(conn: sqlite3.Connection, run_id: int, plan_id: int, env_factory: EnvFactory) -> None:
    status = conn.execute(
        "SELECT status FROM planner_finder_runs WHERE id = ?", (run_id,)
    ).fetchone()
    if status is None or status["status"] != "queued":
        return  # swept or taken meanwhile: no engine for it
    conn.execute(
        "UPDATE planner_finder_runs SET phase = 'starting', heartbeat_at = ? "
        "WHERE id = ? AND status = 'queued'",
        (_iso(), run_id),
    )
    env: FinderEnv | None = None
    try:
        plan = planner.get_plan(conn, plan_id)
        env = env_factory(conn, plan)
        execute_run(conn, run_id, env)
    except Exception:
        log.exception("planner finder run %s crashed", run_id)
        _finish(conn, run_id, "failed", error=ERR_FAILED)
    finally:
        if env is not None and env.close is not None:
            try:
                env.close()
            except Exception:
                log.warning("planner finder run %s: closing the environment failed", run_id)


def _followup(conn: sqlite3.Connection, run_id: int, max_evals: int) -> int | None:
    """Queue ONE follow-up run when ``run_id`` ended stale (the snapshot or the carry changed
    meanwhile) or was flagged ``rerun`` by a trigger it absorbed; None when none is needed."""
    row = conn.execute("SELECT * FROM planner_finder_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None or row["status"] == "failed":
        return None
    plan = planner.get_plan(conn, int(row["plan_id"]))
    if plan.current_snapshot_id is None:
        return None
    moved = row["snapshot_id"] != plan.current_snapshot_id or row["carry_hash"] != _carry_hash(
        planner.get_carry_code(conn, plan.id)
    )
    if not moved and not row["rerun"]:
        return None
    trigger = str(row["rerun_trigger"] or row["trigger"])
    new_id, created = _create_run(conn, plan, trigger, max_evals)
    return new_id if created else None


def _pick_queued_locked(conn: sqlite3.Connection) -> tuple[int, int] | None:
    """The oldest queued run no thread has taken, claimed for the caller; (run id, plan id).
    The caller holds ``_SCHED``."""
    try:
        rows = conn.execute(
            "SELECT id, plan_id FROM planner_finder_runs WHERE status = 'queued' ORDER BY id"
        ).fetchall()
    except sqlite3.Error:
        log.warning("planner finder: cannot read the waiting line", exc_info=True)
        return None
    for row in rows:
        if int(row["id"]) not in _claimed:
            _claimed.add(int(row["id"]))
            return int(row["id"]), int(row["plan_id"])
    return None


def _worker(
    conn: sqlite3.Connection,
    run_id: int,
    plan_id: int,
    env_factory: EnvFactory,
    max_evals: int = MAX_EVALS,
) -> None:
    """One worker thread = one slot. It runs its run (plus the follow-ups of that run), then
    takes the oldest queued run of the server until none is waiting, and only then gives the
    slot back (the check and the release happen under one lock, so a run queued meanwhile is
    never left without a worker)."""
    global _workers_active
    released = False
    chain: list[int] = [run_id]
    try:
        while True:
            try:
                for _ in range(FOLLOWUPS_MAX + 1):
                    _run_once(conn, run_id, plan_id, env_factory)
                    nxt = _followup(conn, run_id, max_evals)
                    if nxt is None:
                        break
                    with _SCHED:
                        _claimed.add(nxt)  # this worker runs it next
                    chain.append(nxt)
                    run_id = nxt
            except Exception:
                log.exception("planner finder worker for plan %s crashed", plan_id)
                try:
                    _finish(conn, run_id, "failed", error=ERR_FAILED)
                except sqlite3.Error:
                    log.debug("could not mark the run failed", exc_info=True)
            with _SCHED:
                _claimed.difference_update(chain)
            chain = []
            with _SCHED:
                taken = _pick_queued_locked(conn)
                if taken is None:
                    _workers_active = max(0, _workers_active - 1)
                    released = True
                    break
            run_id, plan_id = taken
            chain = [run_id]
    finally:
        with _SCHED:
            _claimed.difference_update(chain)
            if not released:
                _workers_active = max(0, _workers_active - 1)
        conn.close()


def run_sync(
    conn: sqlite3.Connection, plan_id: int, trigger: str, env: FinderEnv
) -> FinderRun | None:
    """Create a run and execute it in this thread (CLI ``planner find``, tests). The env's
    engine is closed afterwards in every path. An already active run of the plan is returned
    untouched."""
    try:
        if trigger not in TRIGGERS:
            raise ValueError(f"trigger must be one of {TRIGGERS}")
        plan = planner.get_plan(conn, plan_id)
        if plan.current_snapshot_id is None:
            return None
        sweep_stale_runs(conn)
        run_id, created = _create_run(conn, plan, trigger, env.max_evals)
        if not created:
            return get_run(conn, run_id)
        return execute_run(conn, run_id, env)
    finally:
        if env.close is not None:
            env.close()


def _finish(
    conn: sqlite3.Connection,
    run_id: int,
    status: str,
    *,
    error: str | None = None,
    note: str | None = None,
) -> None:
    conn.execute(
        "UPDATE planner_finder_runs SET status = ?, error = ?, finished_at = ?, heartbeat_at = ?, "
        "budget_note = COALESCE(?, budget_note) WHERE id = ? AND status IN ('queued','running')",
        (status, error, _iso(), _iso(), note, run_id),
    )


# --------------------------------------------------------------------------- context


@dataclass
class Context:
    conn: sqlite3.Connection
    plan: planner.Plan
    snapshot: planner.Snapshot
    xml: str
    base_stats: dict[str, float | None]
    base_sources: dict[str, list[tuple[str, float]]]
    base: pv.Measure
    items: dict[str, EquippedItem]
    targets: list[planner.Target]
    targets_norm: list[dict[str, Any]]
    steps: list[planner.Step]
    book: dict[str, float]
    level: int
    gaps: list[dict[str, Any]]
    carry_xml: str | None = None
    base_buffs: str | None = None
    base_dps_without: float | None = None
    # the goal snapshot (spec 2026-12-25 §4.2): XML, its items and its stored stats; all unset
    # when the plan has no goal or the engine refuses it
    goal_xml: str | None = None
    goal_items: dict[str, EquippedItem] = field(default_factory=dict)
    goal_stats: dict[str, float | None] = field(default_factory=dict)
    # the config every evaluation uses (default-ON options forced off, V-10) and what that did
    config: conds.ConfigPlan = field(default_factory=conds.ConfigPlan)
    assumed_off: list[dict[str, Any]] = field(default_factory=list)

    @property
    def support(self) -> bool:
        """The build is played for its carry: what it does for the group comes before EHP."""
        return self.carry_xml is not None


def _gear_slots(items: dict[str, EquippedItem]) -> list[str]:
    return [
        s
        for s in items
        if not s.startswith(_EQUIPMENT_SKIP) and "Swap" not in s and " Set " not in s
    ]


# --------------------------------------------------------------------------- the runner


class Runner:
    """One run: budgets, scoring, collection, progress. The market module calls into it."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        run_id: int,
        ctx: Context,
        env: FinderEnv,
        started: float | None = None,
    ) -> None:
        self.conn = conn
        self.run_id = run_id
        self.ctx = ctx
        self.env = env
        self.engine = env.engine
        self.evals = 0
        self.market_done = 0
        self.market_total = 0
        self.notes: list[str] = []
        self.dropped: list[tuple[str, list[str]]] = []
        self.options: dict[str, Option] = {}
        # near misses by variant key (spec 2026-12-25 §4.3), at most NEAR_PER_SLOT each
        self.near: dict[str, Near] = {}
        # "You decide" options: charms, removed active gems (spec §4.2); never ranked
        self.decide: list[Option] = []
        self.goal_missing: list[dict[str, str]] = []
        # the evaluation of the latest scoring, also when it broke a rule: the route says why
        self.last_result: EvalResult | None = None
        # the route to the goal (planner_combos.build_route); None without a goal
        self.route: dict[str, Any] | None = None
        self.reserve_s = 0.0
        self.reserve_evals = 0
        self.lever_evals: dict[str, int] = {}
        self.lever = ""
        self.engine_errors = 0
        # the setup before the first lever (base evaluations, config listing) counts as run time
        self._started = env.clock() if started is None else started
        self._last_beat = 0.0
        # bases under other configs (condition on/off values): config key -> (stats, measure, buffs)
        self._bases: dict[tuple, tuple[dict[str, float | None], pv.Measure, str | None]] = {}

    # budget ---------------------------------------------------------------------------

    def check_budget(self) -> None:
        if (
            self.evals >= self.env.max_evals - self.reserve_evals
            or self.env.clock() - self._started > self.env.max_seconds - self.reserve_s
        ):
            raise BudgetReached

    def spend(self, n: int = 1) -> None:
        self.check_budget()
        self.evals += n
        self.lever_evals[self.lever] = self.lever_evals.get(self.lever, 0) + n
        if self.env.clock() - self._last_beat >= HEARTBEAT_EVERY_S:
            self.progress(self.lever)

    def lever_room(self, lever: str) -> bool:
        """False once the lever used its share of evaluations (noted as partial)."""
        if self.lever_evals.get(lever, 0) < LEVER_EVAL_CAPS.get(lever, self.env.max_evals):
            return True
        self.note(f"partial: {lever} capped")
        return False

    def trade_client(self) -> TradeClient:
        """The trade client, told to wait no longer than the run has time left."""
        trade = self.env.trade
        if trade is None:
            raise TradeError("trade not available")
        if hasattr(trade, "max_wait_s"):
            left = self.env.max_seconds - self.reserve_s - (self.env.clock() - self._started)
            # a longer wait would reach STALE_HEARTBEAT_S and the run would count as dead
            trade.max_wait_s = min(max(1.0, left), MAX_TRADE_WAIT_S)
        return trade

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def progress(self, phase: str) -> None:
        self._last_beat = self.env.clock()
        searches = self.env.trade.searches if self.env.trade is not None else 0
        self.conn.execute(
            "UPDATE planner_finder_runs SET phase = ?, evals = ?, searches = ?, market_done = ?, "
            "market_total = ?, heartbeat_at = ? WHERE id = ?",
            (phase, self.evals, searches, self.market_done, self.market_total, _iso(), self.run_id),
        )

    # scoring --------------------------------------------------------------------------

    def variant_xml(self, variant: Variant) -> str:
        """The build XML the variant is measured on: the run's XML, or it with the variant's
        gem/attribute edits applied. WHY never cached: a gem edit changes a few bytes of a big
        document, and the same variant is scored under several configs."""
        if variant.edits is None:
            return self.ctx.xml
        return apply_edits(self.ctx.xml, variant.edits)

    def _evaluate(self, variant: Variant, cfg: dict[str, bool] | None = None) -> EvalResult | None:
        self.spend(1)
        try:
            xml = self.variant_xml(variant)  # inside the try: a bad edit rejects the variant
            return self.engine.evaluate(
                xml,
                variant.swaps,
                variant.custom_mods,
                tree=variant.tree,
                **_cfg_kwargs(self.ctx.config.overrides if cfg is None else cfg),
            )
        except EngineUnavailable:
            raise
        except EngineInputError as exc:
            log.debug("advisor: variant %s rejected: %s", variant.key, exc)
            return None
        except EngineError as exc:
            self.engine_errors += 1
            log.warning("advisor: engine error on %s: %s", variant.key, exc)
            if self.engine_errors > ENGINE_ERRORS_MAX:
                raise
            return None

    def _dps(
        self,
        variant: Variant,
        stats: dict[str, float | None],
        cfg: dict[str, bool],
        base: pv.Measure,
        base_buffs: str | None,
    ) -> float | None:
        ctx = self.ctx
        if ctx.carry_xml is None:
            own = stats.get("DamageDPS")
            return float(own) if isinstance(own, int | float) and own > 0 else None
        self.spend(1)
        buffs = self.engine.export_buffs(
            self.variant_xml(variant),
            variant.swaps,
            variant.custom_mods,
            tree=variant.tree,
            **_cfg_kwargs(cfg),
        )
        if buffs == base_buffs:
            return base.dps  # defence-only change: the carry gets the same buffs
        self.spend(1)
        out = self.engine.evaluate(ctx.carry_xml, imported_buffs=buffs).stats.get("DamageDPS")
        return float(out) if isinstance(out, int | float) and out > 0 else None

    def base_for(
        self, cfg: dict[str, bool]
    ) -> tuple[dict[str, float | None], pv.Measure, str | None]:
        """The unchanged build under ``cfg``: (stats, measure, exported buffs). The run's own
        config is the context's; others (a condition flipped) are evaluated once."""
        ctx = self.ctx
        if cfg == ctx.config.overrides:
            return ctx.base_stats, ctx.base, ctx.base_buffs
        key = tuple(sorted(cfg.items()))
        if key not in self._bases:
            self.spend(1)
            result = self.engine.evaluate(ctx.xml, **_cfg_kwargs(cfg))
            buffs: str | None = None
            dps: float | None
            if ctx.carry_xml is not None:
                self.spend(2)
                buffs = self.engine.export_buffs(ctx.xml, **_cfg_kwargs(cfg))
                got = self.engine.evaluate(ctx.carry_xml, imported_buffs=buffs).stats
                dps = got.get("DamageDPS")
            else:
                dps = result.stats.get("DamageDPS")
            dps = float(dps) if isinstance(dps, int | float) and dps > 0 else None
            self._bases[key] = (dict(result.stats), pv.measure(result.stats, dps), buffs)
        return self._bases[key]

    def score(self, variant: Variant, cost: costs.Cost) -> Option | None:
        """Evaluate a variant; None when it fails, breaks a hard rule or cannot be scored.

        Runs under the run's config (default-ON options assumed off, V-10). The config options
        the variant's new lines depend on and the skills it takes away are noted on the variant
        (``cond_vars``, ``loses``); ``attach_needs`` later measures them for stored options.
        """
        scored = self._score_with(variant, cost, self.ctx.config.overrides)
        if scored is None:
            return None
        option, result = scored
        ctx = self.ctx
        variant.cond_vars = conds.new_condition_vars(result.conditions, ctx.config.base_lines)
        variant.loses = conds.lost_sources(variant.swaps, ctx.config.sources)
        return option

    def _score_with(
        self,
        variant: Variant,
        cost: costs.Cost,
        cfg: dict[str, bool],
        *,
        record_drops: bool = True,
    ) -> tuple[Option, EvalResult] | None:
        """One scoring under ``cfg``. A re-scoring under a flipped option (``record_drops``
        False) must not list the variant again in ``dropped``."""
        ctx = self.ctx
        base_stats, base, base_buffs = self.base_for(cfg)
        result = self.last_result = self._evaluate(variant, cfg)
        if result is None:
            return None
        if variant.tree is not None:
            # keep PoB's actual path nodes (the lever only knows the target node) for the viewer
            delta = result.info.get("tree_delta")
            if isinstance(delta, dict):
                variant.tree_delta = {
                    "added": [int(i) for i in delta.get("added", [])],
                    "removed": [int(i) for i in delta.get("removed", [])],
                }
        found = pv.breaks(base_stats, result.stats, ctx.targets_norm)
        variant.gives_up, group = self._given_up(variant)
        if ctx.support and not variant.meta.get("decide"):
            # the job first: no EHP makes up for weaker curses or a lost group effect
            found += support.stat_breaks(base_stats, result.stats)
            found += [f"gives up: {line}" for line in group]
        if found:
            if record_drops:
                self.dropped.append((variant.key, found))
                own = result.stats.get("DamageDPS") if ctx.carry_xml is None else base.dps
                near_dps = float(own) if isinstance(own, int | float) and own > 0 else None
                # lost damage is never repaired by another change: no near miss then
                lost = pv.damage_lost(base, pv.measure(result.stats, near_dps))
                if pv.fixable(found) and not lost:
                    # a near miss: the stats are known, only a linked carry's damage is assumed
                    # unchanged (no extra evaluation)
                    # score() sets these only for variants that pass; a combination needs them
                    variant.cond_vars = conds.new_condition_vars(
                        result.conditions, ctx.config.base_lines
                    )
                    variant.loses = conds.lost_sources(variant.swaps, ctx.config.sources)
                    near = Option(
                        variant,
                        dict(result.stats),
                        pv.value(
                            base,
                            pv.measure(result.stats, near_dps),
                            base_stats,
                            result.stats,
                            ctx.targets_norm,
                            support=ctx.support,
                        ),
                        cost,
                        pv.gap_changes(base_stats, result.stats, ctx.targets_norm),
                    )
                    self._keep_near(near, found)
            return None
        try:
            dps = self._dps(variant, result.stats, cfg, base, base_buffs)
        except EngineUnavailable:
            raise
        except (EngineError, EngineInputError) as exc:
            log.warning("advisor: carry scoring failed for %s: %s", variant.key, exc)
            self.engine_errors += 1
            if self.engine_errors > ENGINE_ERRORS_MAX:
                raise
            return None
        new_measure = pv.measure(result.stats, dps)
        if pv.damage_lost(base, new_measure):
            if record_drops:
                self.dropped.append((variant.key, [pv.T_DAMAGE_LOST]))
            return None
        weaker = support.carry_break(base.dps, dps) if ctx.support else ""
        if weaker and not variant.meta.get("decide"):
            if record_drops:
                self.dropped.append((variant.key, [weaker]))
            return None
        breakdown = pv.value(
            base, new_measure, base_stats, result.stats, ctx.targets_norm, support=ctx.support
        )
        gaps = pv.gap_changes(base_stats, result.stats, ctx.targets_norm)
        if cfg == ctx.config.overrides:  # not for a re-scoring under a flipped option
            variant.side_losses = pv.side_losses(
                base, new_measure, base_stats, result.stats, carry=ctx.carry_xml is not None
            )
        return Option(variant, dict(result.stats), breakdown, cost, gaps), result

    def _given_up(self, variant: Variant) -> tuple[list[dict[str, str]], list[str]]:
        """(every line the swapped items lose, those that worked for the group)."""
        rows: list[dict[str, str]] = []
        group: list[str] = []
        for swap in variant.swaps:
            worn = self.ctx.items.get(swap.slot)
            if worn is None:
                continue
            lines = support.given_up(worn.text, swap.item_text)
            group += support.group_losses(lines)
            rows += [{"slot": swap.slot, "line": support.shown(ln), "effect": ""} for ln in lines]
        return rows[: support.MAX_LINES], group

    def attach_effects(self, options: Sequence[Option]) -> None:
        """Say for every line the stored options give up what it does for this build: the build
        is measured once without that line. Lines PoB sees no effect for are named as such."""
        cache: dict[tuple[str, str], str] = {}
        for row_option in options:
            for row in row_option.variant.gives_up:
                key = (row["slot"], row["line"])
                if key not in cache:
                    try:
                        cache[key] = self._line_effect(*key)
                    except BudgetReached:
                        log.info("advisor: budget reached before all given-up lines were measured")
                        return
                row["effect"] = cache[key]

    def _line_effect(self, slot: str, shown: str) -> str:
        ctx = self.ctx
        worn = ctx.items[slot]
        line = next((x for x in support.given_up(worn.text, "") if support.shown(x) == shown), None)
        text = support.without_line(worn.text, line) if line is not None else None
        if text is None:
            return ""
        probe = Variant("probe", slot, shown, f"probe:{slot}:{shown}", swaps=[Swap(slot, text)])
        cfg = ctx.config.overrides
        result = self._evaluate(probe, cfg)
        if result is None:
            return ""
        try:
            dps = self._dps(probe, result.stats, cfg, ctx.base, ctx.base_buffs)
        except EngineUnavailable:
            raise
        except (EngineError, EngineInputError):
            log.info("advisor: the effect of %r on the carry could not be measured", shown)
            return ""
        carry = "the carry's damage" if ctx.support else "your damage"
        return pv.effect_text(
            ctx.base, pv.measure(result.stats, dps), ctx.base_stats, result.stats, carry
        )

    def attach_needs(self, option: Option) -> None:
        """Fill ``variant.needs`` (V-9): per condition the variant's new lines depend on, its
        value with the option on and off. The run scored it under its config (so one of the two
        values is already known); the other costs one more scoring under the flipped option.
        Options whose flip changes nothing (PoB computes the condition itself) are not listed.
        """
        variant, ctx = option.variant, self.ctx
        cfg = ctx.config
        needs: list[dict[str, Any]] = []
        for var in variant.cond_vars[: conds.MAX_NEEDS]:
            on_now = cfg.state(var)
            other: float | None = None
            try:
                flipped = self._score_with(
                    variant, option.cost, {**cfg.overrides, var: not on_now}, record_drops=False
                )
                other = flipped[0].value_u if flipped is not None else None
            except BudgetReached:
                log.info("advisor: budget reached before the %s values of %s", var, variant.key)
            except (EngineError, EngineInputError):
                log.warning("advisor: condition scoring failed for %s", variant.key, exc_info=True)
            if other is not None and abs(other - option.value_u) < conds.MIN_NEED_DIFF:
                continue
            # an option the player ticked in PoB is their own assumption: like a confirmed one
            origin = cfg.origin(var)
            needs.append(
                {
                    "config_var": var,
                    "text": conds.plain_text(var, cfg.labels),
                    "source": conds.need_source(conds.source_text(var, cfg.sources), origin),
                    "value_on": option.value_u if on_now else other,
                    "value_off": other if on_now else option.value_u,
                    "confirmed": bool(origin),
                    "origin": origin,  # "plan" | "pob" | "" (only assumed off)
                }
            )
        variant.needs = needs

    def collect(self, option: Option) -> None:
        """Keep an option; per key only the better one (by U) survives."""
        old = self.options.get(option.variant.key)
        if old is None or option.value_u > old.value_u:
            self.options[option.variant.key] = option

    def _keep_near(self, near: Option, reasons: list[str]) -> None:
        """Keep a near miss; per slot the ``NEAR_PER_SLOT`` highest-U ones survive. A "You
        decide" variant is none: near misses feed the combinations, which are ranked."""
        if near.variant.meta.get("decide"):
            return
        key = near.variant.key
        old = self.near.get(key)
        if old is not None and near.value_u <= old.option.value_u:
            return
        self.near[key] = Near(near, list(reasons))
        slot = near.variant.slot
        in_slot = sorted(
            (n for n in self.near.values() if n.option.variant.slot == slot),
            key=lambda n: -n.option.value_u,
        )
        for keep in in_slot[NEAR_PER_SLOT:]:
            del self.near[keep.option.variant.key]


# --------------------------------------------------------------------------- generators


def _line_text(text: str, value: float | int | None) -> str:
    """A modifier line with its (min-max) range replaced by ``value``."""
    if value is None:
        return text
    import re

    return re.sub(r"\(-?\d+(?:\.\d+)?-(-?\d+(?:\.\d+)?)\)", lambda _m: f"{value:g}", text, count=1)


def _targeted_down(line_text: str, targets: list[dict[str, Any]]) -> bool:
    for t in targets:
        word = _RES_WORDS.get(t["stat"])
        if t["op"] == "<=" and word and word in line_text:
            return True
    return False


@dataclass
class _LineFilter:
    """One rolled line of a worn unique as a trade filter (a real copy has to keep it)."""

    line: pv_variants.RolledLine
    side: str  # "min" | "max"
    value: float
    sid: str | None
    lo: float
    hi: float
    target: bool = False  # the line being rolled (the others are held)


@dataclass
class _RollCandidate:
    variant: Variant
    option: Option
    slot: str
    item: EquippedItem
    unique: bool
    r: float
    shown: float | None
    lo: float
    hi: float
    stat_line: str
    group: str
    filters: list[_LineFilter]


def _line_filters(
    runner: Runner, item: EquippedItem, target: pv_variants.RolledLine, r: float
) -> list[_LineFilter]:
    """Filters for copies of a worn unique: the rolled line at its goal (``min`` at the top
    roll, ``max`` at the bottom one) and every OTHER rolled line held at least where it is now
    (``max`` instead when the line is one a ``<=`` target wants down). Lines without a trade
    stat id are skipped: the real copies are evaluated in PoB anyway."""
    ctx = runner.ctx
    out: list[_LineFilter] = []
    for ln in pv_variants.rolled_lines(item.text):
        if ln.kind not in ("implicit", "explicit") or len(ln.ranges) != 1:
            continue
        if ln.index == target.index:
            value = pv_variants.displayed_value(ln, r)
            side = "min" if r >= 1.0 else "max"
        else:
            value = pv_variants.displayed_value(ln)
            side = "max" if _targeted_down(ln.text, ctx.targets_norm) else "min"
        if not isinstance(value, int | float):
            continue
        group = "implicit" if ln.kind == "implicit" else "explicit"
        sid = runner.env.stat_id(_line_text(ln.text, value), group)
        lo, hi = ln.ranges[0]
        out.append(
            _LineFilter(
                ln, side, float(value), sid, min(lo, hi), max(lo, hi), ln.index == target.index
            )
        )
    return out


def _lever_rolls(runner: Runner) -> None:
    ctx = runner.ctx
    runner.lever = "rolls"
    found: list[_RollCandidate] = []
    for slot in list(ctx.items):
        if slot.startswith(_EQUIPMENT_SKIP) or "Swap" in slot or " Set " in slot:
            continue
        item = ctx.items[slot]
        unique = item.rarity.upper() == "UNIQUE"
        if item.corrupted and not unique:
            continue  # nothing can reroll it (R3)
        try:
            lines = pv_variants.rolled_lines(item.text)
        except EngineInputError:
            continue
        for ln in lines:
            if ln.kind not in ("implicit", "explicit") or ln.r is None or not ln.ranges:
                continue
            if "fractured" in ln.flags or not 0 < ln.r < 1:
                continue
            goals = [1.0]
            if any(lo < 0 for lo, _hi in ln.ranges) or _targeted_down(ln.text, ctx.targets_norm):
                goals.append(0.0)
            for r in goals:
                if not runner.lever_room("rolls"):
                    return
                try:
                    text = pv_variants.with_range(item.text, ln.index, r)
                except EngineInputError:
                    continue
                shown = pv_variants.displayed_value(ln, r)
                now = pv_variants.displayed_value(ln)
                label = _line_text(ln.text, shown)
                title = f"{item.name}: roll {label} (now {_line_text(ln.text, now)})"
                variant = Variant(
                    "rolls",
                    slot,
                    title,
                    f"rolls:{slot}:{ln.index}:{'max' if r == 1.0 else 'min'}",
                    detail="best possible roll on this line"
                    if r == 1.0
                    else "lowest possible roll on this line",
                    swaps=[Swap(slot, text)],
                    meta={"item": item.name, "line": ln.text, "r": r, "unique": unique},
                )
                option = runner.score(variant, costs.unknown("not priced yet"))
                if option is None or option.value_u < pv.MIN_VALUE:
                    continue
                found.append(
                    _RollCandidate(
                        variant,
                        option,
                        slot,
                        item,
                        unique,
                        r,
                        float(shown) if isinstance(shown, int | float) else None,
                        min(lo for lo, _ in ln.ranges),
                        max(hi for _, hi in ln.ranges),
                        _line_text(ln.text, shown),
                        "implicit" if ln.kind == "implicit" else "explicit",
                        _line_filters(runner, item, ln, r) if unique else [],
                    )
                )
    _price_rolls(runner, found)


def _real_copy(runner: Runner, cand: _RollCandidate) -> Option | None:
    """The cheapest REAL listing of the same unique that is at least as good as the idealised
    roll: it keeps every other rolled line (a +40 lightning copy of a ring that is needed at
    -200 lightning is no copy), passes the hard rules and scores U >= the roll's U. The stored
    option is that listing's own measurement (its item text, its price, its stats)."""
    env = runner.env
    runner.check_budget()
    query = costs.unique_listing_query(
        cand.item.name, cand.item.base, [(f.sid, f.side, f.value) for f in cand.filters if f.sid]
    )
    trade = runner.trade_client()
    result = trade.search(env.league_name, query)
    listings = planner_market.fetch_listings(runner, result, ROLL_LISTINGS)
    quality = cand.item.quality or 0

    def level_quality(text: str) -> str:
        # a bought copy gets the worn item's quality (cheap; the idealised roll has it too)
        if quality <= 0:
            return text
        try:
            return pv_variants.with_quality(text, quality)
        except EngineInputError:
            return text

    options = planner_market.evaluate_listings(
        runner, cand.slot, listings, note="real copy of the same unique", adjust=level_quality
    )
    options.sort(key=lambda o: (o.cost.div if o.cost.div is not None else 1e9, -o.value_u))
    for option in options:
        if option.value_u + ROLL_U_TOLERANCE < cand.option.value_u:
            continue
        url = planner_market.search_page_url(env.league_name, result.id, query)
        cost = costs.Cost(option.cost.div, option.cost.kind, option.cost.note, url)
        variant = Variant(
            "rolls",
            cand.slot,
            cand.variant.title,
            cand.variant.key,
            detail=f"real listing: {cost.note}",
            swaps=option.variant.swaps,
            meta={**cand.variant.meta, "real_listing": True, **option.variant.meta},
        )
        return Option(variant, option.stats, option.breakdown, cost, option.gaps)
    return None


def _estimate_roll(cand: _RollCandidate) -> costs.Cost:
    """A price without a listing: not for corrupted items (no Divine Orb works); a unique's
    orb rerolls EVERY line, so the odds are joint over the lines that matter."""
    if cand.item.corrupted:
        return costs.unknown("price unknown (corrupted unique; no trade price)")
    if cand.shown is None:
        return costs.unknown("price unknown")
    if cand.unique and cand.filters:
        bounds = [costs.Bound(f.lo, f.hi, f.value, upper=f.side == "max") for f in cand.filters]
        return costs.joint_divine_estimate(bounds)
    return costs.divine_estimate(cand.lo, cand.hi, cand.shown, upper=cand.r < 1.0)


def _price_rolls(runner: Runner, found: list[_RollCandidate]) -> None:
    """Prices for the roll options. A unique is priced by REAL listings of the same unique
    (best options first, a few searches); anything without a listing falls back to a Divine
    Orb estimate (rares, and uniques that cannot be searched)."""
    env = runner.env
    found.sort(key=lambda c: -c.option.value_u)
    searches_used = 0
    budget_hit = False
    for cand in found:
        priced: Option | None = None
        searchable = (
            cand.unique
            and not budget_hit
            and env.trade is not None
            and searches_used < PRICED_UNIQUE_ROLLS
            and any(f.target and f.sid for f in cand.filters)
        )
        if searchable:
            searches_used += 1
            try:
                priced = _real_copy(runner, cand)
            except BudgetReached:
                budget_hit = True
            except TradeBudgetExceeded:
                runner.note("partial: trade budget reached")
            except TradeRateLimited:
                runner.note("partial: trade rate limit reached")
            except TradeError as exc:
                log.warning("advisor: roll price search failed: %s", exc)
            else:
                if priced is None:
                    continue  # no safe copy is for sale: not an option
                runner.collect(priced)
                continue
        cand.option.cost = _estimate_roll(cand)
        runner.collect(cand.option)
    if budget_hit:
        raise BudgetReached


def _lever_quality(runner: Runner) -> None:
    ctx = runner.ctx
    runner.lever = "quality"
    for slot in _QUALITY_SLOTS:
        item = ctx.items.get(slot)
        if item is None or item.corrupted or not runner.lever_room("quality"):
            continue
        quality = item.quality or 0
        if quality >= pv_variants.MAX_QUALITY or quality >= costs.MAX_QUALITY:
            continue
        try:
            text = pv_variants.with_quality(item.text, costs.MAX_QUALITY)
        except EngineInputError:
            continue
        variant = Variant(
            "quality",
            slot,
            f"{item.name}: quality {quality}% to {costs.MAX_QUALITY}%",
            f"quality:{slot}",
            swaps=[Swap(slot, text)],
            meta={"item": item.name, "from": quality, "to": costs.MAX_QUALITY},
        )
        cost = costs.quality_cost(ctx.book, slot, item.base, quality, costs.MAX_QUALITY)
        option = runner.score(variant, cost)
        if option is not None and option.value_u >= pv.MIN_VALUE:
            runner.collect(option)


def _lever_catalyst(runner: Runner) -> None:
    ctx = runner.ctx
    runner.lever = "catalyst"
    for slot in _gear_slots(ctx.items):
        if not slot.startswith(("Ring", "Amulet")):
            continue
        item = ctx.items[slot]
        if item.corrupted:
            continue
        best: Option | None = None
        for name in pv_variants.CATALYSTS:
            if not runner.lever_room("catalyst"):
                return
            if item.catalyst == name and (item.catalyst_quality or 0) >= costs.MAX_QUALITY:
                continue
            try:
                text = pv_variants.with_catalyst(item.text, name, costs.MAX_QUALITY)
            except EngineInputError:
                break
            variant = Variant(
                "catalyst",
                slot,
                f"{name} Catalyst on {item.name}",
                f"catalyst:{slot}",
                detail=f"{name} Catalyst at {costs.MAX_QUALITY}% quality",
                swaps=[Swap(slot, text)],
                meta={"item": item.name, "catalyst": name},
            )
            option = runner.score(variant, costs.catalyst_cost(ctx.book, name))
            if option is not None and option.value_u >= pv.MIN_VALUE:
                if best is None or option.value_u > best.value_u:
                    best = option
        if best is not None:
            runner.collect(best)


def _lever_runes(runner: Runner) -> None:
    ctx = runner.ctx
    runner.lever = "runes"
    try:
        runner.spend(1)
        known = runner.engine.rune_names()  # cached per engine
    except EngineUnavailable:
        raise
    except (EngineError, EngineInputError):
        log.warning("advisor: rune names unavailable; runes skipped", exc_info=True)
        return
    for slot in _gear_slots(ctx.items):
        item = ctx.items[slot]
        if item.sockets <= 0 or slot.startswith("Jewel"):
            continue
        unique = item.rarity.upper() == "UNIQUE"
        try:
            runner.spend(1)
            catalog = runner.engine.rune_catalog(ctx.xml, slot)
        except EngineInputError:
            continue
        except EngineUnavailable:
            raise
        except EngineError:
            continue
        families = pv_variants.best_by_family(catalog, ctx.level)
        slot_options: list[Option] = []
        for socket in range(item.sockets):
            current = item.runes[socket] if socket < len(item.runes) else "None"
            if item.corrupted and current != "None":
                continue
            for fam in families:
                if not runner.lever_room("runes"):
                    break
                name = str(fam["name"])
                if name == current or (item.corrupted and not fam.get("can_socket_in_corrupted")):
                    continue
                if unique and not fam.get("can_socket_in_unique", False):
                    continue
                try:
                    text = pv_variants.with_rune(item.text, socket, name, known=known)
                except EngineInputError:
                    break
                variant = Variant(
                    "runes",
                    slot,
                    f"{name} in {item.name} (socket {socket + 1})",
                    f"runes:{slot}:{socket}:{name}",
                    detail="; ".join(str(s) for s in fam.get("stats", [])),
                    swaps=[Swap(slot, text)],
                    meta={"item": item.name, "rune": name, "socket": socket, "replaces": current},
                )
                option = runner.score(variant, costs.rune_cost(ctx.book, name))
                if option is not None and option.value_u >= pv.MIN_VALUE:
                    slot_options.append(option)
        slot_options.sort(key=lambda o: -o.value_u)
        for option in slot_options[:RUNES_PER_SLOT]:
            runner.collect(option)


_ELEMENTAL = frozenset({"FireResist", "ColdResist", "LightningResist"})


def _only_overcapped_res(stat_lines: Sequence[Any], over: set[str]) -> bool:
    """True when EVERY stat line of a passive is a resistance line and every resistance it
    names is overcapped (so dropping the node costs nothing else; "all Elemental
    Resistances" needs all three elements overcapped)."""
    if not stat_lines:
        return False
    for raw in stat_lines:
        line = str(raw)
        if "Elemental Resistances" in line:
            named = set(_ELEMENTAL)
        else:
            named = {key for key, word in _RES_WORDS.items() if word in line}
        if not named or not named <= over or "resistance" not in line.lower():
            return False
    return True


def _lever_tree(runner: Runner) -> None:
    ctx = runner.ctx
    runner.lever = "tree"
    runner.spend(1)
    try:
        info = runner.engine.tree_info(ctx.xml, 6)
    except EngineUnavailable:
        raise
    except (EngineError, EngineInputError):
        return
    over = {
        key
        for key in ("FireResist", "ColdResist", "LightningResist", "ChaosResist")
        if (ctx.base_stats.get(key + "OverCap") or 0) > 0
    }
    # (a) nodes that only feed an overcapped resistance
    for node in info.get("allocated", []):
        if (
            node.get("ascendancy")
            or node.get("free")
            or node.get("type") not in ("Normal", "Notable")
        ):
            continue  # quest rewards ("free") cost no point, so dropping them frees none
        if int(node.get("depends", 1) or 1) > 1:
            continue
        if not _only_overcapped_res(node.get("stats", []), over):
            continue
        if not runner.lever_room("tree"):
            break
        variant = Variant(
            "tree",
            "Passive tree",
            f"Respec: drop {node['name']}",
            f"tree:drop:{node['id']}",
            detail="frees a passive point; the resistance it gave is overcapped",
            tree={"dealloc": [int(node["id"])]},
            meta={"dealloc": [node["name"]], "points": 1},
        )
        option = runner.score(variant, costs.respec(1))
        if option is not None and option.value_u >= pv.MIN_VALUE:
            runner.collect(option)
    candidates = [
        c
        for c in info.get("candidates", [])
        if c.get("type") in ("Notable", "Keystone") and not c.get("ascendancy")
    ]
    candidates.sort(key=lambda c: (int(c.get("path_length", 99)), int(c["id"])))
    _respecs(runner, info, candidates)


def _respecs(runner: Runner, info: dict[str, Any], candidates: list[dict[str, Any]]) -> None:
    """(b) A notable in exchange for the passives the build misses least. Never "allocate this"
    alone: an export does not say reliably how many points are unspent, so every passive to take
    comes with the ones to give back."""
    ends = [
        n
        for n in info.get("allocated", [])
        if not n.get("ascendancy")
        and not n.get("free")
        and n.get("type") in ("Normal", "Notable")
        and int(n.get("depends", 1) or 1) <= 1
    ]
    cheap: list[tuple[float, dict[str, Any]]] = []
    for node in ends[:RESPEC_DROPS]:
        if not runner.lever_room("tree"):
            break
        probe = Variant(
            "tree",
            "Passive tree",
            f"Drop {node['name']}",
            f"tree:probe:{node['id']}",
            tree={"dealloc": [int(node["id"])]},
        )
        option = runner.score(probe, costs.respec(1))
        if option is not None:  # None: a cap, a requirement, a curse, ... depends on it
            cheap.append((option.value_u, node))
    cheap.sort(key=lambda c: (-c[0], int(c[1]["id"])))
    for cand in [c for c in candidates if int(c["path_length"]) <= RESPEC_POINTS][:RESPEC_TAKES]:
        points = int(cand["path_length"])
        usable = [node for _u, node in cheap]
        for _try in range(RESPEC_TRIES):
            drop = usable[:points]
            if len(drop) < points or not runner.lever_room("tree"):
                break
            variant = _respec_variant(cand, drop)
            option = runner.score(variant, costs.respec(2 * points))
            if option is None or option.value_u < pv.MIN_VALUE:
                break
            delta = variant.tree_delta or {}
            removed = set(delta.get("removed", []))
            if len(delta.get("added", [])) <= len(removed):
                runner.collect(option)
                break
            # a dropped passive is on the way to the notable, so PoB kept it: give back another
            on_path = {int(n["id"]) for n in drop} - removed
            if not on_path:  # PoB took a longer way instead
                points = len(delta.get("added", []))
            usable = [n for n in usable if int(n["id"]) not in on_path]


def _respec_variant(cand: dict[str, Any], drop: list[dict[str, Any]]) -> Variant:
    names = [str(n["name"]) for n in drop]
    ids = [int(n["id"]) for n in drop]
    points = len(drop)
    return Variant(
        "tree",
        "Passive tree",
        f"Swap {names[0]} for {cand['name']}"
        if points == 1
        else f"Take {cand['name']} ({points} points), drop {', '.join(names)}",
        f"tree:swap:{'+'.join(map(str, ids))}:{cand['id']}",
        detail="; ".join(str(s) for s in cand.get("stats", [])),
        tree={"dealloc": ids, "alloc": [int(cand["id"])]},
        meta={"dealloc": names, "alloc": [cand["name"]], "points": 2 * points},
    )


def _lever_goal(runner: Runner) -> None:
    runner.lever = "goal"
    if runner.ctx.goal_xml is None:
        return
    planner_goal.lever_goal(runner)


def _lever_replace(runner: Runner) -> None:
    runner.lever = "replace"
    planner_market.sweep(runner, runner.env.market_slots)


def _lever_combo(runner: Runner) -> None:
    """Combinations, then the route, in the time the early levers left (spec §4.5)."""
    planner_combos.lever_combo(runner)
    runner.route = planner_combos.build_route(runner)


_LEVER_FUNCS: dict[str, Callable[[Runner], None]] = {
    "rolls": _lever_rolls,
    "quality": _lever_quality,
    "catalyst": _lever_catalyst,
    "runes": _lever_runes,
    "tree": _lever_tree,
    "goal": _lever_goal,
    "replace": _lever_replace,
    "combo": _lever_combo,
}


def _reserves(env: FinderEnv) -> bool:
    """True when the run keeps part of its budget for combinations and the route: only when
    "combo" is configured AND implemented, and only with a budget big enough for the reserve to
    mean something (tiny test budgets run without one)."""
    return (
        "combo" in env.levers
        and "combo" in _LEVER_FUNCS
        and (env.max_seconds > 2 * RESERVE_S and env.max_evals > 2 * RESERVE_EVALS)
    )


# --------------------------------------------------------------------------- execution


class _Superseded(Exception):
    """The plan's carry changed between queueing and starting the run."""


def _context(
    conn: sqlite3.Connection,
    plan: planner.Plan,
    env: FinderEnv,
    counter: list[int],
    row: sqlite3.Row,
) -> Context:
    """The run's inputs: the snapshot the run was queued for (not whatever is current now; a
    newer one makes this run stale and queues a follow-up) and the carry it was queued with."""
    if row["snapshot_id"] is None:
        raise LookupError(ERR_NO_CURRENT)
    try:
        snapshot = planner.get_snapshot(conn, int(row["snapshot_id"]))
    except KeyError as exc:
        raise LookupError(ERR_NO_CURRENT) from exc
    if _carry_hash(planner.get_carry_code(conn, plan.id)) != row["carry_hash"]:
        raise _Superseded
    xml = snapshot.xml
    engine = env.engine
    config = conds.build_config(engine, xml, plan.confirmed_conditions)
    counter[0] += config.calls
    cfg_kw = _cfg_kwargs(config.overrides)
    counter[0] += 1
    default_result = base_result = engine.evaluate(xml)
    if cfg_kw:  # V-10: the base is measured with PoB's default-ON assumptions switched off
        counter[0] += 1
        base_result = engine.evaluate(xml, **cfg_kw)
    items = engine.item_texts(xml)
    goal_xml, goal_items, goal_stats = _goal_of(engine, conn, plan)
    targets = planner.active_targets(conn, plan)
    targets_norm = [
        {"stat": t.stat, "op": t.op, "value": t.value, "label": t.label} for t in targets
    ]
    try:
        level = int(base_result.info.get("level") or snapshot.info.get("level") or 100)
    except (TypeError, ValueError):
        level = 100
    ctx = Context(
        conn=conn,
        plan=plan,
        snapshot=snapshot,
        xml=xml,
        base_stats=dict(base_result.stats),
        base_sources=dict(base_result.sources),
        base=pv.measure(base_result.stats, None),
        items=items,
        targets=targets,
        targets_norm=targets_norm,
        steps=planner.get_steps(conn, plan.id),
        book=costs.price_book(conn, plan.league_id),
        level=level,
        gaps=pv.base_gaps(base_result.stats, targets_norm),
        config=config,
        assumed_off=_assumed_off(engine, xml, config, default_result, base_result, counter),
        goal_xml=goal_xml,
        goal_items=goal_items,
        goal_stats=goal_stats,
    )
    carry_code = planner.get_carry_code(conn, plan.id)
    if carry_code:
        ctx.carry_xml = code_to_xml(carry_code)
        counter[0] += 3
        ctx.base_buffs = engine.export_buffs(xml, **cfg_kw)
        with_buffs = engine.evaluate(ctx.carry_xml, imported_buffs=ctx.base_buffs).stats
        without = engine.evaluate(ctx.carry_xml).stats
        dps = with_buffs.get("DamageDPS")
        ctx.base = pv.measure(
            base_result.stats, float(dps) if isinstance(dps, int | float) and dps > 0 else None
        )
        dps0 = without.get("DamageDPS")
        ctx.base_dps_without = float(dps0) if isinstance(dps0, int | float) and dps0 > 0 else None
        if ctx.base.dps is None:
            ctx.carry_xml = None  # a carry without damage scores nothing
    else:
        own = base_result.stats.get("DamageDPS")
        ctx.base = pv.measure(
            base_result.stats, float(own) if isinstance(own, int | float) and own > 0 else None
        )
    return ctx


def _goal_of(
    engine: Any, conn: sqlite3.Connection, plan: planner.Plan
) -> tuple[str | None, dict[str, EquippedItem], dict[str, float | None]]:
    """The goal snapshot's XML, its items and its stored stats (spec 2026-12-25 §4.2); all
    unset when the plan has no goal or the engine refuses the goal's XML. ``EngineUnavailable``
    passes through: the whole run has no engine then."""
    try:
        goal = planner.get_goal(conn, plan)
    except KeyError:
        log.warning("advisor: the goal snapshot of plan %s is gone", plan.id)
        return None, {}, {}
    if goal is None:
        return None, {}, {}
    try:
        xml = goal.xml
        return xml, engine.item_texts(xml), dict(goal.stats)
    except EngineUnavailable:
        raise
    except (EngineError, EngineInputError) as exc:
        log.warning("advisor: the goal build of plan %s is refused: %s", plan.id, exc)
        return None, {}, {}


def _ratio(a: float | None, b: float | None) -> float | None:
    if isinstance(a, int | float) and isinstance(b, int | float) and b > 0:
        return float(a) / float(b) - 1.0
    return None


def _assumed_off(
    engine: Any,
    xml: str,
    config: conds.ConfigPlan,
    default_result: EvalResult,
    base_result: EvalResult,
    counter: list[int],
) -> list[dict[str, Any]]:
    """The options PoB assumes ON that the run forces OFF and that change the base build (V-10),
    each with what PoB's assumption would add: [{config_var, label, text, source, ehp_gain,
    dps_gain}]. Options without an effect on this build are not listed."""
    if not config.forced or not conds.stats_differ(default_result.stats, base_result.stats):
        return []
    out: list[dict[str, Any]] = []
    for var in config.forced:
        counter[0] += 1
        try:
            alone = engine.evaluate(xml, config_overrides={var: False}).stats
        except (EngineError, EngineInputError):
            log.warning("advisor: could not measure option %s", var, exc_info=True)
            continue
        if not conds.stats_differ(default_result.stats, alone):
            continue
        out.append(
            {
                "config_var": var,
                "label": config.labels.get(var, var),
                "text": conds.plain_text(var, config.labels),
                "source": conds.source_text(var, config.sources),
                "ehp_gain": _ratio(default_result.stats.get("TotalEHP"), alone.get("TotalEHP")),
                "dps_gain": _ratio(default_result.stats.get("DamageDPS"), alone.get("DamageDPS")),
            }
        )
    return out


def _base_json(ctx: Context, plan: planner.Plan) -> dict[str, Any]:
    gain = None
    if ctx.base.dps and ctx.base_dps_without:
        gain = ctx.base.dps / ctx.base_dps_without - 1.0
    return {
        "ehp": ctx.base.ehp,
        "hit": ctx.base.hit,
        "dps": ctx.base.dps,
        "dps_without_buffs": ctx.base_dps_without,
        "buff_gain": gain,
        "carry_label": plan.carry_label if ctx.carry_xml is not None else None,
        "has_damage": ctx.base.dps is not None,
        "gaps": ctx.gaps,
        # V-10: PoB default-ON options forced off for every number of the run, and the ones the
        # owner confirmed (kept on)
        "forced_off": ctx.assumed_off,
        "confirmed_on": [
            {
                "config_var": v,
                "label": ctx.config.labels.get(v, v),
                "text": conds.plain_text(v, ctx.config.labels),
                "source": conds.source_text(v, ctx.config.sources),
                "origin": "plan",
            }
            for v in ctx.config.confirmed
        ],
    }


def execute_run(conn: sqlite3.Connection, run_id: int, env: FinderEnv) -> FinderRun:
    """Run the advisor for a queued run row: levers in order, patch check, store, finish.

    Never raises: failures end the run as 'failed' with a fixed error text.
    """
    row = conn.execute("SELECT * FROM planner_finder_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise KeyError(f"finder run {run_id} not found")
    plan = planner.get_plan(conn, int(row["plan_id"]))
    started = conn.execute(
        "UPDATE planner_finder_runs SET status = 'running', started_at = ?, heartbeat_at = ?, "
        "max_evals = ? WHERE id = ? AND status = 'queued'",
        (_iso(), _iso(), env.max_evals, run_id),
    )
    if started.rowcount == 0:  # swept (interrupted / failed) or taken by another worker
        log.info("planner finder run %s is no longer queued; not started", run_id)
        return get_run(conn, run_id)
    counter = [0]
    started_at = env.clock()
    runner: Runner | None = None
    try:
        ctx = _context(conn, plan, env, counter, row)
        log.info("planner finder run %s: setup took %.1f s", run_id, env.clock() - started_at)
        runner = Runner(conn, run_id, ctx, env, started=started_at)
        runner.evals = counter[0]
        conn.execute(
            "UPDATE planner_finder_runs SET base_json = ? WHERE id = ?",
            (planner._dumps(_base_json(ctx, plan)), run_id),
        )
        note = ""
        if ctx.goal_xml is not None and "goal" in env.levers and env.trade is not None:
            # the goal lever gets its own share of the trade budget (spec 2026-12-25 §4.5)
            env.trade.max_searches += GOAL_SEARCHES
            env.trade.max_fetches += GOAL_FETCHES
        combo = "combo" in env.levers and "combo" in _LEVER_FUNCS
        if combo and _reserves(env):
            runner.reserve_evals, runner.reserve_s = RESERVE_EVALS, RESERVE_S
        try:
            for lever in LEVERS:
                if lever == "combo" or lever not in env.levers:
                    continue
                runner.progress(lever)
                _LEVER_FUNCS[lever](runner)
        except BudgetReached:
            note = NOTE_BUDGET  # the reserve stays for "combo"
        if combo:
            runner.reserve_evals, runner.reserve_s = 0, 0.0
            try:
                runner.progress("combo")
                _LEVER_FUNCS["combo"](runner)
            except BudgetReached:
                note = NOTE_BUDGET
        notes = [n for n in ([note] if note else []) + runner.notes if n]
        runner.progress("saving")
        _store(conn, runner, run_id)
        runner.progress("done")
        _finish(conn, run_id, "done", note="; ".join(notes))
    except _Superseded:
        log.info("planner finder run %s: the carry changed before it started", run_id)
        _finish(conn, run_id, "interrupted", error=ERR_SUPERSEDED)
    except EngineUnavailable:
        log.warning("planner finder run %s: engine unavailable", run_id)
        _finish(conn, run_id, "failed", error=ERR_ENGINE)
    except LookupError as exc:
        log.warning("planner finder run %s: %s", run_id, exc)
        _finish(conn, run_id, "failed", error=ERR_NO_CURRENT)
    except Exception:
        log.exception("planner finder run %s failed", run_id)
        _finish(conn, run_id, "failed", error=ERR_FAILED)
    finally:
        if runner is not None:
            try:
                runner.progress("done")
            except sqlite3.Error:
                log.debug("final progress write failed", exc_info=True)
    return get_run(conn, run_id)


# --------------------------------------------------------------------------- selection, storage


def _select_singles(
    options: Sequence[Option], budget_div: float | None, gaps: list[dict[str, Any]], places: int
) -> list[Option]:
    """Up to ``places`` options: patch alternatives first, then the top of both views, then
    the cheapest ways to improve each failing check. A combination is never chosen here (it
    has its own places)."""
    chosen: list[Option] = []

    def add(opt: Option) -> None:
        if opt.lever != "combo" and opt not in chosen and len(chosen) < places:
            chosen.append(opt)

    best = pv.rank_best_value(options)[:TOP_PER_VIEW]
    big = pv.rank_biggest(options, budget_div)[:TOP_PER_VIEW]
    for opt in [*best, *big]:
        for alt in opt.alternatives:
            add(alt)
    for opt in [*best, *big]:
        add(opt)
    for gap in gaps:
        key = str(gap["key"])
        closing = sorted(
            (o for o in options if key in o.gap_keys and o.value_u >= pv.MIN_VALUE),
            key=lambda o: (o.cost.div is None, o.cost.div or 0.0, -o.value_u),
        )
        for opt in closing[:GAP_OPTIONS]:
            add(opt)
    return chosen


def select_options(
    options: Sequence[Option], budget_div: float | None, gaps: list[dict[str, Any]]
) -> list[Option]:
    """At most ``MAX_STORED`` options. Up to ``COMBO_PLACES`` of them are kept for the
    combinations (best U first), so 60 good single options cannot crowd them out; places the
    combinations do not use go to the singles. Without combinations this is exactly the
    selection of the singles alone."""
    singles = [o for o in options if o.lever != "combo"]
    combos = sorted(
        (o for o in options if o.lever == "combo"), key=lambda o: (-o.value_u, o.variant.key)
    )[:COMBO_PLACES]
    chosen = _select_singles(singles, budget_div, gaps, MAX_STORED - len(combos))
    return [*chosen, *combos]


def _route_with_ids(
    route: dict[str, Any] | None, stored: Sequence[Option]
) -> dict[str, Any] | None:
    """The route with each step's ``suggestion_id`` added when its option was stored (a step
    whose option the selection left out has none; the page then offers no "add" for it)."""
    if route is None:
        return None
    ids = {o.variant.key: o.suggestion_id for o in stored if o.suggestion_id is not None}
    steps = []
    for step in route.get("steps", []):
        found = ids.get(step.get("suggestion_key"))
        steps.append({**step, "suggestion_id": found} if found is not None else dict(step))
    return {**route, "steps": steps}


def _store(conn: sqlite3.Connection, runner: Runner, run_id: int) -> None:
    ctx = runner.ctx
    options = list(runner.options.values())
    planner_patch.apply_patch_check(options, ctx.steps)
    chosen = select_options(options, ctx.plan.budget_div, ctx.gaps)
    if any(o.variant.cond_vars for o in chosen):
        runner.env.max_evals += NEEDS_EVALS  # the on/off values are not worth a partial result
        runner.env.max_seconds += NEEDS_SECONDS
        for opt in chosen:
            if opt.variant.cond_vars:
                runner.attach_needs(opt)
    if any(o.variant.gives_up for o in chosen):
        runner.env.max_evals += EFFECT_EVALS
        runner.env.max_seconds += NEEDS_SECONDS
        runner.attach_effects(chosen)
    # without a reason it could not be told apart from a ranked option: drop it before the cap
    decide = [o for o in runner.decide if o.variant.meta.get("decide")]
    if len(decide) < len(runner.decide):
        log.warning(
            "advisor: %d you-decide options without a reason", len(runner.decide) - len(decide)
        )
    decide = sorted(decide, key=lambda o: -o.value_u)[:MAX_DECIDE]
    with db.transaction(conn):
        for opt in chosen:
            opt.suggestion_id = _insert_suggestion(conn, run_id, ctx, opt)
        for opt in decide:
            _insert_suggestion(conn, run_id, ctx, opt)
        route = _route_with_ids(runner.route, chosen)
        if route is not None:
            conn.execute(
                "UPDATE planner_finder_runs SET route_json = ? WHERE id = ?",
                (planner._dumps(route), run_id),
            )
        for opt in chosen:
            if opt.patch_json:
                patch = dict(opt.patch_json)
                patch["alternative_ids"] = [
                    a.suggestion_id for a in opt.alternatives if a.suggestion_id is not None
                ]
                # the ones that only partly close the gap (a subset of alternative_ids)
                partly = list(opt.alternatives_partly) + [False] * len(opt.alternatives)
                patch["alternative_partly_ids"] = [
                    a.suggestion_id
                    for a, only_partly in zip(opt.alternatives, partly, strict=False)
                    if only_partly and a.suggestion_id is not None
                ]
                conn.execute(
                    "UPDATE planner_suggestions SET patch_json = ? WHERE id = ?",
                    (planner._dumps(patch), opt.suggestion_id),
                )
        # keep the last few runs of the plan, drop older ones (suggestions cascade)
        conn.execute(
            "DELETE FROM planner_finder_runs WHERE plan_id = ? "
            "AND status NOT IN ('queued','running') "
            "AND id NOT IN (SELECT id FROM planner_finder_runs WHERE plan_id = ? "
            "ORDER BY id DESC LIMIT ?)",
            (ctx.plan.id, ctx.plan.id, RUNS_KEPT),
        )


def _insert_suggestion(conn: sqlite3.Connection, run_id: int, ctx: Context, opt: Option) -> int:
    """One stored row; its id lands on ``opt.suggestion_id`` (the patch check needs it)."""
    cur = conn.execute(
        "INSERT INTO planner_suggestions (run_id, plan_id, lever, slot, title, detail, "
        "variant_json, stats_json, delta_json, value_u, cost_div, net_cost_div, cost_kind, "
        "cost_note, temporary_step_id, patch_warning, patch_json, gaps_json, trade_url) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            ctx.plan.id,
            opt.lever,
            opt.slot,
            opt.title,
            opt.variant.detail,
            planner._dumps(opt.variant.as_json()),
            planner._dumps(opt.stats),
            planner._dumps(opt.breakdown.as_dict()),
            opt.value_u,
            opt.cost.div,
            opt.net_cost_div,
            opt.cost.kind,
            opt.cost.note,
            opt.temporary_step_id,
            opt.patch_warning,
            "{}",
            planner._dumps(opt.gaps),
            opt.cost.trade_url,
        ),
    )
    opt.suggestion_id = int(cur.lastrowid or 0)
    return opt.suggestion_id
