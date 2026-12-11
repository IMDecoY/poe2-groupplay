"""Canonical PoE2 mechanic vocabulary and method data tidying (pure helpers + one DB step).

Extraction fills a method's ``mechanics`` with a mix of real mechanic names ("Ritual") and whole
sentences or facts ("464% item rarity"). `split_mechanics` keeps only canonical mechanic display
names for ``mechanics_json`` and moves everything else into the method's key facts (nothing is
dropped). `meme_reason` flags joke/challenge compositions conservatively.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from poe2gp import kb
from poe2gp.research import taxonomy

logger = logging.getLogger(__name__)

MAX_FACTS = 40  # key facts kept per method, first-seen order (newer beyond the cap are dropped)
SHORT_WORDS = 3  # a phrase this short that mentions a mechanic IS that mechanic ("Juiced Ritual")


@dataclass(frozen=True)
class Mechanic:
    id: str
    name: str
    aliases: tuple[str, ...]  # normalized, excluding the name
    strict: bool  # generic term: only counts as the whole (short) string, not as a mention
    pattern: re.Pattern[str]


def _compile(terms: list[str]) -> re.Pattern[str]:
    alts = "|".join(re.escape(t) for t in sorted(set(terms), key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{alts})(?:s|es)?(?!\w)")


@lru_cache(maxsize=1)
def load_mechanics() -> tuple[Mechanic, ...]:
    raw: dict[str, Any] = json.loads(taxonomy.TAXONOMY_PATH.read_text(encoding="utf-8"))
    out: list[Mechanic] = []
    for m in raw.get("mechanics", []):
        name = str(m["name"])
        aliases = tuple(taxonomy.norm(a) for a in m.get("aliases", []))
        out.append(
            Mechanic(
                id=str(m["id"]),
                name=name,
                aliases=aliases,
                strict=bool(m.get("strict", False)),
                pattern=_compile([taxonomy.norm(name), *aliases]),
            )
        )
    return tuple(out)


def mechanic_names() -> tuple[str, ...]:
    return tuple(m.name for m in load_mechanics())


def canonical_name(value: str) -> str | None:
    """Display name when ``value`` is exactly a canonical mechanic name or alias."""
    n = taxonomy.norm(value)
    for m in load_mechanics():
        full = m.pattern.fullmatch(n)
        if full is not None:
            return m.name
    return None


# "no Breach", "without Delirium", "avoid Abyss", "isn't worth it" must not tag the mechanic
_NEGATED = re.compile(
    r"\b(?:no|not|never|without|avoid\w*|skip\w*|cannot|except|instead of|\w+n t)\b"
)


def _find(text: str, *, include_strict: bool) -> list[Mechanic]:
    haystack = taxonomy._strip_character_terms(text)  # "Abyssal Lich" is not the Abyss
    hits: list[tuple[int, Mechanic]] = []
    for m in load_mechanics():
        if m.strict and not include_strict:
            continue
        found = m.pattern.search(haystack)
        if found is not None:
            hits.append((found.start(), m))
    return [m for _, m in sorted(hits, key=lambda t: t[0])]


def split_mechanics(values: list[str]) -> tuple[list[str], list[str]]:
    """(canonical mechanic display names, key facts) for raw extracted mechanic strings.

    * exactly a mechanic name/alias -> that mechanic;
    * a short phrase mentioning one ("Fully juiced Expeditions") -> the mechanic and also kept
      as a fact (the extra words carry information);
    * anything longer -> a fact; the non-generic mechanics it mentions are tagged as well.
    Order is first appearance; duplicates are dropped; no input string is lost.
    """
    direct: list[str] = []
    mentions: list[str] = []
    facts: list[str] = []
    seen_facts: set[str] = set()

    def add(target: list[str], value: str) -> None:
        if value.casefold() not in {v.casefold() for v in target}:
            target.append(value)

    for raw in values:
        text = " ".join(str(raw).split())
        if not text:
            continue
        n = taxonomy.norm(text)
        exact = canonical_name(text)
        if exact is not None:
            add(direct, exact)
            continue
        if _NEGATED.search(n):
            pass  # kept as a fact only
        elif len(n.split()) <= SHORT_WORDS:
            for m in _find(n, include_strict=True):
                add(direct, m.name)
        else:
            for m in _find(n, include_strict=False):
                add(mentions, m.name)
        key = kb.normalize_name(text)
        if key and key not in seen_facts:
            seen_facts.add(key)
            facts.append(text)
    mechanics = list(direct)
    for name in mentions:
        add(mechanics, name)
    return mechanics, facts


def name_mechanics(name: str) -> list[str]:
    """Mechanics a method name states outright ("Ritual party farming", "Duo mapping")."""
    return [m.name for m in _find(taxonomy.norm(name), include_strict=True)]


def merge_facts(existing: list[str], extra: list[str]) -> list[str]:
    """``merge_unique`` capped at MAX_FACTS (first-seen order wins)."""
    return merge_unique(existing, extra)[:MAX_FACTS]


def merge_unique(existing: list[str], extra: list[str]) -> list[str]:
    """``existing`` plus the entries of ``extra`` not already there (normalized compare)."""
    have = {kb.normalize_name(v) for v in existing}
    out = list(existing)
    for v in extra:
        k = kb.normalize_name(v)
        if k and k not in have:
            have.add(k)
            out.append(v)
    return out


# --- memes ---------------------------------------------------------------------------------

_STRONG = re.compile(
    r"\b(?:memes?|memey|jokes?|joking|shitposts?|lulz|troll(?:ing)? (?:build|party|comp)\w*)\b",
    re.IGNORECASE,
)
_WEAK = re.compile(
    r"\b(?:just for fun|for fun|for the fun|for laughs|novelty"
    r"|challenge (?:run|party|composition|build|comp)s?)\b",
    re.IGNORECASE,
)


# a fact that opens with a label: "Meme six-character party composition" (the extractor's own
# classification of the method, so it counts as two statements)
_LABEL = re.compile(
    r"^\s*(?:meme|joke|troll)\s+(?:[\w-]+\s+){0,3}(?:composition|party|build|comp|team|setup|stack)\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(
    r"\b(?:no|not|isn'?t|wasn'?t|aren'?t|never|started as|used to be|more than a|no longer)\b",
    re.IGNORECASE,
)


def _meme_facts(strings: list[str]) -> int:
    """Score of distinct non-negated strings with a strong meme word (a label counts double)."""
    score = 0
    for s in strings:
        if _NEGATION.search(s):
            continue
        if _LABEL.search(s):
            score += 2
        elif _STRONG.search(s):
            score += 1
    return score


def meme_reason(name: str, mechanics: list[str], facts: list[str]) -> str | None:
    """Why a method is a joke/challenge composition (auto-reject), or None.

    Conservative: rejects only when the method NAME says meme/joke/challenge ("for fun"), or at
    least two distinct non-negated facts clearly say meme/joke ("This is no joke" and "started
    as a meme" do not count). Anything weaker is only a `meme_candidate`.
    """
    in_name = _STRONG.search(name) or _WEAK.search(name)
    if in_name and not _NEGATION.search(name):
        return f"{in_name.group(0)!r} in the name"
    strings = list(dict.fromkeys([*mechanics, *facts]))
    if _meme_facts(strings) >= 2:
        hit = next(
            s
            for s in strings
            if (_LABEL.search(s) or _STRONG.search(s)) and not _NEGATION.search(s)
        )
        return f"meme/joke stated in the facts, e.g. {hit[:60]!r}"
    return None


def meme_candidate(name: str, mechanics: list[str], facts: list[str]) -> str | None:
    """A weaker meme hint that does not reject (listed for the admin to review)."""
    for s in [name, *mechanics, *facts]:
        found = _STRONG.search(s) or _WEAK.search(s)
        if found:
            return f"{found.group(0)!r} in {s[:60]!r}"
    return None


# --- tidy ----------------------------------------------------------------------------------


@dataclass
class TidyReport:
    methods: int = 0
    mechanics_canonicalised: int = 0  # raw strings that became/merged into a canonical name
    facts_moved: int = 0
    methods_changed: int = 0
    rejected: list[tuple[int, str, str]] = field(default_factory=list)
    candidates: list[tuple[int, str, str]] = field(default_factory=list)  # hints, not rejected


def tidy_methods(conn: sqlite3.Connection) -> TidyReport:
    """Canonicalise every method's mechanics, move facts out, reject meme methods (idempotent).

    Caller wraps this in a transaction. Locked rows and rows not made by research/carry are
    skipped entirely.
    """
    report = TidyReport()
    rows = conn.execute(
        "SELECT id, name, status, locked, created_by, mechanics_json, facts_json "
        "FROM farm_methods ORDER BY id"
    ).fetchall()
    for row in rows:
        if row["locked"] or row["created_by"] not in ("research", "carry"):
            continue
        report.methods += 1
        raw = [str(x) for x in json.loads(row["mechanics_json"] or "[]")]
        old_facts = [str(x) for x in json.loads(row["facts_json"] or "[]")]
        mechanics, new_facts = split_mechanics(raw)
        mechanics = merge_unique(mechanics, name_mechanics(row["name"]))
        facts = merge_facts(old_facts, new_facts)
        updates: dict[str, Any] = {}
        if mechanics != raw:
            updates["mechanics_json"] = mechanics
            report.mechanics_canonicalised += sum(
                1 for r in raw if canonical_name(r) not in (None, r)
            )
        if facts != old_facts:
            updates["facts_json"] = facts
            report.facts_moved += len(facts) - len(old_facts)
        reason = meme_reason(row["name"], raw, [*old_facts, *new_facts])
        if reason and row["status"] != "rejected":
            updates["status"] = "rejected"
            report.rejected.append((int(row["id"]), str(row["name"]), reason))
        elif row["status"] != "rejected":
            hint = meme_candidate(row["name"], raw, [*old_facts, *new_facts])
            if hint:
                report.candidates.append((int(row["id"]), str(row["name"]), hint))
        if updates:
            report.methods_changed += 1
            kb.update_method(conn, int(row["id"]), **updates)
    logger.info(
        "tidy-methods: %d methods, %d changed, %d facts moved, %d rejected",
        report.methods,
        report.methods_changed,
        report.facts_moved,
        len(report.rejected),
    )
    return report
