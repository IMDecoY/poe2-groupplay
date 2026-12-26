"""CLI tests for ``poe2gp planner ...`` and ``poe2gp pob fetch`` (spec T3)."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from poe2gp import cli, db
from poe2gp.cli import main
from poe2gp.config import Settings
from poe2gp.pob_engine.codec import xml_to_code
from poe2gp.pob_engine.types import EvalResult, Swap

CODE = xml_to_code("<PathOfBuilding2><Character Name='Test'/></PathOfBuilding2>")
ROOT = Path(__file__).resolve().parent.parent


class FakeEngine:
    """Canned engine: TotalEHP = 60000 + 1000 per swap + 10 per custom mod."""

    def __init__(self, available: bool = True) -> None:
        self._available = available
        self.closed = False
        self.base = 60_000.0

    def available(self) -> bool:
        return self._available

    def close(self) -> None:
        self.closed = True

    def evaluate(
        self, pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()
    ) -> EvalResult:
        total = self.base + 1000 * len(swaps) + 10 * len(custom_mods)
        return EvalResult(
            stats={"TotalEHP": total, "Life": 5000.0, "LightningResist": 75.0},
            sources={"ColdResist": [("Tree: Prism Guard", 15.0)]},
            slots={"Weapon 2": f"Item-{len(swaps)}"},
            sockets={"Weapon 2": {"count": 1, "runes": []}},
            info={"className": "Monk"},
        )

    def list_slots(self, pob_xml: str) -> list[str]:
        return ["Weapon 2"]

    def apply_swaps(self, pob_xml: str, swaps: Sequence[Swap]) -> str:
        return pob_xml


@pytest.fixture
def cfg(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, pob_dir=tmp_path / "pobdir")


@pytest.fixture
def conn(cfg: Settings) -> sqlite3.Connection:
    db.init_db(cfg)
    c = db.connect(cfg.db_path)
    c.execute("INSERT INTO leagues (slug, name, status) VALUES ('lg', 'League', 'current')")
    c.execute("INSERT INTO users (username, pw_hash, is_admin) VALUES ('alice', 'x', 0)")
    c.commit()
    yield c
    c.close()


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    fake = FakeEngine()
    monkeypatch.setattr(cli, "_engine_factory", lambda cfg: fake)
    return fake


@pytest.fixture
def code_file(tmp_path: Path) -> Path:
    path = tmp_path / "build.code"
    path.write_text(CODE, encoding="utf-8")
    return path


def run(cfg: Settings, *argv: str) -> int:
    return main(list(argv), settings=cfg)


def create_plan(cfg: Settings, code_file: Path) -> None:
    assert (
        run(
            cfg,
            "planner",
            "create",
            "--league",
            "lg",
            "--owner",
            "alice",
            "--title",
            "Monk",
            "--code-file",
            str(code_file),
        )
        == 0
    )


def write_json(path: Path, data: Any) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


STEPS = [
    {"title": "Nightfall", "kind": "gear", "slot": "Weapon 2", "item_text": "Nightfall text"},
    {"title": "Cold jewel", "kind": "jewel", "custom_mods": ["+10% cold resistance"]},
    {"title": "Respec", "kind": "tree", "est_cost": "1 div"},
]


# --------------------------------------------------------------------------- T3.1 - T3.3


def test_steps_replace(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    create_plan(cfg, code_file)
    first = write_json(tmp_path / "s1.json", STEPS)
    assert run(cfg, "planner", "steps", "1", "--from", str(first)) == 0
    assert conn.execute("SELECT COUNT(*) FROM planner_steps").fetchone()[0] == 3

    second = write_json(tmp_path / "s2.json", STEPS[:2])
    capsys.readouterr()
    assert run(cfg, "planner", "steps", "1", "--from", str(second), "--replace") == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 2  # one line per step
    assert "Nightfall" in lines[0] and "TotalEHP 61,000" in lines[0]
    assert "Cold jewel" in lines[1] and "TotalEHP 61,010" in lines[1]
    titles = [r[0] for r in conn.execute("SELECT title FROM planner_steps ORDER BY position")]
    assert titles == ["Nightfall", "Cold jewel"]
    assert engine.closed  # the engine is closed at the end


def test_show_json(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    create_plan(cfg, code_file)
    steps_file = write_json(tmp_path / "s.json", STEPS)
    assert run(cfg, "planner", "steps", "1", "--from", str(steps_file)) == 0
    assert run(cfg, "planner", "target", "1", "--set", "LightningResist<=-200") == 0
    capsys.readouterr()
    assert run(cfg, "planner", "show", "1", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert list(data) == [
        "plan", "current", "goal", "steps", "candidates", "targets", "checks", "advisor",
        "route", "decide",
    ]  # fmt: skip
    assert data["route"] is None and data["decide"] == []  # no goal: nothing extra
    adv = data["advisor"]
    assert adv["run"] is None and adv["fresh"] is False and adv["carry"] is None
    assert adv["best"] == [] and adv["biggest"] == [] and adv["gaps"] == []
    assert adv["audit"] and adv["audit"][0]["title"] == "Nightfall"  # patch/audit works w/o a run
    assert data["plan"]["owner"] == "alice" and data["plan"]["league"] == "lg"
    assert data["plan"]["title"] == "Monk"
    assert data["current"]["stats"]["TotalEHP"] == 60_000.0
    assert data["current"]["role"] == "current" and "pob_code" not in data["current"]
    assert data["goal"] is None
    assert [s["title"] for s in data["steps"]] == ["Nightfall", "Cold jewel", "Respec"]
    assert data["steps"][0]["expected"]["TotalEHP"] == 61_000.0
    assert data["candidates"] == []
    assert data["targets"][0]["stat"] == "LightningResist" and data["targets"][0]["op"] == "<="
    assert isinstance(data["checks"], list) and data["checks"]


def test_steps_invalid(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    create_plan(cfg, code_file)
    ok = write_json(tmp_path / "ok.json", STEPS[:1])
    assert run(cfg, "planner", "steps", "1", "--from", str(ok), "--replace") == 0
    bad = write_json(tmp_path / "bad.json", [STEPS[0], {"title": "x", "kind": "weapon"}])
    capsys.readouterr()
    assert run(cfg, "planner", "steps", "1", "--from", str(bad), "--replace") == 2
    err = capsys.readouterr().err
    assert "steps[1].kind" in err
    titles = [r[0] for r in conn.execute("SELECT title FROM planner_steps")]
    assert titles == ["Nightfall"]  # nothing changed


def test_steps_not_json(
    cfg: Settings, conn: sqlite3.Connection, engine: FakeEngine, code_file: Path, tmp_path: Path
) -> None:
    create_plan(cfg, code_file)
    broken = tmp_path / "broken.json"
    broken.write_text("{nope", encoding="utf-8")
    assert run(cfg, "planner", "steps", "1", "--from", str(broken)) == 2


# --------------------------------------------------------------------------- create / import / goal


def test_create_code_file(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    create_plan(cfg, code_file)
    assert "created plan 1" in capsys.readouterr().out
    plan = conn.execute("SELECT * FROM planner_plans").fetchone()
    snap = conn.execute("SELECT * FROM planner_snapshots").fetchone()
    assert plan["current_snapshot_id"] == snap["id"] and snap["role"] == "current"
    assert snap["source"] == "code" and snap["pob_code"] == CODE


def test_create_pobb(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from poe2gp.web import pob_import_routes

    seen: list[str] = []

    def fake(text: str, factory: Any) -> tuple[str, str | None]:
        seen.append(text)
        return CODE, "https://pobb.in/abc"

    monkeypatch.setattr(pob_import_routes, "code_from_source", fake)
    assert run(
        cfg, "planner", "create", "--league", "lg", "--owner", "alice", "--title", "T",
        "--pobb", "https://pobb.in/abc",
    ) == 0  # fmt: skip
    assert seen == ["https://pobb.in/abc"]
    snap = conn.execute("SELECT source, pob_url FROM planner_snapshots").fetchone()
    assert (snap["source"], snap["pob_url"]) == ("pobb", "https://pobb.in/abc")


def test_create_unknown_owner(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = run(
        cfg, "planner", "create", "--league", "lg", "--owner", "nobody", "--title", "T",
        "--code-file", str(code_file),
    )  # fmt: skip
    assert rc == 1
    assert "unknown owner" in capsys.readouterr().err
    assert conn.execute("SELECT COUNT(*) FROM planner_plans").fetchone()[0] == 0


def test_create_bad_code_leaves_no_plan(
    cfg: Settings, conn: sqlite3.Connection, engine: FakeEngine, tmp_path: Path
) -> None:
    bad = tmp_path / "bad.code"
    bad.write_text("this is not a pob code", encoding="utf-8")
    rc = run(
        cfg, "planner", "create", "--league", "lg", "--owner", "alice", "--title", "T",
        "--code-file", str(bad),
    )  # fmt: skip
    assert rc == 2
    assert conn.execute("SELECT COUNT(*) FROM planner_plans").fetchone()[0] == 0


def test_import_and_goal(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    create_plan(cfg, code_file)
    assert run(cfg, "planner", "import", "1", "--code-file", str(code_file)) == 0
    assert run(cfg, "planner", "goal", "1", "--code-file", str(code_file)) == 0
    assert run(cfg, "planner", "goal", "1", "--text", "Doryani cold monk") == 0
    plan = conn.execute("SELECT * FROM planner_plans").fetchone()
    roles = [r[0] for r in conn.execute("SELECT role FROM planner_snapshots ORDER BY id")]
    assert roles == ["history", "current", "goal"]
    assert plan["goal_snapshot_id"] is not None and plan["goal_text"] == "Doryani cold monk"
    capsys.readouterr()
    assert run(cfg, "planner", "show", "1") == 0
    out = capsys.readouterr().out
    assert "Goal: Doryani cold monk" in out and "TotalEHP" in out


def test_list(
    cfg: Settings, conn: sqlite3.Connection, engine: FakeEngine, code_file: Path, capsys: Any
) -> None:
    assert run(cfg, "planner", "list") == 0
    assert "no plans" in capsys.readouterr().out
    create_plan(cfg, code_file)
    capsys.readouterr()
    assert run(cfg, "planner", "list", "--league", "lg") == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith("#1 lg alice 'Monk'") and "EHP=60,000" in line and "steps=0/0" in line
    assert run(cfg, "planner", "list", "--league", "nope") == 1


def test_unknown_plan(cfg: Settings, conn: sqlite3.Connection, engine: FakeEngine) -> None:
    assert run(cfg, "planner", "show", "99") == 1


# --------------------------------------------------------------------------- targets


def test_target_set_and_clear(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    create_plan(cfg, code_file)
    rc = run(
        cfg, "planner", "target", "1", "--set", "LightningResist<=-200", "--set",
        "TotalEHP >= 90000", "--label", "doryani", "--label", "ehp",
    )  # fmt: skip
    assert rc == 0
    rows = conn.execute("SELECT stat, op, value, label FROM planner_targets ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [
        ("LightningResist", "<=", -200.0, "doryani"),
        ("TotalEHP", ">=", 90000.0, "ehp"),
    ]
    assert run(cfg, "planner", "target", "1", "--clear") == 0
    assert conn.execute("SELECT COUNT(*) FROM planner_targets").fetchone()[0] == 0


def test_target_bad_expression(
    cfg: Settings, conn: sqlite3.Connection, engine: FakeEngine, code_file: Path
) -> None:
    create_plan(cfg, code_file)
    assert run(cfg, "planner", "target", "1", "--set", "LightningResist==3") == 2
    assert (
        run(cfg, "planner", "target", "1", "--set", "Life>=1", "--label", "a", "--label", "b") == 2
    )


# --------------------------------------------------------------------------- eval


def _item_file(tmp_path: Path) -> Path:
    path = tmp_path / "item.txt"
    path.write_text("Rarity: Unique\nNightfall\nSceptre", encoding="utf-8")
    return path


def test_eval_without_save_stores_nothing(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    create_plan(cfg, code_file)
    capsys.readouterr()
    rc = run(
        cfg, "planner", "eval", "1", "--slot", "Weapon 2", "--item-file", str(_item_file(tmp_path))
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "TotalEHP" in out and "60,000" in out and "61,000" in out
    assert "not saved" in out
    assert conn.execute("SELECT COUNT(*) FROM planner_candidates").fetchone()[0] == 0


def test_eval_save_candidate(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    tmp_path: Path,
) -> None:
    create_plan(cfg, code_file)
    mods = tmp_path / "mods.txt"
    mods.write_text("+10% cold resistance\n\n", encoding="utf-8")
    rc = run(
        cfg, "planner", "eval", "1", "--slot", "Weapon 2", "--item-file", str(_item_file(tmp_path)),
        "--mods-file", str(mods), "--keep-runes", "--save-candidate",
    )  # fmt: skip
    assert rc == 0
    row = conn.execute("SELECT slot, keep_runes, custom_mods FROM planner_candidates").fetchall()
    assert len(row) == 1
    assert (row[0]["slot"], row[0]["keep_runes"], row[0]["custom_mods"]) == (
        "Weapon 2",
        1,
        "+10% cold resistance",
    )


def test_engine_unavailable(
    cfg: Settings,
    conn: sqlite3.Connection,
    code_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_engine_factory", lambda cfg: FakeEngine(available=False))
    rc = run(
        cfg, "planner", "create", "--league", "lg", "--owner", "alice", "--title", "T",
        "--code-file", str(code_file),
    )  # fmt: skip
    assert rc == 1
    assert "PoB engine not installed: run `poe2gp pob fetch`" in capsys.readouterr().err
    assert conn.execute("SELECT COUNT(*) FROM planner_plans").fetchone()[0] == 0


# --------------------------------------------------------------------------- pob fetch


def test_pob_ref_default_matches_dockerfile() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(r"^ARG POB_REF=(\w+)$", text, re.MULTILINE)
    assert match is not None
    assert cli.POB_REF_DEFAULT == match.group(1)


def _fake_git(calls: list[list[str]]) -> Any:
    """A runner that records argv and builds a fake PoB tree on `checkout`."""

    def runner(argv: list[str]) -> None:
        calls.append(list(argv))
        if "checkout" in argv:
            work = Path(argv[argv.index("-C") + 1])
            (work / ".git").mkdir()
            (work / ".git" / "config").write_text("x")
            (work / "src").mkdir()
            (work / "src" / "HeadlessWrapper.lua").write_text("-- lua")
            (work / "src" / "icon.png").write_bytes(b"png")
            (work / "src" / "tex.dds.zst").write_bytes(b"dds")
            (work / "runtime" / "lua").mkdir(parents=True)
            (work / "runtime" / "SimpleGraphic.dll").write_bytes(b"dll")
            (work / "runtime" / "extra").mkdir()
            for name in ("LICENSE.md", "manifest.xml", "README.md", "CLAUDE.md", "help.txt"):
                (work / name).write_text(name)
            (work / "docs").mkdir()
            (work / "docs" / "x.md").write_text("x")
            (work / "runtime" / "lua" / "dkjson.lua").write_text("-- json")
            for ver in ("0_1", "0_2", "0_3", "0_10", "notes"):
                (work / "src" / "TreeData" / ver).mkdir(parents=True)
                (work / "src" / "TreeData" / ver / "tree.lua").write_text(ver)

    return runner


def test_pob_fetch(
    cfg: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "_run_git", _fake_git(calls))
    dest = tmp_path / "pobdir"
    dest.mkdir()
    (dest / "OLD").write_text("old install")
    assert run(cfg, "pob", "fetch", "--ref", "abc123") == 0

    assert calls[0][:6] == [
        "git", "clone", "-c", "core.symlinks=false", "--filter=blob:none", "--no-checkout",
    ]  # fmt: skip
    assert calls[0][6] == cli.POB_REPO_URL
    assert ["sparse-checkout", "set", "src", "runtime/lua"] == calls[2][3:7]
    assert calls[3][-3:] == ["checkout", "--detach", "abc123"]
    assert all(isinstance(a, str) for c in calls for a in c)  # list argv, no shell

    assert not (dest / "OLD").exists()  # replaced atomically
    assert (dest / "src" / "HeadlessWrapper.lua").is_file()
    assert (dest / "runtime" / "lua" / "dkjson.lua").is_file()
    assert not (dest / ".git").exists()
    assert sorted(p.name for p in dest.iterdir()) == [
        "LICENSE.md", "POB_REF", "manifest.xml", "runtime", "src",
    ]  # fmt: skip
    assert sorted(p.name for p in (dest / "runtime").iterdir()) == ["lua"]
    assert not list(dest.rglob("*.png")) and not list(dest.rglob("*.dds.zst"))
    kept = sorted(p.name for p in (dest / "src" / "TreeData").iterdir())
    assert kept == ["0_10", "0_3", "notes"]  # newest two (numeric), non-version dirs untouched
    assert (dest / "POB_REF").read_text().strip() == "abc123"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []  # no temp left


def test_pob_fetch_default_ref_and_dest(
    cfg: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "_run_git", _fake_git(calls))
    target = tmp_path / "elsewhere" / "pob"
    assert run(cfg, "pob", "fetch", "--dest", str(target)) == 0
    assert calls[3][-1] == cli.POB_REF_DEFAULT
    assert (target / "POB_REF").read_text().strip() == cli.POB_REF_DEFAULT
    assert not cfg.pob_dir.exists()


def test_pob_fetch_failure_keeps_old_install(
    cfg: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    def failing(argv: list[str]) -> None:
        if "checkout" in argv:
            raise subprocess.CalledProcessError(128, argv, stderr="fatal: bad revision 'nope'")

    monkeypatch.setattr(cli, "_run_git", failing)
    dest = tmp_path / "pobdir"
    dest.mkdir()
    (dest / "OLD").write_text("old install")
    assert run(cfg, "pob", "fetch", "--ref", "nope") == 1
    assert "bad revision" in capsys.readouterr().err
    assert (dest / "OLD").read_text() == "old install"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_pob_fetch_git_missing(cfg: Settings, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    def missing(argv: list[str]) -> None:
        raise FileNotFoundError(2, "No such file or directory", "git")

    monkeypatch.setattr(cli, "_run_git", missing)
    assert run(cfg, "pob", "fetch") == 1
    assert "git not found" in capsys.readouterr().err


def test_pob_fetch_rejects_checkout_without_engine_files(
    cfg: Settings, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setattr(cli, "_run_git", lambda argv: None)  # leaves the dir empty
    assert run(cfg, "pob", "fetch") == 1
    assert "HeadlessWrapper" in capsys.readouterr().err
    assert not cfg.pob_dir.exists()


@pytest.mark.parametrize("ref", ["--upload-pack=evil", "-x", "a b", "x;rm", "abc\n", "a" * 101])
def test_pob_fetch_rejects_bad_ref(
    cfg: Settings, monkeypatch: pytest.MonkeyPatch, capsys: Any, ref: str
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "_run_git", _fake_git(calls))
    assert run(cfg, "pob", "fetch", f"--ref={ref}") == 2
    assert "invalid --ref" in capsys.readouterr().err
    assert calls == []


def test_pob_fetch_symlinked_treedata_stays_inside(
    cfg: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    for ver in ("0_1", "0_2", "0_3"):
        (outside / ver).mkdir(parents=True)
        (outside / ver / "keep.lua").write_text(ver)
    (tmp_path / "secret.png").write_bytes(b"png")

    def runner(argv: list[str]) -> None:
        if "checkout" in argv:
            work = Path(argv[argv.index("-C") + 1])
            (work / "src").mkdir()
            (work / "src" / "HeadlessWrapper.lua").write_text("-- lua")
            (work / "src" / "TreeData").symlink_to(outside, target_is_directory=True)
            (work / "runtime").symlink_to(tmp_path, target_is_directory=True)

    monkeypatch.setattr(cli, "_run_git", runner)
    assert run(cfg, "pob", "fetch") == 0
    assert sorted(p.name for p in outside.iterdir()) == ["0_1", "0_2", "0_3"]  # untouched
    assert (outside / "0_1" / "keep.lua").read_text() == "0_1"
    assert (tmp_path / "secret.png").exists()
    assert not any(p.is_symlink() for p in cfg.pob_dir.rglob("*"))
    assert (cfg.pob_dir / "src" / "HeadlessWrapper.lua").is_file()


def test_steps_invalid_without_engine_is_exit_2(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    create_plan(cfg, code_file)
    monkeypatch.setattr(cli, "_engine_factory", lambda cfg: FakeEngine(available=False))
    bad = write_json(tmp_path / "bad.json", [{"title": "x", "kind": "nope"}])
    capsys.readouterr()
    assert run(cfg, "planner", "steps", "1", "--from", str(bad)) == 2
    assert "steps[0].kind" in capsys.readouterr().err
    good = write_json(tmp_path / "good.json", STEPS[:1])
    assert run(cfg, "planner", "steps", "1", "--from", str(good)) == 1  # valid -> engine message
    assert "PoB engine not installed" in capsys.readouterr().err
    assert conn.execute("SELECT COUNT(*) FROM planner_steps").fetchone()[0] == 0


def test_steps_recalc_failure_exits_0_and_shows_stale_reason(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from poe2gp.pob_engine.types import EngineError

    create_plan(cfg, code_file)

    def boom(*args: Any, **kwargs: Any) -> EvalResult:
        raise EngineError("lua exploded")

    monkeypatch.setattr(engine, "evaluate", boom)
    steps = write_json(tmp_path / "s.json", STEPS[:1])
    capsys.readouterr()
    assert run(cfg, "planner", "steps", "1", "--from", str(steps)) == 0
    out = capsys.readouterr().out
    assert "stale:" in out and "expected n/a" in out
    assert run(cfg, "planner", "show", "1") == 0
    assert "stale:" in capsys.readouterr().out
    capsys.readouterr()
    assert run(cfg, "planner", "show", "1", "--json") == 0
    step = json.loads(capsys.readouterr().out)["steps"][0]
    assert step["stale"] is True and step["stale_reason"]


# --------------------------------------------------------------------------- advisor CLI


def test_cli_import_recalcs(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T6.1: `planner import` recalculates the steps against the new current snapshot."""
    create_plan(cfg, code_file)
    steps = write_json(tmp_path / "s.json", STEPS[:2])
    assert run(cfg, "planner", "steps", "1", "--from", str(steps)) == 0
    first = conn.execute("SELECT expected_json, base_snapshot_id FROM planner_steps").fetchall()
    assert json.loads(first[0]["expected_json"])["TotalEHP"] == 61_000.0
    engine.base = 70_000.0  # the re-imported build is stronger
    capsys.readouterr()
    assert run(cfg, "planner", "import", "1", "--code-file", str(code_file)) == 0
    out = capsys.readouterr().out
    assert "TotalEHP 71,000" in out and "TotalEHP 71,010" in out
    assert "2 step(s) recalculated" in out
    rows = conn.execute("SELECT expected_json, base_snapshot_id FROM planner_steps").fetchall()
    assert json.loads(rows[0]["expected_json"])["TotalEHP"] == 71_000.0
    current = conn.execute("SELECT current_snapshot_id FROM planner_plans").fetchone()[0]
    assert {r["base_snapshot_id"] for r in rows} == {current}  # not stale any more


