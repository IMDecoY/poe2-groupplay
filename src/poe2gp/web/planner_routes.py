"""Build planner pages: plan list, the visual plan, paste-an-item evaluation.

Reading is open to every logged-in member; every write needs the plan's owner (or an admin) and
a CSRF token. The PoB engine is injected through the ``planner_engine`` dependency (tests override
it with a fake). Anything that needs the engine answers with a friendly message when it is not
installed (503), never a 500; rejected input is a 400 with the reason.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from poe2gp import auth, db, gear_view, planner, planner_checks, planner_finder
from poe2gp.auth import User, csrf_protect, require_user
from poe2gp.pob_engine import get_engine
from poe2gp.pob_engine.types import (
    MAX_CUSTOM_MOD_CHARS,
    MAX_CUSTOM_MODS,
    MAX_ITEM_TEXT,
    Engine,
    EngineBusy,
    EngineError,
    EngineInputError,
    EngineUnavailable,
)
from poe2gp.web import planner_advisor_view as adv
from poe2gp.web import planner_view as pv
from poe2gp.web import planner_visuals
from poe2gp.web.deps import get_conn, league_dep, render
from poe2gp.web.goal_source import (
    GoalNeedsChoice,
    GoalNeedsPaste,
    resolve_goal,
)
from poe2gp.web.pob_import_routes import (
    ImportProblem,
    code_from_source,
    pob_fetcher_factory,
    pobb_page_url,
)

logger = logging.getLogger(__name__)

router = APIRouter()

EVAL_LIMIT = 30  # item evaluations per user ...
EVAL_WINDOW = timedelta(minutes=10)  # ... in this window (spec 4.4)
IMPORT_LIMIT = 20  # plan creations / re-imports per user in the same window
MAX_TITLE = 200
MAX_STEP_TEXT = 4000
FRAGMENT_HEADER = "X-Planner-Fragment"

NO_ENGINE = (
    "PoB engine not installed. Numbers cannot be calculated on this server right now; "
    "everything already calculated stays visible."
)
ENGINE_FAILED = "The PoB engine could not finish that calculation. Please try again in a moment."
NOTICES = {
    "created": "Plan created.",
    "imported": "Build imported. It is the new current build.",
    "plan_saved": "Plan saved.",
    "kept": "Saved as a candidate.",
    "bought": "Marked as bought. The build now includes the item.",
    "discarded": "Candidate discarded.",
    "recalculated": "Steps recalculated against the current build.",
    "step_saved": "Step saved.",
    "step_saved_norecalc": "Step saved. Its numbers were not recalculated; see the step.",
    "recalc_partial": "Recalculated. Some steps could not be calculated; see the steps.",
    "step_added": "Step added.",
    "step_deleted": "Step deleted.",
    "step_moved": "Order changed.",
    "advisor_started": "Upgrade check started. The results appear in the advisor when it finishes.",
    "advisor_running": "An upgrade check is already running.",
    "budget_saved": "Budget saved.",
    "budget_cleared": "Budget removed.",
    "carry_linked": "Carry build linked. The advisor now scores damage through it.",
    "carry_unlinked": "Carry build unlinked.",
    "carry_linked_nocheck": "Carry build linked. Check limit reached: use Check again later.",
    "carry_unlinked_nocheck": "Carry build unlinked. Check limit reached: use Check again later.",
    "conditions_saved": "Conditions saved. A new upgrade check started.",
    "conditions_saved_nocheck": "Conditions saved. Check limit reached: use Check again later.",
    "suggestion_kept": "Saved as a candidate.",
    "suggestion_exists": "That item is already one of your candidates.",
    "suggestion_step": "Added as a step. Press Recalculate to get its numbers.",
    "suggestion_step_exists": "That is already one of your steps.",
    "target_saved": "Target saved.",
    "target_removed": "Target removed.",
    "goal_saved": "Goal build saved. The page now compares your build with it.",
    "goal_cleared": "Goal build removed.",
}


# --------------------------------------------------------------------------- dependencies


def planner_engine(request: Request) -> Engine:
    """The PoB engine of this server (``settings.pob_dir``); tests override this dependency."""
    return get_engine(request.app.state.settings.pob_dir)


FinderStart = Callable[[sqlite3.Connection, int, str], Any]


def finder_start(request: Request) -> FinderStart:
    """Starts an advisor run (own engine, background thread). Tests override this dependency."""
    settings = request.app.state.settings

    def start(conn: sqlite3.Connection, plan_id: int, trigger: str) -> Any:
        return planner_finder.start_finder(
            conn,
            plan_id,
            trigger,
            env_factory=planner_finder.default_env_factory(settings),
        )

    return start


def _kick_finder(
    conn: sqlite3.Connection, plan_id: int, trigger: str, start: FinderStart, engine: Engine
) -> None:
    """Start an advisor run after a committed change; never fails the request."""
    if not _engine_ok(engine):
        return
    try:
        start(conn, plan_id, trigger)
    except Exception:
        logger.exception("planner: starting the advisor for plan %s failed", plan_id)


def _engine_ok(engine: Engine) -> bool:
    try:
        return bool(engine.available())
    except Exception:
        logger.exception("planner: engine.available() failed")
        return False


def _can_edit(plan: planner.Plan, user: User) -> bool:
    return user.is_admin or plan.user_id == user.id


def _plan_or_404(conn: sqlite3.Connection, league: Any, plan_id: int) -> planner.Plan:
    """The plan, only when it belongs to the league of the URL."""
    try:
        plan = planner.get_plan(conn, plan_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Plan not found") from None
    if plan.league_id != int(league["id"]):
        raise HTTPException(status_code=404, detail="Plan not found")
    return plan


def _owned_plan(conn: sqlite3.Connection, league: Any, plan_id: int, user: User) -> planner.Plan:
    plan = _plan_or_404(conn, league, plan_id)
    if not _can_edit(plan, user):
        raise HTTPException(status_code=403, detail="Only the owner of a plan can change it")
    return plan


def _candidate_or_404(
    conn: sqlite3.Connection, plan: planner.Plan, candidate_id: int
) -> planner.Candidate:
    try:
        cand = planner.get_candidate(conn, candidate_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Candidate not found") from None
    if cand.plan_id != plan.id:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return cand


def _plan_url(league: Any, plan_id: int, *, notice: str | None = None, anchor: str = "") -> str:
    url = f"/l/{league['slug']}/planner/{plan_id}"
    if notice:
        url += f"?notice={notice}"
    return url + (f"#{anchor}" if anchor else "")


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _charge(
    conn: sqlite3.Connection,
    user: User,
    prefix: str,
    limit: int,
    n: int = 1,
    *,
    key: str | None = None,
    window: timedelta = EVAL_WINDOW,
) -> bool:
    """Record ``n`` units for the user (or under ``key``); False (nothing recorded) if that
    would pass ``limit`` in the window."""
    if n <= 0:
        return True
    n = min(n, limit)  # one big request may use the whole window, but is never impossible
    key = key or f"{prefix}:{user.id}"
    now = auth.utcnow()
    with db.transaction(conn):
        used = conn.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = ? AND ts >= ?",
            (key, auth.iso(now - window)),
        ).fetchone()[0]
        if used + n > limit:
            return False
        conn.executemany(
            "INSERT INTO login_attempts (username, ip, success, ts) VALUES (?, ?, 0, ?)",
            [(key, key, auth.iso(now))] * n,
        )
        conn.execute(
            "DELETE FROM login_attempts WHERE username LIKE ? AND ts < ?",
            (f"{prefix}:%", auth.iso(now - timedelta(days=2))),
        )
    return True


def _rate_limited(conn: sqlite3.Connection, user: User, prefix: str, limit: int) -> bool:
    """Count this request; True when the user is over ``limit`` in the window (own key prefix)."""
    return not _charge(conn, user, prefix, limit, 1)


ENGINE_FAILURE_COST = 5  # a failed run restarts the PoB child (~3 s): it counts as 5 evaluations
BUSY = "The calculator is busy, try again in a few seconds."
LIMIT_MESSAGE = "That is 30 evaluations in 10 minutes. Wait a little and try again."


def _charge_failure(conn: sqlite3.Connection, user: User, exc: Exception) -> None:
    """Charge the extra evaluations of a run that died (timeout / PoB error), not of a refusal."""
    if not isinstance(exc, EngineError) or isinstance(exc, EngineUnavailable | EngineBusy):
        return
    key = f"plannereval:{user.id}"
    ts = auth.iso(auth.utcnow())
    with db.transaction(conn):
        for _ in range(ENGINE_FAILURE_COST - 1):
            conn.execute(
                "INSERT INTO login_attempts (username, ip, success, ts) VALUES (?, ?, 0, ?)",
                (key, key, ts),
            )


def _engine_problem(exc: Exception) -> tuple[int, str]:
    """(status, message the user may see) for an engine or input failure."""
    if isinstance(exc, EngineInputError):
        return 400, str(exc)
    if isinstance(exc, EngineUnavailable):
        return 503, NO_ENGINE
    if isinstance(exc, EngineBusy):
        return 503, BUSY
    if isinstance(exc, EngineError):
        logger.warning("planner: engine error: %s", exc)
        return 503, ENGINE_FAILED
    return 400, str(exc)


# --------------------------------------------------------------------------- view building


def _owner_names(conn: sqlite3.Connection, user_ids: set[int]) -> dict[int, str]:
    if not user_ids:
        return {}
    marks = ",".join("?" for _ in user_ids)
    rows = conn.execute(
        f"SELECT id, username FROM users WHERE id IN ({marks})",  # noqa: S608 (only ? marks)
        sorted(user_ids),
    ).fetchall()
    return {int(r["id"]): str(r["username"]) for r in rows}


def _slot_choices(engine: Engine, snapshot: planner.Snapshot | None) -> list[str]:
    """PoB slots of the current build (pure XML read; empty when the build cannot be read)."""
    if snapshot is None:
        return []
    try:
        return [s for s in engine.list_slots(snapshot.xml) if " Set " not in s]
    except Exception:
        logger.exception("planner: listing slots of snapshot %s failed", snapshot.id)
        return []


def _targets(conn: sqlite3.Connection, plan_id: int) -> list[dict[str, Any]]:
    return [pv.target_dict(t) for t in planner.get_targets(conn, plan_id=plan_id)]


def _list_cards(
    conn: sqlite3.Connection, plans: list[planner.Plan], owners: dict[int, str], user: User
) -> list[dict[str, Any]]:
    cards = []
    for plan in plans:
        current = planner.get_current(conn, plan)
        steps = planner.get_steps(conn, plan.id)
        open_steps = [s for s in steps if s.status in pv.OPEN_STEP_STATUSES]
        nxt = next((s for s in open_steps if s.status == "next"), None) or (
            open_steps[0] if open_steps else None
        )
        info = current.info if current else {}
        cards.append(
            {
                "plan": plan,
                "owner": owners.get(plan.user_id, "?"),
                "mine": plan.user_id == user.id,
                "info": info,
                "ehp": pv.fmt(current.stats.get("TotalEHP")) if current else "",
                "open": len(open_steps),
                "done": sum(1 for s in steps if s.status == "done"),
                "next": nxt,
                "updated": plan.updated_at[:10],
            }
        )
    return cards


def _list_page(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    engine: Engine,
    *,
    tab: str = "mine",
    error: str | None = None,
    form: dict[str, str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    mine = tab != "group"
    plans = planner.list_plans(conn, int(league["id"]), user_id=user.id if mine else None)
    owners = _owner_names(conn, {p.user_id for p in plans})
    return render(
        request,
        "planner_list.html",
        {
            "tab": "mine" if mine else "group",
            "cards": _list_cards(conn, plans, owners, user),
            "engine_ok": _engine_ok(engine),
            "error": error,
            "form": form or {"title": "", "char_name": "", "source": ""},
        },
        status_code=status_code,
        league=league,
    )


def _result_view(
    conn: sqlite3.Connection,
    plan: planner.Plan,
    before: planner.Snapshot,
    result: Any,
    slot: str,
    item_text: str,
    step_id: int | None,
    keep_runes: bool,
    custom_mods: list[str],
) -> dict[str, Any]:
    """What the result card shows for one evaluated item."""
    goal = planner.get_goal(conn, plan)
    targets = _targets(conn, plan.id)
    # judge the build *after* the swap; before/after drive the delta and the socket warning
    checks = planner_checks.all_checks(
        result, goal, targets, plan.overcap_warn, before=before, after=result, slot=slot
    )
    key_rows, other_rows = pv.result_rows(before.stats, result.stats, targets)
    sockets = [c for c in checks if c.get("kind") == "socket"]
    card = pv.paste_card(item_text)
    return {
        "slot": slot,
        "old_name": before.slots.get(slot, ""),
        "new_name": result.slots.get(slot, "") or (card["name"] if card else ""),
        "card": card,
        "item_text": item_text,
        "step_id": step_id or "",
        "keep_runes": keep_runes,
        "custom_mods": "\n".join(custom_mods),
        "ehp": pv.ehp_headline(before.stats, result.stats),
        "rows": key_rows,
        "other_rows": other_rows,
        "checks": pv.check_rows(checks, ("res", "attribute", "spirit", "target")),
        "hints": pv.check_rows(checks, ("hint",)),
        "socket": sockets[0] if sockets else None,
        "warnings": list(result.warnings),
    }


def _plan_context(
    conn: sqlite3.Connection,
    plan: planner.Plan,
    user: User,
    engine: Engine,
    *,
    selected_step: int | None = None,
    tab: str = "",
) -> dict[str, Any]:
    current = planner.get_current(conn, plan)
    goal = planner.get_goal(conn, plan)
    targets = _targets(conn, plan.id)
    steps = planner.get_steps(conn, plan.id)
    stats = current.stats if current else {}
    goal_stats = goal.stats if goal else None
    checks = planner_checks.all_checks(current, goal, targets, plan.overcap_warn) if current else []
    catalog = gear_view.get_catalog() if current else None
    cards = pv.step_cards(steps, stats, catalog)
    audits = adv.step_audits(conn, plan.id)
    for card in cards:
        card["audit"] = audits.get(card["step"].id)
    marks = pv.step_slot_marks(steps)
    slots = _slot_choices(engine, current)
    candidates = planner.list_candidates(conn, plan.id, status="open")
    bought = len(planner.list_candidates(conn, plan.id, status="bought"))
    cand_cards = []
    for cand in candidates:
        try:
            base = planner.get_snapshot(conn, cand.base_snapshot_id)
            ehp = pv.ehp_headline(base.stats, cand.result.stats)
        except KeyError:
            ehp = None
        step = next((s for s in steps if s.id == cand.step_id), None)
        cand_cards.append(
            {
                "cand": cand,
                "card": planner_visuals.with_icon(pv.paste_card(cand.item_text), catalog),
                "ehp": ehp,
                "step": step,
            }
        )
    jewel_names = {
        s: (current.slots.get(s, "") if current else "") for s in slots if s.startswith("Jewel ")
    }
    owner = _owner_names(conn, {plan.user_id}).get(plan.user_id, "?")
    hist = pv.history(
        planner.list_history(conn, plan.id), plan.current_snapshot_id, plan.goal_snapshot_id
    )
    tile_goal = goal_stats if goal_stats else None
    return {
        "plan": plan,
        "owner": owner,
        "can_edit": _can_edit(plan, user),
        "engine_ok": _engine_ok(engine),
        "current": current,
        "goal": goal,
        "info": current.info if current else {},
        "goal_info": goal.info if goal else {},
        "targets": targets,
        "target_rows": [
            {"id": t.id, "text": pv.target_text(pv.target_dict(t)), "label": t.label}
            for t in planner.get_targets(conn, plan_id=plan.id)
        ],
        "target_stats": [(k, pv.label(k)) for k in TARGET_STATS],
        "target_texts": [pv.target_text(t) for t in targets],
        "ehp_bars": pv.size_bars(stats, tile_goal, targets, (("TotalEHP", "Effective HP"),)),
        "hit_bars": pv.size_bars(stats, tile_goal, targets, pv.HIT_STATS),
        "res_bars": pv.res_bars(stats, tile_goal, targets, plan.overcap_warn),
        "tiles": pv.stat_tiles(stats, tile_goal),
        "checks": pv.check_rows(checks, ("res", "attribute", "spirit", "target")),
        "hints": pv.check_rows(checks, ("hint",)),
        "steps": cards,
        "open_steps": [c for c in cards if c["open"]],
        "closed_steps": [c for c in cards if not c["open"]],
        "step_count": len(cards),
        "stale": planner.stale_summary(conn, plan.id)
        if current
        else {"candidates": [], "steps": []},
        "slots": slots,
        "slot_map": pv.class_slot_map(),
        "jewel_names": jewel_names,
        "grid": pv.equipment(
            current.slots if current else {},
            goal.slots if goal else None,
            marks,
            catalog,
        ),
        "doll": planner_visuals.paper_doll(
            current.pob_code if current else "",
            current.slots if current else {},
            catalog,
            marks,
            adv.idea_slots(conn, plan.id) if current else {},
        )
        if current
        else None,
        "candidates": cand_cards,
        "bought_count": bought,
        "history": hist,
        "selected_step": selected_step,
        "kinds": planner.STEP_KINDS,
        "statuses": planner.STEP_STATUSES,
        "kind_labels": pv.KIND_LABELS,
        "status_labels": pv.STATUS_LABELS,
        "max_item_text": MAX_ITEM_TEXT,
        "no_engine_text": NO_ENGINE,
        "adv": adv.advisor_context(conn, plan, tab),
    }


def _plan_page(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    engine: Engine,
    plan: planner.Plan,
    *,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    notice: str | None = None,
    form: dict[str, Any] | None = None,
    selected_step: int | None = None,
    tab: str = "",
    adv_show: dict[str, Any] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    ctx = _plan_context(conn, plan, user, engine, selected_step=selected_step, tab=tab)
    if adv_show:
        ctx["adv"]["show"] = adv_show
    ctx.update(
        {
            "result": result,
            "error": error,
            "notice": NOTICES.get(notice or ""),
            "form": form or {},
        }
    )
    return render(request, "planner.html", ctx, status_code=status_code, league=league)


def _fragment(
    request: Request, league: Any, template: str, ctx: dict[str, Any], status_code: int = 200
) -> HTMLResponse:
    response = render(request, template, ctx, status_code=status_code, league=league)
    response.headers[FRAGMENT_HEADER] = "1"
    return response


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def _fail(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    engine: Engine,
    plan: planner.Plan,
    message: str,
    status_code: int,
    *,
    form: dict[str, Any] | None = None,
) -> HTMLResponse:
    """An error answer: a small fragment for htmx, the whole plan page otherwise."""
    if _is_htmx(request):
        return _fragment(
            request,
            league,
            "_planner_error.html",
            {"plan": plan, "error": message, "status_code": status_code},
            status_code,
        )
    return _plan_page(
        request,
        conn,
        league,
        user,
        engine,
        plan,
        error=message,
        form=form,
        status_code=status_code,
    )


# --------------------------------------------------------------------------- list + create


@router.get("/l/{slug}/planner", response_class=HTMLResponse)
def planner_list(
    request: Request,
    tab: str = "mine",
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
) -> HTMLResponse:
    return _list_page(request, conn, league, user, engine, tab=tab[:10])


@router.post("/l/{slug}/planner", response_class=HTMLResponse)
def planner_create(
    request: Request,
    title: str = Form("", max_length=1000),
    char_name: str = Form("", max_length=1000),
    source: str = Form("", max_length=250_000),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    factory: Callable[[], Any] = Depends(pob_fetcher_factory),
    start: FinderStart = Depends(finder_start),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    title = title.strip()
    char_name = char_name.strip()[:200]
    echo = {"title": title[:MAX_TITLE], "char_name": char_name, "source": source[:2000]}

    def fail(message: str, status: int) -> HTMLResponse:
        return _list_page(
            request, conn, league, user, engine, error=message, form=echo, status_code=status
        )

    if not 1 <= len(title) <= MAX_TITLE:
        return fail(f"Give the plan a title (1 to {MAX_TITLE} characters).", 400)
    if _rate_limited(conn, user, "plannerimport", IMPORT_LIMIT):
        return fail("Too many imports in the last 10 minutes. Wait a moment and try again.", 429)
    if not _engine_ok(engine):
        return fail(NO_ENGINE, 503)
    # validate and fetch first: nothing is stored for a link we refuse
    try:
        code, url = code_from_source(source, factory)
    except ImportProblem as exc:
        return fail(exc.message, exc.status_code)
    if not _charge(conn, user, "plannereval", EVAL_LIMIT, 1):
        return fail(LIMIT_MESSAGE, 429)
    plan = planner.create_plan(
        conn, league_id=int(league["id"]), user=user, title=title, char_name=char_name
    )
    try:
        planner.import_snapshot(
            conn,
            engine,
            plan.id,
            user,
            code=code,
            pob_url=url,
            role="current",
            source="pobb" if url else "code",
            label=char_name or title,
        )
    except (EngineError, EngineInputError, ValueError) as exc:
        planner.delete_plan(conn, plan.id, user)
        status, message = _engine_problem(exc)
        return fail(message, status)
    _kick_finder(conn, plan.id, "import", start, engine)
    return _redirect(_plan_url(league, plan.id, notice="created"))


# --------------------------------------------------------------------------- plan page


@router.get("/l/{slug}/planner/{plan_id}", response_class=HTMLResponse)
def planner_plan(
    request: Request,
    plan_id: int,
    notice: str = "",
    step: int | None = None,
    tab: str = "",
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
) -> HTMLResponse:
    plan = _plan_or_404(conn, league, plan_id)
    return _plan_page(
        request,
        conn,
        league,
        user,
        engine,
        plan,
        notice=notice[:30],
        selected_step=step,
        tab=tab,
    )


# --------------------------------------------------------------------------- plan edits


@router.post("/l/{slug}/planner/{plan_id}/settings")
def planner_edit(
    request: Request,
    plan_id: int,
    title: str = Form("", max_length=1000),
    char_name: str = Form("", max_length=1000),
    goal_text: str = Form("", max_length=20_000),
    overcap_warn: int = Form(10),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    try:
        planner.update_plan(
            conn,
            plan.id,
            user,
            title=title,
            char_name=char_name.strip()[:200],
            goal_text=goal_text.strip()[:10_000],
            overcap_warn=overcap_warn,
        )
    except ValueError as exc:
        return _fail(request, conn, league, user, engine, plan, str(exc), 400)
    return _redirect(_plan_url(league, plan.id, notice="plan_saved"))


@router.post("/l/{slug}/planner/{plan_id}/delete")
def planner_delete(
    plan_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    planner.delete_plan(conn, plan.id, user)
    return _redirect(f"/l/{league['slug']}/planner")


@router.post("/l/{slug}/planner/{plan_id}/import")
def planner_import(
    request: Request,
    plan_id: int,
    source: str = Form("", max_length=250_000),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    factory: Callable[[], Any] = Depends(pob_fetcher_factory),
    start: FinderStart = Depends(finder_start),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Import a newer version of the character (becomes current; the old one is history)."""
    plan = _owned_plan(conn, league, plan_id, user)
    echo = {"source": source[:2000]}
    if _rate_limited(conn, user, "plannerimport", IMPORT_LIMIT):
        return _fail(request, conn, league, user, engine, plan, "Too many imports.", 429, form=echo)
    if not _engine_ok(engine):
        return _fail(request, conn, league, user, engine, plan, NO_ENGINE, 503, form=echo)
    try:
        code, url = code_from_source(source, factory)
    except ImportProblem as exc:
        return _fail(request, conn, league, user, engine, plan, exc.message, exc.status_code)
    refused = _over_budget(
        request, conn, league, user, engine, plan, 1 + _recalc_cost(conn, plan.id)
    )
    if refused is not None:
        return refused
    try:
        planner.import_snapshot(
            conn,
            engine,
            plan.id,
            user,
            code=code,
            pob_url=url,
            role="current",
            source="pobb" if url else "code",
            label=plan.char_name or plan.title,
        )
    except (EngineError, EngineInputError, ValueError) as exc:
        status, message = _engine_problem(exc)
        return _fail(request, conn, league, user, engine, plan, message, status, form=echo)
    _recalc_quietly(conn, engine, plan.id, user)
    _kick_finder(conn, plan.id, "import", start, engine)
    return _redirect(_plan_url(league, plan.id, notice="imported"))


