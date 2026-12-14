from __future__ import annotations

import sqlite3

import pytest

from poe2gp import kb
from poe2gp.research.backtest import compute_backtest, render_backtest_md
from poe2gp.research.merge import Merger
from poe2gp.research.score import parse_ts

from .helpers import add_source, item, league_id

LEGACY = "runesofaldur"  # start 2026-01-10, end 2026-04-20


def _claim(conn, lid, etype, eid, url, published, verified=1.0, **data):
    sid = add_source(conn, url, "reddit", published)
    kb.add_claim(
        conn, source_id=sid, league_id=lid, entity_type=etype, entity_id=eid,
        quote="q", quote_verified=verified, data=data,
    )  # fmt: skip
    return sid


def test_first_signal_week(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, LEGACY)
    early = kb.create_method(conn, lid, name="Early", confidence=0.4)
    late = kb.create_method(conn, lid, name="Late", confidence=0.9)
    never = kb.create_method(conn, lid, name="One source", confidence=0.2)
    rejected = kb.create_method(conn, lid, name="Rejected", status="rejected")
    build = kb.create_build(conn, lid, name="B", confidence=0.5)
    # Early: two sources inside week 1 (start 2026-01-10 -> window ends 01-17)
    _claim(conn, lid, "method", early, "https://e/1", "2026-01-11T00:00:00Z")
    _claim(conn, lid, "method", early, "https://e/2", "2026-01-16T00:00:00Z")
    # Late: week 2 has only one source, second one lands in week 3 -> first window week-4
    _claim(conn, lid, "method", late, "https://l/1", "2026-01-20T00:00:00Z")
    _claim(conn, lid, "method", late, "https://l/2", "2026-02-01T00:00:00Z")
    # Unverified / duplicate-source claims never make a second source
    sid = _claim(conn, lid, "method", never, "https://n/1", "2026-01-12T00:00:00Z")
    _claim(conn, lid, "method", never, "https://n/2", "2026-01-12T00:00:00Z", verified=0.5)
    _claim(conn, lid, "method", never, "https://n/3", "2026-01-13T00:00:00Z", verified=0.0)
    kb.add_claim(
        conn,
        source_id=sid,
        league_id=lid,
        entity_type="method",
        entity_id=never,
        quote_verified=1.0,
    )  # fmt: skip - same source again counts once
    _claim(conn, lid, "method", rejected, "https://r/1", "2026-01-12T00:00:00Z")
    _claim(conn, lid, "build", build, "https://b/1", "2026-01-12T00:00:00Z")
    _claim(conn, lid, "build", build, "https://b/2", "2026-03-30T00:00:00Z")

    rows = {(r.entity_type, r.name): r for r in compute_backtest(conn, lid)}
    assert ("method", "Rejected") not in rows
    assert rows["method", "Early"].first_window == "week-1"
    assert rows["method", "Late"].first_window == "week-4"
    assert rows["method", "One source"].first_window is None
    assert rows["build", "B"].first_window == "end"
    # final rank by confidence within the type; 1 = top
    assert rows["method", "Late"].rank == 1 and rows["method", "Early"].rank == 2
    assert rows["method", "One source"].rank == 3 and rows["build", "B"].rank == 1
    assert rows["method", "Late"].window_counts == {"week-1": 0, "week-2": 1, "week-4": 2, "end": 2}
    assert (
        rows["method", "Early"].verified_sources == 2 and rows["method", "Early"].confidence == 0.4
    )
    assert kb.list_methods(conn, lid)  # untouched
    md = render_backtest_md(conn, lid, compute_backtest(conn, lid))
    assert "# Backtest: Runes of Aldur" in md and "| 2 | Early | week-1 |" in md
    assert "never" in md

    # custom windows
    rows2 = {r.name: r for r in compute_backtest(conn, lid, windows=("day-3", "end"))}
    assert rows2["Early"].first_window == "end"
    with pytest.raises(ValueError, match="unknown backtest window"):
        compute_backtest(conn, lid, windows=("month-1",))


