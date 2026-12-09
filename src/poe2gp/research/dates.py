"""Publish-date extraction from fetched HTML (meta tags, JSON-LD, <time>)."""

from __future__ import annotations

import re

from poe2gp.research.score import parse_ts

_META_TAG = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_ATTR = re.compile(r"""([a-zA-Z_:.\-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
# most trustworthy first; modified/updated dates are deliberately absent
_DATE_KEYS = (
    "article:published_time",
    "og:article:published_time",
    "og:published_time",
    "datepublished",
    "dc.date.issued",
    "dc.date.created",
    "dcterms.created",
    "dcterms.issued",
    "citation_publication_date",
    "citation_date",
    "parsely-pub-date",
    "sailthru.date",
    "pubdate",
    "publishdate",
    "publish_date",
    "dc.date",
    "date",
)
_JSON_LD = re.compile(r'"datePublished"\s*:\s*"([^"]{6,40})"')
_TIME_TAG = re.compile(r"""<time\b[^>]*\bdatetime=["']([^"']+)["']""", re.IGNORECASE)
_SCAN_LIMIT = 200_000


def _usable(value: str | None) -> str | None:
    value = (value or "").strip()
    return value if value and parse_ts(value) is not None else None


def extract_published_date(raw: str) -> str | None:
    """The page's own publish date (as written), or None.

    Order: publish-date meta tags, JSON-LD `datePublished`, the first `<time datetime>`.
    """
    head = raw[:_SCAN_LIMIT]
    found: dict[str, str] = {}
    for tag in _META_TAG.finditer(head):
        attrs = {
            m.group(1).lower(): (m.group(2) or m.group(3) or "")
            for m in _ATTR.finditer(tag.group(0))
        }
        key = (attrs.get("property") or attrs.get("name") or attrs.get("itemprop") or "").lower()
        content = attrs.get("content")
        if key in _DATE_KEYS and content and key not in found:
            found[key] = content
    for key in _DATE_KEYS:
        if (date := _usable(found.get(key))) is not None:
            return date
    for pattern in (_JSON_LD, _TIME_TAG):
        m = pattern.search(head)
        if m is not None and (date := _usable(m.group(1))) is not None:
            return date
    return None
