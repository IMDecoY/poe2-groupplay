"""Example characters (spec E2 + E3): kb snapshots, character_pass, pipeline stage, CLI."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

from poe2gp import db, kb
from poe2gp.research.characters import RECHECK, character_pass
from poe2gp.research.ninja_char import parse_character_page
from poe2gp.research.pipeline import Deps, _character_stage, _Run, _Stop
from poe2gp.research.types import FetchedDoc

from .helpers import NOW, FakeFetcher, league_id, make_doc, settings  # noqa: F401

CHAR_URL = "https://poe.ninja/poe2/builds/conquerorsofwraeclast/character/Snap-5863/Snap_help"
FIXTURE = (
    Path(__file__).resolve().parent.parent / "fixtures" / "research" / "ninja_character_snap.md"
)
PAGE = FIXTURE.read_text()


class FakeFetch:
    """Maps URL -> doc (or raises the stored exception); records fetched URLs."""

    def __init__(self, docs: dict[str, Any] | None = None) -> None:
        self.docs = docs or {}
        self.fetched: list[str] = []

    def fetch(self, url: str, snippet: str | None = None) -> FetchedDoc:
        self.fetched.append(url)
        out = self.docs.get(url)
        if isinstance(out, Exception):
            raise out
        if out is not None:
            return out
        return make_doc(url, "", status="blocked", error="HTTP 403")


def _snapshot(url: str = CHAR_URL) -> dict[str, Any]:
    parsed = parse_character_page(PAGE, url)
    assert parsed is not None
    return parsed.to_dict()


def _build(conn: sqlite3.Connection, urls: list[str], **kw: Any) -> int:
    lid = league_id(conn)
    bid = kb.create_build(conn, lid, name=kw.pop("name", "B"), **kw)
    assert kb.add_character_urls(conn, bid, urls)
    return bid


def _multi_build(conn: sqlite3.Connection, urls: list[str], **kw: Any) -> int:
    """Like _build but bypasses add_character_urls' 6-URL cap."""
    import json

    bid = _build(conn, urls[:1], **kw)
    kb.update_build(conn, bid, character_urls_json=json.dumps(urls), respect_lock=False)
    return bid


# --- kb (E2) ------------------------------------------------------------------------------


def test_save_get_round_trip_and_order(conn: sqlite3.Connection) -> None:
    bid = _build(conn, [CHAR_URL, CHAR_URL + "#x"])
    kb.save_character_snapshot(conn, bid, CHAR_URL, _snapshot(), NOW.isoformat())
    kb.save_character_snapshot(
        conn, bid, CHAR_URL + "#x", _snapshot(CHAR_URL + "#x"), NOW.isoformat()
    )
    chars = kb.get_build_characters(conn, bid)
    assert [c["url"] for c in chars] == [CHAR_URL, CHAR_URL + "#x"]  # character_urls order
    assert chars[0]["fetched_at"] == NOW.isoformat()
    assert chars[0]["name"] == "Snap_help"
    assert chars[0]["ascendancy"] == "Blood Mage"
    # upsert overwrites, no duplicate row
    later = (NOW + timedelta(hours=1)).isoformat()
    kb.save_character_snapshot(conn, bid, CHAR_URL, _snapshot(), later)
    assert len(kb.get_build_characters(conn, bid)) == 2
    assert kb.get_build_characters(conn, bid)[0]["fetched_at"] == later
    # a stored URL no longer in character_urls comes last
    kb.update_build(conn, bid, character_urls_json='["%s"]' % (CHAR_URL + "#x"), respect_lock=False)
    chars = kb.get_build_characters(conn, bid)
    assert [c["url"] for c in chars] == [CHAR_URL + "#x", CHAR_URL]
    assert kb.get_build_characters(conn, 9999) == []


