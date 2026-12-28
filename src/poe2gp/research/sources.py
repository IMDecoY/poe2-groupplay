"""Source registry: what each research source is and in which mode it runs (T34).

Every source we may read automatically is fetched in full. The two hosts that refuse plain
automated requests are read through the rendering service instead: Reddit threads under its
Public Content Policy (non-commercial reading of public content; Data API credentials upgrade
the read to the official API with comment scores and dates) and Mobalytics with the owner's
written permission (`mobalytics_permitted`). Without those, they contribute snippets only.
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
    unless the mode needs an explanation (e.g. how a rendered host is read).

    Modes: ``api`` (official API), ``snippets`` (search-result snippets only, pages are never
    fetched), ``permitted`` (fetched with the owner's written permission), ``transcripts``
    (video title, description and subtitles), ``full`` (page fetched in full — plain HTTP or
    the rendering service), ``search`` (search engines).
    """
    reddit = (
        _src("reddit", "Reddit", "reddit", MODE_API)
        if settings.reddit_configured
        else _src(
            "reddit",
            "Reddit",
            "reddit",
            MODE_FULL,
            True,
            "threads read via the rendering service; API credentials add comment scores and dates",
        )
    )
    mobalytics = (
        _src(
            "mobalytics",
            "Mobalytics",
            "guide",
            MODE_PERMITTED,
            True,
            "enabled by operator (written permission from Mobalytics; "
            "read via the rendering service)",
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
        _src(
            "poe.ninja",
            "poe.ninja",
            "ninja",
            MODE_FULL,
            True,
            "build and economy pages read in full via the rendering service "
            "(the build list is hydrated client-side)",
        ),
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
