"""Resolve a goal "source" (pasted text and/or a link) into a PoB code for the planner.

A goal may come from a pobb.in link, a raw code, a YouTube/forum page that holds the link,
or a site we cannot read (poe.ninja & friends). The resolver never imports FastAPI so the
CLI and tests can use it; fetching goes through the injected factory, like pob_import_routes.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from poe2gp.research.pob import find_codes, pobb_links
from poe2gp.research.urls import canonical_url, classify_kind
from poe2gp.web.pob_import_routes import (
    MAX_SOURCE_CHARS,
    ImportProblem,
    code_from_source,
    pobb_page_url,
)

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>\"'\[\]()]+", re.IGNORECASE)
_SCHEME_RE = re.compile(r"https?://", re.IGNORECASE)
_ANY_LINK_RE = re.compile(r"https?://\S+|(?:www\.)?pobb\.in/\S+", re.IGNORECASE)
_FORUM_THREAD_RE = re.compile(r"^/forum/view-thread/([0-9]+)(?:/page/([0-9]+))?(?:/|$)")
# hosts whose pages are read to find the pobb.in link (step 4) or never read (step 5)
_PAGE_HOSTS = (
    "youtube.com",
    "youtu.be",
    "pathofexile.com",
    "poe.ninja",
    "maxroll.gg",
    "mobalytics.gg",
    "moba.lol",
)
_MANUAL_SITES: tuple[tuple[str, str], ...] = (
    ("poe.ninja", "poe.ninja"),
    ("maxroll.gg", "Maxroll"),
    ("mobalytics.gg", "Mobalytics"),
    ("moba.lol", "Mobalytics"),  # Mobalytics' short links
)
_READ_FAILED = (
    "Could not read that page right now. Try again later, "
    "or paste the PoB code or pobb.in link from it."
)
_UNSUPPORTED = (
    "That site is not supported. Paste a pobb.in link, a YouTube video, a "
    "pathofexile.com forum thread or the PoB code."
)
_UNSAFE_EDGE_CHARS = " -–—:|*#>[]()\t"


@dataclass(frozen=True)
class GoalCode:
    """A resolved goal: the PoB code, where it came from and how to label it."""

    code: str
    url: str | None  # link shown next to the goal
    label: str  # "" or the page title, at most 200 characters


@dataclass(frozen=True)
class BuildLink:
    """A candidate pobb.in link on a page, with the page's own wording as context."""

    url: str
    text: str


class GoalNeedsChoice(Exception):
    """The page holds several builds: ask the user which one is the goal."""

    def __init__(self, *, title: str, choices: list[BuildLink]) -> None:
        super().__init__(title)
        self.title = title
        self.choices = choices


class GoalNeedsPaste(Exception):
    """The page cannot be read: ask the user to paste the code or pobb.in link."""

    def __init__(self, *, site: str, link: str, message: str, links: list[BuildLink]) -> None:
        super().__init__(message)
        self.site = site
        self.link = link
        self.message = message
        self.links = links


def clean_link(value: str) -> str | None:
    """The stripped link if it is a sane http(s) URL, else None (so bad pastes are dropped)."""
    s = value.strip()
    if not s or len(s) > 2000 or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 0x7F for ch in s):
        return None
    try:
        parts = urlsplit(s)
    except ValueError:
        return None
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        return None
    return s


def urls_in(text: str) -> list[str]:
    """Clean http(s) links in ``text``, in order, deduped; trailing punctuation dropped."""
    seen: set[str] = set()
    out: list[str] = []
    for match in _URL_RE.findall(text):
        url = clean_link(match.rstrip(".,;:!?*"))
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def _host_of(url: str) -> str:
    """Lowercased host of a URL; "" when it cannot be parsed (never raises)."""
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _host_matches(host: str, domain: str) -> bool:
    return bool(host) and (host == domain or host.endswith("." + domain))


def _manual_site(host: str) -> str | None:
    """Site name for a host we never fetch, else None."""
    for domain, name in _MANUAL_SITES:
        if _host_matches(host, domain):
            return name
    return None


def _single_link(text: str) -> str | None:
    """The link when the whole text is exactly one link, else None.

    A known host without a scheme is completed with ``https://`` so the result is the
    URL that gets fetched, stored and shown.
    """
    if any(ch.isspace() for ch in text):
        return None
    if _SCHEME_RE.match(text):
        return clean_link(text)
    host = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].lower()
    if any(_host_matches(host, d) for d in _PAGE_HOSTS):
        return "https://" + text
    return None


def link_context(text: str, url: str, n: int) -> str:
    """The page's own wording around a build link, so choices are recognisable.

    Falls back to the nearest earlier non-empty line (at most 3 back), then "Build n".
    """
    lines = text.splitlines()
    paste_id = re.escape(url.rsplit("/", 1)[-1])
    # pages also write pobb.in/<id> without the scheme; the id must not be a prefix of another
    mine = re.compile(rf"pobb\.in/{paste_id}(?![A-Za-z0-9_-])", re.IGNORECASE)
    idx = next((i for i, line in enumerate(lines) if mine.search(line)), None)
    candidates = [idx] if idx is not None else []
    for i in range((idx or 0) - 1, -1, -1):
        if len(candidates) == 4 or pobb_links(lines[i]):
            break  # that wording belongs to the build before this one
        if lines[i].strip():
            candidates.append(i)
    for i in candidates:
        ctx = _ANY_LINK_RE.sub(" ", lines[i])
        ctx = ctx.strip(_UNSAFE_EDGE_CHARS).strip()
        if ctx:
            return ctx[:120]
    return f"Build {n}"


