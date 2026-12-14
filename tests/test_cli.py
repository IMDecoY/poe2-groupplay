from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

import httpx
import pytest
from research.helpers import FakeLlm, make_deps  # tests/research is a package under tests/
from research.test_pipeline import EXTRACTIONS, R_URL, _handler, _world

from poe2gp import db, kb, leagues
from poe2gp.cli import InviteRedactingFilter, main
from poe2gp.config import Settings
from poe2gp.research.report import markdown_to_html

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def cfg(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        research_max_queries=8,
        research_max_fetches=10,
        research_max_videos=5,
    )


@pytest.fixture
def conn(cfg: Settings) -> sqlite3.Connection:
    db.init_db(cfg)
    c = db.connect(cfg.db_path)
    c.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, status, ninja_url, trade_id) VALUES "
        "('forbiddenrites', 'Forbidden Rites', '0.5.0', '2026-05-01T00:00:00Z', 'current', "
        "'forbiddenrites', 'Forbidden Rites')"
    )
    c.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, end_at, status, ninja_url, trade_id) "
        "VALUES ('runesofaldur', 'Runes of Aldur', '0.4.0', '2026-01-10T00:00:00Z', "
        "'2026-04-20T00:00:00Z', 'legacy', 'runesofaldur', 'Runes of Aldur')"
    )
    c.execute("INSERT INTO leagues (slug, name, status) VALUES ('standard', 'Standard', 'current')")
    return c


def _factory():
    search, fetcher = _world()
    extractions = dict(EXTRACTIONS)
    build_ex = EXTRACTIONS[R_URL].model_copy(deep=True)
    build_ex.builds[0].key_items = ["Gravebind"]
    extractions[R_URL] = build_ex
    llm = FakeLlm(_handler(extractions))
    return lambda cfg, backend: make_deps(search, fetcher, llm), fetcher


