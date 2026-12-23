"""Parse poe.ninja character pages (Firecrawl Markdown renders) into snapshots.

Pure, no I/O: ``parse_character_page`` turns the rendered Markdown of a character
URL ("Level 97 Blood Mage", item image URLs, stats, skill list, ascendancy tree)
into a frozen ``CharacterSnapshot``; ``unique_icons_from_catalog`` builds the
stem -> name map used to match the poecdn ``"f"`` paths against the game-data
catalog. Mirrors ``poe2gp.research.catalog`` conventions.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import unquote, urlsplit

logger = logging.getLogger(__name__)

LEVEL_RE = re.compile(r"^Level (\d+) (.+)$")
SKILL_LEVEL_RE = re.compile(r"^\d+( / \d+)?$")
GEN_IMAGE_RE = re.compile(r"web\.poecdn\.com/gen/image/([^/]+)/")
CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
TRAILING_SUFFIX_RE = re.compile(r"_[A-Za-z0-9]+$")

# label line (exact) -> stats key; the next non-empty line is the raw value.
STAT_LABELS: dict[str, str] = {
    "Life": "life",
    "Energy shield": "energy_shield",
    "Mana": "mana",
    "Spirit": "spirit",
    "Resistances": "resistances",
    "Movement Speed": "movement_speed",
}


@dataclass(frozen=True)
class SkillGroup:
    """One skill gem and the supports linked under it on the page's skill list."""

    gem: str
    level: str | None = None
    supports: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"gem": self.gem, "level": self.level, "supports": list(self.supports)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillGroup:
        return cls(
            gem=data["gem"],
            level=data.get("level"),
            supports=tuple(data.get("supports", ())),
        )


@dataclass(frozen=True)
class CharacterSnapshot:
    """Everything E1 reads off one poe.ninja character page."""

    url: str
    name: str | None
    account: str | None
    level: int | None
    ascendancy: str | None
    main_skills: tuple[str, ...]
    skills: tuple[SkillGroup, ...]
    keystones: tuple[str, ...]
    ascendancy_nodes: tuple[str, ...]
    uniques: tuple[str, ...]
    uniques_unmatched: tuple[str, ...]
    stats: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "name": self.name,
            "account": self.account,
            "level": self.level,
            "ascendancy": self.ascendancy,
            "main_skills": list(self.main_skills),
            "skills": [group.to_dict() for group in self.skills],
            "keystones": list(self.keystones),
            "ascendancy_nodes": list(self.ascendancy_nodes),
            "uniques": list(self.uniques),
            "uniques_unmatched": list(self.uniques_unmatched),
            "stats": dict(self.stats),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CharacterSnapshot:
        return cls(
            url=data["url"],
            name=data.get("name"),
            account=data.get("account"),
            level=data.get("level"),
            ascendancy=data.get("ascendancy"),
            main_skills=tuple(data.get("main_skills", ())),
            skills=tuple(SkillGroup.from_dict(g) for g in data.get("skills", ())),
            keystones=tuple(data.get("keystones", ())),
            ascendancy_nodes=tuple(data.get("ascendancy_nodes", ())),
            uniques=tuple(data.get("uniques", ())),
            uniques_unmatched=tuple(data.get("uniques_unmatched", ())),
            stats=dict(data.get("stats", {})),
        )


def _name_from_url(url: str) -> tuple[str | None, str | None]:
    """(name, account) from a ``/character/<account>/<name>`` path; fragment/query
    stripped by ``urlsplit``; percent-decoded and Markdown-escaped (``Snap\\_help``)."""
    path = urlsplit(url).path
    parts = [p for p in path.split("/") if p]
    try:
        idx = parts.index("character")
    except ValueError:
        return None, None
    account = unquote(parts[idx + 1]) if idx + 1 < len(parts) else None
    name = unquote(parts[idx + 2]) if idx + 2 < len(parts) else None
    unescape = lambda s: re.sub(r"\\(.)", r"\1", s)  # noqa: E731
    return unescape(name), unescape(account)


def _humanize_stem(stem: str) -> str:
    """``KaomsRoots`` -> ``Kaoms Roots``, ``GrandSpectrum_Ruby`` -> ``Grand Spectrum``."""
    return CAMEL_SPLIT_RE.sub(" ", TRAILING_SUFFIX_RE.sub("", stem))


def _skill_groups(lines: list[str]) -> tuple[SkillGroup, ...]:
    """The ``[Skills](...)`` .. ``[Account](...)`` list: a non-empty line followed by a
    level line (``20`` or ``18 / 20``) starts a group; other lines are its supports;
    image/blank lines and lines before the first group are ignored."""
    start = end = None
    for i, line in enumerate(lines):
        if start is None and line.startswith("[Skills]("):
            start = i + 1
        elif start is not None and line.startswith("[Account]("):
            end = i
            break
    if start is None:
        return ()
    region = lines[start : end if end is not None else len(lines)]
    candidates = [
        line.strip() for line in region if line.strip() and not line.startswith(("![", "["))
    ]
    groups: list[SkillGroup] = []
    supports: list[str] = []
    i = 0
    while i < len(candidates):
        if i + 1 < len(candidates) and SKILL_LEVEL_RE.match(candidates[i + 1]):
            if groups:  # the accumulated lines were the previous group's supports
                last = groups[-1]
                groups[-1] = replace(last, supports=last.supports + tuple(supports))
            groups.append(SkillGroup(gem=candidates[i], level=candidates[i + 1]))
            supports = []
            i += 2
        elif groups:  # a support of the current group (lines before the first group: ignored)
            supports.append(candidates[i])
            i += 1
        else:
            i += 1
    if groups:  # trailing supports without a following gem
        last = groups[-1]
        groups[-1] = replace(last, supports=last.supports + tuple(supports))
    return tuple(groups)


