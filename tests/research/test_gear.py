from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from poe2gp import kb
from poe2gp.research import gear
from poe2gp.research import pob as pob_mod
from poe2gp.research.gear import enrich_builds, major_minor, match_pob
from poe2gp.research.pipeline import execute_run, start_run
from poe2gp.research.pob import PobBuild, PobGemGroup, PobItem
from poe2gp.research.schemas import DocExtraction

from .helpers import (
    LEGACY,
    NOW,
    FakeFetcher,
    FakeLlm,
    FakeSearch,
    league_id,
    make_deps,
    make_doc,
    make_result,
    settings,
)

TITLE = "Level 90 Whirling Slash Ritualist [PoE 2]"
FIXTURE = Path(__file__).parent.parent / "fixtures" / "pob_ritualist.txt"


def _code(tag: str) -> str:
    return "eN" + (tag * 300)[:300]


def _url(tag: str) -> str:
    return f"https://pobb.in/{tag * 6}"


def _item(name: str, rarity: str = "unique", slot: str = "Amulet") -> PobItem:
    return PobItem(
        name=name,
        base_type="Base of " + name,
        rarity=rarity,
        slot=slot,
        implicits=("+5 implicit",),
        explicits=(f"{name} explicit 1", f"{name} explicit 2"),
    )


