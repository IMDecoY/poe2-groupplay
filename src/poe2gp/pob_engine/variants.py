"""Pure-Python edits of one PoB item text: roll values, quality, catalyst, rune sockets.

Every function keeps all other lines byte-identical (including line endings) and raises
``EngineInputError`` for an item it cannot edit (for instance game text, which has no
``Implicits:`` line). Values are never recomputed here: we change ``{range:r}`` and the
``Quality:`` / ``Catalyst:`` / ``Rune:`` lines and let PoB evaluate the result.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from .types import EngineInputError

# Item.lua catalystList (PoB-PoE2 4ca8cb2)
CATALYSTS: tuple[str, ...] = (
    "Flesh",
    "Neural",
    "Carapace",
    "Uul-Netol's",
    "Xoph's",
    "Tul's",
    "Esh's",
    "Chayula's",
    "Reaver",
    "Sibilant",
    "Skittering",
    "Adaptive",
    "Necrotic",
)

MAX_QUALITY = 50
_IMPLICITS_RE = re.compile(r"^Implicits:\s*(\d+)\s*$")
_TAG_GROUP_RE = re.compile(r"\{([^{}]*)\}")
_LEADING_TAGS_RE = re.compile(r"^(?:\{[^{}]*\})+")
_RANGE_RE = re.compile(r"([+-]?)\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)")
_RANGE_TAG_RE = re.compile(r"\{range:[^{}]*\}")
_RUNE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 '\-]{0,79}$")
# lines after the modifiers that are item state, not modifiers
_STATE_LINES = frozenset(
    {"Corrupted", "Twice Corrupted", "Mirrored", "Sanctified", "Fractured Item", "Unmodifiable"}
)
_HEADER_STOP = ("Sockets:", "LevelReq:", "Implicits:")


@dataclass(frozen=True)
class RolledLine:
    """One modifier line of an item.

    ``index`` is the line's index in ``text.splitlines()``; ``text`` the line without its leading
    ``{...}`` tags; ``kind`` implicit / explicit / rune / enchant; ``flags`` the plain tags
    (crafted, fractured, desecrated, custom, prefix, suffix, ...); ``ranges`` the ``(min-max)``
    pairs in the text; ``r`` the ``{range:r}`` roll (None when the line has none);
    ``tags`` the ``{tags:...}`` list.
    """

    index: int
    text: str
    kind: str
    flags: tuple[str, ...]
    ranges: tuple[tuple[float, float], ...]
    r: float | None
    tags: tuple[str, ...]


def _lines(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def _bare(line: str) -> str:
    return line.rstrip("\r\n")


def _implicit_info(lines: list[str]) -> tuple[int, int]:
    """(index of the ``Implicits:`` line, its count); EngineInputError without one."""
    for i, line in enumerate(lines):
        m = _IMPLICITS_RE.match(_bare(line))
        if m:
            return i, int(m.group(1))
    raise EngineInputError("item text has no 'Implicits:' line (game text cannot be edited)")


def _split(line: str) -> tuple[str, str]:
    """(leading ``{...}`` tag groups, the rest)."""
    m = _LEADING_TAGS_RE.match(line)
    return (m.group(0), line[m.end() :]) if m else ("", line)


def rolled_lines(text: str) -> list[RolledLine]:
    """The item's modifier lines (after ``Implicits:``), implicit/rune/enchant/explicit tagged."""
    lines = _lines(text)
    start, implicit_count = _implicit_info(lines)
    out: list[RolledLine] = []
    seen = 0
    for i in range(start + 1, len(lines)):
        bare = _bare(lines[i]).strip()
        if not bare or bare in _STATE_LINES:
            continue
        prefix, rest = _split(bare)
        groups = _TAG_GROUP_RE.findall(prefix)
        flags: list[str] = []
        tags: list[str] = []
        r: float | None = None
        kind = "implicit" if seen < implicit_count else "explicit"
        for group in groups:
            if group.startswith("tags:"):
                tags = [t for t in group[5:].split(",") if t]
            elif group.startswith("range:"):
                # PoB reads the whole tag with tonumber(): "0.5,0.3" (several values) fails and
                # the line falls back to its default roll, so there is no roll to report
                try:
                    r = float(group[6:])
                except ValueError:
                    r = None
            else:
                flags.append(group)
        if "rune" in flags:
            kind = "rune"
        elif "enchant" in flags:
            kind = "enchant"
        ranges = tuple((float(m.group(2)), float(m.group(3))) for m in _RANGE_RE.finditer(rest))
        out.append(RolledLine(i, rest, kind, tuple(flags), ranges, r, tuple(tags)))
        seen += 1
    return out