def _main_skills(lines: list[str], groups: tuple[SkillGroup, ...]) -> tuple[str, ...]:
    """Lines of the ``### Main Skills`` section that equal a skill-list gem name,
    in order, deduped."""
    gem_names = {group.gem for group in groups}
    out: list[str] = []
    inside = False
    for line in lines:
        if line.startswith("### Main Skills"):
            inside = True
            continue
        if inside and (line.startswith("[") or line.startswith("###")):
            break
        name = line.strip()
        # the skill list may carry a suffix the main-skill line lacks: "Mountain's Wake (trigger)"
        if (
            inside
            and name
            and name not in out
            and any(g == name or g.startswith(name + " (") for g in gem_names)
        ):
            out.append(name)
    return tuple(out)


def _ascendancy_keystones(lines: list[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``#### Name`` blocks of ``### Ascendancy & Keystones`` end at an exact
    ``Keystone`` or ``Ascendancy`` line -> (keystones, ascendancy_nodes)."""
    keystones: list[str] = []
    nodes: list[str] = []
    inside = False
    current: str | None = None
    for line in lines:
        if line.startswith("### Ascendancy & Keystones"):
            inside = True
            continue
        if inside and line.startswith("### "):
            break
        if not inside:
            continue
        if line.startswith("#### "):
            current = line[5:].strip()
        elif current is not None and line.strip() == "Keystone":
            keystones.append(current)
            current = None
        elif current is not None and line.strip() == "Ascendancy":
            nodes.append(current)
            current = None
    return tuple(keystones), tuple(nodes)


def _stats(lines: list[str]) -> dict[str, str]:
    """First occurrence of each label line; its value is the next non-empty line."""
    stats: dict[str, str] = {}
    # start at the Stats section so a stray "Life"/"Mana" line elsewhere cannot win
    start = next((i for i, line in enumerate(lines) if line.startswith("[Stats](")), 0)
    for i, line in enumerate(lines[start:], start):
        key = STAT_LABELS.get(line.strip())
        if key is None or key in stats:
            continue
        for follow in lines[i + 1 :]:
            if follow.strip():
                stats[key] = re.sub(r"\\(.)", r"\1", follow.strip())  # Markdown escapes
                break
    return stats


def _decode_unique_path(segment: str) -> str | None:
    """base64url (padded) -> JSON list -> element [2]["f"] path; None when malformed."""
    try:
        data = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
        path = data[2]["f"]
    except (ValueError, TypeError, KeyError, IndexError, binascii.Error):
        return None
    return path if isinstance(path, str) else None


def _uniques(
    markdown: str, unique_icons: Mapping[str, str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Every ``web.poecdn.com/gen/image/<seg>/`` segment: keep ``/Uniques/`` paths;
    matched stems -> names (``unique_icons``), else humanized; deduped, order kept."""
    matched: list[str] = []
    unmatched: list[str] = []
    for segment in GEN_IMAGE_RE.findall(markdown):
        path = _decode_unique_path(segment)
        if path is None or "/Uniques/" not in path:
            continue
        stem = path.rsplit("/", 1)[-1]
        name = unique_icons.get(stem.lower())
        if name is not None:
            if name not in matched:
                matched.append(name)
        else:
            human = _humanize_stem(stem)
            if human not in unmatched:
                unmatched.append(human)
    return tuple(matched), tuple(unmatched)


def unique_icons_from_catalog(catalog: Any) -> dict[str, str]:
    """icon stem (file name without extension, lower) -> unique name, for the catalog's
    ``unique`` entries that carry an icon."""
    icons: dict[str, str] = {}
    for entry in catalog.by_kind("unique"):
        if not entry.icon:
            continue
        stem = entry.icon.rsplit("/", 1)[-1]
        stem = stem.rsplit(".", 1)[0] if "." in stem else stem
        icons[stem.lower()] = entry.name
    return icons


def parse_character_page(
    markdown: str,
    url: str,
    *,
    unique_icons: Mapping[str, str] = {},
) -> CharacterSnapshot | None:
    """Parse one rendered poe.ninja character page; None when it has no
    ``Level N <Class>`` line (not a character page)."""
    lines = markdown.splitlines()
    level: int | None = None
    ascendancy: str | None = None
    for line in lines:
        match = LEVEL_RE.match(line.strip())
        if match:
            level = int(match.group(1))
            ascendancy = match.group(2).strip()
            break
    if level is None:
        return None
    name, account = _name_from_url(url)
    groups = _skill_groups(lines)
    keystones, nodes = _ascendancy_keystones(lines)
    uniques, unmatched = _uniques(markdown, unique_icons)
    return CharacterSnapshot(
        url=url,
        name=name,
        account=account,
        level=level,
        ascendancy=ascendancy,
        main_skills=_main_skills(lines, groups),
        skills=groups,
        keystones=keystones,
        ascendancy_nodes=nodes,
        uniques=uniques,
        uniques_unmatched=unmatched,
        stats=_stats(lines),
    )
