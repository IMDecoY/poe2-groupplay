"""PoB engine: real PoB (skipped without an install) and the process manager with a fake child."""

from __future__ import annotations

import copy
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from multiprocessing.connection import Connection
from pathlib import Path

import pytest

from poe2gp.pob_engine import PobEngine, variants, xmlswap
from poe2gp.pob_engine._lua import CURSE_SHIM_WARNING
from poe2gp.pob_engine.types import (
    EngineBusy,
    EngineError,
    EngineInputError,
    EngineUnavailable,
    EvalResult,
    Swap,
)

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).parent / "fixtures" / "pob"
XML = (FIX / "planner_build.xml").read_text()
NIGHTFALL = (FIX / "nightfall_pob.txt").read_text()
SVALINN_GAME = (FIX / "svalinn_game.txt").read_text()


def _pob_dir() -> Path | None:
    for cand in (os.environ.get("POE2GP_TEST_POB_DIR"), str(ROOT / ".cache" / "pob")):
        if cand and (Path(cand) / "src" / "HeadlessWrapper.lua").is_file():
            return Path(cand)
    return None


needs_pob = pytest.mark.skipif(
    _pob_dir() is None,
    reason="no PoB install: set POE2GP_TEST_POB_DIR or install PoB into <repo>/.cache/pob",
)


@pytest.fixture(scope="module")
def engine() -> Iterator[PobEngine]:
    pob = _pob_dir()
    if pob is None:
        pytest.skip("no PoB install (POE2GP_TEST_POB_DIR or <repo>/.cache/pob)")
    eng = PobEngine(pob, timeout=60)
    yield eng
    eng.close()


@pytest.fixture(scope="module")
def baseline(engine: PobEngine) -> EvalResult:
    return engine.evaluate(XML)


def _near(value: float | None, expected: float, rel: float) -> bool:
    return value is not None and abs(value - expected) <= expected * rel


SVALINN_POB_EMPTY_SOCKET = (
    "Rarity: UNIQUE\nSvalinn\nCrucible Tower Shield\nArmour: 691\nRunic Ward: 92\n"
    "Item Level: 80\nQuality: 20\nSockets: S\nRune: None\nLevelReq: 60\nImplicits: 0\n"
    "Grants Skill: Raise Shield\nGrants Skill: Level 18 Cast on Block\n"
    "{range:0.54}+(50-100) to maximum Runic Ward\n{range:0.97}(200-300)% increased Armour\n"
    "Chance to Block Damage is Lucky\n{range:0.1}You take (0-20)% of damage from Blocked Hits"
)


# --- real PoB ----------------------------------------------------------------------------------


@needs_pob
def test_baseline_matches_pob(baseline: EvalResult) -> None:
    assert baseline.stats["TotalEHP"] == pytest.approx(60829.7, abs=0.5)
    assert baseline.stats["Armour"] == 5999
    assert baseline.stats["ColdResist"] == 54
    assert baseline.stats["ColdResistMax"] == 75  # ColdResist + MissingColdResist
    assert baseline.info["class"] == "Sorceress"
    assert baseline.info["ascendancy"] == "Chronomancer"
    assert baseline.info["level"] == "94"
    assert baseline.info["tree_version"] == "1_0"
    assert baseline.slots["Weapon 2"] == "Svalinn"
    assert baseline.sockets["Weapon 2"]["count"] == 1
    assert all(v is None or isinstance(v, float) for v in baseline.stats.values())


@needs_pob
def test_swap_nightfall(engine: PobEngine) -> None:
    res = engine.evaluate(XML, [Swap("Weapon 2", NIGHTFALL)])
    assert _near(res.stats["TotalEHP"], 72144.0, 0.005)
    assert res.stats["Armour"] == 8294
    assert res.stats["ColdResist"] == 75
    assert res.slots["Weapon 2"] == "Nightfall"
    assert res.warnings == []


@needs_pob
def test_swap_game_text(engine: PobEngine) -> None:
    res = engine.evaluate(XML, [Swap("Weapon 2", SVALINN_GAME)])
    assert _near(res.stats["Armour"], 5999, 0.01)
    assert res.stats["BlockChance"] == 49
    assert res.stats["EffectiveBlockChance"] == pytest.approx(73.99, abs=0.01)
    assert _near(res.stats["TotalEHP"], 54190, 0.01)
    assert res.sockets["Weapon 2"] == {"count": 1, "runes": []}


@needs_pob
def test_keep_runes(engine: PobEngine) -> None:
    res = engine.evaluate(XML, [Swap("Weapon 2", SVALINN_GAME, keep_runes=True)])
    assert res.stats["BlockChance"] == 54
    assert res.stats["EffectiveBlockChance"] == pytest.approx(78.84, abs=0.01)
    assert _near(res.stats["TotalEHP"], 60830, 0.01)
    assert res.sockets["Weapon 2"]["count"] == 1
    assert res.sockets["Weapon 2"]["runes"][0] == "15% increased Block chance"
    assert res.warnings == []


@needs_pob
def test_custom_mods(engine: PobEngine, baseline: EvalResult) -> None:
    mods = ["+27% to Cold Resistance", "+2% to Maximum Cold Resistance"]
    res = engine.evaluate(XML, custom_mods=mods)
    assert baseline.stats["ColdResist"] == 54
    assert res.stats["ColdResist"] == 77
    assert res.stats["ColdResistMax"] == 77
    assert ("Config/Custom", 27.0) in res.sources["ColdResist"]


@needs_pob
def test_all_elemental_resistance_sources(engine: PobEngine) -> None:
    res = engine.evaluate(
        XML,
        custom_mods=[
            "+10% to all Elemental Resistances",
            "+1% to all maximum Elemental Resistances",
        ],
    )
    for element in ("Fire", "Cold", "Lightning"):
        # merged rows carry the suffix (the all-elemental affix is not a per-element one)
        tag = "Config/Custom (all elemental)"
        assert (tag, 10.0) in res.sources[f"{element}Resist"], element
        # the maximum is a separate stat: its source is not mixed into the totals
        assert (tag, 1.0) in res.sources[f"{element}ResistMax"], element
        assert (tag, 1.0) not in res.sources[f"{element}Resist"], element
        assert ("Config/Custom", 10.0) not in res.sources[f"{element}Resist"], element
    assert ("Config/Custom", 10.0) not in res.sources["ChaosResist"]
    assert ("Config/Custom (all elemental)", 10.0) not in res.sources["ChaosResist"]
    base = engine.evaluate(XML)
    assert res.stats["ColdResistMax"] == base.stats["ColdResistMax"] + 1


@needs_pob
def test_sources_labels(engine: PobEngine) -> None:
    res = engine.evaluate(XML, [Swap("Weapon 2", NIGHTFALL)])
    cold = dict(res.sources["ColdResist"])
    # Nightfall's "{range:1}+(30-40)% to Cold Resistance" rolls to its maximum, 40
    assert cold["Item: Nightfall (Weapon 2)"] == 40
    assert cold["Item: Alpha's Howl (Helmet)"] == 55
    assert cold["Tree: Head of the Winter Wolf"] == 10
    assert cold["Base"] == -60
    assert not any("Svalinn" in label for label in cold)


