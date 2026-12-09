from __future__ import annotations

import sqlite3

from poe2gp import kb
from poe2gp.research import plan as plan_mod
from poe2gp.research.errors import ExtractionError
from poe2gp.research.plan import (
    CHINESE,
    CN_SITES,
    CN_TOPICS,
    GENERAL,
    REDDIT,
    VIDEOS,
    YOUTUBE,
    PlannedQuery,
    expand_queries,
    kb_snapshot,
    plan_queries,
    plan_window_queries,
)

from .helpers import FakeLlm, league_id

CURRENT = {
    "name": "Forbidden Rites",
    "patch": "0.5.0",
    "start_at": "2026-05-01",
    "status": "current",
}
SNAP = {
    "methods": ["Ritualist Aurabot Duo", "Breach Carry", "Third", "Fourth", "Fifth", "Sixth"],
    "builds": ["Blood Witch Lich"],
    "unverified_topics": ["Rarity in party"],
}


def test_plan() -> None:
    queries = plan_queries(CURRENT, SNAP, 200, mode="normal")
    texts = [q.text.casefold() for q in queries]
    assert len(queries) == len({(q.source, q.text.casefold()) for q in queries})
    # league name + template topics
    for topic in (
        "group play farming",
        "party farm strategy",
        "6 man party",
        "duo farm",
        "trio farm",
        "aurabot",
        "rarity culler",
        "carry juiced maps",
        "support build party",
        "party loot quantity rarity",
        "best group farm",
    ):
        assert any("forbidden rites" in t and topic in t for t in texts), topic
    # per-mechanic queries, site variants, patch-only variant
    for mech in (
        "breach",
        "delirium",
        "ritual",
        "expedition",
        "abyss",
        "essence",
        "simulacrum",
        "vaal temple",
        "pinnacle boss carry",
    ):
        assert any(mech in t and "party farm" in t for t in texts), mech
    for site in (
        "pathofexile.com/forum",
        "maxroll.gg",
        "mobalytics.gg",
        "boostmatch.gg",
        "poe2db.tw",
    ):
        assert any(t.startswith(f"site:{site}") for t in texts), site
    assert any("0.5 patch" in t and "forbidden rites" not in t for t in texts)
    # KB re-check queries: top 5 methods, builds, unverified topics
    assert any("ritualist aurabot duo party" in t for t in texts)
    assert any("fifth party" in t for t in texts)
    assert not any("sixth" in t for t in texts)
    assert any("blood witch lich build party" in t for t in texts)
    assert any("rarity in party" in t for t in texts)
    # every source is used; reddit uses short terms
    assert {q.source for q in queries} == {GENERAL, VIDEOS, YOUTUBE, REDDIT, CHINESE}
    reddit = {q.text for q in queries if q.source == REDDIT}
    assert {"party", "group play", "aurabot", "culler", "duo", "6 man"} <= reddit
    # Chinese family: plain + site-scoped queries, patch number appended
    chinese = {q.text: q for q in queries if q.source == CHINESE}
    assert chinese
    for t in CN_TOPICS:
        assert any("流放之路2" in text and t in text for text in chinese)
    for s in CN_SITES:
        assert any(text.startswith(f"site:{s} 流放之路2") for text in chinese), s
    for text, q in chinese.items():
        assert "0.5" in text
        assert q.category == "chinese"


def test_plan_truncation_keeps_diversity() -> None:
    queries = plan_queries(CURRENT, SNAP, 12, mode="normal")
    assert len(queries) == 12
    cats = {q.category for q in queries}
    assert {"template", "site", "mechanic", "recheck", "patch"} <= cats
    assert len(plan_queries(CURRENT, SNAP, 0, mode="normal")) == 0


def test_plan_dedupes_case_insensitively() -> None:
    snap = {"methods": ["Breach Carry", "breach carry", "BREACH CARRY"], "builds": []}
    extra = [PlannedQuery("POE2 FORBIDDEN RITES GROUP PLAY FARMING", GENERAL, "llm")]
    queries = plan_queries(CURRENT, snap, 300, mode="normal", extra=extra)
    keys = [(q.source, q.text.casefold()) for q in queries]
    assert len(keys) == len(set(keys))
    assert (
        sum(
            1
            for q in queries
            if q.category == "recheck"
            and q.source == GENERAL
            and "breach carry" in q.text.casefold()
        )
        == 1
    )


def test_plan_legacy_adds_date_window() -> None:
    legacy = {
        "name": "Runes of Aldur",
        "patch": "0.4.0",
        "start_at": "2026-01-10",
        "status": "legacy",
    }
    queries = plan_queries(legacy, None, 300, mode="normal")
    # every query carries the league start year as a date hint, except short reddit terms
    # Chinese titles rarely carry a year, so Chinese queries get the patch but no year hint
    assert all("2026" in q.text for q in queries if q.source not in (REDDIT, CHINESE))
    assert any("流放之路2" in q.text and "0.4" in q.text for q in queries if q.source == CHINESE)
    assert not any("2026" in q.text for q in queries if q.source == CHINESE)
    assert all(q.time_range == "year" for q in queries if q.source == REDDIT)
    assert all(
        "Runes of Aldur" in q.text or q.source == REDDIT or q.source == CHINESE or "patch" in q.text
        for q in queries
    )
    backtest = plan_queries(CURRENT, None, 300, mode="backtest")
    assert any("2026" in q.text for q in backtest)


def test_kb_snapshot_and_expansion(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    kb.create_method(conn, lid, name="Low", confidence=0.1)
    kb.create_method(conn, lid, name="High", confidence=0.9)
    kb.create_fact(conn, lid, topic="Presence stacking", statement="x")
    kb.create_fact(conn, lid, topic="Known", statement="y", status="verified")
    snap = kb_snapshot(conn, lid)
    assert snap["methods"] == ["High", "Low"]
    assert snap["unverified_topics"] == ["Presence stacking"]

    llm = FakeLlm(
        lambda cls, user: cls(
            queries=["  tri-flex  offering party ", "tri-flex offering party", "x" * 400]
            + [f"q{i}" for i in range(20)]
        )
    )
    extra = expand_queries(llm, "Forbidden Rites", snap)
    assert len(extra) == 10 and all(q.source == GENERAL and q.category == "llm" for q in extra)
    assert extra[0].text == "tri-flex offering party"
    assert all(len(q.text) <= plan_mod._MAX_QUERY_LEN for q in extra)

    failing = FakeLlm(lambda cls, user: ExtractionError("bad json"))
    assert expand_queries(failing, "Forbidden Rites", snap) == []


def test_plan_skips_chinese_when_disabled() -> None:
    off = plan_queries(CURRENT, None, 300, chinese=False)
    assert off and all(q.source != CHINESE for q in off)
    assert any(q.source == CHINESE for q in plan_queries(CURRENT, None, 300))
    window = plan_window_queries(CURRENT, "week-1", 300, chinese=False)
    assert window and all(q.source != CHINESE for q in window)


def test_chinese_family_has_unique_site_queries() -> None:
    cn = [q.text for q in plan_queries(CURRENT, None, 300) if q.source == CHINESE]
    assert len(cn) == len(set(cn))
    assert sum("site:bilibili.com" in t for t in cn) == 3
    assert sum("site:tieba.baidu.com" in t for t in cn) == 3
    assert "site:" in cn[1] and "site:" in cn[2]  # site queries come early
