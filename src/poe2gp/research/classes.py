"""Clean class/ascendancy values extracted from research pages (G2).

Sources combine values that can never match a PoB, e.g. the ascendancy "Mercenary/Warrior"
for a build called "Banner Bot". `normalize_class_fields` splits such combined values and
maps them onto the classes and ascendancies of the bundled PoB trees (static/tree/*.json).
"""

from __future__ import annotations

import functools
import json
import logging
import re
from pathlib import Path

__all__ = ["class_ascendancy_map", "normalize_class_fields"]

logger = logging.getLogger(__name__)

_TREE_DIR = Path(__file__).resolve().parent.parent / "static" / "tree"

# "/", ",", "&", "+", " or ", " and " (case-insensitive) with optional surrounding spaces
_SEPARATORS = re.compile(r"\s*(?:/|,|&|\+|\bor\b|\band\b)\s*", re.IGNORECASE)


@functools.lru_cache(maxsize=1)
def class_ascendancy_map() -> dict[str, list[str]]:
    """{class: [ascendancies]}: the union of the "classes" keys of every bundled tree file."""
    merged: dict[str, list[str]] = {}
    for path in sorted(_TREE_DIR.glob("0_*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("tree file %s unreadable: %s", path.name, exc)
            continue
        for klass, ascendancies in (data.get("classes") or {}).items():
            bucket = merged.setdefault(str(klass), [])
            for asc in ascendancies or []:
                if str(asc) not in bucket:
                    bucket.append(str(asc))
    return merged


def _canonical_tables() -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """(lower -> canonical class, lower -> canonical ascendancy, lower -> its class)."""
    classes: dict[str, str] = {}
    ascensions: dict[str, str] = {}
    asc_class: dict[str, str] = {}
    for klass, ascendancies in class_ascendancy_map().items():
        classes[klass.lower()] = klass
        for asc in ascendancies:
            ascensions[asc.lower()] = asc
            asc_class[asc.lower()] = klass
    return classes, ascensions, asc_class


def _parts(value: str) -> list[str]:
    return [p.strip() for p in _SEPARATORS.split(value.strip()) if p.strip()]


def normalize_class_fields(
    class_name: str | None, ascendancy: str | None
) -> tuple[str | None, str | None]:
    """Reduce combined class/ascendancy values to one PoB-matchable (class, ascendancy).

    - a single known ascendancy gets its canonical casing and, when `class_name` is empty,
      its class; several parts keep only the first known ascendancy (and its class);
    - parts that are only class names clear the ascendancy and fill an empty `class_name`
      with the first class part;
    - a single unknown value (a new ascendancy the trees do not know yet) is kept unchanged;
      several parts with no known ascendancy and no class clear the ascendancy;
    - a `class_name` containing separators keeps its first known class, else stays unchanged.
    """
    classes, ascendancies, asc_class = _canonical_tables()
    cls = (class_name or "").strip() or None
    asc = (ascendancy or "").strip() or None

    if cls is not None and len(_parts(cls)) > 1:
        first_known = next((classes[p.lower()] for p in _parts(cls) if p.lower() in classes), None)
        if first_known is not None:
            cls = first_known

    if asc is not None:
        parts = _parts(asc)
        known = [p for p in parts if p.lower() in ascendancies]
        if known:
            first = known[0]
            asc = ascendancies[first.lower()]
            if cls is None:
                cls = asc_class[first.lower()]
        elif len(parts) == 1 and parts[0].lower() in classes:
            # a lone class name in the ascendancy field: it is not one
            asc = None
            if cls is None:
                cls = classes[parts[0].lower()]
        elif len(parts) > 1:
            # class names only (or nothing known): drop the ascendancy, fill an empty class
            first_class = next((classes[p.lower()] for p in parts if p.lower() in classes), None)
            if first_class is not None and cls is None:
                cls = first_class
            asc = None
        # a single unknown value is kept unchanged (falls through)

    return cls, asc