@needs_pob
def test_keep_runes_pob_text_names_only(engine: PobEngine) -> None:
    # PoB-format Svalinn without rune lines and with an empty socket; the old Svalinn's rune
    # name (Ox Idol) is filled in and PoB rebuilds the lines from it
    plain = engine.evaluate(XML, [Swap("Weapon 2", SVALINN_POB_EMPTY_SOCKET)])
    kept = engine.evaluate(XML, [Swap("Weapon 2", SVALINN_POB_EMPTY_SOCKET, keep_runes=True)])
    assert plain.stats["BlockChance"] == 49 and plain.sockets["Weapon 2"]["runes"] == []
    assert kept.stats["BlockChance"] == 54
    assert kept.stats["EffectiveBlockChance"] == pytest.approx(78.84, abs=0.01)
    assert kept.sockets["Weapon 2"]["runes"][0] == "15% increased Block chance"
    assert kept.warnings == []


@needs_pob
def test_keep_runes_lines_into_pob_text_with_empty_sockets(engine: PobEngine) -> None:
    # the old item is game text with a rune line (as an earlier "Bought" stored it): no Rune:
    # names, so the lines are copied; the target's "Rune: None" must not make PoB wipe them
    stored = engine.apply_swaps(XML, [Swap("Weapon 2", SVALINN_GAME, keep_runes=True)])
    new_item = stored.rsplit('<Item id="', 1)[1].split("</Item>", 1)[0]  # the swapped-in item
    assert "(rune)" in new_item and "Rune:" not in new_item
    plain = engine.evaluate(stored, [Swap("Weapon 2", SVALINN_POB_EMPTY_SOCKET)])
    kept = engine.evaluate(stored, [Swap("Weapon 2", SVALINN_POB_EMPTY_SOCKET, keep_runes=True)])
    assert plain.stats["BlockChance"] == 49
    assert kept.stats["BlockChance"] == 54
    assert kept.stats["EffectiveBlockChance"] == pytest.approx(78.84, abs=0.01)
    assert kept.sockets["Weapon 2"]["runes"][0] == "15% increased Block chance"


@needs_pob
def test_legacy_custom_mods_input_is_evaluated(engine: PobEngine) -> None:
    legacy = XML.replace(
        '<CustomModifierBlock enabled="true" title="Default">',
        '<Input name="customMods" '
        'string="+27% to Cold Resistance\n+2% to Maximum Cold Resistance"/>'
        '<CustomModifierBlock enabled="true" title="Default">',
    )
    assert "customMods" in legacy
    assert engine.evaluate(legacy).stats["ColdResist"] == 77  # the build's own lines count
    both = engine.evaluate(legacy, custom_mods=["+40 to Strength"])
    base = engine.evaluate(XML)
    assert both.stats["ColdResist"] == 77  # still there after we add a block line
    assert both.stats["Str"] > base.stats["Str"]


@needs_pob
def test_swap_jewel_socket(engine: PobEngine, baseline: EvalResult) -> None:
    jewel = (
        "Rarity: RARE\nTest Jewel\nDiamond\nItem Level: 80\nLevelReq: 0\nImplicits: 0\n"
        "+7% to Cold Resistance"
    )
    res = engine.evaluate(XML, [Swap("Jewel 7960", jewel)])
    assert res.slots["Jewel 7960"] == "Test Jewel"
    # jewel sources are labelled "Jewel: <name>" (the planner's tweak hints match the prefix)
    assert ("Jewel: Test Jewel", 7.0) in res.sources["ColdResist"]
    assert not any(
        "Test Jewel" in label and label.startswith("Item") for label, _ in res.sources["ColdResist"]
    )
    assert res.stats["TotalEHP"] != baseline.stats["TotalEHP"]
    assert res.warnings == []


@needs_pob
def test_unparsed_item_line_warns(engine: PobEngine) -> None:
    junk = "Rarity: RARE\nJunk Ring\nBreach Ring\nItem Level: 80\nImplicits: 0\nthis is no modifier"
    res = engine.evaluate(XML, [Swap("Ring 3", junk)])
    assert any("this is no modifier" in w for w in res.warnings)
    assert all(v is None or v == v for v in res.stats.values())  # no NaN
    assert res.warnings and all(isinstance(w, str) for w in res.warnings)


@needs_pob
def test_list_slots(engine: PobEngine) -> None:
    slots = engine.list_slots(XML)
    assert {"Weapon 1", "Weapon 2", "Helmet", "Body Armour", "Gloves", "Boots", "Amulet"} <= set(
        slots
    )
    assert {"Ring 1", "Ring 2", "Belt"} <= set(slots)
    assert [s for s in slots if s.startswith("Jewel")] == ["Jewel 7960", "Jewel 50864"]


@needs_pob
def test_malformed_xml_is_rejected_before_lua(engine: PobEngine) -> None:
    pid_before = engine._proc.pid if engine._proc is not None else None
    with pytest.raises(EngineInputError):
        engine.evaluate("<PathOfBuilding2><broken")
    res = engine.evaluate(XML)
    assert res.stats["TotalEHP"] == pytest.approx(60829.7, abs=0.5)
    assert pid_before is None or engine._proc.pid == pid_before  # no child was touched


@needs_pob
def test_pob_error_is_an_engine_error_and_next_call_works() -> None:
    pob = _pob_dir()
    assert pob is not None
    eng = PobEngine(pob, timeout=60)
    try:
        assert eng.evaluate(XML).stats["TotalEHP"] == pytest.approx(60829.7, abs=0.5)
        first = eng._proc.pid
        # well-formed, but PoB cannot load this tree version: the error comes back from Lua
        broken = XML.replace('treeVersion="1_0"', 'treeVersion="9_9"')
        with pytest.raises(EngineError, match="PoB"):
            eng.evaluate(broken)
        # PoB can stay wedged after such an error, so the next call runs in a fresh child
        res = eng.evaluate(XML)
        assert res.stats["TotalEHP"] == pytest.approx(60829.7, abs=0.5)
        assert eng._proc.pid != first
    finally:
        eng.close()


@needs_pob
def test_relative_pob_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    pob = _pob_dir()
    assert pob is not None
    monkeypatch.chdir(ROOT)
    eng = PobEngine(os.path.relpath(pob, ROOT), timeout=60)
    try:
        assert eng.pob_dir.is_absolute() and eng.available()
        assert eng.evaluate(XML).stats["TotalEHP"] == pytest.approx(60829.7, abs=0.5)
    finally:
        eng.close()


@needs_pob
def test_pob_output_stays_off_stdout(capfd: pytest.CaptureFixture[str]) -> None:
    pob = _pob_dir()
    assert pob is not None
    eng = PobEngine(pob, timeout=60)
    try:
        eng.evaluate(XML)
        eng.evaluate(XML, [Swap("Weapon 2", NIGHTFALL)])
    finally:
        eng.close()
    out = capfd.readouterr()
    assert out.out == ""


# --- availability and process management (no PoB needed) --------------------------------------


def test_unavailable(tmp_path: Path) -> None:
    eng = PobEngine(tmp_path / "no-pob")
    assert eng.available() is False
    with pytest.raises(EngineUnavailable):
        eng.evaluate(XML)
    # input is still validated first, and pure helpers keep working without PoB
    with pytest.raises(EngineInputError):
        eng.evaluate(XML, [Swap("Helmet", "x" * 7000)])
    assert "Weapon 2" in eng.list_slots(XML)
    assert eng.apply_swaps(XML, [Swap("Weapon 2", NIGHTFALL)]) != XML
    # an install without HeadlessWrapper.lua is not an install
    (tmp_path / "half" / "src").mkdir(parents=True)
    assert PobEngine(tmp_path / "half").available() is False
    assert eng.running is False


