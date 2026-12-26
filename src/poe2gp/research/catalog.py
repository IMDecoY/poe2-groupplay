"""Game-data catalog (unique items, tablets, tablet mods, maps, base types) for tooltips/icons.

Scraped from poe2db.tw (Unique_item, Tablet, one page per item class for the base types) and
the poe2wiki (List_of_maps). Items carry an ``icon``: the path below poe2db's image CDN. Mirrors
``poe2gp.research.glossary``: an HTMLParser turns each saved page into ``CatalogEntry`` rows,
``fetch_catalog`` downloads the pages over httpx, and the JSON cache is keyed by
(mtime_ns, size) so a ``poe2gp catalog refresh`` is picked up by long-running processes.
"""

from __future__ import annotations

import functools
import html as _html
import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx

from poe2gp.kb import normalize_name

logger = logging.getLogger(__name__)

BUNDLED_PATH = Path(__file__).resolve().parent.parent / "seed" / "catalog.json"

UNIQUE_URL = "https://poe2db.tw/us/Unique_item"
TABLET_URL = "https://poe2db.tw/us/Tablet"
MAP_URL = "https://www.poe2wiki.net/wiki/List_of_maps"
DB_BASE = "https://poe2db.tw/us/"
WIKI_BASE = "https://www.poe2wiki.net/wiki/"

ICON_BASE = "https://cdn.poe2db.tw/image/"

# poe2db item-class pages (https://poe2db.tw/us/<name>) holding the base types that can be
# equipped; the page name doubles as the entry's category ("Body_Armours" -> "Body Armours"),
# except where _CATEGORY_OF says otherwise: poe2db split "Shields" into Tower_Shields,
# Crest_Shields and Targes (its "Shields" page no longer lists base items), but the rest of the
# code keys off the category "Shields".
BASE_CLASSES: tuple[str, ...] = (
    "Claws",
    "Daggers",
    "Wands",
    "One_Hand_Swords",
    "One_Hand_Axes",
    "One_Hand_Maces",
    "Sceptres",
    "Spears",
    "Flails",
    "Bows",
    "Staves",
    "Two_Hand_Swords",
    "Two_Hand_Axes",
    "Two_Hand_Maces",
    "Quarterstaves",
    "Crossbows",
    "Traps",
    "Talismans",
    "Quivers",
    "Tower_Shields",
    "Crest_Shields",
    "Targes",
    "Bucklers",
    "Foci",
    "Gloves",
    "Boots",
    "Body_Armours",
    "Helmets",
    "Amulets",
    "Rings",
    "Belts",
    "Life_Flasks",
    "Mana_Flasks",
    "Charms",
    "Jewels",
)

KINDS = ("unique", "tablet", "tablet_mod", "map", "base")

# Pages whose name is not the category of their entries.
_CATEGORY_OF: dict[str, str] = dict.fromkeys(
    ("Tower_Shields", "Crest_Shields", "Targes"), "Shields"
)

_WS = re.compile(r"\s+")
_BR = re.compile(r"<br\s*/?>", re.I)


def _text(fragment: str) -> str:
    """Tags stripped, entities unescaped, whitespace collapsed.

    Inline tags (``<span class="ndash">``, ``<span class="KeywordPopups">``, ``<a>``) vanish
    without a space so ``(60<span>—</span>100)%`` stays ``(60—100)%``; ``<br>`` becomes a space.
    """
    body = _BR.sub(" ", fragment)
    return _html.unescape(_WS.sub(" ", re.sub(r"<[^>]+>", "", body))).strip()


def _db_url(href: str) -> str:
    """poe2db href (``/us/Headhunter`` or ``Headhunter``) → https://poe2db.tw/us/<slug>."""
    return DB_BASE + href.removeprefix("/us/")


def _wiki_url(name: str) -> str:
    return WIKI_BASE + name.replace(" ", "_")