def test_undated_claims_only_count_toward_end(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, LEGACY)
    m = kb.create_method(conn, lid, name="Undated")
    _claim(conn, lid, "method", m, "https://u/1", None)
    _claim(conn, lid, "method", m, "https://u/2", None)
    (row,) = [r for r in compute_backtest(conn, lid) if r.name == "Undated"]
    assert row.first_window == "end" and row.window_counts["week-4"] == 0
    # a claim-level published_at wins over a missing source date
    sid = add_source(conn, "https://u/3", "reddit", None)
    kb.add_claim(conn, source_id=sid, league_id=lid, entity_type="method", entity_id=m,
                 quote_verified=1.0, published_at="2026-01-12T00:00:00Z")  # fmt: skip
    sid = add_source(conn, "https://u/4", "reddit", "2026-01-13T00:00:00Z")
    kb.add_claim(conn, source_id=sid, league_id=lid, entity_type="method", entity_id=m,
                 quote_verified=1.0)  # fmt: skip
    (row,) = [r for r in compute_backtest(conn, lid) if r.name == "Undated"]
    assert row.first_window == "week-1"


def test_no_start_at(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, "standard")  # no start_at
    with pytest.raises(ValueError, match="no start_at"):
        compute_backtest(conn, lid)
    with pytest.raises(ValueError, match="not found"):
        compute_backtest(conn, 9999)


def test_after_league_ignored(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, LEGACY)
    now = "2026-06-01T00:00:00Z"
    # league ended 2026-04-20 -> cutoff 2026-04-27
    merger = Merger(conn, lid, None, None, now=now, after_league=parse_ts("2026-04-27T00:00:00Z"))
    q = "We run a Ritualist Aurabot with a carry"
    for url, pub in (
        ("https://a/1", "2026-01-12T00:00:00Z"),
        ("https://a/2", "2026-04-26T00:00:00Z"),  # inside the grace week -> counts
        ("https://a/3", "2026-05-20T00:00:00Z"),  # after -> stored but flagged
    ):
        merger.merge_document(
            [item("method", "Aurabot Duo", q)], add_source(conn, url, "reddit", pub), pub
        )
    (m,) = kb.list_methods(conn, lid)
    claims = kb.claims_for(conn, "method", m["id"])
    assert len(claims) == 3
    flagged = {c["url"] for c in claims if c["data"].get("after_league")}
    assert flagged == {"https://a/3"}
    (row,) = compute_backtest(conn, lid)
    assert row.verified_sources == 2

    from poe2gp.research.score import rescore_league

    rescore_league(conn, lid)
    after = kb.get_method(conn, m["id"])["evidence_score"]
    # drop the flag: the third source would add evidence
    conn.execute("UPDATE claims SET data_json = '{}'")
    rescore_league(conn, lid)
    assert kb.get_method(conn, m["id"])["evidence_score"] > after


def _src_claim(conn, lid, etype, eid, url, published, kind="reddit", **data):
    sid = add_source(conn, url, kind, published)
    kb.add_claim(
        conn, source_id=sid, league_id=lid, entity_type=etype, entity_id=eid,
        quote="q", quote_verified=1.0, data=data,
    )  # fmt: skip
    return sid


def test_before_league_claims_never_count_in_windows(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, LEGACY)  # start 2026-01-10
    m = kb.create_method(conn, lid, name="Old news")
    # published long before the league (flagged by the merger) -> no false week-1 signal
    _src_claim(conn, lid, "method", m, "https://o/1", "2025-06-01T00:00:00Z", before_league=True)
    _src_claim(conn, lid, "method", m, "https://o/2", "2025-06-02T00:00:00Z", before_league=True)
    # old by date even without the flag
    _src_claim(conn, lid, "method", m, "https://o/3", "2025-07-01T00:00:00Z")
    # inside the 30 days before the start: separate pre-league column, not in any window
    _src_claim(conn, lid, "method", m, "https://o/4", "2026-01-05T00:00:00Z")
    _src_claim(conn, lid, "method", m, "https://o/5", "2026-01-08T00:00:00Z")
    row = next(r for r in compute_backtest(conn, lid) if r.name == "Old news")
    assert row.first_window is None
    assert row.window_counts == {"week-1": 0, "week-2": 0, "week-4": 0, "end": 0}
    assert row.pre_league == 2 and row.verified_sources == 2
    # one real week-1 source is still just one signal; the second one makes the signal
    _src_claim(conn, lid, "method", m, "https://o/6", "2026-01-12T00:00:00Z")
    row = next(r for r in compute_backtest(conn, lid) if r.name == "Old news")
    assert row.first_window is None and row.window_counts["week-1"] == 1
    _src_claim(conn, lid, "method", m, "https://o/7", "2026-01-14T00:00:00Z")
    row = next(r for r in compute_backtest(conn, lid) if r.name == "Old news")
    assert row.first_window == "week-1"
    assert "Pre-league" in render_backtest_md(conn, lid, [row])


