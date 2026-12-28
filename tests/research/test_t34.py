"""T34 backend: forum queries, caimogu board links, pobb role queries, source registry, summary."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from poe2gp import kb
from poe2gp.config import load_settings
from poe2gp.research._http import Throttle
from poe2gp.research.fetch import (
    Fetcher,
    _is_bot_protected,
    caimogu_post_links,
    is_caimogu_board,
    permitted_hosts,
)
from poe2gp.research.gear import ROLE_QUERIES_MAX, enrich_builds
from poe2gp.research.plan import FORUM_TARGETS, GENERAL, plan_queries
from poe2gp.research.sources import list_sources
from poe2gp.research.summary import run_summary

from .helpers import (
    NOW,
    FakeFetcher,
    FakeSearch,
    make_deps,
    make_doc,
    make_result,
    settings,
)
from .test_gear import Env, _pob, _url
from .test_pipeline import _handler, _run, _world

HTML = {"content-type": "text/html; charset=utf-8"}
BOARD = "https://caimogu.cc/circle/poe2"


def _cfg(**env: str) -> Any:
    return load_settings({"POE2GP_SECRET_KEY": "k" * 32, **env})


# --- config ---------------------------------------------------------------------------------


def test_config_defaults_and_env() -> None:
    s = _cfg()
    assert s.mobalytics_permitted is False and s.research_caimogu_posts == 8
    s = _cfg(POE2GP_MOBALYTICS_PERMITTED="true", POE2GP_RESEARCH_CAIMOGU_POSTS="3")
    assert s.mobalytics_permitted is True and s.research_caimogu_posts == 3


# --- forum queries --------------------------------------------------------------------------

LEAGUE = {"name": "Forbidden Rites", "patch": "0.5.0", "start_at": None, "status": "current"}


def test_plan_has_targeted_forum_queries() -> None:
    qs = plan_queries(LEAGUE, None, 200)
    forum = [q for q in qs if q.category == "forum"]
    assert len(forum) == len(FORUM_TARGETS)
    assert all(
        q.source == GENERAL and q.text.startswith("site:pathofexile.com/forum/") for q in forum
    )
    assert any("view-forum" in q.text for q in forum) and any(
        "view-thread" in q.text for q in forum
    )


# --- mobalytics permission ------------------------------------------------------------------


def test_bot_protection_lifted_only_by_setting() -> None:
    assert _is_bot_protected("mobalytics.gg") and _is_bot_protected("www.mobalytics.gg")
    assert permitted_hosts(settings()) == frozenset()
    perm = permitted_hosts(settings(mobalytics_permitted=True))
    assert perm == frozenset({"mobalytics.gg"})
    assert not _is_bot_protected("mobalytics.gg", perm)


def _fetcher(handler: Callable[[httpx.Request], httpx.Response], **kw: Any) -> Fetcher:
    return Fetcher(
        httpx.Client(transport=httpx.MockTransport(handler)),
        contact="me@example.org",
        throttle=Throttle(0),
        **kw,
    )


def test_mobalytics_not_fetched_by_default_but_fetched_when_permitted() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        seen.append(str(req.url))
        return httpx.Response(403, headers=HTML, text="<html>challenge</html>")

    url = "https://mobalytics.gg/poe-2/builds/x"
    doc = _fetcher(handler).fetch(url, snippet="snip")
    assert doc.status == "snippet" and seen == []  # never requested
    doc = _fetcher(handler, permitted_hosts=frozenset({"mobalytics.gg"})).fetch(url, snippet="snip")
    assert seen == [url] and doc.status == "snippet"  # asked; its 403 is still respected


def test_bot_protected_hosts_read_via_firecrawl_only_when_permitted() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        seen.append(str(req.url))
        if req.url.host == "fc.test":
            return httpx.Response(200, json={"success": True, "data": {"markdown": "x" * 3000}})
        return httpx.Response(403, headers=HTML, text="<html>challenge</html>")

    url = "https://mobalytics.gg/poe-2/builds/x"
    # Not permitted: never requested, even with Firecrawl available.
    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch(url, snippet="snip")
    assert doc.status == "snippet" and seen == []
    # Permitted: the rendering service reads it — plain HTTP would only get the challenge.
    seen.clear()
    doc = _fetcher(
        handler, firecrawl_url="http://fc.test", permitted_hosts=frozenset({"mobalytics.gg"})
    ).fetch(url, snippet="snip")
    assert seen == ["http://fc.test/v1/scrape"] and doc.status == "ok"
    # Other hosts keep going through Firecrawl as before.
    seen.clear()
    other = _fetcher(handler, firecrawl_url="http://fc.test").fetch("https://example.com/guide")
    assert any("fc.test" in u for u in seen) and other.status == "ok"


# --- caimogu board links --------------------------------------------------------------------

BOARD_HTML = (
    "<html><head><title>Board</title></head><body><main><p>"
    + "组队 刷图 攻略 板块 " * 40
    + "</p>"
    + "".join(f'<a href="/post/{i}">post {i}</a>' for i in range(1, 6))
    + '<a href="/post/1?utm_source=x">dup</a><a href="https://evil.example/post/9">off</a>'
    + '<a href="/user/3">user</a></main></body></html>'
)


def test_caimogu_helpers() -> None:
    assert is_caimogu_board(BOARD) and not is_caimogu_board("https://caimogu.cc/post/12")
    assert not is_caimogu_board("https://example.com/circle")
    links = caimogu_post_links(
        BOARD,
        ["/post/7", "https://caimogu.cc/post/7/", "/user/1", "https://x.test/post/2", "/post/"],
    )
    assert links == ["https://caimogu.cc/post/7"]
    assert caimogu_post_links(
        "http://www.caimogu.cc/circle/1",
        ["http://www.caimogu.cc/post/5?a=1&amp;b=2", "/post/5?a=1&b=2", "//www.caimogu.cc/post/6"],
    ) == ["https://caimogu.cc/post/5?a=1&b=2", "https://caimogu.cc/post/6"]


def test_caimogu_board_links_from_http() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, headers=HTML, text=BOARD_HTML)

    doc = _fetcher(handler).fetch(BOARD)
    assert doc.status == "ok"
    assert doc.links == [f"https://caimogu.cc/post/{i}" for i in range(1, 6)]
    post = _fetcher(handler).fetch("https://caimogu.cc/post/9")
    assert post.links == []  # only board pages are harvested


def test_caimogu_board_links_from_firecrawl() -> None:
    payloads: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        payloads.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "markdown": "Board listing " * 30,
                    "links": ["https://caimogu.cc/post/4", "https://caimogu.cc/rank"],
                    "metadata": {"statusCode": 200},
                },
            },
        )

    doc = _fetcher(handler, firecrawl_url="http://fc.test").fetch(BOARD)
    assert payloads[0]["formats"] == ["markdown", "links"]
    assert doc.links == ["https://caimogu.cc/post/4"]


def test_pipeline_enqueues_board_posts_within_cap_and_budget(conn: sqlite3.Connection) -> None:
    posts = [f"https://caimogu.cc/post/{i}" for i in range(1, 8)]
    board = make_doc(BOARD, "组队 刷图 板块 " * 20, title="Board")
    board.links = list(posts)
    docs = {BOARD: board} | {p: make_doc(p, f"post text {p}", kind="forum") for p in posts}
    fetcher = FakeFetcher(docs)
    search = {
        "searxng-general": FakeSearch([make_result(BOARD, "组队 刷图", "party farm")]),
        "reddit": FakeSearch(),
        "searxng-videos": FakeSearch(),
        "youtube": FakeSearch(),
    }
    from poe2gp.research.schemas import DocExtraction

    llm_handler = _handler({})  # unused: every doc returns "not relevant" below

    def handler(cls: type, user: str) -> Any:
        if cls is DocExtraction:
            return DocExtraction.model_validate(
                {"relevant": False, "methods": [], "builds": [], "mechanics": []}
            )
        return llm_handler(cls, user)

    from .helpers import FakeLlm

    _run(
        conn,
        make_deps(search, fetcher, FakeLlm(handler)),
        settings(research_caimogu_posts=3, research_max_fetches=10),
    )
    assert fetcher.fetched == [BOARD, *posts[:3]]

    # the fetch budget still applies: board + 1 post only; posts stored by run 1 are skipped
    fetcher2 = FakeFetcher(docs)
    _run(
        conn,
        make_deps(search, fetcher2, FakeLlm(handler)),
        settings(research_caimogu_posts=5, research_max_fetches=2),
    )
    assert fetcher2.fetched == [BOARD, posts[3]]


def test_pipeline_board_posts_go_last_and_known_ones_are_skipped(
    conn: sqlite3.Connection,
) -> None:
    from poe2gp.research.schemas import DocExtraction

    from .helpers import FakeLlm

    posts = [f"https://caimogu.cc/post/{i}" for i in range(1, 4)]
    board = make_doc(BOARD, "组队 刷图 板块 " * 20, title="Board")
    board.links = list(posts)
    other = "https://example.org/party-farm-guide"
    docs = {BOARD: board, other: make_doc(other, "party text " * 20)} | {
        p: make_doc(p, f"post {p}", kind="forum") for p in posts
    }
    kb.upsert_source(conn, url=posts[0], kind="forum", content_hash="abc", status="ok")
    fetcher = FakeFetcher(docs)
    search = {
        "searxng-general": FakeSearch(
            [
                make_result(BOARD, "组队 刷图 party", "party farm group"),
                make_result(other, "party farm guide", "party"),
            ]
        ),
        "reddit": FakeSearch(),
        "searxng-videos": FakeSearch(),
        "youtube": FakeSearch(),
    }
    llm = FakeLlm(
        lambda cls, user: (
            DocExtraction.model_validate(
                {"relevant": False, "methods": [], "builds": [], "mechanics": []}
            )
            if cls is DocExtraction
            else _handler({})(cls, user)
        )
    )
    _run(conn, make_deps(search, fetcher, llm), settings(research_caimogu_posts=5))
    assert fetcher.fetched[-2:] == posts[1:]  # known post skipped, new ones behind the search hits
    assert posts[0] not in fetcher.fetched


# --- gear: pobb role queries ----------------------------------------------------------------


class _RoleSearch(FakeSearch):
    """Only the role queries find the PoB (it is not found by the per-build searches)."""

    def __init__(self, url: str) -> None:
        super().__init__()
        self.url = url

    def search(self, query: str, *, limit: int = 10, time_range: str | None = None):
        self.queries.append(query)
        if query == "site:pobb.in Ritualist aurabot poe2":
            return [make_result(self.url, "Level 90 Ritualist")]
        return []


@pytest.fixture
def env(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(conn, monkeypatch)


def test_role_queries_find_pobs_for_the_builds_ascendancy(env: Env) -> None:
    from poe2gp.research.pob import PobGemGroup

    # F1-D2: an aurabot without a usable main skill needs >= 3 aura/banner gems
    auras = (
        PobGemGroup(None, True, ("Discipline",)),
        PobGemGroup(None, True, ("Malice",)),
        PobGemGroup(None, True, ("Warmth",)),
    )
    base = _pob()
    url = env.add_pob("a", _pob(skill_groups=(*base.skill_groups, *auras)), listed=False)
    bid = env.build(role="aurabot")
    search = _RoleSearch(url)
    deps = make_deps({GENERAL: search}, FakeFetcher(env.docs), None)  # type: ignore[arg-type]
    s = enrich_builds(env.conn, deps, settings(), env.lid, None, now=NOW)
    assert "site:pobb.in Ritualist aurabot poe2" in search.queries
    for role in ("culler", "curse bot", "carry"):
        assert f"site:pobb.in Ritualist {role} poe2" in search.queries
    assert s.pobs_matched == 1 and kb.get_build(env.conn, bid)["pob_url"] == url
    assert (
        4 <= len([q for q in search.queries if "poe2" in q and "pobb" in q]) <= ROLE_QUERIES_MAX + 1
    )


def test_role_queries_capped_by_fetch_budget(env: Env) -> None:
    env.build(role="aurabot")
    search = _RoleSearch(_url("a"))
    deps = make_deps({GENERAL: search}, FakeFetcher(env.docs), None)  # type: ignore[arg-type]
    enrich_builds(env.conn, deps, settings(research_gear_fetches=2), env.lid, None, now=NOW)
    role_qs = [q for q in search.queries if q.endswith(" poe2") and "pobb.in" in q]
    assert len(role_qs) == 2


# --- sources registry -----------------------------------------------------------------------


def test_sources_defaults() -> None:
    by_id = {s["id"]: s for s in list_sources(settings())}
    assert set(by_id["reddit"]) >= {"id", "label", "mode", "available", "reason"}
    assert by_id["reddit"]["mode"] == "full"
    assert "rendering service" in by_id["reddit"]["reason"]
    assert by_id["mobalytics"]["mode"] == "snippets"
    assert by_id["youtube"]["mode"] == "transcripts"
    assert by_id["poe.ninja"]["mode"] == "full"
    assert "rendering service" in by_id["poe.ninja"]["reason"]
    assert all(by_id[k]["available"] for k in ("forum", "pobb", "maxroll", "caimogu", "searxng"))
    assert {
        "bilibili",
        "tieba",
        "caimogu",
        "forum",
        "pobb",
        "maxroll",
        "poe.ninja",
        "searxng",
    } <= set(by_id)


def test_sources_with_credentials_permission_and_chinese_off() -> None:
    cfg = settings(
        reddit_client_id="id",
        reddit_client_secret="secret",
        mobalytics_permitted=True,
        research_chinese=False,
    )
    by_id = {s["id"]: s for s in list_sources(cfg)}
    assert by_id["reddit"]["mode"] == "api" and by_id["reddit"]["reason"] == ""
    assert by_id["mobalytics"]["mode"] == "permitted"
    assert "written permission" in by_id["mobalytics"]["reason"]
    assert not by_id["bilibili"]["available"] and not by_id["caimogu"]["available"]
    assert by_id["forum"]["available"]


# --- run summary ----------------------------------------------------------------------------


def test_run_summary_after_a_run(conn: sqlite3.Connection) -> None:
    from .helpers import FakeLlm

    search, fetcher = _world()
    run_id, _ = _run(conn, make_deps(search, fetcher, FakeLlm(_handler())))
    s = run_summary(conn, run_id)
    assert (s["new_methods"], s["new_builds"], s["updated_methods"]) == (1, 1, 0)
    assert [m["name"] for m in s["new_method_items"]][0].startswith("Ritualist Aurabot Duo")
    assert s["new_character_views"] == 0 and s["finished"] and s["status"] == "done"
    assert s["sources_by_kind"].get("reddit") == 1 and s["sources_total"] >= 2
    assert s["fetched"] == 4 and s["docs_relevant"] == 3
    assert s["movers_basis"] == "confidence_change"
    assert s["top_movers"] and s["top_movers"][0]["delta"] > 0
    assert s["top_movers"][0]["before"] == 0.0
    assert s["headline"] == "1 new method, 1 new build, 0 new character views"


def test_run_summary_without_history_falls_back_to_top_confidence(
    conn: sqlite3.Connection,
) -> None:
    from .helpers import FakeLlm

    search, fetcher = _world()
    run_id, _ = _run(conn, make_deps(search, fetcher, FakeLlm(_handler())))
    conn.execute("DELETE FROM run_scores")
    s = run_summary(conn, run_id)
    assert s["movers_basis"] == "top_confidence" and "No score history" in s["movers_note"]
    assert s["top_movers"] and s["top_movers"][0]["before"] is None
    with pytest.raises(ValueError):
        run_summary(conn, 9999)


def test_run_summary_ignores_entities_created_by_later_runs(conn: sqlite3.Connection) -> None:
    from poe2gp.research.pipeline import start_run

    from .helpers import FakeLlm, league_id

    search, fetcher = _world()
    run_id, _ = _run(conn, make_deps(search, fetcher, FakeLlm(_handler())))
    lid = league_id(conn)
    later = conn.execute(
        "INSERT INTO research_runs (league_id, backend, trigger, status) "
        "VALUES (?, 'local', 'cli', 'done')",
        (lid,),
    ).lastrowid
    assert later and later > run_id and start_run  # a later run creates a build
    kb.create_build(conn, lid, name="Later Build X", confidence=0.9, status="active")
    kb.snapshot_run_scores(conn, int(later), lid, "after")
    s = run_summary(conn, run_id)
    assert s["movers_basis"] == "confidence_change"
    assert "Later Build X" not in [m["name"] for m in s["top_movers"]]
    assert "Later Build X" in [m["name"] for m in run_summary(conn, int(later))["top_movers"]]


def test_run_summary_counts_new_character_views(env: Env) -> None:
    from poe2gp.research.pipeline import execute_run, start_run
    from poe2gp.research.schemas import DocExtraction

    from .helpers import FakeLlm

    env.add_pob("a", _pob())
    bid = env.build()
    llm = FakeLlm(lambda cls, user: DocExtraction(relevant=False))
    deps = make_deps(
        {GENERAL: FakeSearch(env.hits)},  # type: ignore[arg-type]
        FakeFetcher(env.docs),  # type: ignore[arg-type]
        llm,
        expand_queries=False,
    )
    run_id = start_run(env.conn, "forbiddenrites")
    execute_run(env.conn, run_id, deps, settings())
    s = run_summary(env.conn, run_id)
    assert s["new_character_views"] == 1 and s["updated_character_views"] == 0
    assert [b["id"] for b in s["character_view_items"]] == [bid]
    assert "1 new character view" in s["headline"]