def _pob(*items: PobItem, **kw: object) -> PobBuild:
    base = PobBuild(
        class_name="Huntress",
        ascendancy="Ritualist",
        level=90,
        game_version="0.2",
        main_skill="Whirling Slash",
        items=tuple(items),
        skill_groups=(
            PobGemGroup("Weapon 1", True, ("Whirling Slash", "Fortify")),
            PobGemGroup("Body Armour", True, ("Hatred", "Precision")),
            PobGemGroup("Helmet", False, ("Disabled Skill",)),
        ),
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def _page(tag: str, title: str = TITLE) -> tuple[str, object]:
    text = f"{title}\nLife: 2,251 | DPS: 33,593\nPath of Building code:\n{_code(tag)}"
    return _url(tag), make_doc(_url(tag), text, kind="pob", title=title)


class _RecentSearch(FakeSearch):
    """Records every (query, time_range) call; results per time range can be overridden."""

    def __init__(self, results: list | None = None, by_range: dict | None = None) -> None:
        super().__init__(results)
        self.calls: list[tuple[str, str | None]] = []
        self.by_range: dict = by_range or {}

    def search(self, query: str, *, limit: int = 10, time_range: str | None = None) -> list:
        self.queries.append(query)
        self.calls.append((query, time_range))
        results = self.by_range.get(time_range, self.results)
        return list(results[:limit])


class Env:
    def __init__(self, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
        self.search_factory: Callable[[list], FakeSearch] = FakeSearch
        self.conn = conn
        self.lid = league_id(conn)
        conn.execute("UPDATE leagues SET patch = '0.2' WHERE id = ?", (self.lid,))
        self.pobs: dict[str, PobBuild] = {}
        self.docs: dict[str, object] = {}
        self.hits: list = []
        monkeypatch.setattr(pob_mod, "decode", self._decode, raising=False)

    def _decode(self, code: str) -> PobBuild:
        if code[2:3] not in self.pobs:
            raise pob_mod.PobError("unknown code")
        return self.pobs[code[2:3]]

    def add_pob(self, tag: str, build: PobBuild, *, listed: bool = True, title: str = TITLE) -> str:
        url, doc = _page(tag, title)
        self.pobs[tag] = build
        self.docs[url] = doc
        if listed:
            self.hits.append(make_result(url, title))
        return url

    def build(self, **kw: object) -> int:
        fields = {
            "name": "Ritualist Whirler",
            "class_name": "Huntress",
            "ascendancy": "Ritualist",
            "confidence": 0.8,
            "status": "active",
        }
        fields.update(kw)
        bid = kb.create_build(self.conn, self.lid, **fields)
        kb.add_build_skills(self.conn, bid, [{"skill_name": "Whirling Slash"}])
        return bid

    def run(self, build_ids=None, *, llm=None, **settings_kw):
        self.search = self.search_factory(self.hits)
        self.fetcher = FakeFetcher(self.docs)  # type: ignore[arg-type]
        deps = make_deps({"searxng-general": self.search}, self.fetcher, llm)
        return enrich_builds(self.conn, deps, settings(**settings_kw), self.lid, build_ids, now=NOW)


@pytest.fixture
def env(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(conn, monkeypatch)


def _items(conn: sqlite3.Connection, bid: int) -> dict[str, sqlite3.Row]:
    return {
        r["item_name"]: r
        for r in conn.execute("SELECT * FROM build_items WHERE build_id = ?", (bid,))
    }


def test_match_and_aggregate(env: Env) -> None:
    ring = _item("Doom Loop", "rare", "Ring 1")
    hh = _item("Headhunter", slot="Belt")
    ast = _item("Astramentis")
    env.add_pob("a", _pob(hh, ring, ast))
    env.add_pob("b", _pob(hh, ast))
    env.add_pob("c", _pob(hh, _item("Magic Thing", "magic")))
    bid = env.build()
    s = env.run()
    assert s.status == "done" and s.builds == 1 and s.pobs_matched == 3
    items = _items(env.conn, bid)
    assert set(items) == {"Headhunter", "Astramentis", "Doom Loop"}  # magic items are ignored
    assert (items["Headhunter"]["seen_in"], items["Headhunter"]["priority"]) == (3, "core")
    assert (items["Astramentis"]["seen_in"], items["Astramentis"]["priority"]) == (2, "core")
    assert (items["Doom Loop"]["seen_in"], items["Doom Loop"]["priority"]) == (1, "optional")
    assert items["Doom Loop"]["kind"] == "rare" and items["Headhunter"]["kind"] == "unique"
    hh_row = items["Headhunter"]
    assert (hh_row["source"], hh_row["slot"], hh_row["base_type"]) == (
        "pob",
        "Belt",
        "Base of Headhunter",
    )
    assert json.loads(hh_row["mods_json"]) == {
        "implicits": ["+5 implicit"],
        "explicits": ["Headhunter explicit 1", "Headhunter explicit 2"],
    }
    build = kb.get_build(env.conn, bid)
    assert build["pob_count"] == 3 and build["gear_checked_at"] == "2026-06-01T12:00:00Z"
    assert build["pob_url"] == _url("a")
    skills = {s["skill_name"]: s for s in build["skills"]}
    assert set(skills) == {"Whirling Slash", "Hatred"}  # disabled group ignored, existing kept
    assert json.loads(skills["Hatred"]["supports_json"]) == ["Precision"]
    claims = [c for c in kb.claims_for(env.conn, "build", bid) if c["source_kind"] == "pob"]
    assert len(claims) == 3
    assert all(c["quote_verified"] == 1.0 and c["quote"] == TITLE for c in claims)
    kinds = {r["kind"] for r in env.conn.execute("SELECT kind FROM sources")}
    assert kinds == {"pob"}


def test_second_pass_adds_no_rows(env: Env) -> None:
    env.add_pob("a", _pob(_item("Headhunter")))
    env.add_pob("b", _pob(_item("Headhunter"), _item("Astramentis")))
    bid = env.build()
    env.run()
    before = _items(env.conn, bid)
    n_claims = env.conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0]
    n_sources = env.conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
    n_skills = env.conn.execute("SELECT COUNT(*) FROM build_skills").fetchone()[0]
    s = env.run([bid])  # explicit ids ignore the 24 h window
    assert s.builds == 1
    after = _items(env.conn, bid)
    assert {k: v["id"] for k, v in before.items()} == {k: v["id"] for k, v in after.items()}
    assert env.conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == n_claims
    assert env.conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == n_sources
    assert env.conn.execute("SELECT COUNT(*) FROM build_skills").fetchone()[0] == n_skills
    assert kb.get_build(env.conn, bid)["pob_count"] == 2


def test_existing_items_updated_in_place_and_gear_kept(env: Env) -> None:
    env.add_pob("a", _pob(_item("Headhunter", slot="Belt")))
    bid = env.build()
    kb.add_build_items(env.conn, bid, [{"item_name": "headhunter", "kind": "unique"}])
    row = env.conn.execute("SELECT id FROM build_items").fetchone()
    env.conn.execute("INSERT INTO users (id, username, pw_hash) VALUES (1, 'u', 'x')")
    env.conn.execute(
        "INSERT INTO characters (id, user_id, league_id, name, build_id) VALUES (1, 1, ?, 'C', ?)",
        (env.lid, bid),
    )
    env.conn.execute(
        "INSERT INTO character_gear (character_id, build_item_id, have) VALUES (1, ?, 1)",
        (row["id"],),
    )
    env.run()
    rows = env.conn.execute("SELECT * FROM build_items").fetchall()
    assert len(rows) == 1 and rows[0]["id"] == row["id"]
    assert rows[0]["source"] == "research"  # provenance kept, data enriched
    assert rows[0]["slot"] == "Belt" and rows[0]["seen_in"] == 1 and rows[0]["mods_json"]
    assert env.conn.execute("SELECT have FROM character_gear").fetchone()["have"] == 1


@pytest.mark.parametrize(
    "variant",
    [
        {"ascendancy": "Deadeye"},
        {"game_version": "0.1"},
        {"skill_groups": (PobGemGroup(None, True, ("Other Skill",)),)},
        {"skill_groups": (PobGemGroup(None, False, ("Whirling Slash",)),)},  # disabled group
    ],
)
def test_no_match(env: Env, variant: dict) -> None:
    env.add_pob("a", _pob(_item("Headhunter"), **variant))
    bid = env.build()
    s = env.run()
    assert s.pobs_seen == 1 and s.pobs_matched == 0
    assert _items(env.conn, bid) == {}
    assert not [c for c in kb.claims_for(env.conn, "build", bid)]
    build = kb.get_build(env.conn, bid)
    assert build["pob_count"] == 0 and build["pob_url"] is None
    assert build["gear_checked_at"] is not None  # checked, nothing found: wait 24 h
    # the page itself is still recorded as a source
    assert env.conn.execute("SELECT COUNT(*) FROM sources WHERE kind = 'pob'").fetchone()[0] == 1


def test_class_match_when_build_has_no_ascendancy(env: Env) -> None:
    env.add_pob("a", _pob(_item("Headhunter")))
    env.add_pob("b", _pob(_item("Other"), class_name="Witch"), listed=True)
    bid = env.build(ascendancy=None)
    env.run()
    assert set(_items(env.conn, bid)) == {"Headhunter"}
    build = kb.get_build(env.conn, bid)
    assert build["ascendancy"] == "Ritualist"  # empty field filled from the matched PoB
    assert build["pob_count"] == 1


def test_empty_fields_filled_from_pob(env: Env) -> None:
    env.add_pob("a", _pob(_item("Headhunter")))
    bid = env.build(class_name=None)
    env.run()
    assert kb.get_build(env.conn, bid)["class_name"] == "Huntress"


def test_unknown_version_accepted_and_flagged(env: Env) -> None:
    env.add_pob("a", _pob(_item("Headhunter"), game_version=None))
    bid = env.build()
    env.run()
    claim = kb.claims_for(env.conn, "build", bid)[0]
    assert claim["data"]["pob"]["version_unverified"] is True
    assert kb.get_build(env.conn, bid)["pob_count"] == 1


def test_match_pob_rules() -> None:
    build = {"ascendancy": "ritualist", "class_name": "Huntress"}
    assert match_pob(build, "Whirling Slash", _pob(), "0.2.1")[0]
    assert match_pob(build, None, _pob(ascendancy="Amazon"), "0.2")[0] is False
    assert match_pob(build, "whirling  slash", _pob(), None) == (True, "ok", True)
    assert match_pob({}, None, _pob(), "0.2")[0] is False
    assert match_pob(build, None, _pob(game_version="0.3.0"), "0.2")[0] is False


def _banner_pob(**kw: object) -> PobBuild:
    return _pob(
        class_name="Mercenary",
        ascendancy="Tactician",
        skill_groups=(PobGemGroup("Weapon 1", True, ("War Banner",)),),
        **kw,  # type: ignore[arg-type]
    )


def test_match_pob_generic_skill_names() -> None:
    tactician = {"ascendancy": "Tactician", "class_name": "Mercenary"}
    pob = _banner_pob()
    for name in ("Banners", "banner", "Banner Skills"):
        assert match_pob(tactician, name, pob, "0.2") == (True, "ok", False)
    no_banner = _pob(class_name="Mercenary", ascendancy="Tactician")
    ok, reason, _ = match_pob(tactician, "Banners", no_banner, "0.2")
    assert ok is False and "main skill 'Banners'" in reason
    assert match_pob(tactician, "Banners", pob, None)[2] is True  # unknown version flagged
    assert match_pob(tactician, "Whirling Slash", pob, "0.2") == (
        False,
        "main skill 'Whirling Slash' not in the PoB's gems",
        False,
    )


def test_fetch_budget_stops_cleanly(env: Env) -> None:
    for tag in "abc":
        env.add_pob(tag, _pob(_item("Headhunter")))
    bid = env.build()
    s = env.run(research_gear_fetches=2)
    assert s.status == "done" and s.budget_exhausted and s.fetched == 2
    assert len(env.fetcher.fetched) == 2
    build = kb.get_build(env.conn, bid)
    assert build["pob_count"] == 2  # what was found is kept
    assert build["gear_checked_at"] is None  # cut short: retried next pass


def test_robots_blocked_url_skipped(env: Env) -> None:
    url = _url("a")
    env.hits.append(make_result(url, TITLE))
    env.docs[url] = make_doc(
        url, "", kind="pob", status="blocked", error="disallowed by robots.txt"
    )
    bid = env.build()
    s = env.run()
    assert s.pobs_matched == 0 and s.pobs_seen == 1
    assert env.conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0
    assert _items(env.conn, bid) == {}


def test_only_canonical_pobb_pages_are_fetched(env: Env) -> None:
    env.hits.append(make_result("https://pobb.in/raw/abcdef", "raw"))
    env.hits.append(make_result("https://pobb.in/abcdef/json", "json"))
    env.hits.append(make_result("https://pobb.in/api/abcdef", "api"))
    env.build()
    env.run()
    assert env.fetcher.fetched in ([], ["https://pobb.in/abcdef"])
    assert not any(
        u.endswith(("/raw/abcdef", "/json")) or "/api/" in u for u in env.fetcher.fetched
    )


def test_links_from_stored_source_texts(env: Env) -> None:
    url, doc = _page("a")
    env.pobs["a"] = _pob(_item("Headhunter"))
    env.docs[url] = doc
    bid = env.build()
    sid = kb.upsert_source(
        env.conn, url="https://reddit.test/1", kind="reddit", text_excerpt=f"my build {url} gg"
    )
    kb.add_claim(env.conn, source_id=sid, league_id=env.lid, entity_type="build", entity_id=bid)
    env.run()
    assert env.fetcher.fetched == [url]
    assert kb.get_build(env.conn, bid)["pob_count"] == 1


def test_queries_skip_unknown_parts(env: Env) -> None:
    env.build(ascendancy=None, class_name="Huntress")
    env.run()
    assert list(dict.fromkeys(env.search.queries)) == [
        "site:pobb.in Huntress Whirling Slash",
        "site:maxroll.gg poe2 build guide Whirling Slash Huntress",
    ]


def _pobb_queries(env: Env) -> list[str]:
    """The distinct pobb.in queries issued by _search, ignoring the role-keyword queries.
    Each pobb query runs twice (time-ranged, then unfiltered), so dedupe the call log."""
    found = (q for q in env.search.queries if q.startswith("site:pobb.in") and " poe2" not in q)
    return list(dict.fromkeys(found))


def test_generic_main_skill_searches_each_gem(env: Env) -> None:
    bid = env.build(ascendancy="Tactician", class_name="Marauder")
    env.conn.execute("DELETE FROM build_skills WHERE build_id = ?", (bid,))
    kb.add_build_skills(env.conn, bid, [{"skill_name": "Banners"}])
    env.run([bid])
    assert _pobb_queries(env) == [
        "site:pobb.in Tactician War Banner",
        "site:pobb.in Tactician Defiance Banner",
        "site:pobb.in Tactician Dread Banner",
    ]
    assert "site:pobb.in Tactician Banners" not in env.search.queries


def test_non_generic_main_skill_keeps_single_query(env: Env) -> None:
    bid = env.build(ascendancy="Tactician", class_name="Marauder")
    kb.add_build_skills(env.conn, bid, [{"skill_name": "Whirling Slash"}])
    env.run([bid])
    assert _pobb_queries(env) == ["site:pobb.in Tactician Whirling Slash"]


def test_pobb_queries_search_recent_first(env: Env) -> None:
    env.search_factory = lambda hits: _RecentSearch(hits)
    env.build(ascendancy="Tactician", class_name="Marauder")
    env.run()
    pobb = _pobb_queries(env)
    assert pobb  # sanity: the search ran
    for q in pobb:
        idx = [i for i, (qq, _) in enumerate(env.search.calls) if qq == q]
        assert len(idx) == 2  # once time-ranged, once unfiltered
        assert env.search.calls[idx[0]][1] == "month"  # current league
        assert env.search.calls[idx[1]][1] is None
    assert [tr for qq, tr in env.search.calls if qq.startswith("site:maxroll")] == [None]


def test_legacy_league_searches_with_year_range(env: Env) -> None:
    env.lid = league_id(env.conn, LEGACY)
    env.search_factory = lambda hits: _RecentSearch(hits)
    env.build()
    env.run()
    assert {tr for _, tr in env.search.calls if tr is not None} == {"year"}


def test_recent_pobs_are_fetched_first(env: Env) -> None:
    old_url = env.add_pob("o", _pob())
    new_url = env.add_pob("n", _pob(), listed=False)
    recent = [make_result(new_url, TITLE)]
    env.search_factory = lambda hits: _RecentSearch(hits, {"month": recent})
    env.build()
    env.run()
    assert env.fetcher.fetched[0] == new_url  # the time-ranged hit comes before the old one
    assert old_url in env.fetcher.fetched


def test_fetch_cap_extends_while_nothing_matched(env: Env) -> None:
    for tag in "abcdef":  # six version mismatches against the league patch 0.2
        env.add_pob(tag, _pob(game_version="0.4"))
    last = env.add_pob("g", _pob())
    bid = env.build()
    s = env.run([bid])
    assert s.pobs_matched == 1
    assert len(env.fetcher.fetched) == 7  # past POB_FETCHES_PER_BUILD, within POB_FETCHES_MAX
    assert env.fetcher.fetched[-1] == last


def test_first_match_stops_fetching_at_five(env: Env) -> None:
    env.add_pob("a", _pob())  # matches
    for tag in "bcde":
        env.add_pob(tag, _pob(game_version="0.4"))
    extra = env.add_pob("f", _pob())
    bid = env.build()
    s = env.run([bid])
    assert s.pobs_matched == 1
    assert len(env.fetcher.fetched) == 5  # a match was found: the old cap applies again
    assert extra not in env.fetcher.fetched


def test_nothing_matching_caps_fetches_at_ten(env: Env) -> None:
    for tag in "abcdefghijkl":  # twelve version mismatches
        env.add_pob(tag, _pob(game_version="0.4"))
    env.build()
    s = env.run()
    assert s.pobs_matched == 0
    assert len(env.fetcher.fetched) == gear.POB_FETCHES_MAX == 10
    assert not s.budget_exhausted  # the pass budget (40) is not what stopped it


def test_candidates_order_limit_and_recheck_window(env: Env) -> None:
    low = env.build(name="Low", confidence=0.2)
    high = env.build(name="High", confidence=0.9)
    env.build(name="Gone", status="rejected", confidence=1.0)
    env.build(name="Locked", locked=1, confidence=0.95)
    env.build(name="Nothing", class_name=None, ascendancy=None, confidence=0.99)
    s = env.run(research_gear_builds=1)
    assert s.builds == 1
    checked = {r["name"]: r["gear_checked_at"] for r in env.conn.execute("SELECT * FROM builds")}
    assert checked["High"] and not checked["Low"]
    env.conn.execute(
        "UPDATE builds SET gear_checked_at = '2026-06-01T00:00:00Z' WHERE id = ?", (high,)
    )  # 12 h ago: still fresh
    assert env.run(research_gear_builds=5).builds == 1  # only Low is due
    env.conn.execute(
        "UPDATE builds SET gear_checked_at = '2026-05-30T00:00:00Z' WHERE id = ?", (high,)
    )
    assert env.run(research_gear_builds=5).builds == 1  # High due again, Low was just checked
    assert low != high


def test_gear_off_when_unconfigured(env: Env) -> None:
    env.build()
    assert env.run(research_gear_builds=0).builds == 0
    assert env.run(research_gear_fetches=0).builds == 0
    assert env.search.queries == []


def test_cancel_stops_the_pass(env: Env) -> None:
    env.add_pob("a", _pob(_item("Headhunter")))
    env.add_pob("b", _pob(_item("Astramentis")))
    env.build()
    env.search = FakeSearch(env.hits)
    env.fetcher = FakeFetcher(env.docs)  # type: ignore[arg-type]
    env.fetcher.on_fetch = lambda _u: env.conn.execute(
        "UPDATE research_runs SET cancel_requested = 1"
    )
    deps = make_deps({"searxng-general": env.search}, env.fetcher)
    s = enrich_builds(env.conn, deps, settings(), env.lid, now=NOW)
    assert s.status == "cancelled"
    assert len(env.fetcher.fetched) == 1


def test_maxroll_guide_goes_through_document_handling(env: Env) -> None:
    guide = "https://maxroll.gg/poe2/build-guides/whirling-slash-ritualist"
    env.hits.append(make_result(guide, "Whirling Slash Ritualist guide"))
    env.hits.append(make_result("https://maxroll.gg/poe2/planner/abc", "planner"))
    env.docs[guide] = make_doc(
        guide, f"Ritualist guide. Gear: see {_url('a')} for the PoB.", kind="guide", title="G"
    )
    env.add_pob("a", _pob(_item("Headhunter")), listed=False)  # only reachable through the guide
    llm = FakeLlm(lambda cls, user: DocExtraction(relevant=False))
    bid = env.build()
    env.run(llm=llm)
    assert guide in env.fetcher.fetched and _url("a") in env.fetcher.fetched
    assert not any("planner" in u for u in env.fetcher.fetched)
    assert llm.count("DocExtraction") == 1
    assert env.conn.execute("SELECT kind FROM sources WHERE url = ?", (guide,)).fetchone()
    assert kb.get_build(env.conn, bid)["pob_count"] == 1


def test_pipeline_run_ends_with_gear_stage(env: Env) -> None:
    env.add_pob("a", _pob(_item("Headhunter")))
    bid = env.build()
    search = FakeSearch(env.hits)
    fetcher = FakeFetcher(env.docs)  # type: ignore[arg-type]
    llm = FakeLlm(lambda cls, user: DocExtraction(relevant=False))
    deps = make_deps({"searxng-general": search}, fetcher, llm, expand_queries=False)
    run_id = start_run(env.conn, "forbiddenrites", backend="local", trigger="cli")
    status = execute_run(env.conn, run_id, deps, settings())
    assert status == "done"
    stages = {r["stage"] for r in env.conn.execute("SELECT stage FROM research_run_events")}
    assert "gear" in stages
    stats = json.loads(env.conn.execute("SELECT stats_json FROM research_runs").fetchone()[0])
    assert stats["gear"]["pobs_matched"] == 1
    assert _items(env.conn, bid)["Headhunter"]["source"] == "pob"
    # the PoB is an independent source: confidence is rescored with it
    assert kb.get_build(env.conn, bid)["evidence_score"] > 0


def test_pipeline_gear_failure_does_not_fail_the_run(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: object, **k: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(gear, "gear_pass", boom)
    env.build()
    deps = make_deps(
        {"searxng-general": FakeSearch()},
        FakeFetcher(),
        FakeLlm(lambda cls, user: DocExtraction(relevant=False)),
        expand_queries=False,
    )
    run_id = start_run(env.conn, "forbiddenrites", backend="local", trigger="cli")
    assert execute_run(env.conn, run_id, deps, settings()) == "done"


@pytest.mark.skipif(not hasattr(pob_mod, "decode"), reason="research.pob.decode not available")
def test_real_decoder_on_fixture(conn: sqlite3.Connection) -> None:
    decoded = pob_mod.decode(FIXTURE.read_text().strip())
    assert decoded.ascendancy == "Ritualist" and decoded.game_version == "0.2"
    assert {u.name for u in decoded.uniques()} >= {"Headhunter", "Astramentis"}
    main = decoded.main_skill
    build = {"ascendancy": "Ritualist", "class_name": "Huntress"}
    assert match_pob(build, main, decoded, "0.2")[0]
    assert not match_pob(build, main, decoded, "0.3")[0]
    assert not match_pob({"ascendancy": "Deadeye"}, main, decoded, "0.2")[0]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0.5", (0, 5)),
        ("0.55", (0, 5)),
        ("v0.55b", (0, 5)),
        ("0.5.1", (0, 5)),
        ("1.0", (1, 0)),
        ("流放之路降临0.55", (0, 5)),
        ("", None),
        (None, None),
    ],
)
def test_major_minor_reads_chinese_patch_notation(
    value: str | None, expected: tuple[int, int] | None
) -> None:
    assert major_minor(value) == expected


def _ref(conn: sqlite3.Connection, bid: int) -> dict | None:
    return kb.get_build(conn, bid)["ref_pob"]


def test_reference_pob_is_highest_level_then_most_uniques_then_first(env: Env) -> None:
    env.add_pob("a", _pob(_item("A1"), level=90))
    env.add_pob("b", _pob(_item("B1"), _item("B2", slot="Belt"), level=90))
    env.add_pob("c", _pob(_item("C1"), _item("C2", slot="Belt"), level=90))
    env.add_pob(
        "d", _pob(_item("D1"), _item("D2", slot="Belt"), _item("D3", slot="Ring 1"), level=85)
    )
    bid = env.build()
    env.run()
    ref = _ref(env.conn, bid)
    assert ref is not None
    assert ref["url"] == _url("b")  # level 90 ties: most uniques (2), then the first (b before c)
    assert ref["level"] == 90 and [i["name"] for i in ref["items"]] == ["B1", "B2"]
    assert ref["source"] == "research"
    assert ref["tree_version"] is None and ref["tree_nodes"] == []


def test_reference_pob_replaced_only_by_higher_level(env: Env) -> None:
    env.add_pob("a", _pob(_item("A1"), level=90))
    bid = env.build()
    env.run()
    assert _ref(env.conn, bid)["url"] == _url("a")  # type: ignore[index]
    env.add_pob("b", _pob(_item("B1"), level=90))  # same level, same uniques
    env.run([bid])
    assert _ref(env.conn, bid)["url"] == _url("a")  # type: ignore[index]
    env.add_pob("c", _pob(_item("C1"), level=95))
    env.run([bid])
    ref = _ref(env.conn, bid)
    assert ref is not None and ref["url"] == _url("c") and ref["level"] == 95
    env.pobs.pop("c")
    env.hits.clear()
    env.add_pob("d", _pob(_item("D1"), level=80))  # lower level than the stored 95
    env.run([bid])
    assert _ref(env.conn, bid)["url"] == _url("c")  # type: ignore[index]


def test_no_match_leaves_reference_empty(env: Env) -> None:
    env.add_pob("a", _pob(_item("A1"), class_name="Monk", ascendancy="Invoker"))
    bid = env.build()
    env.run()
    assert _ref(env.conn, bid) is None


def test_set_build_ref_pob_replace_rule(env: Env) -> None:
    bid = env.build()
    assert kb.set_build_ref_pob(env.conn, bid, {"level": 1}, replace=False) is True
    assert kb.set_build_ref_pob(env.conn, bid, {"level": 2}, replace=False) is False
    assert _ref(env.conn, bid) == {"level": 1}
    assert kb.set_build_ref_pob(env.conn, bid, {"level": 3}, replace=True) is True
    assert _ref(env.conn, bid) == {"level": 3}
    with pytest.raises(ValueError):
        kb.set_build_ref_pob(env.conn, 9999, {}, replace=True)


def test_reference_pob_tie_on_level_uses_most_uniques_across_passes(env: Env) -> None:
    env.add_pob("a", _pob(_item("A1"), level=90))
    bid = env.build()
    env.run()
    assert _ref(env.conn, bid)["url"] == _url("a")  # type: ignore[index]
    env.add_pob("b", _pob(_item("B1"), _item("B2", slot="Belt"), level=90))
    env.run([bid])
    ref = _ref(env.conn, bid)
    assert ref is not None and ref["url"] == _url("b") and ref["source"] == "research"


def test_stored_reference_without_level_is_replaceable(env: Env) -> None:
    bid = env.build()
    kb.set_build_ref_pob(env.conn, bid, {"level": None, "source": "research"}, replace=True)
    env.add_pob("a", _pob(_item("A1"), level=70))
    env.run([bid])
    ref = _ref(env.conn, bid)
    assert ref is not None and ref["url"] == _url("a") and ref["level"] == 70


def test_imported_reference_is_never_replaced_by_research(env: Env) -> None:
    bid = env.build()
    mine = {"level": 10, "url": None, "source": "import", "items": []}
    kb.set_build_ref_pob(env.conn, bid, mine, replace=True)
    env.add_pob("a", _pob(_item("A1"), level=100))
    env.run([bid])
    assert _ref(env.conn, bid) == mine


def test_locked_build_reference_is_untouched(env: Env) -> None:
    bid = env.build()
    kb.set_build_ref_pob(env.conn, bid, {"level": 10, "source": "research"}, replace=True)
    env.conn.execute("UPDATE builds SET locked = 1 WHERE id = ?", (bid,))
    env.add_pob("a", _pob(_item("A1"), level=100))
    env.run([bid])
    assert _ref(env.conn, bid) == {"level": 10, "source": "research"}


def test_item_priority_rule() -> None:
    # T33 Q2: "core" only with >= 2 matched PoBs and the item seen in at least half of them.
    assert gear.item_priority(1, 1) == "optional"  # single PoB: never core
    assert gear.item_priority(1, 2) == "core"  # seen in half of two PoBs
    assert gear.item_priority(1, 3) == "optional"  # 1 of 3
    assert gear.item_priority(2, 3) == "core"
    assert gear.item_priority(0, 0) == "optional"  # no PoBs
    assert gear.item_priority(0, 2) == "optional"


def test_single_pob_items_are_not_core(env: Env) -> None:
    env.add_pob("a", _pob(_item("Headhunter"), _item("Astramentis")))
    bid = env.build()
    env.run()
    assert kb.get_build(env.conn, bid)["pob_count"] == 1
    items = _items(env.conn, bid)
    assert set(items) == {"Headhunter", "Astramentis"}
    assert all(r["priority"] == "optional" for r in items.values())


def test_tidy_single_pob_priorities_only_pob_rows_and_idempotent(env: Env) -> None:
    one = env.build(name="Single PoB")
    many = env.build(name="Two PoBs")
    env.conn.execute("UPDATE builds SET pob_count = 1 WHERE id = ?", (one,))
    env.conn.execute("UPDATE builds SET pob_count = 2 WHERE id = ?", (many,))
    kb.add_build_items(
        env.conn,
        one,
        [
            {"item_name": "A", "kind": "unique", "priority": "core", "source": "pob"},
            {"item_name": "B", "kind": "unique", "priority": "optional", "source": "pob"},
            {"item_name": "C", "kind": "unique", "priority": "core", "source": "research"},
        ],
    )
    kb.add_build_items(
        env.conn,
        many,
        [{"item_name": "D", "kind": "unique", "priority": "core", "source": "pob"}],
    )
    assert gear.tidy_single_pob_priorities(env.conn) == 1
    rows = {
        r["item_name"]: r["priority"]
        for r in env.conn.execute("SELECT item_name, priority FROM build_items")
    }
    assert rows == {"A": "optional", "B": "optional", "C": "core", "D": "core"}
    assert gear.tidy_single_pob_priorities(env.conn) == 0  # idempotent


# --- evidence quality (A1, A2, A4, A11) -------------------------------------------------------


def _skills(conn: sqlite3.Connection, bid: int) -> dict[str, str]:
    return {
        r["skill_name"]: r["origin"]
        for r in conn.execute("SELECT * FROM build_skills WHERE build_id = ? ORDER BY id", (bid,))
    }


def _group(*gems: str) -> PobGemGroup:
    return PobGemGroup(None, True, gems)


def test_no_text_main_skill_rejects_pob(env: Env) -> None:
    """A1: no text/import skill -> every PoB is rejected, even with the right ascendancy."""
    env.add_pob("a", _pob(_item("Headhunter")))
    bid = kb.create_build(
        env.conn, env.lid, name="Ritualist Whirler", class_name="Huntress",
        ascendancy="Ritualist", confidence=0.8, status="active",
    )  # fmt: skip
    s = env.run()
    assert s.pobs_seen == 0 and s.pobs_matched == 0 and s.queries == 0  # nothing searched
    assert env.search.queries == [] and not env.fetcher.fetched
    assert _skills(env.conn, bid) == {}
    assert kb.get_build(env.conn, bid)["gear_checked_at"] is not None
    assert match_pob({"ascendancy": "Ritualist"}, None, _pob(), "0.2") == (
        False,
        "no text-sourced main skill",
        False,
    )


def test_pob_skills_never_main(env: Env) -> None:
    """A2: gear-written skills are origin pob; main_skill_of ignores them; no snowballing."""
    env.add_pob("a", _pob(_item("Headhunter")))
    bid = env.build()
    env.run()
    skills = _skills(env.conn, bid)
    assert skills["Whirling Slash"] == "text"
    assert skills["Hatred"] == "pob"
    assert gear.main_skill_of(env.conn, bid) == "Whirling Slash"
    # drop the text skill: the pob-origin rows must not become the main skill
    env.conn.execute("DELETE FROM build_skills WHERE build_id = ? AND origin = 'text'", (bid,))
    assert gear.main_skill_of(env.conn, bid) is None
    # a PoB built around a pob-only skill does not match on a second gear pass
    env.add_pob("b", _pob(_item("Other"), skill_groups=(_group("Hatred", "Precision"),)))
    env.conn.execute("UPDATE builds SET gear_checked_at = NULL WHERE id = ?", (bid,))
    s = env.run([bid])
    assert s.pobs_matched == 0
    # imported skills count as main
    kb.add_build_skills(env.conn, bid, [{"skill_name": "Imported"}], origin="import")
    assert gear.main_skill_of(env.conn, bid) == "Imported"


AURAS2 = (_group("Hatred"), _group("Discipline"))


@pytest.mark.parametrize(
    ("role", "groups", "items", "ok"),
    [
        ("aurabot", (_group("Comet", "Fortify"),), (), False),  # DPS PoB vs aurabot
        ("aurabot", (_group("Comet"), _group("Discipline")), (), False),  # one aura only
        ("aurabot", (_group("Comet"), *AURAS2[1:], _group("Malice"), _group("Warmth")), (), True),
        (
            "aurabot",
            (_group("Comet"), _group("War Banner"), _group("Malice"), _group("Discipline")),
            (),
            True,
        ),
        ("curse", (_group("Comet"),), (), False),
        ("curse", (_group("Comet"), _group("Temporal Chains"), _group("Despair")), (), True),
        ("banner", (_group("Comet"), _group("Dread Banner"), _group("War Banner")), (), True),
        ("banner", (_group("Comet"),), (), False),
        ("culler", (_group("Comet"),), (), False),
        ("culler", (_group("Comet"), _group("Culling Strike")), ("Rarity A", "Rarity B"), True),
        ("culler", (_group("Comet"),), ("Rarity A",), False),
        # rarity items only, no cull gem, unusable skill -> False (F1-D2: cull gem AND rarity)
        ("culler", (_group("Comet"),), ("Rarity A", "Rarity B"), False),
        ("support", (_group("Comet"),), (), False),
        ("support", (_group("Comet"), _group("Vulnerability"), _group("Despair")), (), True),
        ("carry", (_group("Comet"),), (), True),
        (None, (_group("Comet"),), (), True),
    ],
)
def test_role_signals(role, groups, items, ok) -> None:
    pob_items = tuple(
        replace(_item(n), explicits=("18% increased Rarity of Items found",)) for n in items
    )
    pob = _pob(*pob_items, skill_groups=groups)
    build = {"ascendancy": "Ritualist", "role": role}
    matched, reason, _ = match_pob(build, "Comet", pob, "0.2")
    assert matched is ok, reason
    if not ok:
        assert "role" in reason


def test_role_ignores_disabled_groups() -> None:
    pob = _pob(skill_groups=(_group("Comet"), PobGemGroup(None, False, ("Temporal Chains",))))
    build = {"ascendancy": "Ritualist", "role": "curse"}
    assert match_pob(build, "Comet", pob, "0.2")[0] is False


@pytest.mark.parametrize(
    ("role", "main", "groups", "ok"),
    [
        # Normal path: usable signal skill -> D4 thresholds apply (skill must be in PoB)
        ("aurabot", "Discipline", (_group("Discipline"), _group("Malice")), True),
        ("aurabot", "Discipline", (_group("Discipline"),), False),  # 1 aura only
        ("banner", "War Banner", (_group("War Banner"),), True),
        ("culler", "Culling Strike", (_group("Culling Strike"),), True),
        ("support", "Vulnerability", (_group("Vulnerability"),), True),
    ],
)
def test_role_signals_with_usable_skill(role, main, groups, ok) -> None:
    pob = _pob(skill_groups=groups)
    build = {"ascendancy": "Ritualist", "role": role}
    matched, reason, _ = match_pob(build, main, pob, "0.2")
    assert matched is ok, reason


# --- F1a: support builds whose text skill is not a role signal -------------------------------

_RITUALIST = {"ascendancy": "Ritualist", "class_name": "Huntress"}


def test_support_unusable_main_skill_strong_signal() -> None:
    """(a) aurabot whose text skill is the damage skill 'Rake': Rake PoBs rejected, the
    3-aura control PoB (no Rake) accepted via the strong signal."""
    build = {**_RITUALIST, "role": "aurabot"}
    # 'Rake' is not usable for an aurabot -> strong signal path (>= 3 aura/banner gems)
    rake_pob = _pob(
        skill_groups=(_group("Rake"), _group("Discipline")), main_skill="Rake"
    )  # fmt: skip
    assert match_pob(build, "Rake", rake_pob, "0.2")[0] is False  # 1 aura only
    control = _pob(
        skill_groups=(
            _group("Discipline"),
            _group("Malice"),
            _group("Purity of Fire"),
        ),
        main_skill="Rake",
    )  # fmt: skip
    assert match_pob(build, "Rake", control, "0.2")[0] is True


def test_culler_unusable_main_skill() -> None:
    """(b) culler whose text skill is 'Convalescence': cull gem + 2 rarity items accepted,
    cull gem alone rejected."""
    build = {**_RITUALIST, "role": "culler"}
    rarity_items = tuple(
        replace(_item(n), explicits=("18% increased Rarity of Items found",))
        for n in ("Rarity A", "Rarity B")
    )
    rarity = rarity_items
    with_cull = _pob(*rarity, skill_groups=(_group("Culling Strike"),), main_skill="Convalescence")
    assert match_pob(build, "Convalescence", with_cull, "0.2")[0] is True
    only_cull = _pob(skill_groups=(_group("Culling Strike"),), main_skill="Convalescence")
    assert match_pob(build, "Convalescence", only_cull, "0.2")[0] is False


def test_curse_build_without_skill() -> None:
    """(c) curse build with no skills at all: 1 curse rejected, 2 curses accepted."""
    build = {**_RITUALIST, "role": "curse"}
    one = _pob(skill_groups=(_group("Despair"),), main_skill=None)
    assert match_pob(build, None, one, "0.2")[0] is False
    two = _pob(
        skill_groups=(_group("Despair"), _group("Temporal Chains")), main_skill=None
    )  # fmt: skip
    assert match_pob(build, None, two, "0.2")[0] is True


def test_blasphemy_not_a_strong_signal() -> None:
    """Blasphemy never counts toward the strong curse (>= 2) or aurabot (>= 3) threshold."""
    curse_build = {**_RITUALIST, "role": "curse"}
    # (Blasphemy, Despair) = 1 real curse -> rejected
    one_real = _pob(skill_groups=(_group("Comet"), _group("Blasphemy", "Despair")), main_skill=None)
    assert match_pob(curse_build, None, one_real, "0.2")[0] is False
    # (Blasphemy, Despair) + (Temporal Chains) = 2 real curses -> accepted
    two_real = _pob(
        skill_groups=(_group("Blasphemy", "Despair"), _group("Temporal Chains")), main_skill=None
    )  # fmt: skip
    assert match_pob(curse_build, None, two_real, "0.2")[0] is True
    # aurabot: Blasphemy + Discipline + Malice = 2 real auras -> rejected
    aurabot_build = {**_RITUALIST, "role": "aurabot"}
    two_auras = _pob(
        skill_groups=(_group("Blasphemy"), _group("Discipline"), _group("Malice")), main_skill=None
    )  # fmt: skip
    assert match_pob(aurabot_build, None, two_auras, "0.2")[0] is False


def test_usable_skill_alchemists_boon() -> None:
    """usable_skill matches normalised gem names: Alchemist's Boon is a usable aura skill."""
    from poe2gp.research.gear import usable_skill

    assert usable_skill("aurabot", "Alchemist's Boon") == "Alchemist's Boon"
    assert usable_skill("aurabot", "alchemist's  boon") == "alchemist's  boon"


def test_support_with_signal_skill_uses_normal_signals() -> None:
    """A usable signal skill (a curse) keeps the D4 thresholds: the skill must be in the PoB,
    then one curse is enough; without that skill in the PoB it is rejected."""
    build = {**_RITUALIST, "role": "curse"}
    has = _pob(skill_groups=(_group("Despair"),), main_skill=None)
    assert match_pob(build, "Despair", has, "0.2")[0] is True
    other = _pob(skill_groups=(_group("Temporal Chains"), _group("Enfeeble")), main_skill=None)
    assert match_pob(build, "Despair", other, "0.2")[0] is False


def test_carry_without_main_skill_still_rejected() -> None:
    """(d) A1 unchanged: a carry build without a main skill rejects every PoB."""
    assert match_pob({**_RITUALIST, "role": "carry"}, None, _pob(), "0.2") == (
        False,
        "no text-sourced main skill",
        False,
    )


def test_aurabot_rake_build_searches_by_role(env: Env) -> None:
    """(e) the aurabot 'Rake' build searches 'site:pobb.in Ritualist aurabot', not '... Rake'."""
    env.add_pob("a", _pob(main_skill="Rake", skill_groups=(_group("Rake"),)))
    bid = kb.create_build(
        env.conn, env.lid, name="Ritualist Aura Bot", class_name="Huntress",
        ascendancy="Ritualist", role="aurabot", confidence=0.7, status="active",
    )  # fmt: skip
    kb.add_build_skills(env.conn, bid, [{"skill_name": "Rake"}])
    env.run()
    pobb_qs = _pobb_queries(env)
    assert "site:pobb.in Ritualist aurabot" in pobb_qs
    assert "site:pobb.in Ritualist Rake" not in pobb_qs


def test_curse_bot_without_skill_searches_blasphemy_pair(env: Env) -> None:
    """(e2) a curse build without a usable skill searches '... curse bot' AND
    '... Blasphemy Whispers of Doom', each with the recent-first pair handling."""
    env.search_factory = lambda hits: _RecentSearch(hits)
    bid = kb.create_build(
        env.conn, env.lid, name="Curse Bot", class_name="Witch",
        ascendancy="Infernalist", role="curse", confidence=0.7, status="active",
    )  # fmt: skip
    kb.add_build_skills(env.conn, bid, [{"skill_name": "Whirling Slash"}])  # not a curse gem
    env.run()
    expected = [
        "site:pobb.in Infernalist curse bot",
        "site:pobb.in Infernalist Blasphemy Whispers of Doom",
    ]
    pobb_qs = _pobb_queries(env)
    for q in expected:
        assert q in pobb_qs, q
    assert "site:pobb.in Infernalist Whirling Slash" not in pobb_qs
    for q in expected:
        idx = [i for i, (qq, _) in enumerate(env.search.calls) if qq == q]
        assert len(idx) == 2  # once time-ranged, once unfiltered
        assert env.search.calls[idx[0]][1] == "month"
        assert env.search.calls[idx[1]][1] is None


def test_replay_gemling_tank_no_main_skill(env: Env) -> None:
    """A11: a Gemling build with only a YouTube claim (no main skill) rejects Flameblast PoBs."""
    flame = _pob(
        _item("Headhunter"), ascendancy="Gemling Legionnaire", class_name="Mercenary",
        skill_groups=(_group("Flameblast", "Fortify"),),
    )  # fmt: skip
    env.add_pob("a", flame)
    bid = kb.create_build(
        env.conn, env.lid, name="Gemling Adonia Temporalis Tank", class_name="Mercenary",
        ascendancy="Gemling Legionnaire", confidence=0.69, status="active", role="carry",
    )  # fmt: skip
    s = env.run()
    assert s.pobs_matched == 0
    assert _items(env.conn, bid) == {}
    assert _skills(env.conn, bid) == {}


def test_replay_deadeye_ice_shot_keeps_pobs(env: Env) -> None:
    """A11: a Deadeye build with text main skill Ice Shot accepts Ice Shot Deadeye PoBs."""
    ice = _pob(
        _item("Headhunter"), ascendancy="Deadeye", class_name="Ranger",
        skill_groups=(_group("Ice Shot", "Fortify"),),
    )  # fmt: skip
    env.add_pob("a", ice)
    env.add_pob("b", replace(ice, skill_groups=(_group("Lightning Arrow"),)), title="Other")
    bid = kb.create_build(
        env.conn, env.lid, name="Deadeye Ice Shot", class_name="Ranger", ascendancy="Deadeye",
        confidence=0.7, status="active", role="carry",
    )  # fmt: skip
    kb.add_build_skills(env.conn, bid, [{"skill_name": "Ice Shot"}])
    s = env.run()
    assert s.pobs_matched == 1
    assert kb.get_build(env.conn, bid)["pob_count"] == 1
    assert _skills(env.conn, bid)["Ice Shot"] == "text"


def test_replay_chronomancer_aurabot(env: Env) -> None:
    """A11: an aurabot with text main skill Comet rejects aura-less Comet/Spark PoBs and keeps
    the control PoB that has Comet plus two auras."""

    def chrono(*groups: PobGemGroup, **kw: object) -> PobBuild:
        return _pob(
            _item(kw.pop("item", "Headhunter")),  # type: ignore[arg-type]
            ascendancy="Chronomancer",
            class_name="Sorceress",
            skill_groups=groups,
            **kw,
        )

    env.add_pob("a", chrono(_group("Comet", "Fortify"), _group("Spark"), item="Dps One"))
    env.add_pob("b", chrono(_group("Spark"), _group("Comet"), item="Dps Two"))
    env.add_pob(
        "c",
        chrono(
            _group("Comet"),
            _group("Discipline"),
            _group("Malice"),
            _group("Warmth"),
            item="Aura Cloak",
        ),
    )
    bid = kb.create_build(
        env.conn, env.lid, name="Chronomancer Aurabot", class_name="Sorceress",
        ascendancy="Chronomancer", role="aurabot", confidence=0.57, status="active",
    )  # fmt: skip
    kb.add_build_skills(env.conn, bid, [{"skill_name": "Comet"}])
    s = env.run()
    assert s.pobs_seen == 3 and s.pobs_matched == 1
    assert set(_items(env.conn, bid)) == {"Aura Cloak"}  # nothing from the DPS PoBs
    skills = _skills(env.conn, bid)
    assert skills == {"Comet": "text", "Discipline": "pob", "Malice": "pob", "Warmth": "pob"}
    assert "Spark" not in skills
    assert kb.get_build(env.conn, bid)["pob_count"] == 1
