"""Stage 5: merge extracted items into the knowledge base (dedupe, locks, contradictions)."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any, Protocol

from pydantic import BaseModel

from poe2gp import kb
from poe2gp.links import pob_link
from poe2gp.research import cluster, taxonomy
from poe2gp.research import mechanics as mech_vocab
from poe2gp.research.errors import LlmError
from poe2gp.research.extract import ExtractedItem
from poe2gp.research.score import parse_ts, to_iso

logger = logging.getLogger(__name__)

SAME_THRESHOLD = 0.88
ADJUDICATE_MIN = 0.75
FACT_TOPIC_THRESHOLD = 0.88
FACT_AGREE_THRESHOLD = 0.85
VERIFIED = 0.99
MIN_SOURCES_VERIFIED = 2
_NEGATION = re.compile(
    r"\b(?:not|no|never|cannot|without|neither|nor|doesn t|don t|isn t|aren t|won t|can t|"
    r"does not|do not)\b|n't",
    re.IGNORECASE,
)
_VERSION = re.compile(r"\d+\.\d+")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _norm_text(value: str) -> str:
    """Lower-cased with non-alphanumerics stripped (for league name/slug matching)."""
    return _NON_ALNUM.sub("", str(value or "").lower())


def _tokens(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", str(value or "").lower())


def _names_league(text: str, name: str, slug: str) -> bool:
    """True when `text` names the league by whole words, not as a substring of a word.

    Matches the name's words as a contiguous run ("Conquerors of Wraeclast"), the slug as
    one token, or the slug spelled as a contiguous run of words ("conquerors of wraeclast"
    for slug "conquerorsofwraeclast"). "Standard" must not match "nonstandard".
    """
    words = _tokens(text)
    if not words:
        return False
    targets = [t for t in (_tokens(name), _tokens(slug)) if t]
    for target in targets:
        n = len(target)
        if any(words[i : i + n] == target for i in range(len(words) - n + 1)):
            return True
    flat = _norm_text(slug) or _norm_text(name)
    if flat:
        for i in range(len(words)):
            run = ""
            for w in words[i:]:
                run += w
                if run == flat:
                    return True
                if len(run) >= len(flat) or not flat.startswith(run):
                    break
    return False


_TYPE_ORDER = {"build": 0, "method": 1, "mechanic": 2}

_SAME_SYSTEM = (
    "You decide whether two names refer to the SAME thing in Path of Exile 2 group play "
    "(farm method or character build). Names that differ in a distinguishing word (class, "
    "ascendancy, mechanic, role, party size) are different things. "
    'Reply with ONE JSON object: {"same": true} or {"same": false}.'
)
_CONTRADICT_SYSTEM = (
    "Two statements about the same Path of Exile 2 game mechanic come from different sources. "
    "Decide whether they CONTRADICT each other (cannot both be true). Different aspects or "
    "extra detail are not contradictions. "
    'Reply with ONE JSON object: {"contradict": true} or {"contradict": false}.'
)


class SameAnswer(BaseModel):
    same: bool


class ContradictAnswer(BaseModel):
    contradict: bool


class _ChatJson(Protocol):
    def chat_json(self, system: str, user: str, model_cls: type[Any], **kwargs: Any) -> Any: ...


@dataclass
class MergeStats:
    items: int = 0
    claims: int = 0
    new: dict[str, set[int]] = field(default_factory=dict)
    updated: dict[str, set[int]] = field(default_factory=dict)

    def mark(self, entity_type: str, entity_id: int, created: bool) -> None:
        (self.new if created else self.updated).setdefault(entity_type, set()).add(entity_id)

    def absorb(self, other: MergeStats) -> None:
        self.items += other.items
        self.claims += other.claims
        for src, dst in ((other.new, self.new), (other.updated, self.updated)):
            for typ, ids in src.items():
                dst.setdefault(typ, set()).update(ids)


def similarity(a: str, b: str) -> float:
    """Best SequenceMatcher ratio of two names, also tried with the words sorted."""
    na, nb = kb.normalize_name(a), kb.normalize_name(b)
    if not na or not nb:
        return 0.0
    direct = SequenceMatcher(None, na, nb).ratio()
    sorted_ = SequenceMatcher(None, " ".join(sorted(na.split())), " ".join(sorted(nb.split())))
    return max(direct, sorted_.ratio())


def _has_negation(text: str) -> bool:
    return (
        _NEGATION.search(text) is not None or _NEGATION.search(kb.normalize_name(text)) is not None
    )


def statements_agree(a: str, b: str) -> bool:
    if kb.normalize_name(a) == kb.normalize_name(b):
        return True
    return similarity(a, b) >= FACT_AGREE_THRESHOLD and _has_negation(a) == _has_negation(b)


def _norm_names(values: Sequence[str]) -> set[str]:
    return {kb.normalize_name(v) for v in values}


def _clean(values: Sequence[str] | None) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for v in values or ():
        key = kb.normalize_name(v)
        if v.strip() and key and key not in seen:
            seen.add(key)
            out.append(v.strip())
    return out


# --- setup details (tablets, maps, rates) -------------------------------------------------

_NUM = r"(\d+(?:[.,]\d+)?)"
_DIV_RATE = re.compile(
    rf"(?<![\w.]){_NUM}(?:\s*[-\u2013]\s*{_NUM})?\s*(?:divs?|divines?)\s*"
    r"(?:/|per|an?|every)\s*(?:h|hr|hrs|hour|hours)\b",
    re.IGNORECASE,
)
_PER_MAP = re.compile(
    r"(?:/|\bper\b|\ban?\b|\bevery\b)\s*(?:\d+\s*)?(?:maps?|runs?)\b", re.IGNORECASE
)
MAX_DIV_PER_HOUR = 1000.0
_ITEM_KINDS = (("tablet", "tablets"), ("map", "map_types"), ("waystone_mod", "waystone_mods"))


def _number(raw: str) -> float:
    return float(raw.replace(",", "."))


def _participation(value: object) -> str:
    """Normalize an extracted participation to 'party'/'service' (anything else -> 'party')."""
    if isinstance(value, str) and value.strip().lower() == "service":
        return "service"
    return "party"


def parse_div_per_hour(text: str | None) -> float | None:
    """Divines per hour from a clear rate in a profit claim ("12 div/h", "~30 divines per
    hour", "10 div an hour", "10-15 div/h" -> midpoint); None when absent or ambiguous
    (per map / per N maps, or several different rates)."""
    if not text or _PER_MAP.search(text):
        return None
    rates: set[float] = set()
    for m in _DIV_RATE.finditer(text):
        lo = _number(m.group(1))
        hi = _number(m.group(2)) if m.group(2) else lo
        if hi < lo:
            return None
        rates.add(round((lo + hi) / 2, 2))
    if len(rates) != 1:
        return None
    value = next(iter(rates))
    return value if 0 < value <= MAX_DIV_PER_HOUR else None


@lru_cache(maxsize=1)
def _catalog() -> Any:
    """The bundled item catalog, or None when unavailable (names then stay as written)."""
    try:
        from poe2gp.research.catalog import load_catalog

        return load_catalog()
    except Exception as exc:  # noqa: BLE001 - a missing catalog must never break a merge
        logger.warning("item catalog unavailable: %s", exc)
        return None


def canonical_item_name(kind: str, name: str) -> str:
    """Catalog's exact name for tablets and maps, else the cleaned name as written."""
    name = " ".join(name.split())
    if kind not in ("tablet", "map"):
        return name
    catalog = _catalog()
    if catalog is None:
        return name
    try:
        hit = catalog.lookup(name, kind=kind)
    except Exception as exc:  # noqa: BLE001
        logger.debug("catalog lookup failed for %r: %s", name, exc)
        return name
    return str(hit.name) if hit is not None else name


# Waystone tiers written into map types: "T16", "t 15", "tier 16", "T15+",
# "tier 14-16", "T16 waystones", "waystone tier 15".
_TIER_RE = re.compile(
    r"^(?:waystones?\s+)?(?:tier\s+)?t?\s*(\d+)"
    r"(?:\s*[-–]\s*t?\s*(\d+))?"
    r"\s*(\+?)\s*(?:waystones?)?$",
    re.IGNORECASE,
)


def _catalog_name(name: str, kind: str) -> str | None:
    """The catalog's exact name for ``name`` under ``kind``, or None (missing catalog too)."""
    catalog = _catalog()
    if catalog is None:
        return None
    try:
        hit = catalog.lookup(name, kind=kind)
    except Exception as exc:  # noqa: BLE001
        logger.debug("catalog lookup failed for %r: %s", name, exc)
        return None
    return str(hit.name) if hit is not None else None


def classify_setup_item(kind: str, name: str) -> tuple[str, str] | None:
    """The (kind, canonical name) to store for a method setup item; None when empty.

    Map types split three ways: a catalog map stays kind 'map' (canonical name),
    a waystone tier becomes kind 'waystone_tier' ("Tier 16" / "Tier 15+" /
    "Tier 14–16"), anything else becomes kind 'other' (cleaned name). Tablets get
    the catalog name when known (kinds tablet or unique), else stay as written.
    """
    cleaned = " ".join(name.split())
    if not cleaned:
        return None
    if kind == "map":
        tier = _TIER_RE.match(cleaned)
        if tier is not None:
            low, high, plus = tier.group(1), tier.group(2), tier.group(3)
            label = f"Tier {low}–{high}" if high else f"Tier {low}{plus}"
            return ("waystone_tier", label)
        canonical = _catalog_name(cleaned, "map")
        return ("map", canonical) if canonical is not None else ("other", cleaned)
    if kind == "tablet":
        for catalog_kind in ("tablet", "unique"):
            canonical = _catalog_name(cleaned, catalog_kind)
            if canonical is not None:
                return ("tablet", canonical)
        return ("tablet", cleaned)
    return (kind, cleaned)


def _spec_count(value: object) -> int | None:
    ok = isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 20
    return int(value) if ok else None  # type: ignore[arg-type]


def _spec_mods(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    mods = [" ".join(m.split())[:120] for m in value if isinstance(m, str) and m.strip()]
    return kb.union_mods([], mods, 8)


def _tablet_spec(entry: object) -> dict[str, Any] | None:
    """A tablet claim entry (plain name or {name, count, mods, note}) as a spec, else None."""
    if isinstance(entry, str):
        entry = {"name": entry}
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
        return None
    note = entry.get("note")
    return {
        "name": entry["name"],
        "count": _spec_count(entry.get("count")),
        "mods": _spec_mods(entry.get("mods")),
        "note": " ".join(note.split())[:200] if isinstance(note, str) and note.strip() else None,
    }


def _setup_specs(kind: str, raw: object) -> list[dict[str, Any]]:
    """Classified setup items of one claim field, as insertable dicts (kind, name, priority,
    source, count, mods, note); entries that classify to nothing are skipped."""
    entries = raw if isinstance(raw, list) else []
    out: list[dict[str, Any]] = []
    for entry in entries:
        spec = _tablet_spec(entry)
        classified = classify_setup_item(kind, spec["name"]) if spec else None
        if spec is None or classified is None:
            continue
        item_kind, name = classified
        out.append({**spec, "kind": item_kind, "name": name, "priority": "core",
                    "source": "research"})  # fmt: skip
    return out


class Merger:
    """Merges extracted items of one league into the KB (call inside a transaction)."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        league_id: int,
        run_id: int | None,
        llm: _ChatJson | None = None,
        *,
        now: str,
        call_gate: Callable[[], bool] | None = None,
        on_call: Callable[[], None] | None = None,
        after_league: datetime | None = None,
        before_league: datetime | None = None,
    ) -> None:
        self.conn = conn
        self.league_id = league_id
        self.run_id = run_id
        self.llm = llm
        self.now = now
        self._gate = call_gate
        self._on_call = on_call
        self._after_league = after_league
        self._before_league = before_league
        self._league_info: tuple[str, str, str | None] | None = None  # cached (name, slug, patch)
        self.llm_calls = 0

    def _confirms_current_league(self, league_or_patch: str) -> bool:
        """True when a claim's league_or_patch names this league (name/slug) or its patch.

        The name/slug check runs on normalized text (lower-cased, non-alphanumerics stripped);
        the patch check matches the league's major.minor as a whole version token, so patch
        "1.0" does not match "11.05" or "0.1.0x". Hotfix versions of the same patch
        ("1.0.2") do match on purpose: they are the same league.
        """
        if self._league_info is None:
            row = self.conn.execute(
                "SELECT name, slug, patch FROM leagues WHERE id = ?", (self.league_id,)
            ).fetchone()
            self._league_info = (
                (row["name"], row["slug"], row["patch"]) if row is not None else ("", "", None)
            )
        name, slug, patch = self._league_info
        if _names_league(league_or_patch, name, slug):
            return True
        if patch:
            m = re.search(r"(\d+)\.(\d+)", str(patch))
            if m and re.search(rf"(?<![\d.]){m.group(1)}\.{m.group(2)}(?![\d])", league_or_patch):
                return True
        return False

    # --- LLM helpers (tiny yes/no calls; any failure means "no") ------------------------

    def _ask(self, system: str, user: str, model_cls: type[BaseModel], field_name: str) -> bool:
        if self.llm is None or (self._gate is not None and not self._gate()):
            return False
        self.llm_calls += 1
        if self._on_call is not None:
            self._on_call()
        try:
            answer = self.llm.chat_json(system, user, model_cls, max_tokens=800, reasoning="low")
        except LlmError as exc:
            logger.warning("adjudication call failed, defaulting to 'no': %s", exc)
            return False
        return bool(getattr(answer, field_name, False))

    def _same(self, entity_type: str, candidate: str, name: str, quote: str) -> bool:
        user = (
            f"Type: {entity_type}\nName A: {candidate}\nName B: {name}\n"
            f"Context for B: {quote[:300]}"
        )
        return self._ask(_SAME_SYSTEM, user, SameAnswer, "same")

    # --- matching ----------------------------------------------------------------------

    def match(self, entity_type: str, names: Sequence[str], quote: str = "") -> int | None:
        """Existing entity id for these names: alias hit, ratio >= .88, or LLM-adjudicated."""
        for n in names:
            hit = kb.find_by_alias(self.conn, self.league_id, entity_type, n)
            if hit is not None:
                return hit
        best_id, best_cand, best_n, best = None, "", names[0], 0.0
        for eid, ename, aliases in kb.entity_names(self.conn, self.league_id, entity_type):
            for n in names:
                for cand in (ename, *aliases):
                    r = similarity(n, cand)
                    if r > best:
                        best_id, best_cand, best_n, best = eid, cand, n, r
        if best_id is None or best < ADJUDICATE_MIN:
            return None
        if best >= SAME_THRESHOLD:
            return best_id
        return best_id if self._same(entity_type, best_cand, best_n, quote) else None

    def _first_seen(self, published_at: str | None) -> str:
        dt = parse_ts(published_at)
        return to_iso(dt) if dt else self.now

    def _claim(
        self, item: ExtractedItem, entity_id: int, source_id: int, published_at: str | None
    ) -> bool:
        dup = self.conn.execute(
            "SELECT 1 FROM claims WHERE source_id = ? AND entity_type = ? AND entity_id = ? "
            "AND quote IS ?",
            (source_id, item.entity_type, entity_id, item.quote[:500]),
        ).fetchone()
        if dup is not None:
            return False
        data = dict(item.data)
        if item.league_or_patch:
            data["league_or_patch"] = item.league_or_patch
        pub = parse_ts(published_at)
        if self._after_league is not None and pub is not None and pub > self._after_league:
            data["after_league"] = True  # kept for the record, ignored by scoring/backtest
        if self._before_league is not None and pub is not None and pub < self._before_league:
            if item.league_or_patch and self._confirms_current_league(item.league_or_patch):
                # pre-league, but its own league_or_patch names this league (D3): counts at
                # half weight instead of being excluded
                data["before_league_confirmed"] = True
            else:
                data["before_league"] = True  # older content, shown separately
        kb.add_claim(
            self.conn,
            source_id=source_id,
            league_id=self.league_id,
            entity_type=item.entity_type,
            entity_id=entity_id,
            quote=item.quote,
            quote_verified=item.quote_verified,
            data=data,
            run_id=self.run_id,
            published_at=to_iso(parse_ts(published_at)) if parse_ts(published_at) else None,
        )
        return True

    # --- public entry ------------------------------------------------------------------

    def merge_document(
        self, items: Sequence[ExtractedItem], source_id: int, published_at: str | None
    ) -> MergeStats:
        """Merge all items of one document (builds first so method roles can link to them)."""
        stats = MergeStats()
        for item in sorted(items, key=lambda i: _TYPE_ORDER[i.entity_type]):
            if item.entity_type == "build":
                eid, created = self._merge_build(item, source_id, published_at)
            elif item.entity_type == "method":
                eid, created = self._merge_method(item, source_id, published_at)
            else:
                eid, created = self._merge_mechanic(item, source_id, published_at)
            stats.items += 1
            stats.mark(item.entity_type, eid, created)
            if self._claim(item, eid, source_id, published_at):
                stats.claims += 1
            if item.entity_type == "mechanic":
                self._maybe_verify(eid)
        # a build created later in this document may satisfy earlier role hints
        self.relink_roles()
        return stats

    # --- builds ------------------------------------------------------------------------

    def _merge_build(
        self, item: ExtractedItem, source_id: int, published_at: str | None
    ) -> tuple[int, bool]:
        d = item.data
        skills = _clean(d.get("key_skills"))
        items = _clean(d.get("key_items"))
        main_skill = (d.get("main_skill") or "").strip() or None
        if main_skill and kb.normalize_name(main_skill) not in _norm_names(skills):
            skills = [main_skill, *skills]
        keyed = taxonomy.build_key(
            d.get("role"),
            d.get("ascendancy"),
            d.get("class_name"),
            main_skill,
            item.name,
            key_items=items,
        )
        created_canonical = False
        if keyed is not None:
            existing, created_canonical = cluster.canonical_build(
                self.conn,
                self.league_id,
                keyed[0],
                keyed[1],
                names=[item.name],
                fields={
                    "class_name": d.get("class_name"),
                    "ascendancy": d.get("ascendancy"),
                    "role": taxonomy.refine_role(d.get("role"), item.name),
                    "summary": d.get("party_notes"),
                },
                first_seen=self._first_seen(published_at),
            )
        else:
            existing = self.match("build", [item.name], item.quote)
        if existing is not None and created_canonical:
            kb.add_alias(self.conn, self.league_id, "build", existing, item.name)
            self._set_build_children(existing, skills, items)
            self._fill_build_extras(existing, d)
            self._merge_character_urls(existing, d)
            return existing, True
        if existing is None:
            fields: dict[str, Any] = {
                "name": item.name,
                "class_name": d.get("class_name"),
                "ascendancy": d.get("ascendancy"),
                "role": d.get("role") or "flex",
                "summary": d.get("party_notes"),
                "status": "active",
                "created_by": "research",
                "first_seen_at": self._first_seen(published_at),
                "last_seen_at": self._first_seen(published_at),
            }
            bid = kb.create_build(self.conn, self.league_id, **fields)
            kb.add_alias(self.conn, self.league_id, "build", bid, item.name)
            self._set_build_children(bid, skills, items)
            self._fill_build_extras(bid, d)
            self._merge_character_urls(bid, d)
            return bid, True
        kb.add_alias(self.conn, self.league_id, "build", existing, item.name)
        row = kb.get_build(self.conn, existing)
        assert row is not None
        if not row["locked"]:
            updates: dict[str, Any] = {}
            for col, val in (
                ("class_name", d.get("class_name")),
                ("ascendancy", d.get("ascendancy")),
                ("summary", d.get("party_notes")),
            ):
                if val and not row[col]:
                    updates[col] = val
            new_role = taxonomy.refine_role(d.get("role"), item.name)
            if row["role"] == "flex" and new_role != "flex":
                updates["role"] = new_role
            first = self._earlier(row["first_seen_at"], published_at)
            if first:
                updates["first_seen_at"] = first
            if updates:
                kb.update_build(self.conn, existing, **updates)
            self._set_build_children(existing, skills, items, row)
            self._fill_build_extras(existing, d)
        self._merge_character_urls(existing, d)
        return existing, False

    def _fill_build_extras(self, build_id: int, d: dict[str, Any]) -> None:
        """Playstyle, budget tier, party size and PoB link: fill empty fields only, never an
        admin-locked build."""
        row = self.conn.execute(
            "SELECT locked, playstyle, budget_tier, party_size_min, party_size_max, pob_url "
            "FROM builds WHERE id = ?",
            (build_id,),
        ).fetchone()
        if row is None or row["locked"]:
            return
        lo, hi = d.get("party_size_min"), d.get("party_size_max")
        if lo and hi and lo > hi:
            lo, hi = hi, lo
        pob = d.get("pob_url")
        candidates = {
            "playstyle": d.get("playstyle"),
            "budget_tier": d.get("budget_tier"),
            "party_size_min": lo,
            "party_size_max": hi,
            "pob_url": pob if isinstance(pob, str) and pob_link(pob) else None,
        }
        updates = {k: v for k, v in candidates.items() if v and not row[k]}
        if updates:
            kb.update_build(self.conn, build_id, **updates)

    def _merge_character_urls(self, build_id: int, d: dict[str, Any]) -> None:
        """Union the extraction's character_urls into builds.character_urls_json (kb helper)."""
        urls = d.get("character_urls")
        if isinstance(urls, list) and urls:
            kb.add_character_urls(self.conn, build_id, urls)

    def _set_build_children(
        self,
        build_id: int,
        skills: list[str],
        items: list[str],
        row: dict[str, Any] | None = None,
    ) -> None:
        # pob-origin rows do not count as present: a text skill upgrades them (add_build_skills)
        old_skills = [
            {k: s[k] for k in kb.SKILL_FIELDS}
            for s in (row["skills"] if row else [])
            if s.get("origin", "text") != "pob"
        ]
        old_items = [{k: i[k] for k in kb.ITEM_FIELDS} for i in (row["items"] if row else [])]
        have_s = {kb.normalize_name(s["skill_name"]) for s in old_skills}
        have_i = {kb.normalize_name(i["item_name"]) for i in old_items}
        new_s = [{"skill_name": s} for s in skills if kb.normalize_name(s) not in have_s]
        new_i = [
            {"item_name": i, "kind": "unique", "priority": "core"}
            for i in items
            if kb.normalize_name(i) not in have_i
        ]
        if new_s:  # insert only: rewriting rows would cascade-delete character_gear
            kb.add_build_skills(self.conn, build_id, new_s, origin="text")
        if new_i:
            kb.add_build_items(self.conn, build_id, new_i)

    @staticmethod
    def _earlier(current: str | None, published_at: str | None) -> str | None:
        pub = parse_ts(published_at)
        cur = parse_ts(current)
        if pub is None or (cur is not None and cur <= pub):
            return None
        return to_iso(pub)

    # --- methods -----------------------------------------------------------------------

    def _merge_method(
        self, item: ExtractedItem, source_id: int, published_at: str | None
    ) -> tuple[int, bool]:
        d = item.data
        names = [item.name, *_clean(d.get("aliases"))]
        mechanics, facts = mech_vocab.split_mechanics(
            [*_clean(d.get("mechanics")), *_clean(d.get("key_facts"))]
        )
        facts = facts[: mech_vocab.MAX_FACTS]
        mechanics = mech_vocab.merge_unique(mechanics, mech_vocab.name_mechanics(item.name))
        lo, hi = d.get("party_size_min"), d.get("party_size_max")
        if lo and hi and lo > hi:
            lo, hi = hi, lo
        archetype = taxonomy.valid_archetype(d.get("archetype"))
        if archetype == taxonomy.OTHER:
            archetype = taxonomy.classify_text(names)
        d["archetype"] = archetype
        canonical = archetype != taxonomy.OTHER
        created_canonical = False
        if canonical:
            existing, created_canonical = cluster.canonical_method(
                self.conn,
                self.league_id,
                archetype,
                first_seen=self._first_seen(published_at),
                names=names,
            )
        else:
            existing = self.match("method", names, item.quote)
        if existing is None:
            mid = kb.create_method(
                self.conn,
                self.league_id,
                name=item.name,
                mechanics_json=mechanics,
                facts_json=facts,
                summary=item.quote if item.quote_verified >= 0.5 else None,
                atlas_setup=d.get("atlas_setup"),
                party_size_min=lo,
                party_size_max=hi,
                profit_claim=d.get("profit_claim"),
                status="active",
                created_by="research",
                first_seen_at=self._first_seen(published_at),
                last_seen_at=self._first_seen(published_at),
                participation=_participation(d.get("participation")),
            )
            created = True
        else:
            mid, created = existing, created_canonical
        for n in names:
            kb.add_alias(self.conn, self.league_id, "method", mid, n)
        row = kb.get_method(self.conn, mid)
        assert row is not None
        if not row["locked"] and row["participation"] != "service":
            extracted = _participation(d.get("participation"))
            # party-by-definition archetypes never auto-flip to service (admin can still set it)
            stored_key = cluster.cluster_key_of(self.conn, "method", mid) or ""
            party_by_def = (canonical and archetype in taxonomy.PARTY_ARCHETYPES) or (
                stored_key.startswith("archetype|")
                and stored_key[len("archetype|") :] in taxonomy.PARTY_ARCHETYPES
            )
            if (extracted == "service" and not party_by_def) or (
                extracted == "party" and not row["participation"]
            ):
                kb.update_method(self.conn, mid, participation=extracted)
                row = kb.get_method(self.conn, mid)
                assert row is not None
        if (canonical or not created) and not row["locked"]:
            updates: dict[str, Any] = {}
            for col, val in (
                ("atlas_setup", d.get("atlas_setup")),
                ("profit_claim", d.get("profit_claim")),
                ("summary", item.quote if item.quote_verified >= 0.5 else None),
            ):
                if val and not row[col]:
                    updates[col] = val
            if canonical:  # a cluster spans party sizes: widen instead of first-wins
                if lo and (not row["party_size_min"] or lo < row["party_size_min"]):
                    updates["party_size_min"] = lo
                if hi and (not row["party_size_max"] or hi > row["party_size_max"]):
                    updates["party_size_max"] = hi
            else:
                for col, val in (("party_size_min", lo), ("party_size_max", hi)):
                    if val and not row[col]:
                        updates[col] = val
            have = {kb.normalize_name(m) for m in row["mechanics"]}
            extra = [m for m in mechanics if kb.normalize_name(m) not in have]
            if extra:
                updates["mechanics_json"] = [*row["mechanics"], *extra]
            more_facts = mech_vocab.merge_facts(row["facts"], facts)
            if more_facts != row["facts"]:
                updates["facts_json"] = more_facts
            first = self._earlier(row["first_seen_at"], published_at)
            if first:
                updates["first_seen_at"] = first
            if updates:
                kb.update_method(self.conn, mid, **updates)
        if not row["locked"]:
            self._merge_roles(mid, row["roles"], d.get("roles") or [])
            self._merge_method_setup(mid, d)
        return mid, created

    def _merge_method_setup(self, method_id: int, d: dict[str, Any]) -> None:
        """Add-only tablets / map types / waystone mods (tablets with count, mods and note;
        an existing tablet gains a missing count / note and unions mods), and
        est_div_per_hour from a clear rate."""
        rows = {
            (r["kind"], kb.normalize_name(r["name"])): r
            for r in kb.get_method_items(self.conn, method_id)
        }
        new: list[dict[str, Any]] = []
        for kind, key in _ITEM_KINDS:
            for spec in _setup_specs(kind, d.get(key)):
                sig = (spec["kind"], kb.normalize_name(spec["name"]))
                if not sig[1]:
                    continue
                row = rows.get(sig)
                if row is None:
                    rows[sig] = spec
                    new.append(spec)
                else:
                    self._apply_details(row, kb.item_detail_changes(row, spec))
        if new:
            kb.add_method_items(self.conn, method_id, new)
        row = self.conn.execute(
            "SELECT profit_claim, est_div_per_hour FROM farm_methods WHERE id = ?", (method_id,)
        ).fetchone()
        if row is not None and row["est_div_per_hour"] is None:
            rate = parse_div_per_hour(row["profit_claim"])
            if rate is not None:
                kb.update_method(self.conn, method_id, est_div_per_hour=rate)

    def _apply_details(self, row: dict[str, Any], changes: dict[str, Any]) -> None:
        """Apply count / mods / note changes to a row (in memory; stored rows also in the DB)."""
        if not changes:
            return
        if "id" in row:
            kb.update_method_item_details(self.conn, row["id"], **changes)
        row.update(changes)

    def _find_build(self, hint: str | None) -> int | None:
        if not hint or not kb.normalize_name(hint):
            return None
        hit = kb.find_by_alias(self.conn, self.league_id, "build", hint)
        if hit is not None:
            return hit
        best_id, best = None, 0.0
        for bid, name, aliases in kb.entity_names(self.conn, self.league_id, "build"):
            for cand in (name, *aliases):
                r = similarity(hint, cand)
                if r > best:
                    best_id, best = bid, r
        return best_id if best >= SAME_THRESHOLD else None

    def _merge_roles(
        self, method_id: int, current: list[dict[str, Any]], specs: Sequence[dict[str, Any]]
    ) -> None:
        rows = [{k: r[k] for k in kb.ROLE_FIELDS} for r in current]
        changed = False
        for spec in specs:
            role = spec.get("role") or "flex"
            hint = (spec.get("build_hint") or "").strip() or None
            count = int(spec.get("count") or 1)
            target = next(
                (
                    r
                    for r in rows
                    if r["role"] == role
                    and (
                        hint is None
                        or kb.normalize_name(r["build_hint"] or "") == kb.normalize_name(hint)
                    )
                ),
                None,
            )
            if target is None:
                rows.append(
                    {
                        "role": role,
                        "count": count,
                        "build_hint": hint,
                        "build_id": self._find_build(hint),
                        "note": None,
                    }
                )
                changed = True
            elif count > target["count"]:
                target["count"] = count
                changed = True
        if changed:
            kb.set_method_roles(self.conn, method_id, rows)

    def relink_roles(self) -> int:
        """Point role rows with a build_hint but no build_id at matching builds of the league."""
        rows = self.conn.execute(
            """
            SELECT r.id, r.build_hint FROM method_roles r
            JOIN farm_methods m ON m.id = r.method_id
            WHERE m.league_id = ? AND m.locked = 0 AND r.build_id IS NULL
              AND r.build_hint IS NOT NULL
            """,
            (self.league_id,),
        ).fetchall()
        linked = 0
        for r in rows:
            bid = self._find_build(r["build_hint"])
            if bid is not None:
                self.conn.execute(
                    "UPDATE method_roles SET build_id = ? WHERE id = ?", (bid, r["id"])
                )
                linked += 1
        return linked

    # --- mechanics ---------------------------------------------------------------------

    def _verified_other_source(self, fact_id: int, source_id: int) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM claims WHERE entity_type = 'mechanic' AND entity_id = ? "
                "AND quote_verified >= ? AND source_id != ? LIMIT 1",
                (fact_id, VERIFIED, source_id),
            ).fetchone()
            is not None
        )

    def _merge_mechanic(
        self, item: ExtractedItem, source_id: int, published_at: str | None
    ) -> tuple[int, bool]:
        statement = str(item.data.get("statement") or "").strip()
        topic = item.name
        same_topic = [
            f
            for f in kb.list_facts(self.conn, self.league_id)
            if similarity(topic, f["topic"]) >= FACT_TOPIC_THRESHOLD
        ]
        for f in same_topic:
            if statements_agree(statement, f["statement"]):
                return int(f["id"]), False
        contradicted: list[dict[str, Any]] = []
        if item.quote_verified >= VERIFIED:
            for f in same_topic:
                if not self._verified_other_source(int(f["id"]), source_id):
                    continue
                user = f"Topic: {topic}\nStatement 1: {f['statement']}\nStatement 2: {statement}"
                if self._ask(_CONTRADICT_SYSTEM, user, ContradictAnswer, "contradict"):
                    contradicted.append(f)
        patch = (
            item.league_or_patch
            if item.league_or_patch and _VERSION.search(item.league_or_patch)
            else None
        )
        fid = kb.create_fact(
            self.conn,
            self.league_id,
            topic=topic,
            statement=statement,
            status="contradicted" if contradicted else "unverified",
            patch=patch,
            created_by="research",
        )
        for f in contradicted:
            kb.update_fact(self.conn, int(f["id"]), status="contradicted")
        return fid, True

    def _maybe_verify(self, fact_id: int) -> None:
        row = self.conn.execute(
            "SELECT status FROM mechanics_facts WHERE id = ?", (fact_id,)
        ).fetchone()
        if row is None or row["status"] != "unverified":
            return
        n = self.conn.execute(
            "SELECT COUNT(DISTINCT source_id) FROM claims WHERE entity_type = 'mechanic' "
            "AND entity_id = ? AND quote_verified >= ?",
            (fact_id, VERIFIED),
        ).fetchone()[0]
        if n >= MIN_SOURCES_VERIFIED:
            kb.update_fact(self.conn, fact_id, status="verified")