def test_in_place_guides_and_agent_dates_only_count_for_end(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, LEGACY)
    m = kb.create_method(conn, lid, name="Guide-backed")
    _src_claim(conn, lid, "method", m, "https://g/1", "2026-01-11T00:00:00Z", kind="guide")
    _src_claim(conn, lid, "method", m, "https://g/2", "2026-01-12T00:00:00Z", kind="wiki")
    _src_claim(conn, lid, "method", m, "https://g/3", "2026-01-12T00:00:00Z", date_from_agent=True)
    row = next(r for r in compute_backtest(conn, lid) if r.name == "Guide-backed")
    assert row.first_window == "end" and row.in_place == 2
    assert row.window_counts["week-1"] == 0 and row.window_counts["end"] == 3


def test_source_date_takes_precedence_over_claim_date(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, LEGACY)
    m = kb.create_method(conn, lid, name="Dated")
    for i, claim_date in enumerate(("2026-03-01T00:00:00Z", "2026-03-02T00:00:00Z")):
        sid = add_source(conn, f"https://d/{i}", "reddit", "2026-01-12T00:00:00Z")
        kb.add_claim(conn, source_id=sid, league_id=lid, entity_type="method", entity_id=m,
                     quote="q", quote_verified=1.0, published_at=claim_date)  # fmt: skip
    row = next(r for r in compute_backtest(conn, lid) if r.name == "Dated")
    assert row.first_window == "week-1"


def test_first_watch_is_first_window_with_one_source(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, LEGACY)
    m = kb.create_method(conn, lid, name="Watch")
    # one verified dated source in week 2, second in week 4
    _claim(conn, lid, "method", m, "https://w/1", "2026-01-20T00:00:00Z")
    _claim(conn, lid, "method", m, "https://w/2", "2026-02-01T00:00:00Z")
    row = next(r for r in compute_backtest(conn, lid) if r.name == "Watch")
    assert row.first_watch == "week-2"
    assert row.first_window == "week-4"


def test_negative_stance_and_pobs_do_not_make_sources(conn: sqlite3.Connection) -> None:
    lid = league_id(conn, LEGACY)
    m = kb.create_build(conn, lid, name="Stancey", confidence=0.5)
    _claim(conn, lid, "build", m, "https://s/1", "2026-01-11T00:00:00Z")
    _claim(conn, lid, "build", m, "https://s/2", "2026-01-12T00:00:00Z", stance="nerfed")
    for i in range(3):  # three PoB pages are one source
        sid = add_source(conn, f"https://pobb.in/{i}", "pob", "2026-01-12T00:00:00Z")
        kb.add_claim(
            conn, source_id=sid, league_id=lid, entity_type="build", entity_id=m,
            quote="q", quote_verified=1.0, data={"pob": {"url": f"https://pobb.in/{i}"}},
        )  # fmt: skip
    row = next(r for r in compute_backtest(conn, lid) if r.name == "Stancey")
    assert row.first_window == "week-1" and row.window_counts["week-1"] == 2  # reddit + 1 PoB
    _claim(conn, lid, "build", m, "https://s/3", "2026-01-13T00:00:00Z", stance=" outdated ")
    row = next(r for r in compute_backtest(conn, lid) if r.name == "Stancey")
    assert row.window_counts["week-1"] == 2
