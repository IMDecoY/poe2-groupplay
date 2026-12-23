"""Pure item-text edits (variants.py): no PoB, no Lua."""

from __future__ import annotations

from pathlib import Path

import pytest

from poe2gp.pob_engine import variants as v
from poe2gp.pob_engine import xmlswap
from poe2gp.pob_engine.types import EngineInputError

FIX = Path(__file__).parent / "fixtures" / "pob"
ITEMS = xmlswap.item_texts((FIX / "planner_build.xml").read_text())
HELMET = ITEMS["Helmet"].text
GAME = (FIX / "svalinn_game.txt").read_text()


def _cold(text: str) -> v.RolledLine:
    return next(ln for ln in v.rolled_lines(text) if "Cold Resistance" in ln.text)


def test_rolled_lines_kinds_and_ranges() -> None:
    lines = v.rolled_lines(HELMET)
    kinds = [ln.kind for ln in lines]
    assert kinds[:3] == ["rune"] * 3 and kinds[3] == "implicit" and set(kinds[4:]) == {"explicit"}
    cold = _cold(HELMET)
    assert cold.ranges == ((50.0, 75.0),) and cold.r == 0.2
    assert "cold" in cold.tags and cold.text == "+(50-75)% to Cold Resistance"
    assert HELMET.splitlines()[cold.index].endswith("+(50-75)% to Cold Resistance")
    # affix header lines of rares ("Prefix: {range:..}") are not modifier lines
    rare = ITEMS["Amulet"].text
    assert all(not ln.text.startswith(("Prefix", "Suffix")) for ln in v.rolled_lines(rare))
    flags = {f for ln in v.rolled_lines(rare) for f in ln.flags}
    assert {"crafted", "desecrated", "fractured", "prefix", "suffix"} <= flags
    # trailing state lines (Corrupted) are not modifiers
    assert all(ln.text != "Corrupted" for ln in lines)


def test_with_range_changes_only_its_line() -> None:
    cold = _cold(HELMET)
    out = v.with_range(HELMET, cold.index, 1)
    a, b = HELMET.splitlines(keepends=True), out.splitlines(keepends=True)
    assert len(a) == len(b)
    assert [i for i, (x, y) in enumerate(zip(a, b, strict=True)) if x != y] == [cold.index]
    assert "{range:1}+(50-75)% to Cold Resistance" in b[cold.index]
    assert v.displayed_value(_cold(out)) == 75
    assert v.displayed_value(cold) == 55 and v.displayed_value(cold, 0) == 50
    # a line without a roll tag gets one; fractional rolls are written compactly
    plain = HELMET.replace("{range:0.2}+(50-75)%", "+(50-75)%")
    assert "{range:0.25}" in v.with_range(plain, _cold(plain).index, 0.25)
    # CRLF items stay CRLF
    crlf = HELMET.replace("\n", "\r\n")
    assert "\r\n" in v.with_range(crlf, _cold(crlf).index, 0.5) and "\n" not in (
        v.with_range(crlf, _cold(crlf).index, 0.5).replace("\r\n", "")
    )


def test_with_range_rejects_bad_input() -> None:
    cold = _cold(HELMET)
    for bad in (1.5, -0.1, float("nan"), True, "1"):
        with pytest.raises(EngineInputError):
            v.with_range(HELMET, cold.index, bad)  # type: ignore[arg-type]
    spirit = next(ln for ln in v.rolled_lines(HELMET) if ln.text == "+60 to Spirit")
    with pytest.raises(EngineInputError, match="range"):
        v.with_range(HELMET, spirit.index, 0.5)
    with pytest.raises(EngineInputError):
        v.with_range(HELMET, 0, 0.5)  # a header line
    with pytest.raises(EngineInputError):
        v.with_range(HELMET, 999, 0.5)
    with pytest.raises(EngineInputError, match="game text"):
        v.rolled_lines(GAME)


def test_displayed_value_single_range_only() -> None:
    two = v.RolledLine(
        0, "Adds (1-3) to (5-9) Fire Damage", "explicit", (), ((1, 3), (5, 9)), 0.5, ()
    )
    assert v.displayed_value(two) is None
    none = v.RolledLine(0, "+60 to Spirit", "explicit", (), (), None, ())
    assert v.displayed_value(none) is None
    dec = v.RolledLine(
        0, "(18.1-23) Life Regeneration per second", "explicit", (), ((18.1, 23.0),), 1, ()
    )
    assert v.displayed_value(dec) == 23.0 and v.displayed_value(dec, 0) == 18.1
    neg = v.RolledLine(0, "-(10-20)% to Fire Resistance", "explicit", (), ((10, 20),), 0.5, ())
    assert v.displayed_value(neg) == -15


