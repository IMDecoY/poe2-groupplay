from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import parse_qsl, urlsplit

import httpx

from poe2gp.research._http import HostBlocks, RobotsGuard, Throttle, user_agent
from poe2gp.research.errors import RedditApiError
from poe2gp.research.types import SearchResult
from poe2gp.research.urls import canonical_url, classify_kind

if TYPE_CHECKING:
    from poe2gp.research.reddit_api import RedditApi

logger = logging.getLogger(__name__)

DEFAULT_SUBS = ("PathOfExile2", "pathofexile")
_REDDIT_WINDOWS = {"day": "day", "week": "week", "month": "month", "year": "year"}
_BLOCK_STATUSES = frozenset({301, 302, 303, 307, 308, 401, 403, 429})


class SearchSource(Protocol):
    """`after`/`before` (YYYY-MM-DD) are only passed for date-targeted (backtest) queries."""

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        time_range: str | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> list[SearchResult]: ...


def _iso_from_epoch(value: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(value), tz=UTC).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _iso_from_yyyymmdd(value: Any) -> str | None:
    if isinstance(value, str) and len(value) == 8 and value.isdigit():
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return None


def _has_host(url: str) -> bool:
    try:
        return bool(urlsplit(url).hostname)
    except ValueError:
        return False


# Engines whose queries honour `after:YYYY-MM-DD before:YYYY-MM-DD` (checked against /config).
DATE_ENGINES = ("google",)


FALLBACK_MAX_MISSES = 3


class SearxngSearch:
    def __init__(
        self,
        client: httpx.Client,
        base_url: str,
        *,
        timeout: float = 30.0,
        fallback_engines: Sequence[str] = ("bing", "yahoo", "yandex"),
    ) -> None:
        self._client = client
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._date_engines: list[str] | None = None
        # engines retried when the default (or date-pinned) set returns nothing: SearXNG's
        # default engines get rate-limited/CAPTCHA'd and suspended during research bursts
        self._fallback = tuple(fallback_engines)
        self._fallback_misses = 0  # consecutive fallbacks that found nothing either
        self._last_unresponsive = False
        self._last_ok = False

    def date_engines(self) -> list[str]:
        """Enabled SearXNG engines that understand date operators (cached; [] if unknown)."""
        if self._date_engines is None:
            enabled: list[str] = []
            try:
                resp = self._client.get(f"{self._base}/config", timeout=self._timeout)
                resp.raise_for_status()
                names = {
                    str(e.get("name", "")).lower()
                    for e in resp.json().get("engines", [])
                    if isinstance(e, dict) and e.get("enabled", True)
                }
                enabled = [e for e in DATE_ENGINES if e in names]
            except (httpx.HTTPError, ValueError, AttributeError) as exc:
                logger.warning("SearXNG /config unavailable (%s); no date-pinned search", exc)
            self._date_engines = enabled
            if not enabled:
                logger.warning("no date-capable SearXNG engine enabled; results are date-filtered")
        return self._date_engines

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        time_range: str | None = None,
        categories: str = "general",
        after: str | None = None,
        before: str | None = None,
        language: str = "en",
        engines: Sequence[str] | None = None,
    ) -> list[SearchResult]:
        out = self._search(
            query,
            limit=limit,
            time_range=time_range,
            categories=categories,
            after=after,
            before=before,
            language=language,
            engines=engines,
        )
        if out or engines is not None or categories != "general" or not self._fallback:
            return out
        # only when SearXNG answered but some engines failed (rate limit/CAPTCHA/suspended):
        # not when SearXNG itself is down, and not for queries that simply have no results;
        # stop after FALLBACK_MAX_MISSES empty fallbacks so Bing is not hammered as well
        if not (self._last_ok and self._last_unresponsive):
            return out
        if self._fallback_misses >= FALLBACK_MAX_MISSES:
            return out
        logger.info("SearXNG returned nothing for %r; retrying with %s", query, self._fallback)
        if after:  # the fallback engines ignore date operators: bias towards the month instead
            try:
                query = f"{query} {datetime.strptime(after, '%Y-%m-%d'):%B %Y}"
            except ValueError:
                pass
        retried = self._search(
            query,
            limit=limit,
            time_range=time_range,
            categories=categories,
            language=language,
            engines=self._fallback,
        )
        self._fallback_misses = 0 if retried else self._fallback_misses + 1
        return retried

    def _search(
        self,
        query: str,
        *,
        limit: int,
        time_range: str | None,
        categories: str,
        after: str | None = None,
        before: str | None = None,
        language: str,
        engines: Sequence[str] | None,
    ) -> list[SearchResult]:
        pinned = False
        date_engs: Sequence[str] = ()
        if (after or before) and categories == "general" and engines is None:
            date_engs = self.date_engines()
            if date_engs:
                pinned = True
                operators = " ".join(
                    x
                    for x in (
                        f"after:{after}" if after else "",
                        f"before:{before}" if before else "",
                    )
                    if x
                )
                query = f"{query} {operators}"
            elif after:
                # no engine honours date operators: bias the query towards that month instead
                try:
                    query = f"{query} {datetime.strptime(after, '%Y-%m-%d'):%B %Y}"
                except ValueError:
                    pass
        params = {
            "q": query,
            "format": "json",
            "categories": categories,
            "language": language,
        }
        if pinned:
            params["engines"] = ",".join(date_engs)
        elif engines:
            params["engines"] = ",".join(engines)
        if time_range:
            params["time_range"] = time_range
        self._last_ok = self._last_unresponsive = False
        try:
            resp = self._client.get(f"{self._base}/search", params=params, timeout=self._timeout)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("SearXNG search failed for %r: %s", query, exc)
            return []
        if not isinstance(data, dict):
            return []
        self._last_ok = True
        self._last_unresponsive = bool(data.get("unresponsive_engines"))
        out: list[SearchResult] = []
        for item in data.get("results", []):
            raw_url = item.get("url")
            if not isinstance(raw_url, str) or not _has_host(raw_url):
                continue  # SearXNG occasionally emits host-less/malformed links (http:///go/...)
            engines = item.get("engines") or []
            out.append(
                SearchResult(
                    url=canonical_url(raw_url),
                    title=(item.get("title") or "").strip(),
                    snippet=(item.get("content") or "").strip(),
                    published_at=item.get("publishedDate") or None,
                    kind=classify_kind(raw_url),
                    engine=item.get("engine") or (engines[0] if engines else "searxng"),
                    extra={
                        "engines": engines,
                        "category": item.get("category"),
                        "length": item.get("length"),
                        "date_pinned": pinned,
                        "author": item.get("author") or None,
                    },
                )
            )
            if len(out) >= limit:
                break
        return out