def test_research_report(
    cfg: Settings, conn: sqlite3.Connection, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    factory, _ = _factory()
    out = tmp_path / "out.md"
    html_out = tmp_path / "out.html"
    rc = main(
        ["research", "--league", "forbiddenrites", "--report", str(out), "--html", str(html_out)],
        settings=cfg,
        deps_factory=factory,
    )
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "[plan]" in stdout and "[search]" in stdout and "[rank]" in stdout
    assert "[extract]" in stdout and "[score]" in stdout and "[report]" in stdout
    assert "[merge]" not in stdout
    assert "run #1 done: fetched 4" in stdout and f"report written to {out}" in stdout

    report = out.read_text(encoding="utf-8")
    assert "## Top group-play methods" in report
    assert "Ritualist Aurabot Duo" in report
    assert "https://www.pathofexile.com/trade2/search/poe2/Forbidden%20Rites?q=" in report
    assert "Gravebind" in report and "https://poe2db.tw/us/Gravebind" in report
    assert "https://poe.ninja/poe2/builds/forbiddenrites?class=Witch&skills=Presence" in report
    assert "items=Gravebind" in report
    assert "[find players on poe.ninja]" in report and "## Run stats" in report
    assert report.index("## Top group-play methods") < report.index("## Builds")
    assert report.index("## Builds") < report.index("## Mechanics") < report.index("## Run stats")
    assert "first seen 2026-05-30" in report
    assert "time machine" not in report  # current league
    assert html_out.read_text(encoding="utf-8").startswith("<!doctype html>")

    # CLI options reach the run: --max-fetches 1 -> budget_exhausted (still rc 0)
    factory2, fetcher2 = _factory()
    rc = main(
        ["research", "--league", "forbiddenrites", "--max-fetches", "1", "--mode", "normal"],
        settings=cfg,
        deps_factory=factory2,
    )
    assert rc == 0 and len(fetcher2.fetched) == 1
    assert "budget_exhausted" in capsys.readouterr().out

    # unknown league / run in progress
    assert main(["research", "--league", "nope"], settings=cfg, deps_factory=factory) == 2
    from poe2gp.research.pipeline import start_run

    start_run(conn, "forbiddenrites")
    assert main(["research", "--league", "forbiddenrites"], settings=cfg, deps_factory=factory) == 3
    assert "run in progress" in capsys.readouterr().err


def test_report_rerender(
    cfg: Settings, conn: sqlite3.Connection, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    factory, _ = _factory()
    assert main(["research", "--league", "forbiddenrites"], settings=cfg, deps_factory=factory) == 0
    capsys.readouterr()
    stored = conn.execute("SELECT report_md FROM research_runs WHERE id = 1").fetchone()[0]

    assert main(["report", "--run", "1"], settings=cfg) == 0
    assert capsys.readouterr().out == stored

    out = tmp_path / "again.md"
    html_out = tmp_path / "again.html"
    assert (
        main(["report", "--run", "1", "--out", str(out), "--html", str(html_out)], settings=cfg)
        == 0
    )
    assert out.read_text(encoding="utf-8") == stored
    assert "<h1>Research run #1: Forbidden Rites</h1>" in html_out.read_text(encoding="utf-8")

    # re-rendering picks up later KB changes (e.g. a new trend)
    mid = kb.list_methods(conn, 1)[0]["id"]
    conn.execute("UPDATE farm_methods SET trend_score = 3.5 WHERE id = ?", (mid,))
    assert main(["report", "--run", "1"], settings=cfg) == 0
    assert "## Emerging" not in capsys.readouterr().out  # high trend alone is not enough
    from datetime import UTC, datetime, timedelta

    fresh = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for i in (1, 2):  # two independent verified sources inside 72 h
        sid = kb.upsert_source(conn, url=f"https://fresh/{i}", kind="reddit", published_at=fresh)
        kb.add_claim(conn, source_id=sid, league_id=1, entity_type="method", entity_id=mid,
                     quote="q", quote_verified=1.0)  # fmt: skip
    assert main(["report", "--run", "1"], settings=cfg) == 0
    assert "## Emerging (trend >= 2" in capsys.readouterr().out

    assert main(["report", "--run", "42"], settings=cfg) == 2
    assert "not found" in capsys.readouterr().err


def test_backtest_cli(
    cfg: Settings, conn: sqlite3.Connection, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lid = 2
    m = kb.create_method(conn, lid, name="Duo Aurabot", confidence=0.7)
    for i, day in enumerate(("2026-01-12", "2026-01-15"), 1):
        sid = kb.upsert_source(conn, url=f"https://x/{i}", kind="reddit", published_at=day)
        kb.add_claim(conn, source_id=sid, league_id=lid, entity_type="method", entity_id=m,
                     quote="q", quote_verified=1.0)  # fmt: skip
    out = tmp_path / "bt.md"
    assert main(["backtest", "--league", "runesofaldur", "--out", str(out)], settings=cfg) == 0
    text = out.read_text(encoding="utf-8")
    assert "# Backtest: Runes of Aldur" in text and "| 1 | Duo Aurabot | week-1 |" in text
    assert "timemachine=week-1" in text
    capsys.readouterr()

    assert main(["backtest", "--league", "runesofaldur"], settings=cfg) == 0
    assert "Duo Aurabot" in capsys.readouterr().out
    # no start_at -> clear error, non-zero
    assert main(["backtest", "--league", "standard"], settings=cfg) == 2
    assert "no start_at" in capsys.readouterr().err
    assert main(["backtest", "--league", "nope"], settings=cfg) == 2


def test_legacy_report_has_time_machine_links(
    cfg: Settings, conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    for i in range(4):
        b = kb.create_build(
            conn,
            2,
            name=f"Build {i}",
            ascendancy="Ritualist",
            confidence=0.9 - i / 10,
            group_score=0.8,
        )
        kb.set_build_skills(conn, b, [{"skill_name": "Presence"}])
    run = conn.execute(
        "INSERT INTO research_runs (league_id, backend, status) VALUES (2, 'local', 'done')"
    ).lastrowid
    assert main(["report", "--run", str(run)], settings=cfg) == 0
    text = capsys.readouterr().out
    assert text.count("poe.ninja time machine") == 3  # top 3 builds only
    assert "timemachine=week-1" in text and "timemachine=week-4" in text


def test_leagues_sync_cli(
    cfg: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    index = json.loads((FIXTURES / "ninja_index_state.json").read_text())
    trade = json.loads((FIXTURES / "trade2_leagues.json").read_text())

    def make(fail: bool):
        def handler(request: httpx.Request) -> httpx.Response:
            if fail:
                raise httpx.ConnectError("boom", request=request)
            if str(request.url) == leagues.NINJA_INDEX_URL:
                return httpx.Response(200, json=index)
            if str(request.url) == leagues.TRADE_LEAGUES_URL:
                return httpx.Response(200, json=trade)
            return httpx.Response(404)

        return lambda settings: httpx.Client(transport=httpx.MockTransport(handler))

    assert main(["leagues", "sync"], settings=cfg, client_factory=make(False)) == 0
    assert "leagues sync:" in capsys.readouterr().out
    conn = db.connect(cfg.db_path)
    names = {r["name"] for r in conn.execute("SELECT name FROM leagues")}
    assert "Conquerors of Wraeclast" in names and "Forbidden Rites" in names
    # idempotent
    assert main(["leagues", "sync"], settings=cfg, client_factory=make(False)) == 0
    assert "0 added" in capsys.readouterr().out

    assert main(["leagues", "sync"], settings=cfg, client_factory=make(True)) == 1
    assert "sync failed" in capsys.readouterr().err


def test_seed_cli(cfg: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["seed"], settings=cfg) == 0
    assert "seed loaded" in capsys.readouterr().out


def test_html_escapes(cfg: Settings, conn: sqlite3.Connection, tmp_path: Path) -> None:
    evil = "<script>alert(1)</script>"
    mid = kb.create_method(conn, 1, name=f"Evil {evil}", confidence=0.5, summary=evil)
    kb.set_method_roles(
        conn, mid, [{"role": "carry", "count": 1, "build_hint": '"><img src=x onerror=alert(1)>'}]
    )
    sid = kb.upsert_source(
        conn, url="javascript:alert(1)", kind="other", title=f"[x](javascript:alert(2)) {evil}"
    )
    kb.add_claim(conn, source_id=sid, league_id=1, entity_type="method", entity_id=mid,
                 quote=f'"><img src=x onerror=alert(1)> {evil}', quote_verified=1.0)  # fmt: skip
    ok = kb.upsert_source(conn, url="https://example.org/a?x=1&y=2", kind="guide", title="Fine")
    kb.add_claim(conn, source_id=ok, league_id=1, entity_type="method", entity_id=mid,
                 quote="plain", quote_verified=1.0)  # fmt: skip
    run = conn.execute(
        "INSERT INTO research_runs (league_id, backend, status) VALUES (1, 'local', 'done')"
    ).lastrowid

    out = tmp_path / "r.html"
    assert main(["report", "--run", str(run), "--html", str(out)], settings=cfg) == 0
    page = out.read_text(encoding="utf-8")
    assert "<script>" not in page and "<img" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert 'href="javascript' not in page.lower()
    assert '<a href="https://example.org/a?x=1&amp;y=2"' in page
    assert "<style>" in page and "<title>Research run" in page

    # generic converter: nested bullets, tables, headings
    h = markdown_to_html(
        "# T <b>\n\n- a\n  - [l](https://e.org/x)\n- b\n\n| h1 | h2 |\n|---|---|\n| 1 | <2> |\n"
    )
    assert "<h1>T &lt;b&gt;</h1>" in h
    assert '<ul><li>a</li><ul><li><a href="https://e.org/x"' in h.replace("\n", "")
    assert "<th>h1</th>" in h and "<td>&lt;2&gt;</td>" in h


def test_reprocess_ignores_caches(
    cfg: Settings, conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    search, fetcher = _world()
    llm = FakeLlm(_handler())

    def factory(c: Settings, backend: str):
        return make_deps(search, fetcher, llm, expand_queries=False)

    def run(*extra: str) -> dict:
        assert main(["research", "--league", "forbiddenrites", *extra], settings=cfg,
                    deps_factory=factory) == 0  # fmt: skip
        capsys.readouterr()
        rid = conn.execute("SELECT MAX(id) FROM research_runs").fetchone()[0]
        return json.loads(
            conn.execute("SELECT stats_json FROM research_runs WHERE id = ?", (rid,)).fetchone()[0]
        )

    first = run()
    calls = llm.count("DocExtraction")
    assert first["unchanged"] == 0 and calls == 4
    n_claims = conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0]

    assert run()["unchanged"] == 4 and llm.count("DocExtraction") == calls  # cached

    again = run("--reprocess")
    assert again["unchanged"] == 0 and llm.count("DocExtraction") == calls + 4
    # re-reading is harmless: identical claims are not duplicated
    assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == n_claims


def _record(args: object) -> logging.LogRecord:
    return logging.LogRecord("uvicorn.access", logging.INFO, "f", 1, "GET /invite/abc", args, None)


def test_invite_redacting_filter_non_tuple_args() -> None:
    f = InviteRedactingFilter()
    none_rec = _record(None)
    dict_rec = _record(({"code": "abc"},))  # LogRecord unwraps a single mapping arg
    assert f.filter(none_rec) is True
    assert f.filter(dict_rec) is True
    assert none_rec.args is None and dict_rec.args == {"code": "abc"}


def test_invite_redacting_filter_tuple_args() -> None:
    f = InviteRedactingFilter()
    rec = _record(("/invite/abc", 200))
    assert f.filter(rec) is True
    assert rec.args == ("/invite/<redacted>", 200)


def test_gear_cli(
    cfg: Settings,
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from research.helpers import FakeFetcher, FakeSearch, make_doc, make_result

    from poe2gp.research import pob as pob_mod
    from poe2gp.research.pipeline import start_run
    from poe2gp.research.pob import PobBuild, PobGemGroup, PobItem

    conn.execute("UPDATE leagues SET patch = '0.2' WHERE slug = 'forbiddenrites'")
    lid = conn.execute("SELECT id FROM leagues WHERE slug = 'forbiddenrites'").fetchone()["id"]
    bid = kb.create_build(conn, lid, name="Ritualist", ascendancy="Ritualist", confidence=0.5)
    kb.add_build_skills(conn, bid, [{"skill_name": "Whirling Slash"}])  # text main skill
    url = "https://pobb.in/abcdef"
    title = "Level 90 Whirling Slash Ritualist [PoE 2]"
    doc = make_doc(url, f"{title}\nPath of Building code:\neN{'A' * 300}", kind="pob", title=title)
    built = PobBuild(
        "Huntress", "Ritualist", 90, "0.2", "Whirling Slash",
        (PobItem("Headhunter", "Heavy Belt", "unique", "Belt", (), ("+1 mod",)),),
        (PobGemGroup(None, True, ("Whirling Slash", "Fortify")),),
    )  # fmt: skip
    monkeypatch.setattr(pob_mod, "decode", lambda code: built, raising=False)
    fetcher = FakeFetcher({url: doc})
    search = FakeSearch([make_result(url, title)])
    factory = lambda c, b: make_deps({"searxng-general": search}, fetcher)  # noqa: E731
    rc = main(["gear", "--league", "forbiddenrites"], settings=cfg, deps_factory=factory)
    assert rc == 0
    out = capsys.readouterr().out
    assert "[gear]" in out and "1 builds, 1 PoB pages (1 matched)" in out
    assert kb.get_build(conn, bid)["pob_count"] == 1
    # unknown league; a running run blocks it; --build ignores the 24 h window
    assert main(["gear", "--league", "nope"], settings=cfg, deps_factory=factory) == 2
    assert main(["gear", "--league", "forbiddenrites", "--build", str(bid)], settings=cfg,
                deps_factory=factory) == 0  # fmt: skip
    assert "1 builds" in capsys.readouterr().out
    start_run(conn, "forbiddenrites")
    assert main(["gear", "--league", "forbiddenrites"], settings=cfg, deps_factory=factory) == 3


def test_tidy_methods_command(cfg: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    c = db.connect(cfg.db_path)
    db.migrate(c)
    c.execute("INSERT INTO leagues (slug, name, status) VALUES ('fr', 'FR', 'current')")
    lid = c.execute("SELECT id FROM leagues").fetchone()[0]
    kb.create_method(c, lid, name="Ritual duo", mechanics_json=["ritual", "464% item rarity"])
    kb.create_method(
        c, lid, name="Six totem accountants", mechanics_json=["Meme six-character party"]
    )
    kb.create_method(c, lid, name="Maybe", mechanics_json=["a joke gem that is great"])
    c.commit()
    c.close()
    assert main(["tidy-methods"], settings=cfg) == 0
    out = capsys.readouterr().out
    assert "3 method(s) checked, 3 changed" in out and "1 rejected" in out
    assert "rejected #2 Six totem accountants" in out
    assert "candidate (not rejected) #3 Maybe" in out
    assert main(["tidy-methods"], settings=cfg) == 0
    assert "0 changed" in capsys.readouterr().out
