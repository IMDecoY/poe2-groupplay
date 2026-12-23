"""Item-card data for pasted item text: game text (Ctrl+C / Ctrl+Alt+C) and PoB item text.

Pure functions. The result is the dict ``_item_card.html`` renders (plus ``runes`` and
``flavour``). Nothing is guessed from the engine: this only reads what was pasted, so the card
shows the item the way the player pasted it (rolled values resolved for PoB text).
"""

from __future__ import annotations

import re
from typing import Any

MAX_LINES = 120
MAX_LINE_CHARS = 300
MAX_TEXT_CHARS = 20_000
_SEP = re.compile(r"^-{4,}\s*$")
_TAGS = re.compile(r"\{[^}]*\}")
_RANGE_TAG = re.compile(r"\{range:\s*(-?\d+(?:\.\d+)?)\}")
_SPAN = re.compile(r"\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)")
_RARITY = re.compile(r"^Rarity:\s*(\w+)\s*$", re.IGNORECASE)
_IMPLICITS = re.compile(r"^Implicits:\s*(\d+)\s*$", re.IGNORECASE)
_PROP = re.compile(r"^([A-Za-z][A-Za-z' ]{1,30}):\s*(.*)$")
# no nested quantifiers: a linear scan even for a hostile line of braces and spaces
_ADV_HEADER = re.compile(r"^\{([^{}]*)\}\s*$")
_RARITIES = ("unique", "rare", "magic", "normal")
# lines of PoB item text that are bookkeeping, not item content
_POB_META = (
    "unique id",
    "item level",
    "quality",
    "sockets",
    "rune",
    "levelreq",
    "prefix",
    "suffix",
    "selected variant",
    "has alt variant",
    "catalyst",
    "catalystquality",
    "radius",
    "limited to",
    "variant",
    "crafted",
    "corrupted",
    "mirrored",
    "split",
    "unidentified",
    "talisman tier",
    "league",
    "source",
    "implicits",
    "requires",
    "armour",
    "evasion",
    "evasion rating",
    "energy shield",
    "ward",
    "block chance",
    "spirit",
)
_PROP_NOTES = (
    "armour",
    "evasion",
    "evasion rating",
    "energy shield",
    "ward",
    "runic ward",
    "block chance",
    "spirit",
)
# bookkeeping suffixes of a plain Ctrl+C copy
_SUFFIX_KIND = {
    " (rune)": "runes",
    " (implicit)": "implicits",
    " (enchant)": "runes",
}
_KEEP_SUFFIXES = (" (crafted)", " (desecrated)", " (fractured)")
_STATUS = ("corrupted", "mirrored", "unidentified", "split")


def _num(x: float) -> str:
    if abs(x - round(x)) < 1e-9:
        return str(int(round(x)))
    return f"{x:.2f}".rstrip("0").rstrip(".")


def resolve_ranges(line: str) -> str:
    """``{range:0.3}(10-20)% increased X`` -> ``13% increased X`` (PoB rolls; default 0.5)."""
    m = _RANGE_TAG.search(line)
    roll = float(m.group(1)) if m else None
    text = _TAGS.sub("", line).strip()
    if roll is None:
        return text

    def pick(span: re.Match[str]) -> str:
        lo, hi = float(span.group(1)), float(span.group(2))
        value = lo + (hi - lo) * roll
        whole = lo == int(lo) and hi == int(hi)
        if whole:
            value = float(int(value + 0.5)) if value >= 0 else -float(int(-value + 0.5))
        return _num(value)

    return _SPAN.sub(pick, text)


def _blank(rarity: str | None, name: str | None, base: str | None) -> dict[str, Any]:
    r = (rarity or "normal").lower()
    return {
        "name": name or base or "Item",
        "base_type": base if base and base != name else None,
        "rarity": r if r in _RARITIES else "normal",
        "requirements": None,
        "implicits": [],
        "runes": [],
        "explicits": [],
        "notes": [],
        "flavour": [],
        "origin": "paste",
        "url": None,
    }