@dataclass(frozen=True)
class CatalogEntry:
    """One catalogued unique item, tablet, tablet mod, map or base item type."""

    kind: str  # "unique" | "tablet" | "tablet_mod" | "map" | "base"
    name: str
    base_type: str | None = None  # uniques/unique tablets: the base ("Heavy Belt", "Breach Tablet")
    category: str | None = None  # uniques: item class line ("Belts", "Wands"); maps: biome
    requirements: str | None = None  # "Level 50"
    implicits: tuple[str, ...] = ()
    explicits: tuple[str, ...] = ()  # mod lines as plain text, ranges kept like "(60—100)%"
    notes: tuple[str, ...] = ()  # maps: ("Biome: Desert", "Tileset: ...", "Boss: ...", "<note>")
    url: str | None = None  # https://poe2db.tw/us/<href> or https://www.poe2wiki.net/wiki/<Name>
    icon: str | None = None  # path below https://cdn.poe2db.tw/image/ ("Art/2DItems/Belts/X.webp")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "name": self.name}
        for key, value in (
            ("base_type", self.base_type),
            ("category", self.category),
            ("requirements", self.requirements),
        ):
            if value:
                out[key] = value
        for key, value in (
            ("implicits", self.implicits),
            ("explicits", self.explicits),
            ("notes", self.notes),
        ):
            if value:
                out[key] = list(value)
        if self.url:
            out["url"] = self.url
        if self.icon:
            out["icon"] = self.icon
        return out


def _key(name: str) -> str:
    """Lookup key: kb.normalize_name plus the apostrophes it strips ("Doryanis" == "Doryani's")."""
    return normalize_name(name.replace("'", "").replace("\u2019", ""))


class Catalog:
    """Immutable lookup over catalog entries; names are matched loosely."""

    def __init__(self, entries: Iterable[CatalogEntry]) -> None:
        self._entries: tuple[CatalogEntry, ...] = tuple(entries)
        self._index: dict[tuple[str, str], CatalogEntry] = {}
        self._icons: frozenset[str] | None = None
        for entry in self._entries:
            self._index.setdefault((entry.kind, _key(entry.name)), entry)

    def lookup(self, name: str, kind: str | None = None) -> CatalogEntry | None:
        """First entry with this name, optionally restricted to one ``kind``.

        Case-, whitespace- and punctuation-insensitive ("headhunter", " Headhunter ",
        "Doryanis" all find "Headhunter"/"Doryani's ...").
        """
        key = _key(name)
        if kind is not None:
            return self._index.get((kind, key))
        for entry_kind in KINDS:  # kind order decides which entry wins across kinds
            found = self._index.get((entry_kind, key))
            if found is not None:
                return found
        return None

    def by_kind(self, kind: str) -> list[CatalogEntry]:
        return [entry for entry in self._entries if entry.kind == kind]

    def icon_paths(self) -> frozenset[str]:
        """Every icon path of the catalog (the only paths the /icons/ proxy may fetch)."""
        if self._icons is None:
            self._icons = frozenset(entry.icon for entry in self._entries if entry.icon)
        return self._icons

    def __len__(self) -> int:
        return len(self._entries)


# --------------------------------------------------------------------------- poe2db item cards

_CARD_START = re.compile(r'<div class="col"><div class="d-flex border-top rounded">')
_NAME_ANCHOR = re.compile(r'<a class="UniqueItem"(?=[^>]*\bhref="([^"]+)")[^>]*>(.*?)</a>', re.S)
_BASE_ANCHOR = re.compile(r'<a class="whiteitem[^"]*"[^>]*\bhref="([^"]+)"[^>]*>([^<]+)</a>')
_SPAN_NAME = re.compile(r'<span class="uniqueName">(.*?)</span>', re.S)
_SPAN_TYPE = re.compile(r'<span class="uniqueTypeLine">(.*?)</span>', re.S)
_CATEGORY = re.compile(r"</a></div><div>([^<]+)</div>")
_ICON = re.compile(r'<img[^>]*\bsrc="' + re.escape(ICON_BASE) + r'([^"?#]+)"')
_REQUIREMENTS = re.compile(r'<div class="requirements">(.*?)</div>', re.S)
_MODS = re.compile(r'<div class="(implicitMod|explicitMod)">(.*?)</div>', re.S)


def _cards(html: str) -> list[str]:
    """The HTML of every item card (the text between two card openers)."""
    return _CARD_START.split(html)[1:]


