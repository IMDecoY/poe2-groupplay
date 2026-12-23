from __future__ import annotations

import math
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from poe2gp import kb
from poe2gp.research import score as sc
from poe2gp.research.score import ClaimEvidence as C

from .helpers import league_id

AS_OF = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def days_ago(d: float) -> datetime:
    return AS_OF - timedelta(days=d)


def test_kind_weights() -> None:
    assert sc.KIND_WEIGHTS == {
        "youtube": 1.0, "bilibili": 1.0, "guide": 1.0, "pob": 1.0, "reddit": 0.8,
        "forum": 0.8, "tieba": 0.8, "wiki": 0.6, "ninja": 0.5, "other": 0.5,
    }  # fmt: skip
    assert sc.kind_weight("unheard-of") == 0.5 and sc.kind_weight(None) == 0.5
    for kind, w in sc.KIND_WEIGHTS.items():
        assert sc.evidence_score([C(1, kind, 1.0, AS_OF)], AS_OF) == pytest.approx(w)


def test_quote_factor() -> None:
    assert [sc.quote_factor(v) for v in (1.0, 0.5, 0.0)] == [1.0, 0.5, 0.25]
    ev = [sc.evidence_score([C(1, "youtube", v, AS_OF)], AS_OF) for v in (1.0, 0.5, 0.0)]
    assert ev == pytest.approx([1.0, 0.5, 0.25])


def test_recency_half_life() -> None:
    assert sc.recency(AS_OF, AS_OF) == 1.0
    assert sc.recency(days_ago(14), AS_OF) == pytest.approx(0.5)
    assert sc.recency(days_ago(28), AS_OF) == pytest.approx(0.25)
    assert sc.recency(AS_OF + timedelta(days=3), AS_OF) == 1.0  # future clamps to now
    assert sc.recency(None, AS_OF) == 0.5
    assert sc.evidence_score([C(1, "guide", 1.0, days_ago(14))], AS_OF) == pytest.approx(0.5)


def test_one_source_counts_once_per_entity() -> None:
    claims = [
        C(1, "reddit", 0.0, AS_OF),
        C(1, "reddit", 1.0, days_ago(14)),  # 0.8*1*0.5 = .4
        C(1, "reddit", 1.0, AS_OF),  # best: 0.8
        C(2, "youtube", 1.0, AS_OF),
    ]
    assert sc.evidence_score(claims, AS_OF) == pytest.approx(0.8 + 1.0)


def test_diversity_cap_and_confidence() -> None:
    assert [sc.diversity_cap(n) for n in (0, 1, 2, 3, 5)] == [0.0, 0.6, 0.85, 1.0, 1.0]
    assert sc.confidence(0.0, 3) == 0.0
    assert sc.confidence(3.0, 3) == pytest.approx(1 - math.exp(-1))
    assert sc.confidence(3.0, 1) == pytest.approx(0.6)  # min(raw .63, cap .6)
    assert sc.confidence(1.0, 1) == pytest.approx(1 - math.exp(-1 / 3))  # below the cap: raw
    assert sc.confidence(300.0, 2) == pytest.approx(0.85)
    many_reddit = [C(i, "reddit", 1.0, AS_OF) for i in range(30)]
    assert sc.score_entity(many_reddit, AS_OF).confidence == pytest.approx(0.6, abs=1e-3)
    mixed = [*many_reddit, C(100, "youtube", 1.0, AS_OF), C(101, "guide", 1.0, AS_OF)]
    assert sc.score_entity(mixed, AS_OF).confidence > 0.99


