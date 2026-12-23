"""Pure-Python edits of a PoB build XML: item swaps, custom modifiers, slot/socket reading.

No Lua in here (and no lupa import), so it can be tested without a PoB install and run in the
web process. User text only enters the XML as element text through ElementTree (which escapes
it); nothing is ever concatenated into XML or Lua source.

PoB's own XML reader (runtime/lua/xml.lua) is a small pattern matcher, not a real parser. The
ElementTree output is compatible with it, apart from attribute values with control characters,
which are written back raw (see ``_serialize``).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence

from .types import (
    MAX_CUSTOM_MOD_CHARS,
    MAX_CUSTOM_MODS,
    MAX_ITEM_TEXT,
    MAX_SWAPS,
    EngineInputError,
    EquippedItem,
    Swap,
)

MAX_XML_CHARS = 4_000_000  # decoded build XML

_JEWEL_RE = re.compile(r"^Jewel (\d{1,9})$")
_TAG_RE = re.compile(r"^(\{[^{}]*\})+")
_RUNE_SUFFIX = " (rune)"
_MODRANGE_LINE = re.compile(r'^\s*<ModRange\s+id="\d+"\s+range="[\d.]+"\s*/>\s*$')
_SEPARATOR = "--------"


# --- parsing / serialising -----------------------------------------------------------------


MAX_DEPTH = 32  # element nesting of a build (real exports are ~5 deep)
# attribute values: no "<" allowed inside; scanning stops at the closing quote, so this is linear
_ATTR_RE = re.compile(r"=(\"[^\"<]*\"|'[^'<]*')")
_WS_CHARREF = {"\n": "&#10;", "\r": "&#13;", "\t": "&#9;"}
# characters XML 1.0 cannot carry (control chars, U+FFFE/FFFF, lone surrogates)
_XML_FORBIDDEN = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _protect_attr_whitespace(xml: str) -> str:
    """Raw newlines/tabs in attribute values (PoB writes them so) become character references.

    Otherwise expat normalises them to spaces (e.g. the legacy multi-line ``customMods`` input).
    """

    def fix(m: re.Match[str]) -> str:
        value = m.group(1)
        if "\n" in value or "\r" in value or "\t" in value:
            value = "".join(_WS_CHARREF.get(c, c) for c in value)
        return "=" + value

    return _ATTR_RE.sub(fix, xml)


def _depth(root: ET.Element) -> int:
    deepest, stack = 0, [(root, 1)]
    while stack:
        elem, depth = stack.pop()
        deepest = max(deepest, depth)
        stack.extend((child, depth + 1) for child in elem)
    return deepest


def parse(xml: str) -> ET.Element:
    """Parse build XML (no DTD or entity declarations allowed); EngineInputError if bad."""
    if not isinstance(xml, str):
        raise EngineInputError("build XML must be text")
    if len(xml) > MAX_XML_CHARS:
        raise EngineInputError(f"build XML too large: {len(xml)} chars (max {MAX_XML_CHARS})")
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise EngineInputError("build XML must not declare entities")
    if "<![CDATA[" in xml:  # PoB never writes CDATA; the attribute rewrite below is wrong in it
        raise EngineInputError("unsupported build XML (CDATA section)")
    try:
        root = ET.fromstring(_protect_attr_whitespace(xml))
    except ET.ParseError as exc:
        raise EngineInputError(f"build XML is not well-formed: {exc}") from exc
    except RecursionError as exc:
        raise EngineInputError("build XML is nested too deeply") from exc
    if root.tag not in ("PathOfBuilding", "PathOfBuilding2"):
        raise EngineInputError("not a Path of Building build")
    if _depth(root) > MAX_DEPTH:
        raise EngineInputError(f"build XML is nested too deeply (max {MAX_DEPTH})")
    return root


def _serialize(root: ET.Element) -> str:
    out = ET.tostring(root, encoding="unicode")
    # ElementTree writes newlines/tabs inside attribute values as character references, which
    # PoB's reader drops. A literal "&#10;" can only come from such an attribute: text escapes "&".
    return out.replace("&#10;", "\n").replace("&#13;", "\r").replace("&#09;", "\t")


def _active_item_set(root: ET.Element) -> ET.Element | None:
    items = root.find("Items")
    if items is None:
        return None
    sets = items.findall("ItemSet")
    wanted = items.get("activeItemSet")
    for s in sets:
        if s.get("id") == wanted:
            return s
    return sets[0] if sets else None


def _active_spec(root: ET.Element) -> ET.Element | None:
    tree = root.find("Tree")
    if tree is None:
        return None
    specs = tree.findall("Spec")
    try:
        idx = int(tree.get("activeSpec", "1")) - 1
    except ValueError:
        idx = 0
    if 0 <= idx < len(specs):
        return specs[idx]
    return specs[0] if specs else None


def _item_elements(root: ET.Element) -> dict[str, ET.Element]:
    items = root.find("Items")
    if items is None:
        return {}
    return {i.get("id", ""): i for i in items.findall("Item")}


def _jewel_nodes(root: ET.Element) -> list[str]:
    """Node ids of the allocated jewel sockets (ItemSet SocketIdURL + active Spec Sockets).

    Only sockets whose node is allocated in the active Spec count (PoB keeps entries of
    sockets that were later deallocated).
    """
    spec = _active_spec(root)
    allocated = set((spec.get("nodes", "") if spec is not None else "").split(","))
    found: dict[str, None] = {}
    item_set = _active_item_set(root)
    if item_set is not None:
        for sock in item_set.findall("SocketIdURL"):
            node = sock.get("nodeId", "")
            if node.isdigit() and node in allocated:
                found[node] = None
    if spec is not None:
        for sock in spec.findall("Sockets/Socket"):
            node = sock.get("nodeId", "")
            if node.isdigit() and node in allocated:
                found[node] = None
    return list(found)


# --- reading -------------------------------------------------------------------------------


def list_slots(xml: str) -> list[str]:
    """Gear slots of the active item set, then "Jewel <nodeId>" for allocated jewel sockets."""
    return _list_slots(parse(xml))


def _list_slots(root: ET.Element) -> list[str]:
    slots: list[str] = []
    item_set = _active_item_set(root)
    if item_set is not None:
        for slot in item_set.findall("Slot"):
            name = slot.get("name")
            if name and name not in slots:
                slots.append(name)
    slots.extend(f"Jewel {n}" for n in _jewel_nodes(root))
    return slots


def _slot_item_ids(root: ET.Element) -> dict[str, str]:
    """slot name -> item id (only occupied slots)."""
    out: dict[str, str] = {}
    item_set = _active_item_set(root)
    if item_set is not None:
        for slot in item_set.findall("Slot"):
            name, item_id = slot.get("name"), slot.get("itemId", "0")
            if name and item_id not in ("", "0"):
                out[name] = item_id
    spec = _active_spec(root)
    if spec is not None:
        for sock in spec.findall("Sockets/Socket"):
            node, item_id = sock.get("nodeId", ""), sock.get("itemId", "0")
            if node.isdigit() and item_id not in ("", "0"):
                out[f"Jewel {node}"] = item_id
    return out


def item_slots(xml: str) -> dict[str, str]:
    """item id -> slot name (active item set / spec), for labelling modifier sources."""
    return summarize(xml)[0]


def item_name(text: str) -> str:
    """Name line of an item text (PoB text or game text): the line after ``Rarity:``."""
    lines = [ln.strip() for ln in text.splitlines()]
    for i, ln in enumerate(lines):
        if ln.lower().startswith("rarity:"):
            for cand in lines[i + 1 :]:
                if cand and cand != _SEPARATOR:
                    return cand
            return ""
    for ln in lines:
        if ln and ln != _SEPARATOR and not ln.lower().startswith("item class:"):
            return ln
    return ""


def socket_count(text: str) -> int:
    """Number of rune sockets (``Sockets: S S`` line)."""
    for ln in text.splitlines():
        if ln.strip().startswith("Sockets:"):
            return ln.split(":", 1)[1].count("S")
    return 0


def _split_tags(line: str) -> tuple[list[str], str]:
    m = _TAG_RE.match(line)
    if not m:
        return [], line
    return re.findall(r"\{([^{}]*)\}", m.group(0)), line[m.end() :]


def _rune_lines(text: str) -> list[tuple[str, str]]:
    """(original line, plain text) of every rune modifier line, in order."""
    out: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        tags, rest = _split_tags(line)
        if "rune" in tags:
            out.append((line, rest.strip()))
        elif line.endswith(_RUNE_SUFFIX):
            out.append((line, line[: -len(_RUNE_SUFFIX)].strip()))
    return out


def rune_lines(text: str) -> list[str]:
    """Plain texts of the rune modifier lines (``{enchant}{rune}`` in PoB text, ``(rune)``)."""
    return [plain for _, plain in _rune_lines(text)]


def _rune_names(text: str) -> list[str]:
    """``Rune: X`` names in socket order (PoB writes ``Rune: None`` for an empty socket)."""
    return [ln.split(":", 1)[1].strip() for ln in text.splitlines() if ln.startswith("Rune:")]


def _summary(root: ET.Element) -> tuple[dict[str, str], dict[str, str], dict[str, dict]]:
    items = _item_elements(root)
    by_item: dict[str, str] = {}
    names: dict[str, str] = {}
    sockets: dict[str, dict] = {}
    for slot, item_id in _slot_item_ids(root).items():
        by_item[item_id] = slot
        elem = items.get(item_id)
        if elem is None:
            continue
        text = elem.text or ""
        names[slot] = item_name(text)
        sockets[slot] = {"count": socket_count(text), "runes": rune_lines(text)}
    return by_item, names, sockets


def summarize(xml: str) -> tuple[dict[str, str], dict[str, str], dict[str, dict]]:
    """One parse for all readers: (item id -> slot, slot -> item name, slot -> sockets info)."""
    return _summary(parse(xml))


def sockets_info(xml: str) -> dict[str, dict]:
    """slot -> {"count": n, "runes": [...]} for every occupied slot."""
    return summarize(xml)[2]


def equipped(xml: str) -> dict[str, str]:
    """slot -> item name for every occupied slot."""
    return summarize(xml)[1]


def _header_int(text: str, key: str) -> int | None:
    for ln in text.splitlines():
        if ln.startswith(key + ":"):
            m = re.match(r"\s*([+-]?\d+)", ln.split(":", 1)[1])
            return int(m.group(1)) if m else None
        if ln.startswith("Implicits:"):
            break  # the header ends where the modifier lines begin
    return None


def _header_text(text: str, key: str) -> str | None:
    for ln in text.splitlines():
        if ln.startswith(key + ":"):
            return ln.split(":", 1)[1].strip() or None
        if ln.startswith("Implicits:"):
            break
    return None


def _item_names(text: str) -> tuple[str, str, str]:
    """(rarity, name, base) from the lines after ``Rarity:``; rares and uniques have both."""
    lines = [ln.strip() for ln in text.splitlines()]
    for i, ln in enumerate(lines):
        if ln.lower().startswith("rarity:"):
            rarity = ln.split(":", 1)[1].strip().upper()
            rest = [c for c in lines[i + 1 :] if c and c != _SEPARATOR]
            if rarity in ("RARE", "UNIQUE", "RELIC") and len(rest) >= 2:
                return rarity, rest[0], rest[1]
            if rest:
                return rarity, rest[0], rest[0] if rarity == "NORMAL" else ""
            return rarity, "", ""
    return "", item_name(text), ""


def equipped_item(slot: str, item_id: str, body: str) -> EquippedItem:
    text = body.strip()
    rarity, name, base = _item_names(text)
    names = _rune_names(text)
    sockets = socket_count(text)
    runes = tuple((names + ["None"] * sockets)[: max(sockets, len(names))])
    lines = {ln.strip() for ln in text.splitlines()}
    return EquippedItem(
        slot=slot,
        item_id=item_id,
        text=text,
        name=name,
        base=base,
        rarity=rarity,
        quality=_header_int(text, "Quality"),
        catalyst=_header_text(text, "Catalyst"),
        catalyst_quality=_header_int(text, "CatalystQuality"),
        sockets=sockets,
        runes=runes,
        corrupted="Corrupted" in lines or "Twice Corrupted" in lines,
    )


def item_texts(xml: str) -> dict[str, EquippedItem]:
    """Every occupied slot of the active item set and every socketed jewel, with its item text."""
    root = parse(xml)
    items = _item_elements(root)
    out: dict[str, EquippedItem] = {}
    sockets = set(_jewel_nodes(root))
    for slot, item_id in _slot_item_ids(root).items():
        # PoB keeps the jewel of a socket whose node was deallocated; it is not a slot (see
        # list_slots / _apply_swap)
        if slot.startswith("Jewel ") and slot[len("Jewel ") :] not in sockets:
            continue
        elem = items.get(item_id)
        if elem is not None:
            out[slot] = equipped_item(slot, item_id, elem.text or "")
    return out


# --- validation ----------------------------------------------------------------------------


def normalize_newlines(text: str) -> str:
    """CRLF / lone CR -> LF (game text copied on Windows has CRLF)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def validate(swaps: Sequence[Swap], custom_mods: Sequence[str]) -> None:
    """Size limits on what a user may send; EngineInputError before anything reaches Lua.

    Lengths count characters (``len``), not bytes. Characters XML 1.0 cannot carry are rejected
    (otherwise the stored build would never parse again and ``xml_to_code`` would fail).
    """
    if isinstance(swaps, (str, bytes)) or isinstance(custom_mods, (str, bytes)):
        raise EngineInputError("swaps and custom modifiers must be lists")
    if len(swaps) > MAX_SWAPS:
        raise EngineInputError(f"too many swaps: {len(swaps)} (max {MAX_SWAPS})")
    seen: set[str] = set()
    for swap in swaps:
        if not isinstance(swap.slot, str) or not swap.slot.strip():
            raise EngineInputError("swap without a slot")
        if swap.slot in seen:
            raise EngineInputError(f"two swaps for slot {swap.slot!r}")
        seen.add(swap.slot)
        if not isinstance(swap.item_text, str) or not swap.item_text.strip():
            raise EngineInputError(f"empty item text for slot {swap.slot!r}")
        if len(swap.item_text) > MAX_ITEM_TEXT:
            raise EngineInputError(
                f"item text for {swap.slot!r} too long: {len(swap.item_text)} chars "
                f"(max {MAX_ITEM_TEXT})"
            )
        if _XML_FORBIDDEN.search(normalize_newlines(swap.item_text)):
            raise EngineInputError("item text contains control or invalid characters")
    if len(custom_mods) > MAX_CUSTOM_MODS:
        raise EngineInputError(f"too many custom modifier lines (max {MAX_CUSTOM_MODS})")
    for line in custom_mods:
        if not isinstance(line, str):
            raise EngineInputError("custom modifier lines must be text")
        if len(line) > MAX_CUSTOM_MOD_CHARS:
            raise EngineInputError(f"custom modifier line too long (max {MAX_CUSTOM_MOD_CHARS})")
        if "\n" in line or "\r" in line:
            raise EngineInputError("a custom modifier must be a single line")
        if _XML_FORBIDDEN.search(line):
            raise EngineInputError("custom modifier contains control or invalid characters")