def test_ascendancy_filled_when_empty_not_overwritten(conn: sqlite3.Connection) -> None:
    bid = _build(conn, [CHAR_URL], name="EmptyAsc")
    kb.save_character_snapshot(conn, bid, CHAR_URL, _snapshot(), NOW.isoformat())
    assert kb.get_build(conn, bid)["ascendancy"] == "Blood Mage"
    kb.update_build(conn, bid, ascendancy="Auramancer", respect_lock=False)
    kb.save_character_snapshot(conn, bid, CHAR_URL, _snapshot(), NOW.isoformat())
    assert kb.get_build(conn, bid)["ascendancy"] == "Auramancer"  # not overwritten


def test_ascendancy_fill_respects_lock(conn: sqlite3.Connection) -> None:
    bid = _build(conn, [CHAR_URL], name="Locked")
    kb.update_build(conn, bid, locked=1, respect_lock=False)
    kb.save_character_snapshot(conn, bid, CHAR_URL, _snapshot(), NOW.isoformat())
    assert not (kb.get_build(conn, bid)["ascendancy"] or "")
    # the snapshot itself was still stored
    assert kb.get_build_characters(conn, bid)[0]["ascendancy"] == "Blood Mage"


# --- character_pass (E3) ------------------------------------------------------------------


def test_pass_reads_and_saves(conn: sqlite3.Connection) -> None:
    bid = _build(conn, [CHAR_URL])
    fetch = FakeFetch({CHAR_URL: make_doc(CHAR_URL, PAGE)})
    s = character_pass(conn, fetch, league_id(conn), now=NOW, unique_icons={})
    assert (s.read, s.failed, s.skipped) == (1, 0, 0)
    assert fetch.fetched == [CHAR_URL]
    assert kb.get_build_characters(conn, bid)[0]["name"] == "Snap_help"


def test_pass_cap_max_fetches(conn: sqlite3.Connection) -> None:
    urls = [f"https://poe.ninja/poe2/builds/l/character/a{n}/Char{n}" for n in range(10)]
    _multi_build(conn, urls)
    fetch = FakeFetch()
    s = character_pass(conn, fetch, league_id(conn), now=NOW, unique_icons={}, max_fetches=8)
    assert len(fetch.fetched) == 8  # 2 more URLs: cap hit, not fetched
    assert s.read + s.failed == 8


def test_pass_skips_fresh_snapshot(conn: sqlite3.Connection) -> None:
    bid = _build(conn, [CHAR_URL])
    kb.save_character_snapshot(conn, bid, CHAR_URL, _snapshot(), (NOW - RECHECK / 2).isoformat())
    fetch = FakeFetch({CHAR_URL: make_doc(CHAR_URL, PAGE)})
    s = character_pass(conn, fetch, league_id(conn), now=NOW, unique_icons={})
    assert (s.read, s.failed, s.skipped) == (0, 0, 1)
    assert fetch.fetched == []
    # older than 24 h -> refetched
    stale = (NOW - RECHECK - timedelta(minutes=1)).isoformat()
    kb.save_character_snapshot(conn, bid, CHAR_URL, _snapshot(), stale)
    s = character_pass(conn, fetch, league_id(conn), now=NOW, unique_icons={})
    assert (s.read, s.skipped) == (1, 0)


def test_pass_failures_continue_and_are_counted(conn: sqlite3.Connection) -> None:
    bid = _build(conn, [CHAR_URL, CHAR_URL + "#b", CHAR_URL + "#c"])
    fetch = FakeFetch(
        {
            CHAR_URL: RuntimeError("boom"),
            CHAR_URL + "#b": make_doc(CHAR_URL + "#b", "no character here", status="blocked"),
        }
    )
    s = character_pass(conn, fetch, league_id(conn), now=NOW, unique_icons={})
    assert (s.read, s.failed, s.skipped) == (0, 3, 0)  # the 3rd URL fell through to blocked
    assert len(fetch.fetched) == 3  # the pass continued past the exception
    assert kb.get_build_characters(conn, bid) == []


def test_pass_build_ids_filter(conn: sqlite3.Connection) -> None:
    b1 = _build(conn, [CHAR_URL], name="One")
    b2 = _build(conn, [CHAR_URL + "#x"], name="Two")
    fetch = FakeFetch({CHAR_URL: make_doc(CHAR_URL, PAGE)})
    s = character_pass(conn, fetch, league_id(conn), now=NOW, build_ids=[b2], unique_icons={})
    assert fetch.fetched == [CHAR_URL + "#x"]
    assert kb.get_build_characters(conn, b1) == []
    assert s.failed == 1  # blocked doc


