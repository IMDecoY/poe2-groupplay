"""Admin edit/unlock pages for builds, methods and mechanics facts (T6.4)."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any, NamedTuple

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from poe2gp import kb
from poe2gp.auth import User, csrf_protect, require_admin
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

router = APIRouter()

ROLES = ("carry", "aurabot", "culler", "curse", "banner", "support", "flex", "solo")
STATUSES = ("active", "outdated", "carried-over", "rejected")
FACT_STATUSES = ("verified", "unverified", "contradicted")
#: participation select: "" = unset (NULL, treated as party), then the two real values.
PARTICIPATIONS = ("", "party", "service")
KINDS = ("builds", "methods", "mechanics")


class Field(NamedTuple):
    name: str
    label: str
    ftype: str  # "text" | "textarea" | "int" | "select"
    choices: tuple[str, ...] = ()
    required: bool = False


FIELD_SPECS: dict[str, tuple[Field, ...]] = {
    "builds": (
        Field("name", "Name", "text", required=True),
        Field("role", "Role", "select", ROLES, required=True),
        Field("class_name", "Class", "text"),
        Field("ascendancy", "Ascendancy", "text"),
        Field("summary", "Summary", "textarea"),
        Field("playstyle", "Playstyle", "textarea"),
        Field("pob_url", "PoB URL", "text"),
        Field("status", "Status", "select", STATUSES, required=True),
    ),
    "methods": (
        Field("name", "Name", "text", required=True),
        Field("summary", "Summary", "textarea"),
        Field("atlas_setup", "Atlas setup", "textarea"),
        Field("profit_claim", "Profit claim", "textarea"),
        Field("party_size_min", "Party size min", "int"),
        Field("party_size_max", "Party size max", "int"),
        Field("status", "Status", "select", STATUSES, required=True),
        Field("participation", "Participation", "select", PARTICIPATIONS),
    ),
    "mechanics": (
        Field("topic", "Topic", "text", required=True),
        Field("statement", "Statement", "textarea", required=True),
        Field("status", "Status", "select", FACT_STATUSES, required=True),
    ),
}


def _check_kind(kind: str) -> str:
    if kind not in KINDS:
        raise HTTPException(status_code=404, detail="Unknown kind")
    return kind


def _load_entity(
    conn: sqlite3.Connection, kind: str, league_id: int, entity_id: int
) -> dict[str, Any]:
    if kind == "builds":
        data = kb.get_build(conn, entity_id)
    elif kind == "methods":
        data = kb.get_method(conn, entity_id)
    else:
        data = next((f for f in kb.list_facts(conn, league_id) if f["id"] == entity_id), None)
    if data is None or data["league_id"] != league_id:
        raise HTTPException(status_code=404, detail="Not found in this league")
    return data


def _entity_url(kind: str, slug: str, entity_id: int) -> str:
    if kind == "mechanics":
        return f"/l/{slug}/mechanics"
    return f"/l/{slug}/{kind}/{entity_id}"


def _form_fields(specs: tuple[Field, ...], values: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for spec in specs:
        value = values.get(spec.name)
        out.append(
            {
                "name": spec.name,
                "label": spec.label,
                "type": spec.ftype,
                "choices": list(spec.choices),
                "value": "" if value is None else str(value),
            }
        )
    return out


def _collect(specs: tuple[Field, ...], form: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    updates: dict[str, Any] = {}
    errors: list[str] = []
    for spec in specs:
        raw = form.get(spec.name)
        value = raw.strip() if isinstance(raw, str) else ""
        if not value:
            if spec.required:
                errors.append(f"{spec.label} is required.")
            updates[spec.name] = None
            continue
        if spec.ftype == "select" and value not in spec.choices:
            errors.append(f"{spec.label} must be one of: {', '.join(spec.choices)}.")
        elif spec.ftype == "int":
            try:
                updates[spec.name] = int(value)
            except ValueError:
                errors.append(f"{spec.label} must be a whole number.")
        else:
            updates[spec.name] = value
    return updates, errors


def _save(conn: sqlite3.Connection, kind: str, entity_id: int, updates: dict[str, Any]) -> None:
    updates["locked"] = 1
    if kind == "builds":
        kb.update_build(conn, entity_id, respect_lock=False, **updates)
    elif kind == "methods":
        kb.update_method(conn, entity_id, respect_lock=False, **updates)
    else:
        kb.update_fact(conn, entity_id, respect_lock=False, **updates)


def _unlock(conn: sqlite3.Connection, kind: str, entity_id: int) -> None:
    if kind == "builds":
        kb.update_build(conn, entity_id, respect_lock=False, locked=0)
    elif kind == "methods":
        kb.update_method(conn, entity_id, respect_lock=False, locked=0)
    else:
        kb.update_fact(conn, entity_id, respect_lock=False, locked=0)


def _edit_context(
    kind: str,
    league: sqlite3.Row,
    entity: dict[str, Any],
    fields: list[dict[str, Any]],
    *,
    error: str | None,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "entity": entity,
        "fields": fields,
        "locked": bool(entity.get("locked")),
        "error": error,
        "entity_url": _entity_url(kind, league["slug"], entity["id"]),
        "title": entity.get("name") or entity.get("topic") or f"{kind} #{entity['id']}",
    }


def _form(
    *,
    name: str = Form(""),
    role: str = Form(""),
    class_name: str = Form(""),
    ascendancy: str = Form(""),
    summary: str = Form(""),
    playstyle: str = Form(""),
    pob_url: str = Form(""),
    status: str = Form(""),
    atlas_setup: str = Form(""),
    profit_claim: str = Form(""),
    party_size_min: str = Form(""),
    party_size_max: str = Form(""),
    participation: str = Form(""),
    topic: str = Form(""),
    statement: str = Form(""),
) -> dict[str, str]:
    return {
        "name": name,
        "role": role,
        "class_name": class_name,
        "ascendancy": ascendancy,
        "summary": summary,
        "playstyle": playstyle,
        "pob_url": pob_url,
        "status": status,
        "atlas_setup": atlas_setup,
        "profit_claim": profit_claim,
        "party_size_min": party_size_min,
        "party_size_max": party_size_max,
        "participation": participation,
        "topic": topic,
        "statement": statement,
    }


@router.get("/l/{slug}/{kind}/{entity_id}/edit")
def edit_page(
    request: Request,
    slug: str,
    kind: str,
    entity_id: int,
    league: sqlite3.Row = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_admin),
) -> Any:
    _check_kind(kind)
    entity = _load_entity(conn, kind, league["id"], entity_id)
    fields = _form_fields(FIELD_SPECS[kind], entity)
    logger.info("edit page %s %d", kind, entity_id)
    return render(
        request,
        "kb_edit.html",
        _edit_context(kind, league, entity, fields, error=None),
        league=league,
    )


@router.post("/l/{slug}/{kind}/{entity_id}/edit")
def edit_save(
    request: Request,
    slug: str,
    kind: str,
    entity_id: int,
    league: sqlite3.Row = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_admin),
    _csrf: None = Depends(csrf_protect),
    form: dict[str, str] = Depends(_form),
) -> Any:
    _check_kind(kind)
    entity = _load_entity(conn, kind, league["id"], entity_id)
    specs = FIELD_SPECS[kind]
    updates, errors = _collect(specs, form)
    submitted = {spec.name: updates.get(spec.name) or "" for spec in specs}
    fields = _form_fields(specs, submitted)
    if errors:
        logger.info("edit validation failed %s %d: %s", kind, entity_id, "; ".join(errors))
        return render(
            request,
            "kb_edit.html",
            _edit_context(kind, league, entity, fields, error=" ".join(errors)),
            league=league,
            status_code=400,
        )
    _save(conn, kind, entity_id, updates)
    logger.info("edited %s %d", kind, entity_id)
    return RedirectResponse(_entity_url(kind, slug, entity_id), status_code=303)


@router.post("/l/{slug}/{kind}/{entity_id}/unlock")
def unlock_entity(
    request: Request,
    slug: str,
    kind: str,
    entity_id: int,
    league: sqlite3.Row = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    user: User = Depends(require_admin),
    _csrf: None = Depends(csrf_protect),
) -> RedirectResponse:
    _check_kind(kind)
    _load_entity(conn, kind, league["id"], entity_id)
    _unlock(conn, kind, entity_id)
    logger.info("unlocked %s %d", kind, entity_id)
    return RedirectResponse(f"/l/{slug}/{kind}/{entity_id}/edit", status_code=303)