class ChineseSearch:
    """Chinese-language web search through SearXNG with CN-capable engines."""

    def __init__(
        self,
        searxng: SearxngSearch,
        engines: Sequence[str] = ("yandex", "quark", "bing", "360search"),
    ) -> None:
        self._searxng = searxng
        self.engines = tuple(engines)

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        time_range: str | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> list[SearchResult]:
        return self._searxng.search(
            query,
            limit=limit,
            time_range=time_range,
            after=after,
            before=before,
            language="zh-CN",
            engines=list(self.engines),
        )


def _api_plans(time_range: str | None, after: str | None, today: date) -> list[tuple[str, str]]:
    """(sort, t) pairs for the Reddit API. Windowed (backtest) queries use sort=new with a `t`
    reaching back to the window start, plus top/year; the pipeline's date gate drops the rest."""
    if not after:
        return [("new", _REDDIT_WINDOWS.get(time_range or "month", "month"))]
    try:
        age = (today - date.fromisoformat(after[:10])).days
    except ValueError:
        return [("new", "all"), ("top", "year")]
    for limit_days, t in ((1, "day"), (7, "week"), (31, "month"), (366, "year")):
        if age <= limit_days:
            return [("new", t), ("top", "year")]
    return [("new", "all"), ("top", "all")]