def _mods(card: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    implicits: list[str] = []
    explicits: list[str] = []
    for kind, body in _MODS.findall(card):
        line = _text(body)
        if line:
            (implicits if kind == "implicitMod" else explicits).append(line)
    return tuple(implicits), tuple(explicits)


def _icon(card: str) -> str | None:
    """The card's item picture as a CDN-relative path (the first poe2db image of the card)."""
    m = _ICON.search(card)
    if m is None:
        return None
    path = m.group(1)
    if path.startswith("/") or ".." in path.split("/"):
        return None
    return path


def _requirements(card: str) -> str | None:
    """``Requires:  Level 65, 23 Int`` -> ``Level 65, 23 Int`` (the label is dropped)."""
    m = _REQUIREMENTS.search(card)
    return _text(m.group(1)).removeprefix("Requires:").strip() or None if m else None


def _unique_card(card: str, kind: str) -> CatalogEntry | None:
    """One unique card (a normal one or a "deferred" one); None when it is not a unique."""
    anchor = _NAME_ANCHOR.search(card)
    type_line = _SPAN_TYPE.search(card)
    if anchor is None or type_line is None:
        return None  # e.g. a Cultivated-unique card: only a name and mutated mods
    named = _SPAN_NAME.search(anchor.group(2))
    name = _text(named.group(1) if named else anchor.group(2))
    if not name:
        return None
    category = _CATEGORY.search(card)
    implicits, explicits = _mods(card)
    return CatalogEntry(
        kind=kind,
        name=name,
        base_type=_text(type_line.group(1)) or None,
        category=_text(category.group(1)) or None if category else None,
        requirements=_requirements(card),
        implicits=implicits,
        explicits=explicits,
        url=_db_url(anchor.group(1)),
        icon=_icon(card),
    )


def _dedupe(entries: Iterable[CatalogEntry]) -> list[CatalogEntry]:
    seen: set[tuple[str, str]] = set()
    out: list[CatalogEntry] = []
    for entry in entries:
        key = (entry.kind, entry.name)
        if key not in seen:
            seen.add(key)
            out.append(entry)
    return out


def parse_uniques(html: str) -> list[CatalogEntry]:
    """Every unique item card on the poe2db Unique_item page (first card of a name wins)."""
    found = (_unique_card(card, "unique") for card in _cards(html))
    return _dedupe(e for e in found if e is not None)


def parse_tablets(html: str) -> list[CatalogEntry]:
    """Tablet page: unique tablets (``base_type`` = "Breach Tablet"), the base tablet types
    (no ``base_type``) and the Precursor-Towers mod table (kind ``tablet_mod``, name = mod text,
    category = Prefix/Suffix, notes = the mod's level)."""
    entries: list[CatalogEntry] = []
    for card in _cards(html):
        unique = _unique_card(card, "tablet")
        if unique is not None:
            entries.append(unique)
            continue
        base = _BASE_ANCHOR.search(card)
        if base is None:
            continue
        name = _text(base.group(2))
        implicits, explicits = _mods(card)
        if name:
            entries.append(
                CatalogEntry(
                    kind="tablet",
                    name=name,
                    implicits=implicits,
                    explicits=explicits,
                    url=_db_url(base.group(1)),
                    icon=_icon(card),
                )
            )
    return [*_dedupe(entries), *_tablet_mods(html)]


def parse_bases(html: str, category: str | None = None) -> list[CatalogEntry]:
    """Base item types of one poe2db item-class page (kind ``base``, ``category`` = the class).

    Unique cards on the same page are skipped; a base listed twice (e.g. the same type with
    different rune-mastered mods) keeps its first card.
    """
    entries: list[CatalogEntry] = []
    for card in _cards(html):
        if _NAME_ANCHOR.search(card):
            continue
        base = _BASE_ANCHOR.search(card)
        if base is None:
            continue
        name = _text(base.group(2))
        if not name or name.startswith("[DNT"):  # poe2db's developer placeholders, not items
            continue
        requirements = _requirements(card)
        entries.append(
            CatalogEntry(
                kind="base",
                name=name,
                category=category,
                requirements=requirements,
                url=_db_url(base.group(1)),
                icon=_icon(card),
            )
        )
    return _dedupe(entries)


_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.S)


def _tablet_mods(html: str) -> list[CatalogEntry]:
    """Rows ``<td>level</td><td>Prefix|Suffix</td><td>description</td>`` of the mod table."""
    out: list[CatalogEntry] = []
    for row in _ROW.findall(html):
        cells = [_text(c) for c in _CELL.findall(row)]
        if len(cells) != 3 or not cells[0].isdigit() or not cells[2]:
            continue
        level, affix, desc = cells
        out.append(
            CatalogEntry(
                kind="tablet_mod",
                name=desc,
                category=affix or None,
                notes=(f"Level {level}",),
            )
        )
    return _dedupe(out)


# --------------------------------------------------------------------------- poe2wiki maps

