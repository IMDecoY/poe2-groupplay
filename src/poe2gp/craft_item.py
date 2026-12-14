"""PoE2 item-text parser + resolver for the craft planner.

Parses the two clipboard formats the game offers:

* advanced (Ctrl+Alt+C): ``Item Class:``/``Rarity:`` header block, ``--------``
  separated sections, and mod headers like
  ``{ [Desecrated |Crafted |Fractured ]Prefix|Suffix Modifier "Affix" (Tier: N) — tags }``
  (plus non-craftable ``Implicit``/``Rune``/``Enchant`` headers), each followed by
  1..n value lines (hybrid mods have two).
* plain (Ctrl+C): no mod headers; one value line per mod, with optional trailing
  `` (desecrated)`` / `` (crafted)`` / `` (fractured)`` / `` (implicit)`` /
  `` (rune)`` / `` (enchant)`` kind markers.

:func:`parse_item` turns text into a :class:`ParsedItem` (or an error string —
:class:`ParseError` never escapes to callers); :func:`resolve` matches every mod
against :class:`~poe2gp.craft_data.CraftData` and produces an :class:`ItemState`
(again: error string instead of raising). Plain copies resolve by text pattern,
so their tiers stay unknown (``ItemState.tiers_known = False``); unmatched lines
are reported in ``ItemState.unresolved``, never dropped silently.
"""

from __future__ import annotations

import functools
import logging
import re
from dataclasses import dataclass, field

from poe2gp.craft_data import Base, CraftData, Mod
from poe2gp.craft_plan import normalise_item_text as _norm_item_text
from poe2gp.craft_plan import normalise_text as _norm
from poe2gp.craft_plan import synthetic_family

logger = logging.getLogger(__name__)

MAX_ITEM_TEXT = 8192
KINDS = frozenset({"normal", "desecrated", "crafted", "fractured"})
NON_CRAFTABLE_KINDS = frozenset({"implicit", "rune", "enchant"})
_PLAIN_KIND_SUFFIXES = {
    " (desecrated)": "desecrated",
    " (crafted)": "crafted",
    " (fractured)": "fractured",
    " (implicit)": "implicit",
    " (rune)": "rune",
    " (enchant)": "enchant",
}


class ParseError(Exception):
    """Raised internally; :func:`parse_item` returns its message instead."""


@dataclass(frozen=True)
class ParsedMod:
    side: str | None  # "prefix" | "suffix" | None (plain copy / implicit)
    affix: str | None  # the quoted affix name, e.g. "Snapping"
    tier: int | None  # in-game tier from the header, if any
    kind: str  # normal|desecrated|crafted|fractured|implicit|rune|enchant
    lines: tuple[str, ...]  # value lines (hybrids have 2)
    orphan: bool = False  # advanced copy: value lines with no "{ ... }" header before them


@dataclass(frozen=True)
class ParsedItem:
    item_class: str | None
    rarity: str | None
    name: str | None  # rare: the name line; magic: the whole "<prefix> <Base> <suffix>" line
    base_name: str | None  # rare/normal: the base line; magic: None (found in resolve)
    ilvl: int | None
    mods: tuple[ParsedMod, ...] = field(default_factory=tuple)
    corrupted: bool = False
    advanced: bool = False


@dataclass(frozen=True)
class StateMod:
    mod_id: str | None
    side: str | None  # "prefix" | "suffix" | None
    family_type: str | None  # Mod.type
    groups: tuple[str, ...]
    level: int | None  # required_level
    tier: int | None  # None for plain copies (tiers unknown)
    kind: str
    text: str  # the matched Mod.text (markup stripped)
    values: tuple[str, ...]  # the value lines from the item text


@dataclass(frozen=True)
class ItemState:
    base: Base
    ilvl: int
    rarity: str
    mods: tuple[StateMod, ...] = field(default_factory=tuple)
    corrupted: bool = False
    tiers_known: bool = True
    unresolved: tuple[str, ...] = field(default_factory=tuple)


# --------------------------------------------------------------------------- parser

