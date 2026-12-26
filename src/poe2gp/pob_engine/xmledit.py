"""Build edits (gems and attribute nodes) as pure XML text splicing.

WHY splicing: the rest of the user's build must stay byte-identical, so the edited build gives the
same visible diff; ElementTree would rewrite the whole document. ``xmlswap.parse`` validates the
build, one expat pass finds the elements by their place in the tree and gives their byte offsets,
and only the edited tags are replaced.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass, field
from xml.parsers import expat
from xml.sax.saxutils import quoteattr

from . import xmlswap
from .types import EngineInputError

MAX_GEM_EDITS = 20  # per edit request; a build has ~10 gem groups
MAX_ATTR_NODES = 60  # attribute nodes per edit request (the tree has ~130 of them)
MAX_GEM_XML_CHARS = 1_000

# The attributes an edit's <Gem> may carry: PoB's own gem writer (SkillsTab.lua) without "note"
# (the author's text) and "skillMinionItemSet*" (points at an item set of the other build).
_GEM_ATTRS = frozenset(
    {
        "corruptLevel",
        "corrupted",
        "count",
        "enableGlobal1",
        "enableGlobal2",
        "enabled",
        "gemId",
        "level",
        "nameSpec",
        "quality",
        "skillId",
        "skillMineCount",
        "skillMineCountCalcs",
        "skillMinion",
        "skillMinionCalcs",
        "skillMinionSkill",
        "skillMinionSkillCalcs",
        "skillPart",
        "skillPartCalcs",
        "skillStageCount",
        "skillStageCountCalcs",
        "statSetIndex",
        "statSetIndexCalcs",
        "variantId",
    }
)
_LIST_KEYS = {"str": "strNodes", "dex": "dexNodes", "int": "intNodes"}  # edit target -> attr name

# An opening tag at a position the parser reported; a quoted value may hold a raw ">".
_OPEN_TAG_RE = re.compile(rb"<[^\s/>\"']+(?:[^>\"'/]|/(?!>)|\"[^\"]*\"|'[^']*')*(/?)>")


@dataclass(frozen=True)
class GemEdit:
    """One gem change inside the active skill set."""

    group: int  # index of the <Skill> in the active SkillSet (0-based, all <Skill> counted)
    anchor: str  # nameSpec of a gem that must be in that group
    replace: str | None  # nameSpec of the gem to replace; None appends
    gem_xml: str  # one <Gem .../>


@dataclass(frozen=True)
class BuildEdits:
    """All build edits a planner step may carry (gems plus attribute-node moves)."""

    gems: tuple[GemEdit, ...] = ()
    attributes: Mapping[int, str] = field(default_factory=dict)  # node id -> "str" | "dex" | "int"

    def __bool__(self) -> bool:
        return bool(self.gems or self.attributes)

    def as_json(self) -> dict:
        return {
            "gems": [
                {"group": e.group, "anchor": e.anchor, "replace": e.replace, "gem_xml": e.gem_xml}
                for e in self.gems
            ],
            "attributes": {str(node): target for node, target in self.attributes.items()},
        }

    @classmethod
    def from_json(cls, data: object) -> BuildEdits:
        # Strict on purpose: a stored step is user data, and a silently ignored typo would
        # produce a step that computes but never edits.
        if not isinstance(data, Mapping):
            raise EngineInputError("build edits must be an object")
        unknown = set(data) - {"gems", "attributes"}
        if unknown:
            raise EngineInputError(f"unknown build edit key: {sorted(unknown)[0]!r}")
        gems_raw = data.get("gems", ())
        if not isinstance(gems_raw, (list, tuple)):
            raise EngineInputError("build edits 'gems' must be a list")
        attrs_raw = data.get("attributes", {})
        if not isinstance(attrs_raw, Mapping):
            raise EngineInputError("build edits 'attributes' must be an object")
        _check_limits(len(gems_raw), len(attrs_raw))
        gems = tuple(_gem_edit_from_json(item, i) for i, item in enumerate(gems_raw))
        attributes: dict[int, str] = {}
        for key, value in attrs_raw.items():
            if not isinstance(key, str) or not (key.isascii() and key.isdigit()):
                raise EngineInputError(f"attribute node key must be a digit string: {key!r}")
            if value not in _LIST_KEYS:
                raise EngineInputError(f"unknown attribute list: {value!r}")
            attributes[int(key)] = value
        return cls(gems=gems, attributes=attributes)


def _gem_edit_from_json(item: object, index: int) -> GemEdit:
    where = f"gem edit #{index}"
    if not isinstance(item, Mapping):
        raise EngineInputError(f"{where} must be an object")
    unknown = set(item) - {"group", "anchor", "replace", "gem_xml"}
    if unknown:
        raise EngineInputError(f"{where}: unknown key {sorted(unknown)[0]!r}")
    missing = {"group", "anchor", "gem_xml"} - set(item)
    if missing:
        raise EngineInputError(f"{where}: missing key {sorted(missing)[0]!r}")
    group = item["group"]
    if isinstance(group, bool) or not isinstance(group, int) or group < 0:
        raise EngineInputError(f"{where}: group must be a non-negative integer")
    anchor = item["anchor"]
    if not isinstance(anchor, str) or not anchor.strip():
        raise EngineInputError(f"{where}: anchor must be a non-empty string")
    replace = item.get("replace")  # optional: omitting it means "append"
    if replace is not None and (not isinstance(replace, str) or not replace.strip()):
        raise EngineInputError(f"{where}: replace must be a string or null")
    gem_xml = item["gem_xml"]
    if not isinstance(gem_xml, str):
        raise EngineInputError(f"{where}: gem_xml must be a string")
    _validate_gem_xml(gem_xml, where)
    return GemEdit(group=group, anchor=anchor, replace=replace, gem_xml=gem_xml)


def _validate_gem_xml(gem_xml: str, where: str) -> str:
    """Rebuild ``gem_xml`` as one escaped, self-closing ``<Gem/>`` tag, or raise EngineInputError.

    WHY rebuild: the inserted text is never the raw user string, so its escaping, quote style
    and attribute order are canonical, and a value containing ``"`` or ``&`` cannot break the
    document or the tag scanner.
    """
    if len(gem_xml) > MAX_GEM_XML_CHARS:
        raise EngineInputError(f"{where}: gem XML too long: {len(gem_xml)} chars")
    if "<!DOCTYPE" in gem_xml or "<!ENTITY" in gem_xml:
        raise EngineInputError(f"{where}: gem XML must not declare entities")
    try:
        elem = ET.fromstring(gem_xml)
    except ET.ParseError as exc:
        raise EngineInputError(f"{where}: gem XML is not well-formed: {exc}") from exc
    if elem.tag != "Gem":
        raise EngineInputError(f"{where}: expected a <Gem> element, got <{elem.tag}>")
    if len(elem) or (elem.text or "").strip():
        raise EngineInputError(f"{where}: gem must have no children and no text")
    attrs = dict(elem.attrib)  # ET keeps document order
    unknown = set(attrs) - _GEM_ATTRS
    if unknown:
        raise EngineInputError(f"{where}: unknown gem attribute {sorted(unknown)[0]!r}")
    for key in ("nameSpec", "gemId"):
        if not attrs.get(key, "").strip():
            raise EngineInputError(f"{where}: gem attribute {key} must not be empty")
    parts = [f" {name}={quoteattr(value)}" for name, value in attrs.items()]
    return "<Gem" + "".join(parts) + "/>"


@dataclass(frozen=True)
class Gem:
    """One gem of a skill group, as it appears in the build."""

    name: str  # nameSpec
    gem_id: str  # gemId attribute
    xml: str  # the raw <Gem .../> tag text
    is_support: bool  # gemId contains "SupportGem"
    enabled: bool


@dataclass(frozen=True)
class SkillGroup:
    """One <Skill> (gem group) of the active skill set."""

    index: int  # 0-based position among all <Skill> elements of the active SkillSet
    enabled: bool
    slot: str | None
    source: str | None
    gems: tuple[Gem, ...]
    removed: bool = False  # PoB keeps groups of removed item skills; they do nothing


class _Node:
    """One element with its byte offsets in the document (``end`` is just past its last ">")."""

    __slots__ = ("attrs", "empty", "end", "kids", "name", "start", "tag_end")

    def __init__(self, name: str, attrs: dict[str, str], start: int, tag_end: int, empty: bool):
        self.name = name
        self.attrs = attrs
        self.start = start
        self.tag_end = tag_end  # just past the opening tag
        self.empty = empty  # written as <X/>
        self.end = tag_end
        self.kids: list[_Node] = []

    def children(self, name: str) -> list[_Node]:
        return [k for k in self.kids if k.name == name]


def _scan(data: bytes) -> _Node:
    """The document's element tree with byte offsets, in one linear pass of a real XML parser.

    WHY expat and not a text search for tags: elements are then found by their place in the
    tree (as PoB finds them), so a tag of the same name elsewhere is never edited instead.
    """
    top = _Node("", {}, 0, 0, False)
    stack = [top]
    parser = expat.ParserCreate("utf-8")

    def start(name: str, attrs: dict[str, str]) -> None:
        at = parser.CurrentByteIndex
        m = _OPEN_TAG_RE.match(data, at)
        if m is None:
            raise EngineInputError(f"unsupported tag syntax in <{name[:40]}>")
        node = _Node(name, attrs, at, m.end(), m.group(1) == b"/")
        stack[-1].kids.append(node)
        stack.append(node)

    def end(_name: str) -> None:
        node = stack.pop()
        if not node.empty:
            node.end = data.index(b">", parser.CurrentByteIndex) + 1

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        raise EngineInputError(f"build XML is not well-formed: {exc}") from exc
    return top.kids[0]


def _check(xml: str) -> bytes:
    """Validate the build once, before anything reads offsets from it."""
    xmlswap.parse(xml)
    # PoB's own reader is a pattern matcher: a tag inside a comment or instruction could count
    # for PoB and not for us, or the other way round. PoB never writes either.
    if "<!--" in xml or "<?" in xml.lstrip("\ufeff \t\r\n")[1:]:
        raise EngineInputError("build XML must not hold comments or processing instructions")
    return xml.encode("utf-8")


def _int(text: str | None, default: int) -> int:
    try:
        return int(text or "")
    except ValueError:
        return default


def _first(node: _Node | None, name: str) -> _Node | None:
    return next(iter(node.children(name)), None) if node is not None else None


def _skill_nodes(root: _Node) -> list[_Node]:
    """The <Skill> elements of the active skill set, chosen like PoB does it (number compare,
    default 1, the last of two sets with one id)."""
    skills = _first(root, "Skills")
    if skills is None:
        return []
    sets = skills.children("SkillSet")
    if not sets:
        return skills.children("Skill")  # exports from before skill sets existed
    wanted = _int(skills.attrs.get("activeSkillSet"), 1)
    active = [s for s in sets if _int(s.attrs.get("id"), -1) == wanted]
    return (active[-1] if active else sets[0]).children("Skill")


def _group(data: bytes, index: int, node: _Node) -> SkillGroup:
    gems = []
    for g in node.children("Gem"):
        gem_id = g.attrs.get("gemId", "")
        gems.append(
            Gem(
                name=g.attrs.get("nameSpec", ""),
                gem_id=gem_id,
                xml=data[g.start : g.end].decode("utf-8"),
                is_support="SupportGem" in gem_id,
                enabled=g.attrs.get("enabled", "true") == "true",  # PoB: missing = enabled
            )
        )
    return SkillGroup(
        index=index,
        enabled="true" in (node.attrs.get("enabled"), node.attrs.get("active")),
        slot=node.attrs.get("slot"),
        source=node.attrs.get("source"),
        gems=tuple(gems),
        removed=node.attrs.get("removed") == "true",
    )


def portable_gem_xml(gem: Gem) -> str:
    """The gem as an edit for another build: without what only makes sense in its own one."""
    attrs = ET.fromstring(gem.xml).attrib
    kept = {k: v for k, v in attrs.items() if k in _GEM_ATTRS}
    return _open_tag("Gem", kept, True).decode("utf-8")


def skill_groups(xml: str) -> list[SkillGroup]:
    """The gem groups of the active skill set, in document order."""
    data = _check(xml)
    return [_group(data, i, n) for i, n in enumerate(_skill_nodes(_scan(data)))]


def _id_list(text: str | None) -> list[int]:
    """Comma-separated node ids; non-numeric entries ("nil", blanks) are skipped."""
    return [int(p) for p in (text or "").split(",") if p.strip().isdecimal()]


def _active_spec(root: _Node) -> _Node | None:
    """The same choice as ``xmlswap._active_spec``."""
    tree = _first(root, "Tree")
    specs = tree.children("Spec") if tree is not None else []
    if tree is None or not specs:
        return None
    index = _int(tree.attrs.get("activeSpec", "1"), 1) - 1
    return specs[index] if 0 <= index < len(specs) else specs[0]


def allocated_nodes(xml: str) -> set[int]:
    """The passive nodes the active tree has allocated."""
    spec = _active_spec(_scan(_check(xml)))
    return set(_id_list(spec.attrs.get("nodes"))) if spec is not None else set()


def attribute_nodes(xml: str) -> dict[int, str]:
    """Allocated attribute nodes of the active tree: node id -> "str" | "dex" | "int".

    An empty result means "nothing to read", not an error (a build may have no tree yet).
    A node in several lists counts for the last one, as in PoB (str, dex, int in this order).
    """
    spec = _active_spec(_scan(_check(xml)))
    override = _first(_first(spec, "Overrides"), "AttributeOverride")
    if spec is None or override is None:
        return {}
    nodes = set(_id_list(spec.attrs.get("nodes")))
    return {
        node: short
        for short, key in _LIST_KEYS.items()
        for node in _id_list(override.attrs.get(key))
        if node in nodes
    }


def _find_group(groups: list[_Node], edit: GemEdit, new_name: str) -> _Node:
    """The group the edit means: number ``group`` if it holds the anchor, else the first that
    does (the user may have added or moved gem groups since the edit was stored). When the
    anchor itself is the replaced gem and is gone, the group holding the new gem counts."""

    def holds(node: _Node, name: str) -> bool:
        return node.attrs.get("removed") != "true" and any(
            g.attrs.get("nameSpec") == name for g in node.children("Gem")
        )

    for name in (edit.anchor, new_name) if edit.replace == edit.anchor else (edit.anchor,):
        if 0 <= edit.group < len(groups) and holds(groups[edit.group], name):
            return groups[edit.group]
        for node in groups:
            if holds(node, name):
                return node
    raise EngineInputError(f"no gem group holds {edit.anchor!r}")


def _open_tag(name: str, attrs: Mapping[str, str], empty: bool) -> bytes:
    inner = "".join(f" {k}={quoteattr(v)}" for k, v in attrs.items())
    return f"<{name}{inner}{'/' if empty else ''}>".encode()


def _apply_gem_edit(data: bytes, edit: GemEdit) -> bytes:
    new_tag = _validate_gem_xml(edit.gem_xml, f"gem edit for {edit.anchor!r}")
    new_attrs = dict(ET.fromstring(new_tag).attrib)
    new_name = new_attrs["nameSpec"]
    gems = _find_group(_skill_nodes(_scan(data)), edit, new_name).children("Gem")
    names = [g.attrs.get("nameSpec") for g in gems]
    new = new_tag.encode("utf-8")
    old: _Node | None = None
    if edit.replace is not None and edit.replace in names:
        if new_name != edit.replace and new_name in names:
            raise EngineInputError(f"the gem group of {edit.anchor!r} already has {new_name!r}")
        old = gems[names.index(edit.replace)]
    elif new_name in names:
        # The gem is in the group already, e.g. a bought step after the player re-imported the
        # build. A second copy would falsify the numbers. It gets the level, quality, ... the
        # edit names; the player's other PoB settings (stages, minion, <StatSetIndex>) stay.
        have = gems[names.index(new_name)]
        merged = {**have.attrs, **new_attrs}
        if merged == have.attrs:
            return data
        tag = _open_tag("Gem", merged, have.empty)
        return data[: have.start] + tag + data[have.tag_end :]
    elif edit.replace is not None:
        raise EngineInputError(f"the gem group of {edit.anchor!r} has no gem {edit.replace!r}")
    if old is not None:
        return data[: old.start] + new + data[old.end :]
    last = gems[-1]  # never empty: the group holds the anchor
    before = data[: last.start]
    indent = before[len(before.rstrip()) :]
    return data[: last.end] + indent + new + data[last.end :]


def _apply_attribute_edits(data: bytes, attributes: Mapping[int, str]) -> bytes:
    spec = _active_spec(_scan(data))
    override = _first(_first(spec, "Overrides"), "AttributeOverride")
    if spec is None or override is None:
        raise EngineInputError("the active passive tree has no attribute node list")
    nodes = set(_id_list(spec.attrs.get("nodes")))
    lists = {short: _id_list(override.attrs.get(key)) for short, key in _LIST_KEYS.items()}
    for node, target in attributes.items():
        if node not in nodes:
            raise EngineInputError(f"attribute node {node} is not allocated in the active tree")
        homes = [short for short, ids in lists.items() if node in ids]
        if not homes:
            raise EngineInputError(f"attribute node {node} is in no attribute list")
        if homes != [target]:  # added ids go at the end, the others keep their order
            for short in homes:
                lists[short] = [n for n in lists[short] if n != node]
            lists[target].append(node)
    attrs = dict(override.attrs)
    for short, key in _LIST_KEYS.items():
        attrs[key] = ",".join(str(n) for n in lists[short])
    # PoB nests <other> entries (attributes besides Str/Dex/Int) in here: only the opening tag
    # changes, the children stay
    tag = _open_tag("AttributeOverride", attrs, override.empty)
    return data[: override.start] + tag + data[override.tag_end :]


def _check_limits(gems: int, attributes: int) -> None:
    if gems > MAX_GEM_EDITS:
        raise EngineInputError(f"too many gem edits: {gems} (max {MAX_GEM_EDITS})")
    if attributes > MAX_ATTR_NODES:
        raise EngineInputError(f"too many attribute nodes: {attributes} (max {MAX_ATTR_NODES})")


def apply_edits(xml: str, edits: BuildEdits) -> str:
    """Splice ``edits`` into ``xml``; everything outside the edited tags stays byte-identical.

    Gem edits apply in order, each on the result of the previous one; one whose result is
    already in the build changes nothing. Empty edits return the same string object.
    """
    if not edits:
        return xml
    _check_limits(len(edits.gems), len(edits.attributes))
    data = _check(xml)
    for edit in edits.gems:
        data = _apply_gem_edit(data, edit)
    if edits.attributes:
        data = _apply_attribute_edits(data, edits.attributes)
    return data.decode("utf-8")