_TABLE_LABELS = {"Quest areas": "Quest area", "Unique maps": "Unique map"}


class _MapTables(HTMLParser):
    """Collects the wikitables of List_of_maps as ``(heading, header cells, rows)``.

    A cell is a list of text segments (``<br>``-separated, so a boss cell with two links gives
    two segments); the item tooltip a ``hoverbox`` pops up inside a note is skipped.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[tuple[str, list[str], list[list[list[str]]]]] = []
        self._heading = ""
        self._in_heading = False
        self._heading_buf: list[str] = []
        self._table: tuple[str, list[str], list[list[list[str]]]] | None = None
        self._row: list[list[list[str]]] | None = None
        self._header_row: list[str] | None = None
        self._cell: list[str] | None = None
        self._is_th = False
        self._skip = 0  # span nesting depth inside a hoverbox display (the tooltip)
        self._depth = 0  # nested tables (navboxes) are ignored

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        cls = dict(attrs).get("class") or ""
        if tag in ("h2", "h3"):
            self._in_heading, self._heading_buf = True, []
        elif tag == "table":
            if "wikitable" in cls and self._table is None:
                self._table = (self._heading, [], [])
            elif self._table is not None:
                self._depth += 1
        elif self._table is None:
            return
        elif tag == "tr":
            self._row, self._header_row = [], []
        elif tag in ("td", "th"):
            self._cell, self._is_th = [""], tag == "th"
        elif self._cell is not None:
            if tag == "span":
                if self._skip or "hoverbox__display" in cls:
                    self._skip += 1
            elif tag == "br" and not self._skip:
                self._cell.append("")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("h2", "h3"):
            self._in_heading = False
            self._heading = _text("".join(self._heading_buf))
        elif self._table is None:
            return
        elif tag == "span" and self._skip:
            self._skip -= 1
        elif tag in ("td", "th") and self._cell is not None:
            segments = [s for s in (_text(c) for c in self._cell) if s]
            if self._is_th and self._header_row is not None:
                self._header_row.append(" ".join(segments).lower())
            elif self._row is not None:
                self._row.append([s for s in segments])
            self._cell = None
        elif tag == "tr":
            if self._header_row and self._row is not None and not self._row:
                self._table[1].extend(self._header_row)
            elif self._row:
                self._table[2].append(self._row)
            self._row = self._header_row = None
        elif tag == "table":
            if self._depth:
                self._depth -= 1
            else:
                self.tables.append(self._table)
                self._table = None

    def handle_data(self, data: str) -> None:
        if self._in_heading:
            self._heading_buf.append(data)
        elif self._cell is not None and not self._skip:
            self._cell[-1] += data


def _map_entry(
    columns: dict[str, int], row: list[list[str]], label: str, hrefs: dict[str, str]
) -> CatalogEntry | None:
    def cell(key: str, sep: str) -> str:
        i = columns.get(key)
        return sep.join(row[i]) if i is not None and i < len(row) else ""

    name = cell("map", " ")
    if not name:
        return None
    notes = [
        f"{prefix}: {value}"
        for prefix, value in (
            ("Biome", cell("biome", ", ")),
            ("Tileset", cell("base tileset", ", ")),
            ("Boss", cell("boss", "; ")),
        )
        if value
    ]
    i = columns.get("notes")
    if i is not None and i < len(row):
        notes.extend(row[i])  # one note per non-empty <br>-separated part
    if label:
        notes.append(label)
    return CatalogEntry(
        kind="map",
        name=name,
        category=cell("biome", ", ") or None,
        notes=tuple(notes),
        url=hrefs.get(name) or _wiki_url(name),
    )


_MAP_LINK = re.compile(r'<td[^>]*>\s*<a href="/wiki/([^"?]+)" title="([^"]*)"', re.S)


def parse_maps(html: str) -> list[CatalogEntry]:
    """Every row of the poe2wiki List_of_maps tables. Quest areas (and any "Unique maps"
    table) carry an extra note naming the table; a boss cell with several bosses becomes
    ``Boss: A; B``."""
    parser = _MapTables()
    parser.feed(html)
    parser.close()
    hrefs = {
        _text(title): WIKI_BASE + page
        for page, title in _MAP_LINK.findall(html)
        if "redlink" not in page
    }
    out: list[CatalogEntry] = []
    for heading, headers, rows in parser.tables:
        columns = {h: i for i, h in enumerate(headers)}
        if "map" not in columns:
            continue
        label = _TABLE_LABELS.get(heading, "")
        for row in rows:
            entry = _map_entry(columns, row, label, hrefs)
            if entry is not None:
                out.append(entry)
    return _dedupe(out)


# --------------------------------------------------------------------------- fetch / save / load

PAGES: tuple[tuple[str, str], ...] = (
    (UNIQUE_URL, "unique"),
    (TABLET_URL, "tablet"),
    (MAP_URL, "map"),
)


def fetch_catalog(
    client: httpx.Client,
    *,
    sleep: Callable[[float], object] | None = None,
    failed: list[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Download the pages (unique, tablet, maps, one per base item class) and parse them; a page
    that is not HTTP 200 is skipped (its kinds come back empty) and its URL appended to ``failed``
    when given, so a caller can tell one missing item class from a healthy refresh. Two seconds
    between pages; a base page that answers 200 but holds no base cards (poe2db re-organised the
    page, e.g. "Shields") is treated like a failure too, so it does not vanish silently."""
    pause = sleep or time.sleep  # looked up per call, so tests can patch time.sleep
    result: dict[str, list[dict[str, Any]]] = {kind: [] for kind in KINDS}
    parsers = {"unique": parse_uniques, "tablet": parse_tablets, "map": parse_maps}
    pages: list[tuple[str, str, str | None]] = [(url, key, None) for url, key in PAGES]
    pages += [
        (DB_BASE + name, "base", _CATEGORY_OF.get(name, name.replace("_", " ")))
        for name in BASE_CLASSES
    ]
    seen_bases: set[str] = set()
    for i, (url, key, category) in enumerate(pages):
        if i:
            pause(2.0)
        resp = client.get(url)
        if resp.status_code != 200:
            logger.warning("catalog page %s returned HTTP %d, skipped", url, resp.status_code)
            if failed is not None:
                failed.append(url)
            continue
        if key == "base":
            entries = parse_bases(resp.text, category)
            if not entries:
                logger.warning("catalog base page %s has no base items, skipped", url)
                if failed is not None:
                    failed.append(url)
                continue
            for entry in entries:
                if _key(entry.name) not in seen_bases:  # the same base can sit in two classes
                    seen_bases.add(_key(entry.name))
                    result["base"].append(entry.to_dict())
            continue
        for entry in parsers[key](resp.text):
            result[entry.kind].append(entry.to_dict())
    return result