_HEADER_RE = re.compile(
    r"^\{\s*(?:(?P<kind>Desecrated|Crafted|Fractured)\s+)?"
    r"(?:(?P<side>Prefix|Suffix|Implicit|Rune)\s+)?"
    r"(?:Modifier|Enchantment)\s*"
    r'"(?P<affix>[^"]*)"'
    r"(?:\s*\(Tier:\s*(?P<tier>\d+)\))?"
    r"(?:\s*[—–-]\s*(?P<tags>[^}]*?))?\s*\}$"
)
_ILVL_RE = re.compile(r"^Item Level:\s*(\d+)")
_STRUCT_PREFIXES = (
    "Item Class:",
    "Rarity:",
    "Item Level:",
    "Spirit:",
    "Requires:",
    "Grants Skill:",
)
# property lines the game prints under the name ("Quality: +20% (augmented)",
# "Energy Shield: 412 (augmented)", "Sockets: S S", "Note: ~price 2 exalted", ...)
_PROP_RE = re.compile(r"^[A-Z][A-Za-z' ]+: .*")
# single-word status lines that are not mods
_STATUS_WORDS = frozenset({"Corrupted", "Mirrored", "Unidentified", "Split"})


def parse_item(text: str) -> ParsedItem | str:
    """Parse item clipboard text; error string instead of raising :class:`ParseError`."""
    try:
        return _parse(text)
    except ParseError as exc:
        logger.debug("item text is not an item: %s", exc)
        return str(exc)


def _parse(text: str) -> ParsedItem:
    raw = text.strip()
    if not raw:
        raise ParseError("empty item text")
    if len(raw) > MAX_ITEM_TEXT:
        raise ParseError(f"item text too long ({len(raw)} chars > {MAX_ITEM_TEXT})")
    lines = [ln.rstrip() for ln in raw.splitlines()]
    blocks = _split_blocks(lines)
    item_class, rarity, name_lines = _parse_first_block(blocks[0])
    if rarity is None:
        raise ParseError("no 'Rarity:' line — not an item")
    name = base_name = None
    if rarity == "Rare":
        if len(name_lines) >= 2:
            name, base_name = name_lines[0], name_lines[1]
        elif name_lines:
            name = name_lines[0]
    elif rarity == "Magic":
        name = name_lines[0] if name_lines else None
    else:
        # Unique/Normal: the last line is the base; a Unique also prints its name above
        base_name = name_lines[-1] if name_lines else None
        if len(name_lines) >= 2:
            name = name_lines[0]
    ilvl = None
    for ln in lines:
        m = _ILVL_RE.match(ln.strip())
        if m:
            ilvl = int(m.group(1))
            break
    headers = [ln.strip() for ln in lines if ln.strip().startswith("{")]
    advanced = bool(headers)  # an "Item Class:" line alone does NOT make a copy advanced
    mods = _advanced_mods(lines) if advanced else _plain_mods(blocks)
    corrupted = any(ln.strip() == "Corrupted" for ln in lines)
    return ParsedItem(
        item_class=item_class,
        rarity=rarity,
        name=name,
        base_name=base_name,
        ilvl=ilvl,
        mods=tuple(mods),
        corrupted=corrupted,
        advanced=advanced,
    )


def _is_separator(s: str) -> bool:
    return bool(s) and set(s) == {"-"}


def _split_blocks(lines: list[str]) -> list[list[str]]:
    blocks: list[list[str]] = []
    current: list[str] = []
    for ln in lines:
        if _is_separator(ln.strip()):
            blocks.append(current)
            current = []
        else:
            current.append(ln)
    blocks.append(current)
    return blocks


def _is_struct(s: str) -> bool:
    return s in _STATUS_WORDS or bool(_PROP_RE.match(s)) or s.startswith(_STRUCT_PREFIXES)


def _parse_first_block(block: list[str]) -> tuple[str | None, str | None, list[str]]:
    item_class: str | None = None
    rarity: str | None = None
    name_lines: list[str] = []
    for ln in block:
        s = ln.strip()
        if not s:
            continue
        if s.startswith("Item Class:"):
            item_class = s.split(":", 1)[1].strip()
        elif s.startswith("Rarity:"):
            rarity = s.split(":", 1)[1].strip()
        elif not _is_struct(s):
            name_lines.append(s)
    return item_class, rarity, name_lines