def _fake_child(conn: Connection, pob_dir: str) -> None:
    """Stands in for PoB: behaviour per request is read from <pob_dir>/mode."""
    if (Path(pob_dir) / "mode").read_text().strip() == "slowstart":
        time.sleep(3)
    conn.send(("ready", None))
    while True:
        try:
            request = conn.recv()
        except EOFError:
            return
        if request[0] == "quit":
            return
        mode = (Path(pob_dir) / "mode").read_text().strip()
        if mode == "slow":
            time.sleep(60)
        elif mode == "die":
            os._exit(3)
        elif mode == "error":
            conn.send(("error", "boom"))
            continue
        conn.send(("ok", EvalResult(stats={"TotalEHP": float(os.getpid())})))


def _fake_install(tmp_path: Path, mode: str = "ok") -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "HeadlessWrapper.lua").write_text("")
    (tmp_path / "mode").write_text(mode)
    return tmp_path


def test_timeout_restarts(tmp_path: Path) -> None:
    pob = _fake_install(tmp_path)
    eng = PobEngine(pob, timeout=1.0, idle_timeout=0, child_target=_fake_child)
    try:
        first_pid = int(eng.evaluate(XML).stats["TotalEHP"])
        assert first_pid != os.getpid() and eng.running
        # a slow evaluation times out: EngineError, the child is gone
        (pob / "mode").write_text("slow")
        t0 = time.monotonic()
        with pytest.raises(EngineError, match="timed out"):
            eng.evaluate(XML)
        assert time.monotonic() - t0 < 10
        assert eng.running is False
        with pytest.raises(OSError):
            os.kill(first_pid, 0)  # really dead, not just detached
        # the next call gets a fresh child
        (pob / "mode").write_text("ok")
        second_pid = int(eng.evaluate(XML).stats["TotalEHP"])
        assert second_pid not in (first_pid, os.getpid())
        # a crashing child: EngineError, then recovery
        (pob / "mode").write_text("die")
        with pytest.raises(EngineError, match="died"):
            eng.evaluate(XML)
        (pob / "mode").write_text("ok")
        third_pid = int(eng.evaluate(XML).stats["TotalEHP"])
        assert third_pid not in (first_pid, second_pid)
        # an error reply is an EngineError and the (possibly wedged) child is replaced
        (pob / "mode").write_text("error")
        with pytest.raises(EngineError, match="boom"):
            eng.evaluate(XML)
        assert not eng.running
        (pob / "mode").write_text("ok")
        assert int(eng.evaluate(XML).stats["TotalEHP"]) not in (third_pid, first_pid)
    finally:
        eng.close()
    assert eng.running is False


def test_idle_child_is_stopped_and_restarted(tmp_path: Path) -> None:
    eng = PobEngine(_fake_install(tmp_path), idle_timeout=0.4, child_target=_fake_child)
    try:
        pid = int(eng.evaluate(XML).stats["TotalEHP"])
        assert eng.running
        deadline = time.monotonic() + 10
        while eng.running and time.monotonic() < deadline:
            time.sleep(0.1)
        assert eng.running is False
        assert int(eng.evaluate(XML).stats["TotalEHP"]) != pid  # lazily started again
    finally:
        eng.close()
    assert eng.running is False


def test_child_that_cannot_start(tmp_path: Path) -> None:
    eng = PobEngine(_fake_install(tmp_path), idle_timeout=0, child_target=_dead_child)
    with pytest.raises(EngineError):
        eng.evaluate(XML)
    assert eng.running is False


def _dead_child(conn: Connection, pob_dir: str) -> None:
    conn.send(("error", "PoB failed to start: test"))


def test_infinite_values_become_none_and_labels() -> None:
    from poe2gp.pob_engine._lua import _num, source_label

    assert _num(float("inf")) is None and _num(float("nan")) is None
    assert _num(3) == 3.0 and _num("x") is None and _num(True) is None
    slots = {"3": "Amulet"}
    assert (
        source_label("Item:3:Hate Pendant, Solar Amulet", None, slots)
        == "Item: Hate Pendant (Amulet)"
    )
    assert source_label("Tree:61559", "Prism Guard", slots) == "Tree: Prism Guard"
    assert source_label("Base", None, slots) == "Base"
    assert source_label("Skill:PurityOfFirePlayer", None, slots) == "Skill: PurityOfFirePlayer"
    assert source_label("Custom", None, slots) == "Config/Custom"
    # all-elemental rows keep the prefix and add the suffix
    assert (
        source_label("Item:3:Ring, Ruby Ring", None, {"3": "Ring 1"}, elemental=True)
        == "Item: Ring (Ring 1) (all elemental)"
    )
    assert source_label("Tree:1", "Node", slots, elemental=True) == "Tree: Node (all elemental)"


def test_child_is_recycled_after_max_evaluations(tmp_path: Path) -> None:
    eng = PobEngine(
        _fake_install(tmp_path), idle_timeout=0, max_evaluations=3, child_target=_fake_child
    )
    try:
        pids = [int(eng.evaluate(XML).stats["TotalEHP"]) for _ in range(7)]
    finally:
        eng.close()
    assert len(set(pids[:3])) == 1 and len(set(pids[3:6])) == 1
    assert len({pids[0], pids[3], pids[6]}) == 3  # a new child after every 3rd calculation


def test_busy_engine_fails_fast(tmp_path: Path) -> None:
    import threading

    pob = _fake_install(tmp_path, mode="slowstart")  # first call holds the lock for ~3 s
    eng = PobEngine(pob, timeout=1.0, idle_timeout=0, start_timeout=20, child_target=_fake_child)
    first: list[object] = []
    worker = threading.Thread(target=lambda: first.append(eng.evaluate(XML)))
    try:
        worker.start()
        time.sleep(0.4)
        t0 = time.monotonic()
        with pytest.raises(EngineBusy, match="busy"):
            eng.evaluate(XML)
        assert time.monotonic() - t0 < 2.5
        worker.join(15)
        assert len(first) == 1  # the first call was not disturbed
    finally:
        worker.join(15)
        eng.close()


def test_stale_idle_timer_does_nothing(tmp_path: Path) -> None:
    import threading

    eng = PobEngine(_fake_install(tmp_path), idle_timeout=3600, child_target=_fake_child)
    try:
        eng.evaluate(XML)
        assert eng.running and eng._timer is not None
        stale = threading.Timer(3600, lambda: None)
        eng._idle_stop(stale)  # not the current timer: ignored
        assert eng.running
        eng._idle_stop(eng._timer)  # the current one stops the child
        assert not eng.running
    finally:
        eng.close()


def test_input_errors_come_before_any_child_is_started(tmp_path: Path) -> None:
    eng = PobEngine(_fake_install(tmp_path), idle_timeout=0, child_target=_marker_child)
    with pytest.raises(EngineInputError):
        eng.evaluate("<PathOfBuilding2><broken")
    with pytest.raises(EngineInputError):
        eng.evaluate(XML, [Swap("Helmet", "x" * 7000)])
    with pytest.raises(EngineInputError):
        eng.evaluate(XML, [], "not a list")  # type: ignore[arg-type]
    assert not (tmp_path / "started").exists() and not eng.running