# --- keep_runes ----------------------------------------------------------------------------


def _rune_groups(lines: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
    """Group rune lines per rune: a ``Bonded:`` line belongs to the line before it."""
    groups: list[list[tuple[str, str]]] = []
    for pair in lines:
        if pair[1].startswith("Bonded:") and groups:
            groups[-1].append(pair)
        else:
            groups.append([pair])
    return groups


def _real(names: list[str]) -> list[str]:
    return [n for n in names if n and n != "None"]


def carry_runes(old_text: str, new_text: str) -> tuple[str, str | None]:
    """``new_text`` plus the runes of ``old_text``, as far as the new item has free sockets.

    Returns (text, warning or None).

    * PoB text target: ``Rune:`` names are filled into the empty (``Rune: None``) sockets and PoB
      rebuilds the lines from the names. Needs names on the old item; otherwise its
      ``{enchant}{rune}`` lines are copied when they all fit.
    * Game text target: ``... (rune)`` lines in a section after the header sections, only when
      ALL runes of the old item fit (a rune's lines cannot be told apart reliably).

    PoB merges identical runes into one summed line, so runes are counted by their ``Rune:`` names
    whenever the old item has them.
    """
    old_lines = _rune_lines(old_text)
    old_names = _real(_rune_names(old_text))
    if not old_lines and not old_names:
        return new_text, None
    sockets = socket_count(new_text)
    lines = new_text.splitlines()
    is_pob = any(re.match(r"^Implicits:\s*\d+\s*$", ln) for ln in lines)
    new_names = _rune_names(new_text)
    if new_names:
        used = len(_real(new_names))
    else:
        used = len([1 for _, plain in _rune_lines(new_text) if not plain.startswith("Bonded:")])
    free = sockets - used
    count = len(old_names) or len(_rune_groups(old_lines))
    if is_pob and old_names:
        take = min(free, count)
        if take <= 0:
            return new_text, None
        warning = None if take == count else f"only {take} of {count} runes fit the new item"
        return _carry_pob_names(lines, new_names, sockets, old_names[:take]), warning
    if count > free:
        return new_text, f"runes were not kept: {count} rune(s) do not fit {max(free, 0)} socket(s)"
    chosen = [pair for g in _rune_groups(old_lines) for pair in g]
    if is_pob:
        return _carry_pob_lines(lines, chosen), None
    return _carry_game(lines, chosen), None


def _carry_pob_names(lines: list[str], new_names: list[str], sockets: int, add: list[str]) -> str:
    """Rewrite the ``Rune:`` lines: one per socket, ``add`` filling the empty ones in order."""
    slots = (new_names + ["None"] * sockets)[:sockets]
    todo = list(add)
    slots = [todo.pop(0) if n == "None" and todo else n for n in slots]
    out: list[str] = []
    done = False
    for ln in lines:
        if ln.startswith("Rune:"):
            continue
        out.append(ln)
        if ln.startswith("Sockets:") and not done:
            out.extend(f"Rune: {n}" for n in slots)
            done = True
    return "\n".join(out)


def _carry_pob_lines(lines: list[str], chosen: list[tuple[str, str]]) -> str:
    """Copy rune lines under ``Implicits:``.

    If every ``Rune:`` line of the target is "None", drop them: PoB would rebuild the runes from
    those names and wipe the copied lines; without names it derives the runes from the lines.
    """
    names = [ln for ln in lines if ln.startswith("Rune:")]
    if names and all(ln.split(":", 1)[1].strip() == "None" for ln in names):
        lines = [ln for ln in lines if not ln.startswith("Rune:")]
    out: list[str] = []
    for ln in lines:
        m = re.match(r"^Implicits:\s*(\d+)\s*$", ln)
        if m:
            out.append(f"Implicits: {int(m.group(1)) + len(chosen)}")
            out.extend(_pob_rune_line(orig) for orig, _ in chosen)
        else:
            out.append(ln)
    return "\n".join(out)


def _pob_rune_line(orig: str) -> str:
    """A rune line as PoB text (``{enchant}{rune}`` + text) whatever form it had."""
    tags, _ = _split_tags(orig)
    if "rune" in tags:
        return orig
    plain = orig[: -len(_RUNE_SUFFIX)].strip() if orig.endswith(_RUNE_SUFFIX) else orig
    return "{enchant}{rune}" + plain


def _carry_game(lines: list[str], chosen: list[tuple[str, str]]) -> str:
    """Game text: a ``(rune)`` section after the header sections (Item Level / Sockets)."""
    game_lines = [plain + _RUNE_SUFFIX for _, plain in chosen]
    at = -1
    for prefix in ("Item Level:", "Sockets:"):
        at = next((i for i, ln in enumerate(lines) if ln.strip().startswith(prefix)), -1)
        if at >= 0:
            break
    if at < 0:
        return "\n".join([*lines, _SEPARATOR, *game_lines])
    return "\n".join([*lines[: at + 1], _SEPARATOR, *game_lines, *lines[at + 1 :]])


# --- swaps / custom modifiers --------------------------------------------------------------


def _clean_item_text(text: str) -> str:
    """Item text as one PoB item body: LF newlines, no ``<ModRange .../>`` export residue."""
    lines = normalize_newlines(text).split("\n")
    return "\n".join(ln for ln in lines if not _MODRANGE_LINE.match(ln)).strip("\n")


def _next_item_id(root: ET.Element) -> int:
    ids = [int(i) for i in _item_elements(root) if i.isdigit()]
    return max(ids, default=0) + 1


def _apply_swap(root: ET.Element, swap: Swap, warnings: list[str]) -> int:
    """Add the item and point ``swap.slot`` at it; returns the new item id."""
    items = root.find("Items")
    if items is None:
        raise EngineInputError("build has no <Items>")
    jewel = _JEWEL_RE.match(swap.slot)
    slot_elem: ET.Element | None = None
    if jewel:
        if jewel.group(1) not in _jewel_nodes(root):
            raise EngineInputError(f"unknown slot {swap.slot!r}")
    else:
        item_set = _active_item_set(root)
        if item_set is not None:
            slot_elem = next(
                (s for s in item_set.findall("Slot") if s.get("name") == swap.slot), None
            )
        if slot_elem is None:
            raise EngineInputError(f"unknown slot {swap.slot!r}")
    old_id = _slot_item_ids(root).get(swap.slot)
    old_elem = _item_elements(root).get(old_id or "")
    text = _clean_item_text(swap.item_text)
    if swap.keep_runes and old_elem is not None:
        text, warning = carry_runes(old_elem.text or "", text)
        if warning:
            warnings.append(f"{swap.slot}: {warning}")
    new_id = _next_item_id(root)
    new = ET.SubElement(items, "Item", {"id": str(new_id)})
    new.text = "\n" + text + "\n"  # ElementTree escapes <, > and & when serialising
    if slot_elem is not None:
        slot_elem.set("itemId", str(new_id))  # set() keeps the attribute's position
    else:
        _set_jewel(root, jewel.group(1), new_id)  # type: ignore[union-attr]
    return new_id


def _set_jewel(root: ET.Element, node_id: str, item_id: int) -> None:
    spec = _active_spec(root)
    if spec is None:
        raise EngineInputError("build has no passive tree")
    sockets = spec.find("Sockets")
    if sockets is None:
        sockets = ET.SubElement(spec, "Sockets")
    for sock in sockets.findall("Socket"):
        if sock.get("nodeId") == node_id:
            sock.set("itemId", str(item_id))
            return
    ET.SubElement(sockets, "Socket", {"nodeId": node_id, "itemId": str(item_id)})


def _active_config_set(root: ET.Element) -> ET.Element:
    config = root.find("Config")
    if config is None:
        config = ET.SubElement(root, "Config")
    sets = config.findall("ConfigSet")
    wanted = config.get("activeConfigSet")
    cfg = next((s for s in sets if s.get("id") == wanted), sets[0] if sets else None)
    if cfg is None:
        cfg = ET.SubElement(config, "ConfigSet", {"id": "1", "title": "Default"})
    return cfg


def config_inputs(xml: str) -> dict[str, bool | float | str]:
    """The explicit ``<Input>`` values of the build's active config set (PoB writes an input
    only when it differs from the option's default, so absent means "default")."""
    cfg = _active_config_set(parse(xml))
    out: dict[str, bool | float | str] = {}
    for node in cfg.findall("Input"):
        name = node.get("name")
        if not name:
            continue
        if node.get("boolean") is not None:
            out[name] = node.get("boolean") == "true"
        elif node.get("number") is not None:
            try:
                out[name] = float(node.get("number", ""))
            except ValueError:
                continue
        elif node.get("string") is not None:
            out[name] = node.get("string", "")
    return out


def _apply_config(root: ET.Element, overrides: Mapping[str, bool | float]) -> None:
    """Write the overrides as ``<Input>`` elements of the active config set, which PoB's
    ``ConfigTab:Load`` reads like any saved setting (the build then recalculates as if the user
    had changed the option)."""
    cfg = _active_config_set(root)
    for name, value in overrides.items():
        for old in [i for i in cfg.findall("Input") if i.get("name") == name]:
            cfg.remove(old)
        if isinstance(value, bool):
            attrs = {"name": name, "boolean": "true" if value else "false"}
        else:
            attrs = {"name": name, "number": f"{float(value):g}"}
        cfg.insert(0, ET.Element("Input", attrs))


def _apply_custom(root: ET.Element, mods: Sequence[str]) -> None:
    cfg = _active_config_set(root)
    blocks = cfg.findall("CustomModifierBlock")
    block = next((b for b in blocks if b.get("enabled") == "true"), None)
    # Legacy builds keep their custom mods in <Input name="customMods" string="l1 NL l2"/>. PoB
    # (ConfigTab.lua) only reads it while there is no block or a single empty one, so once we
    # write into a block the legacy lines must move into it or they would silently vanish.
    legacy = next((i for i in cfg.findall("Input") if i.get("name") == "customMods"), None)
    only_empty = not blocks or (len(blocks) == 1 and not (blocks[0].text or "").strip())
    if block is None:
        block = ET.SubElement(cfg, "CustomModifierBlock", {"enabled": "true", "title": "poe2gp"})
    existing = (block.text or "").strip()
    lines = [existing] if existing else []
    if legacy is not None and only_empty:
        old = normalize_newlines(legacy.get("string", "")).strip()
        if old:
            lines.insert(0, old)
        cfg.remove(legacy)
    block.text = "\n".join([*lines, *mods]) + "\n"


# --- party buffs / tree edits ----------------------------------------------------------------

MAX_BUFFS_CHARS = 200_000  # one exported-buffs document
MAX_BUFF_BLOCK_CHARS = 100_000
_BUFF_BLOCKS = frozenset(
    {
        "PartyMemberStats",
        "Aura",
        "Curse",
        "Warcry Skills",
        "Link Skills",
        "EnemyConditions",
        "EnemyMods",
    }
)
MAX_TREE_IDS = 200


def parse_buffs(buffs: str) -> dict[str, str]:
    """Validate an ``export_buffs`` document; returns {block name: text}."""
    if not isinstance(buffs, str):
        raise EngineInputError("imported buffs must be text")
    if len(buffs) > MAX_BUFFS_CHARS:
        raise EngineInputError(f"imported buffs too large (max {MAX_BUFFS_CHARS} chars)")
    if "<!DOCTYPE" in buffs or "<!ENTITY" in buffs or "<![CDATA[" in buffs:
        raise EngineInputError("unsupported imported buffs XML")
    try:
        root = ET.fromstring(buffs)
    except ET.ParseError as exc:
        raise EngineInputError(f"imported buffs are not well-formed: {exc}") from exc
    except RecursionError as exc:
        raise EngineInputError("imported buffs are nested too deeply") from exc
    if root.tag != "PathOfBuilding2" or _depth(root) > MAX_DEPTH:
        raise EngineInputError("imported buffs must be a PathOfBuilding2 <Party> document")
    blocks: dict[str, str] = {}
    for party in root.findall("Party"):
        for node in party:
            if node.tag not in ("ExportedBuffs", "ImportedBuffs"):
                continue
            name = node.get("name", "")
            if name not in _BUFF_BLOCKS:
                raise EngineInputError(f"unknown buff block {name!r}")
            text = node.text or ""
            if len(text) > MAX_BUFF_BLOCK_CHARS:
                raise EngineInputError(f"buff block {name!r} too large")
            if _XML_FORBIDDEN.search(text):
                raise EngineInputError("imported buffs contain invalid characters")
            blocks[name] = text
    return blocks


def _apply_imported_buffs(root: ET.Element, blocks: dict[str, str]) -> None:
    """Replace the build's Party ``ImportedBuffs`` with ``blocks``."""
    party = root.find("Party")
    if party is None:
        party = ET.SubElement(root, "Party")
    for old in party.findall("ImportedBuffs"):
        party.remove(old)
    for name, text in blocks.items():
        node = ET.SubElement(party, "ImportedBuffs", {"name": name})
        node.text = text


def validate_tree(tree: object) -> dict[str, list[int]] | None:
    """{"alloc": [...], "dealloc": [...]} with plain positive node ids, or None for no edit."""
    if tree is None:
        return None
    if not isinstance(tree, dict) or not set(tree) <= {"alloc", "dealloc"}:
        raise EngineInputError('tree must be {"alloc": [...], "dealloc": [...]}')
    out: dict[str, list[int]] = {"alloc": [], "dealloc": []}
    for key in out:
        ids = tree.get(key, [])
        if not isinstance(ids, (list, tuple)) or len(ids) > MAX_TREE_IDS:
            raise EngineInputError(f"tree[{key!r}] must be a list of at most {MAX_TREE_IDS} ids")
        for node_id in ids:
            if isinstance(node_id, bool) or not isinstance(node_id, int) or not 0 < node_id < 10**7:
                raise EngineInputError(f"invalid passive node id {node_id!r}")
        out[key] = sorted(set(ids))
    if set(out["alloc"]) & set(out["dealloc"]):
        raise EngineInputError("a node cannot be both allocated and deallocated")
    return out if out["alloc"] or out["dealloc"] else None


def prepare_with_warnings(
    xml: str,
    swaps: Sequence[Swap] = (),
    custom_mods: Sequence[str] = (),
    imported_buffs: str | None = None,
    config_overrides: Mapping[str, bool | float] | None = None,
) -> tuple[str, list[int], list[str]]:
    """Validate, then (build XML with swaps, custom modifiers and party buffs applied, new item
    ids, notes). ``imported_buffs`` is an ``export_buffs`` document that replaces the build's
    Party ``ImportedBuffs`` (the build then plays the carry). ``config_overrides`` (already
    validated against PoB's option list) set Configuration-tab inputs."""
    validate(swaps, custom_mods)
    blocks = parse_buffs(imported_buffs) if imported_buffs is not None else None
    root = parse(xml)
    warnings: list[str] = []
    new_ids = [_apply_swap(root, swap, warnings) for swap in swaps]
    mods = list(custom_mods)
    if blocks is not None:
        _apply_imported_buffs(root, blocks)
    if mods:
        _apply_custom(root, mods)
    if config_overrides:
        _apply_config(root, config_overrides)
    return _serialize(root), new_ids, warnings


def prepare(
    xml: str,
    swaps: Sequence[Swap] = (),
    custom_mods: Sequence[str] = (),
    imported_buffs: str | None = None,
    config_overrides: Mapping[str, bool | float] | None = None,
) -> tuple[str, list[int]]:
    """Like ``prepare_with_warnings`` without the notes."""
    out, ids, _ = prepare_with_warnings(xml, swaps, custom_mods, imported_buffs, config_overrides)
    return out, ids


def apply_swaps(xml: str, swaps: Sequence[Swap]) -> str:
    """The build XML with the swaps written in (what "Bought" stores)."""
    return prepare(xml, swaps)[0]