def _parse_header(line: str) -> tuple[str, str | None, str | None, int | None]:
    """``{ [Desecrated|Crafted|Fractured ]Prefix|Suffix Modifier "Affix" (Tier: N) — t }``
    -> (kind, side, affix, tier); unknown ``{...}`` headers fall back to keyword
    classification (implicit/rune/enchant)."""
    m = _HEADER_RE.match(line)
    affix_m = re.search(r'"([^"]*)"', line)
    tier_m = re.search(r"\(Tier:\s*(\d+)\)", line)
    affix = affix_m.group(1) if affix_m else None
    tier = int(tier_m.group(1)) if tier_m else None
    if m:
        kind_word, side_word = m.group("kind"), m.group("side")
        if kind_word:
            return kind_word.lower(), (side_word or "").lower() or None, affix, tier
        if side_word in ("Implicit", "Rune"):
            return side_word.lower(), None, affix, tier
        if side_word:
            return "normal", side_word.lower(), affix, tier
        return "enchant", None, affix, tier
    low = line.casefold()
    # drop the quoted affix and everything after the tag separator before the keyword
    # scan: a keyword inside the affix name ("Runed" -> "rune") or the tags must not
    # pick the kind
    low = re.sub(r'"[^"]*"', " ", low)
    for sep in ("—", "–", "-"):
        if sep in low:
            low = low.split(sep, 1)[0]
    for word, kind in (
        ("implicit", "implicit"),
        ("rune", "rune"),
        ("enchant", "enchant"),
        ("desecrated", "desecrated"),
        ("crafted", "crafted"),
        ("fractured", "fractured"),
    ):
        if word in low:
            return kind, None, affix, tier
    side = "prefix" if "prefix" in low else ("suffix" if "suffix" in low else None)
    return "normal", side, affix, tier


def _is_reminder(s: str) -> bool:
    """A whole-line parenthetical the game prints under a mod ("(Spirit is used to
    reserve skills)") — not a value line."""
    return len(s) > 1 and s.startswith("(") and s.endswith(")")


def _advanced_mods(lines: list[str]) -> list[ParsedMod]:
    mods: list[ParsedMod] = []
    meta: tuple[str, str | None, str | None, int | None] | None = None
    values: list[str] = []
    orphans: list[str] = []  # value lines with no "{ ... }" header before them
    past_first_block = False  # the first block holds the name lines, not mods

    def flush() -> None:
        nonlocal meta, values, orphans
        if meta is not None:
            mods.append(ParsedMod(meta[1], meta[2], meta[3], meta[0], tuple(values)))
        elif orphans:
            mods.append(ParsedMod(None, None, None, "normal", tuple(orphans), orphan=True))
        meta, values, orphans = None, [], []

    for ln in lines:
        s = ln.strip()
        if not s or _is_reminder(s):
            continue
        if _is_separator(s):
            flush()
            past_first_block = True
        elif s.startswith("{"):
            flush()
            meta = _parse_header(s)
        elif _is_struct(s):
            continue
        elif meta is not None:
            values.append(s)
        elif past_first_block:
            orphans.append(s)
    flush()
    return mods


_DIGIT_RE = re.compile(r"\d")


def _plain_mods(blocks: list[list[str]]) -> list[ParsedMod]:
    """Plain Ctrl+C copy: one mod per value line; the trailing kind marker
    (" (desecrated)", " (implicit)", " (rune)", " (enchant)" etc.) is stripped into
    ``ParsedMod.kind``. ``blocks[0]`` (the header/name block) is sliced off here —
    the only place this slice happens. Property blocks (every line structural) and,
    after the mod block(s), a trailing flavour block (no line with a number) are
    skipped."""
    mods: list[ParsedMod] = []
    valued = [
        [ln.strip() for ln in block if ln.strip() and not _is_struct(ln.strip())]
        for block in blocks[1:]
    ]
    last = max((i for i, vals in enumerate(valued) if vals), default=-1)
    for i, values in enumerate(valued):
        if not values:
            continue  # a property block: every line is structural
        if (
            i == last
            and any(m.kind not in NON_CRAFTABLE_KINDS for m in mods)
            and not any(_DIGIT_RE.search(v) for v in values)
        ):
            # trailing flavour text ("The gods are not the only prisoners."): only the
            # LAST valued block, and only after real (craftable) mods were seen, so a
            # number-less mod block after an implicit is never dropped
            continue
        for s in values:
            kind = "normal"
            for suffix, suffix_kind in _PLAIN_KIND_SUFFIXES.items():
                if s.endswith(suffix):
                    kind, s = suffix_kind, s[: -len(suffix)]
                    break
            mods.append(ParsedMod(None, None, None, kind, (s,)))
    return mods


# --------------------------------------------------------------------------- resolver

_RANGE_RE = re.compile(r"\((\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\)")
# a rolled number, optionally carrying its in-game "(min-max)" range inline:
# captures (value, inline_lo, inline_hi) per range of the mod text
_NUM_PAT = r"(\d+(?:\.\d+)?)(?:\((\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\))?"