# --- pipeline stage (E3) ------------------------------------------------------------------


def _stage_run(conn: sqlite3.Connection, fetch: FakeFetch) -> _Run:
    run = object.__new__(_Run)
    run.conn = conn
    run.run_id = 1
    run.league = conn.execute("SELECT * FROM leagues WHERE id = ?", (league_id(conn),)).fetchone()
    run.now = NOW
    run.stats = {"characters_read": 0}
    run.deps = type("D", (), {"fetcher": fetch, "clock": lambda: NOW})()
    run.events: list[tuple[str, str]] = []

    def event(stage: str, message: str, level: str = "info") -> None:
        run.events.append((stage, message))

    run.event = event
    run.error = event  # type: ignore[method-assign]
    run.save_stats = lambda: None  # type: ignore[method-assign]
    run.check_cancel = lambda: None  # type: ignore[method-assign]
    return run


def test_character_stage_link_run(conn: sqlite3.Connection) -> None:
    # a link run whose build carries the fixture character URL -> characters_read == 1
    from poe2gp.research.pipeline import execute_run, start_run

    from .test_pipeline import R_URL, _handler, _world

    char_doc = make_doc(CHAR_URL, PAGE, kind="ninja")
    world = _world({CHAR_URL: char_doc})
    search, fetcher = world
    fetcher.docs[R_URL] = make_doc(
        R_URL,
        "Ritualist aurabot duo. " + CHAR_URL + ". " + ("duo farm " * 10),
        kind="reddit",
        title="Duo farm",
    )
    from .helpers import FakeLlm, make_deps

    _build(conn, [CHAR_URL])  # a build of the league already carries the character link
    run_id = start_run(conn, "forbiddenrites", seed_urls=[R_URL])
    status = execute_run(conn, run_id, make_deps(search, fetcher, FakeLlm(_handler())), settings())
    assert status == "done"
    stats = conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (run_id,)).fetchone()[
        0
    ]
    import json

    assert json.loads(stats)["characters_read"] == 1
    events = [
        r["message"]
        for r in conn.execute(
            "SELECT message FROM research_run_events WHERE run_id = ? AND stage = 'characters'",
            (run_id,),
        ).fetchall()
    ]
    assert any("characters: read 1" in m for m in events)


def test_character_stage_never_fails_and_cancel(conn: sqlite3.Connection) -> None:
    _build(conn, [CHAR_URL])
    fetch = FakeFetch({CHAR_URL: RuntimeError("x")})
    run = _stage_run(conn, fetch)
    assert _character_stage(run, "done") == "done"
    assert run.stats["characters_read"] == 0

    run = _stage_run(conn, FakeFetch())

    def cancel() -> None:
        raise _Stop("cancelled")

    run.check_cancel = cancel  # type: ignore[method-assign]
    assert _character_stage(run, "done") == "cancelled"


# --- CLI ---------------------------------------------------------------------------------


def test_cli_characters_unknown_league(tmp_path: Path) -> None:
    from poe2gp.cli import main
    from poe2gp.config import Settings

    cfg = Settings(data_dir=tmp_path)
    c = db.init_db(cfg) or db.connect(cfg.db_path)
    c.execute(
        "INSERT INTO leagues (slug, name, status) "
        "VALUES ('forbiddenrites', 'Forbidden Rites', 'current')"
    )
    c.commit()
    deps = Deps(
        search={},
        fetcher=FakeFetch(),
        clock=lambda: NOW,
    )
    rc = main(
        ["characters", "--league", "nope"],
        settings=cfg,
        deps_factory=lambda _cfg, _backend: deps,
    )
    assert rc == 2
    rc = main(
        ["characters", "--league", "forbiddenrites", "--build", "999"],
        settings=cfg,
        deps_factory=lambda _cfg, _backend: deps,
    )
    assert rc == 0
