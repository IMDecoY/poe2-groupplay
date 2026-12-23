"""Manual PoB import for a build: preview first, then a confirmed, add-only save (T32).

Input is a pobb.in link or a raw PoB code. A link is fetched only when ``pob.pobb_links`` returns
it, the host is exactly pobb.in and the path is the canonical ``/<id>`` page (never /raw, /json
...); the fetch goes through the research ``Fetcher`` (robots.txt, SSRF guard, timeouts, size
caps). The confirm step re-decodes the code server side: no client-posted item data is trusted.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from poe2gp import auth, db, gear_view, kb
from poe2gp.auth import User, csrf_protect, require_user
from poe2gp.research.pob import PobBuild, PobError, decode, find_codes, pobb_links
from poe2gp.web.deps import get_conn, league_dep, render

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_SOURCE_CHARS = 200_000
MAX_SKILLS_PER_BUILD = 12
MAX_IMPORT_ITEMS = 40
MAX_NOTICE_COUNT = 1000  # keeps the redirect inside the build page's query limits
IMPORT_LIMIT = 20  # preview + confirm requests per user ...
IMPORT_WINDOW = timedelta(minutes=10)  # ... in this window
_POBB_ID_PATH = re.compile(r"^/[A-Za-z0-9_-]{6,32}/?$")
_IMPORT_KINDS = ("unique", "rare")


class ImportProblem(Exception):
    """A user-facing reason why a source cannot be imported."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# --------------------------------------------------------------------------- fetching


def pob_fetcher_factory(request: Request) -> Callable[[], Any]:
    """Factory of the robots-respecting research fetcher (override in tests)."""
    settings = request.app.state.settings

    def make() -> Any:
        from poe2gp.research.deps import make_fetcher

        return make_fetcher(settings)

    return make


def pobb_page_url(text: str) -> str | None:
    """Canonical ``https://pobb.in/<id>`` if the whole input is such a link, else None."""
    candidate = text.strip()
    if not candidate or any(ch.isspace() for ch in candidate) or "pobb" not in candidate.lower():
        return None
    if "://" not in candidate:
        candidate = "https://" + candidate
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() not in (
        "pobb.in",
        "www.pobb.in",
    ):
        return None
    try:
        port = parts.port  # ValueError for "pobb.in:abc" / out-of-range ports
    except ValueError:
        return None
    if parts.username or parts.password or port or not _POBB_ID_PATH.match(parts.path):
        return None
    links = pobb_links(candidate)
    if len(links) != 1 or links[0].rsplit("/", 1)[-1] != parts.path.strip("/"):
        return None
    return links[0]


def _code_from_source(source: str, factory: Callable[[], Any]) -> tuple[str, str | None]:
    """(PoB code, pobb.in url or None) for the pasted text; raises ImportProblem."""
    text = source.strip()
    if not text:
        raise ImportProblem("Paste a pobb.in link or a Path of Building code.")
    if len(text) > MAX_SOURCE_CHARS:
        raise ImportProblem("That input is too long to be a PoB code.")
    url = pobb_page_url(text)
    looks_like_link = "pobb" in text.lower() or text.lower().startswith(("http:", "https:"))
    if url is None and looks_like_link and not find_codes(text):
        raise ImportProblem(
            "Only pobb.in links of the form https://pobb.in/<id> are supported. "
            "Other links are not fetched; paste the PoB code instead."
        )
    if url is None:
        codes = find_codes(text)
        return (codes[0] if codes else "".join(text.split())), None
    fetcher = factory()
    try:
        doc = fetcher.fetch(url)
    except Exception:
        logger.exception("pob import: fetching %s failed", url)
        raise ImportProblem(
            "Could not fetch that pobb.in page right now. Try again later."
        ) from None
    finally:
        close = getattr(fetcher, "close", None)
        if callable(close):
            close()
    if doc.status != "ok" or not (doc.text or "").strip():
        logger.info("pob import: %s not usable (%s: %s)", url, doc.status, doc.error)
        if doc.status == "blocked":
            raise ImportProblem(
                "That pobb.in page could not be fetched (blocked or disallowed by robots.txt). "
                "Copy the PoB code from the page and paste it here instead."
            )
        raise ImportProblem(
            "Could not read that pobb.in page. Check the link, or paste the PoB code instead."
        )
    codes = find_codes(doc.text)
    if not codes:
        raise ImportProblem("No PoB code was found on that pobb.in page.")
    return codes[0], url


