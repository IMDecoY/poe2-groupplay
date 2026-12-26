"""Craft planner dataset: RePoE mod/base-item data + poe2db essence pages -> seed file.

Source: RePoE PoE2 fork data (MIT, Copyright (c) 2016 brather1ng),
https://repoe-fork.github.io/poe2/ (``mods.json``, ``base_items.json``) plus the
https://poe2db.tw/us/<Essence or Alloy> pages; notice in ``seed/LICENSE-RePoE.txt``.

Seed layout (``poe2gp craft-data refresh`` writes it, compact separators):
  version      data version from the RePoE index page, else the fetch date
  fetched_at   ISO date of the build
  source       attribution string
  classes      in-scope RePoE item classes present in base_items
  bases        {base name: {id, name, item_class, tags, drop_level}}
  mods         {mod id: {name, side (generation_type), type, groups, level
               (required_level), text (markup stripped, newlines kept between
               hybrid lines), tags (implicit_tags), domain, spawn
               ([[tag, weight], ...] in RePoE order), essence (bool)}}
  essences     {currency name: {tier, applies_to, removes_random,
               effects: [{item_class, text, side, req_level}]}}
  alloys       same shape as ``essences`` (tier "other", applies_to rare)
  currencies   {name: description verbatim, markup kept} — every currency, omen,
               essence, bone, Forgemark material and Bloodvial
  desecrated   {spawn tag: [{id, side, classes (weight-1 spawn tags)}]} — mods with
               domain "desecrated" (prefix/suffix) grouped by DESECRATED_TAGS

poe2db class labels are mapped to RePoE item classes via POE2DB_CLASS_TO_REPOE
(unknown labels are kept as-is). ``applies_to``/``removes_random`` come from the
base_items description ("Removes a random modifier" -> rare + removes_random).

Runtime: :func:`load_craft_data` (mtime-cached, failure-tolerant) returns a
:class:`CraftData`; tier numbers rank a mod family by ``level`` DESC (T1 = highest).
"""

from __future__ import annotations

import functools
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from urllib import robotparser

import httpx

logger = logging.getLogger(__name__)

BUNDLED_PATH = Path(__file__).resolve().parent / "seed" / "craft_data.json"
REPOE_BASE = "https://repoe-fork.github.io/poe2/"
POE2DB_BASE = "https://poe2db.tw"
USER_AGENT = "poe2-groupplay/0.1 (+craft planner)"
SOURCE_NOTE = "RePoE (repoe-fork.github.io/poe2) + poe2db.tw essence pages"

# In-scope item classes, spelled the way poe2db does; each maps to the RePoE
# ``item_class`` value(s) used in base_items.json (see POE2DB_CLASS_TO_REPOE).
WEAPON_CLASSES: tuple[str, ...] = (
    "One Hand Swords",
    "Two Hand Swords",
    "One Hand Axes",
    "Two Hand Axes",
    "One Hand Maces",
    "Two Hand Maces",
    "Sceptres",
    "Wands",
    "Staves",
    "Bows",
    "Crossbows",
    "Quarterstaves",
    "Spears",
    "Flails",
    "Claws",
    "Daggers",
    "Talismans",
)
ARMOUR_CLASSES: tuple[str, ...] = (
    "Body Armours",
    "Helmets",
    "Gloves",
    "Boots",
    "Shields",
    "Foci",
    "Bucklers",
)
JEWELLERY_CLASSES: tuple[str, ...] = ("Quivers", "Amulets", "Rings", "Belts")
CRAFT_CLASSES: tuple[str, ...] = WEAPON_CLASSES + ARMOUR_CLASSES + JEWELLERY_CLASSES