def test_with_quality_and_catalyst() -> None:
    q = v.with_quality(HELMET, 10)
    assert "Quality: 10\n" in q and q.count("Quality:") == 1
    bare = HELMET.replace("Quality: 20\n", "")
    inserted = v.with_quality(bare, 7).splitlines()
    assert inserted[inserted.index("Quality: 7") + 1] == "Sockets: S S"  # before the sockets
    esh = v.with_catalyst(HELMET, "Esh's", 20)
    lines = esh.splitlines()
    at = lines.index("Catalyst: Esh's")
    assert lines[at - 1] == "Quality: 20" and lines[at + 1] == "CatalystQuality: 20"
    again = v.with_catalyst(esh, "Tul's", 12)
    assert "Esh's" not in again and "Catalyst: Tul's" in again and "CatalystQuality: 12" in again
    assert v.with_catalyst(esh, None) == HELMET
    for call in (
        lambda: v.with_catalyst(HELMET, "Nope"),
        lambda: v.with_catalyst(HELMET, "Esh's", 99),
        lambda: v.with_quality(HELMET, 99),
        lambda: v.with_quality(HELMET, "5"),  # type: ignore[arg-type]
        lambda: v.with_quality(GAME, 5),
    ):
        with pytest.raises(EngineInputError):
            call()


KNOWN_RUNES = {"Bear Idol", "Soul Core of Atmohua", "Greater Iron Rune", "Adept Rune", "Ox Idol"}


def test_with_rune() -> None:
    out = v.with_rune(HELMET, 1, "Greater Iron Rune", known=KNOWN_RUNES)
    assert xmlswap._rune_names(out) == ["Bear Idol", "Greater Iron Rune"]
    assert "{rune}" not in out and "Implicits: 1" in out  # stale rune lines dropped
    assert "Grants Skill: Level 15 Werewolf Pack" in out
    emptied = v.with_rune(HELMET, 0, "None", known=KNOWN_RUNES)
    assert xmlswap._rune_names(emptied) == ["None", "Soul Core of Atmohua"]
    # an empty socket gets a name; the second socket of a one-socket item does not exist
    shield = ITEMS["Weapon 2"].text
    assert xmlswap._rune_names(v.with_rune(shield, 0, "Adept Rune", known=KNOWN_RUNES)) == [
        "Adept Rune"
    ]
    for call in (
        lambda: v.with_rune(shield, 1, "Adept Rune", known=KNOWN_RUNES),
        lambda: v.with_rune(shield, -1, "Adept Rune", known=KNOWN_RUNES),
        lambda: v.with_rune(shield, 0, "bad\nname", known=KNOWN_RUNES),
        lambda: v.with_rune(shield, 0, "", known=KNOWN_RUNES),
        lambda: v.with_rune(GAME, 0, "Adept Rune", known=KNOWN_RUNES),
    ):
        with pytest.raises(EngineInputError):
            call()
    # rune lines without names cannot be edited per socket
    nameless = "\n".join(ln for ln in HELMET.splitlines() if not ln.startswith("Rune:"))
    with pytest.raises(EngineInputError, match="names"):
        v.with_rune(nameless, 0, "Adept Rune", known=KNOWN_RUNES)


def test_best_by_family() -> None:
    catalog = [
        {"name": "Lesser Iron Rune", "level_req": 1},
        {"name": "Iron Rune", "level_req": 20},
        {"name": "Greater Iron Rune", "level_req": 40},
        {"name": "Perfect Iron Rune", "level_req": 60},
        {"name": "Lesser Desert Rune", "level_req": 1},
        {"name": "Hayoxi's Soul Core of Heatproofing", "level_req": 50},
    ]
    names = [r["name"] for r in v.best_by_family(catalog, 45)]
    assert names == ["Greater Iron Rune", "Lesser Desert Rune"]  # the soul core needs level 50
    top = [r["name"] for r in v.best_by_family(catalog, 94)]
    assert top == ["Hayoxi's Soul Core of Heatproofing", "Lesser Desert Rune", "Perfect Iron Rune"]
    assert v.rune_family("Greater Iron Rune") == ("Iron Rune", 2)
    assert v.rune_family("Iron Rune") == ("Iron Rune", 1)


def test_multi_value_range_tag_reports_no_roll() -> None:
    # PoB reads the tag with tonumber(): "0.5,0.3" fails and the line gets its default roll
    text = HELMET.replace("{range:0.2}+(50-75)%", "{range:0.5,0.3}+(50-75)%")
    assert text != HELMET
    cold = _cold(text)
    assert cold.r is None and cold.ranges == ((50.0, 75.0),)
    assert v.displayed_value(cold) == 62.5 or v.displayed_value(cold) == 63  # the default 0.5 roll
    fixed = v.with_range(text, cold.index, 1)  # an explicit roll replaces the odd tag
    assert _cold(fixed).r == 1 and "0.5,0.3" not in fixed


def test_with_rune_checks_every_name_against_the_known_set() -> None:
    known = {"Bear Idol", "Soul Core of Atmohua", "Greater Iron Rune", "Adept Rune"}
    ok = v.with_rune(HELMET, 1, "Greater Iron Rune", known=known)
    assert xmlswap._rune_names(ok) == ["Bear Idol", "Greater Iron Rune"]
    assert v.with_rune(HELMET, 1, "None", known=known)  # emptying needs no known name
    with pytest.raises(EngineInputError, match="Nonexistent Rune"):
        v.with_rune(HELMET, 1, "Nonexistent Rune", known=known)
    # PoB only rebuilds the rune lines when ALL names are known: an unknown OTHER socket counts
    with pytest.raises(EngineInputError, match="Soul Core of Atmohua"):
        v.with_rune(HELMET, 0, "Adept Rune", known=known - {"Soul Core of Atmohua"})
    # known is mandatory: the pure function cannot judge names without it
    with pytest.raises(TypeError):
        v.with_rune(HELMET, 0, "Made Up")  # type: ignore[call-arg]