# public name for other callers (build planner routes + CLI); same checks, same fetcher rules
code_from_source = _code_from_source


def _no_fetch() -> Any:
    raise ImportProblem("Paste the PoB code here; links are only fetched from the import form.")


def decode_source(source: str, factory: Callable[[], Any]) -> tuple[PobBuild, str, str | None]:
    code, url = _code_from_source(source, factory)
    try:
        return decode(code), code, url
    except PobError as exc:
        logger.info("pob import: undecodable code: %s", exc)
        raise ImportProblem(
            "That does not look like a valid Path of Building code (it could not be decoded)."
        ) from None
    except Exception:
        logger.exception("pob import: decode crashed")
        raise ImportProblem("That PoB code could not be read.") from None


# --------------------------------------------------------------------------- rate limit


def _rate_limited(conn: sqlite3.Connection, user: User) -> bool:
    """Count this request; True when the user is over the import limit (own key, no login clash)."""
    key = f"pobimport:{user.id}"
    now = auth.utcnow()
    with db.transaction(conn):
        used = conn.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = ? AND ts >= ?",
            (key, auth.iso(now - IMPORT_WINDOW)),
        ).fetchone()[0]
        if used >= IMPORT_LIMIT:
            return True
        conn.execute(
            "INSERT INTO login_attempts (username, ip, success, ts) VALUES (?, ?, 0, ?)",
            (key, key, auth.iso(now)),
        )
        conn.execute(
            "DELETE FROM login_attempts WHERE username LIKE 'pobimport:%' AND ts < ?",
            (auth.iso(now - timedelta(days=2)),),
        )
    return False


# --------------------------------------------------------------------------- applying


def _norm(value: str | None) -> str:
    return " ".join((value or "").lower().split())


def _item_key(kind: str | None, name: str | None, slot: str | None) -> str:
    # uniques merge by name (a pair of identical rings is one row); rares are told apart by slot
    return _norm(name) if kind == "unique" else f"{_norm(name)}|{_norm(slot)}"


def importable_items(pob: PobBuild) -> list[Any]:
    """Uniques and rares with a name, one per merge key, in PoB slot order (capped)."""
    seen: dict[str, Any] = {}
    for item in pob.items:
        if item.rarity in _IMPORT_KINDS and item.name.strip():
            seen.setdefault(_item_key(item.rarity, item.name, item.slot), item)
    return list(seen.values())[:MAX_IMPORT_ITEMS]


def importable_groups(pob: PobBuild) -> list[Any]:
    return [g for g in pob.skill_groups if g.enabled and g.gems]


def _mods_json(item: Any) -> str:
    return json.dumps({"implicits": list(item.implicits), "explicits": list(item.explicits)})