def _marker_child(conn: Connection, pob_dir: str) -> None:
    (Path(pob_dir) / "started").write_text("x")
    conn.send(("error", "should never be started"))


def _broken_install(tmp_path: Path, lua: str) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "HeadlessWrapper.lua").write_text(lua)
    return tmp_path


@pytest.mark.parametrize(
    "lua",
    ['error("boom")', "-- loads, but sets up no build mode"],
    ids=["lua-error", "no-build"],
)
def test_broken_pob_install_is_an_engine_error(tmp_path: Path, lua: str) -> None:
    eng = PobEngine(_broken_install(tmp_path, lua), idle_timeout=0, start_timeout=60)
    try:
        with pytest.raises(EngineError, match="failed to start"):
            eng.evaluate(XML)
        assert not eng.running
    finally:
        eng.close()


def test_default_timeouts() -> None:
    from poe2gp.pob_engine.engine import DEFAULT_START_TIMEOUT, DEFAULT_TIMEOUT

    assert DEFAULT_TIMEOUT == 15.0 and DEFAULT_START_TIMEOUT == 120.0


# --- advisor extensions (real PoB) -------------------------------------------------------------

CARRY = (FIX / "carry_build.xml").read_text()
TRADE_FETCH = json.loads(
    (ROOT / "tests" / "fixtures" / "trade" / "fetch.sanitized.json").read_text()
)


def _with_main_skill(xml: str, group: int, active: int) -> str:
    root = ET.fromstring(xml)
    root.find("Build").set("mainSocketGroup", str(group))  # type: ignore[union-attr]
    root.find("Skills/SkillSet").findall("Skill")[group - 1].set("mainActiveSkill", str(active))  # type: ignore[union-attr]
    return ET.tostring(root, encoding="unicode")


@needs_pob
def test_top_roll_alpha_howl(engine: PobEngine, baseline: EvalResult) -> None:
    helmet = engine.item_texts(XML)["Helmet"].text
    cold = next(ln for ln in variants.rolled_lines(helmet) if "Cold Resistance" in ln.text)
    top = engine.evaluate(XML, [Swap("Helmet", variants.with_range(helmet, cold.index, 1))])
    low = engine.evaluate(XML, [Swap("Helmet", variants.with_range(helmet, cold.index, 0))])
    # the rolled 55 (r=0.2) becomes 75 at the top: +20; and 50 at the bottom: -5
    assert baseline.stats["ColdResist"] == 54
    assert top.stats["ColdResist"] == 74 and low.stats["ColdResist"] == 49
    assert variants.displayed_value(cold, 1) == 75


@needs_pob
def test_esh_catalyst_rings(engine: PobEngine, baseline: EvalResult) -> None:
    texts = engine.item_texts(XML)
    swaps = [
        Swap(s, variants.with_catalyst(texts[s].text, "Esh's", 20)) for s in ("Ring 1", "Ring 2")
    ]
    res = engine.evaluate(XML, swaps)
    assert baseline.stats["LightningResist"] == -170
    assert res.stats["LightningResist"] == -182
    assert res.stats["ColdResist"] == baseline.stats["ColdResist"]


@needs_pob
def test_quality_and_rune_variants_change_the_result(
    engine: PobEngine, baseline: EvalResult
) -> None:
    texts = engine.item_texts(XML)
    body = texts["Body Armour"].text
    low_q = engine.evaluate(XML, [Swap("Body Armour", variants.with_quality(body, 0))])
    assert low_q.stats["TotalEHP"] < baseline.stats["TotalEHP"]
    helmet = texts["Helmet"].text
    iron = engine.evaluate(
        XML,
        [
            Swap(
                "Helmet",
                variants.with_rune(helmet, 1, "Greater Iron Rune", known=engine.rune_names()),
            )
        ],
    )
    assert iron.stats["TotalEHP"] > baseline.stats["TotalEHP"]
    assert iron.sockets["Helmet"]["count"] == 2
    assert "18% increased Armour, Evasion and Energy Shield" in iron.sockets["Helmet"]["runes"]


@needs_pob
@pytest.mark.parametrize(("level", "budget"), [(100, 124), (65, 89), (60, 76), (1, 1)])
def test_point_budget_follows_the_level(engine: PobEngine, level: int, budget: int) -> None:
    xml = re.sub(r'(<Build [^>]*\blevel=")\d+', rf"\g<1>{level}", XML, count=1)
    assert engine.tree_info(xml)["points_budget"] == budget


@needs_pob
def test_tree_info(engine: PobEngine) -> None:
    info = engine.tree_info(XML)
    # a level 94 character that has spent everything: 118 of 118, not of level 100's 123
    assert info["points_used"] == 118 and info["points_budget"] == 118
    assert info["ascendancy_used"] == 8 and info["ascendancy_budget"] == 8
    flame = [n for n in info["allocated"] if n["name"] == "The Flame Core"]
    assert len(flame) == 1 and flame[0]["stats"] == ["+10% to Fire Resistance"]
    assert flame[0]["depends"] == 1 and flame[0]["type"] == "Normal"
    assert flame[0].get("free") is True  # quest reward (soul core item), not a passive point
    tattoos = [n for n in info["allocated"] if "Tattoo" in n["name"]]
    assert tattoos and all(n.get("free") is True for n in tattoos)  # quest rewards
    assert [n["id"] for n in info["allocated"]] == sorted(n["id"] for n in info["allocated"])
    cands = info["candidates"]
    assert cands and all(c["path_length"] <= 6 and c["path"] for c in cands)
    assert {c["type"] for c in cands} <= {"Notable", "Keystone", "Socket"}
    assert all(c["path"][0] == c["id"] or c["id"] in c["path"] for c in cands)
    assert not any(c.get("ascendancy") for c in cands)
    assert (c0 := cands[0])["path_length"] == min(c["path_length"] for c in cands)
    assert all(c["path_length"] <= 2 for c in engine.tree_info(XML, 2)["candidates"])
    allocated_ids = {n["id"] for n in info["allocated"]}
    assert not allocated_ids & {c["id"] for c in cands} and c0["stats"]
    with pytest.raises(EngineInputError):
        engine.tree_info(XML, max_points="6")  # type: ignore[arg-type]


@needs_pob
def test_tree_dealloc(engine: PobEngine, baseline: EvalResult) -> None:
    info = engine.tree_info(XML)
    flame = next(n["id"] for n in info["allocated"] if n["name"] == "The Flame Core")
    res = engine.evaluate(XML, tree={"dealloc": [flame]})
    assert res.stats["FireResist"] == 75  # still capped
    assert res.stats["FireResistOverCap"] == baseline.stats["FireResistOverCap"] - 10
    delta = res.info["tree_delta"]
    assert delta == {"added": [], "removed": [flame], "points_delta": delta["points_delta"]}
    assert delta["points_delta"] == -1 or delta["points_delta"] == 0
    # the XML is the source of truth: nothing sticks to the next call
    again = engine.evaluate(XML)
    assert again.stats["FireResistOverCap"] == baseline.stats["FireResistOverCap"]
    assert "tree_delta" not in again.info
    # a node whose removal would orphan others is refused, and so are class/ascendancy nodes
    parent = next(n for n in info["allocated"] if n["depends"] > 1 and not n.get("ascendancy"))
    with pytest.raises(EngineInputError, match="would also remove"):
        engine.evaluate(XML, tree={"dealloc": [parent["id"]]})
    asc = next(n for n in info["allocated"] if n.get("ascendancy"))
    with pytest.raises(EngineInputError, match="ascendancy"):
        engine.evaluate(XML, tree={"dealloc": [asc["id"]]})
    with pytest.raises(EngineInputError, match="not allocated"):
        engine.evaluate(XML, tree={"dealloc": [info["candidates"][0]["id"]]})
    with pytest.raises(EngineInputError, match="unknown"):
        engine.evaluate(XML, tree={"alloc": [9_999_999]})
    # the child survives a refusal (no restart for bad input)
    assert engine.evaluate(XML).stats["TotalEHP"] == pytest.approx(60829.7, abs=0.5)