def test_trend() -> None:
    recent = [C(i, "reddit", 1.0, AS_OF - timedelta(hours=10 * i)) for i in range(3)]
    prior = [C(10 + i, "reddit", 1.0, AS_OF - timedelta(days=4 + i)) for i in range(2)]
    # 3 verified in the last 72 h, 2 in the 7 d before -> 3/2 * 7/3 = 3.5
    assert sc.trend_score([*recent, *prior], AS_OF) == pytest.approx(3.5)
    # nothing before -> divided by max(1, 0)
    assert sc.trend_score(recent, AS_OF) == pytest.approx(3 * 7 / 3)
    # unverified mentions and old ones do not count; same source counts once
    noisy = [
        C(1, "reddit", 0.0, AS_OF),
        C(2, "reddit", 0.5, AS_OF),
        C(3, "reddit", 1.0, days_ago(30)),
    ]
    assert sc.trend_score(noisy, AS_OF) == 0.0
    dup = [C(1, "reddit", 1.0, AS_OF), C(1, "reddit", 1.0, days_ago(0.5))]
    assert sc.trend_score(dup, AS_OF) == pytest.approx(7 / 3)
    assert sc.trend_score([], AS_OF) == 0.0


def test_as_of_resolution() -> None:
    newest = days_ago(3)
    times = [days_ago(10), newest]
    assert sc.resolve_as_of("current", "2026-01-01", times, AS_OF) == AS_OF
    assert sc.resolve_as_of("legacy", "2026-04-20T00:00:00Z", times, AS_OF) == datetime(
        2026, 4, 20, tzinfo=UTC
    )
    assert sc.resolve_as_of("legacy", None, times, AS_OF) == newest
    assert sc.resolve_as_of("legacy", None, [], AS_OF) == AS_OF
    assert sc.parse_ts("2026-04-20") == datetime(2026, 4, 20, tzinfo=UTC)
    assert sc.parse_ts("2026-04-20T10:00:00+02:00") == datetime(2026, 4, 20, 8, tzinfo=UTC)
    assert sc.parse_ts("garbage") is None and sc.parse_ts(None) is None