def _header_names(rarity: str, names: list[str]) -> tuple[str | None, str | None]:
    """(name, base) from the lines under ``Rarity:``."""
    if not names:
        return None, None
    if rarity in ("unique", "rare"):
        if len(names) >= 2:
            return names[0], names[1]
        return names[0], None
    return names[-1], None  # magic: the whole line; normal: the base


# --------------------------------------------------------------------------- PoB text


def is_pob_text(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines()]
    if any(_IMPLICITS.match(ln) for ln in lines):
        return True
    return not any(ln.lower().startswith("item class:") for ln in lines) and any(
        ln.startswith(("LevelReq:", "Unique ID:", "Selected Variant:")) for ln in lines
    )


def _pob_meta(line: str) -> str | None:
    m = _PROP.match(line)
    if m and m.group(1).strip().lower() in _POB_META:
        return m.group(1).strip().lower()
    return None


def parse_pob(text: str) -> dict[str, Any] | None:
    lines = [ln.strip() for ln in text.splitlines()[:MAX_LINES] if ln.strip()]
    lines = [ln for ln in lines if not ln.startswith("<")]  # <ModRange .../> and any other xml
    rarity = None
    idx = 0
    for i, ln in enumerate(lines):
        m = _RARITY.match(ln)
        if m:
            rarity = m.group(1).lower()
            idx = i + 1
            break
    if rarity is None:
        return None
    names: list[str] = []
    while idx < len(lines) and len(names) < 2:
        if _pob_meta(lines[idx]) or _IMPLICITS.match(lines[idx]):
            break
        if lines[idx].startswith("{") or _PROP.match(lines[idx]):
            break
        names.append(lines[idx])
        idx += 1
    name, base = _header_names(rarity, names)
    card = _blank(rarity, name, base)
    n_impl = 0
    body: list[str] = []
    for ln in lines[idx:]:
        low = ln.lower()
        m = _IMPLICITS.match(ln)
        if m:
            n_impl = int(m.group(1))
            body = []
            continue
        meta = _pob_meta(ln)
        if meta is not None and not ln.startswith("{"):
            _pob_property(card, meta, ln)
            continue
        if low.startswith("grants skill:"):
            card["notes"].append(ln)
            if n_impl:
                n_impl -= 1
            continue
        body.append(ln)
    # ``Implicits: n`` counts the first n mod lines (runes and enchants included)
    for pos, raw in enumerate(body):
        text_line = resolve_ranges(raw)
        if not text_line:
            continue
        tags = " ".join(_TAGS.findall(raw)).lower()
        if "{rune}" in tags or "{enchant}" in tags:
            card["runes"].append(text_line)
        elif pos < n_impl:
            card["implicits"].append(text_line)
        else:
            card["explicits"].append(text_line)
    return card


def _pob_property(card: dict[str, Any], key: str, line: str) -> None:
    value = line.split(":", 1)[1].strip()
    if key == "levelreq" and value:
        card["requirements"] = f"Level {value}"
    elif key == "item level" and value and not card["requirements"]:
        card["requirements"] = f"item level {value}"
    elif key in ("corrupted", "mirrored", "unidentified", "split"):
        card["notes"].append(key.capitalize())
    elif key in _PROP_NOTES and value:
        card["notes"].append(f"{key.capitalize()}: {value}")


# --------------------------------------------------------------------------- game text


def _blocks(lines: list[str]) -> list[list[str]]:
    blocks: list[list[str]] = [[]]
    for ln in lines:
        if _SEP.match(ln.strip()):
            blocks.append([])
        elif ln.strip():
            blocks[-1].append(ln.strip())
    return [b for b in blocks if b]


def _is_property_block(block: list[str]) -> bool:
    return all(_PROP.match(ln) and not ln.startswith("{") for ln in block)


def _looks_like_flavour(block: list[str]) -> bool:
    joined = " ".join(block)
    return not any(ch.isdigit() for ch in joined) and (len(joined) > 40 or joined.endswith("."))


