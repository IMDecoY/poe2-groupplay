"""Canonical archetype taxonomy: clusters near-duplicate methods and builds into one entity.

Methods map to a fixed list of strategy archetypes (`seed/taxonomy.json`). Builds are keyed, not
listed: support roles by (role, ascendancy-or-class), carries by (ascendancy-or-class, main
skill). Everything here is pure (no DB, no network).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TAXONOMY_PATH = Path(__file__).resolve().parent.parent / "seed" / "taxonomy.json"
OTHER = "other"
SUPPORT_ROLES = ("aurabot", "culler", "curse", "banner", "support")
_ROLE_LABEL = {
    "aurabot": "Aurabot",
    "culler": "Rarity culler",
    "curse": "Curse support",
    "banner": "Banner support",
    "support": "Support",
}


@dataclass(frozen=True)
class Archetype:
    id: str
    name: str
    description: str
    keywords: tuple[str, ...]  # normalized
    mechanics: tuple[str, ...]  # normalized


@dataclass(frozen=True)
class Taxonomy:
    archetypes: tuple[Archetype, ...]
    ascendancies: dict[str, str]  # normalized ascendancy -> normalized class
    classes: tuple[str, ...]

    def get(self, archetype_id: str) -> Archetype | None:
        for a in self.archetypes:
            if a.id == archetype_id:
                return a
        return None

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(a.id for a in self.archetypes)


def norm(text: str) -> str:
    """Lowercase, punctuation to spaces, whitespace collapsed (same as kb.normalize_name)."""
    collapsed = re.sub(r"[^\w\s]+", " ", text.lower())
    return re.sub(r"\s+", " ", collapsed).strip()


def _contains(haystack: str, needle: str) -> bool:
    return bool(needle) and f" {needle} " in f" {haystack} "


@lru_cache(maxsize=1)
def load_taxonomy() -> Taxonomy:
    raw: dict[str, Any] = json.loads(TAXONOMY_PATH.read_text(encoding="utf-8"))
    archetypes = tuple(
        Archetype(
            id=str(a["id"]),
            name=str(a["name"]),
            description=str(a.get("description", "")),
            keywords=tuple(norm(k) for k in a.get("keywords", [])),
            mechanics=tuple(norm(m) for m in a.get("mechanics", [])),
        )
        for a in raw["archetypes"]
    )
    ids = [a.id for a in archetypes]
    if len(set(ids)) != len(ids) or OTHER in ids:
        raise ValueError("taxonomy archetype ids must be unique and not 'other'")
    return Taxonomy(
        archetypes=archetypes,
        ascendancies={norm(k): norm(v) for k, v in raw.get("ascendancies", {}).items()},
        classes=tuple(norm(c) for c in raw.get("classes", [])),
    )


# Archetypes that are party by definition (spec 2026-12-18 §7): extraction never flips them
# to 'service' automatically; only an admin can. leech-train, trial-carry, pinnacle-boss-carry
# and "other" follow the extraction.
PARTY_ARCHETYPES: frozenset[str] = frozenset(
    {"aurabot-carry-mapping", "duo-mapping", "campaign-coop", "party-currency-farming"}
    | {a.id for a in load_taxonomy().archetypes if a.id.endswith("-party")}
)


def archetype_ids() -> tuple[str, ...]:
    return load_taxonomy().ids


def valid_archetype(value: Any) -> str:
    """Archetype id for any LLM-provided value; unknown or invalid -> 'other'."""
    if isinstance(value, str):
        candidate = value.strip().lower().replace("_", "-").replace(" ", "-")
        if candidate in load_taxonomy().ids:
            return candidate
    return OTHER


def prompt_list() -> str:
    """One line per archetype for prompts."""
    return "\n".join(f"  {a.id}: {a.description}" for a in load_taxonomy().archetypes)


def _strip_character_terms(haystack: str) -> str:
    """Remove ascendancy/class names ("Abyssal Lich", "Witch") so they never match keywords."""
    tax = load_taxonomy()
    for term in sorted((*tax.ascendancies, *tax.classes), key=len, reverse=True):
        haystack = f" {haystack} ".replace(f" {term} ", " ").strip()
    return haystack


def classify_text(texts: list[str]) -> str:
    """Keyword archetype for names/aliases of a method; 'other' when nothing clearly hits.

    Score = total words of the matched keywords (longer phrases are more specific); ties go to
    the archetype listed first in the taxonomy.
    """
    haystack = _strip_character_terms(" | ".join(norm(t) for t in texts if t))
    best_id, best = OTHER, 0
    for a in load_taxonomy().archetypes:
        score = sum(len(k.split()) for k in a.keywords if _contains(haystack, k))
        if score > best:
            best_id, best = a.id, score
    return best_id


# --- builds -------------------------------------------------------------------------------


def _split_parts(value: str | None) -> list[str]:
    if not value:
        return []
    return [p for p in (norm(x) for x in re.split(r"[/,&+]|\band\b", value)) if p]


def primary_ascendancy(
    ascendancy: str | None, class_name: str | None, name: str | None = None
) -> str | None:
    """Best normalized ascendancy (else class) for a build, using fields then the name."""
    tax = load_taxonomy()
    parts = [*_split_parts(ascendancy), *_split_parts(class_name)]
    for p in parts:
        if p in tax.ascendancies:
            return p
    name_n = norm(name or "")
    for asc in sorted(tax.ascendancies, key=len, reverse=True):  # "abyssal lich" before "lich"
        if _contains(name_n, asc):
            return asc
    for p in parts:
        if p in tax.classes:
            return p
    for cls in tax.classes:
        if _contains(name_n, cls):
            return cls
    return None


_CULLER_HINTS = ("rarity", "cull", "culler", "culling", "raritybot")
_FLEX_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("banner", ("banner", "warcry")),
    ("curse", ("cursebot", "curse bot")),
    ("aurabot", ("aurabot", "aura bot")),
)


def refine_role(role: str | None, name: str | None) -> str:
    """Fix mislabeled roles: 'Rarity Bot' in the name makes a flex/support/aurabot a culler."""
    role = (role or "flex").lower()
    if role not in ("flex", "support", "aurabot"):
        return role
    name_n = norm(name or "")
    if any(_contains(name_n, h) for h in _CULLER_HINTS):
        return "culler"
    if role == "flex":
        for target, hints in _FLEX_HINTS:
            if any(_contains(name_n, h) for h in hints):
                return target
    return role


def build_key(
    role: str | None,
    ascendancy: str | None,
    class_name: str | None,
    main_skill: str | None,
    name: str | None = None,
) -> tuple[str, str] | None:
    """(cluster key, canonical name) of a build, or None when it cannot be keyed."""
    role = refine_role(role, name)
    asc = primary_ascendancy(ascendancy, class_name, name)
    if asc is None:
        return None
    title = asc.title()
    if role in SUPPORT_ROLES:
        return f"{role}|{asc}", f"{title} {_ROLE_LABEL[role]}"
    if role == "carry":
        skill = norm(main_skill or "")
        if not skill or main_skill is None:
            return None
        return f"carry|{asc}|{skill}", f"{title} {main_skill.strip()} carry"
    return None