@functools.lru_cache(maxsize=4096)
def _text_parts(mod_text: str) -> tuple[re.Pattern[str], tuple[tuple[float, float], ...]]:
    """Mod text with every ``(a-b)`` range replaced by a number pattern; returns the
    anchored pattern plus the range bounds to validate the rolled value against."""
    parts: list[str] = []
    bounds: list[tuple[float, float]] = []
    pos = 0
    for m in _RANGE_RE.finditer(mod_text):
        parts.append(re.escape(mod_text[pos : m.start()]))
        parts.append(_NUM_PAT)
        bounds.append((float(m.group(1)), float(m.group(2))))
        pos = m.end()
    parts.append(re.escape(mod_text[pos:]))
    return re.compile("".join(parts)), tuple(bounds)


def _matches(mod: Mod, lines: tuple[str, ...]) -> bool:
    """True when ``lines`` (hybrid: one per text line) match the mod's text pattern.
    A bare number must fall inside the mod's range; an inline ``(lo-hi)`` range is
    trusted (the rolled value must still lie inside it)."""
    mod_lines = mod.text.split("\n")
    if len(mod_lines) != len(lines):
        return False
    for mod_line, line in zip(mod_lines, lines, strict=True):
        rx, bounds = _text_parts(mod_line)
        m = rx.fullmatch(line.strip())
        if m is None:
            return False
        groups = m.groups()
        for i, (lo, hi) in enumerate(bounds):
            value = float(groups[3 * i])
            inline_lo, inline_hi = groups[3 * i + 1], groups[3 * i + 2]
            if inline_lo is not None:
                lo, hi = float(inline_lo), float(inline_hi)
            if not lo <= value <= hi:
                return False
    return True


def _sorted_mods(mods) -> list[Mod]:
    return sorted(mods, key=lambda m: (-m.level, m.id))


def _find_base(parsed: ParsedItem, data: CraftData) -> Base | None:
    if parsed.base_name:
        base = data.base_by_name(parsed.base_name)
        if base is not None:
            return base
    line = parsed.name or ""
    if line:  # magic names: the longest known base name contained in the line
        best: str | None = None
        for name in data.base_index:
            if name in line and (best is None or len(name) > len(best)):
                best = name
        if best is not None:
            return data.base_by_name(best)
    return None


def _tier_ranks(data: CraftData, base: Base, ilvl: int) -> dict[str, int]:
    return {t.mod.id: t.tier for f in data.pool(base, ilvl, source="desecration") for t in f.tiers}


def _state_mod(mod: Mod, pm: ParsedMod) -> StateMod:
    return StateMod(
        mod_id=mod.id,
        side=mod.side,
        family_type=mod.type,
        groups=mod.groups,
        level=mod.level,
        tier=pm.tier,
        kind=pm.kind,
        text=mod.text,
        values=tuple(pm.lines),
    )


def resolve(parsed: ParsedItem, data: CraftData) -> ItemState | str:
    """Match a parsed item against the craft data; error string instead of raising."""
    if parsed.ilvl is None:
        return "item text has no 'Item Level:' line"
    base = _find_base(parsed, data)
    if base is None:
        return f"unknown base {parsed.base_name or parsed.name!r}"
    ranks = _tier_ranks(data, base, parsed.ilvl)
    mods: list[StateMod] = []
    unresolved: list[str] = []
    if parsed.advanced:
        for pm in parsed.mods:
            if pm.kind in NON_CRAFTABLE_KINDS:
                continue  # implicit/rune/enchant are not craftable
            sm = None if pm.orphan else _resolve_advanced(pm, data, base, ranks)
            if sm is None:
                sm = _synthetic(pm, data, base)  # alloy/essence effects without a RePoE mod
            if sm is None:
                unresolved.append("\n".join(pm.lines) or pm.affix or "?")
            else:
                mods.append(sm)
    else:
        mods, unresolved = _resolve_plain(parsed.mods, data, base)
    return ItemState(
        base=base,
        ilvl=parsed.ilvl,
        rarity=parsed.rarity or "Normal",
        mods=tuple(mods),
        corrupted=parsed.corrupted,
        tiers_known=parsed.advanced,
        unresolved=tuple(unresolved),
    )


