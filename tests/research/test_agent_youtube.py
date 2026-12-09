"""Hybrid recall: the agent backends first run the local YouTube pass (real upload dates)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest

from poe2gp import kb
from poe2gp.research.errors import BackendUnavailable
from poe2gp.research.pipeline import execute_run, start_run
from poe2gp.research.schemas import DocExtraction
from poe2gp.research.types import SearchResult

from .helpers import FakeFetcher, FakeLlm, FakeSearch, league_id, make_deps, make_doc, make_result
from .helpers import settings as make_settings

Y_IN = "https://www.youtube.com/watch?v=INWINDOW001"
Y_OUT = "https://www.youtube.com/watch?v=OUTWINDOW02"
A_URL = "https://maxroll.gg/poe2/party-guide"
Y_QUOTE = "the culler stands behind the carry while the aurabot keeps presence up"
A_QUOTE = "Pair a Ritualist aurabot with a fast carry"
Y_DATE = "2026-05-03T10:00:00Z"


def _video(url: str, published: str | None) -> SearchResult:
    return make_result(
        url, "Forbidden Rites party farm", "group duo party", kind="youtube", published=published
    )


def _llm_handler(cls: type, user: str) -> Any:
    if cls is not DocExtraction:
        return cls(same=False) if cls.__name__ == "SameAnswer" else cls(contradict=False)
    if f"Document URL: {Y_IN}" in user:
        return DocExtraction.model_validate(
            {
                "relevant": True,
                "methods": [{"name": "Video Culler Duo", "evidence_quote": Y_QUOTE}],
            }
        )
    raise AssertionError(user[:200])


class _Runner:
    def __init__(self, items: list[dict[str, Any]] | None = None) -> None:
        self.items = items or []
        self.prompts: list[str] = []
        self.total_cost_usd = 0.0

    def run_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        self.prompts.append(prompt)
        return {"items": self.items}


class _AnyDateSearch(FakeSearch):
    """Ignores the date bounds: the pipeline's own gate must do the filtering."""

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        time_range: str | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> list[SearchResult]:
        return super().search(query, limit=limit, time_range=time_range)


class _BrokenSearch:
    def __init__(self) -> None:
        self.calls = 0

    def search(self, query: str, **kw: Any) -> list[SearchResult]:
        self.calls += 1
        raise RuntimeError("yt-dlp exploded")


def _fetcher() -> FakeFetcher:
    return FakeFetcher(
        {
            Y_IN: make_doc(
                Y_IN,
                f"welcome back, {Y_QUOTE}, and remember to loot",
                kind="youtube",
                title="Duo farm",
                published_at=Y_DATE,
            ),
            Y_OUT: make_doc(Y_OUT, "late video", kind="youtube", published_at="2026-06-20"),
            A_URL: make_doc(A_URL, f"Intro. {A_QUOTE}, then juice maps.", kind="guide"),
        }
    )


def _claude_item() -> dict[str, Any]:
    return {
        "source_url": A_URL,
        "source_title": "Guide",
        "relevant": True,
        "published_at": "2026-05-28",
        "methods": [{"name": "Aurabot Carry Duo", "evidence_quote": A_QUOTE}],
    }


def _stats(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (run_id,)).fetchone()
    return json.loads(row[0])  # type: ignore[no-any-return]


def _errors(conn: sqlite3.Connection, run_id: int) -> list[str]:
    return [
        r["message"]
        for r in conn.execute(
            "SELECT message FROM research_run_events WHERE run_id = ? AND level = 'error'",
            (run_id,),
        )
    ]