_MANUAL_MESSAGE = (
    "{site} does not allow other sites to read its pages. Open the link, copy the Path "
    "of Building code or pobb.in link there, and paste it below."
)


def _readable_page(url: str) -> str | None:
    """The page to fetch for a YouTube video or a pathofexile.com forum thread, else None.

    The URL is rebuilt from its id: fetching the pasted text would let "/../" segments reach
    paths that the robots.txt check never saw.
    """
    canonical = canonical_url(url)
    if classify_kind(canonical) == "youtube":
        return canonical if canonical.startswith("https://www.youtube.com/watch?v=") else None
    if _host_of(canonical) not in ("pathofexile.com", "www.pathofexile.com"):
        return None
    match = _FORUM_THREAD_RE.match(urlsplit(canonical).path)
    if not match:
        return None
    page = f"/page/{match[2]}" if match[2] else ""
    return f"https://www.pathofexile.com/forum/view-thread/{match[1]}{page}"


def _fetch(url: str, factory: Callable[[], Any]) -> Any:
    """Fetch via the injected factory; the fetcher is always closed, like pob import."""
    fetcher = factory()
    try:
        return fetcher.fetch(url)
    except Exception:
        logger.exception("goal source: fetching %s failed", url)
        raise ImportProblem(_READ_FAILED) from None
    finally:
        close = getattr(fetcher, "close", None)
        if callable(close):
            close()


def _other_builds(page: str) -> list[BuildLink]:
    """Step 5 site links found on the page, as fallbacks (deduped, in order, at most 5)."""
    seen: set[str] = set()
    out: list[BuildLink] = []
    for u in urls_in(page):
        site = _manual_site(_host_of(u))
        if site and u not in seen:
            seen.add(u)
            out.append(BuildLink(url=u, text=site))
            if len(out) == 5:
                break
    return out


def _from_page(url: str, factory: Callable[[], Any]) -> GoalCode:
    doc = _fetch(url, factory)
    page = getattr(doc, "text", "") or ""
    status = getattr(doc, "status", "")
    moved = _manual_site(_host_of(getattr(doc, "final_url", None) or ""))
    if status != "ok" or not page.strip() or moved:
        logger.info("goal source: %s not usable (status %r)", url, status)
        raise ImportProblem(_READ_FAILED)
    title = (getattr(doc, "title", None) or "").strip()[:200]
    links = pobb_links(page)
    if len(links) == 1:
        code, code_url = code_from_source(links[0], factory)
        return GoalCode(code=code, url=code_url, label=title)
    if links:
        raise GoalNeedsChoice(
            title=title,
            choices=[
                BuildLink(url=u, text=link_context(page, u, n))
                for n, u in enumerate(links[:12], start=1)
            ],
        )
    raise GoalNeedsPaste(
        site="",
        link=url,
        message=(
            "No pobb.in link was found on that page. Open the build, copy its Path of Building "
            "code or pobb.in link, and paste it below."
        ),
        links=_other_builds(page),
    )


def resolve_goal(source: str, link: str, factory: Callable[[], Any]) -> GoalCode:
    """(code, url, label) for the pasted text/link; raises ImportProblem, GoalNeedsChoice
    or GoalNeedsPaste when the source needs the user."""
    text = source.strip()
    # 0. a link on its own, or a shared "title + link", is that link
    if not text and (cleaned := clean_link(link)):
        text = cleaned
    elif not find_codes(text) and any(ch.isspace() for ch in text):
        found = pobb_links(text) or urls_in(text)
        if len(found) == 1:
            text = found[0]
    # 1. empty or too long: code_from_source raises the right message
    if not text or len(text) > MAX_SOURCE_CHARS:
        code, url = code_from_source(text, factory)
        return GoalCode(code=code, url=url, label="")
    # 2. a pobb.in link on its own; the player/guide link it was copied from wins as the source
    if pobb_page_url(text):
        code, url = code_from_source(text, factory)
        return GoalCode(code=code, url=clean_link(link) or url, label="")
    single = _single_link(text)
    one_word = not any(ch.isspace() for ch in text)
    if single is None and one_word and ("." in text or ":" in text) and not find_codes(text):
        raise ImportProblem(_UNSUPPORTED)  # an address without a scheme; codes have no "." or ":"
    # 3. a code in the text, or text that is not one link: take the code, keep a link
    if find_codes(text) or single is None:
        code, _ = code_from_source(text, factory)
        found = urls_in(text)
        url = clean_link(link) or (found[0] if found else None)
        return GoalCode(code=code, url=url, label="")
    # 4. YouTube watch / PoB forum thread: read the page for its pobb.in link
    page_url = _readable_page(single)
    if page_url:
        return _from_page(page_url, factory)
    # 5. sites we cannot read: ask for a paste, without fetching
    site = _manual_site(_host_of(single))
    if site:
        raise GoalNeedsPaste(
            site=site, link=single, links=[], message=_MANUAL_MESSAGE.format(site=site)
        )
    # 6. anything else
    raise ImportProblem(_UNSUPPORTED)
