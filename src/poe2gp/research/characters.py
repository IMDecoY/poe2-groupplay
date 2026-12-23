"""Read poe.ninja example characters for a league's builds (spec E3).

Best effort: each URL is fetched through the run's fetcher, parsed with
:mod:`poe2gp.research.ninja_char` and stored as a snapshot (migration 021). At most
:data:`MAX_CHARACTER_FETCHES` fetches per pass; URLs whose snapshot is fresher than
:data:`RECHECK` are skipped.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from poe2gp import kb
from poe2gp.research.catalog import load_catalog
from poe2gp.research.ninja_char import (
    parse_character_page,
    unique_icons_from_catalog,
)

logger = logging.getLogger(__name__)

MAX_CHARACTER_FETCHES = 8
RECHECK = timedelta(hours=24)


@dataclass
class CharacterSummary:
    read: int = 0
    failed: int = 0
    skipped: int = 0

    def __str__(self) -> str:
        return f"read {self.read}, failed {self.failed}, skipped {self.skipped}"


def _default_icons() -> dict[str, str]:
    try:
        return unique_icons_from_catalog(load_catalog())
    except Exception:  # noqa: BLE001 - catalog problems must not kill the pass
        logger.warning("character unique icons: catalog unavailable", exc_info=True)
        return {}


def character_pass(
    conn: Any,
    fetcher: Any,
    league_id: int,
    *,
    now: datetime,
    build_ids: Sequence[int] | None = None,
    max_fetches: int = MAX_CHARACTER_FETCHES,
    unique_icons: Mapping[str, str] | None = None,
    on_event: Callable[[str, str], None] | None = None,
    check: Callable[[], None] | None = None,
) -> CharacterSummary:
    """Fetch + parse stale/missing character snapshots for builds of a league.

    ``build_ids`` restricts the pass to those builds; ``unique_icons`` overrides the
    bundled catalog's icon map. ``check`` runs before every fetch and may raise to stop the
    pass (a research run's cancel check); it is not caught here.
    Returns a :class:`CharacterSummary`.
    """
    summary = CharacterSummary()
    if unique_icons is None:
        unique_icons = _default_icons()
    if on_event is None:
        on_event = lambda kind, msg: None  # noqa: E731

    builds = _builds_with_characters(conn, league_id, build_ids)
    fresh_before = now - RECHECK
    for build in builds:
        if summary.read + summary.failed >= max_fetches:
            break
        build_id = int(build["id"])
        for url in build["character_urls"]:
            if summary.read + summary.failed >= max_fetches:
                break
            if _is_fresh(conn, build_id, url, fresh_before):
                summary.skipped += 1
                continue
            if check is not None:
                check()
            _read_one(conn, fetcher, build_id, url, unique_icons, now, summary, on_event)
    return summary


def _builds_with_characters(
    conn: Any, league_id: int, build_ids: Sequence[int] | None
) -> list[dict[str, Any]]:
    """Builds with character URLs.

    ``build_ids`` selects builds directly (the CLI ``--build`` flag): any id with character
    URLs, league ignored. Otherwise every build of ``league_id`` with character URLs.
    """
    if build_ids is not None:
        return [b for b in (kb.get_build(conn, i) for i in build_ids) if b and b["character_urls"]]
    return [b for b in _league_builds(conn, league_id) if b["character_urls"]]


def _league_builds(conn: Any, league_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id FROM builds WHERE league_id = ? ORDER BY id", (league_id,)
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        build = kb.get_build(conn, int(row["id"]))
        if build is not None:
            out.append(build)
    return out


def _is_fresh(conn: Any, build_id: int, url: str, fresh_before: datetime) -> bool:
    row = conn.execute(
        "SELECT fetched_at FROM build_characters WHERE build_id = ? AND url = ?",
        (build_id, url),
    ).fetchone()
    if row is None or not row["fetched_at"]:
        return False
    try:
        fetched = datetime.fromisoformat(row["fetched_at"])
        if fetched.tzinfo is None:  # a naive timestamp is stored UTC
            fetched = fetched.replace(tzinfo=UTC)
        return fetched >= fresh_before
    except (ValueError, TypeError):
        return False


def _read_one(
    conn: Any,
    fetcher: Any,
    build_id: int,
    url: str,
    unique_icons: Mapping[str, str],
    now: datetime,
    summary: CharacterSummary,
    on_event: Callable[[str, str], None],
) -> None:
    try:
        doc = fetcher.fetch(url)
        snapshot = None
        if doc.status == "ok":
            parsed = parse_character_page(doc.text or "", url, unique_icons=unique_icons)
            snapshot = parsed.to_dict() if parsed is not None else None
        if snapshot is None:
            summary.failed += 1
            logger.info("character %s not readable (build %d)", url, build_id)
            return
        kb.save_character_snapshot(conn, build_id, url, snapshot, now.isoformat())
        conn.commit()
        summary.read += 1
        on_event("characters", f"read character {url} for build {build_id}")
    except Exception:  # noqa: BLE001 - one bad URL must not stop the pass
        summary.failed += 1
        logger.warning("character fetch failed: %s", url, exc_info=True)