def _sign(request: Request, user: User, build_id: int, code: str, url: str) -> str:
    """HMAC binding the preview's pobb.in url to the code it came from (and user and build)."""
    key = request.app.state.settings.secret_key.encode()
    digest = hashlib.sha256(code.encode()).hexdigest()
    msg = f"pobimport|{user.id}|{build_id}|{digest}|{url}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def apply_import(
    conn: sqlite3.Connection, build: dict[str, Any], pob: PobBuild, pob_url: str | None
) -> dict[str, int]:
    """Add-only merge of a decoded PoB into a build; returns counts.

    Never deletes (character_gear rows reference build_items), updates in place, fills
    class/ascendancy/pob_url only when empty and never writes scalar fields of a locked build.
    The reference PoB is set unless an earlier import already is the reference.
    """
    build_id = int(build["id"])
    counts = {"items_added": 0, "items_updated": 0, "skills_added": 0, "skills_updated": 0}
    with db.transaction(conn):
        rows = conn.execute("SELECT * FROM build_items WHERE build_id = ?", (build_id,)).fetchall()
        existing = {_item_key(r["kind"], r["item_name"], r["slot"]): r for r in rows}
        new_items: list[dict[str, Any]] = []
        for item in importable_items(pob):
            key = _item_key(item.rarity, item.name, item.slot)
            row = existing.get(key)
            mods = _mods_json(item)
            if row is None:
                new_items.append(
                    {
                        "slot": item.slot,
                        "item_name": item.name,
                        "base_type": item.base_type,
                        "kind": item.rarity,
                        "priority": "optional",
                        "mods_json": mods,
                        "source": "user",
                    }
                )
                continue
            sets: dict[str, Any] = {}
            if not row["mods_json"] or (row["source"] == "user" and row["mods_json"] != mods):
                sets["mods_json"] = mods
            if not row["slot"] and item.slot:
                sets["slot"] = item.slot
            if not row["base_type"] and item.base_type:
                sets["base_type"] = item.base_type
            if sets:
                conn.execute(
                    f"UPDATE build_items SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?",
                    [*sets.values(), row["id"]],
                )
                counts["items_updated"] += 1
        if new_items:
            kb.add_build_items(conn, build_id, new_items)
            counts["items_added"] = len(new_items)

        srows = conn.execute(
            "SELECT * FROM build_skills WHERE build_id = ?", (build_id,)
        ).fetchall()
        have = {_norm(r["skill_name"]): r for r in srows}
        queued: set[str] = set()
        new_skills: list[dict[str, Any]] = []
        upgraded = 0
        for group in importable_groups(pob):
            name, supports = group.gems[0], list(group.gems[1:])
            key = _norm(name)
            if key in queued:
                continue
            if key in have:
                row = have[key]
                if row["origin"] == "pob":
                    # the user's own PoB vouches for it: add_build_skills replaces the row
                    # (keeps id = text order, supports/note); it is no new slot for the cap
                    queued.add(key)
                    upgraded += 1
                    new_skills.append(
                        {
                            "skill_name": name,
                            **({"supports_json": json.dumps(supports)} if supports else {}),
                        }
                    )
                    continue
                if supports and not (row["supports_json"] or "").strip("[] \n"):
                    conn.execute(
                        "UPDATE build_skills SET supports_json = ? WHERE id = ?",
                        (json.dumps(supports), row["id"]),
                    )
                    counts["skills_updated"] += 1
                continue
            if len(have) + len(new_skills) - upgraded >= MAX_SKILLS_PER_BUILD:
                continue
            queued.add(key)
            new_skills.append({"skill_name": name, "supports_json": json.dumps(supports)})
        if new_skills:
            kb.add_build_skills(conn, build_id, new_skills, origin="import")
            counts["skills_added"] = len(new_skills) - upgraded
            counts["skills_updated"] += upgraded

        if not build.get("locked"):
            fill: dict[str, Any] = {}
            if not build.get("class_name") and pob.class_name:
                fill["class_name"] = pob.class_name
            if not build.get("ascendancy") and pob.ascendancy:
                fill["ascendancy"] = pob.ascendancy
            if not build.get("pob_url") and pob_url:
                fill["pob_url"] = pob_url
            if fill:
                kb.update_build(conn, build_id, **fill)
        # reference PoB (T33): an explicit import becomes the reference unless an earlier
        # import already is (first import wins); it replaces a research or legacy reference
        ref = pob.to_ref(pob_url)
        ref["source"] = "import"  # the gear stage never replaces an imported reference
        row = conn.execute("SELECT ref_pob_json FROM builds WHERE id = ?", (build_id,)).fetchone()
        stored = kb._parse_ref_pob(row["ref_pob_json"]) if row is not None else None
        if stored is None or stored.get("source") != "import":
            kb.set_build_ref_pob(conn, build_id, ref, replace=True)
    return counts


# --------------------------------------------------------------------------- routes


def _load_build(conn: sqlite3.Connection, league: Any, build_id: int) -> dict[str, Any]:
    build = kb.get_build(conn, build_id)
    if build is None or build["league_id"] != int(league["id"]):
        raise HTTPException(status_code=404, detail="Build not found")
    return build


def _page(
    request: Request,
    league: Any,
    build: dict[str, Any],
    *,
    source: str = "",
    error: str | None = None,
    preview: dict[str, Any] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "build_import.html",
        {"build": build, "source": source, "error": error, "preview": preview},
        league=league,
        status_code=status_code,
    )