@needs_pob
def test_tree_joint_dealloc_that_orphans_a_third_node_is_refused(engine: PobEngine) -> None:
    # The fixture tree has no loop, so close one: allocate node 32764 (a link between two
    # branches). Nodes 32764 and 37609 can each be removed alone, but together they cut node
    # 21213 off (PoB's per-node `depends` lists do not show that).
    root = ET.fromstring(XML)
    spec = root.find("Tree/Spec")
    assert spec is not None
    spec.set("nodes", spec.get("nodes", "") + ",32764")
    looped = ET.tostring(root, encoding="unicode")
    assert 32764 in [n["id"] for n in engine.tree_info(looped)["allocated"]]
    for single in (32764, 37609):
        res = engine.evaluate(looped, tree={"dealloc": [single]})
        assert res.info["tree_delta"]["removed"] == [single]
    with pytest.raises(EngineInputError, match="would also remove node 21213"):
        engine.evaluate(looped, tree={"dealloc": [32764, 37609]})
    # nothing sticks: the same request without the pair still evaluates the full tree
    assert engine.evaluate(looped, tree={"dealloc": [32764]}).info["tree_delta"]["removed"] == [
        32764
    ]


@needs_pob
def test_tree_alloc_adds_the_path(engine: PobEngine, baseline: EvalResult) -> None:
    info = engine.tree_info(XML, 4)
    target = next(c for c in info["candidates"] if c["path_length"] >= 2 and c["type"] == "Notable")
    res = engine.evaluate(XML, tree={"alloc": [target["id"]]})
    delta = res.info["tree_delta"]
    assert sorted(delta["added"]) == sorted(target["path"]) and delta["removed"] == []
    assert delta["points_delta"] == target["path_length"]
    # a one-point notable with a visible effect ("Ancient Aegis": more armour from body armour)
    aegis = next(c for c in info["candidates"] if c["name"] == "Ancient Aegis")
    gain = engine.evaluate(XML, tree={"alloc": [aegis["id"]]})
    assert gain.stats["Armour"] > baseline.stats["Armour"]
    assert gain.info["tree_delta"] == {"added": [aegis["id"]], "removed": [], "points_delta": 1}
    # alloc + dealloc together: the same notable path, minus The Flame Core
    flame = next(n["id"] for n in info["allocated"] if n["name"] == "The Flame Core")
    both = engine.evaluate(XML, tree={"alloc": [target["id"]], "dealloc": [flame]})
    assert flame in both.info["tree_delta"]["removed"]


@needs_pob
def test_rune_catalog(engine: PobEngine) -> None:
    helmet = {r["name"]: r for r in engine.rune_catalog(XML, "Helmet")}
    assert len(helmet) > 20
    assert helmet["Greater Iron Rune"]["type"] == "Rune"
    assert helmet["Greater Iron Rune"]["level_req"] > helmet["Lesser Iron Rune"]["level_req"]
    assert helmet["Greater Iron Rune"]["stats"] == [
        "18% increased Armour, Evasion and Energy Shield"
    ]
    assert (
        helmet["Greater Iron Rune"]["bonded"] == ["+40 to maximum Life", "+40 to maximum Mana"]
        or (helmet["Greater Iron Rune"]["bonded"])
    )
    assert any(r["type"] == "SoulCore" for r in helmet.values())
    shield = {r["name"] for r in engine.rune_catalog(XML, "Weapon 2")}
    assert "Ox Idol" in shield and shield != set(helmet)  # slot-specific
    best = variants.best_by_family(list(helmet.values()), 94)
    assert [r["name"] for r in best if r["name"].endswith("Iron Rune")] == ["Perfect Iron Rune"]
    low = variants.best_by_family(list(helmet.values()), 37)
    assert [r["name"] for r in low if r["name"].endswith("Iron Rune")] == ["Greater Iron Rune"]
    for slot in ("Jewel 7960", "Nope"):
        with pytest.raises(EngineInputError):
            engine.rune_catalog(XML, slot)
    assert engine.rune_catalog(XML, "Belt") == []  # nothing socketable there


@needs_pob
def test_damage_keys(engine: PobEngine) -> None:
    carry = engine.evaluate(CARRY)
    assert carry.stats["CombinedDPS"] == pytest.approx(374069.5, abs=1)
    assert carry.stats["FullDPS"] == 0  # PoB's Full DPS list is empty on this build ...
    assert carry.stats["DamageDPS"] == carry.stats["CombinedDPS"]  # ... so DamageDPS falls back
    assert carry.stats["TotalDPS"] > 0 and carry.stats["EnemyCurseLimit"] == 1
    assert "CurseEffectMod" not in carry.stats  # absent when PoB does not output it
    support = engine.evaluate(XML)
    assert support.stats["DamageDPS"] == 0 and support.stats["PresenceRadius"] == 101
    # with a curse as the main skill PoB outputs CurseEffectMod (Blasphemy group, 2nd skill)
    curse = engine.evaluate(_with_main_skill(XML, 13, 2))
    assert curse.stats["CurseEffectMod"] == pytest.approx(1.1505, abs=1e-3)
    assert curse.info["main_skill"] == "Elemental Weakness"


@needs_pob
def test_party_buffs_raise_carry_dps(engine: PobEngine) -> None:
    buffs = engine.export_buffs(XML)
    blocks = xmlswap.parse_buffs(buffs)
    assert {"PartyMemberStats", "Aura", "Curse", "EnemyMods"} <= set(blocks)
    assert "EnemyLightningResistEqualToYours" in blocks["PartyMemberStats"]
    assert "Elemental Weakness" in blocks["Curse"] and "Discipline" in blocks["Aura"]
    alone = engine.evaluate(CARRY).stats["DamageDPS"]
    boosted = engine.evaluate(CARRY, imported_buffs=buffs).stats["DamageDPS"]
    assert alone == pytest.approx(374069.5, abs=1)
    assert boosted > alone * 1.05  # spec: > 5 %; measured 2.3x
    assert boosted == pytest.approx(870674, rel=0.001)
    # every block counts on its own
    for name in ("PartyMemberStats", "Aura", "EnemyMods"):
        only = f'<PathOfBuilding2><Party><ExportedBuffs name="{name}">'
        only += blocks[name].replace("&", "&amp;").replace("<", "&lt;")
        only += "</ExportedBuffs></Party></PathOfBuilding2>"
        assert engine.evaluate(CARRY, imported_buffs=only).stats["DamageDPS"] > alone