def _format_r(r: float) -> str:
    text = f"{round(r, 6):.6f}".rstrip("0").rstrip(".")
    return text or "0"


def with_range(text: str, line_index: int, r: float) -> str:
    """Set the roll of one modifier line to ``r`` (0 = minimum, 1 = maximum)."""
    if isinstance(r, bool) or not isinstance(r, (int, float)) or not math.isfinite(r):
        raise EngineInputError("roll must be a number between 0 and 1")
    if not 0 <= r <= 1:
        raise EngineInputError("roll must be between 0 and 1")
    target = next((ln for ln in rolled_lines(text) if ln.index == line_index), None)
    if target is None:
        raise EngineInputError(f"line {line_index} is not a modifier line")
    if not target.ranges:
        raise EngineInputError(f"line {line_index} has no (min-max) range to roll")
    lines = _lines(text)
    raw = lines[line_index]
    body = _bare(raw)
    ending = raw[len(body) :]
    lead = body[: len(body) - len(body.lstrip())]
    prefix, rest = _split(body.strip())
    tag = "{range:" + _format_r(float(r)) + "}"
    if _RANGE_TAG_RE.search(prefix):
        prefix = _RANGE_TAG_RE.sub(tag, prefix, count=1)
    else:
        prefix += tag
    lines[line_index] = lead + prefix + rest + ending
    return "".join(lines)


def _round_like_pob(value: float, decimals: int) -> float | int:
    factor = 10**decimals
    rounded = math.floor(abs(value) * factor + 0.5) / factor
    rounded = math.copysign(rounded, value)
    return int(rounded) if decimals == 0 else rounded


def displayed_value(line: RolledLine, r: float | None = None) -> float | int | None:
    """The value a single-range line shows at roll ``r`` (default: its own roll, else 0.5).

    None for lines without a range or with several. This is the plain ``min + r * (max - min)``
    PoB shows before quality / catalyst scaling; it is for display only, never for scoring: PoB
    rounds by the stat's scalability precision, and the sign flip PoB applies for "reduced" /
    "less" style wording is not applied here (the sign is only kept for a leading "-(a-b)").
    """
    if len(line.ranges) != 1:
        return None
    roll = line.r if r is None else r
    if roll is None:
        roll = 0.5
    lo, hi = line.ranges[0]
    decimals = max(len(str(v).split(".")[1].rstrip("0")) if "." in str(v) else 0 for v in (lo, hi))
    value = lo + roll * (hi - lo)
    m = _RANGE_RE.search(line.text)
    if m and m.group(1) == "-":
        value = -value
    return _round_like_pob(value, min(decimals, 2))


# --- header lines ---------------------------------------------------------------------------


def _find_header(lines: list[str], key: str) -> int | None:
    """Index of the ``key:`` line in the header (before the modifier lines)."""
    for i, line in enumerate(lines):
        bare = _bare(line)
        if _IMPLICITS_RE.match(bare):
            return None
        if bare.startswith(key + ":"):
            return i
    return None


def _insert_position(lines: list[str]) -> int:
    """Where a new header line goes: before Sockets / LevelReq / Implicits, whichever is first."""
    for i, line in enumerate(lines):
        bare = _bare(line)
        if bare.startswith(_HEADER_STOP):
            return i
    raise EngineInputError("item text has no 'Implicits:' line (game text cannot be edited)")


def _eol(lines: list[str]) -> str:
    for line in lines:
        if line.endswith("\r\n"):
            return "\r\n"
    return "\n"


def _set_header(lines: list[str], key: str, value: str | None, after: str | None = None) -> None:
    eol = _eol(lines)
    idx = _find_header(lines, key)
    if value is None:
        if idx is not None:
            del lines[idx]
        return
    new = f"{key}: {value}"
    if idx is not None:
        ending = lines[idx][len(_bare(lines[idx])) :]
        lines[idx] = new + ending
        return
    pos = _insert_position(lines)
    if after is not None:
        anchor = _find_header(lines, after)
        if anchor is not None:
            pos = anchor + 1
    lines.insert(pos, new + eol)
    if pos > 0 and not lines[pos - 1].endswith(("\n", "\r")):
        lines[pos - 1] += eol  # the item's last line had no newline: keep lines apart


def with_quality(text: str, q: int) -> str:
    """Set the ``Quality:`` line."""
    if isinstance(q, bool) or not isinstance(q, int) or not 0 <= q <= MAX_QUALITY:
        raise EngineInputError(f"quality must be an integer from 0 to {MAX_QUALITY}")
    lines = _lines(text)
    _implicit_info(lines)
    _set_header(lines, "Quality", str(q), after="Item Level")
    return "".join(lines)