@router.post("/l/{slug}/planner/{plan_id}/goal")
def planner_goal(
    request: Request,
    plan_id: int,
    source: str = Form("", max_length=250_000),
    link: str = Form("", max_length=2000),
    label: str = Form("", max_length=200),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    factory: Callable[[], Any] = Depends(pob_fetcher_factory),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Set the goal build: a link, guide page or PoB code becomes the comparison build.

    Like planner_import, minus the finder start and step recalculation (neither uses the goal)
    and minus _over_budget, because a failed goal must still echo the pasted source.
    """
    plan = _owned_plan(conn, league, plan_id, user)
    echo = {"goal_open": True, "goal_source": source[:2000], "goal_link": link}
    if _rate_limited(conn, user, "plannerimport", IMPORT_LIMIT):
        return _fail(request, conn, league, user, engine, plan, "Too many imports.", 429, form=echo)
    if not _engine_ok(engine):
        return _fail(request, conn, league, user, engine, plan, NO_ENGINE, 503, form=echo)
    try:
        goal = resolve_goal(source, link, factory)
    except ImportProblem as exc:
        return _fail(
            request, conn, league, user, engine, plan, exc.message, exc.status_code, form=echo
        )
    except GoalNeedsChoice as exc:
        return _plan_page(
            request,
            conn,
            league,
            user,
            engine,
            plan,
            form={"goal_open": True, "goal_title": exc.title, "goal_choices": exc.choices},
        )
    except GoalNeedsPaste as exc:
        return _plan_page(
            request,
            conn,
            league,
            user,
            engine,
            plan,
            form={
                "goal_open": True,
                "goal_link": exc.link,
                "goal_help": exc.message,
                "goal_links": exc.links,
            },
        )
    if not _charge(conn, user, "plannereval", EVAL_LIMIT, 1):
        return _fail(request, conn, league, user, engine, plan, LIMIT_MESSAGE, 429, form=echo)
    try:
        planner.import_snapshot(
            conn,
            engine,
            plan.id,
            user,
            role="goal",
            code=goal.code,
            pob_url=goal.url,
            label=goal.label or label.strip(),
            source="pobb" if pobb_page_url(goal.url or "") else "code",
        )
    except (EngineError, EngineInputError, ValueError) as exc:
        status, message = _engine_problem(exc)
        return _fail(request, conn, league, user, engine, plan, message, status, form=echo)
    return _redirect(_plan_url(league, plan.id, notice="goal_saved"))


@router.post("/l/{slug}/planner/{plan_id}/goal/clear")
def planner_goal_clear(
    plan_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Detach the goal build; the comparison drops, the goal text (plan settings) stays."""
    plan = _owned_plan(conn, league, plan_id, user)
    planner.clear_goal(conn, plan.id, user)
    return _redirect(_plan_url(league, plan.id, notice="goal_cleared"))


# --------------------------------------------------------------------------- evaluate an item


def _item_fields(
    conn: sqlite3.Connection,
    plan: planner.Plan,
    engine: Engine,
    slot: str,
    item_text: str,
    step_id: str,
) -> tuple[str, str, int | None]:
    """Validated (slot, item text, step id); ValueError carries the user-facing reason."""
    text = item_text.replace("\r\n", "\n").strip()
    if not text:
        raise ValueError("Paste the item text first (Ctrl+C on the item in game).")
    if len(text) > MAX_ITEM_TEXT:
        raise ValueError(f"That item text is too long (limit {MAX_ITEM_TEXT} characters).")
    current = planner.get_current(conn, plan)
    if current is None:
        raise ValueError("Import the character before you evaluate items.")
    choices = _slot_choices(engine, current)
    slot = slot.strip() or pv.slot_from_text(text, choices)
    if not slot:
        raise ValueError("Pick the slot the item goes into.")
    if choices and slot not in choices:
        raise ValueError(f"Unknown slot {slot[:40]!r} for this build.")
    sid: int | None = None
    if step_id.strip():
        try:
            sid = int(step_id)
        except ValueError:
            raise ValueError("Unknown step.") from None
        if not any(s.id == sid for s in planner.get_steps(conn, plan.id)):
            raise HTTPException(status_code=404, detail="Step not found")
    return slot, text, sid


def _parse_mod_lines(text: str) -> list[str]:
    """Extra modifier lines (one per line); ValueError names the limit that was hit."""
    lines = [ln.strip() for ln in text.replace("\r\n", "\n").splitlines() if ln.strip()]
    if len(lines) > MAX_CUSTOM_MODS:
        raise ValueError(f"At most {MAX_CUSTOM_MODS} extra modifier lines.")
    if any(len(ln) > MAX_CUSTOM_MOD_CHARS for ln in lines):
        raise ValueError(f"An extra modifier line is too long ({MAX_CUSTOM_MOD_CHARS} at most).")
    return lines


def _evaluate_or_fail(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    engine: Engine,
    plan: planner.Plan,
    fields: dict[str, Any],
    *,
    save: bool,
    prepaid: bool = False,
) -> tuple[Any, list[dict[str, Any]]] | HTMLResponse:
    """Run one evaluation (rate limited); an error response instead of the result on failure.

    ``prepaid``: the caller already charged this evaluation (together with its follow-ups).
    """
    if not prepaid and _rate_limited(conn, user, "plannereval", EVAL_LIMIT):
        return _fail(
            request,
            conn,
            league,
            user,
            engine,
            plan,
            LIMIT_MESSAGE,
            429,
            form=fields,
        )
    try:
        return planner.evaluate_candidate(
            conn,
            engine,
            plan.id,
            user,
            slot=fields["slot"],
            item_text=fields["item_text"],
            step_id=fields["step_id"] or None,
            keep_runes=bool(fields["keep_runes"]),
            save=save,
            custom_mods=fields["custom_mods"],
        )
    except (EngineError, EngineInputError, ValueError) as exc:
        _charge_failure(conn, user, exc)
        status, message = _engine_problem(exc)
        return _fail(request, conn, league, user, engine, plan, message, status, form=fields)
    except KeyError:
        return _fail(
            request,
            conn,
            league,
            user,
            engine,
            plan,
            "Import the character first.",
            400,
            form=fields,
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="Step not found") from None


def _eval_fields(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    engine: Engine,
    plan: planner.Plan,
    slot: str,
    item_text: str,
    step_id: str,
    keep_runes: str,
    custom_mods: str = "",
) -> dict[str, Any] | HTMLResponse:
    echo = {
        "slot": slot,
        "item_text": item_text[:MAX_ITEM_TEXT],
        "step_id": step_id,
        "custom_mods": custom_mods[:8000],
    }
    try:
        slot, text, sid = _item_fields(conn, plan, engine, slot, item_text, step_id)
        mods = _parse_mod_lines(custom_mods)
    except ValueError as exc:
        return _fail(request, conn, league, user, engine, plan, str(exc), 400, form=echo)
    return {
        "slot": slot,
        "item_text": text,
        "step_id": sid,
        "keep_runes": keep_runes.strip().lower() in ("1", "true", "on", "yes"),
        "custom_mods": mods,
    }


@router.post("/l/{slug}/planner/{plan_id}/eval", response_class=HTMLResponse)
def planner_eval(
    request: Request,
    plan_id: int,
    slot: str = Form("", max_length=100),
    item_text: str = Form("", max_length=50_000),
    step_id: str = Form("", max_length=20),
    keep_runes: str = Form("", max_length=10),
    custom_mods: str = Form("", max_length=8000),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> HTMLResponse:
    """Evaluate a pasted item on the current build (nothing is stored)."""
    plan = _owned_plan(conn, league, plan_id, user)
    fields = _eval_fields(
        request, conn, league, user, engine, plan, slot, item_text, step_id, keep_runes, custom_mods
    )
    if isinstance(fields, HTMLResponse):
        return fields
    outcome = _evaluate_or_fail(request, conn, league, user, engine, plan, fields, save=False)
    if isinstance(outcome, HTMLResponse):
        return outcome
    result, _checks = outcome
    before = planner.get_current(conn, plan)
    assert before is not None  # evaluate_candidate raised KeyError otherwise
    view = _result_view(
        conn,
        plan,
        before,
        result,
        fields["slot"],
        fields["item_text"],
        fields["step_id"],
        fields["keep_runes"],
        fields["custom_mods"],
    )
    if _is_htmx(request):
        return _fragment(request, league, "_planner_result.html", {"plan": plan, "result": view})
    return _plan_page(request, conn, league, user, engine, plan, result=view)


@router.post("/l/{slug}/planner/{plan_id}/candidates")
def planner_keep(
    request: Request,
    plan_id: int,
    slot: str = Form("", max_length=100),
    item_text: str = Form("", max_length=50_000),
    step_id: str = Form("", max_length=20),
    keep_runes: str = Form("", max_length=10),
    custom_mods: str = Form("", max_length=8000),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Keep the evaluated item as a candidate (evaluates again and stores it)."""
    plan = _owned_plan(conn, league, plan_id, user)
    fields = _eval_fields(
        request, conn, league, user, engine, plan, slot, item_text, step_id, keep_runes, custom_mods
    )
    if isinstance(fields, HTMLResponse):
        return fields
    outcome = _evaluate_or_fail(request, conn, league, user, engine, plan, fields, save=True)
    if isinstance(outcome, HTMLResponse):
        return outcome
    return _redirect(_plan_url(league, plan.id, notice="kept", anchor="candidates"))


@router.post("/l/{slug}/planner/{plan_id}/buy")
def planner_buy(
    request: Request,
    plan_id: int,
    slot: str = Form("", max_length=100),
    item_text: str = Form("", max_length=50_000),
    step_id: str = Form("", max_length=20),
    keep_runes: str = Form("", max_length=10),
    custom_mods: str = Form("", max_length=8000),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    start: FinderStart = Depends(finder_start),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """ "Bought" on a fresh result: the item goes into the build (new current snapshot)."""
    plan = _owned_plan(conn, league, plan_id, user)
    fields = _eval_fields(
        request, conn, league, user, engine, plan, slot, item_text, step_id, keep_runes, custom_mods
    )
    if isinstance(fields, HTMLResponse):
        return fields
    refused = _over_budget(
        request, conn, league, user, engine, plan, 2 + _recalc_cost(conn, plan.id)
    )
    if refused is not None:
        return refused
    outcome = _evaluate_or_fail(
        request, conn, league, user, engine, plan, fields, save=True, prepaid=True
    )
    if isinstance(outcome, HTMLResponse):
        return outcome
    cand = _latest_candidate(conn, plan.id, fields["slot"], fields["item_text"])
    return _buy_candidate(request, conn, league, user, engine, plan, cand, start)


def _latest_candidate(
    conn: sqlite3.Connection, plan_id: int, slot: str, item_text: str
) -> planner.Candidate:
    for cand in reversed(planner.list_candidates(conn, plan_id, status="open")):
        if cand.slot == slot and cand.item_text == item_text:
            return cand
    raise HTTPException(status_code=404, detail="Candidate not found")


def _buy_candidate(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    engine: Engine,
    plan: planner.Plan,
    cand: planner.Candidate,
    start: FinderStart,
) -> Response:
    try:
        planner.mark_bought(conn, engine, cand.id, user)
    except (EngineError, EngineInputError, ValueError) as exc:
        _charge_failure(conn, user, exc)
        status, message = _engine_problem(exc)
        return _fail(request, conn, league, user, engine, plan, message, status)
    _recalc_quietly(conn, engine, plan.id, user)
    _kick_finder(conn, plan.id, "bought", start, engine)
    return _redirect(_plan_url(league, plan.id, notice="bought"))


# --------------------------------------------------------------------------- candidates


@router.post("/l/{slug}/planner/{plan_id}/candidates/{candidate_id}/bought")
def candidate_bought(
    request: Request,
    plan_id: int,
    candidate_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    start: FinderStart = Depends(finder_start),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    cand = _candidate_or_404(conn, plan, candidate_id)
    if cand.status != "open":
        return _fail(request, conn, league, user, engine, plan, "That candidate is closed.", 400)
    refused = _over_budget(
        request, conn, league, user, engine, plan, 1 + _recalc_cost(conn, plan.id)
    )
    if refused is not None:
        return refused
    return _buy_candidate(request, conn, league, user, engine, plan, cand, start)


@router.post("/l/{slug}/planner/{plan_id}/candidates/{candidate_id}/discard")
def candidate_discard(
    request: Request,
    plan_id: int,
    candidate_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    cand = _candidate_or_404(conn, plan, candidate_id)
    try:
        planner.discard_candidate(conn, cand.id, user)
    except ValueError as exc:
        return _fail(request, conn, league, user, engine, plan, str(exc), 400)
    return _redirect(_plan_url(league, plan.id, notice="discarded", anchor="candidates"))


@router.post("/l/{slug}/planner/{plan_id}/candidates/{candidate_id}/recalc")
def candidate_recalc(
    request: Request,
    plan_id: int,
    candidate_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Evaluate a stale candidate again on the current build (the old row is discarded)."""
    plan = _owned_plan(conn, league, plan_id, user)
    cand = _candidate_or_404(conn, plan, candidate_id)
    if cand.status != "open":
        return _fail(request, conn, league, user, engine, plan, "That candidate is closed.", 400)
    fields = {
        "slot": cand.slot,
        "item_text": cand.item_text,
        "step_id": cand.step_id,
        "keep_runes": cand.keep_runes,
        "custom_mods": list(cand.custom_mods),
    }
    outcome = _evaluate_or_fail(request, conn, league, user, engine, plan, fields, save=True)
    if isinstance(outcome, HTMLResponse):
        return outcome
    planner.discard_candidate(conn, cand.id, user)
    return _redirect(_plan_url(league, plan.id, notice="recalculated", anchor="candidates"))


# --------------------------------------------------------------------------- steps


def _has_effect(
    status: str,
    item_text: str | None,
    slot: str | None,
    mods: list[str],
    edits: dict[str, Any] | None = None,
) -> bool:
    """True when a step makes the recalculation call the engine (an open step with an effect)."""
    return status in pv.OPEN_STEP_STATUSES and bool((item_text and slot) or mods or edits)


def _recalc_cost(
    conn: sqlite3.Connection,
    plan_id: int,
    *,
    override: tuple[int, dict[str, Any]] | None = None,
    add: dict[str, Any] | None = None,
    drop: int | None = None,
) -> int:
    """Engine evaluations the recalculation will run after the described change."""
    cost = 0
    for step in planner.get_steps(conn, plan_id):
        if step.id == drop:
            continue
        fields = {
            "status": step.status,
            "item_text": step.item_text,
            "slot": step.slot,
            "custom_mods": step.custom_mods,
            "edits": step.edits,
        }
        if override is not None and override[0] == step.id:
            fields.update(override[1])
        cost += _has_effect(
            fields["status"],
            fields["item_text"],
            fields["slot"],
            fields["custom_mods"],
            fields["edits"],
        )
    if add is not None:
        cost += _has_effect(
            add.get("status", "planned"),
            add.get("item_text"),
            add.get("slot"),
            add["custom_mods"],
            add.get("edits"),
        )
    return cost


def _over_budget(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    engine: Engine,
    plan: planner.Plan,
    n: int,
) -> HTMLResponse | None:
    """Charge ``n`` evaluations BEFORE anything is written; a 429 answer when over the limit."""
    if n <= 0 or not _engine_ok(engine):
        return None  # nothing will run on the engine
    if _charge(conn, user, "plannereval", EVAL_LIMIT, n):
        return None
    return _fail(request, conn, league, user, engine, plan, LIMIT_MESSAGE, 429)


def _recalc_quietly(conn: sqlite3.Connection, engine: Engine, plan_id: int, user: User) -> bool:
    """Recalculate the expected numbers; False when that was not possible right now."""
    try:
        planner.recalc_steps(conn, engine, plan_id, user)
    except (KeyError, ValueError):
        logger.warning("planner plan %s: step recalculation skipped", plan_id, exc_info=True)
        return False
    return _steps_calculated(conn, plan_id)


def _steps_calculated(conn: sqlite3.Connection, plan_id: int) -> bool:
    """False when an open step is still stale (its stale_reason says why on the card)."""
    return planner.stale_summary(conn, plan_id)["steps"] == []


@router.post("/l/{slug}/planner/{plan_id}/recalc")
def steps_recalc(
    request: Request,
    plan_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    if not _engine_ok(engine):
        return _fail(request, conn, league, user, engine, plan, NO_ENGINE, 503)
    refused = _over_budget(request, conn, league, user, engine, plan, _recalc_cost(conn, plan.id))
    if refused is not None:
        return refused
    try:
        planner.recalc_steps(conn, engine, plan.id, user)
    except (EngineError, EngineInputError, ValueError) as exc:
        status, message = _engine_problem(exc)
        return _fail(request, conn, league, user, engine, plan, message, status)
    except KeyError:
        return _fail(request, conn, league, user, engine, plan, "Import the character first.", 400)
    if not _steps_calculated(conn, plan.id):
        reasons = [
            st.stale_reason or ""
            for st in planner.get_steps(conn, plan.id)
            if st.stale and st.status in pv.OPEN_STEP_STATUSES
        ]
        if planner.REASON_BUSY in reasons:
            return _fail(request, conn, league, user, engine, plan, BUSY, 503)
        if any(_engine_unavailable(r) or r == planner.REASON_FAILED for r in reasons):
            return _fail(request, conn, league, user, engine, plan, ENGINE_FAILED, 503)
        # over-limit or per-step problems are not an engine failure: the cards say why
        return _redirect(_plan_url(league, plan.id, notice="recalc_partial", anchor="next"))
    return _redirect(_plan_url(league, plan.id, notice="recalculated", anchor="next"))


def _engine_unavailable(reason: str) -> bool:
    """True when a stale reason says the engine itself was missing or busy."""
    return reason in (planner.REASON_UNAVAILABLE, planner.REASON_BUSY)


def _clean_url(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    if not value.lower().startswith(("http://", "https://")) or len(value) > 2000:
        raise ValueError("The trade link must start with http:// or https://.")
    return value


def _step_values(
    title: str,
    kind: str,
    slot: str,
    detail: str,
    est_cost: str,
    trade_url: str,
    item_text: str,
    custom_mods: str,
    cost_div: str = "",
) -> dict[str, Any]:
    title = title.strip()
    if not 1 <= len(title) <= MAX_TITLE:
        raise ValueError(f"The step needs a title (1 to {MAX_TITLE} characters).")
    if kind not in planner.STEP_KINDS:
        raise ValueError("Unknown step kind.")
    if len(detail) > MAX_STEP_TEXT:
        raise ValueError("The step detail is too long.")
    if len(est_cost.strip()) > 60:
        raise ValueError("The cost estimate is too long (60 characters at most).")
    item = item_text.replace("\r\n", "\n").strip()
    if len(item) > MAX_ITEM_TEXT:
        raise ValueError(f"The item text is too long (limit {MAX_ITEM_TEXT} characters).")
    mods = _parse_mod_lines(custom_mods)
    if len(slot.strip()) > 100:
        raise ValueError("The slot name is too long (100 characters at most).")
    price: float | None = None
    if cost_div.strip():
        try:
            price = float(cost_div.strip().replace(",", "."))
        except ValueError:
            raise ValueError("The price in divines must be a number.") from None
        if not 0 <= price <= planner.MAX_COST_DIV:
            raise ValueError(f"The price in divines must be 0 to {planner.MAX_COST_DIV:g}.")
    return {
        "title": title,
        "kind": kind,
        "slot": slot.strip() or None,
        "cost_div": price,
        "detail": detail.strip(),
        "est_cost": est_cost.strip() or None,
        "trade_url": _clean_url(trade_url),
        "item_text": item or None,
        "custom_mods": mods,
    }


def _check_step_slot(
    conn: sqlite3.Connection,
    engine: Engine,
    plan: planner.Plan,
    slot: str | None,
    unchanged: str | None = None,
) -> None:
    """ValueError for a slot the build does not have (a slot a step already had is let through)."""
    if not slot or slot == unchanged:
        return
    choices = _slot_choices(engine, planner.get_current(conn, plan))
    if choices and slot not in choices:
        raise ValueError(f"Unknown slot {slot[:40]!r} for this build.")


def _step_done(
    conn: sqlite3.Connection, league: Any, plan_id: int, notice: str, anchor: str
) -> RedirectResponse:
    """Redirect after a step change; says so when the numbers could not be recalculated."""
    if notice != "step_deleted" and not _steps_calculated(conn, plan_id):
        notice = "step_saved_norecalc"
    return _redirect(_plan_url(league, plan_id, notice=notice, anchor=anchor))


def _step_problem(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    engine: Engine,
    plan: planner.Plan,
    exc: Exception,
) -> HTMLResponse:
    if isinstance(exc, KeyError):  # a KeyError is also a LookupError: check it first
        return _fail(request, conn, league, user, engine, plan, "Import the character first.", 400)
    if isinstance(exc, LookupError):
        raise HTTPException(status_code=404, detail="Step not found") from None
    return _fail(request, conn, league, user, engine, plan, str(exc), 400)


@router.post("/l/{slug}/planner/{plan_id}/steps")
def step_add(
    request: Request,
    plan_id: int,
    title: str = Form("", max_length=1000),
    kind: str = Form("gear", max_length=20),
    slot: str = Form("", max_length=100),
    detail: str = Form("", max_length=20_000),
    est_cost: str = Form("", max_length=200),
    cost_div: str = Form("", max_length=20),
    trade_url: str = Form("", max_length=5000),
    item_text: str = Form("", max_length=50_000),
    custom_mods: str = Form("", max_length=20_000),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    try:
        values = _step_values(
            title, kind, slot, detail, est_cost, trade_url, item_text, custom_mods, cost_div
        )
        _check_step_slot(conn, engine, plan, values["slot"])
        if len(planner.get_steps(conn, plan.id)) >= planner.MAX_STEPS:
            raise ValueError(f"A plan can have at most {planner.MAX_STEPS} steps.")
    except ValueError as exc:
        return _step_problem(request, conn, league, user, engine, plan, exc)
    refused = _over_budget(
        request, conn, league, user, engine, plan, _recalc_cost(conn, plan.id, add=values)
    )
    if refused is not None:
        return refused
    try:
        planner.add_step(conn, engine, plan.id, user, values)
    except (ValueError, KeyError, LookupError) as exc:
        return _step_problem(request, conn, league, user, engine, plan, exc)
    return _step_done(conn, league, plan.id, "step_added", "next")


@router.post("/l/{slug}/planner/{plan_id}/steps/{step_id}/status")
def step_status(
    request: Request,
    plan_id: int,
    step_id: int,
    status: str = Form("", max_length=20),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    if status in planner.STEP_STATUSES and any(
        st.id == step_id for st in planner.get_steps(conn, plan.id)
    ):
        cost = _recalc_cost(conn, plan.id, override=(step_id, {"status": status}))
        refused = _over_budget(request, conn, league, user, engine, plan, cost)
        if refused is not None:
            return refused
    try:
        planner.set_step_status(conn, engine, plan.id, step_id, user, status)
    except (ValueError, KeyError, LookupError) as exc:
        return _step_problem(request, conn, league, user, engine, plan, exc)
    return _step_done(conn, league, plan.id, "step_saved", "next")


@router.post("/l/{slug}/planner/{plan_id}/steps/{step_id}/move")
def step_move(
    request: Request,
    plan_id: int,
    step_id: int,
    direction: str = Form("", max_length=10),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    if direction not in ("up", "down"):
        return _fail(request, conn, league, user, engine, plan, "Move up or down.", 400)
    if not any(st.id == step_id for st in planner.get_steps(conn, plan.id)):
        raise HTTPException(status_code=404, detail="Step not found")
    refused = _over_budget(request, conn, league, user, engine, plan, _recalc_cost(conn, plan.id))
    if refused is not None:
        return refused
    try:
        planner.move_step(conn, engine, plan.id, step_id, user, direction)
    except (ValueError, KeyError, LookupError) as exc:
        return _step_problem(request, conn, league, user, engine, plan, exc)
    return _step_done(conn, league, plan.id, "step_moved", f"step-{step_id}")


@router.post("/l/{slug}/planner/{plan_id}/steps/{step_id}/edit")
def step_edit(
    request: Request,
    plan_id: int,
    step_id: int,
    title: str = Form("", max_length=1000),
    kind: str = Form("gear", max_length=20),
    slot: str = Form("", max_length=100),
    detail: str = Form("", max_length=20_000),
    est_cost: str = Form("", max_length=200),
    cost_div: str = Form("", max_length=20),
    trade_url: str = Form("", max_length=5000),
    item_text: str = Form("", max_length=50_000),
    custom_mods: str = Form("", max_length=20_000),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    try:
        values = _step_values(
            title, kind, slot, detail, est_cost, trade_url, item_text, custom_mods, cost_div
        )
        existing = next((st for st in planner.get_steps(conn, plan.id) if st.id == step_id), None)
        if existing is None:
            raise LookupError(f"step {step_id} not found")
        _check_step_slot(conn, engine, plan, values["slot"], existing.slot)
    except (ValueError, LookupError) as exc:
        return _step_problem(request, conn, league, user, engine, plan, exc)
    cost = _recalc_cost(conn, plan.id, override=(step_id, values))
    refused = _over_budget(request, conn, league, user, engine, plan, cost)
    if refused is not None:
        return refused
    try:
        planner.update_step(conn, engine, plan.id, step_id, user, **values)
    except (ValueError, KeyError, LookupError) as exc:
        return _step_problem(request, conn, league, user, engine, plan, exc)
    return _step_done(conn, league, plan.id, "step_saved", f"step-{step_id}")


@router.post("/l/{slug}/planner/{plan_id}/steps/{step_id}/delete")
def step_delete(
    request: Request,
    plan_id: int,
    step_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    if not any(st.id == step_id for st in planner.get_steps(conn, plan.id)):
        raise HTTPException(status_code=404, detail="Step not found")
    cost = _recalc_cost(conn, plan.id, drop=step_id)
    refused = _over_budget(request, conn, league, user, engine, plan, cost)
    if refused is not None:
        return refused
    try:
        planner.delete_step(conn, engine, plan.id, step_id, user)
    except (ValueError, KeyError, LookupError) as exc:
        return _step_problem(request, conn, league, user, engine, plan, exc)
    return _step_done(conn, league, plan.id, "step_deleted", "next")


# --------------------------------------------------------------------------- targets

TARGET_STATS: tuple[str, ...] = (
    *planner_checks.WHITELIST,
    *(key for key, _ in pv.HIT_STATS),
)


def _save_targets(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    engine: Engine,
    plan: planner.Plan,
    targets: list[dict[str, Any]],
    notice: str,
) -> Response:
    try:
        planner.set_targets(conn, plan.id, user, targets)
    except ValueError as exc:
        return _fail(request, conn, league, user, engine, plan, str(exc), 400)
    return _redirect(_plan_url(league, plan.id, notice=notice, anchor="stats"))


def _target_rows(conn: sqlite3.Connection, plan_id: int) -> list[dict[str, Any]]:
    return [
        {"stat": t.stat, "op": t.op, "value": t.value, "label": t.label}
        for t in planner.get_targets(conn, plan_id=plan_id)
    ]


@router.post("/l/{slug}/planner/{plan_id}/targets")
def target_add(
    request: Request,
    plan_id: int,
    stat: str = Form("", max_length=64),
    op: str = Form("<=", max_length=2),
    value: str = Form("", max_length=30),
    label: str = Form("", max_length=200),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Add (or replace, one per stat) a target such as "Lightning resistance <= -200"."""
    plan = _owned_plan(conn, league, plan_id, user)
    if stat not in TARGET_STATS:
        return _fail(request, conn, league, user, engine, plan, "Pick a stat for the target.", 400)
    if op not in ("<=", ">="):
        return _fail(request, conn, league, user, engine, plan, "Pick at most or at least.", 400)
    try:
        number = float(value.replace(",", "."))
    except ValueError:
        return _fail(request, conn, league, user, engine, plan, "The target needs a number.", 400)
    targets = [t for t in _target_rows(conn, plan.id) if t["stat"] != stat]
    targets.append({"stat": stat, "op": op, "value": number, "label": label.strip()[:200]})
    return _save_targets(request, conn, league, user, engine, plan, targets, "target_saved")


@router.post("/l/{slug}/planner/{plan_id}/targets/{target_id}/delete")
def target_delete(
    request: Request,
    plan_id: int,
    target_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    engine: Engine = Depends(planner_engine),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    plan = _owned_plan(conn, league, plan_id, user)
    current = planner.get_targets(conn, plan_id=plan.id)
    if not any(t.id == target_id for t in current):
        raise HTTPException(status_code=404, detail="Target not found")
    keep = [
        {"stat": t.stat, "op": t.op, "value": t.value, "label": t.label}
        for t in current
        if t.id != target_id
    ]
    return _save_targets(request, conn, league, user, engine, plan, keep, "target_removed")