def _two_curse_carry(keep: str | None = None) -> str:
    """The carry plus the support's Blasphemy group (Elemental Weakness + Temporal Chains), or
    only the curse ``keep``. The carry's own curse limit is 1."""
    support = ET.fromstring(XML)
    group = copy.deepcopy(support.find("Skills/SkillSet").findall("Skill")[12])  # type: ignore[union-attr]
    for gem in list(group.findall("Gem")):
        if gem.get("nameSpec") in ("Elemental Weakness", "Temporal Chains") and keep not in (
            None,
            gem.get("nameSpec"),
        ):
            group.remove(gem)
    root = ET.fromstring(CARRY)
    root.find("Skills/SkillSet").append(group)  # type: ignore[union-attr]
    return ET.tostring(root, encoding="unicode")


def _unmanaged_carry() -> str:
    """Two own curses over a limit of 1, with the surplus one (Elemental Weakness) as the main
    skill: its gem cannot be switched off without losing the main skill."""
    carry = _two_curse_carry()
    return _with_main_skill(carry, len(ET.fromstring(carry).findall("Skills/SkillSet/Skill")), 2)


@needs_pob
def test_party_buffs_are_deterministic_across_processes() -> None:
    # PoB keeps one of several ally curses in hash order (per process); the curse shim makes the
    # carry apply all of them, so every fresh child agrees
    pob = _pob_dir()
    assert pob is not None
    builds = {
        "unmanaged": _unmanaged_carry(),
        "plain": CARRY,
        "two": _two_curse_carry(),
        "ew": _two_curse_carry("Elemental Weakness"),
    }
    results: dict[str, list[float]] = {name: [] for name in builds}
    for _ in range(3):
        eng = PobEngine(pob, timeout=60)
        try:
            buffs = eng.export_buffs(XML)
            for name, xml in builds.items():
                results[name].append(eng.evaluate(xml, imported_buffs=buffs).stats["DamageDPS"])
        finally:
            eng.close()
    for name, values in results.items():
        assert len(set(values)) == 1, (name, values)


@needs_pob
def test_curse_shim_plain_carry(engine: PobEngine) -> None:
    buffs = engine.export_buffs(XML)
    res = engine.evaluate(CARRY, imported_buffs=buffs)
    shim = res.info["curse_shim"]
    # carry limit 1, two imported curses, no curse of its own: one more slot (own mark aside)
    assert shim["own_limit"] == 1 and shim["added"] == 1 and shim["disabled"] == []
    assert shim["imported"] == ["Elemental Weakness", "Temporal Chains"]
    assert res.stats["EnemyCurseLimit"] == 1  # the carry's own limit, not the raised one
    assert res.stats["DamageDPS"] == pytest.approx(870674.3, rel=1e-4)
    assert "curse_shim" not in engine.evaluate(CARRY).info  # only when buffs are imported


@needs_pob
def test_curse_shim_surplus_own_curse_stays_off(engine: PobEngine) -> None:
    # own curses beyond the carry's limit are not applied in the game; the extra slot for the
    # imported curse must not let one of them in
    buffs = engine.export_buffs(XML)
    two = _two_curse_carry()
    alone = engine.evaluate(two)
    assert alone.stats["EnemyCurseLimit"] == 1
    res = engine.evaluate(two, imported_buffs=buffs)
    shim = res.info["curse_shim"]
    # PoB prefers the curse in the higher gem socket (Temporal Chains); Elemental Weakness is
    # the surplus one
    assert "Temporal Chains" in shim["applied"] and "Elemental Weakness" not in shim["applied"]
    assert shim["disabled"] == ["Elemental Weakness"] and shim["added"] == 1
    assert shim["unmanaged"] == []
    assert res.stats["EnemyCurseLimit"] == 1
    # exact: the same as a carry that only ever had Temporal Chains
    only_tc = _two_curse_carry("Temporal Chains")
    assert alone.stats["DamageDPS"] == pytest.approx(
        engine.evaluate(only_tc).stats["DamageDPS"], rel=1e-9
    )
    with_tc = engine.evaluate(only_tc, imported_buffs=buffs)
    assert res.stats["DamageDPS"] == pytest.approx(with_tc.stats["DamageDPS"], rel=1e-9)
    # the imported Elemental Weakness does apply (the carry's own copy was switched off)
    assert res.stats["DamageDPS"] > alone.stats["DamageDPS"] * 1.05


@needs_pob
def test_curse_shim_unmanaged_surplus_curse_warns_and_is_deterministic(
    engine: PobEngine,
) -> None:
    buffs = engine.export_buffs(XML)
    xml = _unmanaged_carry()
    res = engine.evaluate(xml, imported_buffs=buffs)
    shim = res.info["curse_shim"]
    assert shim["unmanaged"] == ["Elemental Weakness"] and shim["disabled"] == []
    assert shim["added"] == 0 and shim["dropped"] == ["Elemental Weakness"]
    assert res.stats["EnemyCurseLimit"] == 1
    assert CURSE_SHIM_WARNING in res.warnings
    # no warning when everything could be handled
    plain = engine.evaluate(_two_curse_carry(), imported_buffs=buffs)
    assert CURSE_SHIM_WARNING not in plain.warnings


@needs_pob
def test_curse_shim_same_name_curse_is_not_doubled(engine: PobEngine) -> None:
    # carry owns Elemental Weakness; the support's copy is skipped (PoB: same name), and the
    # carry's slot is not consumed by it: Temporal Chains still fits
    buffs = engine.export_buffs(XML)
    ew = _two_curse_carry("Elemental Weakness")
    res = engine.evaluate(ew, imported_buffs=buffs)
    shim = res.info["curse_shim"]
    assert "Elemental Weakness" in shim["applied"] and shim["disabled"] == []
    assert shim["added"] == 1  # only Temporal Chains needs a slot, not both imported curses
    assert res.stats["DamageDPS"] == pytest.approx(833134.5, rel=1e-4)
    assert res.stats["DamageDPS"] > engine.evaluate(ew).stats["DamageDPS"] * 1.05


@needs_pob
def test_doryani_enemy_res_reaches_carry(engine: PobEngine) -> None:
    # Doryani's Prototype: "Enemies in your Presence have Lightning Resistance equal to yours".
    # PoB exports it as PartyMemberStats (EnemyLightningResistEqualToYours + LightningResist=N)
    # and applies it on the carry natively: no config shim was needed.
    def carry_dps(mods: list[str]) -> float:
        buffs = engine.export_buffs(XML, custom_mods=mods)
        return engine.evaluate(CARRY, imported_buffs=buffs).stats["DamageDPS"]

    stats = xmlswap.parse_buffs(engine.export_buffs(XML))["PartyMemberStats"]
    assert "LightningResist=-170" in stats
    base = carry_dps([])
    lower = carry_dps(["-20% to Lightning Resistance"])  # -170 -> -190
    higher = carry_dps(["+100% to Lightning Resistance"])  # -170 -> -70
    assert lower > base > higher
    assert (
        "LightningResist=-190"
        in xmlswap.parse_buffs(
            engine.export_buffs(XML, custom_mods=["-20% to Lightning Resistance"])
        )["PartyMemberStats"]
    )


@needs_pob
def test_export_buffs_with_swaps_and_tree(engine: PobEngine) -> None:
    plain = xmlswap.parse_buffs(engine.export_buffs(XML))
    texts = engine.item_texts(XML)
    esh = [
        Swap(s, variants.with_catalyst(texts[s].text, "Esh's", 20)) for s in ("Ring 1", "Ring 2")
    ]
    swapped = xmlswap.parse_buffs(engine.export_buffs(XML, esh))
    assert "LightningResist=-182" in swapped["PartyMemberStats"]
    assert "LightningResist=-170" in plain["PartyMemberStats"]
    with pytest.raises(EngineInputError):
        engine.export_buffs(XML, tree={"alloc": [9_999_999]})
    with pytest.raises(EngineInputError):
        engine.evaluate(CARRY, imported_buffs="<nope/>")