def _synthetic(pm: ParsedMod, data: CraftData, base: Base) -> StateMod | None:
    """Alloy/essence effects that have no RePoE mod behind them (synthetic families):
    match the value lines against ``data.essences_for(base.item_class)`` effect texts,
    normalised the way :mod:`poe2gp.craft_plan` compares them (drop the rolled value
    printed before a range, keep letters and digits only)."""
    for e in data.essences_for(base.item_class):
        effect_lines = e.text.split("\n")
        if len(effect_lines) != len(pm.lines):
            continue
        if all(
            _norm_item_text(line) == _norm(effect_line)
            for line, effect_line in zip(pm.lines, effect_lines, strict=True)
        ):
            fid = synthetic_family(e)
            return StateMod(
                mod_id=None,
                side=e.side,
                family_type=fid,
                groups=(fid,),
                level=None,
                tier=None,
                kind=pm.kind,
                text=e.text,
                values=tuple(pm.lines),
            )
    return None


def _resolve_advanced(
    pm: ParsedMod, data: CraftData, base: Base, ranks: dict[str, int]
) -> StateMod | None:
    sides = (pm.side,) if pm.side else ("prefix", "suffix")
    candidates: list[Mod] = []
    if pm.kind == "crafted":
        candidates = [
            m
            for m in _sorted_mods(data.mods.values())
            if m.essence
            and (pm.side is None or m.side == pm.side)
            and (pm.affix is None or m.name.strip().casefold() == pm.affix.casefold())
        ]
    for side in sides:
        if pm.affix:
            candidates.extend(data.find_affix(pm.affix, side, base))
    if not candidates:
        candidates = [m for m in _sorted_mods(data.mods.values()) if data.spawns_on(m, base)]
    best: Mod | None = None
    best_score = 0
    for m in candidates:
        matched = _matches(m, pm.lines)
        tier_hit = pm.tier is not None and ranks.get(m.id) == pm.tier
        if pm.lines:
            if not matched:
                continue  # the value lines must match; the tier only breaks ties
            score = 3 if tier_hit else 1
        else:
            if not tier_hit:
                continue  # header-only: no values to check, the tier is the only evidence
            score = 2
        if score > best_score:
            best, best_score = m, score
        if score == 3:
            break
    if best is None and len(candidates) == 1 and pm.tier is None and not pm.lines:
        return _state_mod(candidates[0], pm)  # header-only, single candidate: trust the affix
    return _state_mod(best, pm) if best is not None else None


def _resolve_plain(
    pms: tuple[ParsedMod, ...], data: CraftData, base: Base
) -> tuple[list[StateMod], list[str]]:
    """Plain Ctrl+C copy: match each value line against every mod that spawns on the
    base (tiers unknown). Two consecutive single lines may form one hybrid mod."""
    cands = _sorted_mods(m for m in data.mods.values() if data.spawns_on(m, base))
    essence = _sorted_mods(m for m in data.mods.values() if m.essence)
    mods: list[StateMod] = []
    unresolved: list[str] = []
    i = 0
    while i < len(pms):
        pm = pms[i]
        if pm.kind in NON_CRAFTABLE_KINDS:
            i += 1  # " (implicit)" / " (rune)" / " (enchant)" markers are not craftable
            continue
        line = pm.lines[0] if pm.lines else ""
        nxt = pms[i + 1] if i + 1 < len(pms) else None
        if nxt is not None and nxt.lines and line:
            pair = (line, nxt.lines[0])
            for m in cands:
                if "\n" in m.text and _matches(m, pair):
                    kind = pm.kind if pm.kind != "normal" else nxt.kind
                    mods.append(_state_mod(m, ParsedMod(m.side, m.name, None, kind, pair)))
                    i += 2
                    break
            else:
                sm = _match_single(pm, line, cands, essence)
                if sm is None:
                    sm = _synthetic(pm, data, base)
                if sm is None:
                    unresolved.append(line)
                else:
                    mods.append(sm)
                i += 1
            continue
        sm = _match_single(pm, line, cands, essence)
        if sm is None:
            sm = _synthetic(pm, data, base)
        if sm is None:
            unresolved.append(line)
        else:
            mods.append(sm)
        i += 1
    return mods, unresolved


def _match_single(
    pm: ParsedMod, line: str, cands: list[Mod], essence: list[Mod]
) -> StateMod | None:
    order = essence + cands if pm.kind == "crafted" else cands + essence
    for m in order:
        if _matches(m, (line,)):
            return _state_mod(m, pm)
    return None