POE2DB_CLASS_TO_REPOE: dict[str, tuple[str, ...]] = {
    "One Hand Swords": ("One Hand Sword",),
    "Two Hand Swords": ("Two Hand Sword",),
    "One Hand Axes": ("One Hand Axe",),
    "Two Hand Axes": ("Two Hand Axe",),
    "One Hand Maces": ("One Hand Mace",),
    "Two Hand Maces": ("Two Hand Mace",),
    "Sceptres": ("Sceptre",),
    "Wands": ("Wand",),
    "Staves": ("Staff",),
    "Bows": ("Bow",),
    "Crossbows": ("Crossbow",),
    "Quarterstaves": ("Warstaff",),
    "Spears": ("Spear",),
    "Flails": ("Flail",),
    "Claws": ("Claw",),
    "Daggers": ("Dagger",),
    "Talismans": ("Talisman",),
    "Body Armours": ("Body Armour",),
    "Helmets": ("Helmet",),
    "Gloves": ("Gloves",),
    "Boots": ("Boots",),
    "Shields": ("TowerShield", "CrestShield", "Targe"),
    "Foci": ("Focus",),
    "Bucklers": ("Buckler",),
    "Quivers": ("Quiver",),
    "Amulets": ("Amulet",),
    "Rings": ("Ring",),
    "Belts": ("Belt",),
    # shield labels poe2db uses inside the essence/alloy tables:
    "Tower Shields": ("TowerShield",),
    "Crest Shields": ("CrestShield",),
    "Targes": ("Targe",),
}

# "Bloodbound Essence" is an essence by name only (no "Essence of " prefix, no tier).
ESSENCE_RE = re.compile(r"^(Lesser |Greater |Perfect )?Essence of |^Bloodbound Essence$")
ESSENCE_TIER = {"Lesser ": "lesser", "Greater ": "greater", "Perfect ": "perfect"}
BONE_SUFFIXES = ("Jawbone", "Rib", "Collarbone", "Cranium")
# Forgemark materials by EXACT name (a suffix test also caught the plain "Gold" currency),
# Upgrading Forgemark (Sanguar Resin/Thread/Oil) and Bloodvials by prefix: kept in
# ``currencies`` so the rules registry can quote their game text.
FORGEMARK_MATERIALS = frozenset(
    {
        "Crimson Iron",
        "Scarlet Hide",
        "Vermilion Gold",
        "Raw Bloodstone",
        "Sanguine Iron",
        "Incurable Hide",
        "Auric Gold",
        "Sovereign Iron",
        "Undying Hide",
        "Eternal Gold",
    }
)
FORGEMARK_PREFIXES = ("Sanguar ", "Bloodvial of ")
# Currencies the planner does not model but must list as "not modelled": catalysts (quality
# that a Catalysing Exaltation omen would bias), the resistance fluxes and the Orbs of
# Sacrifice. "Thaumaturgic Flux (Level N)" upgrades gems, so it is not matched.
OTHER_CRAFT_SUFFIXES = (" Catalyst", " Flux", " Orb of Sacrifice")
# RePoE spawn tags of the four league desecration pools (domain "desecrated" mods).
DESECRATED_TAGS = ("ulaman_mod", "amanamu_mod", "kurgal_mod", "breach_desecration")
ORB_NAMES = frozenset(
    {
        "Orb of Transmutation",
        "Greater Orb of Transmutation",
        "Perfect Orb of Transmutation",
        "Orb of Augmentation",
        "Greater Orb of Augmentation",
        "Perfect Orb of Augmentation",
        "Regal Orb",
        "Greater Regal Orb",
        "Perfect Regal Orb",
        "Exalted Orb",
        "Greater Exalted Orb",
        "Perfect Exalted Orb",
        "Chaos Orb",
        "Greater Chaos Orb",
        "Perfect Chaos Orb",
        "Orb of Annulment",
        "Divine Orb",
        "Vaal Orb",
        "Fracturing Orb",
        "Orb of Alchemy",
    }
)
REMOVES_PHRASE = "Removes a random modifier"
MOD_TABLE_HEADER = ["Class", "Modifier", "Pre/Suf", "Required Level"]

