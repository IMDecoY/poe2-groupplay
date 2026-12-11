"""Source registry: what each research source is and in which mode it runs (T34).

Every source we may read automatically is fetched in full; sources whose owners do not allow
automated reading (Reddit without API credentials, Mobalytics without written permission) are
searched for snippets only. Nothing here gets past a block: an approved source (Reddit API
credentials, `mobalytics_permitted`) plugs into the same research run via its setting.
"""

from __future__ import annotations

from typing import Any

from poe2gp.config import Settings

MODE_API = "api"
MODE_SNIPPETS = "snippets"
MODE_PERMITTED = "permitted"
MODE_TRANSCRIPTS = "transcripts"
MODE_FULL = "full"
MODE_SEARCH = "search"


def _src(
    id_: str, label: str, kind: str, mode: str, available: bool = True, reason: str = ""
) -> dict[str, Any]:
    return {
        "id": id_,
        "label": label,
        "kind": kind,
        "mode": mode,
        "available": available,
        "reason": reason,
    }


def list_sources(settings: Settings) -> list[dict[str, Any]]:
    """The research sources with their current mode, in display order.

    Each dict has ``id``, ``label``, ``kind`` (the ``sources.kind`` it produces), ``mode``,
    ``available`` and ``reason``. ``available`` is False only for a source that is switched off
    (it is not searched at all); a snippets-only source is still available. ``reason`` is ""
    unless the mode needs an explanation (e.g. "awaiting Reddit approval").

    Modes: ``api`` (official API), ``snippets`` (search-result snippets only, pages are never
    fetched), ``permitted`` (fetched with the owner's written permission), ``transcripts``
    (video title, description and subtitles), ``full`` (page fetched in full, robots.txt
    respected), ``search`` (search engines).
    """
    reddit = (
        _src("reddit", "Reddit", "reddit", MODE_API)
        if settings.reddit_configured
        else _src("reddit", "Reddit", "reddit", MODE_SNIPPETS, True, "awaiting Reddit approval")
    )
    mobalytics = (
        _src(
            "mobalytics",
            "Mobalytics",
            "guide",
            MODE_PERMITTED,
            True,
            "enabled by operator (only with written permission from Mobalytics)",
        )
        if settings.mobalytics_permitted
        else _src(
            "mobalytics",
            "Mobalytics",
            "guide",
            MODE_SNIPPETS,
            True,
            "awaiting Mobalytics permission (site refuses automated access)",
        )
    )
    cn_off = "" if settings.research_chinese else "Chinese sources are switched off"
    cn = settings.research_chinese
    engines = ", ".join(settings.searxng_fallback_engines)
    return [
        reddit,
        mobalytics,
        _src("youtube", "YouTube", "youtube", MODE_TRANSCRIPTS),
        _src("forum", "Official forum", "forum", MODE_FULL),
        _src("maxroll", "Maxroll", "guide", MODE_FULL),
        _src("pobb", "pobb.in (PoB builds)", "pob", MODE_FULL),
        _src("bilibili", "Bilibili", "bilibili", MODE_FULL, cn, cn_off),
        _src("tieba", "Baidu Tieba", "tieba", MODE_FULL, cn, cn_off),
        _src("caimogu", "caimogu.cc", "forum", MODE_FULL, cn, cn_off),
        _src(
            "searxng",
            "Web search (SearXNG)",
            "other",
            MODE_SEARCH,
            True,
            f"fallback engines: {engines}" if engines else "",
        ),
    ]