@needs_pob
def test_trade_weights_helmet(engine: PobEngine) -> None:
    cold_res = "explicit.stat_4220027924"  # "+#% to Cold Resistance" on the trade site
    out = engine.trade_weights(XML, "Helmet", [{"stat": "TotalEHP", "weight": 1}])
    ids = [w["id"] for w in out["weights"]]
    assert cold_res in ids[:3]  # the build lacks cold res (54 of 75)
    assert out["status"] == "securable"
    weights = [w["weight"] for w in out["weights"]]
    assert all(w > 0 for w in weights) and len(out["weights"]) <= 30
    mean = [w["mean_stat_diff"] for w in out["weights"]]
    assert mean == sorted(mean, reverse=True)
    group = next(g for g in out["query_stats"] if g["type"] == "weight")
    assert [f["id"] for f in group["filters"]][:3] == ids[:3]
    assert all(set(f["value"]) == {"weight"} for f in group["filters"])
    assert out["base_filters"]["type_filters"]["filters"]["category"]["option"] == "armour.helmet"
    assert json.loads(json.dumps(out)) == out  # JSON-ready
    # max_mods trims both lists
    short = engine.trade_weights(XML, "Helmet", [{"stat": "TotalEHP", "weight": 1}], max_mods=3)
    assert len(short["weights"]) == 3
    assert len(next(g for g in short["query_stats"] if g["type"] == "weight")["filters"]) <= 3
    # the carry's damage works as a weight too ("DamageDPS" = FullDPS, else CombinedDPS)
    dps = engine.trade_weights(
        CARRY, "Helmet", [{"stat": "TotalEHP", "weight": 0.3}, {"stat": "DamageDPS", "weight": 0.5}]
    )
    assert dps["weights"] and dps["stats_used"][1]["stat"] == "CombinedDPS"


@needs_pob
def test_trade_weights_rejects_bad_input(engine: PobEngine) -> None:
    good = [{"stat": "TotalEHP", "weight": 1}]
    cases: list[tuple[str, list]] = [
        ("Nope", good),
        ("Helmet", []),
        ("Helmet", [{"stat": "Total EHP", "weight": 1}]),
        ("Helmet", [{"stat": "TotalEHP", "weight": float("nan")}]),
        ("Helmet", [{"stat": "TotalEHP", "weight": 0}]),
        ("Helmet", [{"stat": "TotalEHP"}]),
        ("Helmet", "TotalEHP"),  # type: ignore[list-item]
    ]
    for slot, weights in cases:
        with pytest.raises(EngineInputError):
            engine.trade_weights(XML, slot, weights)
    with pytest.raises(EngineInputError):
        engine.trade_weights(XML, "Helmet", good, max_mods=0)


@needs_pob
def test_trade_item_roundtrip(engine: PobEngine, baseline: EvalResult) -> None:
    listing = TRADE_FETCH["result"][0]
    text = engine.item_text_from_trade(listing)
    lines = text.splitlines()
    assert lines[0] == "Rarity: Unique" and lines[1:3] == ["Alpha's Howl", "Plumed Cap"]
    assert "+75% to Cold Resistance" in lines and "+60 to Spirit" in lines
    assert "99% increased Evasion Rating" in lines  # GGG's [Evasion|Evasion] markup is resolved
    assert not any("[" in ln or "|" in ln for ln in lines)
    # PoB parses it to the same mods: the listing's +75% cold res replaces our rolled 55
    res = engine.evaluate(XML, [Swap("Helmet", text)])
    assert res.slots["Helmet"] == "Alpha's Howl"
    assert res.stats["ColdResist"] == baseline.stats["ColdResist"] - 55 + 75
    assert res.stats["Spirit"] == baseline.stats["Spirit"]
    assert not [w for w in res.warnings if "Cold" in w or "Spirit" in w]
    # the bare item object works too, and several listings convert in order
    assert engine.item_text_from_trade(listing["item"]) == text
    both = engine.item_texts_from_trade(TRADE_FETCH["result"])
    assert both[0] == text and len(both) == len(TRADE_FETCH["result"])
    with pytest.raises(EngineInputError):
        engine.item_text_from_trade("nope")  # type: ignore[arg-type]
    with pytest.raises(EngineInputError):
        engine.item_texts_from_trade([])


def test_trade_weights_needs_the_trade_data(tmp_path: Path) -> None:
    pob = _fake_install(tmp_path)
    eng = PobEngine(pob, idle_timeout=0, child_target=_marker_child)
    with pytest.raises(EngineUnavailable, match="QueryMods"):
        eng.trade_weights(XML, "Helmet", [{"stat": "TotalEHP", "weight": 1}])
    assert not (tmp_path / "started").exists()


def test_new_ops_validate_before_starting_a_child(tmp_path: Path) -> None:
    eng = PobEngine(_fake_install(tmp_path), idle_timeout=0, child_target=_marker_child)
    calls = [
        lambda: eng.evaluate(XML, tree={"alloc": [0]}),
        lambda: eng.evaluate(XML, imported_buffs="<x/>"),
        lambda: eng.export_buffs(XML, tree="x"),  # type: ignore[arg-type]
        lambda: eng.tree_info(XML, max_points=True),
        lambda: eng.rune_catalog(XML, "Jewel 7960"),
        lambda: eng.item_text_from_trade([]),  # type: ignore[arg-type]
    ]
    for call in calls:
        with pytest.raises(EngineInputError):
            call()
    assert not (tmp_path / "started").exists() and not eng.running


@needs_pob
def test_rune_names_and_with_rune_known(engine: PobEngine) -> None:
    known = engine.rune_names()
    assert engine.rune_names() is known  # cached
    assert {"Greater Iron Rune", "Bear Idol", "Soul Core of Atmohua", "Ox Idol"} <= known
    helmet = engine.item_texts(XML)["Helmet"].text
    assert variants.with_rune(helmet, 1, "Greater Iron Rune", known=known)
    with pytest.raises(EngineInputError):
        variants.with_rune(helmet, 1, "Greater Iron Runes", known=known)
    # and PoB really rebuilds the lines: the swap evaluates with the new rune's effect
    out = engine.evaluate(
        XML, [Swap("Helmet", variants.with_rune(helmet, 1, "Greater Iron Rune", known=known))]
    )
    assert "18% increased Armour, Evasion and Energy Shield" in out.sockets["Helmet"]["runes"]


@needs_pob
def test_trade_conversion_is_robust_against_hostile_listings(engine: PobEngine) -> None:
    listing = TRADE_FETCH["result"][0]
    good = engine.item_text_from_trade(listing)
    # a Lua error inside PoB's conversion is bad input, and the child stays up
    bad = copy.deepcopy(listing)
    bad["item"]["properties"] = 5
    with pytest.raises(EngineInputError):
        engine.item_text_from_trade(bad)
    assert engine.item_text_from_trade(listing) == good
    # lone surrogate, NaN and absurd nesting are rejected or handled in the parent
    lone = copy.deepcopy(listing)
    lone["item"]["name"] = "\ud800"
    with pytest.raises(EngineInputError):
        engine.item_text_from_trade(lone)
    nan = copy.deepcopy(listing)
    nan["item"]["ilvl"] = float("nan")
    with pytest.raises(EngineInputError):
        engine.item_text_from_trade(nan)
    deep: dict = {}
    cur = deep
    for _ in range(5000):
        cur["x"] = {}
        cur = cur["x"]
    deep_listing = copy.deepcopy(listing)
    deep_listing["item"]["extra"] = deep
    with pytest.raises(EngineInputError):
        engine.item_text_from_trade(deep_listing)
    assert engine.item_text_from_trade(listing) == good