def test_steps_cost_div(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    create_plan(cfg, code_file)
    steps = write_json(tmp_path / "s.json", STEPS[:2])
    capsys.readouterr()
    rc = run(
        cfg, "planner", "steps", "1", "--from", str(steps), "--cost-div", "1=18",
        "--cost-div", "2=0.5",
    )  # fmt: skip
    assert rc == 0
    out = capsys.readouterr().out
    assert "~18 div" in out and "~0.5 div" in out
    assert [r[0] for r in conn.execute("SELECT cost_div FROM planner_steps ORDER BY position")] == [
        18.0,
        0.5,
    ]
    assert run(cfg, "planner", "steps", "1", "--cost-div", "2=none") == 0  # without --from
    assert (
        conn.execute("SELECT cost_div FROM planner_steps WHERE position = 2").fetchone()[0] is None
    )
    assert run(cfg, "planner", "steps", "1", "--cost-div", "9=1") == 2  # no such step
    assert run(cfg, "planner", "steps", "1", "--cost-div", "x") == 2
    assert run(cfg, "planner", "steps", "1") == 2  # nothing to do


class _Finder:
    """Wires planner_finder's fake engine into the CLI hooks (no network, no PoB)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, available: bool = True) -> None:
        from test_planner_finder import FakeEngine as FinderEngine

        from poe2gp import planner_finder as pf

        class Eng(FinderEngine):
            def available(self) -> bool:
                return available

        self.engine = Eng()
        monkeypatch.setattr(cli, "_engine_factory", lambda cfg: self.engine)

        def env_factory(cfg: Settings) -> Any:
            return lambda c, plan: pf.FinderEnv(
                engine=self.engine, league_name="L", levers=("rolls",)
            )

        monkeypatch.setattr(cli, "_finder_env_factory", env_factory)


@pytest.fixture
def finder(monkeypatch: pytest.MonkeyPatch) -> _Finder:
    return _Finder(monkeypatch)


@pytest.fixture
def fake_code_file(tmp_path: Path) -> Path:
    from test_planner_finder import FAKE_XML

    path = tmp_path / "fake.code"
    path.write_text(xml_to_code(FAKE_XML), encoding="utf-8")
    return path


def _seed_prices(conn: sqlite3.Connection) -> None:
    lid = conn.execute("SELECT id FROM leagues").fetchone()[0]
    for item_id, name, value in (("chaos", "Chaos Orb", 0.05), ("divine", "Divine Orb", 1.0)):
        conn.execute(
            "INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at) "
            "VALUES (?, ?, ?, ?, '2026-12-22T00:00:00Z')",
            (lid, item_id, name, value),
        )
    conn.commit()


def test_cli_find(
    cfg: Settings,
    conn: sqlite3.Connection,
    finder: _Finder,
    fake_code_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T6.2: `planner find` runs synchronously, prints the lists; `show --json` has `advisor`."""
    _seed_prices(conn)
    create_plan(cfg, fake_code_file)
    capsys.readouterr()
    assert run(cfg, "planner", "find", "1") == 0
    out = capsys.readouterr().out
    assert "Advisor: run #1 done (cli)" in out
    assert "Best value:" in out and "Biggest upgrades:" in out and "Fix gaps:" in out
    assert "Cold Resistance" in out and "/div" in out
    status = conn.execute("SELECT status, trigger FROM planner_finder_runs").fetchone()
    assert (status["status"], status["trigger"]) == ("done", "cli")

    assert run(cfg, "planner", "find", "1", "--json") == 0
    adv = json.loads(capsys.readouterr().out)
    assert adv["run"]["status"] == "done" and adv["fresh"] is True
    best = adv["best"][0]
    assert "Cold Resistance" in best["title"] and best["value_u"] > 0
    assert {"delta", "cost_div", "cost_kind", "gaps", "value_per_div", "trade_url"} <= set(best)
    assert [g["key"] for g in adv["gaps"]] == ["res:ColdResist"]
    assert best["id"] in [o["id"] for o in adv["gaps"][0]["options"]]

    assert run(cfg, "planner", "show", "1", "--json") == 0
    shown = json.loads(capsys.readouterr().out)["advisor"]
    assert shown["fresh"] is True and shown["best"][0]["id"] == best["id"]
    assert set(shown) == {
        "run", "fresh", "budget_div", "carry", "best", "biggest", "gaps", "patch_warnings", "audit",
        "route", "decide",
    }  # fmt: skip
    assert run(cfg, "planner", "show", "1") == 0
    out = capsys.readouterr().out
    assert "Advisor: run #2 done" in out  # the --json call was run #2
    assert "Route to goal" not in out and "You decide" not in out  # no goal: nothing extra


def test_cli_find_errors(
    cfg: Settings,
    conn: sqlite3.Connection,
    fake_code_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    finder = _Finder(monkeypatch)
    create_plan(cfg, fake_code_file)
    finder_down = _Finder(monkeypatch, available=False)
    assert finder_down.engine is not finder.engine
    capsys.readouterr()
    assert run(cfg, "planner", "find", "1") == 1
    assert "PoB engine not installed" in capsys.readouterr().err
    assert conn.execute("SELECT COUNT(*) FROM planner_finder_runs").fetchone()[0] == 0
    assert run(cfg, "planner", "find", "99") == 1


def test_cli_carry_budget(
    cfg: Settings,
    conn: sqlite3.Connection,
    finder: _Finder,
    fake_code_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T6.2: carry link / unlink and the budget."""
    from test_planner_finder import CARRY_XML

    create_plan(cfg, fake_code_file)
    carry = tmp_path / "carry.code"
    carry.write_text(xml_to_code(CARRY_XML), encoding="utf-8")
    capsys.readouterr()
    assert run(cfg, "planner", "carry", "1", "--code-file", str(carry), "--label", "Monk") == 0
    assert "carry linked: Monk" in capsys.readouterr().out
    row = conn.execute("SELECT carry_label, carry_snapshot FROM planner_plans").fetchone()
    assert row["carry_label"] == "Monk" and row["carry_snapshot"] == xml_to_code(CARRY_XML)

    assert run(cfg, "planner", "show", "1", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["plan"]["carry_label"] == "Monk" and data["advisor"]["carry"]["label"] == "Monk"
    assert "carry_snapshot" not in data["plan"]  # the code itself is never printed

    # a carry without damage is refused (exit 2), the old link stays
    assert run(cfg, "planner", "carry", "1", "--code-file", str(fake_code_file)) == 2
    assert "no damage" in capsys.readouterr().err
    assert conn.execute("SELECT carry_label FROM planner_plans").fetchone()[0] == "Monk"

    assert run(cfg, "planner", "carry", "1", "--unlink") == 0
    assert (
        conn.execute("SELECT carry_label, carry_snapshot FROM planner_plans").fetchone()[0] is None
    )

    assert run(cfg, "planner", "budget", "1", "20") == 0
    assert conn.execute("SELECT budget_div FROM planner_plans").fetchone()[0] == 20.0
    assert "budget 20 div" in capsys.readouterr().out
    assert run(cfg, "planner", "budget", "1", "none") == 0
    assert conn.execute("SELECT budget_div FROM planner_plans").fetchone()[0] is None
    assert run(cfg, "planner", "budget", "1", "lots") == 2
    assert run(cfg, "planner", "budget", "1", "-5") == 2
    assert run(cfg, "planner", "budget", "99", "5") == 1


def _adv_sug(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": 7, "lever": "rolls", "slot": "Helmet", "title": "Alpha's Howl: roll", "detail": "",
        "value_u": 0.028, "value_per_div": 0.056, "cost_div": 0.5, "net_cost_div": None,
        "cost_kind": "estimate", "cost_note": "", "delta": {"ehp": 0.097, "hit": 0.0, "dps": None},
        "temporary_step_id": None, "fulfils_step_id": None, "patch_warning": "", "patch": {},
        "gaps": [], "trade_url": None, "real_listing": False,
    }  # fmt: skip
    return {**base, **over}


def test_advisor_text_rendering(capsys: pytest.CaptureFixture[str]) -> None:
    unknown = _adv_sug(id=8, cost_div=None, value_per_div=None, cost_kind="unknown")
    real = _adv_sug(id=9, real_listing=True, cost_kind="trade")
    fulfils = _adv_sug(id=10, fulfils_step_id=3, patch={"step_position": 2})
    adv = {
        "run": {
            "id": 4, "status": "done", "trigger": "cli", "evals": 10, "max_evals": 1500,
            "searches": 2, "budget_note": "partial: tree capped; partial: trade rate limit reached",
            "error": None, "rerun": True, "base": {"has_damage": True},
        },
        "fresh": True, "carry": None, "budget_div": None,
        "best": [real, fulfils, unknown], "biggest": [], "gaps": [], "patch_warnings": [],
        "audit": [{
            "position": 2, "title": "Greater Aegis", "value_per_div": None, "patch_warning": "",
            "temporary_until": None, "cheaper_alternative": True,
            "alternative_ids": [9, 8], "alternative_partly": [8],
        }],
    }  # fmt: skip
    cli._print_advisor(adv)
    out = capsys.readouterr().out
    assert "partial: tree capped; partial: trade rate limit reached" in out
    assert "a newer run is queued" in out
    assert (
        "0.5 div, real listing" in out and out.count("0.5 div, estimate") == 1
    )  # only the fulfils sample
    assert "fulfils step 2" in out
    line = next(ln for ln in out.splitlines() if ln.startswith("  #8"))
    assert "price unknown" in line and "/div" not in line  # no value per div without a price
    assert "cheaper alternative found (#9, #8 partly)" in out  # ids, partly marked


def test_cli_input_hardening(
    cfg: Settings,
    conn: sqlite3.Connection,
    engine: FakeEngine,
    code_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from poe2gp.pob_engine.types import MAX_CODE_CHARS

    create_plan(cfg, code_file)
    steps = write_json(tmp_path / "s.json", STEPS[:1])
    assert run(cfg, "planner", "steps", "1", "--from", str(steps)) == 0
    for bad in ("1=nan", "1=inf", "1=-1", "1=1e9", "1=x"):
        assert run(cfg, "planner", "steps", "1", "--cost-div", bad) == 2, bad
    assert conn.execute("SELECT cost_div FROM planner_steps").fetchone()[0] is None
    assert run(cfg, "planner", "steps", "1", "--replace", "--cost-div", "1=2") == 2  # no --from
    assert conn.execute("SELECT COUNT(*) FROM planner_steps").fetchone()[0] == 1  # untouched

    big = tmp_path / "big.code"
    big.write_bytes(b"A" * (MAX_CODE_CHARS + 1))
    capsys.readouterr()
    assert run(cfg, "planner", "import", "1", "--code-file", str(big)) == 2
    assert "too large" in capsys.readouterr().err
    assert run(cfg, "planner", "import", "1", "--code-file", str(tmp_path)) == 2  # a directory
    assert run(cfg, "planner", "carry", "1", "--code-file", "/dev/zero") == 2  # not regular
    assert "not a regular file" in capsys.readouterr().err


def test_queued_run_text(capsys: pytest.CaptureFixture[str]) -> None:
    queued = {"id": 5, "status": "queued", "trigger": "import", "waiting": True}
    cli._print_advisor({"run": {**queued, "queue_position": 2}})
    assert "run #5 waiting for a free slot (position 2)" in capsys.readouterr().out
    cli._print_advisor({"run": {**queued, "queue_position": None}})
    out = capsys.readouterr().out
    assert "waiting for a free slot (import)" in out and "position" not in out


def test_cli_conditions(
    cfg: Settings,
    conn: sqlite3.Connection,
    finder: _Finder,
    fake_code_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """V-9: confirm / unconfirm / clear the PoB config conditions of a plan."""
    create_plan(cfg, fake_code_file)
    capsys.readouterr()
    assert run(cfg, "planner", "conditions", "1") == 0
    assert "confirmed conditions: none" in capsys.readouterr().out
    assert run(cfg, "planner", "conditions", "1", "--confirm", "companionInPresence") == 0
    assert "confirmed conditions: companionInPresence" in capsys.readouterr().out
    stored = conn.execute("SELECT confirmed_conditions FROM planner_plans").fetchone()[0]
    assert json.loads(stored) == ["companionInPresence"]
    assert run(cfg, "planner", "conditions", "1", "--confirm", "conditionLeeching") == 0
    assert run(cfg, "planner", "conditions", "1", "--unconfirm", "companionInPresence") == 0
    assert "confirmed conditions: conditionLeeching" in capsys.readouterr().out
    assert run(cfg, "planner", "conditions", "1", "--clear") == 0
    assert (
        json.loads(conn.execute("SELECT confirmed_conditions FROM planner_plans").fetchone()[0])
        == []
    )
    assert run(cfg, "planner", "conditions", "1", "--confirm", "not a name") == 2
    assert run(cfg, "planner", "conditions", "99") == 1


def test_cli_conditions_refuses_unknown_option_names(
    cfg: Settings,
    conn: sqlite3.Connection,
    finder: _Finder,
    fake_code_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A name PoB does not list (a typo) is refused unless --force."""
    finder.engine.config_options = lambda: [  # type: ignore[attr-defined]
        {"var": "companionInPresence", "type": "check"},
        {"var": "enemyLevel", "type": "count"},
    ]
    create_plan(cfg, fake_code_file)
    capsys.readouterr()
    assert run(cfg, "planner", "conditions", "1", "--confirm", "companionInPresense") == 2
    assert "unknown PoB config option" in capsys.readouterr().err
    assert run(cfg, "planner", "conditions", "1", "--confirm", "enemyLevel") == 2  # not a check box
    assert (
        json.loads(conn.execute("SELECT confirmed_conditions FROM planner_plans").fetchone()[0])
        == []
    )
    assert run(cfg, "planner", "conditions", "1", "--confirm", "companionInPresence") == 0
    assert run(cfg, "planner", "conditions", "1", "--confirm", "oddName", "--force") == 0
    stored = conn.execute("SELECT confirmed_conditions FROM planner_plans").fetchone()[0]
    assert json.loads(stored) == ["companionInPresence", "oddName"]


ROUTE = {
    "steps": [
        {
            "title": "Nightfall <script>alert(1)</script>",
            "parts": [
                {
                    "title": "Nightfall",
                    "lever": "replace",
                    "slot": "Weapon 2",
                    "change": {"swaps": [], "custom_mods": [], "tree": None},
                    "cost": {"div": 4.0, "kind": "trade", "note": "", "trade_url": None},
                }
            ],
            "cost": {"div": 4.0, "kind": "trade", "note": "", "trade_url": None},
            "total_cost_div": 4.0,
            "stats": {"TotalEHP": 66000.0, "Armour": 1000.0, "ColdResist": 75.0},
            "carry_dps": None,
            "goal": {"TotalEHP": 0.55, "Armour": None, "EnergyShield": 1.4},
            "suggestion_id": 7,
        },
        {
            "title": "Estimated rare",
            "parts": [],
            "cost": {"div": 10.0, "kind": "estimate", "note": "made up", "trade_url": None},
            "total_cost_div": 14.0,
            "stats": {"TotalEHP": None},
            "goal": {},
        },
    ],
    "goal": {"TotalEHP": 0.5},
    "start": {"TotalEHP": 60000.0, "Armour": 900.0, "carry_dps": None},
    "not_reached": [{"title": "Mageblood", "reason": "price unknown"}],
    "partial": False,
}


def test_route_and_decide_text_and_json(capsys: pytest.CaptureFixture[str]) -> None:
    from poe2gp.web import planner_advisor_view as av

    route = av.build_route(ROUTE)
    assert route is not None and [s["number"] for s in route["steps"]] == [1, 2]
    decide = [_adv_sug(id=11, title="Charm <b>x</b>") | {"reason": "only works while active"}]
    cli._print_route({"route": route, "decide": decide})
    out = capsys.readouterr().out
    assert "Route to goal:" in out and "Not reached:" in out and "You decide:" in out
    assert " 1. Nightfall <script>alert(1)</script> | cost 4 div | total 4 div" in out
    assert "EHP 60,000 -> 66,000 (+6,000, +10.0%) | goal 55%" in out
    assert " 2. Estimated rare | cost 10 div | total 14 div | EHP 66,000 -> ?" in out
    assert "Mageblood: price unknown" in out and "reason: only works while active" in out
    json.dumps(route)  # the JSON of `show --json` can always be written
    cli._print_route({"route": None, "decide": []})
    assert capsys.readouterr().out == ""
    cli._print_route({})
    assert capsys.readouterr().out == ""


def test_f7_text_output_strips_control_characters(capsys: pytest.CaptureFixture[str]) -> None:
    from poe2gp.web import planner_advisor_view as av

    route = av.build_route(
        {
            **ROUTE,
            "not_reached": [{"title": "Evil\x1b[31m red", "reason": "line\nbreak\x07"}],
        }
    )
    decide = [_adv_sug(id=3, title="T\x1b[2Jitle") | {"reason": "why\r\nnow"}]
    cli._print_route({"route": route, "decide": decide})
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out and "\r" not in out
    assert "Evil [31m red: line break" in out and "reason: why now" in out


def test_show_has_the_route_of_the_fresh_run(
    cfg: Settings,
    conn: sqlite3.Connection,
    finder: _Finder,
    fake_code_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_prices(conn)
    create_plan(cfg, fake_code_file)
    assert run(cfg, "planner", "find", "1") == 0
    conn.execute("UPDATE planner_finder_runs SET route_json = ?", (json.dumps(ROUTE),))
    conn.execute(
        "INSERT INTO planner_suggestions (run_id, plan_id, lever, slot, title, detail, "
        "variant_json, value_u, cost_kind) VALUES (1, 1, 'goal', 'Charm 1', 'A charm', '', "
        '\'{"meta": {"decide": "only while active"}}\', 0.1, \'unknown\')'
    )
    conn.commit()
    capsys.readouterr()
    assert run(cfg, "planner", "show", "1", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert [s["title"] for s in data["route"]["steps"]][1] == "Estimated rare"
    assert data["route"]["steps"][1]["cost"]["kind"] == "estimate"  # the label stays
    assert data["route"]["not_reached"] == [{"title": "Mageblood", "reason": "price unknown"}]
    assert data["decide"][0]["reason"] == "only while active"
    assert data["advisor"]["route"] == data["route"]
    # F7: the page's button keys are not part of the JSON; in_plan is computed from the steps
    assert all("add_label" not in x and "addable" not in x for x in data["route"]["steps"])
    assert all(x["in_plan"] is False for x in data["route"]["steps"])
    assert [x["title"] for x in data["advisor"]["best"]] != ["A charm"]  # never ranked
    assert run(cfg, "planner", "show", "1") == 0
    out = capsys.readouterr().out
    assert "Route to goal:" in out and "You decide:" in out and "reason: only while active" in out
    conn.execute("UPDATE planner_finder_runs SET route_json = '[1, 2'")  # broken JSON
    conn.commit()
    assert run(cfg, "planner", "show", "1") == 0
    assert "Route to goal:" not in capsys.readouterr().out
