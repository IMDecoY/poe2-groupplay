from __future__ import annotations

import json
import sqlite3

from poe2gp import kb
from poe2gp.research.pipeline import start_run
from poe2gp.research.report import build_report_html, build_report_md

from .helpers import league_id


def _claim(conn, lid, etype, eid, n, verified=1.0):
    sid = kb.upsert_source(conn, url=f"https://s/{etype}{eid}-{n}", kind="reddit", title=f"S{eid}")
    kb.add_claim(conn, source_id=sid, league_id=lid, entity_type=etype, entity_id=eid,
                 quote="a quote", quote_verified=verified)  # fmt: skip


def test_group_ranking_and_buckets(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    # solo content has the higher raw confidence but must not rank first
    solo_hi = kb.create_method(conn, lid, name="Solo Mega", confidence=0.9, group_score=0.1)
    party_lo = kb.create_method(conn, lid, name="Party Duo", confidence=0.4, group_score=1.0)
    party_hi = kb.create_method(conn, lid, name="Party Six", confidence=0.5, group_score=1.0)
    unsure = kb.create_method(conn, lid, name="Unclear", confidence=0.6, group_score=0.3)
    guess = kb.create_method(conn, lid, name="Guessy", confidence=0.7, group_score=1.0)
    b_top = kb.create_build(conn, lid, name="Aurabot Build", confidence=0.5, group_score=0.9)
    b_solo = kb.create_build(conn, lid, name="Solo Build", confidence=0.8, group_score=0.0)
    for mid in (solo_hi, party_lo, party_hi, unsure):
        _claim(conn, lid, "method", mid, 1)
    _claim(conn, lid, "method", guess, 1, verified=0.0)
    _claim(conn, lid, "build", b_top, 1)
    _claim(conn, lid, "build", b_solo, 1)
    run = start_run(conn, "forbiddenrites")
    md = build_report_md(conn, run)

    top = md[md.index("## Top group-play methods") : md.index("## Builds")]
    order = [n for n in ("Party Six", "Party Duo", "Unclear", "Solo Mega", "Guessy") if n in top]
    # key = confidence * (0.25 + 0.75 * group): .5 > .4 > .6*.475=.285
    assert order == ["Party Six", "Party Duo", "Unclear"]
    assert "### 1. Party Six (confidence 0.50, group 1.00" in top
    assert "### 3. Unclear (confidence 0.60, group 0.30" in top

    builds = md[md.index("## Builds") : md.index("## Other methods/builds")]
    assert "Aurabot Build" in builds and "Solo Build" not in builds

    other = md[md.index("## Other methods/builds (solo or unclear)") : md.index("## Low evidence")]
    assert "- method: Solo Mega (confidence 0.90, group 0.10) - [S" in other
    assert "- build: Solo Build" in other
    assert "###" not in other  # compact: no full blocks

    low = md[md.index("## Low evidence") : md.index("## Run stats")]
    assert "- method: Guessy - [S" in low and "###" not in low
    assert (
        md.index("## Other methods/builds") < md.index("## Low evidence") < md.index("## Run stats")
    )


def test_older_content_bucket(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    old = kb.create_method(conn, lid, name="Ancient Duo", confidence=0.8, group_score=1.0)
    fresh = kb.create_method(conn, lid, name="Fresh Duo", confidence=0.8, group_score=1.0)
    _claim(conn, lid, "method", old, 1)
    _claim(conn, lid, "method", fresh, 1)
    conn.execute(
        "UPDATE claims SET data_json = ? WHERE entity_type = 'method' AND entity_id = ?",
        (json.dumps({"name": "Ancient Duo", "before_league": True}), old),
    )
    conn.commit()
    run = start_run(conn, "forbiddenrites")
    md = build_report_md(conn, run)

    top = md[md.index("## Top group-play methods") : md.index("## Low evidence")]
    assert "Fresh Duo" in top and "Ancient Duo" not in top
    low = md[md.index("## Low evidence") : md.index("## Run stats")]
    assert "Ancient Duo" in low and "Fresh Duo" not in low


def test_nerfed_claims_count_like_older_content(conn: sqlite3.Connection) -> None:
    from poe2gp.research.report import _all_before_league

    lid = league_id(conn)
    gone = kb.create_method(conn, lid, name="Gone Duo", confidence=0.8, group_score=1.0)
    mixed = kb.create_method(conn, lid, name="Mixed Duo", confidence=0.8, group_score=1.0)
    for n in (1, 2):
        _claim(conn, lid, "method", gone, n)
    _claim(conn, lid, "method", mixed, 1)
    _claim(conn, lid, "method", mixed, 2)
    conn.execute("UPDATE claims SET data_json = ? WHERE entity_id = ?",
                 (json.dumps({"stance": "Nerfed"}), gone))  # fmt: skip
    conn.execute(
        "UPDATE claims SET data_json = ? WHERE entity_id = ? AND id = "
        "(SELECT MIN(id) FROM claims WHERE entity_id = ?)",
        (json.dumps({"stance": "outdated"}), mixed, mixed),
    )
    assert _all_before_league(conn, "method", {"id": gone}) is True
    assert _all_before_league(conn, "method", {"id": mixed}) is False


def test_html_does_not_linkify_untrusted_fields(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    evil = "[click](https://evil.example/x)"
    mid = kb.create_method(
        conn, lid, name="Duo " + evil, confidence=0.5, group_score=1.0,
        atlas_setup=evil, profit_claim=evil,
    )  # fmt: skip
    kb.set_method_roles(conn, mid, [{"role": "carry", "count": 1, "build_hint": evil}])
    sid = kb.upsert_source(conn, url="https://good.example/p", kind="reddit", title="T")
    kb.add_claim(conn, source_id=sid, league_id=lid, entity_type="method", entity_id=mid,
                 quote=evil, quote_verified=1.0)  # fmt: skip
    run = start_run(conn, "forbiddenrites")
    page = build_report_html(conn, run)
    assert "evil.example" in page  # shown as text...
    assert 'href="https://evil.example' not in page  # ...never as a link
    assert 'href="https://good.example/p"' in page  # our own source links still work


def test_emerging_needs_two_recent_verified_sources(conn: sqlite3.Connection) -> None:
    from datetime import UTC, datetime, timedelta

    lid = league_id(conn)
    fresh = (datetime.now(UTC) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    one = kb.create_method(conn, lid, name="One Source", confidence=0.5, group_score=1.0,
                           trend_score=2.33)  # fmt: skip
    two = kb.create_method(conn, lid, name="Two Sources", confidence=0.2, group_score=1.0,
                           trend_score=2.33)  # fmt: skip
    for mid, n in ((one, 1), (two, 2)):
        for i in range(n):
            sid = kb.upsert_source(conn, url=f"https://e/{mid}/{i}", kind="reddit",
                                   published_at=fresh)  # fmt: skip
            kb.add_claim(conn, source_id=sid, league_id=lid, entity_type="method", entity_id=mid,
                         quote="q", quote_verified=1.0)  # fmt: skip
    run = start_run(conn, "forbiddenrites")
    md = build_report_md(conn, run)
    emerging = md[md.index("## Emerging") : md.index("## Run stats")]
    assert "Two Sources" in emerging and "One Source" not in emerging


def test_run_stats_youtube_pass_line(conn: sqlite3.Connection) -> None:
    run = start_run(conn, "forbiddenrites")
    stats = {
        "queries": 7, "results": 20, "fetched": 5, "blocked": 1, "snippets": 0,
        "unchanged": 0, "docs_relevant": 3, "items": 2, "new_entities": 0,
        "updated_entities": 0, "llm_calls": 1, "claude_sessions": 0, "cost_usd": 0.0,
        "youtube_pass": {
            "queries": 2, "results": 4, "fetched": 2, "relevant": 1, "items": 1,
            "llm_calls": 1,
        },
    }  # fmt: skip
    conn.execute("UPDATE research_runs SET stats_json = ? WHERE id = ?", (json.dumps(stats), run))
    conn.commit()
    md = build_report_md(conn, run)
    assert "- YouTube pass: 2 queries, 2 fetched, 1 relevant, 1 items" in md
    # line sits right after the Fetched line
    assert md.index("- Fetched:") < md.index("- YouTube pass:") < md.index("- Relevant documents:")
    # and is absent when the pass did not run
    conn.execute(
        "UPDATE research_runs SET stats_json = ? WHERE id = ?",
        (json.dumps({k: v for k, v in stats.items() if k != "youtube_pass"}), run),
    )
    conn.commit()
    assert "- YouTube pass:" not in build_report_md(conn, run)