@needs_pob
def test_trade_rows_are_matched_by_listing_not_by_position(engine: PobEngine) -> None:
    texts = engine.item_texts_from_trade(TRADE_FETCH["result"][:3])
    singles = [engine.item_text_from_trade(r) for r in TRADE_FETCH["result"][:3]]
    assert texts == singles
    # entries that already carry (even duplicate) ids still convert in order
    dup = [copy.deepcopy(r) for r in TRADE_FETCH["result"][:2]]
    dup[0]["id"] = dup[1]["id"] = "same"
    assert engine.item_texts_from_trade(dup) == texts[:2]


# --- conditions and config options (spec planner-visuals V-9 / V-10) ------------------------


def _idol_swap(engine: PobEngine) -> list[Swap]:
    """The Sacred Flame sceptre with the Idol of Ralakesh in its socket."""
    item = engine.item_texts(XML)["Weapon 1"]
    text = variants.with_rune(item.text, 0, "Idol of Ralakesh", known=engine.rune_names())
    return [Swap("Weapon 1", text)]


@needs_pob
def test_conditional_lines_lists_the_idol_companion_line(engine: PobEngine) -> None:
    rows = engine.conditional_lines(XML, _idol_swap(engine))
    assert list(rows) == ["Weapon 1"]
    companion = [r for r in rows["Weapon 1"] if "Companion is in your Presence" in r["line"]]
    assert len(companion) == 1
    assert companion[0]["config_var"] == "companionInPresence"
    assert companion[0]["conditions"][0]["var"] == "CompanionInPresence"
    assert companion[0]["conditions"][0]["type"] == "Condition"
    # a condition no config option sets has no config_var
    enemy = [r for r in rows["Weapon 1"] if "Lowest Resistance" in r["line"]]
    assert enemy and "config_var" not in enemy[0]
    # without swaps every equipped slot is looked at; the worn sceptre has no companion line
    assert not any(
        "Companion" in r["line"] for rs in engine.conditional_lines(XML).values() for r in rs
    )


@needs_pob
def test_evaluate_reports_the_conditional_lines_of_swapped_items(engine: PobEngine) -> None:
    result = engine.evaluate(XML, _idol_swap(engine))
    assert any(
        c["slot"] == "Weapon 1" and c.get("config_var") == "companionInPresence"
        for c in result.conditions
    )
    assert engine.evaluate(XML).conditions == []


@needs_pob
def test_config_override_drops_the_idol_gain(engine: PobEngine, baseline: EvalResult) -> None:
    swaps = _idol_swap(engine)
    on = engine.evaluate(XML, swaps)
    off = engine.evaluate(XML, swaps, config_overrides={"companionInPresence": False})
    assert on.stats["TotalEHP"] > baseline.stats["TotalEHP"] * 1.1  # +16% with the wolves
    assert off.stats["TotalEHP"] == pytest.approx(baseline.stats["TotalEHP"], rel=1e-6)
    assert off.stats["Armour"] < on.stats["Armour"]
    # the override is a real config input: the base without the idol is unchanged (no other
    # companion line in this build)
    plain = engine.evaluate(XML, config_overrides={"companionInPresence": False})
    assert plain.stats["TotalEHP"] == pytest.approx(baseline.stats["TotalEHP"], rel=1e-6)
    # export_buffs accepts the same override
    assert engine.export_buffs(XML, config_overrides={"companionInPresence": False})


@needs_pob
def test_config_overrides_are_validated(engine: PobEngine) -> None:
    for bad in (
        {"noSuchOption": True},
        {"companionInPresence": 3},  # a check box takes a boolean
        {"enemyLevel": True},  # a number option takes a number
        {"bad name": True},
        {"companionInPresence": "yes"},
    ):
        with pytest.raises(EngineInputError):
            engine.evaluate(XML, config_overrides=bad)  # type: ignore[arg-type]
    out = engine.evaluate(XML, config_overrides={"enemyLevel": 70})  # numbers work
    assert out.stats["TotalEHP"] is not None


@needs_pob
def test_default_on_config(engine: PobEngine) -> None:
    rows = {r["var"]: r for r in engine.default_on_config(XML)}
    assert len(rows) == 14
    assert rows["companionInPresence"] == {
        "var": "companionInPresence",
        "label": "Is a Companion in your Presence?",
        "explicit": False,
        "value": True,
    }
    # an export that names the option sets it explicitly (PoB writes inputs that differ)
    explicit = XML.replace(
        '<ConfigSet id="1" title="Default">',
        '<ConfigSet id="1" title="Default"><Input name="companionInPresence" boolean="false"/>',
    )
    got = {r["var"]: r for r in engine.default_on_config(explicit)}["companionInPresence"]
    assert got["explicit"] is True and got["value"] is False
    # and evaluating it keeps that choice
    assert engine.evaluate(explicit).stats["TotalEHP"] is not None


@needs_pob
def test_condition_sources_names_the_granting_item(engine: PobEngine) -> None:
    rows = engine.condition_sources(XML)["companionInPresence"]
    assert rows == [
        {"skill": "Werewolf Pack", "item": "Alpha's Howl, Plumed Cap", "slot": "Helmet"}
    ]


def test_config_inputs_are_written_as_inputs() -> None:
    out = xmlswap.prepare(XML, config_overrides={"companionInPresence": False, "enemyLevel": 70})[0]
    inputs = xmlswap.config_inputs(out)
    assert inputs["companionInPresence"] is False and inputs["enemyLevel"] == 70.0
    assert xmlswap.config_inputs(XML) == {}  # the fixture sets nothing explicitly
    # an existing input is replaced, not doubled
    twice = xmlswap.prepare(out, config_overrides={"companionInPresence": True})[0]
    assert twice.count('name="companionInPresence"') == 1
    assert xmlswap.config_inputs(twice)["companionInPresence"] is True


def test_curse_strength_and_area_are_reported(engine: PobEngine, baseline: EvalResult) -> None:
    """Blasphemy curses follow curse magnitude and area of effect, never the Presence radius."""
    strength, area = baseline.stats["CurseMagnitudeMod"], baseline.stats["CurseAreaMod"]
    assert strength and area
    stronger = engine.evaluate(XML, custom_mods=["20% increased Curse Magnitudes"]).stats
    assert stronger["CurseMagnitudeMod"] > strength and stronger["CurseAreaMod"] == area
    wider = engine.evaluate(XML, custom_mods=["20% increased Area of Effect"]).stats
    assert wider["CurseAreaMod"] > area and wider["CurseMagnitudeMod"] == strength
    presence = engine.evaluate(XML, custom_mods=["50% increased Presence Area of Effect"]).stats
    assert presence["PresenceRadius"] > baseline.stats["PresenceRadius"]
    assert presence["CurseAreaMod"] == area
