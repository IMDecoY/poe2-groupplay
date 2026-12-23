"""Craft pages: list, item builder (base + mods or a pasted item) and craft path."""

from __future__ import annotations

import itertools
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from poe2gp import (
    craft_data,
    craft_estimate,
    craft_item,
    craft_market,
    craft_methods,
    craft_plan,
    craft_suggest,
    crafts,
    links,
    prices,
)
from poe2gp.auth import User, csrf_protect, require_user
from poe2gp.craft_data import Base, CraftData
from poe2gp.craft_plan import Action, Target
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

router = APIRouter()

SIDES = ("prefix", "suffix")
EXPLICIT_KINDS = ("normal", "desecrated", "crafted", "fractured")
STALE_AFTER = timedelta(hours=3)
MAX_PER_SIDE = 3
MAX_TARGET_FIELDS = 40
MAX_TIMES = 1000
DEFAULT_ILVL = 82
_ASCII_INT = re.compile(r"[0-9]{1,6}")

FormValues = dict[str, list[str]]

# label legend shown with every method table (craft_rules labels, spec K-2)
LABEL_HELP = {
    "GAME": "the game's own item text says so",
    "CONFIRMED": "official GGG text or two independent sources",
    "LIKELY": "one good source (for example poe2db)",
    "UNVERIFIED": "an assumption of this planner, or the game text changed",
    "CONFLICT": "sources disagree",
}
_UID = itertools.count(1)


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
                "side": fam.side,
                "groups": list(fam.groups),
                "blocked": "",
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
            "groups": [],
            "blocked": "",
        }
    for key in selected:  # current item mods that are in neither list stay visible
        if key not in shown and key not in only:
            only[key] = {
                "id": _target_id(*key),
                "side": key[0],
                "label": craft_plan.target_label(Target(key[1], key[0]), base, ilvl, data),
                "via": [],
                "checked": True,
                "groups": [],
                "blocked": "",
            }
    picker = {"sides": sides, "essence_only": sorted(only.values(), key=lambda e: e["label"])}
    _apply_blocks(picker)
    return picker


def _apply_blocks(picker: dict[str, Any]) -> None:
    """Grey out families that cannot be added next to the ticked ones (same modifier group,
    or the side already holds 3). The page script repeats this live; this is the no-JS state."""
    rows = [f for side in SIDES for f in picker["sides"][side]] + picker["essence_only"]
    ticked = [f for f in rows if f["checked"]]
    full = {
        side: sum(1 for f in ticked if (f.get("side") or "") == side) >= MAX_PER_SIDE
        for side in SIDES
    }
    for f in rows:
        if f["checked"]:
            continue
        mine = set(f["groups"])
        clash = next((t for t in ticked if mine & set(t["groups"])), None)
        if clash is not None:
            f["blocked"] = f"conflicts with {clash['label']}"
        elif full.get(f["side"], False):
            f["blocked"] = f"{f['side']} slots full ({MAX_PER_SIDE}/{MAX_PER_SIDE})"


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
    card = {
        "name": (parsed.name if parsed and parsed.name else None) or state.base.name,
        "base": state.base.name,
        "rarity": state.rarity.lower(),
        "ilvl": state.ilvl,
        "mods": mods,
        "unresolved": list(state.unresolved),
        "tiers_known": state.tiers_known,
        "corrupted": state.corrupted,
    }
    card["shared"] = _shared_card(card)
    return card


def _mod_line(mod: dict[str, Any]) -> str:
    """One explicit line for the shared item card: "Prefix T7 - text (desecrated)"."""
    head = (mod["side"] or "mod").capitalize() + (f" T{mod['tier']}" if mod["tier"] else "")
    kind = "" if mod["kind"] == "normal" else f" ({mod['kind']})"
    return f"{head}: {' / '.join(mod['lines'])}{kind}"


def _shared_card(card: dict[str, Any]) -> dict[str, Any]:
    """``card`` as the dict ``_item_card.html`` renders, so craft pages share the site's
    item card (tier and kind stay in the line text; the card has no chips)."""
    notes = [f"not recognised: {u}" for u in card["unresolved"]]
    if card["corrupted"]:
        notes.append("corrupted")
    return {
        "uid": f"craft{next(_UID)}",
        "name": card["name"],
        "base_type": card["base"],
        "rarity": card["rarity"],
        "requirements": f"item level {card['ilvl']}",
        "implicits": [],
        "runes": [],
        "explicits": [_mod_line(m) for m in card["mods"]] or ["no explicit modifiers"],
        "flavour": [],
        "notes": notes,
        "origin": "paste",
    }