def save_catalog(path: Path, data: dict[str, list[dict[str, Any]]]) -> None:
    """Write the catalog as sorted JSON (kinds sorted, entries sorted by name)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = {
        kind: sorted(data[kind], key=lambda e: (str(e.get("name", "")).lower(), e.get("name", "")))
        for kind in sorted(data)
    }
    path.write_text(json.dumps(ordered, ensure_ascii=False, indent=1), encoding="utf-8")


def _entry_from_dict(kind: str, raw: dict[str, Any]) -> CatalogEntry:
    def lines(key: str) -> tuple[str, ...]:
        value = raw.get(key)
        return tuple(str(x) for x in value) if isinstance(value, list) else ()

    return CatalogEntry(
        kind=kind,
        name=str(raw["name"]),
        base_type=raw.get("base_type") or None,
        category=raw.get("category") or None,
        requirements=raw.get("requirements") or None,
        implicits=lines("implicits"),
        explicits=lines("explicits"),
        notes=lines("notes"),
        url=raw.get("url") or None,
        icon=raw.get("icon") or None,
    )


@functools.lru_cache(maxsize=4)
def _load_cached(path_str: str, _version: tuple[int, int]) -> Catalog:
    path = Path(path_str)
    if not path.exists():
        logger.warning("catalog file %s missing", path)
        return Catalog([])
    data = json.loads(path.read_text(encoding="utf-8"))
    return Catalog(
        _entry_from_dict(kind, raw)
        for kind in KINDS
        for raw in data.get(kind, [])
        if isinstance(raw, dict) and raw.get("name")
    )


def load_catalog(path: Path | None = None) -> Catalog:
    """Load the bundled catalog (missing file -> empty). Cached per (mtime_ns, size), so a
    ``poe2gp catalog refresh`` is picked up by long-running processes."""
    p = path or BUNDLED_PATH
    try:
        st = p.stat()
        version = (st.st_mtime_ns, st.st_size)
    except OSError:
        version = (-1, -1)
    return _load_cached(str(p), version)
