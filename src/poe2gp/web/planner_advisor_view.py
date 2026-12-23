"""View models of the upgrade advisor panel and the step audit badges (no routes, no engine).

Everything here reads stored data (``planner_finder`` read functions). State is always shown as
text and a symbol as well as colour (arrows, words for screen readers).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime
from typing import Any

from poe2gp import planner, planner_finder
from poe2gp import planner_value as pvalue

logger = logging.getLogger(__name__)

TABS = (("best", "Best value"), ("biggest", "Biggest upgrades"), ("gaps", "Fix gaps"))

LEVER_LABELS = {
    "rolls": "Roll",
    "quality": "Quality",
    "catalyst": "Catalyst",
    "runes": "Rune",
    "tree": "Tree",
    "replace": "Replace",
}
COST_KIND_LABELS = {
    "trade": "instant buyout",
    "estimate": "estimate",
    "ninja": "poe.ninja price",
    "assumed": "assumed",
    "respec": "respec",
    "free": "free",
    "unknown": "price unknown",
}
PHASE_LABELS = {
    "rolls": "roll headroom",
    "quality": "quality",
    "catalyst": "catalysts",
    "runes": "runes",
    "tree": "passive tree",
    "replace": "market",
    "market": "market",
    "patch": "patch check",
    "store": "saving results",
}
STATUS_TEXT = {
    "queued": "Waiting to start",
    "running": "Checking",
    "interrupted": "The last check was interrupted",
    "failed": "The last check failed",
}
FINISHED_STALE = "The last check is out of date: the build or the carry changed since."
NO_RUN = "No upgrade check has run for this build yet."
NO_CURRENT = "Import the character first; the advisor needs a current build."
LINK_CARRY_HINT = "Support build? Link your carry to score damage."


def money(value: float | None) -> str:
    if value is None:
        return "?"
    if value < 10:
        return f"{value:.2f}".rstrip("0").rstrip(".") or "0"
    return f"{value:.0f}"


def pct(value: float | None) -> str:
    """Signed percentage of a relative change (0.123 -> '+12.3%')."""
    if value is None:
        return ""
    shown = value * 100
    if abs(shown) < 0.05:
        return "0%"
    digits = 0 if abs(shown) >= 100 else 1
    return f"{shown:+.{digits}f}%".replace("-", "−")


def _direction(value: float | None) -> tuple[str, str, str]:
    """(css class, arrow, word) of a change; the word is for screen readers."""
    if value is None or abs(value) < 0.0005:
        return "flat", "", "no change"
    if value > 0:
        return "up", "▲", "better"
    return "down", "▼", "worse"


def ago(iso: str | None, now: datetime | None = None) -> str:
    if not iso:
        return ""
    try:
        when = datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return ""
    seconds = max(0, int(((now or datetime.now(UTC)) - when).total_seconds()))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return when.strftime("%Y-%m-%d")


# --------------------------------------------------------------------------- one option row


def chips(delta: dict[str, Any], *, carry: bool) -> list[dict[str, str]]:
    """Breakdown chips of one option: EHP, weakest hit, damage, target progress."""
    out: list[dict[str, str]] = []
    parts = (
        ("EHP", delta.get("ehp")),
        ("Weakest hit", delta.get("hit")),
        ("Carry damage" if carry else "Damage", delta.get("dps")),
    )
    for label, value in parts:
        if value is None or abs(float(value)) < 0.0005:
            continue
        cls, arrow, word = _direction(float(value))
        out.append(
            {"label": label, "text": pct(float(value)), "cls": cls, "arrow": arrow, "word": word}
        )
    for entry in delta.get("targets") or []:
        try:
            label, progress = str(entry[0]), float(entry[1])
        except (IndexError, TypeError, ValueError):
            continue
        if abs(progress) < 0.0005:
            continue
        cls, arrow, word = _direction(progress)
        out.append(
            {
                "label": f"Target {label}",
                "text": f"{progress * 100:+.0f}%".replace("-", "−"),
                "cls": cls,
                "arrow": arrow,
                "word": "closer" if progress > 0 else "further away",
            }
        )
    return out


def cost_view(sug: planner_finder.Suggestion) -> dict[str, Any]:
    """Price text, the kind label and the value per divine."""
    kind = COST_KIND_LABELS.get(sug.cost_kind, sug.cost_kind)
    if sug.cost_div is None:
        text = "price unknown"
    elif sug.cost_kind in ("free", "respec") or sug.cost_div == 0:
        text = "free" if sug.cost_kind != "respec" else "free (respec)"
    else:
        text = f"{money(sug.cost_div)} div"
    per_div = pvalue.value_per_div_known(sug) if sug.cost_div not in (None, 0) else None
    if per_div is not None and per_div <= 0:
        per_div = None
    return {
        "text": text,
        "kind": kind if sug.cost_kind not in ("free", "unknown") else "",
        "note": sug.cost_note,
        "free": sug.cost_div == 0,
        "per_div": None if per_div is None else pvalue.format_per_div(per_div),
        "net": None if sug.net_cost_div is None else money(sug.net_cost_div),
    }


def step_kind(sug: planner_finder.Suggestion) -> str:
    if sug.lever == "tree":
        return "tree"
    if sug.slot.startswith("Jewel"):
        return "jewel"
    return "gear"


def swap_of(sug: planner_finder.Suggestion) -> dict[str, Any] | None:
    """The item swap of an option (None for tree changes)."""
    swaps = sug.variant.get("swaps") or []
    if swaps and isinstance(swaps[0], dict) and swaps[0].get("item_text"):
        return swaps[0]
    return None


def tree_text(sug: planner_finder.Suggestion) -> str:
    meta = sug.variant.get("meta") or {}
    parts = []
    if meta.get("dealloc"):
        parts.append("remove " + ", ".join(str(n) for n in meta["dealloc"]))
    if meta.get("alloc"):
        parts.append("allocate " + ", ".join(str(n) for n in meta["alloc"]))
    text = "; ".join(parts)
    return text[:1].upper() + text[1:]


def _alternatives(
    conn: sqlite3.Connection | None, sug: planner_finder.Suggestion
) -> list[dict[str, Any]]:
    """The cheaper options a patch warning points at (read from the stored run)."""
    ids = sug.alternative_ids
    partly = set(sug.alternative_partly_ids)
    out: list[dict[str, Any]] = []
    if conn is None:
        return out
    for alt_id in ids[:3]:
        try:
            alt = planner_finder.get_suggestion(conn, sug.plan_id, alt_id)
        except LookupError:
            continue
        price = (
            "price unknown"
            if alt.cost_div is None
            else ("free" if alt.cost_div == 0 else f"{money(alt.cost_div)} div")
        )
        out.append({"title": alt.title, "price": price, "partly": alt_id in partly})
    return out


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


def _value_text(value: Any) -> str:
    """A ranking value (fractional gain) as a signed percentage, or "?"."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return "?" if value in (None, "") else str(value)
    return pct(float(value)) or "0%"