def test_agent_merges_youtube_pass_and_claude_sessions(conn: sqlite3.Connection) -> None:
    yt = FakeSearch([_video(Y_IN, Y_DATE)])
    runner = _Runner([_claude_item()])
    fetcher = _fetcher()
    deps = make_deps({"youtube": yt}, fetcher, FakeLlm(_llm_handler), runner)
    run_id = start_run(conn, "forbiddenrites", backend="claude-code")
    cfg = make_settings(research_max_claude_sessions=1)
    assert execute_run(conn, run_id, deps, cfg) == "done"

    assert yt.queries and all(q.startswith("poe2 ") for q in yt.queries)
    assert len(runner.prompts) == 1
    methods = {m["name"]: m for m in kb.list_methods(conn, league_id(conn))}
    assert set(methods) == {"Video Culler Duo", "Aurabot Carry Duo"}
    claim = kb.claims_for(conn, "method", methods["Video Culler Duo"]["id"])[0]
    assert claim["published_at"].startswith("2026-05-03")  # the video's real upload date
    assert claim["quote_verified"] == 1.0
    stats = _stats(conn, run_id)
    assert stats["youtube_pass"]["fetched"] == 1 and stats["youtube_pass"]["items"] == 1
    assert stats["youtube_pass"]["relevant"] == 1 and stats["youtube_pass"]["queries"] >= 1
    assert stats["youtube_pass"]["results"] >= 1
    assert stats["claude_sessions"] == 1 and stats["fetched"] == 1  # own budgets
    assert stats["items"] == 2
    assert fetcher.fetched.count(Y_IN) == 1


@pytest.mark.parametrize("failure", ["llm-down", "search-raises"])
def test_failing_youtube_pass_does_not_fail_the_run(conn: sqlite3.Connection, failure: str) -> None:
    runner = _Runner([_claude_item()])
    if failure == "llm-down":

        def llm(cls: type, user: str) -> Any:
            if cls is DocExtraction:
                return BackendUnavailable("qwen down")
            return _llm_handler(cls, user)

        yt: Any = FakeSearch([_video(Y_IN, Y_DATE)])
        expect = "youtube pass skipped: BackendUnavailable: qwen down"
    else:
        llm, yt, expect = _llm_handler, _BrokenSearch(), "yt-dlp exploded"
    deps = make_deps({"youtube": yt}, _fetcher(), FakeLlm(llm), runner)
    run_id = start_run(conn, "forbiddenrites", backend="claude-code")
    status = execute_run(conn, run_id, deps, make_settings(research_max_claude_sessions=1))
    assert status == "done"
    assert len(runner.prompts) == 1
    assert [m["name"] for m in kb.list_methods(conn, league_id(conn))] == ["Aurabot Carry Duo"]
    assert any(expect in e for e in _errors(conn, run_id))
    assert "youtube_pass" in _stats(conn, run_id)


def test_windowed_backtest_does_not_fetch_off_window_video(conn: sqlite3.Connection) -> None:
    yt = _AnyDateSearch([_video(Y_IN, Y_DATE), _video(Y_OUT, "2026-06-20")])
    runner = _Runner()
    fetcher = _fetcher()
    deps = make_deps({"youtube": yt}, fetcher, FakeLlm(_llm_handler), runner)
    run_id = start_run(conn, "forbiddenrites", mode="backtest", backend="claude-code")
    cfg = make_settings(research_max_claude_sessions=3, research_max_queries=12)
    assert execute_run(conn, run_id, deps, cfg) == "done"

    assert Y_OUT not in fetcher.fetched and fetcher.fetched.count(Y_IN) == 1
    assert len(runner.prompts) == 3
    stats = _stats(conn, run_id)
    w1 = stats["windows"]["week-1"]
    assert w1["dropped_by_date"] >= 1 and w1["youtube_fetched"] == 1 and w1["items"] == 1
    assert stats["youtube_pass"]["fetched"] == 1
    methods = kb.list_methods(conn, league_id(conn))
    assert [m["name"] for m in methods] == ["Video Culler Duo"]


def test_zero_youtube_fetches_disables_the_pass(conn: sqlite3.Connection) -> None:
    yt = FakeSearch([_video(Y_IN, Y_DATE)])
    runner = _Runner([_claude_item()])
    deps = make_deps({"youtube": yt}, _fetcher(), FakeLlm(_llm_handler), runner)
    run_id = start_run(conn, "forbiddenrites", backend="claude-code")
    cfg = make_settings(research_max_claude_sessions=1, research_agent_youtube_fetches=0)
    assert execute_run(conn, run_id, deps, cfg) == "done"
    assert yt.queries == []
    assert len(runner.prompts) == 1
    assert "youtube_pass" not in _stats(conn, run_id)