def test_rescore_league(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    s1 = kb.upsert_source(
        conn, url="https://a/1", kind="youtube", published_at="2026-06-01T00:00:00Z"
    )
    s2 = kb.upsert_source(
        conn, url="https://a/2", kind="reddit", published_at="2026-05-31T00:00:00Z"
    )
    s3 = kb.upsert_source(
        conn, url="https://a/3", kind="guide", published_at="2026-05-30T00:00:00Z"
    )
    m = kb.create_method(conn, lid, name="M")
    untouched = kb.create_method(conn, lid, name="No claims", confidence=0.7, created_by="user")
    seeded = kb.create_method(conn, lid, name="Seeded", confidence=0.9, created_by="seed")
    b = kb.create_build(conn, lid, name="B")
    f = kb.create_fact(conn, lid, topic="T", statement="S")
    for s in (s1, s2, s3):
        kb.add_claim(
            conn, source_id=s, league_id=lid, entity_type="method", entity_id=m, quote_verified=1.0
        )
    kb.add_claim(
        conn, source_id=s1, league_id=lid, entity_type="build", entity_id=b, quote_verified=0.0
    )
    kb.add_claim(
        conn, source_id=s1, league_id=lid, entity_type="mechanic", entity_id=f, quote_verified=1.0
    )
    kb.add_claim(
        conn,
        source_id=s2,
        league_id=lid,
        entity_type="method",
        entity_id=seeded,
        quote_verified=0.0,
    )

    n = sc.rescore_league(conn, lid, now=AS_OF)
    assert n == 4
    row = kb.get_method(conn, m)
    assert row["confidence"] > 0.5 and row["evidence_score"] > 2.5
    assert row["last_seen_at"] == "2026-06-01T00:00:00Z"
    assert row["trend_score"] > 0
    assert kb.get_method(conn, untouched)["confidence"] == 0.7  # no claims -> unchanged
    assert kb.get_method(conn, seeded)["confidence"] == 0.9  # seeds never lose confidence
    assert kb.get_build(conn, b)["confidence"] == pytest.approx(
        1 - math.exp(-(1.0 * 0.25 * sc.recency(sc.parse_ts("2026-06-01T00:00:00Z"), AS_OF)) / 3)
    )
    fact = conn.execute("SELECT confidence FROM mechanics_facts WHERE id = ?", (f,)).fetchone()
    assert fact["confidence"] > 0

    # legacy leagues score as of their end (so old evidence is not decayed to nothing)
    old = league_id(conn, "runesofaldur")
    so = kb.upsert_source(
        conn, url="https://old/1", kind="guide", published_at="2026-04-19T00:00:00Z"
    )
    mo = kb.create_method(conn, old, name="Old")
    kb.add_claim(
        conn, source_id=so, league_id=old, entity_type="method", entity_id=mo, quote_verified=1.0
    )
    sc.rescore_league(conn, old, now=AS_OF)
    # 100-day league -> half-life 50 d (not 14), measured from the league end
    assert kb.get_method(conn, mo)["evidence_score"] == pytest.approx(0.5 ** (1 / 50), abs=1e-3)


def test_half_life_days() -> None:
    assert sc.half_life_days("current", "2026-01-01", "2026-12-31") == 14.0
    assert sc.half_life_days("legacy", "2026-01-10", "2026-04-20") == 50.0
    assert sc.half_life_days("legacy", "2026-01-01", "2026-01-11") == 14.0  # short league: floor
    assert sc.half_life_days("legacy", None, "2026-04-20") == 14.0
    assert sc.half_life_days("legacy", "2026-01-10", None) == 14.0
    assert sc.recency(days_ago(50), AS_OF, 50.0) == pytest.approx(0.5)
    assert sc.evidence_score([C(1, "guide", 1.0, days_ago(25))], AS_OF, 50.0) == pytest.approx(
        0.5**0.5
    )


def test_legacy_recency_in_rescore(conn: sqlite3.Connection) -> None:
    old = league_id(conn, "runesofaldur")  # 2026-01-10 .. 2026-04-20 (100 days)
    m = kb.create_method(conn, old, name="Mid-league")
    s = kb.upsert_source(conn, url="https://m/1", kind="guide", published_at="2026-03-01T00:00:00Z")
    kb.add_claim(conn, source_id=s, league_id=old, entity_type="method", entity_id=m,
                 quote_verified=1.0)  # fmt: skip
    sc.rescore_league(conn, old, now=AS_OF)
    age = (datetime(2026, 4, 20, tzinfo=UTC) - datetime(2026, 3, 1, tzinfo=UTC)).days
    assert kb.get_method(conn, m)["evidence_score"] == pytest.approx(0.5 ** (age / 50), abs=1e-3)
    # the same claim in a current league decays with the 14-day half-life from now
    cur = league_id(conn)
    m2 = kb.create_method(conn, cur, name="Current")
    kb.add_claim(conn, source_id=s, league_id=cur, entity_type="method", entity_id=m2,
                 quote_verified=1.0)  # fmt: skip
    sc.rescore_league(conn, cur, now=AS_OF)
    age2 = (AS_OF - datetime(2026, 3, 1, tzinfo=UTC)).total_seconds() / 86400
    assert kb.get_method(conn, m2)["evidence_score"] == pytest.approx(0.5 ** (age2 / 14), abs=1e-6)


def test_focus_value_and_group_score() -> None:
    assert sc.focus_value("party", None) == 1.0
    assert sc.focus_value("mixed", None) == 0.6
    assert sc.focus_value("unknown", None) == 0.3 and sc.focus_value(None, None) == 0.3
    assert sc.focus_value("solo", None) == 0.0 and sc.focus_value("weird", None) == 0.3
    # a verified party quote counts fully regardless of the label; unverified/blocked does not
    # (except a "solo" label, which a verified quote does not override: solo mapping quotes)
    assert sc.focus_value("solo", 1.0) == 0.0
    assert sc.focus_value("solo", 0.5) == 0.0 and sc.focus_value("unknown", 1.0) == 1.0
    assert sc.focus_value("unknown", 0.0) == 0.3
    # party/mixed/unknown/None with a verified quote still count fully
    assert sc.focus_value("party", 1.0) == 1.0
    assert sc.focus_value("mixed", 0.99) == 1.0 and sc.focus_value(None, 1.0) == 1.0

    def c(sid: int, focus: float, kind: str = "youtube", verified: float = 1.0) -> C:
        return C(sid, kind, verified, AS_OF, focus)

    assert sc.group_score([], AS_OF) == 0.0
    assert sc.group_score([c(1, 1.0), c(2, 0.0)], AS_OF) == pytest.approx(0.5)
    # weighted: a youtube source (1.0) outweighs a reddit one (0.8)
    assert sc.group_score([c(1, 1.0), c(2, 0.0, "reddit")], AS_OF) == pytest.approx(1 / 1.8)
    # one source counts once (its best-focused claim), unverified claims weigh 0.25
    assert sc.group_score([c(1, 0.0), c(1, 1.0)], AS_OF) == 1.0
    assert sc.group_score([c(1, 1.0), c(2, 0.0, verified=0.0)], AS_OF) == pytest.approx(1 / 1.25)
    # no counted claim (all before-league / nerfed-outdated): fall back to ALL non-PoB claims
    party = C(1, "youtube", 1.0, AS_OF, 1.0, before_league=True)
    unknown = C(2, "youtube", 1.0, AS_OF, 0.3, stance="nerfed")
    pob = C(3, "pob", 1.0, AS_OF, 1.0, before_league=True)
    assert sc.group_score([party], AS_OF) == pytest.approx(1.0)
    assert sc.group_score([unknown], AS_OF) == pytest.approx(0.3)
    assert sc.group_score([party, pob], AS_OF) == pytest.approx(1.0)  # PoB never counts
    assert sc.group_score([pob], AS_OF) == pytest.approx(0.0)
    # a counted claim wins: no fallback when some claim counts (solo + before-league party)
    assert sc.group_score([c(1, 0.0), party], AS_OF) == pytest.approx(0.0)


def test_rescore_group_score(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    srcs = [
        kb.upsert_source(
            conn, url=f"https://g/{i}", kind="reddit", published_at="2026-06-01T00:00:00Z"
        )
        for i in range(3)
    ]
    party = kb.create_method(conn, lid, name="Party")
    solo = kb.create_method(conn, lid, name="Solo")
    # extractor put a solo-mapping quote in party_evidence_quote: label "solo" stays solo
    verified_party = kb.create_build(conn, lid, name="Solo label with verified quote")
    seeded = kb.create_method(conn, lid, name="Seeded", group_score=0.9, created_by="seed")
    for sid in srcs[:2]:
        kb.add_claim(conn, source_id=sid, league_id=lid, entity_type="method", entity_id=party,
                     quote_verified=1.0, data={"group_focus": "party"})  # fmt: skip
        kb.add_claim(conn, source_id=sid, league_id=lid, entity_type="method", entity_id=solo,
                     quote_verified=1.0, data={"group_focus": "solo"})  # fmt: skip
    kb.add_claim(conn, source_id=srcs[2], league_id=lid, entity_type="build",
                 entity_id=verified_party, quote_verified=1.0,
                 data={"group_focus": "solo", "party_evidence_verified": 1.0})  # fmt: skip
    kb.add_claim(conn, source_id=srcs[0], league_id=lid, entity_type="method", entity_id=seeded,
                 quote_verified=1.0, data={"group_focus": "solo"})  # fmt: skip
    sc.rescore_league(conn, lid, now=AS_OF)
    assert kb.get_method(conn, party)["group_score"] == pytest.approx(1.0)
    assert kb.get_method(conn, solo)["group_score"] == 0.0
    assert kb.get_build(conn, verified_party)["group_score"] == 0.0
    assert kb.get_method(conn, seeded)["group_score"] == 0.9  # seeds keep max(stored, computed)


def test_bilibili_repost_is_not_an_extra_kind(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    m = kb.create_method(conn, lid, name="Reposts")
    yt = kb.upsert_source(conn, url="https://www.youtube.com/watch?v=a", kind="youtube", title="YT")
    repost = kb.upsert_source(
        conn, url="https://www.bilibili.com/video/av1", kind="bilibili", title="【熟肉】POE2 party"
    )
    normal = kb.upsert_source(
        conn, url="https://www.bilibili.com/video/av2", kind="bilibili", title="原创新手攻略"
    )
    for sid in (yt, repost):
        kb.add_claim(conn, source_id=sid, league_id=lid, entity_type="method", entity_id=m,
                     quote="q", quote_verified=1.0)  # fmt: skip
    kinds = {c.kind for c in sc.load_claims(conn, lid)[("method", m)]}
    assert kinds == {"youtube"}
    # a normal bilibili title stays its own kind
    kb.add_claim(conn, source_id=normal, league_id=lid, entity_type="method", entity_id=m,
                 quote="q", quote_verified=1.0)  # fmt: skip
    kinds = {c.kind for c in sc.load_claims(conn, lid)[("method", m)]}
    assert kinds == {"youtube", "bilibili"}


def test_undated_claims_are_neutral_not_fresh(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    m = kb.create_method(conn, lid, name="Undated guide")
    for i in range(3):  # three undated sources created "now"
        sid = kb.upsert_source(conn, url=f"https://u/{i}", kind="guide", published_at=None)
        kb.add_claim(conn, source_id=sid, league_id=lid, entity_type="method", entity_id=m,
                     quote="q", quote_verified=1.0)  # fmt: skip
    claims = sc.load_claims(conn, lid)[("method", m)]
    assert all(c.at is None and c.created is not None for c in claims)
    sc.rescore_league(conn, lid, now=AS_OF)
    row = kb.get_method(conn, m)
    assert row["trend_score"] == 0  # never "emerging"
    assert row["evidence_score"] == pytest.approx(3 * 1.0 * 0.5)  # neutral recency 0.5
    assert row["last_seen_at"] is not None  # created_at only as the last_seen fallback


def test_recent_verified_sources_counts_dated_only(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    m = kb.create_method(conn, lid, name="Fresh")
    for i, pub in enumerate(("2026-05-31T20:00:00Z", "2026-05-31T22:00:00Z", None)):
        sid = kb.upsert_source(conn, url=f"https://f/{i}", kind="reddit", published_at=pub)
        kb.add_claim(conn, source_id=sid, league_id=lid, entity_type="method", entity_id=m,
                     quote="q", quote_verified=1.0)  # fmt: skip
    assert sc.recent_verified_sources(conn, lid, now=AS_OF)[("method", m)] == 2


def test_pob_kind_counts_as_evidence_but_not_group_focus() -> None:
    assert sc.kind_weight("pob") == 1.0
    pob = C(2, "pob", 1.0, AS_OF, sc.focus_value("unknown", None))
    party = C(1, "youtube", 1.0, AS_OF, 1.0)
    assert sc.group_score([party, pob], AS_OF) == 1.0  # a PoB says nothing about party play
    assert sc.group_score([pob], AS_OF) == 0.0
    base = sc.score_entity([party], AS_OF)
    both = sc.score_entity([party, pob], AS_OF)
    assert both.evidence_score > base.evidence_score and both.confidence > base.confidence


# --- evidence quality: PoB collapse (A5) and claim stance (A6) --------------------------------


def test_pobs_are_one_source_and_no_kind() -> None:
    pobs = [C(100 + i, "pob", 1.0, AS_OF) for i in range(6)]
    yt = C(1, "youtube", 1.0, AS_OF)
    assert sc.evidence_score([yt, *pobs], AS_OF) == pytest.approx(1.0 + sc.kind_weight("pob"))
    assert sc.evidence_score(pobs, AS_OF) == pytest.approx(sc.kind_weight("pob"))
    # no diversity kind from the PoBs: ten youtube sources + PoBs stay at the 1-kind cap
    many = [C(i, "youtube", 1.0, AS_OF) for i in range(10)]
    s = sc.score_entity([*many, *pobs], AS_OF)
    assert s.confidence == pytest.approx(sc.diversity_cap(1)) and s.evidence_score == (
        pytest.approx(11.0)
    )
    # PoBs never count toward group score either
    assert sc.group_score([*pobs, yt], AS_OF) == sc.group_score([yt], AS_OF)


def test_pob_only_entity_is_capped() -> None:
    pobs = [C(i, "pob", 1.0, AS_OF) for i in range(6)]
    s = sc.score_entity(pobs, AS_OF)
    assert 0.0 < s.confidence <= sc.POB_ONLY_CAP
    assert s.confidence == pytest.approx(1 - math.exp(-1 / sc.CONFIDENCE_SCALE))  # one PoB weight
    assert sc.score_entity([], AS_OF).confidence == 0.0
    # PoB-only with a nerfed text claim: still PoB-only
    nerfed = C(50, "youtube", 1.0, AS_OF, stance="nerfed")
    assert sc.score_entity([*pobs, nerfed], AS_OF).confidence <= sc.POB_ONLY_CAP


def test_negative_stance_is_excluded_like_before_league() -> None:
    neutral = [
        C(2, "reddit", 1.0, AS_OF, focus=1.0),
        C(3, "youtube", 1.0, days_ago(1), focus=0.6, stance="recommends"),
    ]
    bad = [
        C(1, "guide", 1.0, AS_OF, focus=1.0, stance="nerfed"),
        C(1, "guide", 1.0, days_ago(0.2), focus=1.0, stance="outdated"),
        C(1, "guide", 1.0, days_ago(0.3), focus=1.0, stance="nerfed"),
    ]
    alone = sc.score_entity(neutral, AS_OF)
    with_bad = sc.score_entity([*neutral, *bad], AS_OF)
    assert with_bad.evidence_score == pytest.approx(alone.evidence_score)
    assert with_bad.group_score == pytest.approx(alone.group_score)
    assert with_bad.trend_score == pytest.approx(alone.trend_score) and alone.trend_score > 0
    assert with_bad.confidence == pytest.approx(alone.confidence)
    # a negative claim of a third kind adds no diversity either
    assert sc.score_entity([C(2, "reddit", 1.0, AS_OF), *bad], AS_OF).confidence == pytest.approx(
        sc.score_entity([C(2, "reddit", 1.0, AS_OF)], AS_OF).confidence
    )


def test_load_claims_stance(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    b = kb.create_build(conn, lid, name="B")
    stances = {"a": None, "b": "Nerfed", "c": " outdated ", "d": "bogus", "e": "recommends"}
    for tag, stance in stances.items():
        s = kb.upsert_source(
            conn, url=f"https://st/{tag}", kind="reddit", published_at="2026-06-01T00:00:00Z"
        )
        kb.add_claim(
            conn,
            source_id=s,
            league_id=lid,
            entity_type="build",
            entity_id=b,
            quote_verified=1.0,
            data={"stance": stance} if stance is not None else {},
        )
    got = [c.stance for c in sc.load_claims(conn, lid)[("build", b)]]
    assert got == ["neutral", "nerfed", "outdated", "neutral", "recommends"]


def test_recent_verified_sources_skips_negative_stance(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    m = kb.create_method(conn, lid, name="M")
    for tag, stance in (("ok", "neutral"), ("bad", "nerfed")):
        s = kb.upsert_source(
            conn, url=f"https://rv/{tag}", kind="reddit", published_at="2026-06-01T00:00:00Z"
        )
        kb.add_claim(
            conn,
            source_id=s,
            league_id=lid,
            entity_type="method",
            entity_id=m,
            quote_verified=1.0,
            data={"stance": stance},
        )
    assert sc.recent_verified_sources(conn, lid, now=AS_OF)[("method", m)] == 1


def test_rescore_lowers_pob_only_research_build(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    b = kb.create_build(conn, lid, name="PoB only", created_by="research", confidence=0.69)
    gone = kb.create_build(
        conn, lid, name="Lost claims", created_by="research", confidence=0.4, evidence_score=2.0
    )
    seeded = kb.create_build(conn, lid, name="Seed", created_by="seed", confidence=0.8)
    for i in range(6):
        s = kb.upsert_source(
            conn, url=f"https://pobb.in/{i}", kind="pob", published_at="2026-06-01T00:00:00Z"
        )
        kb.add_claim(
            conn,
            source_id=s,
            league_id=lid,
            entity_type="build",
            entity_id=b,
            kind="pob",
            quote_verified=1.0,
        )
    sc.rescore_league(conn, lid, now=AS_OF)
    row = kb.get_build(conn, b)
    assert 0.0 < row["confidence"] <= sc.POB_ONLY_CAP
    # research rows whose claims were all deleted are reset; seed rows keep their stored value
    assert kb.get_build(conn, gone)["confidence"] == 0.0
    assert kb.get_build(conn, gone)["evidence_score"] == 0.0
    assert kb.get_build(conn, seeded)["confidence"] == 0.8


def test_rescore_no_claims_rules(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    locked = kb.create_build(
        conn, lid, name="Locked", created_by="research", locked=1, confidence=0.5
    )
    method = kb.create_method(
        conn, lid, name="Ghost", created_by="research", confidence=0.6, evidence_score=3.0
    )
    carry = kb.create_method(conn, lid, name="Carried", created_by="carry", confidence=0.6)
    sc.rescore_league(conn, lid, now=AS_OF)
    assert kb.get_build(conn, locked)["confidence"] == 0.5  # locked: untouched
    assert kb.get_method(conn, method)["confidence"] == 0.0
    assert kb.get_method(conn, method)["evidence_score"] == 0.0
    assert kb.get_method(conn, carry)["confidence"] == 0.6


def patched_league_id(conn: sqlite3.Connection) -> int:
    """A league with patch 1.0.0 (the fixture league is 0.5.0)."""
    conn.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, status) "
        "VALUES ('patched', 'Patched', '1.0.0', '2026-05-01T00:00:00Z', 'current')"
    )
    return int(conn.execute("SELECT id FROM leagues WHERE slug = 'patched'").fetchone()["id"])


def test_older_patch_claim_weighs_half() -> None:
    def w(older: bool) -> float:
        return sc.evidence_score([C(1, "guide", 1.0, AS_OF, older_patch=older)], AS_OF)

    assert sc.PREVIOUS_PATCH_FACTOR == 0.5
    assert w(True) == pytest.approx(0.5 * w(False))

    # group score uses the same factor
    def g(older: bool) -> float:
        return sc.group_score([C(1, "guide", 1.0, AS_OF, focus=0.6, older_patch=older)], AS_OF)

    assert g(True) == pytest.approx(g(False))  # weighted mean: the factor cancels out
    # a nerfed claim with an older patch still counts 0
    assert (
        sc.evidence_score([C(1, "guide", 1.0, AS_OF, stance="nerfed", older_patch=True)], AS_OF)
        == 0.0
    )


def test_older_patch_is_not_fresh_evidence() -> None:
    old = C(1, "guide", 1.0, days_ago(1), older_patch=True)
    fresh = C(1, "guide", 1.0, days_ago(1), older_patch=False)
    assert sc._recent_verified(old, days_ago(3), AS_OF) is False
    assert sc._recent_verified(fresh, days_ago(3), AS_OF) is True


def test_confirmed_old_claim_counts_at_half_weight() -> None:
    """D3: before_league_confirmed counts (unlike plain before_league) at half weight."""

    def w(**kw: object) -> float:
        return sc.evidence_score([C(1, "guide", 1.0, AS_OF, **kw)], AS_OF)  # type: ignore[arg-type]

    assert sc.CONFIRMED_OLD_FACTOR == 0.5
    assert w(before_league_confirmed=True) == pytest.approx(0.5 * w())
    # a plain before_league claim supports nothing at all
    assert w(before_league=True) == 0.0
    assert sc._counts(C(1, "guide", 1.0, AS_OF, before_league_confirmed=True)) is True
    assert sc._counts(C(1, "guide", 1.0, AS_OF, before_league=True)) is False

    # the fallback (only_counted=False) path applies the factor too
    def g(conf: bool) -> float:
        return sc.group_score(
            [C(1, "guide", 1.0, AS_OF, focus=0.6, before_league_confirmed=conf)], AS_OF
        )

    assert g(True) == pytest.approx(g(False))  # weighted mean: the factor cancels out
    assert (
        sc.evidence_score(
            [C(1, "guide", 1.0, AS_OF, stance="nerfed", before_league_confirmed=True)], AS_OF
        )
        == 0.0
    )


def test_confirmed_old_is_not_fresh_evidence() -> None:
    conf = C(1, "guide", 1.0, days_ago(1), before_league_confirmed=True)
    fresh = C(1, "guide", 1.0, days_ago(1))
    assert sc._recent_verified(conf, days_ago(3), AS_OF) is False
    assert sc._recent_verified(fresh, days_ago(3), AS_OF) is True


def test_load_claims_reads_before_league_confirmed(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    b = kb.create_build(conn, lid, name="B")
    for tag, data in (
        ("conf", {"before_league_confirmed": True}),
        ("plain", {"before_league": True}),
    ):
        s = kb.upsert_source(
            conn, url=f"https://lc/{tag}", kind="reddit", published_at="2026-06-01T00:00:00Z"
        )
        kb.add_claim(
            conn,
            source_id=s,
            league_id=lid,
            entity_type="build",
            entity_id=b,
            quote_verified=1.0,
            data=data,
        )
    url = {s["id"]: s["url"] for s in conn.execute("SELECT id, url FROM sources").fetchall()}
    got = {
        url[c.source_id]: (c.before_league, c.before_league_confirmed)
        for c in sc.load_claims(conn, lid)[("build", b)]
    }
    assert got == {"https://lc/conf": (False, True), "https://lc/plain": (True, False)}


def test_load_claims_sets_older_patch_from_data_json(conn: sqlite3.Connection) -> None:
    lid = patched_league_id(conn)
    b = kb.create_build(conn, lid, name="B")
    # tag -> league_or_patch in the claim data; expected older_patch in a 1.0.0 league
    cases = {
        "old": ("0.5", True),
        "patch": ("0.5.2", True),
        "same": ("1.0", False),
        "newer2": ("1.0.2", False),
        "newer": ("1.1", False),
        "none": (None, False),
        "junk": ("Forbidden Rites", False),
    }
    for tag, (lop, _) in cases.items():
        s = kb.upsert_source(
            conn, url=f"https://op/{tag}", kind="reddit", published_at="2026-06-01T00:00:00Z"
        )
        kb.add_claim(
            conn,
            source_id=s,
            league_id=lid,
            entity_type="build",
            entity_id=b,
            quote_verified=1.0,
            data={"league_or_patch": lop} if lop is not None else {},
        )
    url = {s["id"]: s["url"] for s in conn.execute("SELECT id, url FROM sources").fetchall()}
    got = {url[c.source_id]: c.older_patch for c in sc.load_claims(conn, lid)[("build", b)]}
    assert got == {f"https://op/{tag}": older for tag, (_, older) in cases.items()}


def test_older_patch_excluded_from_recent_verified_sources(conn: sqlite3.Connection) -> None:
    lid = patched_league_id(conn)
    b = kb.create_build(conn, lid, name="B")
    for tag, lop in (("old", "0.5"), ("fresh", "1.0")):
        s = kb.upsert_source(
            conn, url=f"https://rv2/{tag}", kind="reddit", published_at="2026-05-31T00:00:00Z"
        )
        kb.add_claim(
            conn,
            source_id=s,
            league_id=lid,
            entity_type="build",
            entity_id=b,
            quote_verified=1.0,
            data={"league_or_patch": lop},
        )
    assert sc.recent_verified_sources(conn, lid, now=AS_OF)[("build", b)] == 1