def needs_view(variant: dict[str, Any]) -> list[dict[str, Any]]:
    """The conditions a variant needs (``needs`` of the stored variant, may be absent)."""
    out: list[dict[str, Any]] = []
    for entry in variant.get("needs") or []:
        if not isinstance(entry, dict) or not entry.get("text"):
            continue
        text = str(entry["text"])
        source = str(entry.get("source") or "")
        confirmed = bool(entry.get("confirmed"))
        out.append(
            {
                "var": str(entry.get("config_var") or ""),
                "text": text,
                "source": source,
                "line": f"needs: {text}" + (f" ({source})" if source else ""),
                "on": _value_text(entry.get("value_on")),
                "off": _value_text(entry.get("value_off")),
                "confirmed": confirmed,
                "origin": str(entry.get("origin") or ""),
            }
        )
    return out


def loses_view(variant: dict[str, Any]) -> list[str]:
    """What the change takes away (``loses`` of the stored variant, may be absent)."""
    return [str(x) for x in variant.get("loses") or [] if str(x).strip()]


def idea_slots(conn: sqlite3.Connection, plan_id: int, limit: int = 8) -> dict[str, list[dict]]:
    """Slot -> the top suggestions that change it (marks the tiles of the paper doll)."""
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        rows = planner_finder.list_suggestions(conn, plan_id, "best")[:limit]
    except Exception:
        logger.exception("planner advisor: could not read the top options of plan %s", plan_id)
        return out
    for sug in rows:
        if sug.lever == "tree" or not sug.slot:
            continue
        out.setdefault(sug.slot, []).append({"id": sug.id, "title": sug.title})
    return out


def _confirmed(plan: planner.Plan) -> list[str]:
    raw = getattr(plan, "confirmed_conditions", None) or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = []
    return [str(v) for v in raw] if isinstance(raw, list | tuple) else []


