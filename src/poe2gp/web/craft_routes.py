"""Craft planner pages: plan a craft, paste an item for next steps, log crafts and their steps."""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from poe2gp import craft_data, craft_item, craft_plan, crafts, links, prices
from poe2gp.auth import User, csrf_protect, require_user
from poe2gp.craft_data import Base, CraftData
from poe2gp.craft_plan import Action, Target
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

router = APIRouter()

SIDES = ("prefix", "suffix")
EXPLICIT_KINDS = ("normal", "desecrated", "crafted", "fractured")
STALE_AFTER = timedelta(hours=6)
REFRESH_COOLDOWN = timedelta(minutes=10)
MAX_TARGET_FIELDS = 40
MAX_TIMES = 1000
MAX_FREE_LINES = 12
MAX_CURRENCY_NAME = 80
DEFAULT_ILVL = 82
_QTY_LINE = re.compile(r"^\s*([0-9]{1,6})\s*[x×]\s*(.+?)\s*$", re.IGNORECASE)
_ASCII_INT = re.compile(r"[0-9]{1,6}")
_ATTEMPT_LOCK = threading.Lock()
_PRICE_NOTICES = {
    "refreshed": "Prices refreshed.",
    "failed": "Price refresh failed; cached prices were kept.",
    "toosoon": "Prices were refreshed less than 10 minutes ago; try again later.",
}

FormValues = dict[str, list[str]]


# --------------------------------------------------------------------------- helpers


async def form_values(request: Request) -> FormValues:
    """All submitted form fields as lists (multi-value checkboxes keep every value)."""
    form = await request.form()
    out: FormValues = {}
    for key in form.keys():
        out[key] = [v for v in form.getlist(key) if isinstance(v, str)]
    return out


def _first(form: FormValues, key: str, default: str = "") -> str:
    values = form.get(key)
    return values[0] if values else default


def _load() -> CraftData:
    return craft_data.load_craft_data()


def _ascii_int(raw: str, lo: int, hi: int) -> int | None:
    """Plain ASCII digits within [lo, hi], else None (no superscripts, no huge strings)."""
    raw = raw.strip()
    if not _ASCII_INT.fullmatch(raw):
        return None
    value = int(raw)
    return value if lo <= value <= hi else None