_MARKUP_PAIR = re.compile(r"\[([^|\[\]]*)\|([^\[\]]*)\]")
_MARKUP_SINGLE = re.compile(r"\[([^|\[\]]*)\]")


def strip_markup(text: str) -> str:
    """RePoE text markup: ``[A|B]`` shows ``B``, ``[A]`` shows ``A``; newlines kept."""
    return _MARKUP_SINGLE.sub(r"\1", _MARKUP_PAIR.sub(r"\2", text))


def map_poe2db_class(label: str) -> str:
    """poe2db class label -> RePoE item_class (first mapping; unknown kept as-is)."""
    mapped = POE2DB_CLASS_TO_REPOE.get(label)
    return mapped[0] if mapped else label


class _ModTableParser(HTMLParser):
    """Collect ``<table>`` rows of cell texts; nested tables are tracked by depth."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._stack: list[list[list[str]]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None and self._stack:
            if self._row:
                self._stack[-1].append(self._row)
            self._row = None
        elif tag == "table" and self._stack:
            self.tables.append(self._stack.pop())

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def parse_modifier_table(html_text: str) -> list[tuple[str, str, str, int]]:
    """Rows of the poe2db "Class | Modifier | Pre/Suf | Required Level" table as
    ``(class label, modifier text, "prefix"/"suffix", required level)``; other tables
    and junk rows are skipped."""
    parser = _ModTableParser()
    parser.feed(html_text)
    rows: list[tuple[str, str, str, int]] = []
    for table in parser.tables:
        if not table or [c.strip() for c in table[0]] != MOD_TABLE_HEADER:
            continue
        for cells in table[1:]:
            if len(cells) < 4:
                continue
            label, text, side, level = cells[0], cells[1], cells[2].lower(), cells[3]
            if side not in ("prefix", "suffix") or not level.isdigit():
                continue
            rows.append((label, text, side, int(level)))
    return rows


def _in_scope_classes(base_items: dict[str, dict]) -> set[str]:
    present = {b.get("item_class") for b in base_items.values() if isinstance(b, dict)}
    return {
        cls
        for label in CRAFT_CLASSES
        for cls in POE2DB_CLASS_TO_REPOE.get(label, (label,))
        if cls in present
    }


def _essence_tier(name: str) -> str:
    m = ESSENCE_RE.match(name)
    return ESSENCE_TIER.get(m.group(1) or "", "normal") if m else "normal"


def _essence_effects(page: str | None) -> list[dict]:
    effects: list[dict] = []
    for label, text, side, level in parse_modifier_table(page or ""):
        effects.append(
            {"item_class": map_poe2db_class(label), "text": text, "side": side, "req_level": level}
        )
    return effects


# --------------------------------------------------------------------------- builder / fetch / save


def _base_entry(path: str, b: dict) -> dict | None:
    name = str(b.get("name") or "")
    if not name or name.startswith("[") or "DNT" in name or "UNUSED" in name:
        return None
    return {
        "id": str(path),
        "name": name,
        "item_class": b.get("item_class"),
        "tags": list(b.get("tags") or []),
        "drop_level": b.get("drop_level") or 0,
    }


def _mod_entry(mid: str, m: dict, scope_tags: set[str]) -> dict | None:
    gen = m.get("generation_type")
    if gen not in ("prefix", "suffix"):
        return None
    # RePoE ``is_essence_only`` decides when set; null/missing (RePoE spells absence
    # as null) falls back to the mod-id prefix heuristic.
    if m.get("is_essence_only") is None:
        essence = mid.startswith("Essence")
    else:
        essence = bool(m["is_essence_only"])
    spawn = [[e.get("tag"), e.get("weight") or 0] for e in m.get("spawn_weights") or []]
    if not essence:
        if m.get("domain") not in ("item", "desecrated"):
            return None
        scoped = any(weight and weight > 0 and tag in scope_tags for tag, weight in spawn)
        # desecrated league mods are kept even when no in-scope base tag matches
        # (e.g. breach_desecration): the pool index refers to them by id.
        league = m.get("domain") == "desecrated" and any(
            weight and weight > 0 and tag in DESECRATED_TAGS for tag, weight in spawn
        )
        if not (scoped or league):
            return None
    return {
        "name": m.get("name") or "",
        "side": gen,
        "type": m.get("type") or "",
        "groups": list(m.get("groups") or []),
        "level": m.get("required_level") or 0,
        "text": strip_markup(m.get("text") or ""),
        "tags": list(m.get("implicit_tags") or []),
        "domain": m.get("domain"),
        "spawn": spawn,
        "essence": essence,
    }


def _currency_entries(base_items: dict[str, dict]) -> dict[str, str]:
    out: dict[str, str] = {}
    for _, b in base_items.items():
        if not isinstance(b, dict):
            continue
        name = str(b.get("name") or "")
        desc = (b.get("properties") or {}).get("description") or ""
        if name.startswith("Omen of"):
            pass  # omens are item_class "Omen" in RePoE, not StackableCurrency
        elif b.get("item_class") != "StackableCurrency":
            continue
        elif not (
            name.endswith(BONE_SUFFIXES)
            or name in FORGEMARK_MATERIALS
            or name.startswith(FORGEMARK_PREFIXES)
            or name.endswith(OTHER_CRAFT_SUFFIXES)
            or ESSENCE_RE.match(name)
            or name.endswith(" Alloy")
            or name in ORB_NAMES
        ):
            continue
        out[name] = desc
    return out


def _desecrated_pool_rows(mid: str, m: dict) -> tuple[dict, list[str]] | None:
    """One desecrated prefix/suffix mod as a pool row ``{id, side, classes}`` plus the
    league tags it belongs to. ``classes`` = the weight-1 spawn tags other than the
    league tags: item-class eligibility read straight from spawn_weights (0/1)."""
    gen = m.get("generation_type")
    if gen not in ("prefix", "suffix"):
        return None
    spawn = [(e.get("tag"), e.get("weight") or 0) for e in m.get("spawn_weights") or []]
    tags = sorted({t for t, w in spawn if w > 0 and t in DESECRATED_TAGS})
    if not tags:
        return None
    classes = sorted(t for t, w in spawn if w > 0 and t not in DESECRATED_TAGS)
    return {"id": mid, "side": gen, "classes": classes}, tags


def _desecrated_pools(mods: dict[str, dict]) -> dict[str, list[dict]]:
    """Desecrated mods grouped by league spawn tag (RePoE ``domain`` "desecrated");
    one mod can sit under several tags, unique-generation mods are skipped."""
    pools: dict[str, list[dict]] = {tag: [] for tag in DESECRATED_TAGS}
    for mid, m in sorted(mods.items()):
        if not isinstance(m, dict) or m.get("domain") != "desecrated":
            continue
        parsed = _desecrated_pool_rows(mid, m)
        if parsed is None:
            continue
        row, tags = parsed
        for tag in tags:
            pools[tag].append(row)
    return pools


def build_craft_data(
    mods: dict[str, dict], base_items: dict[str, dict], poe2db_pages: dict[str, str]
) -> dict:
    """Pure build: RePoE ``mods``/``base_items`` dicts + poe2db page HTML keyed by
    currency name -> the seed dict (see module docstring for the layout)."""
    classes = _in_scope_classes(base_items)
    bases: dict[str, dict] = {}
    for path, b in base_items.items():
        if not isinstance(b, dict) or b.get("item_class") not in classes:
            continue
        entry = _base_entry(path, b)
        if entry is not None:
            bases[entry["name"]] = entry
    scope_tags: set[str] = set()
    for entry in bases.values():
        scope_tags.update(entry["tags"])
    out_mods: dict[str, dict] = {}
    for mid, m in mods.items():
        if isinstance(m, dict):
            entry = _mod_entry(mid, m, scope_tags)
            if entry is not None:
                out_mods[mid] = entry
    essences: dict[str, dict] = {}
    alloys: dict[str, dict] = {}
    for _, b in base_items.items():
        if not isinstance(b, dict) or b.get("item_class") != "StackableCurrency":
            continue
        name = str(b.get("name") or "")
        desc = (b.get("properties") or {}).get("description") or ""
        if ESSENCE_RE.match(name):
            removes = REMOVES_PHRASE in desc
            record = {
                "tier": _essence_tier(name),
                "applies_to": "rare" if removes else "magic",
                "removes_random": removes,
            }
            essences[name] = record
        elif name.endswith(" Alloy"):
            record = {
                "tier": "other",
                "applies_to": "rare",
                "removes_random": True,
            }
            alloys[name] = record
        else:
            continue
        record["effects"] = _essence_effects(poe2db_pages.get(name))
    return {
        "classes": sorted(classes),
        "bases": bases,
        "mods": out_mods,
        "essences": essences,
        "alloys": alloys,
        "currencies": _currency_entries(base_items),
        "desecrated": _desecrated_pools(mods),
    }


def _po2db_url(name: str) -> str:
    # spaces -> underscores; poe2db serves raw apostrophes ("The_Runebinder's_Alloy"),
    # a %27-encoded one 404s
    return f"{POE2DB_BASE}/us/{name.replace(' ', '_')}"


def _get_json(client: httpx.Client, url: str, failures: list[str]) -> dict:
    try:
        resp = client.get(url, headers={"User-Agent": USER_AGENT})
    except httpx.HTTPError as exc:
        logger.warning("fetch %s failed: %s", url, exc)
        failures.append(url)
        return {}
    if resp.status_code != 200:
        logger.warning("fetch %s returned HTTP %d", url, resp.status_code)
        failures.append(url)
        return {}
    try:
        data = json.loads(resp.text)
    except ValueError:
        logger.warning("fetch %s is not valid JSON", url)
        failures.append(url)
        return {}
    return data if isinstance(data, dict) else {}


def _fetch_version(client: httpx.Client) -> str | None:
    try:
        resp = client.get(REPOE_BASE, headers={"User-Agent": USER_AGENT})
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    m = re.search(r"version\s+([0-9][0-9.]*)", resp.text, re.IGNORECASE)
    return m.group(1) if m else None


def fetch_craft_data(
    client: httpx.Client, *, sleep: Callable[[float], object] | None = None
) -> tuple[dict, list[str], list[str]]:
    """Download the RePoE data + every essence/alloy poe2db page (1 s apart, robots
    checked) and build the seed dict; returns ``(data, failures, skipped)`` where
    failures are the URLs that were not HTTP 200 and skipped are the URLs robots.txt
    disallowed. An unreadable robots.txt (401/403, 5xx, network error) disallows
    everything; a 404 allows everything (like :class:`RobotFileParser`)."""
    pause = sleep or time.sleep  # looked up per call, so tests can patch it
    failures: list[str] = []
    mods = _get_json(client, REPOE_BASE + "mods.json", failures)
    base_items = _get_json(client, REPOE_BASE + "base_items.json", failures)
    version = _fetch_version(client) or date.today().isoformat()
    names = sorted(
        str(b.get("name") or "")
        for b in base_items.values()
        if isinstance(b, dict)
        and b.get("item_class") == "StackableCurrency"
        and (
            ESSENCE_RE.match(str(b.get("name") or ""))
            or str(b.get("name") or "").endswith(" Alloy")
        )
    )
    rp = robotparser.RobotFileParser()
    try:
        robots = client.get(POE2DB_BASE + "/robots.txt", headers={"User-Agent": USER_AGENT})
    except httpx.HTTPError:
        rp.disallow_all = True  # unreachable robots.txt: be conservative
    else:
        if robots.status_code == 200:
            rp.parse(robots.text.splitlines())
        elif robots.status_code == 404:
            rp.allow_all = True
        else:  # 401/403, 5xx: nothing readable, disallow everything
            rp.disallow_all = True
    pages: dict[str, str] = {}
    skipped: list[str] = []
    for i, name in enumerate(names):
        url = _po2db_url(name)
        if not rp.can_fetch(USER_AGENT, url):
            logger.info("robots disallow %s, skipped", url)
            skipped.append(url)
            continue
        if i:
            pause(1.0)
        try:
            resp = client.get(url, headers={"User-Agent": USER_AGENT})
        except httpx.HTTPError as exc:
            logger.warning("poe2db page %s failed: %s", url, exc)
            failures.append(url)
            continue
        if resp.status_code != 200:
            logger.warning("poe2db page %s returned HTTP %d", url, resp.status_code)
            failures.append(url)
            continue
        pages[name] = resp.text
    data = build_craft_data(mods, base_items, pages)
    return (
        {
            "version": version,
            "fetched_at": date.today().isoformat(),
            "source": SOURCE_NOTE,
            **data,
        },
        failures,
        skipped,
    )


def save_craft_data(path: Path, data: dict) -> None:
    """Write the seed as compact JSON (the loader re-sorts nothing; keep insertion order)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