def _preview(pob: PobBuild, build: dict[str, Any], conn: sqlite3.Connection) -> dict[str, Any]:
    catalog = gear_view.get_catalog()
    existing = {
        _item_key(r["kind"], r["item_name"], r["slot"])
        for r in conn.execute("SELECT * FROM build_items WHERE build_id = ?", (build["id"],))
    }
    items = []
    for item in importable_items(pob):
        card = gear_view.item_card(
            item.name,
            base_type=item.base_type,
            kind=item.rarity,
            mods={"implicits": list(item.implicits), "explicits": list(item.explicits)},
            catalog=catalog,
            catalog_kind="unique" if item.rarity == "unique" else None,
        )
        items.append(
            {
                "name": item.name,
                "slot": item.slot,
                "rarity": item.rarity,
                "base_type": item.base_type,
                "card": card,
                "is_new": _item_key(item.rarity, item.name, item.slot) not in existing,
            }
        )
    items.sort(key=lambda i: gear_view.slot_rank(i["slot"]))
    groups = [{"skill": g.gems[0], "supports": list(g.gems[1:])} for g in importable_groups(pob)]
    return {
        "class_name": pob.class_name,
        "ascendancy": pob.ascendancy,
        "level": pob.level,
        "game_version": pob.game_version,
        "main_skill": pob.main_skill,
        "gear": items,
        "groups": groups,
    }


@router.post("/l/{slug}/builds/{build_id}/import-pob")
def import_preview(
    request: Request,
    build_id: int,
    source: str = Form(""),
    user: User = Depends(require_user),
    _csrf: None = Depends(csrf_protect),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
    fetcher_factory: Callable[[], Any] = Depends(pob_fetcher_factory),
) -> Response:
    build = _load_build(conn, league, build_id)
    if _rate_limited(conn, user):
        logger.warning("pob import rate limit hit (user=%r build=%d)", user.username, build_id)
        return _page(
            request,
            league,
            build,
            error="Too many imports in a short time. Try again in a few minutes.",
            status_code=429,
        )
    try:
        pob, code, url = decode_source(source, fetcher_factory)
    except ImportProblem as exc:
        return _page(
            request,
            league,
            build,
            source=source[:MAX_SOURCE_CHARS],
            error=exc.message,
            status_code=exc.status_code,
        )
    preview = _preview(pob, build, conn)
    preview.update(code=code, url=url, sig=_sign(request, user, build_id, code, url) if url else "")
    logger.info(
        "pob import preview user=%r build=%d items=%d groups=%d via=%s",
        user.username,
        build_id,
        len(preview["gear"]),
        len(preview["groups"]),
        "link" if url else "code",
    )
    return _page(request, league, build, preview=preview)


@router.post("/l/{slug}/builds/{build_id}/import-pob/confirm")
def import_confirm(
    request: Request,
    slug: str,
    build_id: int,
    code: str = Form(""),
    url: str = Form(""),
    sig: str = Form(""),
    user: User = Depends(require_user),
    _csrf: None = Depends(csrf_protect),
    league: Any = Depends(league_dep),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    build = _load_build(conn, league, build_id)
    if _rate_limited(conn, user):
        logger.warning("pob import rate limit hit (user=%r build=%d)", user.username, build_id)
        return _page(
            request,
            league,
            build,
            error="Too many imports in a short time. Try again in a few minutes.",
            status_code=429,
        )
    try:
        # the preview hands over the code only; it is decoded again here, never trusted as data
        pob, clean_code, _url = decode_source(code, _no_fetch)
    except ImportProblem as exc:
        return _page(request, league, build, error=exc.message, status_code=exc.status_code)
    # only a canonical pobb.in link that the preview signed for exactly this code is kept
    pob_url = pobb_page_url(url)
    if pob_url and not hmac.compare_digest(
        sig, _sign(request, user, build_id, clean_code, pob_url)
    ):
        logger.info("pob import: unsigned/mismatched url ignored (user=%r)", user.username)
        pob_url = None
    counts = apply_import(conn, build, pob, pob_url)
    logger.info(
        "pob import saved user=%r build=%d items +%d ~%d skills +%d ~%d",
        user.username,
        build_id,
        counts["items_added"],
        counts["items_updated"],
        counts["skills_added"],
        counts["skills_updated"],
    )
    items_n = min(counts["items_added"] + counts["items_updated"], MAX_NOTICE_COUNT)
    skills_n = min(counts["skills_added"] + counts["skills_updated"], MAX_NOTICE_COUNT)
    return RedirectResponse(
        f"/l/{slug}/builds/{build_id}?imp_items={items_n}&imp_skills={skills_n}",
        status_code=303,
    )
