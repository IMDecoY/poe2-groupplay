"""Small view helpers shared by the knowledge-base pages."""

from __future__ import annotations

from typing import Any

from poe2gp.research.report import EMERGING_TREND

GROUP_ONLY_MIN = 0.2
WATCH_NOTE = "Single verified source: an early hint, not confirmed yet."


def rank_key(entity: dict[str, Any]) -> float:
    """Same ranking as the research report: confidence weighted by group focus."""
    confidence = float(entity.get("confidence") or 0.0)
    group = float(entity.get("group_score") or 0.0)
    return confidence * (0.25 + 0.75 * group)


def ranked(entities: list[dict[str, Any]], *, group_only: bool = False) -> list[dict[str, Any]]:
    """Entities sorted best-first; ``group_only`` drops solo/unclear ones (group_score < 0.2)."""
    rows = [
        e for e in entities if not group_only or float(e.get("group_score") or 0) >= GROUP_ONLY_MIN
    ]
    return sorted(rows, key=rank_key, reverse=True)


def is_emerging(entity: dict[str, Any]) -> bool:
    """Trend >= 2 and >= 2 distinct verified sources in 72 h (spec 4.9).

    ``sources_72h`` comes from ``research.score.recent_verified_sources``; entities without it
    simply have zero sources and are not emerging.
    """
    if float(entity.get("trend_score") or 0.0) < EMERGING_TREND:
        return False
    return int(entity.get("sources_72h") or 0) >= 2
