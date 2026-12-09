"""Date-targeted (backtest window) research: windows, queries, date filtering, extraction."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import httpx
import pytest

from poe2gp import kb
from poe2gp.research._http import Throttle
from poe2gp.research.dates import extract_published_date
from poe2gp.research.fetch import Fetcher
from poe2gp.research.pipeline import execute_run, start_run
from poe2gp.research.plan import archetype_terms, plan_window_queries
from poe2gp.research.schemas import DocExtraction
from poe2gp.research.search import SearxngSearch, YoutubeSearch
from poe2gp.research.types import SearchResult
from poe2gp.research.windows import backtest_windows, split_budget

from .helpers import FakeFetcher, FakeLlm, league_id, make_deps, make_doc, make_result, settings

START = "2026-05-01T00:00:00Z"
HTML = {"content-type": "text/html; charset=utf-8"}


# --- windows ---


def test_backtest_windows_are_disjoint_and_match_backtest_cutoffs() -> None:
    ws = backtest_windows("2026-05-01T18:00:00Z")
    assert [w.name for w in ws] == ["week-1", "week-2", "week-4"]
    assert [(w.date_from, w.date_to) for w in ws] == [
        ("2026-05-01", "2026-05-08"),
        ("2026-05-08", "2026-05-15"),
        ("2026-05-15", "2026-05-29"),
    ]
    w1, w2, w4 = ws
    assert w1.verdict("2026-05-01") == "in"  # the start day itself
    assert w1.verdict("2026-04-30") == "out"
    assert w1.verdict("2026-05-08") == "in"  # cut-off day (midnight <= start + 1 week)
    assert w2.verdict("2026-05-08") == "out"  # already week-1, like the cumulative backtest
    assert w2.verdict("2026-05-09T10:00:00Z") == "in"
    assert w4.verdict("2026-05-29T17:00:00Z") == "in" and w4.verdict("2026-05-30") == "out"
    assert w1.verdict(None) == "undated" and w1.verdict("garbage") == "undated"
    assert backtest_windows(None) == [] and backtest_windows("nope") == []
    assert [w.name for w in backtest_windows(START, ("week-1", "end"))] == ["week-1"]


def test_split_budget_weights_week_one_highest() -> None:
    ws = backtest_windows(START)
    for total in (0, 1, 2, 3, 6, 10, 80, 81):
        out = split_budget(total, ws)
        assert sum(out.values()) == total
        if total >= 3:
            assert all(v >= 1 for v in out.values())
    out = split_budget(80, ws)
    assert out["week-1"] > out["week-2"] > out["week-4"]
    assert split_budget(5, []) == {}


# --- query generation ---


def test_window_queries_are_channel_agnostic_and_tagged() -> None:
    league = {"name": "Forbidden Rites", "patch": "0.5.0", "status": "legacy", "start_at": START}
    qs = plan_window_queries(league, "week-2", 60)
    assert qs and all(q.window == "week-2" for q in qs)
    assert {q.source for q in qs} >= {"searxng-general", "youtube", "searxng-videos", "reddit"}
    texts = [q.text for q in qs]
    assert "poe2 Forbidden Rites party farm" in texts
    assert any(t.startswith("poe2 0.5 patch") for t in texts)  # patch-pinned
    assert any("6 man" in t for t in texts) and any("rarity bot" in t for t in texts)
    assert any(t.startswith("site:pathofexile.com/forum") for t in texts)
    arch = archetype_terms()
    assert arch and any(f"poe2 Forbidden Rites {a}" in texts for a in arch)
    assert len({(q.source, q.text.casefold()) for q in qs}) == len(qs)  # deduped
    assert len(plan_window_queries(league, "week-1", 7)) == 7  # capped, still mixed sources
    assert len({q.source for q in plan_window_queries(league, "week-1", 7)}) >= 4


# --- search layers ---


def _searx(config: Any, seen: list[httpx.Request]) -> SearxngSearch:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path == "/config":
            if config is None:
                return httpx.Response(500)
            return httpx.Response(200, json={"engines": config})
        return httpx.Response(
            200,
            json={"results": [{"url": "https://blog.example.com/a", "title": "t", "content": "c"}]},
        )

    return SearxngSearch(httpx.Client(transport=httpx.MockTransport(handler)), "http://searx.test")


def test_searxng_pins_dates_with_google_when_enabled() -> None:
    seen: list[httpx.Request] = []
    s = _searx([{"name": "google", "enabled": True}, {"name": "bing", "enabled": True}], seen)
    res = s.search("poe2 party farm", after="2026-05-01", before="2026-05-08")
    search_req = next(r for r in seen if r.url.path == "/search")
    assert search_req.url.params["q"] == "poe2 party farm after:2026-05-01 before:2026-05-08"
    assert search_req.url.params["engines"] == "google"
    assert res[0].extra["date_pinned"] is True
    s.search("again", after="2026-05-01", before="2026-05-08")
    assert sum(r.url.path == "/config" for r in seen) == 1  # /config is cached


@pytest.mark.parametrize(
    "config", [[{"name": "google", "enabled": False}, {"name": "bing", "enabled": True}], None]
)
def test_searxng_without_date_engine_does_not_pin(config: Any) -> None:
    seen: list[httpx.Request] = []
    res = _searx(config, seen).search("q", after="2026-05-01", before="2026-05-08")
    req = next(r for r in seen if r.url.path == "/search")
    assert req.url.params["q"] == "q May 2026"  # month hint instead of operators
    assert "engines" not in req.url.params
    assert res[0].extra["date_pinned"] is False
    plain = _searx([{"name": "google"}], seen).search("q")  # normal searches are untouched
    assert plain[0].extra["date_pinned"] is False


def test_youtube_upload_date_filtering_probes_missing_dates() -> None:
    entries = [
        {"id": "inwindow001", "title": "in", "upload_date": "20260503"},
        {"id": "toolate0001", "title": "late", "upload_date": "20260610"},
        {"id": "needsprobe1", "title": "probe in"},
        {"id": "needsprobe2", "title": "probe out"},
        {"id": "needsprobe3", "title": "probe none"},
        {"id": "needsprobe4", "title": "over probe budget"},
    ]
    dates = {"needsprobe1": "20260506", "needsprobe2": "20260401", "needsprobe3": ""}
    probed: list[str] = []

    def info(url: str) -> dict[str, Any]:
        probed.append(url)
        vid = url.rsplit("=", 1)[-1]
        return {"upload_date": dates.get(vid, "20260504")}

    yt = YoutubeSearch(lambda q, n: entries, info, max_probe=3)
    res = yt.search("poe2 party", limit=10, after="2026-05-01", before="2026-05-08")
    assert [r.title for r in res] == ["in", "probe in"]
    assert [r.published_at for r in res] == ["2026-05-03", "2026-05-06"]
    assert len(probed) == 3  # needsprobe4 never probed: no trusted date, dropped
    # without a window nothing is filtered or probed
    probed.clear()
    assert len(YoutubeSearch(lambda q, n: entries, info).search("q", limit=10)) == 6
    assert probed == []


# --- publish-date extraction ---


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            '<meta property="article:published_time" content="2026-05-03T10:00:00Z">',
            "2026-05-03T10:00:00Z",
        ),
        ('<meta content="2026-05-04" property="article:published_time"/>', "2026-05-04"),
        ("<meta name='date' content='2026-05-05'>", "2026-05-05"),
        ('<meta itemprop="datePublished" content="2026-05-06">', "2026-05-06"),
        ('<meta name="DC.date.issued" content="2026-05-07">', "2026-05-07"),
        (
            '<script type="application/ld+json">'
            '{"@type":"Article","datePublished":"2026-05-08T08:00:00+02:00"}</script>',
            "2026-05-08T08:00:00+02:00",
        ),
        ('<p>x</p><time datetime="2026-05-09T12:00:00Z">May 9</time>', "2026-05-09T12:00:00Z"),
        # publish date beats modified date and later tags
        (
            '<meta property="article:modified_time" content="2026-06-01">'
            '<meta name="date" content="2026-05-10"><time datetime="2026-07-01">',
            "2026-05-10",
        ),
        # unparseable values are skipped in favour of the next source
        ('<meta name="date" content="soon"><time datetime="2026-05-11">', "2026-05-11"),
    ],
)
def test_extract_published_date(html: str, expected: str) -> None:
    assert extract_published_date(f"<html><head>{html}</head><body></body></html>") == expected


def test_extract_published_date_none() -> None:
    assert extract_published_date("<html><head><title>x</title></head></html>") is None
    assert (
        extract_published_date('<meta property="article:modified_time" content="2026-06-01">')
        is None
    )


def test_fetcher_fills_published_at_from_meta_and_firecrawl() -> None:
    page = (
        '<html><head><title>T</title><meta property="og:article:published_time" '
        'content="2026-05-02T09:00:00Z"></head><body><p>'
        + "party farming works. " * 40
        + "</p></body></html>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "fc.test":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "markdown": "# t\n" + "party farming " * 50,
                        "metadata": {
                            "datePublished": "2026-05-03",
                            "url": "https://fc.example.com/x",
                        },
                    },
                },
            )
        return httpx.Response(200, text=page, headers=HTML)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    direct = Fetcher(client, throttle=Throttle(0)).fetch("https://blog.example.com/post")
    assert direct.status == "ok" and direct.published_at == "2026-05-02T09:00:00Z"
    fc = Fetcher(client, firecrawl_url="http://fc.test", throttle=Throttle(0))
    assert fc.fetch("https://fc.example.com/x").published_at == "2026-05-03"


def test_youtube_timestamp_fallback_for_upload_date() -> None:
    f = Fetcher(
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))),
        ytdlp_info=lambda url: {"title": "T", "timestamp": 1777800000},  # 2026-05-03
        throttle=Throttle(0),
    )
    doc = f.fetch("https://www.youtube.com/watch?v=PQ2w-4QObMU")
    assert doc.published_at and doc.published_at.startswith("2026-05-0")


# --- pipeline (local backend) ---

Q = {
    "a": "Our week one carry runs breach with a ritualist aurabot",
    "b": "The early duo setup stacks rarity on the culler",
    "c": "Second week trio farm uses delirium with a banner",
    "d": "By week three the six man party farms expedition logbooks",
    "e": "An undated page about group farming with a culler",
}
URLS = {k: f"https://blog.example.com/{k}" for k in Q}


class DatedSearch:
    """Returns every candidate whose date is inside the requested window (or undated+pinned)."""

    def __init__(self, results: list[SearchResult]) -> None:
        self.results = results
        self.calls: list[tuple[str, str | None, str | None]] = []

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        time_range: str | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> list[SearchResult]:
        self.calls.append((query, after, before))
        out = []
        for r in self.results:
            day = (r.published_at or "")[:10]
            if not day or (after and day < after) or (before and day > before):
                if day:
                    continue
            out.append(SearchResult(**{**r.__dict__, "extra": dict(r.extra)}))
        return out


def _result(key: str, published: str | None, **extra: Any) -> SearchResult:
    r = make_result(
        URLS[key], f"Forbidden Rites party farming {key}", "group duo party", published=published
    )
    r.extra.update(extra)
    return r


def _extraction(key: str) -> DocExtraction:
    return DocExtraction.model_validate(
        {
            "relevant": True,
            "methods": [{"name": f"Method {key}", "evidence_quote": Q[key]}],
        }
    )


def _local_world(conn: sqlite3.Connection) -> tuple[int, DatedSearch, FakeFetcher, str]:
    # search dates claim everything is early; the fetched page's own date is what counts
    results = [
        _result("a", "2026-05-03"),
        _result("b", "2026-05-06"),  # search says week-1 ...
        _result("c", "2026-05-10"),
        _result("d", "2026-05-20"),
        _result("e", None, date_pinned=True),
    ]
    docs = {
        URLS["a"]: make_doc(URLS["a"], Q["a"] + " in Forbidden Rites.", published_at="2026-05-03"),
        URLS["b"]: make_doc(URLS["b"], Q["b"] + " in Forbidden Rites.", published_at="2026-06-20"),
        URLS["c"]: make_doc(URLS["c"], Q["c"] + " in Forbidden Rites.", published_at="2026-05-10"),
        URLS["d"]: make_doc(URLS["d"], Q["d"] + " in Forbidden Rites.", published_at="2026-05-20"),
        URLS["e"]: make_doc(URLS["e"], Q["e"] + " in Forbidden Rites."),
    }
    search = DatedSearch(results)
    fetcher = FakeFetcher(docs)
    cfg = settings(research_max_fetches=9, research_max_queries=9)
    deps = make_deps({"searxng-general": search}, fetcher, FakeLlm(_llm), expand_queries=False)  # type: ignore[arg-type]
    run_id = start_run(conn, "forbiddenrites", mode="backtest")
    status = execute_run(conn, run_id, deps, cfg)
    return run_id, search, fetcher, status


def _llm(cls: type, user: str) -> Any:
    if cls is not DocExtraction:  # merge-time yes/no questions: never the same entity
        return cls(same=False) if cls.__name__ == "SameAnswer" else cls(contradict=False)
    for key, url in URLS.items():
        if f"Document URL: {url}" in user:
            return _extraction(key)
    raise AssertionError(user[:200])


def test_local_backtest_targets_windows_and_filters_by_page_date(conn: sqlite3.Connection) -> None:
    run_id, search, fetcher, status = _local_world(conn)
    assert status == "done"
    # every window got its own date-bounded queries
    ranges = {(after, before) for _, after, before in search.calls}
    assert ranges == {
        ("2026-05-01", "2026-05-08"),
        ("2026-05-08", "2026-05-15"),
        ("2026-05-15", "2026-05-29"),
    }
    stats = json.loads(
        conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (run_id,)).fetchone()[0]
    )
    w = stats["windows"]
    assert set(w) == {"week-1", "week-2", "week-4"}
    assert w["week-1"]["budget"] > w["week-2"]["budget"] > w["week-4"]["budget"]
    assert sum(x["budget"] for x in w.values()) == 9
    assert all(x["fetched"] <= x["budget"] for x in w.values())
    assert stats["fetched"] == sum(x["fetched"] for x in w.values())
    assert w["week-1"]["off_window"] == 1  # b: the page itself was published in June
    assert w["week-1"]["items"] == 1  # a
    assert w["week-2"]["items"] == 1 and w["week-4"]["items"] == 1  # c, d
    assert sum(x["undated"] for x in w.values()) >= 1  # e is pinned by the engine but has no date
    # only in-window documents were extracted
    names = {m["name"] for m in kb.list_methods(conn, league_id(conn))}
    assert names == {"Method a", "Method c", "Method d"}
    # sources carry the real page date
    dates = {
        r["url"]: r["published_at"] for r in conn.execute("SELECT url, published_at FROM sources")
    }
    assert dates[URLS["c"]] == "2026-05-10T00:00:00Z"


def test_window_budget_caps_fetches_per_window(conn: sqlite3.Connection) -> None:
    results = []
    docs = {}
    for i in range(8):  # eight week-1 candidates, budget for week-1 is 4 of 9
        url = f"https://blog.example.com/early{i}"
        r = make_result(
            url, f"Forbidden Rites party farming {i}", "group duo", published="2026-05-03"
        )
        results.append(r)
        docs[url] = make_doc(url, "nothing useful here at all " * 5, published_at="2026-05-03")
    search = DatedSearch(results)
    fetcher = FakeFetcher(docs)
    llm = FakeLlm(lambda cls, user: DocExtraction.model_validate({"relevant": False}))
    deps = make_deps({"searxng-general": search}, fetcher, llm, expand_queries=False)  # type: ignore[arg-type]
    run_id = start_run(conn, "forbiddenrites", mode="backtest")
    status = execute_run(
        conn, run_id, deps, settings(research_max_fetches=9, research_max_queries=9)
    )
    assert status == "done"
    stats = json.loads(
        conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (run_id,)).fetchone()[0]
    )
    assert stats["windows"]["week-1"]["fetched"] == stats["windows"]["week-1"]["budget"] == 4
    assert len(fetcher.fetched) == 4


def test_normal_mode_unchanged(conn: sqlite3.Connection) -> None:
    run_id = start_run(conn, "forbiddenrites")
    search = DatedSearch([])
    execute_run(
        conn,
        run_id,
        make_deps({"searxng-general": search}, FakeFetcher(), FakeLlm(_llm), expand_queries=False),
        settings(),
    )  # type: ignore[arg-type]
    stats = json.loads(
        conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (run_id,)).fetchone()[0]
    )
    assert "windows" not in stats
    assert all(after is None and before is None for _, after, before in search.calls)


# --- agent backend ---


class Runner:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.items = items
        self.prompts: list[str] = []
        self.total_cost_usd = 0.0

    def run_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        self.prompts.append(prompt)
        return {"items": self.items}


def _agent_item(key: str, published: str | None) -> dict[str, Any]:
    return {
        "source_url": URLS[key],
        "source_title": key,
        "published_at": published,
        "relevant": True,
        "methods": [{"name": f"Method {key}", "evidence_quote": Q[key]}],
    }


def test_agent_backtest_prompt_and_date_gating(conn: sqlite3.Connection) -> None:
    docs = {
        URLS["a"]: make_doc(
            URLS["a"], Q["a"] + " yes.", published_at="2026-05-03"
        ),  # real date: in
        URLS["b"]: make_doc(URLS["b"], Q["b"] + " yes.", published_at="2026-06-20"),  # real: out
        URLS["c"]: make_doc(URLS["c"], Q["c"] + " yes."),  # page shows no date
        URLS["d"]: make_doc(URLS["d"], Q["d"] + " yes."),  # no date anywhere
        URLS["e"]: make_doc(URLS["e"], Q["e"] + " yes."),  # no page date; agent date out of window
    }
    runner = Runner(
        [
            _agent_item("a", "2026-05-03"),
            _agent_item("b", "2026-05-04"),  # agent lies; the fetched page wins
            _agent_item("c", "2026-05-02"),  # agent date only: kept but flagged unverified
            _agent_item("d", None),
            _agent_item("e", "2026-09-01"),
        ]
    )
    deps = make_deps({}, FakeFetcher(docs), None, runner, expand_queries=False)
    run_id = start_run(conn, "forbiddenrites", mode="backtest", backend="claude-code")
    cfg = settings(research_max_claude_sessions=3, research_max_fetches=9, research_max_queries=12)
    assert execute_run(conn, run_id, deps, cfg) == "done"

    assert len(runner.prompts) == 3  # one session per window
    p1, p2, p3 = runner.prompts
    assert "2026-05-01 to 2026-05-08" in p1 and "2026-05-08 to 2026-05-15" in p2
    assert "2026-05-15 to 2026-05-29" in p3
    for p in runner.prompts:
        assert "PUBLISHED between" in p and "published_at" in p and "SKIP" in p
        assert "Never guess a date" in p

    lid = league_id(conn)
    assert {m["name"] for m in kb.list_methods(conn, lid)} == {"Method a", "Method c"}
    flags = {
        r["name"]: json.loads(r["data_json"]).get("date_from_agent")
        for r in conn.execute(
            "SELECT m.name, c.data_json FROM claims c JOIN farm_methods m ON m.id = c.entity_id "
            "WHERE c.entity_type = 'method'"
        )
    }
    assert flags == {"Method a": None, "Method c": True}
    stats = json.loads(
        conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (run_id,)).fetchone()[0]
    )
    w1 = stats["windows"]["week-1"]
    assert w1["off_window"] >= 1 and w1["undated"] >= 1 and w1["items"] == 2
    assert stats["claude_sessions"] == 3


def test_window_candidates_let_undated_bilibili_through_for_page_date_check() -> None:
    from collections import defaultdict
    from datetime import UTC, datetime

    from poe2gp.research.pipeline import _window_candidates
    from poe2gp.research.windows import Window

    class _Stub:
        def __init__(self) -> None:
            self.stats: dict[str, Any] = defaultdict(int)

        def wstat(self, _w: Window) -> dict[str, Any]:
            return self.stats

    w = Window("week-1", datetime(2026, 5, 1, tzinfo=UTC), datetime(2026, 5, 8, tzinfo=UTC), True)
    hits = [
        make_result("https://www.bilibili.com/video/BV1a", "v"),  # undated, date on page
        make_result("https://tieba.baidu.com/p/1", "t"),  # undated, no reliable page date
        make_result("https://www.reddit.com/r/x/comments/abc/", "r", kind="reddit"),
    ]
    run = _Stub()
    kept = _window_candidates(run, w, hits)  # type: ignore[arg-type]
    assert [h.url for h in kept] == ["https://www.bilibili.com/video/BV1a"]
    assert kept[0].extra["window"] == "week-1"
    assert run.stats["dropped_by_date"] == 2
