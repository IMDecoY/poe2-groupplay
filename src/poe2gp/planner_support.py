"""What a gear or tree change costs a support build beyond its own survival.

A cursebot or aurabot is played for what it does for the group. EHP does not show that, so for a
plan with a linked carry the advisor rejects an option that weakens the curses, reaches less far
or takes away a group effect of the replaced item, however much EHP it adds. Pure: no DB and no
engine; the caller passes PoB's numbers and the item texts.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from . import planner_checks
from .pob_engine import variants as pv_variants
from .pob_engine.types import EngineInputError

LOSS_MIN = 0.0005  # smaller relative losses are float noise
CARRY_LOSS_MAX = 0.01  # share of the carry's damage a recommendation may cost
MAX_LINES = 12  # given-up lines listed per option

# lines whose effect no PoB total of the build itself shows (curses, Spirit and Presence have one)
_GROUP_LINE = re.compile(
    r"allies in your presence|enemies in your presence|grants skill|companion|slow magnitude"
    r"|cooldown recovery|exposure|charm slot",
    re.I,
)
_INVERSE = re.compile(r"\b(reduced|less)\b", re.I)
_RANGE = re.compile(r"-?\(-?\d+(?:\.\d+)?-(-?\d+(?:\.\d+)?)\)")
_NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)?")


def curse_losses(
    base: Mapping[str, float | None], new: Mapping[str, float | None]
) -> list[tuple[str, float]]:
    """(name, relative loss) of the build's own curse strength and area, when they shrink."""
    out: list[tuple[str, float]] = []
    for key, name in (("CurseMagnitudeMod", "curse strength"), ("CurseAreaMod", "curse area")):
        before, after = base.get(key), new.get(key)
        if not before or before <= 0:
            continue
        lost = 1.0 - (after or 0.0) / before  # no curse left at all is a full loss
        if lost >= LOSS_MIN:
            out.append((name, lost))
    return out


def stat_breaks(base: Mapping[str, float | None], new: Mapping[str, float | None]) -> list[str]:
    """Why the change is no option for a support build ([] when it is one)."""
    found = [f"{lost:.1%} less {name}" for name, lost in curse_losses(base, new)]

    def short(stats: Mapping[str, float | None]) -> float | None:
        have, need = stats.get("Spirit"), planner_checks.spirit_needed(stats)
        return None if have is None or need is None else max(0.0, need - have)

    before, after = short(base), short(new)
    # a build that is short already: ``planner_value.breaks`` only sees the first shortfall
    if before and after is not None and after > before + 1e-9:
        found.append(f"{after - before:g} more Spirit missing")
    return found


def carry_break(before: float | None, after: float | None) -> str:
    """Why the change costs the carry too much damage ("" when it does not)."""
    if not before or after is None or before <= 0:
        return ""
    lost = 1.0 - after / before
    return f"{lost:.1%} less damage of the carry" if lost > CARRY_LOSS_MAX else ""


def _shown(line: pv_variants.RolledLine) -> str:
    """The line as the game writes it: the range replaced by its rolled value."""
    value = pv_variants.displayed_value(line)
    return line.text if value is None else _RANGE.sub(f"{value:g}", line.text, count=1)


def _lines(text: str) -> list[pv_variants.RolledLine]:
    """The item's own lines. Runes and soul cores are left out: they can be socketed again."""
    try:
        return [ln for ln in pv_variants.rolled_lines(text) if ln.kind != "rune"]
    except EngineInputError:
        return []


def _key(line: str) -> str:
    return " ".join(_NUMBER.sub("#", line).lower().split())


def _number(line: str) -> float | None:
    found = _NUMBER.findall(line)
    return float(found[0]) if len(found) == 1 else None


def given_up(old_text: str, new_text: str) -> list[pv_variants.RolledLine]:
    """Lines of the worn item the new one lacks or has with a lower value."""
    left: dict[str, list[float | None]] = {}
    for line in _lines(new_text):
        shown = _shown(line)
        left.setdefault(_key(shown), []).append(_number(shown))
    out: list[pv_variants.RolledLine] = []
    for line in _lines(old_text):
        shown = _shown(line)
        have = left.get(_key(shown))
        if not have:
            out.append(line)
            continue
        after, before = have.pop(0), _number(shown)
        if before is None or after is None or "grants skill" in shown.lower():
            continue
        # "reduced"/"less" lines read both ways (less Spirit, less slow on you): only a missing
        # one is listed, never a changed number
        if after < before and not _INVERSE.search(shown):
            out.append(line)
    return out


def shown(line: pv_variants.RolledLine) -> str:
    return _shown(line)


def group_losses(lines: Sequence[pv_variants.RolledLine]) -> list[str]:
    """The given-up lines that did something for the group and that no total shows."""
    return [
        _shown(ln) for ln in lines if _GROUP_LINE.search(ln.text) and not _INVERSE.search(ln.text)
    ]


def without_line(text: str, line: pv_variants.RolledLine) -> str | None:
    """The item text without one of its explicit lines (to measure what the line does); None
    for implicit and enchant lines, whose number the header states."""
    if line.kind != "explicit":
        return None
    rows = text.splitlines()
    if not 0 <= line.index < len(rows):
        return None
    return "\n".join(rows[: line.index] + rows[line.index + 1 :])