# --------------------------------------------------------------------------- runtime model


@dataclass(frozen=True)
class Base:
    id: str
    name: str
    item_class: str
    tags: tuple[str, ...]
    drop_level: int


@dataclass(frozen=True)
class Mod:
    id: str
    name: str
    side: str  # "prefix" / "suffix" (RePoE generation_type)
    type: str
    groups: tuple[str, ...]
    level: int  # required_level
    text: str  # markup stripped, newlines kept between hybrid lines
    tags: tuple[str, ...]  # implicit_tags
    domain: str  # "item" or "desecrated"
    essence: bool = False


@dataclass(frozen=True)
class Tier:
    mod: Mod
    tier: int  # 1 = highest level in the family
    available: bool  # mod.level <= ilvl


@dataclass(frozen=True)
class ModFamily:
    side: str
    type: str
    groups: tuple[str, ...]
    tiers: tuple[Tier, ...]  # ordered T1, T2, ...

    @property
    def label(self) -> str:
        """The T1 mod's text (with its (min-max) ranges) — what the tier means."""
        return self.tiers[0].mod.text if self.tiers else ""


@dataclass(frozen=True)
class EssenceEffect:
    currency: str
    tier: str  # lesser | normal | greater | perfect | other (alloys)
    applies_to: str  # "magic" | "rare"
    removes_random: bool
    item_class: str  # RePoE item_class (poe2db labels mapped)
    text: str
    side: str  # "prefix" | "suffix"
    req_level: int