def _forced_off(base: dict[str, Any]) -> list[dict[str, str]]:
    """The default-on conditions the base was evaluated without (``forced_off`` of the run)."""
    out: list[dict[str, str]] = []
    for entry in base.get("forced_off") or []:
        if isinstance(entry, dict):
            var = str(entry.get("config_var") or entry.get("var") or "")
            text = str(entry.get("text") or entry.get("label") or var)
        else:
            var = text = str(entry)
        if var:
            out.append({"var": var, "text": text})
    return out


def conditions_context(
    plan: planner.Plan, base: dict[str, Any], rows: list[dict[str, Any]]
) -> dict[str, Any]:
    """Data of the owner's "conditions I keep up" form: every condition the shown options
    need or the base was checked without, with the plan's confirmed ones ticked."""
    confirmed = _confirmed(plan)
    options: dict[str, dict[str, Any]] = {}
    for item in _forced_off(base):
        options[item["var"]] = {"var": item["var"], "text": item["text"], "source": ""}
    for row in rows:
        for need in row["needs"]:
            if need["var"]:
                options[need["var"]] = {
                    "var": need["var"],
                    "text": need["text"],
                    "source": need["source"],
                    "pob": need["origin"] == "pob",  # ticked in the user's PoB: not ours to toggle
                }
    for var in confirmed:
        options.setdefault(var, {"var": var, "text": var, "source": ""})
    for opt in options.values():
        opt["on"] = opt["var"] in confirmed
        opt.setdefault("pob", False)
    return {"options": list(options.values()), "forced": _forced_off(base), "confirmed": confirmed}


