from __future__ import annotations

import sqlite3

from poe2gp.research.rank import (
    _distinct_hits,
    is_public_url,
    mentions_other_league,
    other_league_names,
    rank_results,
    score_result,
)

from .helpers import league_id, make_result

OTHERS = ["Runes of Aldur"]


def test_other_league_names(conn: sqlite3.Connection) -> None:
    assert other_league_names(conn, league_id(conn)) == ["Runes of Aldur"]  # no Standard
    assert other_league_names(conn, league_id(conn, "runesofaldur")) == ["Forbidden Rites"]


def test_mentions_other_league() -> None:
    assert mentions_other_league("Runes of Aldur", "Forbidden Rites", OTHERS)
    assert not mentions_other_league(
        "Forbidden Rites and Runes of Aldur", "Forbidden Rites", OTHERS
    )
    assert not mentions_other_league("0.5", "Forbidden Rites", OTHERS)
    assert not mentions_other_league(None, "Forbidden Rites", OTHERS)


def test_rank_orders_and_filters() -> None:
    good = make_result("https://a/1", "Forbidden Rites 6-man party farm guide", "aurabot + culler")
    meh = make_result("https://a/2", "Atlas tree guide", "party sizes", published="2026-05-01")
    zero = make_result("https://a/3", "Crafting basics", "currency")
    old = make_result("https://a/4", "Runes of Aldur party farm", "group aurabot carry")
    both = make_result("https://a/5", "Runes of Aldur vs Forbidden Rites party farm", "")
    dupe = make_result(
        "https://a/1/", "Forbidden Rites 6-man party farm guide", "aurabot + culler + more"
    )
    ranked = rank_results([zero, meh, old, good, both, dupe], "Forbidden Rites", "0.5.0", OTHERS)
    urls = [r.result.url for r in ranked]
    assert urls[0] == "https://a/1" and urls[-1] == "https://a/3"
    assert "https://a/4" not in urls  # other league only -> dropped
    assert "https://a/5" in urls  # mentions ours as well -> kept
    assert len(urls) == len(set(urls)) == 4
    assert "more" in ranked[0].result.snippet  # richer duplicate snippet kept

    known = rank_results([good, meh], "Forbidden Rites", None, OTHERS, known_urls={"https://a/1"})
    assert known[0].result.url == "https://a/1"  # still first: only a small penalty
    assert score_result(good, "Forbidden Rites", None, OTHERS) > score_result(
        make_result("https://x", "6 man party", ""), "Forbidden Rites", None, OTHERS
    )


def test_is_public_url() -> None:
    assert is_public_url("https://www.reddit.com/r/x")
    for bad in (
        "http://127.0.0.1:8888/search",
        "http://localhost/x",
        "http://10.0.0.5/x",
        "http://192.168.1.2/",
        "http://100.100.100.100:3001/",
        "http://[::1]/",
        "http://localhost:11434/",
        "http://intranet/x",
        "file:///etc/passwd",
        "ftp://example.com/x",
        "javascript:alert(1)",
    ):
        assert not is_public_url(bad), bad


def test_traditional_chinese_curse_build_scores_above_unrelated() -> None:
    from poe2gp.research.types import SearchResult

    devilkat = SearchResult(
        url="https://www.devilcatpoe.com/builds/curse-support",
        title="0.5 母湯｜組隊詛咒師（時空幻術師／智勇軍師）",
        snippet="流亡黯道2 組隊 詛咒輔助",
        published_at=None,
        kind="guide",
        engine="bing",
    )
    box = SearchResult(
        url="https://shop.example.com/wraeclast-box",
        title="Conquerors of Wraeclast Mystery Box",
        snippet="Collectible mystery box for Path of Exile fans",
        published_at=None,
        kind="other",
        engine="bing",
    )
    assert score_result(devilkat, "Forbidden Rites", "0.5", OTHERS) > 0
    assert score_result(devilkat, "Forbidden Rites", "0.5", OTHERS) > score_result(
        box, "Forbidden Rites", "0.5", OTHERS
    )
    # 流亡黯道2 counts as PoE2
    assert score_result(devilkat, "Forbidden Rites", "0.5", OTHERS) >= 1.0


def test_english_curse_build_gets_keyword_hits() -> None:
    from poe2gp.research.types import SearchResult

    pob = SearchResult(
        url="https://pobb.in/abc123",
        title="Level 96 Hybrid Blasphemy Ritualist",
        snippet="pobb.in curse banner party support build for 0.5",
        published_at=None,
        kind="pobb",
        engine="bing",
    )
    assert score_result(pob, "Forbidden Rites", "0.5", OTHERS) > 0
    # distinct keyword hits: blasphemy, curse, banner, party, support
    assert _distinct_hits("Hybrid Blasphemy Ritualist") >= 1
    assert _distinct_hits(pob.snippet or "") >= 3


def test_chinese_group_play_results_rank_above_unrelated_chinese_pages() -> None:
    from poe2gp.research.rank import score_result
    from poe2gp.research.types import SearchResult

    good = SearchResult(
        url="https://www.bilibili.com/video/BV1a",
        title="流放之路2 0.5 组队刷图 打宝团 收益实测",
        snippet="四人组队光环辅助，稀有度三百",
        published_at=None,
        kind="bilibili",
        engine="bing",
    )
    junk = SearchResult(
        url="https://c61.oversea.cnki.net/",
        title="CNKI - 中国知网",
        snippet="学术期刊",
        published_at=None,
        kind="other",
        engine="bing",
    )
    assert (
        score_result(good, "Forbidden Rites", "0.5", [])
        > score_result(junk, "Forbidden Rites", "0.5", []) + 5
    )