@dataclass(frozen=True)
class CraftData:
    version: str = ""
    base_index: dict[str, Base] = field(default_factory=dict)  # keyed by base name
    mods: dict[str, Mod] = field(default_factory=dict)  # keyed by mod id
    spawns: dict[str, tuple[tuple[str, int], ...]] = field(default_factory=dict)  # mod id -> spawn
    essences: tuple[EssenceEffect, ...] = ()  # essences + alloys flattened
    currencies: dict[str, str] = field(default_factory=dict)
    desecrated: dict[str, tuple[Mod, ...]] = field(default_factory=dict)  # spawn tag -> mods

    @property
    def empty(self) -> bool:
        return not self.base_index and not self.mods

    def item_classes(self) -> list[str]:
        return sorted({b.item_class for b in self.base_index.values()})

    def bases(self, item_class: str) -> list[Base]:
        return sorted(
            (b for b in self.base_index.values() if b.item_class == item_class),
            key=lambda b: (b.drop_level, b.name),
        )

    def base_by_name(self, name: str) -> Base | None:
        return self.base_index.get(name)

    def mod(self, mod_id: str) -> Mod | None:
        return self.mods.get(mod_id)

    def spawns_on(self, mod: Mod, base: Base) -> bool:
        """PoE rule: walk the mod's spawn list in order; the FIRST tag present on the
        base decides — weight > 0 means the mod spawns there."""
        base_tags = set(base.tags)
        for tag, weight in self.spawns.get(mod.id, ()):
            if tag in base_tags:
                return weight > 0
        return False

    def pool(self, base: Base, ilvl: int, *, source: str = "normal") -> list[ModFamily]:
        """Mod families that can spawn on ``base``: source "normal" = domain item mods,
        "desecration" = the normal pool plus domain desecrated mods. Families are keyed
        by (side, type); tiers rank by level DESC (T1 = highest); ``available`` =
        level <= ilvl. Essence-only, corrupted and unique variants never take part."""
        domains = ("item",) if source == "normal" else ("item", "desecrated")
        members: dict[tuple[str, str], list[Mod]] = {}
        for m in self.mods.values():
            if m.essence or m.side not in ("prefix", "suffix") or m.domain not in domains:
                continue
            if not self.spawns_on(m, base):
                continue
            members.setdefault((m.side, m.type), []).append(m)
        families = []
        for (side, mtype), mods_ in members.items():
            mods_.sort(key=lambda m: (-m.level, m.id))
            tiers = tuple(Tier(m, i, m.level <= ilvl) for i, m in enumerate(mods_, 1))
            groups = tuple(sorted({g for m in mods_ for g in m.groups}))
            families.append(ModFamily(side=side, type=mtype, groups=groups, tiers=tiers))
        families.sort(key=lambda f: (f.side, f.type))
        return families

    def families_by_side(self, base: Base, ilvl: int) -> dict[str, list[ModFamily]]:
        pool = self.pool(base, ilvl)
        return {side: [f for f in pool if f.side == side] for side in ("prefix", "suffix")}

    def find_affix(self, name: str, side: str, base: Base) -> list[Mod]:
        """Non-essence mods with that affix name (case-insensitive) that spawn on
        ``base`` on the given side, highest level first."""
        key = name.strip().casefold()
        hits = [
            m
            for m in self.mods.values()
            if m.name.strip().casefold() == key
            and m.side == side
            and not m.essence
            and m.domain in ("item", "desecrated")
            and self.spawns_on(m, base)
        ]
        hits.sort(key=lambda m: (-m.level, m.id))
        return hits

    def essences_for(self, item_class: str) -> list[EssenceEffect]:
        """Essence/alloy effects for an item class (poe2db labels are mapped). A label
        that maps to several RePoE classes (e.g. "Shields" -> TowerShield/CrestShield/
        Targe) must not repeat an effect: identical rows are deduped, sort order kept."""
        candidates = {item_class, *POE2DB_CLASS_TO_REPOE.get(item_class, (item_class,))}
        seen: set[EssenceEffect] = set()
        out: list[EssenceEffect] = []
        for e in sorted(
            (e for e in self.essences if e.item_class in candidates),
            key=lambda e: (e.currency, e.item_class),
        ):
            if e not in seen:
                seen.add(e)
                out.append(e)
        return out

    def currency_description(self, name: str) -> str | None:
        if name in self.currencies:
            return self.currencies[name]
        lowered = name.casefold()
        for key, desc in self.currencies.items():
            if key.casefold() == lowered:
                return desc
        return None