def row_view(
    sug: planner_finder.Suggestion, *, carry: bool, conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    patch = sug.patch or {}
    return {
        "sug": sug,
        "lever": LEVER_LABELS.get(sug.lever, sug.lever),
        "chips": chips(sug.delta, carry=carry),
        "cost": cost_view(sug),
        "temporary": _sentence(str(patch.get("text") or ""))
        if sug.temporary_step_id is not None
        else "",
        "alternatives": _alternatives(conn, sug) if sug.patch_warning else [],
        "fulfils": str(patch.get("text") or "") if patch.get("fulfils_step_id") else "",
        "warning": sug.patch_warning,
        "fixes": [str(g.get("label", g.get("key", ""))) for g in sug.gaps],
        "can_keep": swap_of(sug) is not None,
        "tree": tree_text(sug) if sug.lever == "tree" else "",
        "needs": needs_view(sug.variant),
        "loses": loses_view(sug.variant),
    }


# --------------------------------------------------------------------------- the panel


def run_view(
    run: planner_finder.FinderRun | None,
    fresh: bool,
    has_current: bool,
    position: int | None = None,
) -> dict[str, Any]:
    """The status line of the panel."""
    if not has_current:
        return {"state": "none", "text": NO_CURRENT, "active": False}
    if run is None:
        return {"state": "none", "text": NO_RUN, "active": False}
    if run.waiting:
        text = "Waiting for a free slot"
        if position is not None:
            text += f" (position {position})"
        if run.rerun:
            text += " · will check again after this run"
        return {"state": "queued", "text": text, "active": True}
    if run.status == "queued":  # taken by a worker, not started yet
        return {"state": "running", "text": "Starting\u2026", "active": True}
    if run.active:
        phase = PHASE_LABELS.get(run.phase, run.phase)
        text = f"{STATUS_TEXT.get(run.status, 'Checking')}: {run.evals}/{run.max_evals} evaluations"
        if phase:
            text += f" · {phase}"
        if run.market_total:
            text += f" · market {run.market_done}/{run.market_total} slots"
        if run.rerun:
            text += " · will check again after this run"
        return {
            "state": "running",
            "text": text,
            "active": True,
            "evals": run.evals,
            "max": run.max_evals,
        }
    if run.status == "done":
        when = ago(run.finished_at or run.created_at)
        if not fresh:
            return {"state": "stale", "text": FINISHED_STALE, "active": False}
        text = f"Checked {when}" if when else "Checked"
        if run.partial:
            text += f" · {run.budget_note}"
        return {"state": "partial" if run.partial else "done", "text": text, "active": False}
    text = STATUS_TEXT.get(run.status, "The last check did not finish")
    if run.error:
        text += f": {run.error}"
    return {"state": run.status, "text": text, "active": False}


def advisor_context(
    conn: sqlite3.Connection, plan: planner.Plan, tab: str = "best"
) -> dict[str, Any]:
    """Everything ``_planner_advisor.html`` shows; never raises (the page must still render)."""
    tab = tab if tab in dict(TABS) else "best"
    has_current = plan.current_snapshot_id is not None
    ctx: dict[str, Any] = {
        "tab": tab,
        "tabs": TABS,
        "run": run_view(None, False, has_current),
        "carry_line": "",
        "rows": [],
        "gaps": [],
        "counts": {},
        "budget": plan.budget_div,
        "budget_text": "" if plan.budget_div is None else money(plan.budget_div),
        "has_carry": plan.has_carry,
        "carry_label": plan.carry_label or "",
        "carry_when": (plan.carry_imported_at or "")[:10],
        "link_hint": LINK_CARRY_HINT,
        "has_current": has_current,
        "active": False,
        "conditions": {"options": [], "forced": [], "confirmed": []},
    }
    if not has_current:
        return ctx
    try:
        latest = planner_finder.latest_run(conn, plan.id)
        fresh = planner_finder.current_run(conn, plan.id)
        position = None
        if latest is not None and latest.waiting:
            position = planner_finder.queue_position(conn, latest.id)
        ctx["run"] = run_view(
            latest,
            fresh is not None and latest is not None and fresh.id == latest.id,
            True,
            position,
        )
        if latest is not None and latest.active:
            ctx["active"] = True
        shown = fresh
        if shown is None:
            return ctx
        base = shown.base or {}
        carry = bool(plan.has_carry and base.get("has_damage"))
        gain = base.get("buff_gain")
        if plan.has_carry:
            label = plan.carry_label or "Carry"
            if isinstance(gain, int | float) and base.get("dps_without_buffs"):
                ctx["carry_line"] = f"Carry: {label} · your buffs add {pct(float(gain))} damage"
            elif base.get("has_damage"):
                ctx["carry_line"] = f"Carry: {label}"
            else:
                ctx["carry_line"] = f"Carry: {label} · it shows no damage in PoB"
        best = planner_finder.list_suggestions(conn, plan.id, "best")
        biggest = planner_finder.list_suggestions(conn, plan.id, "biggest")
        groups = planner_finder.gap_view(conn, plan.id)
        ctx["counts"] = {"best": len(best), "biggest": len(biggest), "gaps": len(groups)}
        if tab == "best":
            ctx["rows"] = [row_view(s, carry=carry, conn=conn) for s in best]
        elif tab == "biggest":
            ctx["rows"] = [row_view(s, carry=carry, conn=conn) for s in biggest]
        else:
            ctx["gaps"] = [
                {
                    "key": g.key,
                    "label": g.label,
                    "rows": [row_view(s, carry=carry, conn=conn) for s in g.options],
                }
                for g in groups
            ]
        ctx["base"] = {
            "dps": base.get("dps"),
            "has_damage": bool(base.get("has_damage")),
        }
        shown_rows = ctx["rows"] or [r for g in ctx["gaps"] for r in g["rows"]]
        ctx["conditions"] = conditions_context(plan, base, shown_rows)
    except Exception:
        logger.exception("planner advisor: could not read the stored results of plan %s", plan.id)
        ctx["rows"] = []
        ctx["gaps"] = []
    return ctx


def step_audits(conn: sqlite3.Connection, plan_id: int) -> dict[int, dict[str, Any]]:
    """Audit badge data per step id (value per div, patch, cheaper alternative)."""
    try:
        audits = planner_finder.audit(conn, plan_id)
    except Exception:
        logger.exception("planner advisor: step audit of plan %s failed", plan_id)
        return {}
    out: dict[int, dict[str, Any]] = {}
    best_ids: set[int] = set()
    biggest_ids: set[int] = set()
    if any(a.alternative_ids for a in audits):
        try:
            best_ids = {s.id for s in planner_finder.list_suggestions(conn, plan_id, "best")}
            biggest_ids = {s.id for s in planner_finder.list_suggestions(conn, plan_id, "biggest")}
        except Exception:
            logger.exception("planner advisor: could not list options for the step links")
    for a in audits:
        until = a.temporary_until or {}
        out[a.step_id] = {
            "value_per_div": (
                None if a.value_per_div is None else pvalue.format_per_div(a.value_per_div)
            ),
            "cheaper": a.cheaper_alternative,
            "alternative_id": a.alternative_ids[0] if a.alternative_ids else None,
            "alternative_partly": bool(
                a.alternative_ids and a.alternative_ids[0] in a.alternative_partly
            ),
            "alternative_tab": "best"
            if a.alternative_ids and a.alternative_ids[0] in best_ids
            else "biggest"
            if a.alternative_ids and a.alternative_ids[0] in biggest_ids
            else "gaps",
            "patch_until": until.get("step_position"),
            "patch_title": until.get("step_title", ""),
            "warning": a.patch_warning,
        }
    return out