class RedditSearch:
    """Reddit Data API search when configured (primary); else old.reddit.com JSON (best effort)
    with a SearXNG `site:` fallback."""

    def __init__(
        self,
        client: httpx.Client,
        searxng: SearxngSearch | None = None,
        *,
        contact: str = "",
        subs: Sequence[str] = DEFAULT_SUBS,
        throttle: Throttle | None = None,
        base_url: str = "https://old.reddit.com",
        timeout: float = 15.0,
        robots: RobotsGuard | None = None,
        host_blocks: HostBlocks | None = None,
        api: RedditApi | None = None,
        today: Callable[[], date] = lambda: datetime.now(UTC).date(),
    ) -> None:
        self._api = api
        self._today = today
        self._client = client
        self._searxng = searxng
        self._subs = tuple(subs)
        self._throttle = throttle or Throttle(2.0)
        self._base = base_url.rstrip("/")
        self._ua = user_agent(contact)
        self._timeout = timeout
        self._blocked = False
        self._robots = robots or RobotsGuard(client, self._ua, self._throttle, timeout=timeout)
        self._host_blocks = host_blocks or HostBlocks()
        self._host = urlsplit(self._base).netloc

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        time_range: str | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> list[SearchResult]:
        window = "all" if (after or before) else _REDDIT_WINDOWS.get(time_range or "month", "month")
        results: list[SearchResult] = []
        # once reddit blocked us (or robots.txt forbids the API), stay on the fallback
        direct_ok = not (self._blocked or self._host_blocks.is_blocked(self._host))
        api_ok = self._api is not None
        for sub in self._subs:
            found: list[SearchResult] | None = None
            if api_ok:
                found = self._via_api(sub, query, limit, time_range, after)
                if found is None:
                    api_ok = False  # failed: no more API calls in this search
            if found is None and direct_ok:
                found = self._direct(sub, query, window, limit)
                if found is None:
                    direct_ok = False  # blocked: don't keep hammering reddit this call
            if found is None:
                found = self._fallback(sub, query, limit, time_range, after, before)
            results.extend(found)
        seen: set[str] = set()
        deduped = []
        for r in results:
            if r.url not in seen:
                seen.add(r.url)
                deduped.append(r)
        return deduped

    def _via_api(
        self, sub: str, query: str, limit: int, time_range: str | None, after: str | None
    ) -> list[SearchResult] | None:
        """None = the API failed (logged); the caller uses the old chain."""
        assert self._api is not None
        found: list[SearchResult] = []
        # windowed (backtest) queries: ask for a full page, the date gate filters afterwards
        api_limit = 100 if after else limit
        try:
            for sort, t in _api_plans(time_range, after, self._today()):
                found.extend(self._api.search(sub, query, sort=sort, t=t, limit=api_limit))
        except (RedditApiError, httpx.HTTPError) as exc:
            logger.warning(
                "Reddit API search failed for r/%s (%s); using the fallback chain", sub, exc
            )
            return None
        return found

    def _direct(self, sub: str, query: str, window: str, limit: int) -> list[SearchResult] | None:
        api_url = f"{self._base}/r/{sub}/search.json"
        if not self._robots.allowed(api_url):
            self._blocked = True
            logger.info("robots.txt forbids Reddit search; using the SearXNG fallback")
            return None
        self._throttle.wait(self._host)
        params = {"q": query, "restrict_sr": "1", "sort": "new", "t": window, "limit": str(limit)}
        try:
            resp = self._client.get(
                api_url,
                params=params,
                headers={"User-Agent": self._ua},
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            logger.warning("Reddit search network error for r/%s: %s", sub, exc)
            return None
        if resp.status_code in _BLOCK_STATUSES:
            self._blocked = True
            self._host_blocks.add(self._host)
            logger.warning(
                "Reddit search blocked (HTTP %s) for r/%s; using the SearXNG fallback from now on",
                resp.status_code,
                sub,
            )
            return None
        if resp.status_code != 200:
            logger.warning("Reddit search HTTP %s for r/%s", resp.status_code, sub)
            return None
        try:
            children = resp.json()["data"]["children"]
        except (ValueError, KeyError, TypeError):
            logger.warning("Reddit search returned unparseable body for r/%s", sub)
            return None
        out: list[SearchResult] = []
        for child in children:
            d = child.get("data", {}) if isinstance(child, dict) else {}
            permalink = d.get("permalink")
            if not permalink:
                continue
            out.append(
                SearchResult(
                    url=canonical_url(f"https://www.reddit.com{permalink}"),
                    title=(d.get("title") or "").strip(),
                    snippet=(d.get("selftext") or "").strip()[:500],
                    published_at=_iso_from_epoch(d.get("created_utc")),
                    kind="reddit",
                    engine="reddit",
                    extra={
                        "subreddit": d.get("subreddit") or sub,
                        "score": d.get("score"),
                        "num_comments": d.get("num_comments"),
                        "author": d.get("author"),
                    },
                )
            )
            if len(out) >= limit:
                break
        return out

    def _fallback(
        self,
        sub: str,
        query: str,
        limit: int,
        time_range: str | None,
        after: str | None = None,
        before: str | None = None,
    ) -> list[SearchResult]:
        if self._searxng is None:
            return []
        found = self._searxng.search(
            f"site:reddit.com/r/{sub} {query}",
            limit=limit,
            time_range=time_range,
            after=after,
            before=before,
        )
        for r in found:
            r.extra["fallback"] = "searxng"
        return found


def _default_ytdlp_info(url: str) -> dict[str, Any]:
    """Full (non-flat) metadata of one video, for its upload date. No download."""
    import yt_dlp
    from yt_dlp.utils import YoutubeDLError

    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return dict(ydl.extract_info(url, download=False) or {})
    except YoutubeDLError as exc:
        logger.info("yt-dlp metadata failed for %s: %s", url, exc)
        return {}


def _entry_date(entry: dict[str, Any]) -> str | None:
    return _iso_from_yyyymmdd(entry.get("upload_date")) or _iso_from_epoch(
        entry.get("timestamp") or entry.get("release_timestamp")
    )


def _yt_video_id(url: str) -> str | None:
    """Video id of a youtube.com/watch?v= or youtu.be/<id> link; None for anything else."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").removeprefix("www.").removeprefix("m.")
    if host == "youtu.be":
        vid = parts.path.strip("/").split("/")[0]
    elif host == "youtube.com" and parts.path == "/watch":
        vid = dict(parse_qsl(parts.query)).get("v", "")
    else:
        return None
    return vid or None


def _yyyymmdd(published: str | None) -> str | None:
    """A SearXNG published date (ISO date/datetime, or already YYYYMMDD) as the YYYYMMDD
    `upload_date` key that `_entry_date` reads."""
    if not published:
        return None
    compact = published[:10].replace("-", "")
    return compact if len(compact) == 8 and compact.isdigit() else None


def _day_in_range(published: str | None, after: str | None, before: str | None) -> bool:
    """Day-level check of an ISO date against [after, before] (False when undated)."""
    day = (published or "")[:10]
    if len(day) != 10:
        return False
    return (not after or day >= after) and (not before or day <= before)


class YoutubeSearch:
    """YouTube search through SearXNG's `videos` category (nothing scrapes youtube.com/results):
    only youtube.com/watch and youtu.be results survive, mapped to canonical watch URLs. With
    `after`/`before`, only videos uploaded inside that range are kept: search results often lack
    the upload date, so up to `max_probe` candidates per query get one yt-dlp metadata lookup
    each (`info_fn`)."""

    def __init__(
        self,
        search_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
        info_fn: Callable[[str], dict[str, Any]] | None = None,
        *,
        max_probe: int = 15,
        searx: SearxngSearch | None = None,
    ) -> None:
        self._search_fn = search_fn
        self._searx = searx
        self._info_fn = info_fn or _default_ytdlp_info
        self._max_probe = max_probe
        self._no_source_logged = False

    def _searx_entries(
        self,
        query: str,
        limit: int,
        *,
        after: str | None,
        before: str | None,
        time_range: str | None = None,
    ) -> list[dict[str, Any]]:
        """SearXNG video results as yt-dlp-shaped entries: only youtube.com/watch (v=) and
        youtu.be links, as canonical watch URLs, with the upload date from the result's
        published date when SearXNG carries one."""
        if self._searx is None:
            return []
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        found = self._searx.search(  # 2x: non-YouTube video hits are dropped below
            query,
            limit=limit * 2,
            categories="videos",
            time_range=time_range,
            after=after,
            before=before,
        )
        for r in found:
            vid = _yt_video_id(r.url)
            if vid is None or vid in seen:
                continue  # not a YouTube watch link, or the same video twice
            seen.add(vid)
            entry: dict[str, Any] = {
                "url": f"https://www.youtube.com/watch?v={vid}",
                "title": r.title,
            }
            upload_date = _yyyymmdd(r.published_at)
            if upload_date:
                entry["upload_date"] = upload_date
            entries.append(entry)
        return entries

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        time_range: str | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> list[SearchResult]:
        windowed = bool(after or before)
        out: list[SearchResult] = []
        probes = 0
        n = min(limit * 4, 40) if windowed else limit
        if self._search_fn is not None:
            entries = self._search_fn(query, n)
        elif self._searx is not None:
            entries = self._searx_entries(
                query, n, after=after, before=before, time_range=time_range
            )[:n]
        else:
            if not self._no_source_logged:
                self._no_source_logged = True
                logger.warning(
                    "YoutubeSearch has no search source (search_fn or searx); returning no results"
                )
            entries = []
        for entry in entries:
            vid = entry.get("id")
            url = (
                entry.get("webpage_url")
                or entry.get("url")
                or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
            )
            if not url:
                continue
            published = _entry_date(entry)
            if windowed and published is None and probes < self._max_probe:
                probes += 1
                published = _entry_date(self._info_fn(url))
            if windowed and not _day_in_range(published, after, before):
                continue  # outside the window, or no upload date we can trust
            out.append(
                SearchResult(
                    url=canonical_url(url),
                    title=(entry.get("title") or "").strip(),
                    snippet=(entry.get("description") or "").strip(),
                    published_at=published,
                    kind="youtube",
                    engine="yt-dlp" if self._search_fn is not None else "searxng",
                    extra={
                        "channel": entry.get("channel") or entry.get("uploader"),
                        "duration": entry.get("duration"),
                        "view_count": entry.get("view_count"),
                    },
                )
            )
            if len(out) >= limit:
                break
        return out
