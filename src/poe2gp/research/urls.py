from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_PARAMS = frozenset({"fbclid", "gclid", "igshid", "mc_cid", "mc_eid", "ref_src"})
_REDDIT_HOSTS = frozenset(
    {
        "reddit.com",
        "www.reddit.com",
        "old.reddit.com",
        "m.reddit.com",
        "np.reddit.com",
        "new.reddit.com",
    }
)
_YT_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    }
)
_REDDIT_THREAD = re.compile(r"^/r/([^/]+)/comments/([a-z0-9]+)(?:/|$)", re.IGNORECASE)
_YT_ID = re.compile(r"^[A-Za-z0-9_-]{6,20}$")

_GUIDE_DOMAINS = (
    "maxroll.gg",
    "mobalytics.gg",
    "boostmatch.gg",
    "poebuilds.cc",
    "poe-vault.com",
    "game8.co",
    "fextralife.com",
)
_WIKI_DOMAINS = ("poe2wiki.net", "poe2db.tw")


def _is_tracking(name: str) -> bool:
    low = name.lower()
    return low.startswith("utm_") or low in _TRACKING_PARAMS


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _youtube_id(host: str, path: str, query: str) -> str | None:
    if host == "youtu.be":
        vid = path.strip("/").split("/")[0]
        return vid if _YT_ID.match(vid) else None
    if host in _YT_HOSTS:
        if path == "/watch":
            vid = dict(parse_qsl(query)).get("v", "")
            return vid if _YT_ID.match(vid) else None
        parts = path.strip("/").split("/")
        if (
            len(parts) >= 2
            and parts[0] in ("shorts", "embed", "live", "v")
            and _YT_ID.match(parts[1])
        ):
            return parts[1]
    return None


def canonical_url(url: str) -> str:
    """Normalise a URL for dedupe: strip tracking params/fragments, unify reddit/youtube forms."""
    try:
        return _canonical(url)
    except ValueError:  # unparseable (bad port, broken [ipv6 ...): keep it opaque, never raise
        return url.strip()


def _canonical(url: str) -> str:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    port = parts.port  # raises ValueError when malformed

    if host in _REDDIT_HOSTS:
        m = _REDDIT_THREAD.match(path)
        if m:
            return f"https://www.reddit.com/r/{m.group(1)}/comments/{m.group(2).lower()}/"
        host = "www.reddit.com"

    vid = _youtube_id(host, path, parts.query)
    if vid:
        return f"https://www.youtube.com/watch?v={vid}"

    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _is_tracking(k)]
    )
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    scheme = parts.scheme.lower() or "https"
    netloc = host + (f":{port}" if port else "")
    return urlunsplit((scheme, netloc, path, query, ""))


def classify_kind(url: str) -> str:
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return "other"
    if host in _REDDIT_HOSTS:
        return "reddit"
    if host == "youtu.be" or host in _YT_HOSTS:
        return "youtube"
    if _host_matches(host, "pathofexile.com") and parts.path.startswith("/forum"):
        return "forum"
    if any(_host_matches(host, d) for d in _GUIDE_DOMAINS):
        return "guide"
    if any(_host_matches(host, d) for d in _WIKI_DOMAINS):
        return "wiki"
    if _host_matches(host, "poe.ninja"):
        return "ninja"
    return "other"
