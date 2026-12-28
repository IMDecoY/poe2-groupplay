"""The advisor's rules for support builds: the job for the group comes before EHP."""

from __future__ import annotations

import pytest

from poe2gp import planner_support as ps
from poe2gp import planner_value as pv

JEWEL = """Rarity: RARE
Plague Spark
Time-Lost Diamond
Implicits: 0
{tags:caster,curse}{prefix}Notable Passive Skills in Radius also grant 1% increased Curse Magnitudes
{range:0.5}(10-20)% increased maximum Energy Shield
{tags:aura}Allies in your Presence deal 12% increased Damage
20% reduced Slowing Potency of Debuffs on You"""


def test_weaker_curses_and_more_missing_spirit_are_breaks() -> None:
    base = {"CurseMagnitudeMod": 1.5, "CurseAreaMod": 1.2, "Spirit": 257.0, "SpiritUnreserved": -31}
    assert ps.stat_breaks(base, dict(base)) == []
    assert ps.stat_breaks(base, {**base, "CurseMagnitudeMod": 1.6, "CurseAreaMod": 1.3}) == []
    assert ps.stat_breaks(base, {**base, "CurseMagnitudeMod": 1.461}) == [
        "2.6% less curse strength"
    ]
    assert ps.stat_breaks(base, {**base, "CurseAreaMod": 1.146}) == ["4.5% less curse area"]
    # a curse that is gone completely is the worst case, not "unknown"
    assert ps.stat_breaks(base, {**base, "CurseMagnitudeMod": None})
    # a carry without curses is not judged by them
    assert ps.stat_breaks({"TotalEHP": 1.0}, {"TotalEHP": 2.0}) == []


def test_stronger_curses_count_only_for_a_support_build() -> None:
    one = pv.Measure(1000.0, None, 100.0)
    base, new = {"CurseMagnitudeMod": 1.0}, {"CurseMagnitudeMod": 1.1}
    assert pv.value(one, one, base, new).u == 0
    better = pv.value(one, one, base, new, support=True)
    assert better.u == pytest.approx(pv.W_CURSE * 0.0953, abs=1e-3)
    assert better.as_dict()["curse"] == pytest.approx(0.1)


def test_given_up_lists_what_the_new_item_lacks_or_has_lower() -> None:
    new = "Rarity: RARE\nX\nTime-Lost Diamond\nImplicits: 0\n" + (
        "12% increased maximum Energy Shield\n25% reduced Slowing Potency of Debuffs on You"
    )
    lines = ps.given_up(JEWEL, new)
    assert [ps.shown(ln) for ln in lines] == [
        "Notable Passive Skills in Radius also grant 1% increased Curse Magnitudes",
        "15% increased maximum Energy Shield",
        "Allies in your Presence deal 12% increased Damage",
    ]
    assert ps.group_losses(lines) == ["Allies in your Presence deal 12% increased Damage"]
    assert ps.given_up(JEWEL, JEWEL) == []


def test_without_line_removes_exactly_that_line() -> None:
    line = ps.given_up(JEWEL, "")[1]
    text = ps.without_line(JEWEL, line)
    assert text is not None and "maximum Energy Shield" not in text
    assert len(text.splitlines()) == len(JEWEL.splitlines()) - 1


def test_effect_text_says_what_a_line_does() -> None:
    base, without = pv.Measure(1000.0, None, 100.4), pv.Measure(1000.0, None, 100.0)
    text = pv.effect_text(
        base,
        without,
        {"CurseMagnitudeMod": 1.026, "Int": 158.0},
        {"CurseMagnitudeMod": 1.0, "Int": 137.0},
        "the carry's damage",
    )
    assert "+0.4% the carry's damage" in text and "+2.6% curse strength" in text
    assert "+21 Intelligence" in text
    assert pv.effect_text(base, base, {}, {}, "your damage") == "PoB measures no effect"


def test_a_recommendation_may_not_cost_the_carry_its_damage() -> None:
    assert ps.carry_break(1000.0, 891.0) == "10.9% less damage of the carry"
    assert ps.carry_break(1000.0, 996.0) == ""  # 0.4% is shown as a loss, not refused
    assert ps.carry_break(1000.0, 1200.0) == "" and ps.carry_break(None, 5.0) == ""