def _str_tuple(value: object) -> tuple[str, ...]:
    return tuple(str(x) for x in value) if isinstance(value, list) else ()


def _base_from_dict(name: str, raw: dict) -> Base | None:
    if not isinstance(raw, dict) or not raw.get("name"):
        return None
    return Base(
        id=str(raw.get("id") or name),
        name=str(raw["name"]),
        item_class=str(raw.get("item_class") or ""),
        tags=_str_tuple(raw.get("tags")),
        drop_level=int(raw.get("drop_level") or 0),
    )


def _mod_from_dict(mid: str, raw: dict) -> Mod | None:
    if not isinstance(raw, dict):
        return None
    return Mod(
        id=mid,
        name=str(raw.get("name") or ""),
        side=str(raw.get("side") or ""),
        type=str(raw.get("type") or ""),
        groups=_str_tuple(raw.get("groups")),
        level=int(raw.get("level") or 0),
        text=str(raw.get("text") or ""),
        tags=_str_tuple(raw.get("tags")),
        domain=str(raw.get("domain") or ""),
        essence=bool(raw.get("essence")),
    )


def _effect_from_dict(currency: str, raw: dict, effect: dict) -> EssenceEffect | None:
    if not isinstance(effect, dict):
        return None
    return EssenceEffect(
        currency=currency,
        tier=str(raw.get("tier") or "other"),
        applies_to=str(raw.get("applies_to") or "magic"),
        removes_random=bool(raw.get("removes_random")),
        item_class=str(effect.get("item_class") or ""),
        text=str(effect.get("text") or ""),
        side=str(effect.get("side") or ""),
        req_level=int(effect.get("req_level") or 0),
    )