def with_catalyst(text: str, name: str | None, q: int = 20) -> str:
    """Set ``Catalyst:`` / ``CatalystQuality:`` (``name`` None removes the catalyst)."""
    lines = _lines(text)
    _implicit_info(lines)
    if name is None:
        _set_header(lines, "Catalyst", None)
        _set_header(lines, "CatalystQuality", None)
        return "".join(lines)
    if name not in CATALYSTS:
        raise EngineInputError(f"unknown catalyst {name!r}")
    if isinstance(q, bool) or not isinstance(q, int) or not 0 <= q <= MAX_QUALITY:
        raise EngineInputError(f"catalyst quality must be an integer from 0 to {MAX_QUALITY}")
    _set_header(lines, "Catalyst", name, after="Quality")
    _set_header(lines, "CatalystQuality", str(q), after="Catalyst")
    return "".join(lines)


def with_rune(text: str, socket_index: int, name: str, *, known: Collection[str]) -> str:
    """Put the rune / soul core / idol ``name`` ("None" empties it) into one socket.

    PoB rebuilds the rune modifier lines from the ``Rune:`` names, so the stale ones are dropped.
    It only does so when EVERY name on the item is a rune it knows (Item.lua), otherwise the
    item would silently lose its rune lines. ``known`` (``PobEngine.rune_names()``) is mandatory:
    every resulting name is checked against it; EngineInputError for an unknown one.
    """
    if isinstance(socket_index, bool) or not isinstance(socket_index, int) or socket_index < 0:
        raise EngineInputError("socket index must be a non-negative integer")
    if not isinstance(name, str) or not _RUNE_NAME_RE.match(name):
        raise EngineInputError("invalid rune name")
    lines = _lines(text)
    start, implicit_count = _implicit_info(lines)
    sockets_at = next((i for i, ln in enumerate(lines) if _bare(ln).startswith("Sockets:")), None)
    if sockets_at is None or sockets_at > start:
        raise EngineInputError("item has no explicit 'Sockets:' line")
    count = _bare(lines[sockets_at]).split(":", 1)[1].count("S")
    if not 0 <= socket_index < count:
        raise EngineInputError(f"item has {count} socket(s), no socket {socket_index}")
    names = [
        _bare(ln).split(":", 1)[1].strip() for ln in lines[:start] if _bare(ln).startswith("Rune:")
    ]
    rune_idx = [i for i in range(start + 1, len(lines)) if _is_rune_line(lines[i])]
    if rune_idx and not names:
        raise EngineInputError("item has rune modifier lines but no 'Rune:' names to edit")
    names = (names + ["None"] * count)[:count]
    names[socket_index] = name
    unknown = sorted({n for n in names if n != "None" and n not in known})
    if unknown:
        raise EngineInputError(f"PoB does not know the rune(s) {', '.join(unknown)}")
    eol = _eol(lines)
    drop = {i for i in range(start) if _bare(lines[i]).startswith("Rune:")} | set(rune_idx)
    out: list[str] = []
    for i, line in enumerate(lines):
        if i in drop:
            continue
        if i == start:
            out.append(f"Implicits: {max(implicit_count - len(rune_idx), 0)}" + _tail(line))
            continue
        out.append(line)
        if i == sockets_at:
            if not line.endswith(("\n", "\r")):
                out[-1] += eol
            out.extend(f"Rune: {n}{eol}" for n in names)
    return "".join(out)


def _tail(line: str) -> str:
    return line[len(_bare(line)) :]


def _is_rune_line(line: str) -> bool:
    prefix, _ = _split(_bare(line).strip())
    return "{rune}" in prefix


# --- rune catalogue -------------------------------------------------------------------------


def rune_family(name: str) -> tuple[str, int]:
    """(family name, tier): "Greater Iron Rune" -> ("Iron Rune", 2). Untiered names are tier 1."""
    for tier, prefix in ((0, "Lesser "), (2, "Greater "), (3, "Perfect ")):
        if name.startswith(prefix):
            return name[len(prefix) :], tier
    return name, 1


def best_by_family(catalog: Sequence[dict], level: int) -> list[dict]:
    """The highest tier of every rune family the character level allows (``level_req`` <= level).

    ``catalog`` is the ``rune_catalog`` result. Order: by name. Soul cores and idols have no
    tiers; each is its own family.
    """
    best: dict[str, tuple[tuple[int, int], dict]] = {}
    for row in catalog:
        if int(row.get("level_req", 0)) > level:
            continue
        family, tier = rune_family(str(row["name"]))
        key = (tier, int(row.get("level_req", 0)))
        if family not in best or key > best[family][0]:
            best[family] = (key, row)
    return sorted((row for _, row in best.values()), key=lambda r: str(r["name"]))
