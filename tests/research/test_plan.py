from __future__ import annotations

import sqlite3

from poe2gp import kb
from poe2gp.config import load_settings
from poe2gp.research import plan as plan_mod
from poe2gp.research.errors import ExtractionError
from poe2gp.research.plan import (
    CHINESE,
    CN_SITES,
    CN_TOPICS,
    CN_TW_SITES,
    CN_TW_TOPICS,
    DEFINING_TOPICS,
    FARM_CN_TOPICS,
    FARM_TOPICS,
    GENERAL,
    MECHANICS,
    REDDIT,
    VIDEOS,
    YOUTUBE,
    PlannedQuery,
    expand_queries,
    kb_snapshot,
    plan_general_queries,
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
        "pinnacle boss party",
    ):
        assert any(mech in t and "party farm" in t for t in texts), mech
    for site in (
        "pathofexile.com/forum",
        "maxroll.gg",
        "mobalytics.gg",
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
    # every Simplified topic gets all three CN sites; every TW topic the Bahamut forum
    assert sum("site:bilibili.com" in t for t in cn) == len(CN_TOPICS)
    assert sum("site:tieba.baidu.com" in t for t in cn) == len(CN_TOPICS)
    assert sum("site:forum.gamer.com.tw" in t for t in cn) == len(CN_TW_TOPICS)
    # the plain queries all come first, the site: variants start right after them
    plain = len(CN_TOPICS) + len(CN_TW_TOPICS)
    assert "site:" not in "".join(cn[:plain]) and "site:" in cn[plain]


def test_plan_no_service_queries() -> None:
    """C5: no query may mention leeching, boosting or a 'carry service'."""
    queries = plan_queries(CURRENT, SNAP, 300, mode="normal")
    assert queries
    bad = ("leech", "boost", "boostmatch", "carry service")
    texts = [q.text.casefold() for q in queries]
    for word in bad:
        assert not any(word in t for t in texts), word
    # review R1: KB snapshot method names can bring service words into the recheck queries
    snap = {
        "methods": ["XP leech train", "Carry Service Rush", "Boosted Maps", *SNAP["methods"]],
        "builds": list(SNAP["builds"]),
        "unverified_topics": list(SNAP["unverified_topics"]),
    }
    texts = [q.text.casefold() for q in plan_queries(CURRENT, snap, 300, mode="normal")]
    assert texts
    for word in bad:
        assert not any(word in t for t in texts), word


CURSE_TERMS = ("curse bot", "cursebot", "curse support blasphemy", "whispers of doom curse")


def _curse_in(queries: list, source: str) -> bool:
    return any(
        term in q.text.casefold() for q in queries if q.source == source for term in CURSE_TERMS
    )


def test_curse_bot_queries_in_general_video_reddit_chinese_families() -> None:
    queries = plan_queries(CURRENT, SNAP, 300, mode="normal")
    assert _curse_in(queries, GENERAL)
    assert _curse_in(queries, VIDEOS)
    assert _curse_in(queries, YOUTUBE)
    assert _curse_in(queries, REDDIT)
    cn = [q.text.casefold() for q in queries if q.source == CHINESE]
    assert any("诅咒辅助" in t or "詛咒輔助" in t for t in cn)


def test_chinese_family_traditional_topics_run_plain_and_on_gamer() -> None:
    qs = [q for q in plan_queries(CURRENT, None, 300) if q.source == CHINESE]
    cn = [q.text for q in qs]
    for t in CN_TW_TOPICS:
        body = plan_mod._tw_topic(t)
        assert f"{body} 0.5" in cn  # plain Traditional-Chinese query
        assert any(text.startswith(f"site:forum.gamer.com.tw {body}") for text in cn), body
    # Simplified topics never run against the TW forum; Traditional ones never against CN sites
    for s in CN_TW_SITES:
        assert all("流亡黯道2" in text for text in cn if f"site:{s}" in text), s
    for s in CN_SITES:
        assert all("流放之路2" in text for text in cn if text.startswith(f"site:{s}")), s
    assert all(q.category == "chinese" for q in qs)


def test_capped_run_keeps_curse_and_traditional_queries() -> None:
    """Cap 40 with an empty snapshot: the few chinese slots go to the support topics first
    (curse-CN, curse-TW, aura-CN, aura-TW) and 'curse bot' survives in general/video/youtube."""
    queries = plan_queries(CURRENT, {}, 40, mode="normal")
    assert len(queries) == 40
    cn = [q.text for q in queries if q.source == CHINESE]
    assert any("诅咒辅助 亵渎 组队" in t for t in cn)  # Simplified curse query
    assert any("流亡黯道2 詛咒輔助 褻瀆 組隊" in t for t in cn)  # Traditional curse query
    for src in (GENERAL, VIDEOS, YOUTUBE):
        assert any("curse bot" in q.text.casefold() for q in queries if q.source == src), src


# --- general (solo or party) farm-strategy queries (spec D3, A4) ---------------------------

LEGACY = {
    "name": "Runes of Aldur",
    "patch": "0.4.0",
    "start_at": "2026-01-10",
    "status": "legacy",
}


def test_plan_general_queries() -> None:
    queries = plan_general_queries(CURRENT, 300)
    assert queries
    assert all(q.category == "farm" for q in queries)
    texts = [q.text for q in queries]
    # same query text as plan_queries: "poe2 <league> <topic>"
    assert "poe2 Forbidden Rites atlas strategy" in texts
    assert all(f"poe2 Forbidden Rites {t}" in texts for t in FARM_TOPICS)
    # one query per mechanic
    assert all(
        any(f"poe2 Forbidden Rites {m} farming strategy" == t for t in texts) for m in MECHANICS
    )
    # youtube family
    assert any(q.source == YOUTUBE and q.text.endswith("farming strategy") for q in queries)
    # chinese family carries the patch short, like plan_queries' chinese queries
    assert "流放之路2 搬砖 攻略 0.5" in texts
    keys = [(q.source, q.text.casefold()) for q in queries]
    assert len(keys) == len(set(keys))


def test_plan_general_queries_capped() -> None:
    assert plan_general_queries(CURRENT, 0) == []
    assert plan_general_queries(CURRENT, -3) == []
    capped = plan_general_queries(CURRENT, 5)
    assert len(capped) == 5
    assert all(q.category == "farm" for q in capped)


def test_plan_general_queries_tablets_survive_default_budget() -> None:
    # A7/D6: with the default research_general_queries (12) budget, the interleaved families
    # only reach the head of FARM_TOPICS - at least two tablet queries must survive there.
    assert load_settings({"POE2GP_SECRET_KEY": "k" * 32}).research_general_queries == 12
    queries = plan_general_queries(CURRENT, 12)
    texts = [q.text for q in queries]
    assert "poe2 Forbidden Rites tablet setup" in texts
    assert "poe2 Forbidden Rites best tablet mods" in texts
    # the CN tablet topic sits at the head of FARM_CN_TOPICS, so it is always queried (chinese on)
    assert FARM_CN_TOPICS[0] == "流放之路2 石板 词缀 配置"
    assert "流放之路2 石板 词缀 配置 0.5" in texts


def test_plan_general_queries_no_chinese_when_disabled() -> None:
    off = plan_general_queries(CURRENT, 300, chinese=False)
    assert off
    assert all(q.source != CHINESE for q in off)
    assert not any("流放之路2" in q.text or "流亡黯道2" in q.text for q in off)
    assert any(q.source == CHINESE for q in plan_general_queries(CURRENT, 300))


def test_plan_general_queries_legacy_adds_year() -> None:
    queries = plan_general_queries(LEGACY, 300)
    # every query carries the league start year except the chinese ones (patch, no year)
    assert all("2026" in q.text for q in queries if q.source != CHINESE)
    assert "poe2 Runes of Aldur atlas strategy 2026" in [q.text for q in queries]
    assert not any("2026" in q.text for q in queries if q.source == CHINESE)
    assert any(q.text.endswith(" 0.4") for q in queries if q.source == CHINESE)


def test_plan_general_queries_no_service_words() -> None:
    queries = plan_general_queries(CURRENT, 300)
    bad = ("leech", "boost", "boostmatch", "carry service")
    assert all(not any(w in q.text.casefold() for w in bad) for q in queries)


def test_general_research_settings() -> None:
    env = {"POE2GP_SECRET_KEY": "k" * 32}
    s = load_settings(env)
    assert (s.research_general_queries, s.research_general_fetches) == (12, 24)
    s2 = load_settings(
        {**env, "POE2GP_RESEARCH_GENERAL_QUERIES": "5", "POE2GP_RESEARCH_GENERAL_FETCHES": "7"}
    )
    assert (s2.research_general_queries, s2.research_general_fetches) == (5, 7)


def test_video_queries_also_lead_with_the_patch():
    """Videos titled by version ("Party Builds for POE2 1.0") need patch-led queries."""
    lg = {
        "name": "Conquerors of Wraeclast",
        "patch": "1.0",
        "start_at": "2026-12-11T00:00:00Z",
        "status": "current",
    }
    texts = {(x.source, x.text) for x in plan_mod.plan_queries(lg, {}, 400)}
    assert (plan_mod.YOUTUBE, "poe2 1.0 party builds") in texts
    assert (plan_mod.VIDEOS, "poe2 1.0 party builds") in texts


def test_no_patch_led_video_queries_without_a_patch():
    lg = {"name": "Standard", "patch": None, "start_at": None, "status": "current"}
    assert not any(x.category == "video-patch" for x in plan_mod.plan_queries(lg, {}, 400))


# --- league-defining mechanics (D2) ----------------------------------------------------------


def test_defining_family_covers_all_topics_on_every_web_source() -> None:
    queries = plan_queries(CURRENT, {}, 400, mode="normal")
    texts = {(q.source, q.text) for q in queries if q.category == "defining"}
    for t in DEFINING_TOPICS:
        assert (YOUTUBE, f"poe2 Forbidden Rites {t}") in texts, t
        assert (VIDEOS, f"poe2 Forbidden Rites {t}") in texts, t
        assert (GENERAL, f"poe2 Forbidden Rites {t}") in texts, t


def test_defining_family_legacy_league_adds_year() -> None:
    queries = plan_queries(LEGACY, {}, 400, mode="normal")
    defining = [q for q in queries if q.category == "defining"]
    assert defining
    # legacy pattern: league name + start year as date hint on every query
    assert all("Runes of Aldur" in q.text and "2026" in q.text for q in defining)


def test_chinese_topics_include_resistance_shred() -> None:
    cn = [q.text for q in plan_queries(CURRENT, {}, 400) if q.source == CHINESE]
    assert any("负抗 辅助" in t for t in cn)
    assert any("抗性 削减 辅助" in t for t in cn)
