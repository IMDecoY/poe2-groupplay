"""Upgrade advisor routes: panel fragment, "Check again", budget, carry link, and the owner
actions on one stored suggestion (Show, Keep as candidate, Add as step).

Show, Keep and Add read the stored suggestion only: they never call the PoB engine. Reading is
open to every logged-in member; every POST needs the plan's owner (or an admin) and a CSRF token.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from poe2gp import db, gear_view, planner, planner_checks, planner_finder
from poe2gp.auth import User, csrf_protect, require_user
from poe2gp.pob_engine.types import (
    Engine,
    EngineError,
    EngineInputError,
    EvalResult,
)
from poe2gp.web import planner_advisor_view as adv
from poe2gp.web import planner_view as pv
from poe2gp.web import planner_visuals
from poe2gp.web.deps import get_conn, league_dep
from poe2gp.web.planner_routes import (
    EVAL_LIMIT,
    IMPORT_LIMIT,
    LIMIT_MESSAGE,
    NO_ENGINE,
    FinderStart,
    _charge,
    _charge_failure,
    _engine_ok,
    _engine_problem,
    _fail,
    _fragment,
    _owned_plan,
    _plan_or_404,
    _plan_page,
    _plan_url,
    _rate_limited,
    _redirect,
    _targets,
    finder_start,
    planner_engine,
)
from poe2gp.web.pob_import_routes import ImportProblem, code_from_source, pob_fetcher_factory

logger = logging.getLogger(__name__)

router = APIRouter()

BOX_ID = re.compile(r"adv-show-\d{1,12}(-g\d{1,3}|-d)?")

CHECK_LIMIT = 6  # manual advisor runs per plan ...
CHECK_WINDOW = timedelta(hours=1)  # ... per hour (spec 4.8)

CHECK_LIMIT_TEXT = "You can start 6 upgrade checks per plan per hour. Try again a bit later."
NO_CURRENT_TEXT = "Import the character first; the advisor needs a current build."
STALE_SUGGESTION = "That result is out of date. Run a new check first."
NO_TREE_CANDIDATE = (
    "Only a change of one single item can be kept as a candidate. Add it as a step instead."
)
NO_ROUTE_STEP = "That route step cannot be added as a step."
PLAN_CHANGED = "The plan changed in the same moment. Nothing was added, please try again."
START_FAILED = "The upgrade check could not be started. Please try again in a moment."
BAD_BUDGET = "The budget must be a number of divines (0 to 100000), or empty for no limit."


# --------------------------------------------------------------------------- panel


@router.get("/l/{slug}/planner/{plan_id}/advisor", response_class=HTMLResponse)
def advisor_panel(
    request: Request,
    plan_id: int,
    tab: str = "",
    part: str = "",
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    """The advisor section alone (tab switches), or with ``part=status`` only its status line
    (polled while a run is active; the final answer asks the panel to refresh once)."""
    plan = _plan_or_404(conn, league, plan_id)
    ctx = {
        "plan": plan,
        "can_edit": user.is_admin or plan.user_id == user.id,
        "adv": adv.advisor_context(conn, plan, tab),
    }
    if part == "status":
        response = _fragment(request, league, "_planner_advisor_status.html", ctx)
        if not ctx["adv"]["active"]:
            response.headers["HX-Trigger"] = "advisor-refresh"
        return response
    return _fragment(request, league, "_planner_advisor.html", ctx)


def _refund(conn: sqlite3.Connection, plan_id: int) -> None:
    """Give back the newest ``plannerfind`` unit of the plan (a run that could not start)."""
    key = f"plannerfind:{plan_id}"
    with db.transaction(conn):
        conn.execute(
            "DELETE FROM login_attempts WHERE rowid = "
            "(SELECT MAX(rowid) FROM login_attempts WHERE username = ?)",
            (key,),
        )


def _charge_check(conn: sqlite3.Connection, user: User, plan_id: int) -> bool:
    return _charge(
        conn,
        user,
        "plannerfind",
        CHECK_LIMIT,
        1,
        key=f"plannerfind:{plan_id}",
        window=CHECK_WINDOW,
    )


def _kick_limited(
    conn: sqlite3.Connection,
    user: User,
    plan: planner.Plan,
    trigger: str,
    start: FinderStart,
    engine: Engine,
) -> bool:
    """Start a run for a carry change, inside the 6-per-hour limit of the plan. False when the
    limit is reached (the change itself is kept, only the run is skipped)."""
    if not _engine_ok(engine):
        return True
    if not _charge_check(conn, user, plan.id):
        return False
    try:
        run = start(conn, plan.id, trigger)
    except Exception:
        logger.exception("planner advisor: starting a run for plan %s failed", plan.id)
        _refund(conn, plan.id)
        return True
    if run is None:
        _refund(conn, plan.id)
    return True


@router.post("/l/{slug}/planner/{plan_id}/advisor/check")
def advisor_check(
    request: Request,
    plan_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    start: FinderStart = Depends(finder_start),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Owner button "Check again": at most 6 runs per plan per hour."""
    plan = _owned_plan(conn, league, plan_id, user)
    if plan.current_snapshot_id is None:
        return _fail(request, conn, league, user, engine, plan, NO_CURRENT_TEXT, 400)
    if not _engine_ok(engine):
        return _fail(request, conn, league, user, engine, plan, NO_ENGINE, 503)
    latest = planner_finder.latest_run(conn, plan.id)
    if latest is not None and latest.active:
        return _redirect(_plan_url(league, plan.id, notice="advisor_running", anchor="advisor"))
    if not _charge_check(conn, user, plan.id):
        return _fail(request, conn, league, user, engine, plan, CHECK_LIMIT_TEXT, 429)
    try:
        run = start(conn, plan.id, "manual")
    except Exception:
        logger.exception("planner advisor: starting a run for plan %s failed", plan.id)
        _refund(conn, plan.id)
        return _fail(request, conn, league, user, engine, plan, START_FAILED, 503)
    if run is None:
        _refund(conn, plan.id)
        return _fail(request, conn, league, user, engine, plan, NO_CURRENT_TEXT, 400)
    return _redirect(_plan_url(league, plan.id, notice="advisor_started", anchor="advisor"))


