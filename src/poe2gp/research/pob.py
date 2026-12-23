"""Path of Building (PoE2) export decoder.

A PoB code is a urlsafe base64 string that zlib-compresses a PoB XML
export.  This module decodes such codes into :class:`PobBuild` dataclasses
and can also find codes / pobb.in links in arbitrary text or HTML.
"""

from __future__ import annotations

import base64
import binascii
import re
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from typing import Any
from xml.parsers import expat

MAX_CODE_CHARS = 2_000_000
MAX_XML_BYTES = 5_000_000
MAX_TEXT = 200  # longest name / base / mod line / gem name kept
MAX_TREE_NODES = 400  # most allocated passive node ids kept per PoB
MAX_NODE_DIGITS = 6  # longest node id token accepted
MAX_ITEMS = 40
MAX_MODS_PER_ITEM = 30
MAX_GROUPS = 60
MAX_GEMS_PER_GROUP = 20
MAX_ITEM_TEXT = 20_000

# real PoB equipment slot names (the fixture shows Weapon 1/2 (+ Swap), armour, jewellery, charms,
# flasks and "Jewel <node id>" sockets)
_SLOT_RE = re.compile(
    r"^(?:Weapon [12](?: Swap)?|Helmet|Body Armour|Gloves|Boots|Belt|Amulet|Ring [1-3]"
    r"|Charm [1-9]|Flask [1-9]|Jewel \d{1,6})$"
)
_ENCODING_RE = re.compile(rb"""^\s*<\?xml[^>]*?encoding\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_BOMS = (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")

_CODE_RE = re.compile(r"eN[A-Za-z0-9_-]{200,}={0,2}")
_POBB_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?pobb\.in/([A-Za-z0-9_-]{6,32})(?:[/?#][^\s\"'<>)\]]*)?",
    re.IGNORECASE,
)
_POBB_SKIP_PATHS = frozenset({"raw", "json", "xml", "api", "pob", "login"})
_TAG_RE = re.compile(r"\{[^}]*\}")

_RARITY_TO_NAME = {"UNIQUE": "unique", "RARE": "rare", "MAGIC": "magic", "NORMAL": "normal"}
_META_PREFIXES = (
    "Unique ID:",
    "Item Level:",
    "Quality:",
    "Sockets:",
    "LevelReq:",
    "Requires",
    "Corrupted",
    "Selected Variant:",
    "Has Alt Variant",
    "Rune:",
    "Radius:",
    "Limited to:",
    "League:",
    "Evasion:",
    "Armour:",
    "Energy Shield:",
    "Spirit:",
    "Prefix:",
    "Suffix:",
    "Variant:",
    "Charm Slots:",
    "Grants Skill:",
    "Wand:",
    "Attack:",
    "Cast:",
    "Movement:",
    "Duration:",
    "Trap:",
    "Mine:",
    "Aura:",
    "Brand:",
    "Totem:",
    "Channelling:",
    "Adjacent:",
)
_RARITY_RE = re.compile(r"^Rarity:\s*(\w+)$", re.IGNORECASE)
_IMPLICITS_RE = re.compile(r"^Implicits:\s*(\d+)$", re.IGNORECASE)
_META_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 ]{0,20}):\s")


class PobError(ValueError):
    """Raised when a PoB code cannot be decoded or parsed."""


@dataclass(frozen=True)
class PobItem:
    """An item equipped in the active item set."""

    name: str  # unique/rare name; for magic/normal items the base type
    base_type: str | None
    rarity: str  # "unique" | "rare" | "magic" | "normal"
    slot: str | None  # from the active ItemSet's <Slot name=...>, None if not equipped
    implicits: tuple[str, ...]
    explicits: tuple[str, ...]


@dataclass(frozen=True)
class PobGemGroup:
    """One <Skill> group (socket group) of the active skill set."""

    slot: str | None
    enabled: bool
    gems: tuple[str, ...]  # gem names (nameSpec), active skill gems first, then supports


@dataclass(frozen=True)
class PobBuild:
    """A decoded PoB export."""

    class_name: str | None
    ascendancy: str | None  # None for "None"/empty
    level: int | None
    game_version: str | None  # e.g. "0.2" if the XML carries it; else None
    main_skill: str | None  # first gem of the main socket group
    items: tuple[PobItem, ...]  # equipped items of the active item set, slot order
    skill_groups: tuple[PobGemGroup, ...]  # groups of the active skill set
    tree_version: str | None = None  # raw treeVersion of the active Spec, e.g. "0_2"
    tree_nodes: tuple[int, ...] = ()  # allocated node ids of the active Spec, capped

    def uniques(self) -> list[PobItem]:
        """All equipped unique items, in slot order."""
        return [it for it in self.items if it.rarity == "unique"]

    def gem_names(self) -> set[str]:
        """All gem names of enabled groups, lowercased."""
        names: set[str] = set()
        for group in self.skill_groups:
            if group.enabled:
                names.update(name.lower() for name in group.gems)
        return names

    def to_ref(self, url: str | None) -> dict[str, Any]:
        """JSON-ready reference snapshot of this PoB (the build's "reference PoB", T33).

        ``url`` is the pobb.in link the snapshot came from (None for a plain code import).
        """
        return {
            "url": url,
            "level": self.level,
            "class_name": self.class_name,
            "ascendancy": self.ascendancy,
            "game_version": self.game_version,
            "tree_version": self.tree_version,
            "tree_nodes": list(self.tree_nodes),
            "items": [
                {
                    "slot": item.slot,
                    "name": item.name,
                    "base_type": item.base_type,
                    "rarity": item.rarity,
                    "implicits": list(item.implicits),
                    "explicits": list(item.explicits),
                }
                for item in self.items
            ],
            "skill_groups": [
                {"slot": group.slot, "enabled": group.enabled, "gems": list(group.gems)}
                for group in self.skill_groups
            ],
            "main_skill": self.main_skill,
        }


def find_codes(text: str) -> list[str]:
    """Return PoB codes found in text/HTML, deduped, in order of appearance."""
    seen: set[str] = set()
    codes: list[str] = []
    for match in _CODE_RE.findall(text):
        if match not in seen:
            seen.add(match)
            codes.append(match)
    return codes


def pobb_links(text: str) -> list[str]:
    """Return canonical pobb.in paste links found in text, deduped, in order."""
    seen: set[str] = set()
    links: list[str] = []
    for match in _POBB_LINK_RE.finditer(text):
        paste_id = match.group(1)
        if paste_id.lower() in _POBB_SKIP_PATHS:
            continue
        canonical = f"https://pobb.in/{paste_id}"
        if canonical not in seen:
            seen.add(canonical)
            links.append(canonical)
    return links


def _unzip(code: str) -> bytes:
    if len(code) > MAX_CODE_CHARS:
        raise PobError(f"PoB code too long: {len(code)} chars (max {MAX_CODE_CHARS})")
    padded = code + "=" * (-len(code) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError) as exc:
        raise PobError(f"invalid base64: {exc}") from exc
    try:
        decompressor = zlib.decompressobj()
        data = decompressor.decompress(raw, MAX_XML_BYTES + 1)
    except zlib.error as exc:
        raise PobError(f"zlib decompression failed: {exc}") from exc
    if len(data) > MAX_XML_BYTES:
        raise PobError(f"decompressed XML too large: {len(data)} bytes (max {MAX_XML_BYTES})")
    _check_xml_bytes(data)
    return data


def unzip_xml(code: str) -> bytes:
    """Public wrapper: decoded, size-checked, DTD-free XML bytes of a PoB code."""
    return _unzip(code)


def _forbidden(*_args: object) -> None:
    raise PobError("forbidden DTD/entity in PoB export")


def _check_xml_bytes(data: bytes) -> None:
    """Reject anything that could expand entities: UTF-16/32 (expat sniffs them, bypassing
    byte-level DOCTYPE checks), foreign encodings, and any DOCTYPE / ENTITY declaration."""
    if b"\x00" in data or data.startswith(_BOMS):
        raise PobError("PoB export is not UTF-8 XML")
    enc = _ENCODING_RE.match(data[:200])
    if enc and enc.group(1).lower() not in (b"utf-8", b"utf8", b"us-ascii", b"ascii"):
        raise PobError("PoB export is not UTF-8 XML")
    lowered = data.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        raise PobError("forbidden DTD in PoB export")
    # belt and braces: a throw-away expat pass that dies on the first declaration
    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _forbidden
    parser.EntityDeclHandler = _forbidden
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    try:
        parser.Parse(data, True)
    except expat.ExpatError:
        pass  # malformed XML is reported by the real parse
    except PobError:
        raise
    except RecursionError as exc:  # pragma: no cover - pathological nesting
        raise PobError("PoB XML nested too deeply") from exc


def _clip(value: str | None, limit: int = MAX_TEXT) -> str:
    return (value or "")[:limit]


def _strip_mod(line: str) -> str:
    return _TAG_RE.sub("", line[: MAX_TEXT * 4]).strip()[:MAX_TEXT]


def _is_meta(line: str) -> bool:
    for prefix in _META_PREFIXES:
        if line.startswith(prefix):
            return True
    return bool(_META_RE.match(line))


def _parse_item_text(text: str) -> tuple[str, str | None, str, tuple[str, ...], tuple[str, ...]]:
    """Parse a PoB2 item block. Returns (name, base_type, rarity, implicits, explicits)."""
    rarity = "normal"
    lines: list[str] = [_strip_mod(line) for line in text.splitlines() if line.strip()]
    if not lines:
        raise PobError("empty item text")
    name: str | None = None
    base_type: str | None = None
    n_implicits = 0
    mods: list[str] = []
    for line in lines:
        rarity_match = _RARITY_RE.match(line)
        if rarity_match:
            rarity = _RARITY_TO_NAME.get(
                rarity_match.group(1).upper(), rarity_match.group(1).lower()
            )
            continue
        imp_match = _IMPLICITS_RE.match(line)
        if imp_match:
            n_implicits = int(imp_match.group(1))
            continue
        if name is None:
            name = line
            continue
        if base_type is None and rarity in ("unique", "rare") and not _is_meta(line):
            base_type = line
            continue
        if _is_meta(line):
            continue
        mods.append(line)
    if name is None:
        raise PobError("item has no name line")
    if rarity in ("magic", "normal") and base_type is None:
        base_type = None
    n_implicits = min(n_implicits, MAX_MODS_PER_ITEM)
    implicits = tuple(mods[:n_implicits])
    explicits = tuple(mods[n_implicits:][: MAX_MODS_PER_ITEM - len(implicits)])
    if rarity in ("magic", "normal") and not _is_meta(name):
        # Magic/normal items have a single name line, which is the base type.
        return name, name, rarity, implicits, explicits
    return name, base_type, rarity, implicits, explicits


def _item_text(item: ET.Element) -> str:
    return "".join(item.itertext())[:MAX_ITEM_TEXT]


def _parse_items(root: ET.Element) -> tuple[PobItem, ...]:
    items_el = root.find("Items")
    if items_el is None:
        return ()
    by_id: dict[str, ET.Element] = {}
    for child in items_el:
        if child.tag == "Item" and child.get("id"):
            by_id[child.get("id", "")] = child
    items: list[PobItem] = []
    seen_slots: set[str] = set()
    # Active item set: prefer the one whose id matches Items@activeItemSet.
    active_id = items_el.get("activeItemSet")
    item_set: ET.Element | None = None
    for child in items_el:
        if child.tag != "ItemSet":
            continue
        if active_id is None or child.get("id") == active_id:
            item_set = child
            break
    if item_set is None:
        item_set = next((c for c in items_el if c.tag == "ItemSet"), None)
    if item_set is None:
        return ()
    for slot in item_set:
        if slot.tag != "Slot":
            continue
        slot_name = slot.get("name")
        item_id = slot.get("itemId", "0")
        if (
            item_id in ("0", "", None)
            or slot_name in seen_slots
            or not slot_name
            or not _SLOT_RE.match(slot_name)
        ):
            continue
        if len(items) >= MAX_ITEMS:
            break
        seen_slots.add(slot_name)
        item_el = by_id.get(item_id)
        if item_el is None:
            continue
        try:
            name, base_type, rarity, implicits, explicits = _parse_item_text(_item_text(item_el))
        except PobError:
            continue  # an empty/odd <Item> must not sink the whole PoB
        items.append(
            PobItem(
                name=name,
                base_type=base_type,
                rarity=rarity,
                slot=slot_name,
                implicits=implicits,
                explicits=explicits,
            )
        )
    return tuple(items)


def _gem_name(gem: ET.Element) -> str | None:
    name = gem.get("nameSpec") or gem.get("skillId") or gem.get("variantId")
    if name is None:
        return None
    name = _clip(name)
    return (
        name.replace("Player", "").replace("Support", " Support")
        if name.endswith("Player")
        else name
    )


def _parse_skill_groups(root: ET.Element) -> tuple[tuple[PobGemGroup, ...], ET.Element | None]:
    skills_el = root.find("Skills")
    if skills_el is None:
        return (), None
    active_id = skills_el.get("activeSkillSet")
    skill_set: ET.Element | None = None
    for child in skills_el:
        if child.tag != "SkillSet":
            continue
        if active_id is None or child.get("id") == active_id:
            skill_set = child
            break
    if skill_set is None:
        skill_set = next((c for c in skills_el if c.tag == "SkillSet"), None)
    if skill_set is None:
        return (), None
    groups: list[PobGemGroup] = []
    for skill_el in skill_set:
        if skill_el.tag != "Skill":
            continue
        if len(groups) >= MAX_GROUPS:
            break
        gems: list[str] = []
        for gem_el in skill_el:
            if gem_el.tag != "Gem" or len(gems) >= MAX_GEMS_PER_GROUP:
                continue
            gem_name = _gem_name(gem_el)
            if gem_name:
                gems.append(gem_name)
        groups.append(
            PobGemGroup(
                slot=_clip(skill_el.get("slot")) or None,
                enabled=(skill_el.get("enabled", "true").lower() != "false")
                and (skill_el.get("enabled") != "nil"),
                gems=tuple(gems),
            )
        )
    return tuple(groups), skill_set


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _active_spec(root: ET.Element) -> ET.Element | None:
    """The active <Spec> of the <Tree> (Tree@activeSpec is 1-based; else the first Spec)."""
    tree_el = root.find("Tree")
    if tree_el is None:
        return None
    specs = [c for c in tree_el if c.tag == "Spec"]
    if not specs:
        return None
    active = _int_or_none(tree_el.get("activeSpec"))
    if active is not None and 1 <= active <= len(specs):
        return specs[active - 1]
    return specs[0]


def _game_version(root: ET.Element) -> str | None:
    """Game patch from the active passive tree spec's treeVersion (e.g. "0_2" -> "0.2")."""
    spec = _active_spec(root)
    if spec is None:
        return None
    version = (spec.get("treeVersion") or "").strip()
    return _clip(version, 20).replace("_", ".") if version else None


def _tree_info(root: ET.Element) -> tuple[str | None, tuple[int, ...]]:
    """(raw treeVersion, allocated node ids) of the active Spec.

    treeVersion stays in its raw PoB form ("0_2"); node ids are the comma-separated ints of the
    Spec's ``nodes`` attribute, non-int tokens skipped and the list capped at MAX_TREE_NODES.
    """
    spec = _active_spec(root)
    if spec is None:
        return None, ()
    version = _clip((spec.get("treeVersion") or "").strip(), 20) or None
    nodes: list[int] = []
    for token in (spec.get("nodes") or "").split(","):
        token = token.strip()
        if not token:
            continue
        if not (token.isascii() and token.isdecimal() and len(token) <= MAX_NODE_DIGITS):
            continue  # not a plain node id ("1_000", "+5", huge numbers): skipped
        nodes.append(int(token))
        if len(nodes) >= MAX_TREE_NODES:
            break
    return version, tuple(nodes)


def decode(code: str) -> PobBuild:
    """Decode a PoB code (urlsafe base64 of zlib-compressed XML) into a PobBuild."""
    if not isinstance(code, str):
        raise PobError(f"code must be a string, got {type(code).__name__}")
    code = code.strip()
    if not code:
        raise PobError("empty PoB code")
    data = _unzip(code)
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise PobError(f"XML parse error: {exc}") from exc
    if root.tag == "Build":
        build_el = root
    else:
        build_el = root.find("Build")
        if build_el is None:
            raise PobError(f"no <Build> element under <{root.tag}>")
    class_name = _clip(build_el.get("className")).strip() or None
    ascendancy = _clip(build_el.get("ascendClassName")).strip()
    if ascendancy in ("", "None"):
        ascendancy = None
    level = _int_or_none(build_el.get("level"))
    game_version = _game_version(root)
    tree_version, tree_nodes = _tree_info(root)
    skill_groups, _skill_set = _parse_skill_groups(root)
    items = _parse_items(root)
    main_skill: str | None = None
    main_group_index = _int_or_none(build_el.get("mainSocketGroup"))
    if main_group_index is not None and 1 <= main_group_index <= len(skill_groups):
        group = skill_groups[main_group_index - 1]
        if group.gems:
            main_skill = group.gems[0]
    if main_skill is None:
        for group in skill_groups:
            if group.enabled and group.gems:
                main_skill = group.gems[0]
                break
    return PobBuild(
        class_name=class_name,
        ascendancy=ascendancy,
        level=level,
        game_version=game_version,
        main_skill=main_skill,
        items=items,
        skill_groups=skill_groups,
        tree_version=tree_version,
        tree_nodes=tree_nodes,
    )
