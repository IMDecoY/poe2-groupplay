"""Site watch: sitemap-driven build pages queued ahead of the ranked search candidates.

Some build sites allow crawling (DevilCat's robots is "Allow: /") but surface poorly in the
search engines, so every normal run reads their sitemap and queues fresh build pages first.
Pages unchanged since their last fetch are skipped later by the pipeline's content-hash logic.
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from poe2gp.research.netguard import is_public_url
from poe2gp.research.types import FetchedDoc
from poe2gp.research.urls import canonical_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SiteWatch:
    """One watched site: read `sitemap_url` and keep `path_prefix` pages not matching `exclude`."""

    host: str
    sitemap_url: str
    path_prefix: str  # only pages under this path are candidates, e.g. "/builds/"
    exclude: tuple[str, ...]  # regexes matched against the path (en duplicates, index pages, ...)
    max_per_run: int = 15


SITE_WATCH: tuple[SiteWatch, ...] = (
    SiteWatch(
        host="devilcatpoe.com",
        sitemap_url="https://devilcatpoe.com/sitemap.xml",
        path_prefix="/builds/",
        # /en/ duplicates of the zh-TW originals, class-* index pages, *-leveling guides
        # the /builds/ index itself, /en/ duplicates of the zh-TW originals, class-* index pages,
        # *-leveling guides
        exclude=(r"^/builds/?$", r"(^|/)en(/|$)", r"/class-[^/]*", r"-leveling/?$"),
    ),
)


class _SiteFetcher(Protocol):
    """The pipeline's fetch path: robots guards, host blocks and netguard live inside."""

    def fetch(self, url: str, snippet: str | None = None) -> FetchedDoc: ...


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_sitemap(xml: str) -> list[str]:
    """All <loc> URLs of one sitemap document (namespace-tolerant).

    A sitemap-index nested beyond one level is not followed: its locs would only be other
    sitemap URLs, which the path filter drops anyway."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        logger.warning("site watch: sitemap parse failed: %s", exc)
        return []
    locs: list[str] = []
    for el in root.iter():
        if _local(el.tag) == "loc" and el.text and el.text.strip():
            locs.append(el.text.strip())
    return locs


def _keep(url: str, site: SiteWatch) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if host != site.host and not host.endswith("." + site.host):
        return False
    path = parts.path or ""
    if not path.startswith(site.path_prefix):
        return False
    if any(re.search(pattern, path) for pattern in site.exclude):
        return False
    return is_public_url(url)


def watch_urls(
    fetcher: _SiteFetcher,
    sites: tuple[SiteWatch, ...] = SITE_WATCH,
    known: frozenset[str] | set[str] = frozenset(),
) -> list[str]:
    """Candidate URLs from every watched site's sitemap, deduped and capped per site.

    Pages not in `known` (URLs already stored as sources) come first, in sitemap order, so new
    guides are never crowded out by ones fetched before; known pages fill the rest of the cap
    so updated guides are re-read (the pipeline skips unchanged ones by content hash).

    The sitemap goes through the same fetcher as pages (robots + netguard inside); a failed or
    blocked sitemap is a logged skip, never an error. Never raises."""
    out: list[str] = []
    for site in sites:
        try:
            doc = fetcher.fetch(site.sitemap_url)
        except Exception as exc:  # noqa: BLE001 - a broken site must never fail the run
            logger.warning(
                "site watch: sitemap fetch failed for %s: %s: %s",
                site.host,
                type(exc).__name__,
                exc,
            )
            continue
        if doc.status != "ok":
            logger.info(
                "site watch: sitemap %s unusable (%s: %s)",
                site.sitemap_url,
                doc.status,
                doc.error or "no reason",
            )
            continue
        fresh: list[str] = []
        seen: list[str] = []
        for url in parse_sitemap(doc.text):
            canon = canonical_url(url)
            if canon in out or canon in fresh or canon in seen or not _keep(canon, site):
                continue
            (seen if canon in known else fresh).append(canon)
        kept = (fresh + seen)[: site.max_per_run]
        out.extend(kept)
        if kept:
            logger.info("site watch: %s queued %d page(s)", site.host, len(kept))
    return out