# --------------------------------------------------------------------------- budget and carry


@router.post("/l/{slug}/planner/{plan_id}/budget")
def advisor_budget(
    request: Request,
    plan_id: int,
    budget: str = Form("", max_length=20),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    text = budget.strip().replace(",", ".")
    value: float | None = None
    if text:
        try:
            value = float(text)
        except ValueError:
            return _fail(request, conn, league, user, engine, plan, BAD_BUDGET, 400)
    try:
        planner.set_budget(conn, plan.id, user, value)
    except ValueError:
        return _fail(request, conn, league, user, engine, plan, BAD_BUDGET, 400)
    notice = "budget_cleared" if value is None else "budget_saved"
    return _redirect(_plan_url(league, plan.id, notice=notice, anchor="advisor"))


@router.post("/l/{slug}/planner/{plan_id}/carry")
def advisor_carry(
    request: Request,
    plan_id: int,
    source: str = Form("", max_length=250_000),
    label: str = Form("", max_length=200),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    factory: Callable[[], Any] = Depends(pob_fetcher_factory),
    start: FinderStart = Depends(finder_start),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Link or re-import the carry build (pobb.in link or PoB code, same checks as an import)."""
    plan = _owned_plan(conn, league, plan_id, user)
    echo = {"source": source[:2000]}
    if _rate_limited(conn, user, "plannerimport", IMPORT_LIMIT):
        return _fail(request, conn, league, user, engine, plan, "Too many imports.", 429, form=echo)
    if not _engine_ok(engine):
        return _fail(request, conn, league, user, engine, plan, NO_ENGINE, 503, form=echo)
    try:
        code, _url = code_from_source(source, factory)
    except ImportProblem as exc:
        return _fail(request, conn, league, user, engine, plan, exc.message, exc.status_code)
    if not _charge(conn, user, "plannereval", EVAL_LIMIT, 1):
        return _fail(request, conn, league, user, engine, plan, LIMIT_MESSAGE, 429, form=echo)
    try:
        planner.link_carry(conn, engine, plan.id, user, code=code, label=label.strip())
    except (EngineError, EngineInputError) as exc:
        _charge_failure(conn, user, exc)
        status, message = _engine_problem(exc)
        return _fail(request, conn, league, user, engine, plan, message, status, form=echo)
    except ValueError as exc:  # no damage in the carry, or a rejected code (our own texts)
        return _fail(request, conn, league, user, engine, plan, str(exc), 400, form=echo)
    started = _kick_limited(conn, user, plan, "carry", start, engine)
    notice = "carry_linked" if started else "carry_linked_nocheck"
    return _redirect(_plan_url(league, plan.id, notice=notice, anchor="advisor"))


@router.post("/l/{slug}/planner/{plan_id}/carry/unlink")
def advisor_carry_unlink(
    request: Request,
    plan_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    start: FinderStart = Depends(finder_start),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    removed = planner.unlink_carry(conn, plan.id, user)
    started = True
    if removed:  # unlinking nothing changes nothing: no run
        started = _kick_limited(conn, user, plan, "carry", start, engine)
    notice = "carry_unlinked" if started else "carry_unlinked_nocheck"
    return _redirect(_plan_url(league, plan.id, notice=notice, anchor="advisor"))


# --------------------------------------------------------------------------- conditions

BAD_CONDITIONS = "Those conditions were not understood."
TOO_MANY_CONDITIONS = (
    f"At most {planner.MAX_CONFIRMED_CONDITIONS} conditions can be confirmed for one plan."
)


@router.post("/l/{slug}/planner/{plan_id}/conditions")
def advisor_conditions(
    request: Request,
    plan_id: int,
    vars: list[str] = Form([], max_length=2000),  # noqa: A002 (form field name)
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    start: FinderStart = Depends(finder_start),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Owner form "conditions I keep up" (e.g. a summoned companion): the advisor ranks options
    that need them with the condition on, then a new check starts."""
    plan = _owned_plan(conn, league, plan_id, user)
    chosen = list(dict.fromkeys(v.strip() for v in vars if v.strip()))
    # the same rules as the setter, so the message is ours and the setter never disagrees
    if len(chosen) > planner.MAX_CONFIRMED_CONDITIONS:
        return _fail(request, conn, league, user, engine, plan, TOO_MANY_CONDITIONS, 400)
    if not all(planner._CONDITION_VAR.match(v) for v in chosen):
        return _fail(request, conn, league, user, engine, plan, BAD_CONDITIONS, 400)
    try:
        planner.set_confirmed_conditions(conn, plan.id, user, chosen)
    except PermissionError:
        raise HTTPException(
            status_code=403, detail="Only the owner of a plan can change it"
        ) from None
    except KeyError:
        raise HTTPException(status_code=404, detail="Plan not found") from None
    except ValueError:
        return _fail(request, conn, league, user, engine, plan, BAD_CONDITIONS, 400)
    started = _kick_limited(conn, user, plan, "manual", start, engine)
    notice = "conditions_saved" if started else "conditions_saved_nocheck"
    return _redirect(_plan_url(league, plan.id, notice=notice, anchor="advisor"))


# --------------------------------------------------------------------------- one suggestion


def _fresh_suggestion(
    conn: sqlite3.Connection, plan: planner.Plan, suggestion_id: int
) -> planner_finder.Suggestion | None:
    """The stored suggestion of this plan; None when it belongs to an out-of-date run;
    404 for an id of another plan."""
    try:
        sug = planner_finder.get_suggestion(conn, plan.id, suggestion_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="Suggestion not found") from None
    run = planner_finder.current_run(conn, plan.id)
    if run is None or run.id != sug.run_id:
        return None
    return sug


def _after_result(
    sug: planner_finder.Suggestion, name: str, slot: str, more: dict[str, str] | None = None
) -> EvalResult:
    """The "after" result; ``more``: the names of the other swapped items by slot."""
    slots = {slot: name} if name and slot else {}
    slots.update(more or {})
    return EvalResult(stats=dict(sug.stats), slots=slots)


def _checks(
    conn: sqlite3.Connection,
    plan: planner.Plan,
    before: planner.Snapshot,
    after: EvalResult,
    slot: str,
    other_slots: Sequence[str] = (),
) -> list[dict[str, Any]]:
    goal = planner.get_goal(conn, plan)
    try:
        extra = [
            c
            for other in other_slots
            for c in planner_checks.empty_socket_warnings(before, after, other)
        ]
        return extra + planner_checks.all_checks(
            after,
            goal,
            _targets(conn, plan),
            plan.overcap_warn,
            before=before,
            after=after,
            slot=slot,
        )
    except Exception:
        logger.exception("planner advisor: checks of a stored option failed")
        return []


def _swap_pairs(
    before: planner.Snapshot, swaps: list[dict[str, Any]], default_slot: str
) -> list[dict[str, Any]]:
    """Now/after item pairs, one per item swap of the option (the first one is ``pair``)."""
    catalog = gear_view.get_catalog()
    texts = planner_visuals.equipped_texts(before.pob_code)
    pairs = []
    for swap in swaps:
        slot = str(swap.get("slot") or default_slot)
        old_name = before.slots.get(slot, "")
        pair = planner_visuals.diff_pair(
            texts.get(slot),
            str(swap["item_text"]),
            catalog,
            now_fallback=gear_view.item_card(old_name, catalog=catalog) if old_name else None,
        )
        if pair["after"]:
            pairs.append({**pair, "slot": slot, "old_name": old_name})
    return pairs


def _show_view(
    conn: sqlite3.Connection, plan: planner.Plan, sug: planner_finder.Suggestion, box: str = ""
) -> dict[str, Any]:
    before = planner.get_current(conn, plan)
    if before is None:
        raise HTTPException(status_code=404, detail="Plan has no current build")
    swaps = adv.swaps_of(sug.variant)
    swap = swaps[0] if swaps else None
    slot = str((swap or {}).get("slot") or sug.slot or "")
    card = pv.paste_card(str(swap["item_text"])) if swap else None
    pairs = _swap_pairs(before, swaps, slot) if swaps else []
    tree_view = (
        planner_visuals.tree_view(before.pob_code, sug.variant)
        if planner_visuals.has_tree_change(sug.variant)
        else None
    )
    name = card["name"] if card else ""
    others: dict[str, str] = {}
    for extra_swap in swaps[1:]:
        extra_slot = str(extra_swap.get("slot") or "")
        extra_card = pv.paste_card(str(extra_swap["item_text"]))
        if extra_slot and extra_card and extra_card["name"]:
            others[extra_slot] = extra_card["name"]
    after = _after_result(sug, name, slot, others)
    targets = _targets(conn, plan)
    key_rows, other_rows = pv.result_rows(before.stats, sug.stats, targets)
    checks = _checks(conn, plan, before, after, slot, list(others))
    run = planner_finder.get_run(conn, sug.run_id)
    carry = bool(plan.has_carry and run.base.get("has_damage"))
    row = adv.row_view(sug, carry=carry, conn=conn, base=run.base)
    return {
        "id": sug.id,
        "box": box,
        "trade_url": sug.trade_url or "",
        "alternatives": row["alternatives"],
        "title": sug.title,
        "slot": slot,
        "old_name": before.slots.get(slot, "") if swap else "",
        "new_name": name,
        "card": card,
        "pair": pairs[0] if pairs else None,
        "pairs": pairs,
        "raw_after": str(swap["item_text"]) if swap else "",
        "tree_view": tree_view,
        "needs": row["needs"],
        "loses": row["loses"],
        "worse": row["worse"],
        "gives_up": row["gives_up"],
        "parts": row["parts"],
        "reason": row["reason"],
        "ehp": pv.ehp_headline(before.stats, sug.stats),
        "rows": key_rows,
        "other_rows": other_rows,
        "chips": row["chips"],
        "cost": row["cost"],
        "temporary": row["temporary"],
        "warning": row["warning"],
        "tree": row["tree"],
        "checks": pv.check_rows(checks, ("res", "attribute", "spirit", "target")),
    }


@router.post("/l/{slug}/planner/{plan_id}/suggestions/{suggestion_id}/show")
def suggestion_show(
    request: Request,
    plan_id: int,
    suggestion_id: int,
    box: str = Form("", max_length=40),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Result card from the stored numbers: no engine call."""
    plan = _owned_plan(conn, league, plan_id, user)
    sug = _fresh_suggestion(conn, plan, suggestion_id)
    if sug is None:
        return _fail(request, conn, league, user, engine, plan, STALE_SUGGESTION, 400)
    if not BOX_ID.fullmatch(box):
        box = f"adv-show-{sug.id}"
    view = _show_view(conn, plan, sug, box)
    if request.headers.get("hx-request") == "true":
        return _fragment(
            request, league, "_planner_suggestion_show.html", {"plan": plan, "sh": view}
        )
    return _plan_page(request, conn, league, user, engine, plan, adv_show=view)


def _insert_candidate(
    conn: sqlite3.Connection,
    plan: planner.Plan,
    user: User,
    sug: planner_finder.Suggestion,
    swap: dict[str, Any],
    base_snapshot_id: int | None,
) -> bool:
    """Store the option as an open candidate from its stored numbers (False: already there).
    The item text is the option's own swap: for a market or real-copy option that is the real
    listing, and ``keep_runes`` is the finder's own flag (worn runes moved over)."""
    slot = str(swap.get("slot") or sug.slot)
    item_text = str(swap["item_text"])
    for cand in planner.list_candidates(conn, plan.id, status="open"):
        if cand.slot == slot and cand.item_text == item_text:
            return False
    card = pv.paste_card(item_text)
    meta = sug.variant.get("meta") or {}
    label = (card["name"] if card else "") or str(meta.get("item_name") or "") or sug.title
    planner.keep_candidate_from_stored(
        conn,
        plan.id,
        user,
        slot=slot,
        item_text=item_text,
        stats=dict(sug.stats),
        delta=dict(sug.delta),
        label=label[: planner.MAX_LABEL],
        keep_runes=bool(swap.get("keep_runes")),
        custom_mods=[str(m) for m in sug.variant.get("custom_mods") or []],
        base_snapshot_id=base_snapshot_id,
    )
    return True


@router.post("/l/{slug}/planner/{plan_id}/suggestions/{suggestion_id}/keep")
def suggestion_keep(
    request: Request,
    plan_id: int,
    suggestion_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Keep the option as a candidate, with its stored numbers: no engine call."""
    plan = _owned_plan(conn, league, plan_id, user)
    sug = _fresh_suggestion(conn, plan, suggestion_id)
    if sug is None:
        return _fail(request, conn, league, user, engine, plan, STALE_SUGGESTION, 400)
    swap = adv.keep_swap(sug)
    if swap is None:
        return _fail(request, conn, league, user, engine, plan, NO_TREE_CANDIDATE, 400)
    try:
        run = planner_finder.get_run(conn, sug.run_id)
        created = _insert_candidate(conn, plan, user, sug, swap, run.snapshot_id)
    except KeyError:
        return _fail(request, conn, league, user, engine, plan, NO_CURRENT_TEXT, 400)
    except planner.SnapshotChanged:
        return _fail(request, conn, league, user, engine, plan, STALE_SUGGESTION, 400)
    except ValueError as exc:
        return _fail(request, conn, league, user, engine, plan, str(exc), 400)
    notice = "suggestion_kept" if created else "suggestion_exists"
    return _redirect(_plan_url(league, plan.id, notice=notice, anchor="candidates"))


def _own_part(sug: planner_finder.Suggestion) -> dict[str, Any]:
    return adv.own_part(sug)


def _steps_of(plan: planner.Plan, sug: planner_finder.Suggestion) -> list[dict[str, Any]]:
    """The plan steps of one option (see ``adv.sug_steps``; also what "Add as n steps" counts)."""
    return adv.sug_steps(sug)


def _add_missing(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    engine: Engine,
    plan: planner.Plan,
    wanted: list[dict[str, Any]],
    route_upto: int | None = None,
    route: Any = None,
) -> Response:
    """Add the steps of ``wanted`` the plan does not have yet, all or none, without the engine.

    ``route_upto``: the steps are route steps 1..n; each goes before the next route step that is
    already open in the plan (else at the end)."""
    if not wanted:
        return _fail(request, conn, league, user, engine, plan, NO_ROUTE_STEP, 400)
    try:
        existing = planner.get_steps(conn, plan.id)
        todo = adv.missing_steps(existing, wanted)
        if not todo:
            return _redirect(
                _plan_url(league, plan.id, notice="suggestion_step_exists", anchor="next")
            )
        places = adv.route_places(route, route_upto, existing, wanted) if route_upto else None
        planner.add_steps(conn, plan.id, user, todo, before=places)
    except LookupError:  # a step was deleted in the same moment: nothing was added
        return _fail(request, conn, league, user, engine, plan, PLAN_CHANGED, 409)
    except ValueError as exc:  # too many steps, or a rejected value (our own texts)
        return _fail(request, conn, league, user, engine, plan, str(exc), 400)
    return _redirect(_plan_url(league, plan.id, notice="suggestion_step", anchor="next"))


@router.post("/l/{slug}/planner/{plan_id}/suggestions/{suggestion_id}/step")
def suggestion_step(
    request: Request,
    plan_id: int,
    suggestion_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Add the option as plan steps (one per part of a combination). The steps are stored
    without numbers (no engine call); "Recalculate steps" calculates them."""
    plan = _owned_plan(conn, league, plan_id, user)
    sug = _fresh_suggestion(conn, plan, suggestion_id)
    if sug is None:
        return _fail(request, conn, league, user, engine, plan, STALE_SUGGESTION, 400)
    return _add_missing(request, conn, league, user, engine, plan, _steps_of(plan, sug))


# --------------------------------------------------------------------------- the route


def _route_of(
    conn: sqlite3.Connection, plan: planner.Plan, index: int
) -> tuple[planner_finder.FinderRun, int]:
    """The fresh run with a valid route that has step ``index`` (1-based); 404 otherwise."""
    run = planner_finder.current_run(conn, plan.id)
    route = run.route if run is not None else None
    if run is None or not adv.route_shape_ok(route) or not 1 <= index <= len(route["steps"]):
        raise HTTPException(status_code=404, detail="Route step not found")
    return run, index


def _route_detail(
    conn: sqlite3.Connection, plan: planner.Plan, run: planner_finder.FinderRun, index: int
) -> dict[str, Any]:
    """What the details of route step ``index`` show beyond the step card: now-and-then item
    pairs against the worn items and the tree with the step's changes (both from the stored
    parts; no engine call)."""
    raw = run.route["steps"][index - 1]
    parts = [p for p in raw.get("parts") or [] if isinstance(p, dict)]
    changes = [p["change"] for p in parts if isinstance(p.get("change"), dict)]
    before = planner.get_current(conn, plan)
    pairs: list[dict[str, Any]] = []
    tree_view = None
    if before is not None:
        try:
            for change in changes:
                swaps = adv.swaps_of(change)
                if swaps:
                    pairs.extend(_swap_pairs(before, swaps, str(change.get("slot") or "")))
            step_change = {"meta": {"parts": [{"change": c} for c in changes]}}
            tree_view = (
                planner_visuals.tree_view(before.pob_code, step_change)
                if planner_visuals.has_tree_change(step_change)
                else None
            )
        except Exception:
            logger.exception("planner advisor: the details of route step %s failed", index)
    return {"pairs": pairs, "tree_view": tree_view}


@router.get("/l/{slug}/planner/{plan_id}/route/{index}/show", response_class=HTMLResponse)
def route_show(
    request: Request,
    plan_id: int,
    index: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
) -> Response:
    """One step of the route (readable by everyone who may see the plan, like the panel). htmx
    gets the details alone; a plain link gets the plan page with the details opened."""
    plan = _plan_or_404(conn, league, plan_id)
    run, _ = _route_of(conn, plan, index)
    view = adv.route_view(conn, plan, run)
    if view is None:
        raise HTTPException(status_code=404, detail="Route step not found")
    ctx = {
        "plan": plan,
        "can_edit": user.is_admin or plan.user_id == user.id,
        "run_id": run.id,
        "rt": view["steps"][index - 1],
        "route": view,
    }
    detail = _route_detail(conn, plan, run, index)
    ctx["rt_pairs"], ctx["rt_tree"] = detail["pairs"], detail["tree_view"]
    if request.headers.get("hx-request") == "true":
        return _fragment(request, league, "_planner_route_show.html", ctx)
    return _plan_page(
        request,
        conn,
        league,
        user,
        engine,
        plan,
        tab="route",
        adv_show={"route_detail": {"rt": ctx["rt"], **detail}},
    )


@router.post("/l/{slug}/planner/{plan_id}/route/{index}/step")
def route_step(
    request: Request,
    plan_id: int,
    index: int,
    run_id: str = Form("", max_length=20),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Add route steps 1..``index`` that the plan does not have yet (a later step is only right
    after the earlier ones). ``run_id`` must be the current fresh run."""
    plan = _owned_plan(conn, league, plan_id, user)
    run = planner_finder.current_run(conn, plan.id)
    if run is None or not run_id.isascii() or not run_id.isdigit() or int(run_id) != run.id:
        return _fail(request, conn, league, user, engine, plan, STALE_SUGGESTION, 400)
    run, _ = _route_of(conn, plan, index)
    return _add_missing(
        request,
        conn,
        league,
        user,
        engine,
        plan,
        adv.route_plan_steps(run.route, index),
        route_upto=index,
        route=run.route,
    )
