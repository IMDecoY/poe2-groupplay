"""Chinese → English PoE2 name glossary scraped from poe2db.tw."""

from __future__ import annotations

import functools
import html as _html
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import unquote

import httpx

logger = logging.getLogger(__name__)

NAV_SLUGS = frozenset(
    {
        "Items",
        "Gem",
        "Skill_Gems",
        "Support_Gems",
        "Spirit_Gems",
        "Modifiers",
        "Desecrated_Modifiers",
        "Crafting",
        "Quest",
        "Ascendancy_class",
        "passive-skill-tree",
        "Waystones",
        "patreon",
    }
)

GLOSSARY_PAGES = (
    "Ascendancy_class",
    "Skill_Gems",
    "Support_Gems",
    "Spirit_Gems",
    "Unique_item",
)

# href may come after other attributes (poe2db writes class= and data-hover= first);
# bounded quantifiers keep the scan linear on hostile pages
_LINK_RE = re.compile(
    r'<a\b[^>]{0,1024}?\bhref=["\']((?:/(?:cn|tw)/)?[A-Za-z0-9_%\'-]{1,128})["\'][^>]{0,1024}>(.{0,400}?)</a>',
    re.S,
)
_ASCII_LETTER = re.compile(r"[A-Za-z]")
_ENGLISH_OK = re.compile(r"[A-Za-z0-9 '\-:,]{1,80}")
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[一-鿿]")
_SLUG_RE = re.compile(r"^(?:/(?:cn|tw)/)?([A-Za-z0-9_%'-]+)$")

BUNDLED_PATH = Path(__file__).resolve().parent.parent / "seed" / "cn_glossary.json"


def parse_poe2db_links(page_html: str) -> dict[str, str]:
    """CN text → English name for every <a> link on a poe2db.tw page."""
    out: dict[str, str] = {}
    for text, english in parse_poe2db_pairs(page_html):
        out.setdefault(text, english)
    return out


def parse_poe2db_pairs(page_html: str) -> list[tuple[str, str]]:
    """Every (CN text, English name) link occurrence on a poe2db.tw page, in page order."""
    out: list[tuple[str, str]] = []
    for href, body in _LINK_RE.findall(page_html):
        m = _SLUG_RE.match(href)
        if not m:
            continue
        slug = m.group(1)
        if slug in NAV_SLUGS:
            continue
        text = _html.unescape(re.sub(r"<[^>]+>", "", body)).strip()
        # CN side: Chinese only (drops language switchers like "CN 简体中文")
        if not (2 <= len(text) <= 20) or not _CJK_RE.search(text) or _ASCII_LETTER.search(text):
            continue
        english = unquote(slug).replace("_", " ")
        if not _ENGLISH_OK.fullmatch(english):  # Traditional-Chinese slugs, %0A, %3C, ...
            continue
        out.append((text, english))
        if " " in text:  # "unique name + base type": the unique's own name matches far more often
            out.append((text.split(" ", 1)[0], english))
    return out


def _resolve(pairs: list[tuple[str, str]]) -> dict[str, str]:
    """CN → EN, dropping stray labels: poe2db links tab/category labels (元素, 秘术) to class
    pages too, so when several CN terms point at one English name only the CN term used most
    often for it is kept (ties: first seen); each CN term keeps its first English name."""
    counts = Counter(pairs)
    best: dict[str, str] = {}
    for (cn, en), n in counts.items():  # insertion order = first seen
        cur = best.get(en)
        if cur is None or n > counts[(cur, en)]:
            best[en] = cn
    keep = {(cn, en) for en, cn in best.items()}
    out: dict[str, str] = {}
    for cn, en in pairs:
        if (cn, en) in keep:
            out.setdefault(cn, en)
    return out


def fetch_glossary(
    client: httpx.Client,
    *,
    base: str = "https://poe2db.tw/cn/",
    sleep: Callable[[float], object] = time.sleep,
) -> dict[str, str]:
    """Fetch every GLOSSARY_PAGES page and merge their link maps (first wins)."""
    pairs: list[tuple[str, str]] = []
    for i, page in enumerate(GLOSSARY_PAGES):
        if i:
            sleep(2.0)
        resp = client.get(base + page)
        if resp.status_code != 200:
            logger.warning("glossary page %s returned HTTP %d, skipped", page, resp.status_code)
            continue
        pairs.extend(parse_poe2db_pairs(resp.text))
    return _resolve(pairs)


GLOSSARY_BASES = ("https://poe2db.tw/cn/", "https://poe2db.tw/tw/")


def fetch_all_glossaries(
    client: httpx.Client,
    *,
    bases: tuple[str, ...] = GLOSSARY_BASES,
    sleep: Callable[[float], object] = time.sleep,
) -> dict[str, str]:
    """Fetch every GLOSSARY_PAGES page from each base and merge (earlier base wins)."""
    out: dict[str, str] = {}
    for i, base in enumerate(bases):
        if i:
            sleep(2.0)
        logger.info("fetching glossary from %s", base)
        for cn, en in fetch_glossary(client, base=base, sleep=sleep).items():
            out.setdefault(cn, en)
    return out


@functools.lru_cache(maxsize=4)
def _load_cached(path_str: str, _version: tuple[int, int]) -> dict[str, str]:
    path = Path(path_str)
    if not path.exists():
        logger.warning("glossary file %s missing", path)
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in data.items()}


def load_glossary(path: Path | None = None) -> dict[str, str]:
    """Load the bundled CN→EN glossary (missing file → {}).

    Cached per file modification time, so a `poe2gp glossary refresh` is picked up by long-running
    processes; callers get their own copy."""
    p = path or BUNDLED_PATH
    try:
        st = p.stat()
        version = (st.st_mtime_ns, st.st_size)
    except OSError:
        version = (-1, -1)
    return dict(_load_cached(str(p), version))


def save_glossary(mapping: Mapping[str, str], path: Path) -> None:
    """Write the glossary as sorted JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(dict(sorted(mapping.items())), ensure_ascii=False, indent=1),
        encoding="utf-8",
    )


def terms_in(text: str, glossary: Mapping[str, str], cap: int = 150) -> list[tuple[str, str]]:
    """(cn, en) pairs whose cn occurs in text, longest cn first, at most cap."""
    hits = [(cn, en) for cn, en in glossary.items() if cn in text]
    hits.sort(key=lambda pair: len(pair[0]), reverse=True)
    return hits[:cap]


def _cover(run: str, glossary: Mapping[str, str]) -> list[str] | None:
    """English names for a run of Chinese characters fully covered by glossary terms, else None.

    A term is never replaced inside an unknown word: "仪式行者" must not become "仪式Monk"."""
    best: list[list[str] | None] = [None] * (len(run) + 1)
    best[0] = []
    for i in range(len(run)):
        prev = best[i]
        if prev is None:
            continue
        for j in range(len(run), i, -1):  # longest term first
            en = glossary.get(run[i:j])
            if en is not None and (best[j] is None or len(prev) + 1 < len(best[j] or [])):
                best[j] = [*prev, en]
    return best[len(run)]


def to_english(name: str, glossary: Mapping[str, str]) -> str:
    """Map Chinese parts of a name to English, only where a whole run of Chinese characters is
    made of glossary terms; anything else stays as the model wrote it. Non-CJK passes through."""
    if not _CJK_RE.search(name):
        return name

    def sub(m: re.Match[str]) -> str:
        names = _cover(m.group(0), glossary)
        return f" {' '.join(names)} " if names else m.group(0)

    return re.sub(r"\s+", " ", _CJK_RUN.sub(sub, name)).strip()