def target_card(craft: crafts.Craft, chips: list[dict[str, Any]]) -> dict[str, Any]:
    """The wanted modifiers of a craft as a shared-item-card dict."""
    lines = [
        f"{c['side'].capitalize()}: {c['label']}" + (f" (T{c['min']}+)" if c.get("min") else "")
        for c in chips
    ]
    return {
        "uid": f"target{craft.id}",
        "name": craft.base_name,
        "base_type": "wanted modifiers",
        "rarity": "rare",
        "requirements": f"item level {craft.ilvl}",
        "implicits": [],
        "runes": [],
        "explicits": lines or ["no wanted modifiers"],
        "flavour": [],
        "notes": [],
        "origin": "game",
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


# --------------------------------------------------------------------------- shared views

OPEN_STATUSES = ("planned", "crafting")
INFO_KINDS = ("stop", "blocked")  # shown as notes, never as a step with a "Done" form
GROUP_ORDER = (
    ("crafting", "Crafting"),
    ("planned", "Planned"),
    ("done", "Done"),
    ("abandoned", "Abandoned"),
)
BASE_RESULT_LIMIT = 40
SUGGESTION_LIMIT = 40
MAX_TITLE_FIELD = 120
CARD_LIMIT = 200  # crafts shown per tab; the page says so when it is reached
_SUMMARY_CACHE: dict[tuple[int, str, str | None, str], dict[str, Any] | None] = {}
_SUMMARY_CACHE_MAX = 512
_MISS: Any = object()


class _Labels:
    """Cheap target labels: one pool lookup per (base, ilvl), not a planner context per target."""

    def __init__(self, data: CraftData) -> None:
        self._data = data
        self._fams: dict[tuple[str, int], dict[tuple[str, str], Any]] = {}

    def _families(self, base_name: str, ilvl: int) -> dict[tuple[str, str], Any]:
        key = (base_name, ilvl)
        if key not in self._fams:
            base = None if self._data.empty else self._data.base_by_name(base_name)
            self._fams[key] = (
                {} if base is None else {(f.side, f.type): f for f in self._data.pool(base, ilvl)}
            )
        return self._fams[key]

    def label(self, base_name: str, ilvl: int, target: Target) -> str:
        fam = self._families(base_name, ilvl).get((target.side, target.family_type))
        if fam is not None and fam.tiers:
            tier = next((t for t in fam.tiers if t.available), fam.tiers[0])
            return _one_line(tier.mod.text)
        base = None if self._data.empty else self._data.base_by_name(base_name)
        if base is not None:
            return _one_line(craft_plan.target_label(target, base, ilvl, self._data))
        return target.family_type

    def chips(self, base_name: str, ilvl: int, targets: list[Target]) -> list[dict[str, Any]]:
        return [
            {
                "label": self.label(base_name, ilvl, t),
                "side": t.side,
                "min": t.min_tier,
            }
            for t in targets
        ]


def _targets_of(craft: crafts.Craft) -> list[Target]:
    out = []
    for t in craft.targets:
        mt = t.get("min_tier")
        out.append(Target(str(t["family_type"]), str(t["side"]), int(mt) if mt else None))
    return out


def _latest_state(
    data: CraftData, steps: list[crafts.CraftStep]
) -> tuple[craft_item.ParsedItem, craft_item.ItemState] | None:
    """The newest pasted item that still reads (the state the path is planned from)."""
    if data.empty:
        return None
    for step in reversed(steps):
        if step.item_text:
            res = _item_state(data, step.item_text)
            if not isinstance(res, str):
                return res
    return None


def _real_actions(actions: list[Action]) -> list[Action]:
    return [a for a in actions if a.kind not in INFO_KINDS]


def _craft_summary(
    craft: crafts.Craft,
    load_steps: Callable[[], list[crafts.CraftStep]],
    data: CraftData,
    info: dict[str, Any],
) -> dict[str, Any] | None:
    """Expected total for a list card: whole route from a white base, or the best next step
    when an item was pasted. Cached per (craft, update time, price snapshot, craft-data version);
    ``load_steps`` is only called on a cache miss."""
    if craft.status not in OPEN_STATUSES or data.empty:
        return None
    key = (craft.id, craft.updated_at, info["fetched_at"], data.version)
    hit = _SUMMARY_CACHE.get(key, _MISS)
    if hit is not _MISS:
        return hit  # type: ignore[no-any-return]
    base = data.base_by_name(craft.base_name)
    summary: dict[str, Any] | None = None
    if base is not None:
        targets = _targets_of(craft)
        latest = _latest_state(data, load_steps())
        if latest is not None:
            actions = _real_actions(_result_actions(latest[1], targets, info, data))[:1]
            mode = "next"
        else:
            actions = _real_actions(
                craft_plan.route(
                    base, craft.ilvl, targets, info["book"], data, exalted_per_divine=info["epd"]
                )
            )
            mode = "route"
        if actions:
            total, at_least = craft_estimate.plan_total(actions)
            summary = {
                "mode": mode,
                "div": total,
                "at_least": at_least,
                "unknown": at_least and total == 0,  # nothing priced/modelled yet
            }
            summary["ex"] = total * info["epd"] if info["epd"] else None
    if len(_SUMMARY_CACHE) >= _SUMMARY_CACHE_MAX:
        _SUMMARY_CACHE.clear()
    _SUMMARY_CACHE[key] = summary
    return summary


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


def _craft_or_404(conn: sqlite3.Connection, craft_id: int, league: Any) -> crafts.Craft:
    craft = crafts.get_craft(conn, craft_id)
    if craft is None or craft.league_id != int(league["id"]):
        raise HTTPException(status_code=404, detail="Craft not found")
    return craft


def _can_edit(craft: crafts.Craft, user: User) -> bool:
    return user.is_admin or craft.user_id == user.id


def _craft_url(league: Any, craft_id: int | None = None) -> str:
    base = f"/l/{league['slug']}/craft"
    return base if craft_id is None else f"/l/{league['slug']}/crafts/{craft_id}"


# --------------------------------------------------------------------------- list page


def _cards(
    conn: sqlite3.Connection,
    league: Any,
    data: CraftData,
    info: dict[str, Any],
    user: User,
    *,
    mine: bool,
) -> list[dict[str, Any]]:
    league_id = int(league["id"])
    stats = _craft_stats(conn, league_id)
    labels = _Labels(data)
    out = []
    for craft in crafts.list_crafts(
        conn, league_id, limit=CARD_LIMIT, user_id=user.id if mine else None
    ):
        n, spent, unknown = stats.get(craft.id, (0, 0.0, 0))

        def load_steps(craft_id: int = craft.id, has_steps: int = n) -> list[crafts.CraftStep]:
            return crafts.list_steps(conn, craft_id) if has_steps else []

        out.append(
            {
                "craft": craft,
                "targets": labels.chips(craft.base_name, craft.ilvl, _targets_of(craft)),
                "steps": n,
                "spent": spent,
                "spent_ex": spent * info["epd"] if info["epd"] else None,
                "unknown": unknown,
                "est": _craft_summary(craft, load_steps, data, info),
                "mine": craft.user_id == user.id,
            }
        )
    return out


def _suggestion_cards(
    conn: sqlite3.Connection, league: Any, data: CraftData, user: User
) -> list[dict[str, Any]]:
    if data.empty:
        return []
    labels = _Labels(data)
    out = []
    for s in craft_suggest.suggestions(
        conn, int(league["id"]), data, user_id=user.id, limit=SUGGESTION_LIMIT
    ):
        conv = s.conversion
        out.append(
            {
                "s": s,
                "targets": labels.chips(conv.base_name, conv.ilvl, list(conv.targets)),
                "unmatched": list(conv.unmatched),
            }
        )
    return out


@router.get("/l/{slug}/craft", response_class=HTMLResponse)
def craft_list(
    request: Request,
    tab: str = Query("mine", max_length=20),
    added: int = Query(0, ge=0, le=1),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    if tab == "paste":  # old bookmark: the paste form lives in the builder now
        return RedirectResponse(f"/l/{league['slug']}/craft/new?tab=paste", status_code=301)
    if tab not in ("mine", "group"):
        tab = "mine"
    data = _load()
    info = _price_info(conn, int(league["id"]), datetime.now(UTC))
    cards = _cards(conn, league, data, info, user, mine=tab == "mine")
    groups = [
        {"key": key, "title": title, "cards": [c for c in cards if c["craft"].status == key]}
        for key, title in GROUP_ORDER
    ]
    return render(
        request,
        "craft_list.html",
        {
            "tab": tab,
            "groups": groups,
            "total": len(cards),
            "truncated": len(cards) >= CARD_LIMIT,
            "card_limit": CARD_LIMIT,
            "suggestions": _suggestion_cards(conn, league, data, user) if tab == "mine" else [],
            "prices": info,
            "data": data,
            "data_empty": data.empty,
            "added": bool(added),
        },
        league=league,
    )


@router.post("/l/{slug}/craft/suggest")
def add_suggestion(
    form: FormValues = Depends(form_values),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Put a suggested build item on the caller's list (a planned craft, source 'build')."""
    item_id = _ascii_int(_first(form, "build_item_id"), 1, 10**9)
    if item_id is None:
        raise HTTPException(status_code=422, detail="Unknown build item")
    data = _load()
    league_id = int(league["id"])
    row = conn.execute(
        """SELECT bi.id, bi.build_id, bi.slot, bi.item_name, bi.base_type, bi.mods_json
             FROM build_items bi JOIN builds b ON b.id = bi.build_id
            WHERE bi.id = ? AND b.league_id = ? AND bi.kind = 'rare' AND bi.source = 'pob'""",
        (item_id, league_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Build item not found")
    on_list = conn.execute(
        "SELECT 1 FROM crafts WHERE build_item_id = ? AND league_id = ? AND user_id = ?",
        (item_id, league_id, user.id),
    ).fetchone()
    if on_list is None:
        conv = craft_suggest.pob_item_to_targets(
            {
                "item_name": row["item_name"],
                "base_type": row["base_type"],
                "mods_json": row["mods_json"],
            },
            data,
        )
        if conv.error is not None or not conv.targets:
            raise HTTPException(status_code=422, detail="Nothing on this item can be crafted")
        crafts.create_craft(
            conn,
            league_id=league_id,
            user_id=user.id,
            title=(str(row["item_name"]) or conv.base_name)[:MAX_TITLE_FIELD],
            base_name=conv.base_name,
            item_class=conv.item_class,
            ilvl=conv.ilvl,
            targets=[
                {"family_type": t.family_type, "side": t.side, "min_tier": t.min_tier}
                for t in conv.targets
            ],
            source="build",
            build_item_id=item_id,
            build_id=int(row["build_id"]),
            build_slot=row["slot"],
        )
    return RedirectResponse(f"/l/{league['slug']}/craft?added=1#suggested", status_code=303)


@router.get("/l/{slug}/crafts")
def crafts_redirect(
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
) -> Response:
    """The old craft table: the list lives at /craft now."""
    return RedirectResponse(_craft_url(league), status_code=301)


# --------------------------------------------------------------------------- builder


def _search_bases(data: CraftData, q: str, item_class: str) -> list[Base]:
    q = q.strip().lower()
    if data.empty or not (q or item_class):
        return []
    found = [
        b
        for b in data.base_index.values()
        if (not item_class or b.item_class == item_class) and (not q or q in b.name.lower())
    ]
    found.sort(key=lambda b: (-b.drop_level, b.name))
    return found[:BASE_RESULT_LIMIT]


def _pool_ctx(
    data: CraftData,
    league: Any,
    base: Base,
    ilvl: int,
    selected: dict[tuple[str, str], int | None],
    *,
    item_text: str = "",
) -> dict[str, Any]:
    return {
        "base": base,
        "ilvl": ilvl,
        "picker": _picker(data, base, ilvl, selected),
        "links": _base_links(league, base),
        "item_text": item_text,
        "fixed_ilvl": bool(item_text),
    }


def _query_selection(request: Request) -> dict[tuple[str, str], int | None]:
    form: FormValues = {}
    for key, value in request.query_params.multi_items():
        form.setdefault(key, []).append(value)
    return _selected_from_form(form)


def _builder(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    *,
    tab: str = "build",
    status_code: int = 200,
    error: str | None = None,
    q: str = "",
    item_class: str = "",
    base_name: str = "",
    ilvl: int = DEFAULT_ILVL,
    selected: dict[tuple[str, str], int | None] | None = None,
    title: str = "",
    paste_text: str = "",
    paste: dict[str, Any] | None = None,
) -> HTMLResponse:
    data = _load()
    selected = selected or {}
    base = None if data.empty or not base_name else data.base_by_name(base_name)
    if base is not None and item_class and base.item_class != item_class:
        base = None  # the class was changed without JS: the old base is stale
    pool = None
    if tab == "build" and base is not None:
        pool = _pool_ctx(data, league, base, ilvl, selected)
    if base is not None and not item_class and tab == "build":
        item_class = base.item_class
    return render(
        request,
        "craft_new.html",
        {
            "tab": tab,
            "data": data,
            "data_empty": data.empty,
            "classes": [] if data.empty else data.item_classes(),
            "q": q,
            "item_class": item_class,
            "ilvl": ilvl,
            "results": _search_bases(data, q, item_class),
            "pool": pool,
            "paste": paste,
            "paste_text": paste_text,
            "title": title,
            "error": error,
            "prices": _price_info(conn, int(league["id"]), datetime.now(UTC)),
            "searched": bool(q or item_class),
        },
        status_code=status_code,
        league=league,
    )


@router.get("/l/{slug}/craft/new", response_class=HTMLResponse)
def craft_new(
    request: Request,
    tab: str = Query("build", pattern="^(build|paste)$"),
    q: str = Query("", max_length=60),
    item_class: str = Query("", max_length=60),
    base: str = Query("", max_length=120),
    ilvl: int = Query(DEFAULT_ILVL, ge=1, le=100),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    return _builder(
        request,
        conn,
        league,
        tab=tab,
        q=q,
        item_class=item_class,
        base_name=base,
        ilvl=ilvl,
        selected=_query_selection(request),
    )


@router.get("/l/{slug}/craft/bases", response_class=HTMLResponse)
def craft_bases(
    request: Request,
    q: str = Query("", max_length=60),
    item_class: str = Query("", max_length=60),
    ilvl: int = Query(DEFAULT_ILVL, ge=1, le=100),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
) -> Response:
    """HTMX partial: base type-ahead results."""
    data = _load()
    return render(
        request,
        "_craft_bases.html",
        {
            "results": _search_bases(data, q, item_class),
            "searched": bool(q.strip() or item_class),
            "item_class": item_class,
            "ilvl": ilvl,
        },
        league=league,
    )


@router.get("/l/{slug}/craft/pool", response_class=HTMLResponse)
def craft_pool(
    request: Request,
    base: str = Query("", max_length=120),
    ilvl: int = Query(DEFAULT_ILVL, ge=1, le=100),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
) -> Response:
    """HTMX partial: the mod picker for a base; ticked mods in the query are kept."""
    data = _load()
    chosen = None if data.empty else data.base_by_name(base)
    pool = (
        None if chosen is None else _pool_ctx(data, league, chosen, ilvl, _query_selection(request))
    )
    return render(
        request, "_craft_pool.html", {"pool": pool, "data_empty": data.empty}, league=league
    )


@router.post("/l/{slug}/craft/paste", response_class=HTMLResponse)
def craft_paste(
    request: Request,
    form: FormValues = Depends(form_values),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """'Start from my item': read a Ctrl+Alt+C paste and show the builder prefilled from it."""
    data = _load()
    text = _normalise_text(_first(form, "text"))
    echo = text[: craft_item.MAX_ITEM_TEXT]

    def fail(message: str) -> Response:
        return _builder(
            request, conn, league, tab="paste", status_code=422, error=message, paste_text=echo
        )

    if data.empty:
        return _builder(request, conn, league, tab="paste", paste_text=echo)
    if len(text) > craft_item.MAX_ITEM_TEXT:
        return fail(
            f"Item text is too long ({len(text)} characters, limit {craft_item.MAX_ITEM_TEXT})."
        )
    res = _item_state(data, text)
    if isinstance(res, str):
        return fail(res)
    parsed, state = res
    # what the item already has is ticked (at its current tier) as the starting point
    selected: dict[tuple[str, str], int | None] = {
        (m.side, m.family_type): (m.tier if state.tiers_known else None)
        for m in state.mods
        if m.side in SIDES and m.family_type and m.kind in EXPLICIT_KINDS
    }
    paste = {
        "card": _card(parsed, state),
        "pool": _pool_ctx(data, league, state.base, state.ilvl, selected, item_text=text.strip()),
    }
    return _builder(request, conn, league, tab="paste", paste_text=echo, paste=paste)


@router.post("/l/{slug}/crafts")
def save_craft(
    request: Request,
    form: FormValues = Depends(form_values),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """Save the builder's item to the caller's list (planned); then open its path."""
    data = _load()
    selected = _selected_from_form(form)
    title = _first(form, "title").strip()
    item_text = _normalise_text(_first(form, "item_text")).strip()
    tab = "paste" if item_text else "build"

    def fail(message: str) -> Response:
        return _builder(
            request,
            conn,
            league,
            tab=tab,
            status_code=422,
            error=message,
            base_name=_first(form, "base"),
            ilvl=_ascii_int(_first(form, "ilvl"), 1, 100) or DEFAULT_ILVL,
            selected=selected,
            title=title,
            paste_text=item_text,
        )

    if data.empty:
        return fail("Craft data not built - run poe2gp craft-data refresh.")
    state: craft_item.ItemState | None = None
    if item_text:
        if len(item_text) > craft_item.MAX_ITEM_TEXT:
            return fail(f"Item text is too long (limit {craft_item.MAX_ITEM_TEXT} characters).")
        res = _item_state(data, item_text)
        if isinstance(res, str):
            return fail(res)
        state = res[1]
        base: Base | None = state.base
    else:
        base = data.base_by_name(_first(form, "base"))
    if base is None:
        return fail("Pick a base first.")
    try:
        ilvl = state.ilvl if state is not None else _parse_ilvl(_first(form, "ilvl"))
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
            title=(title or base.name)[:MAX_TITLE_FIELD],
            base_name=base.name,
            item_class=base.item_class,
            ilvl=ilvl,
            targets=[
                {"family_type": ft, "side": side, "min_tier": mt}
                for (side, ft), mt in selected.items()
            ],
        )
        if state is not None:  # the path starts from the pasted item; the craft stays planned
            crafts.add_step(
                conn,
                craft_id,
                user_id=user.id,
                is_admin=False,
                action="Starting item (pasted)",
                currencies=[],
                cost_div=0.0,
                item_text=item_text,
            )
            crafts.set_status(conn, craft_id, "planned", user_id=user.id, is_admin=False)
    except ValueError as exc:
        return fail(str(exc))
    return RedirectResponse(_craft_url(league, craft_id), status_code=303)


# --------------------------------------------------------------------------- path page


def _timeline(
    actions: list[Action],
    info: dict[str, Any],
    done: dict[int, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[Action]]:
    """Numbered rows for the real steps (+ the info notes). In route mode each row carries the
    running expected total; an unknown step turns the rest into 'at least'."""
    rows: list[dict[str, Any]] = []
    notes: list[Action] = []
    running = 0.0
    at_least = False
    epd = info["epd"]
    for index, action in enumerate(actions):
        if action.kind in INFO_KINDS:
            notes.append(action)
            continue
        if action.cost_est_div is None:
            at_least = True
        else:
            running += action.cost_est_div
        tries = action.tries_est
        rows.append(
            {
                "index": index,
                "number": len(rows) + 1,
                "action": action,
                "est_ex": (
                    action.cost_est_div * epd if epd and action.cost_est_div is not None else None
                ),
                "run_div": running,
                "run_ex": running * epd if epd else None,
                "run_at_least": at_least,
                "default_attempts": min(max(tries or 1, 1), MAX_TIMES),
                "done": done.get(index),
            }
        )
    return rows, notes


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
    history: list[dict[str, Any]] = []
    prev_state: craft_item.ItemState | None = None
    latest: tuple[craft_item.ParsedItem, craft_item.ItemState] | None = None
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
                prev_state = state
                latest = res
        history.append(row)
    spent, unknown = crafts.total_cost(steps)
    actions: list[Action] = []
    mode = "none"
    if base is not None and craft.status in OPEN_STATUSES:
        if latest is not None:
            mode = "next"
            actions = _result_actions(latest[1], targets, info, data)
        else:
            mode = "route"
            actions = craft_plan.route(
                base, craft.ilvl, targets, info["book"], data, exalted_per_divine=info["epd"]
            )
    done: dict[int, dict[str, Any]] = {}
    if mode == "route":
        for s in steps:
            if s.step_index is not None:
                d = done.setdefault(s.step_index, {"attempts": 0, "cost": 0.0, "unknown": False})
                d["attempts"] += s.attempts
                if s.cost_div is None:
                    d["unknown"] = True
                else:
                    d["cost"] += s.cost_div
    rows, notes = _timeline(actions, info, done)
    total, at_least = (
        craft_estimate.plan_total(_real_actions(actions)) if mode == "route" else (0.0, False)
    )
    book = info["book"]
    path_names = sorted(
        {c.name for r in rows for c in r["action"].currencies}
        | {r["action"].omen for r in rows if r["action"].omen}
    )
    other_path = [(n, prices.price_by_name(book, n)) for n in path_names]
    on_path = {n for n, p in other_path if p is not None}
    return {
        "craft": craft,
        "history": history,
        "spent": spent,
        "unknown": unknown,
        "spent_ex": spent * info["epd"] if info["epd"] else None,
        "mode": mode,
        "timeline": rows,
        "notes": notes,
        "plan_total": {
            "div": total,
            "at_least": at_least,
            "ex": total * info["epd"] if info["epd"] else None,
        }
        if mode == "route" and rows
        else None,
        "current": _card(latest[0], latest[1]) if latest is not None else None,
        "target_chips": _Labels(data).chips(craft.base_name, craft.ilvl, targets),
        "other_path": [(n, p) for n, p in other_path if p is not None],
        "other_all": [(n, book[n]) for n in sorted(book, key=str.lower) if n not in on_path],
        "can_edit": _can_edit(craft, user),
        "prices": info,
        "images": prices.price_images(conn, int(league["id"])),
        "target_card": target_card(
            craft, _Labels(data).chips(craft.base_name, craft.ilvl, targets)
        ),
        "methods_on": base is not None and craft.status in OPEN_STATUSES,
        "buy_on": base is not None
        and craft.status in OPEN_STATUSES
        and "trade_id" in league.keys()
        and bool(league["trade_id"]),
        "label_help": LABEL_HELP,
        "data_empty": data.empty,
        "data": data,
        "base_known": base is not None,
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


# --------------------------------------------------------------------------- methods + buy

_METHODS_CACHE: dict[tuple[Any, ...], craft_methods.MethodPlan] = {}
_METHODS_CACHE_MAX = 64
BUY_TTL_S = 600.0
_BUY_CACHE: dict[tuple[Any, ...], tuple[float, list[dict[str, Any]], str | None]] = {}
_BUY_CACHE_MAX = 64
BUY_LIMIT = 5  # listings per query
MAX_BUY_ROWS = 3  # listings per query that join the method ranking


def _market() -> Any | None:
    """The buy-finished module (a function so tests can swap it; None disables the panel)."""
    return craft_market


def _method_state(
    data: CraftData, steps: list[crafts.CraftStep]
) -> tuple[craft_plan.PlanState | None, int | None]:
    """The newest readable pasted item as a plan state, and the id of the step it came from
    (cache key)."""
    if data.empty:
        return None, None
    for step in reversed(steps):
        if step.item_text:
            res = _item_state(data, step.item_text)
            if not isinstance(res, str):
                return craft_plan.from_item_state(res[1]), step.id
    return None, None


def _plan_for(
    craft: crafts.Craft,
    data: CraftData,
    base: Base,
    steps: list[crafts.CraftStep],
    info: dict[str, Any],
) -> tuple[craft_methods.MethodPlan, int | None]:
    """plan_methods for a craft, cached per (craft, targets, pasted item, prices, data)."""
    state, step_id = _method_state(data, steps)
    targets = _targets_of(craft)
    key = (
        craft.id,
        craft.updated_at,
        step_id,
        tuple((t.family_type, t.side, t.min_tier) for t in targets),
        info["fetched_at"],
        data.version,
    )
    plan = _METHODS_CACHE.get(key)
    if plan is None:
        plan = craft_methods.plan_methods(
            base,
            craft.ilvl,
            targets,
            info["book"],
            data,
            state=state,
            exalted_per_divine=info["epd"],
        )
        if len(_METHODS_CACHE) >= _METHODS_CACHE_MAX:
            _METHODS_CACHE.clear()
        _METHODS_CACHE[key] = plan
    return plan, step_id


def _buy_key(craft: crafts.Craft) -> tuple[Any, ...]:
    """Cache key of a buy lookup: the search depends on the craft's base, item level and
    targets only, never on a pasted item (``updated_at`` covers any edit of those)."""
    targets = tuple((t.family_type, t.side, t.min_tier) for t in _targets_of(craft))
    return (craft.id, craft.updated_at, craft.base_name, craft.ilvl, targets)


_BUY_LOCKS: dict[tuple[Any, ...], threading.Lock] = {}
_BUY_LOCKS_GUARD = threading.Lock()


def _buy_lock(key: tuple[Any, ...]) -> threading.Lock:
    """One lock per buy key: concurrent page loads of one craft share a single trade lookup
    (the second waits, then reads the cache) instead of spending the rate limit twice."""
    with _BUY_LOCKS_GUARD:
        if len(_BUY_LOCKS) >= _BUY_CACHE_MAX * 2:
            for old in [k for k, lock in _BUY_LOCKS.items() if not lock.locked()]:
                del _BUY_LOCKS[old]
        return _BUY_LOCKS.setdefault(key, threading.Lock())


def _cached_buy(key: tuple[Any, ...]) -> tuple[list[dict[str, Any]], str | None] | None:
    hit = _BUY_CACHE.get(key)
    if hit is None or time.monotonic() - hit[0] > BUY_TTL_S:
        return None
    return hit[1], hit[2]


def _buy_options(sections: list[dict[str, Any]]) -> list[craft_methods.BuyOption]:
    """Listings as method options. Only a section that covers every wanted mod is complete;
    "2 of 3 mods" bases and searches with unmapped targets are shown but never ranked."""
    out = []
    for sec in sections:
        complete = bool(sec.get("complete"))
        for item in sec["listings"][:MAX_BUY_ROWS]:
            out.append(
                craft_methods.BuyOption(
                    name=f"{sec['label']}: {item['name']}",
                    price_div=item["price_div"],
                    url=item["url"],
                    note=item["price_text"],
                    complete=complete,
                )
            )
    return out


def _methods_context(
    conn: sqlite3.Connection, league: Any, user: User, craft: crafts.Craft, chosen: str
) -> dict[str, Any]:
    data = _load()
    info = _price_info(conn, int(league["id"]), datetime.now(UTC))
    base = None if data.empty else data.base_by_name(craft.base_name)
    ctx: dict[str, Any] = {
        "craft": craft,
        "prices": info,
        "data": data,
        "plan": None,
        "selected": None,
        "label_help": LABEL_HELP,
        "images": prices.price_images(conn, int(league["id"])),
        "can_edit": _can_edit(craft, user),
    }
    if base is None:
        return ctx
    steps = crafts.list_steps(conn, craft.id)
    plan, step_id = _plan_for(craft, data, base, steps, info)
    buy = _cached_buy(_buy_key(craft))
    if buy is not None and buy[0]:
        plan = craft_methods.merge_buy_options(plan, _buy_options(buy[0]), info["epd"])
    selected = next((m for m in plan.methods if m.key == chosen), None)
    if selected is None:
        selected = next((m for m in plan.methods if m.recommended), None)
    ctx["plan"] = plan
    ctx["selected"] = selected
    ctx["epd"] = info["epd"]
    return ctx


@router.get("/l/{slug}/crafts/{craft_id}/methods", response_class=HTMLResponse)
def craft_methods_partial(
    request: Request,
    craft_id: int,
    m: str = Query("", max_length=120),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    """The method comparison (loaded by htmx so the slow simulation never blocks the page)."""
    craft = _craft_or_404(conn, craft_id, league)
    return render(
        request,
        "_craft_methods.html",
        _methods_context(conn, league, user, craft, m),
        league=league,
    )


def _https_only(url: object) -> str:
    """A listing link is only rendered when it is an https URL."""
    text = str(url or "")
    return text if text.startswith("https://") else ""


NOTE_NO_FILTER = (
    "None of the wanted modifiers has a trade filter, so the finished-item search was skipped."
)


def _section(label: str, found: Any, *, complete: bool, unmapped: list[str]) -> dict[str, Any]:
    return {
        "label": label,
        "note": str(getattr(found, "note", "") or ""),
        "unmapped": unmapped,
        "complete": complete,
        "listings": [
            {
                "name": str(x.name),
                "price_div": x.price_div,
                "price_text": str(x.price_text or ""),
                "mods": [str(mod) for mod in (x.mods or [])],
                "item_text": str(getattr(x, "item_text", "") or ""),
                "url": _https_only(x.url),
            }
            for x in found
        ],
    }


def _run_buy(
    market: Any, base: Base, craft: crafts.Craft, data: CraftData, league: Any, book: dict
) -> list[dict[str, Any]]:
    """Trade lookups through craft_market (instant buyout only: the client forces
    ``securable``). One section for the finished item, one per partial ("2 of 3 mods").

    The finished search is skipped when no target maps to a trade filter (it would list
    anything). Its listings are ``complete`` only when every target is in the search; a
    partial base is never a finished item."""
    import httpx

    from poe2gp.trade_api import TradeClient

    targets = _targets_of(craft)
    league_name = str(league["trade_id"])
    plan = market.buy_plan(base, craft.ilvl, targets, data)
    unmapped = [str(t) for t in plan.unmapped]
    sections: list[dict[str, Any]] = []
    with httpx.Client(timeout=20.0) as http:
        client = TradeClient(http, max_wait_s=20.0)
        if plan.finished is None:
            section = _section("Finished item", [], complete=False, unmapped=unmapped)
            section["note"] = NOTE_NO_FILTER
            sections.append(section)
        else:
            found = market.cheapest_listings(client, league_name, plan.finished, BUY_LIMIT, book)
            sections.append(
                _section("Finished item", found, complete=plan.finished_complete, unmapped=unmapped)
            )
        for label, query in plan.partials:
            found = market.cheapest_listings(client, league_name, query, BUY_LIMIT, book)
            sections.append(_section(str(label), found, complete=False, unmapped=unmapped))
    return sections


@router.get("/l/{slug}/crafts/{craft_id}/buy", response_class=HTMLResponse)
def craft_buy_partial(
    request: Request,
    craft_id: int,
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    """Cheapest real listings for the finished item and for 2-of-3-mod bases (instant
    buyout only). Loaded by htmx; cached per craft for ``BUY_TTL_S``."""
    craft = _craft_or_404(conn, craft_id, league)
    data = _load()
    base = None if data.empty else data.base_by_name(craft.base_name)
    market = _market()
    ctx: dict[str, Any] = {
        "craft": craft,
        "sections": [],
        "error": None,
        "unavailable": False,
        "prices": _price_info(conn, int(league["id"]), datetime.now(UTC)),
        "can_edit": _can_edit(craft, user),
    }
    trade_ready = "trade_id" in league.keys() and bool(league["trade_id"])
    if base is None or market is None or not trade_ready:
        ctx["unavailable"] = True
        return render(request, "_craft_buy.html", ctx, league=league)
    key = _buy_key(craft)
    cached = _cached_buy(key)
    fresh = False
    if cached is None:
        with _buy_lock(key):  # single flight: a concurrent load waits and reads the cache
            cached = _cached_buy(key)
            if cached is None:
                fresh = True
                cached = _fetch_buy(market, base, craft, data, league, ctx["prices"]["book"], key)
    ctx["sections"], ctx["error"] = cached
    ctx["epd"] = ctx["prices"]["epd"]
    response = render(request, "_craft_buy.html", ctx, league=league)
    if fresh and cached[1] is None:
        response.headers["HX-Trigger"] = "buy-loaded"  # the method table re-merges the listings
    return response


def _fetch_buy(
    market: Any,
    base: Base,
    craft: crafts.Craft,
    data: CraftData,
    league: Any,
    book: dict,
    key: tuple[Any, ...],
) -> tuple[list[dict[str, Any]], str | None]:
    """Run the lookup and cache a success; a failure is shown but never cached."""
    error: str | None = None
    sections: list[dict[str, Any]] = []
    try:
        sections = _run_buy(market, base, craft, data, league, book)
    except Exception as exc:  # trade API down / rate limited: the page must still load
        logger.warning("craft %s buy lookup failed: %s", craft.id, exc, exc_info=True)
        error = "The trade site could not be reached right now."
    if error is None:
        if len(_BUY_CACHE) >= _BUY_CACHE_MAX:
            _BUY_CACHE.clear()
        _BUY_CACHE[key] = (time.monotonic(), sections, None)
    return sections, error


def _read_item_text(data: CraftData, form: FormValues) -> str | None:
    item_text = _normalise_text(_first(form, "item_text")).strip() or None
    if item_text is not None:
        if len(item_text) > craft_item.MAX_ITEM_TEXT:
            raise ValueError(f"Item text is too long (limit {craft_item.MAX_ITEM_TEXT} characters)")
        res = _item_state(data, item_text)
        if isinstance(res, str):
            raise ValueError(f"Item after the step: {res}")
    return item_text


def _step_error(
    request: Request,
    conn: sqlite3.Connection,
    league: Any,
    user: User,
    craft: crafts.Craft,
    form: FormValues,
    message: str,
) -> Response:
    echo = {k: _first(form, k) for k in ("currency", "qty", "attempts", "label", "item_text")}
    return render(
        request,
        "craft_detail.html",
        _detail_context(conn, league, user, craft, error=message, form=echo),
        status_code=422,
        league=league,
    )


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
    """'Done' on a path step: currencies and cost come from the plan and the live prices."""
    craft = _craft_or_404(conn, craft_id, league)
    if not _can_edit(craft, user):
        raise HTTPException(status_code=403, detail="Only the owner or an admin can log steps")
    data = _load()
    try:
        context = _detail_context(conn, league, user, craft)
        index = _ascii_int(_first(form, "step_index"), 0, 1000)
        row = next((r for r in context["timeline"] if r["index"] == index), None)
        if row is None or row["action"].title != _first(form, "title"):
            raise ValueError("That step is no longer current; reload the page and pick again.")
        attempts = _ascii_int(_first(form, "attempts", "1"), 1, MAX_TIMES)
        if attempts is None:
            raise ValueError(f"Attempts must be a whole number between 1 and {MAX_TIMES}")
        item_text = _read_item_text(data, form)
        action: Action = row["action"]
        used: list[tuple[str, float]] = [(c.name, c.qty) for c in action.currencies]
        if action.omen:
            used.append((action.omen, 1))
        book = context["prices"]["book"]
        live = {n: p for n, _ in used if (p := prices.price_by_name(book, n)) is not None}
        crafts.log_path_step(
            conn,
            craft.id,
            user.id,
            action_title=action.title,
            currencies=used,
            attempts=attempts,
            step_index=int(row["index"]) if context["mode"] == "route" else None,
            item_text=item_text,
            prices=live,
            is_admin=user.is_admin,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Not allowed") from exc
    except ValueError as exc:
        return _step_error(request, conn, league, user, craft, form, str(exc))
    return RedirectResponse(_craft_url(league, craft.id), status_code=303)


@router.post("/l/{slug}/crafts/{craft_id}/steps/other")
def log_other_step(
    request: Request,
    craft_id: int,
    form: FormValues = Depends(form_values),
    user: User = Depends(require_user),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    _csrf: None = Depends(csrf_protect),
) -> Response:
    """A step that is not on the path: one priced currency x qty x attempts (no typed prices)."""
    craft = _craft_or_404(conn, craft_id, league)
    if not _can_edit(craft, user):
        raise HTTPException(status_code=403, detail="Only the owner or an admin can log steps")
    data = _load()
    book = prices.price_book(conn, int(league["id"]))
    try:
        name = _first(form, "currency").strip()
        price = prices.price_by_name(book, name) if name else None
        if price is None:
            raise ValueError("Pick a currency from the list (it needs a live price).")
        canonical = next((k for k in book if k.lower() == name.lower()), name)
        qty = _ascii_int(_first(form, "qty", "1"), 1, crafts.MAX_QTY)
        attempts = _ascii_int(_first(form, "attempts", "1"), 1, MAX_TIMES)
        if qty is None or attempts is None:
            raise ValueError("Quantity and attempts must be whole numbers.")
        label = _first(form, "label").strip()[: crafts.MAX_ACTION] or f"Other: {canonical}"
        item_text = _read_item_text(data, form)
        crafts.add_step(
            conn,
            craft.id,
            user_id=user.id,
            is_admin=user.is_admin,
            action=label,
            currencies=[(canonical, qty)],
            cost_div=qty * price * attempts,
            item_text=item_text,
            attempts=attempts,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Not allowed") from exc
    except ValueError as exc:
        return _step_error(request, conn, league, user, craft, form, str(exc))
    return RedirectResponse(_craft_url(league, craft.id), status_code=303)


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
    return RedirectResponse(_craft_url(league, craft.id), status_code=303)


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
    return RedirectResponse(_craft_url(league, craft.id), status_code=303)