def parse_game(text: str) -> dict[str, Any] | None:
    lines = text.splitlines()[:MAX_LINES]
    blocks = _blocks(lines)
    if not blocks:
        return None
    head = blocks[0]
    rarity = None
    names: list[str] = []
    for ln in head:
        m = _RARITY.match(ln)
        if m:
            rarity = m.group(1).lower()
        elif ln.lower().startswith("item class:"):
            continue
        else:
            names.append(ln)
    if rarity is None:
        return None
    name, base = _header_names(rarity, names)
    card = _blank(rarity, name, base)
    rest = blocks[1:]
    advanced = any(ln.startswith("{") for b in rest for ln in b)
    mod_blocks: list[list[str]] = []
    for pos, block in enumerate(rest):
        first = block[0]
        low = first.lower()
        if low in _STATUS:
            card["notes"].extend(ln for ln in block if ln.lower() in _STATUS)
            continue
        if any(ln.lower().startswith("grants skill:") for ln in block) and all(
            ln.lower().startswith("grants skill:") for ln in block
        ):
            card["notes"].extend(block)
            continue
        if any(ln.startswith("{") for ln in block):
            _advanced_block(card, block)
            continue
        if _is_property_block(block):
            _game_properties(card, block)
            continue
        is_last = all(all(ln.lower() in _STATUS for ln in later) for later in rest[pos + 1 :])
        if is_last and rarity == "unique" and _looks_like_flavour(block):
            card["flavour"] = block
            continue
        if advanced:  # a headerless block in an advanced copy is flavour, not a modifier
            card["flavour"] = block if not card["flavour"] else card["flavour"]
            continue
        mod_blocks.append(block)
    _plain_mods(card, mod_blocks)
    return card


def _suffix_of(line: str) -> str | None:
    low = line.lower()
    for suffix in (*_SUFFIX_KIND, *_KEEP_SUFFIXES):
        if low.endswith(suffix):
            return suffix
    return None


def _plain_mods(card: dict[str, Any], mod_blocks: list[list[str]]) -> None:
    """Classify the modifier lines of a plain copy: by suffix when there are any, else by block."""
    lines = [(n, ln) for n, block in enumerate(mod_blocks) for ln in block]
    lines = [(n, ln) for n, ln in lines if not ln.lower().startswith("note:")]
    if any(_suffix_of(ln) for _, ln in lines):
        for _, ln in lines:
            suffix = _suffix_of(ln)
            kind = _SUFFIX_KIND.get(suffix or "")
            if kind:
                card[kind].append(ln[: -len(suffix or "")].rstrip())
            else:  # crafted / desecrated / fractured stay readable in place
                card["explicits"].append(ln)
        return
    for n, ln in lines:
        target = card["implicits"] if (n == 0 and len(mod_blocks) > 1) else card["explicits"]
        target.append(ln)


def _game_properties(card: dict[str, Any], block: list[str]) -> None:
    for ln in block:
        m = _PROP.match(ln)
        if m is None:
            continue
        key, value = m.group(1).strip().lower(), m.group(2).strip()
        if key == "requires":
            card["requirements"] = value
        elif key == "item level" and not card["requirements"]:
            card["requirements"] = f"item level {value}"
        elif key in _PROP_NOTES or key == "quality":
            card["notes"].append(f"{m.group(1).strip()}: {value}")


def _advanced_block(card: dict[str, Any], block: list[str]) -> None:
    kind = "explicit"
    for ln in block:
        header = _ADV_HEADER.match(ln)
        if header:
            low = header.group(1).strip().lower()
            if "implicit" in low:
                kind = "implicit"
            elif "rune" in low or "enchant" in low:
                kind = "rune"
            else:
                kind = "explicit"
            continue
        target = {"implicit": "implicits", "rune": "runes", "explicit": "explicits"}[kind]
        card[target].append(ln)


# --------------------------------------------------------------------------- entry point


def _clip(line: str) -> str:
    return line if len(line) <= MAX_LINE_CHARS else line[:MAX_LINE_CHARS].rstrip() + "\u2026"


def item_card(text: str) -> dict[str, Any] | None:
    """Card data for pasted item text of either flavour, or None when it is not an item."""
    if not text or not text.strip():
        return None
    text = "\n".join(_clip(ln) for ln in text[:MAX_TEXT_CHARS].splitlines()[:MAX_LINES])
    try:
        card = parse_pob(text) if is_pob_text(text) else parse_game(text)
    except Exception:  # a card is decoration; never break the page for odd input
        return None
    return card
