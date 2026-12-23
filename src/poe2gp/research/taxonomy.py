"""Canonical archetype taxonomy: clusters near-duplicate methods and builds into one entity.

Methods map to a fixed list of strategy archetypes (`seed/taxonomy.json`). Builds are keyed, not
listed: support roles by (role, ascendancy-or-class), carries by (ascendancy-or-class, main
skill). Everything here is pure (no DB, no network).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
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
    party_variant: str | None = None  # party version that wins when party words appear


@dataclass(frozen=True)
class Taxonomy:
    archetypes: tuple[Archetype, ...]
    ascendancies: dict[str, str]  # normalized ascendancy -> normalized class
    classes: tuple[str, ...]
    defining_uniques: tuple[str, ...] = ()  # uniques that define a build's identity (spec D1)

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
            party_variant=str(a["party_variant"]) if a.get("party_variant") else None,
        )
        for a in raw["archetypes"]
    )
    ids = [a.id for a in archetypes]
    if len(set(ids)) != len(ids) or OTHER in ids:
        raise ValueError("taxonomy archetype ids must be unique and not 'other'")
    unknown = [
        a.party_variant for a in archetypes if a.party_variant and a.party_variant not in ids
    ]
    if unknown:
        raise ValueError(f"taxonomy party_variant names an unknown archetype: {unknown}")
    return Taxonomy(
        archetypes=archetypes,
        ascendancies={norm(k): norm(v) for k, v in raw.get("ascendancies", {}).items()},
        classes=tuple(norm(c) for c in raw.get("classes", [])),
        defining_uniques=tuple(str(u) for u in raw.get("defining_uniques", [])),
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


def defining_uniques() -> tuple[str, ...]:
    """Unique items whose presence defines a build (spec D1); they join build keys/names."""
    return load_taxonomy().defining_uniques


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


PARTY_MARKERS: tuple[str, ...] = (
    "party",
    "group",
    "grouped",
    "duo",
    "trio",
    "multiplayer",
    "co op",
    "coop",
    "team",
    "2 man",
    "3 man",
    "4 man",
    "5 man",
    "6 man",
    "six man",
    "two man",
    "three man",
    "four man",
)


def _strip_character_terms(haystack: str) -> str:
    """Remove ascendancy/class names ("Abyssal Lich", "Witch") so they never match keywords."""
    tax = load_taxonomy()
    for term in sorted((*tax.ascendancies, *tax.classes), key=len, reverse=True):
        haystack = f" {haystack} ".replace(f" {term} ", " ").strip()
    return haystack


def classify_text(texts: list[str]) -> str:
    """Keyword archetype for names/aliases of a method; 'other' when nothing clearly hits.

    Score = total words of the matched keywords (longer phrases are more specific); ties go to
    the archetype listed first in the taxonomy. A general archetype with a `party_variant` hands
    over to it when the name carries a party marker ("Party ritual farming" -> ritual-party).
    """
    haystack = _strip_character_terms(" | ".join(norm(t) for t in texts if t))
    scores: dict[str, int] = {}
    for a in load_taxonomy().archetypes:
        score = sum(len(k.split()) for k in a.keywords if _contains(haystack, k))
        if score > 0:
            scores[a.id] = score  # dicts keep taxonomy order, so max() ties go to the first
    if not scores:
        return OTHER
    best_id = max(scores, key=lambda i: scores[i])
    variant = _party_variant(best_id, haystack)
    if variant is not None:
        return variant
    if best_id in _GENERAL_IDS and _says_party(haystack):
        # "Duo T16 mapping": a party archetype that also matched beats a general one
        party_hits = [i for i in scores if i not in _GENERAL_IDS]
        if party_hits:
            return max(party_hits, key=lambda i: scores[i])
    return best_id


#: General (not-party) farming archetypes: the ones that may hand over to a party variant.
_GENERAL_IDS: frozenset[str] = frozenset(
    {
        "castle-conquest",
        "citadel-farming",
        "high-tier-waystones",
        "ritual-farming",
        "expedition-farming",
        "essence-farming",
        "breach-farming",
        "delirium-farming",
        "abyss-farming",
        "gold-farming",
    }
)


def _says_party(haystack: str) -> bool:
    """A party marker and no "solo" ("solo or group", "no party needed" stay general)."""
    return not _contains(haystack, "solo") and any(_contains(haystack, m) for m in PARTY_MARKERS)


def _party_variant(archetype_id: str, haystack: str) -> str | None:
    """The archetype's party variant when the name says party, else None."""
    variant = load_taxonomy().get(archetype_id)
    if variant is None or variant.party_variant is None:
        return None
    return variant.party_variant if _says_party(haystack) else None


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
    *,
    key_items: Sequence[str] = (),
) -> tuple[str, str] | None:
    """(cluster key, canonical name) of a build, or None when it cannot be keyed.

    `key_items` are the build's key items: when one equals a defining unique under norm(),
    the unique is appended to the key and name (first match in taxonomy order wins), so builds
    built around different defining uniques never merge.
    """
    role = refine_role(role, name)
    asc = primary_ascendancy(ascendancy, class_name, name)
    if asc is None:
        return None
    title = asc.title()
    if role in SUPPORT_ROLES:
        return _with_defining_unique((f"{role}|{asc}", f"{title} {_ROLE_LABEL[role]}"), key_items)
    if role == "carry":
        skill = norm(main_skill or "")
        if not skill or main_skill is None:
            return None
        return _with_defining_unique(
            (f"carry|{asc}|{skill}", f"{title} {main_skill.strip()} carry"), key_items
        )
    return None


def _with_defining_unique(keyed: tuple[str, str], key_items: Sequence[str]) -> tuple[str, str]:
    normed = {norm(item) for item in key_items}
    for unique in defining_uniques():
        if norm(unique) in normed:
            key, name = keyed
            return f"{key}|{norm(unique)}", f"{name} ({unique})"
    return keyed