def _normalise_text(text: str) -> str:
    """Browsers submit textareas with CRLF; count and store LF only."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def text_hash(text: str) -> str:
    return hashlib.sha256(_normalise_text(text).strip().encode("utf-8")).hexdigest()[:16]


def _parse_ilvl(raw: str) -> int:
    parsed = _ascii_int(raw, 0, 10**6)
    if parsed is None:
        raise ValueError("Item level must be a whole number")
    ilvl = parsed
    if not 1 <= ilvl <= 100:
        raise ValueError("Item level must be between 1 and 100")
    return ilvl


def _target_id(side: str, family_type: str) -> str:
    return f"{side}|{family_type}"


def _selected_from_form(form: FormValues) -> dict[tuple[str, str], int | None]:
    """Checked targets with their optional minimum tier; garbage entries are ignored."""
    selected: dict[tuple[str, str], int | None] = {}
    for raw in form.get("target", [])[:MAX_TARGET_FIELDS]:
        side, _, ftype = raw.partition("|")
        if side not in SIDES or not ftype or len(ftype) > 200:
            continue
        selected[(side, ftype)] = _ascii_int(_first(form, "min__" + raw), 1, 100)
    return selected


def _targets(selected: dict[tuple[str, str], int | None]) -> list[Target]:
    return [Target(ftype, side, mt) for (side, ftype), mt in selected.items()]


def _hidden_targets(selected: dict[tuple[str, str], int | None]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for (side, ftype), mt in selected.items():
        tid = _target_id(side, ftype)
        out.append(("target", tid))
        if mt is not None:
            out.append(("min__" + tid, str(mt)))
    return out


def _one_line(text: str) -> str:
    return " / ".join(text.splitlines())


def _picker(
    data: CraftData, base: Base, ilvl: int, selected: dict[tuple[str, str], int | None]
) -> dict[str, Any]:
    """Pool of a base for the target picker: families per side + essence/alloy-only mods."""
    shown: set[tuple[str, str]] = set()
    sides: dict[str, list[dict[str, Any]]] = {s: [] for s in SIDES}
    for fam in data.pool(base, ilvl):
        key = (fam.side, fam.type)
        shown.add(key)
        sides[fam.side].append(
            {
                "id": _target_id(*key),
                "label": _one_line(
                    craft_plan.target_label(Target(fam.type, fam.side), base, ilvl, data)
                ),
                "checked": key in selected,
                "min": selected.get(key),
                "tiers": [
                    {
                        "tier": t.tier,
                        "level": t.mod.level,
                        "text": _one_line(t.mod.text),
                        "available": t.available,
                    }
                    for t in fam.tiers
                ],
            }
        )
    only: dict[tuple[str, str], dict[str, Any]] = {}
    for et in craft_plan.essence_targets(base, data):
        key = (et.side, et.family_type)
        only[key] = {
            "id": _target_id(*key),
            "side": et.side,
            "label": _one_line(et.text),
            "via": list(et.currencies),
            "checked": key in selected,
        }
    for key in selected:  # current item mods that are in neither list stay visible
        if key not in shown and key not in only:
            only[key] = {
                "id": _target_id(*key),
                "side": key[0],
                "label": craft_plan.target_label(Target(key[1], key[0]), base, ilvl, data),
                "via": [],
                "checked": True,
            }
    return {"sides": sides, "essence_only": sorted(only.values(), key=lambda e: e["label"])}


def _price_info(conn: sqlite3.Connection, league_id: int, now: datetime) -> dict[str, Any]:
    book = prices.price_book(conn, league_id)
    fetched = prices.prices_fetched_at(conn, league_id)
    age: timedelta | None = None
    if fetched:
        try:
            age = now - datetime.strptime(fetched, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError:
            age = None
    ex_price = book.get("Exalted Orb")
    minutes = None if age is None else max(0, int(age.total_seconds() // 60))
    return {
        "book": book,
        "epd": (1.0 / ex_price) if ex_price and ex_price > 0 else None,
        "fetched_at": fetched,
        "age_text": None
        if minutes is None
        else (f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"),
        "stale": age is None or age > STALE_AFTER,
        "can_refresh": age is None or age >= REFRESH_COOLDOWN,
    }


def _base_links(league: Any, base: Base) -> dict[str, str | None]:
    trade_id = league["trade_id"] if "trade_id" in league.keys() else None
    return {
        "trade": links.item_trade_url(str(trade_id), base.name, kind="base") if trade_id else None,
        "poe2db": links.poe2db_url(base.name),
    }


def _item_state(
    data: CraftData, text: str
) -> tuple[craft_item.ParsedItem, craft_item.ItemState] | str:
    parsed = craft_item.parse_item(text)
    if isinstance(parsed, str):
        return parsed
    state = craft_item.resolve(parsed, data)
    if isinstance(state, str):
        return state
    return parsed, state


def _card(parsed: craft_item.ParsedItem | None, state: craft_item.ItemState) -> dict[str, Any]:
    mods = []
    for m in state.mods:
        mods.append(
            {
                "side": m.side or "",
                "tier": m.tier,
                "kind": m.kind,
                "lines": list(m.values) or m.text.splitlines(),
            }
        )
    return {
        "name": (parsed.name if parsed and parsed.name else None) or state.base.name,
        "base": state.base.name,
        "rarity": state.rarity.lower(),
        "ilvl": state.ilvl,
        "mods": mods,
        "unresolved": list(state.unresolved),
        "tiers_known": state.tiers_known,
        "corrupted": state.corrupted,
    }


def _mod_key(m: craft_item.StateMod) -> tuple[str, str]:
    return (m.side or "", m.family_type or "\n".join(m.values) or m.text)


def _mod_desc(m: craft_item.StateMod) -> str:
    tier = f"T{m.tier} " if m.tier else ""
    kind = f"{m.kind} " if m.kind != "normal" else ""
    return f"{kind}{m.side or 'mod'} {tier}: " + " / ".join(m.values or m.text.splitlines())


def _diff(
    before: craft_item.ItemState | None, after: craft_item.ItemState | None
) -> list[dict[str, str]]:
    if before is None or after is None:
        return []
    old = {_mod_key(m): m for m in before.mods}
    new = {_mod_key(m): m for m in after.mods}
    out: list[dict[str, str]] = []
    for key, m in old.items():
        if key not in new:
            out.append({"change": "removed", "text": _mod_desc(m)})
    for key, m in new.items():
        prev = old.get(key)
        if prev is None:
            out.append({"change": "added", "text": _mod_desc(m)})
        elif (prev.tier, prev.kind, prev.values) != (m.tier, m.kind, m.values):
            out.append({"change": "changed", "text": f"{_mod_desc(prev)}  ->  {_mod_desc(m)}"})
    return out


def _has_open_slots(state: craft_item.ItemState) -> bool:
    """True when the item can still take another explicit modifier."""
    if state.corrupted:
        return False
    cap = {"normal": 0, "magic": 1, "rare": 3}.get(state.rarity.lower())
    if cap is None:
        return False
    if cap == 0:
        return True
    used = {side: 0 for side in SIDES}
    for m in state.mods:
        if m.side in used and m.kind in EXPLICIT_KINDS:
            used[m.side] += 1
    return any(n < cap for n in used.values())


def _result_actions(
    state: craft_item.ItemState, targets: list[Target], info: dict[str, Any], data: CraftData
) -> list[Action]:
    return craft_plan.next_actions(
        craft_plan.from_item_state(state),
        targets,
        info["book"],
        data,
        exalted_per_divine=info["epd"],
    )


def _page(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    *,
    data: CraftData,
    tab: str = "plan",
    status_code: int = 200,
    **extra: Any,
) -> HTMLResponse:
    info = _price_info(conn, int(league["id"]), datetime.now(UTC))
    ctx: dict[str, Any] = {
        "tab": tab,
        "data": data,
        "data_empty": data.empty,
        "classes": [] if data.empty else data.item_classes(),
        "prices": info,
        "price_notice": _PRICE_NOTICES.get(request.query_params.get("p", "")),
        "default_ilvl": DEFAULT_ILVL,
        "plan": None,
        "paste": None,
        "form": {},
        "error": None,
    }
    ctx.update(extra)
    return render(request, "craft.html", ctx, status_code=status_code, league=league)


def _plan_view(
    data: CraftData,
    league: Any,
    info: dict[str, Any],
    base: Base,
    ilvl: int,
    selected: dict[tuple[str, str], int | None],
    *,
    actions: list[Action] | None,
    errors: list[str],
    kind: str,
) -> dict[str, Any]:
    return {
        "base": base,
        "ilvl": ilvl,
        "kind": kind,  # "route" | "next"
        "errors": errors,
        "actions": actions,
        "targets": [
            {
                "label": craft_plan.target_label(Target(ft, side), base, ilvl, data),
                "side": side,
                "min": mt,
            }
            for (side, ft), mt in selected.items()
        ],
        "hidden": _hidden_targets(selected),
        "links": _base_links(league, base),
        "default_title": f"{base.name} craft",
    }


# --------------------------------------------------------------------------- plan tab


@router.get("/l/{slug}/craft", response_class=HTMLResponse)
def craft_page(
    request: Request,
    item_class: str = Query("", max_length=60),
    base: str = Query("", max_length=120),
    ilvl: int = Query(DEFAULT_ILVL, ge=1, le=100),
    tab: str = Query("plan", pattern="^(plan|paste)$"),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    data = _load()
    form = {"item_class": item_class, "base": base, "ilvl": ilvl}
    extra: dict[str, Any] = {"form": form}
    if not data.empty:
        chosen = data.base_by_name(base) if base else None
        if chosen is not None and item_class and chosen.item_class != item_class:
            chosen = None  # the class was changed without JS: the old base is stale
            form["base"] = ""
        if chosen is not None:
            form["item_class"] = chosen.item_class
            extra["bases"] = data.bases(chosen.item_class)
            extra["pool"] = {
                "base": chosen,
                "ilvl": ilvl,
                "picker": _picker(data, chosen, ilvl, {}),
                "links": _base_links(league, chosen),
            }
        elif item_class in data.item_classes():
            extra["bases"] = data.bases(item_class)
    return _page(request, conn, league, data=data, tab=tab, **extra)


@router.get("/l/{slug}/craft/bases", response_class=HTMLResponse)
def craft_bases(
    request: Request,
    item_class: str = Query("", max_length=60),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
) -> Response:
    data = _load()
    bases = data.bases(item_class) if not data.empty else []
    return render(request, "_craft_bases.html", {"bases": bases}, league=league)


@router.get("/l/{slug}/craft/pool", response_class=HTMLResponse)
def craft_pool(
    request: Request,
    base: str = Query("", max_length=120),
    ilvl: int = Query(DEFAULT_ILVL, ge=1, le=100),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
) -> Response:
    data = _load()
    chosen = None if data.empty else data.base_by_name(base)
    pool = (
        None
        if chosen is None
        else {
            "base": chosen,
            "ilvl": ilvl,
            "picker": _picker(data, chosen, ilvl, {}),
            "links": _base_links(league, chosen),
        }
    )
    return render(
        request, "_craft_pool.html", {"pool": pool, "data_empty": data.empty}, league=league
    )


@router.post("/l/{slug}/craft/plan", response_class=HTMLResponse)
def craft_plan_route(
    request: Request,
    form: FormValues = Depends(form_values),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    data = _load()
    if data.empty:
        return _page(request, conn, league, data=data)
    base_name = _first(form, "base")
    base = data.base_by_name(base_name)
    form_echo = {"base": base_name, "ilvl": _first(form, "ilvl")}
    try:
        ilvl = _parse_ilvl(_first(form, "ilvl"))
    except ValueError as exc:
        return _page(
            request, conn, league, data=data, form=form_echo, error=str(exc), status_code=422
        )
    if base is None:
        return _page(
            request, conn, league, data=data, form=form_echo, error="Unknown base", status_code=422
        )
    selected = _selected_from_form(form)
    info = _price_info(conn, int(league["id"]), datetime.now(UTC))
    targets = _targets(selected)
    errors = craft_plan.validate_targets(targets, base, ilvl, data) if targets else []
    if not targets:
        errors = ["Tick at least one modifier you want."]
    actions = (
        None
        if errors
        else craft_plan.route(
            base, ilvl, targets, info["book"], data, exalted_per_divine=info["epd"]
        )
    )
    plan = _plan_view(
        data, league, info, base, ilvl, selected, actions=actions, errors=errors, kind="route"
    )
    form_echo["item_class"] = base.item_class
    return _page(
        request,
        conn,
        league,
        data=data,
        form=form_echo,
        bases=data.bases(base.item_class),
        pool={
            "base": base,
            "ilvl": ilvl,
            "picker": _picker(data, base, ilvl, selected),
            "links": plan["links"],
        },
        plan=plan,
    )


# --------------------------------------------------------------------------- paste tab


@router.post("/l/{slug}/craft/paste", response_class=HTMLResponse)
def craft_paste(
    request: Request,
    form: FormValues = Depends(form_values),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    data = _load()
    text = _normalise_text(_first(form, "text"))
    if data.empty:
        return _page(
            request,
            conn,
            league,
            data=data,
            tab="paste",
            form={"text": text[: craft_item.MAX_ITEM_TEXT]},
        )
    echo = {"text": text[: craft_item.MAX_ITEM_TEXT]}

    def fail(message: str) -> Response:
        return _page(
            request, conn, league, data=data, tab="paste", form=echo, error=message, status_code=422
        )

    if len(text) > craft_item.MAX_ITEM_TEXT:
        return fail(
            f"Item text is too long ({len(text)} characters, limit {craft_item.MAX_ITEM_TEXT})."
        )
    res = _item_state(data, text)
    if isinstance(res, str):
        return fail(res)
    parsed, state = res
    info = _price_info(conn, int(league["id"]), datetime.now(UTC))
    # a different item than the one the targets were ticked for: start over
    explicit = "plan" in form and _first(form, "text_hash") == text_hash(text)
    selected = _selected_from_form(form)
    if not explicit:  # first look: prefill with what the item already has
        selected = {
            (m.side, m.family_type): None
            for m in state.mods
            if m.side in SIDES and m.family_type and m.kind in EXPLICIT_KINDS
        }
    targets = _targets(selected)
    open_slots = _has_open_slots(state)
    actions: list[Action] | None = None
    errors: list[str] = []
    if not targets:
        errors = ["Tick at least one modifier you want."] if explicit else []
    else:
        errors = craft_plan.validate_targets(targets, state.base, state.ilvl, data)
        if not errors and (explicit or open_slots):
            actions = _result_actions(state, targets, info, data)
    plan = _plan_view(
        data,
        league,
        info,
        state.base,
        state.ilvl,
        selected,
        actions=actions,
        errors=errors,
        kind="next",
    )
    paste = {
        "card": _card(parsed, state),
        "picker": _picker(data, state.base, state.ilvl, selected),
        "explicit": explicit,
        "open_slots": open_slots,
        "text_hash": text_hash(text),
    }
    return _page(request, conn, league, data=data, tab="paste", form=echo, paste=paste, plan=plan)


# --------------------------------------------------------------------------- prices


@router.post("/l/{slug}/craft/prices")
def craft_prices(
    request: Request,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    now = datetime.now(UTC)
    info = _price_info(conn, int(league["id"]), now)
    code = "toosoon"
    league_id = int(league["id"])
    with _ATTEMPT_LOCK:  # check + record atomically, before fetching: failures count too
        attempts: dict[int, datetime] | None = getattr(
            request.app.state, "craft_refresh_attempts", None
        )
        if attempts is None:
            attempts = {}
            request.app.state.craft_refresh_attempts = attempts
        last = attempts.get(league_id)
        allowed = info["can_refresh"] and (last is None or now - last >= REFRESH_COOLDOWN)
        if allowed:
            attempts[league_id] = now
    if allowed:
        factory = getattr(request.app.state, "http_client_factory", None)
        client: httpx.Client = factory() if factory is not None else httpx.Client(timeout=20)
        try:
            count = prices.refresh_prices(conn, client, dict(league), now)
        finally:
            client.close()
        code = "refreshed" if count else "failed"
        logger.info("craft page price refresh for %s stored %d", league["slug"], count)
    return RedirectResponse(f"/l/{league['slug']}/craft?p={code}", status_code=303)


# --------------------------------------------------------------------------- crafts


def _craft_or_404(conn: sqlite3.Connection, craft_id: int, league: Any) -> crafts.Craft:
    craft = crafts.get_craft(conn, craft_id)
    if craft is None or craft.league_id != int(league["id"]):
        raise HTTPException(status_code=404, detail="Craft not found")
    return craft


def _can_edit(craft: crafts.Craft, user: User) -> bool:
    return user.is_admin or craft.user_id == user.id


@router.post("/l/{slug}/crafts")
def save_craft(
    request: Request,
    form: FormValues = Depends(form_values),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    data = _load()
    base = None if data.empty else data.base_by_name(_first(form, "base"))
    echo = {"base": _first(form, "base"), "ilvl": _first(form, "ilvl")}

    def fail(message: str) -> Response:
        return _page(request, conn, league, data=data, form=echo, error=message, status_code=422)

    if base is None:
        return fail("Unknown base (is the craft data built?)")
    selected = _selected_from_form(form)
    try:
        ilvl = _parse_ilvl(_first(form, "ilvl"))
        targets = _targets(selected)
        if not targets:
            raise ValueError("Tick at least one modifier you want.")
        errors = craft_plan.validate_targets(targets, base, ilvl, data)
        if errors:
            raise ValueError(" ".join(errors))
        craft_id = crafts.create_craft(
            conn,
            league_id=int(league["id"]),
            user_id=user.id,
            title=_first(form, "title") or f"{base.name} craft",
            base_name=base.name,
            item_class=base.item_class,
            ilvl=ilvl,
            targets=[
                {"family_type": ft, "side": side, "min_tier": mt}
                for (side, ft), mt in selected.items()
            ],
        )
    except ValueError as exc:
        return fail(str(exc))
    return RedirectResponse(f"/l/{league['slug']}/crafts/{craft_id}", status_code=303)


def _craft_stats(conn: sqlite3.Connection, league_id: int) -> dict[int, tuple[int, float, int]]:
    """craft id -> (step count, priced sum in div, steps without price), one grouped query."""
    rows = conn.execute(
        """SELECT s.craft_id AS craft_id, COUNT(*) AS n,
                  COALESCE(SUM(s.cost_div), 0) AS spent,
                  SUM(CASE WHEN s.cost_div IS NULL THEN 1 ELSE 0 END) AS unknown
             FROM craft_steps s JOIN crafts c ON c.id = s.craft_id
            WHERE c.league_id = ?
            GROUP BY s.craft_id""",
        (league_id,),
    ).fetchall()
    return {int(r["craft_id"]): (int(r["n"]), float(r["spent"]), int(r["unknown"])) for r in rows}


@router.get("/l/{slug}/crafts", response_class=HTMLResponse)
def crafts_page(
    request: Request,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    rows = []
    stats = _craft_stats(conn, int(league["id"]))
    for craft in crafts.list_crafts(conn, int(league["id"])):
        n, spent, unknown = stats.get(craft.id, (0, 0.0, 0))
        rows.append({"craft": craft, "steps": n, "spent": spent, "unknown": unknown})
    info = _price_info(conn, int(league["id"]), datetime.now(UTC))
    return render(
        request,
        "crafts.html",
        {"rows": rows, "prices": info, "data": _load()},
        league=league,
    )


def _targets_of(craft: crafts.Craft) -> list[Target]:
    out = []
    for t in craft.targets:
        mt = t.get("min_tier")
        out.append(Target(str(t["family_type"]), str(t["side"]), int(mt) if mt else None))
    return out


def _detail_context(
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    craft: crafts.Craft,
    *,
    error: str | None = None,
    form: dict[str, str] | None = None,
) -> dict[str, Any]:
    data = _load()
    info = _price_info(conn, int(league["id"]), datetime.now(UTC))
    steps = crafts.list_steps(conn, craft.id)
    base = None if data.empty else data.base_by_name(craft.base_name)
    targets = _targets_of(craft)
    rows: list[dict[str, Any]] = []
    prev_state: craft_item.ItemState | None = None
    latest: craft_item.ItemState | None = None
    for step in steps:
        row: dict[str, Any] = {"step": step, "card": None, "diff": [], "problem": None}
        if step.item_text and not data.empty:
            res = _item_state(data, step.item_text)
            if isinstance(res, str):
                row["problem"] = res
            else:
                parsed, state = res
                row["card"] = _card(parsed, state)
                row["diff"] = _diff(prev_state, state)
                row["first"] = prev_state is None
                prev_state = latest = state
        rows.append(row)
    spent, unknown = crafts.total_cost(steps)
    actions: list[Action] = []
    heading = "Next steps"
    if base is not None and craft.status == "open":
        if latest is not None:
            actions = _result_actions(latest, targets, info, data)
        elif not steps:
            heading = "Planned route from a white base"
            actions = craft_plan.route(
                base, craft.ilvl, targets, info["book"], data, exalted_per_divine=info["epd"]
            )
    return {
        "craft": craft,
        "rows": rows,
        "spent": spent,
        "unknown": unknown,
        "spent_ex": spent * info["epd"] if info["epd"] else None,
        "actions": actions,
        "actions_heading": heading,
        "target_labels": [
            {
                "label": craft_plan.target_label(t, base, craft.ilvl, data)
                if base
                else t.family_type,
                "side": t.side,
                "min": t.min_tier,
            }
            for t in targets
        ],
        "can_edit": _can_edit(craft, user),
        "prices": info,
        "data_empty": data.empty,
        "data": data,
        "links": _base_links(league, base) if base is not None else None,
        "error": error,
        "form": form or {},
    }


@router.get("/l/{slug}/crafts/{craft_id}", response_class=HTMLResponse)
def craft_detail(
    request: Request,
    craft_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    craft = _craft_or_404(conn, craft_id, league)
    return render(
        request, "craft_detail.html", _detail_context(conn, league, user, craft), league=league
    )


def _step_currencies(
    form: FormValues, actions: list[Action], book: dict[str, float]
) -> tuple[str, list[tuple[str, int]], float | None]:
    """(action text, currencies, cost in divines or None when a price is missing)."""
    choice = _first(form, "choice")
    if choice and choice != "free":
        action = next((a for a in actions if a.kind != "stop" and a.title == choice), None)
        if action is None:
            raise ValueError(
                "That suggestion is no longer current; reload the page and pick again."
            )
        times = _ascii_int(_first(form, "times", "1"), 1, MAX_TIMES)
        if times is None:
            raise ValueError(f"Attempts must be a whole number between 1 and {MAX_TIMES}")
        used = [(c.name, c.qty * times) for c in action.currencies]
        if action.omen:
            used.append((action.omen, times))
        text = action.title if times == 1 else f"{action.title} x{times}"
        return text, used, _cost(used, book)
    text = _first(form, "free_action").strip()
    if not text:
        raise ValueError("Pick a suggested action or describe your own.")
    used = []
    lines = [ln for ln in _first(form, "free_currencies").splitlines() if ln.strip()]
    if len(lines) > MAX_FREE_LINES:
        raise ValueError(f"At most {MAX_FREE_LINES} currency lines")
    for line in lines:
        match = _QTY_LINE.match(line)
        if match is None:
            raise ValueError(
                f"Cannot read currency line {line.strip()[:40]!r}; use '3 x Chaos Orb'"
            )
        name = match.group(2)
        if len(name) > MAX_CURRENCY_NAME:
            raise ValueError(f"Currency names are limited to {MAX_CURRENCY_NAME} characters")
        qty = _ascii_int(match.group(1), 1, 100000)
        if qty is None:
            raise ValueError(f"Bad quantity in {line.strip()[:40]!r}")
        used.append((name, qty))
    return text, used, _cost(used, book)


def _cost(used: list[tuple[str, int]], book: dict[str, float]) -> float | None:
    total = 0.0
    for name, qty in used:
        price = prices.price_by_name(book, name)
        if price is None:
            return None
        total += qty * price
    return total


@router.post("/l/{slug}/crafts/{craft_id}/steps")
def log_step(
    request: Request,
    craft_id: int,
    form: FormValues = Depends(form_values),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    craft = _craft_or_404(conn, craft_id, league)
    if not _can_edit(craft, user):
        raise HTTPException(status_code=403, detail="Only the owner or an admin can log steps")
    data = _load()
    echo = {
        k: _first(form, k)
        for k in ("choice", "times", "free_action", "free_currencies", "item_text")
    }
    try:
        context = _detail_context(conn, league, user, craft)
        text, used, cost = _step_currencies(form, context["actions"], context["prices"]["book"])
        item_text = _normalise_text(_first(form, "item_text")).strip() or None
        if item_text is not None:
            if len(item_text) > craft_item.MAX_ITEM_TEXT:
                raise ValueError(
                    f"Item text is too long (limit {craft_item.MAX_ITEM_TEXT} characters)"
                )
            res = _item_state(data, item_text)
            if isinstance(res, str):
                raise ValueError(f"Item after the step: {res}")
        crafts.add_step(
            conn,
            craft.id,
            user_id=user.id,
            is_admin=user.is_admin,
            action=text,
            currencies=used,
            cost_div=0.0 if not used else cost,
            item_text=item_text,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Not allowed") from exc
    except ValueError as exc:
        return render(
            request,
            "craft_detail.html",
            _detail_context(conn, league, user, craft, error=str(exc), form=echo),
            status_code=422,
            league=league,
        )
    return RedirectResponse(f"/l/{league['slug']}/crafts/{craft.id}", status_code=303)


@router.post("/l/{slug}/crafts/{craft_id}/status")
def craft_status(
    craft_id: int,
    form: FormValues = Depends(form_values),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    craft = _craft_or_404(conn, craft_id, league)
    if not _can_edit(craft, user):
        raise HTTPException(status_code=403, detail="Only the owner or an admin can change this")
    try:
        crafts.set_status(
            conn, craft.id, _first(form, "status"), user_id=user.id, is_admin=user.is_admin
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Not allowed") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RedirectResponse(f"/l/{league['slug']}/crafts/{craft.id}", status_code=303)


@router.post("/l/{slug}/crafts/{craft_id}/steps/{step_id}/delete")
def delete_craft_step(
    craft_id: int,
    step_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    craft = _craft_or_404(conn, craft_id, league)
    if not _can_edit(craft, user):
        raise HTTPException(status_code=403, detail="Only the owner or an admin can delete steps")
    if all(s.id != step_id for s in crafts.list_steps(conn, craft.id)):
        raise HTTPException(status_code=404, detail="Step not found")
    try:
        crafts.delete_step(conn, step_id, user_id=user.id, is_admin=user.is_admin)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Not allowed") from exc
    return RedirectResponse(f"/l/{league['slug']}/crafts/{craft.id}", status_code=303)