@functools.lru_cache(maxsize=4)
def _load_cached(path_str: str, _version: tuple[int, int]) -> CraftData:
    path = Path(path_str)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("craft data is not an object")
    bases: dict[str, Base] = {}
    for name, raw in (data.get("bases") or {}).items():
        base = _base_from_dict(str(name), raw)
        if base is not None:
            bases[base.name] = base
    mods: dict[str, Mod] = {}
    spawns: dict[str, tuple[tuple[str, int], ...]] = {}
    for mid, raw in (data.get("mods") or {}).items():
        mod = _mod_from_dict(str(mid), raw)
        if mod is None:
            continue
        mods[mod.id] = mod
        spawn = raw.get("spawn") if isinstance(raw, dict) else None
        spawns[mod.id] = (
            tuple((str(t), int(w)) for t, w in spawn) if isinstance(spawn, list) else ()
        )
    effects: list[EssenceEffect] = []
    for key in ("essences", "alloys"):
        for name, raw in (data.get(key) or {}).items():
            if not isinstance(raw, dict):
                continue
            for effect in raw.get("effects") or []:
                parsed = _effect_from_dict(str(name), raw, effect)
                if parsed is not None:
                    effects.append(parsed)
    currencies = {
        str(k): str(v)
        for k, v in (data.get("currencies") or {}).items()
        if isinstance(v, (str, int, float))
    }
    desecrated: dict[str, tuple[Mod, ...]] = {}
    for tag, rows in (data.get("desecrated") or {}).items():
        if not isinstance(rows, list):
            continue
        desecrated[str(tag)] = tuple(
            mods[str(row["id"])]
            for row in rows
            if isinstance(row, dict) and str(row.get("id")) in mods
        )
    return CraftData(
        version=str(data.get("version") or ""),
        base_index=bases,
        mods=mods,
        spawns=spawns,
        essences=tuple(effects),
        currencies=currencies,
        desecrated=desecrated,
    )


def load_craft_data(path: Path | None = None) -> CraftData:
    """Load the bundled craft dataset (missing/corrupt file -> empty CraftData + a
    warning). Cached per (mtime_ns, size), so ``poe2gp craft-data refresh`` is picked
    up by long-running processes."""
    p = path or BUNDLED_PATH
    try:
        st = p.stat()
        version = (st.st_mtime_ns, st.st_size)
    except OSError:
        logger.warning("craft data file %s missing", p)
        return CraftData()
    try:
        return _load_cached(str(p), version)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("craft data file %s unreadable: %s", p, exc)
        return CraftData()
