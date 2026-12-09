"""Claude subscription usage guard (reads ~/.claude/usage-status.json)."""

from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path
from typing import Any

from poe2gp.research.errors import BackendUnavailable

logger = logging.getLogger(__name__)

FIVE_HOUR_LIMIT = 90.0
SEVEN_DAY_LIMIT = 80.0
STALE_AFTER_SECONDS = 30 * 60


class UsageLimitError(BackendUnavailable):
    """Usage file unreadable, or a usage window is at/over its threshold."""


def _percentage(data: dict[str, Any], window: str) -> float:
    limits = data.get("rate_limits")
    # Right after a reset the status line omits a window that has no usage yet. A missing
    # window counts as 0 % only when the file still carries the other window (so it is a
    # real, current status file and not an empty or broken one).
    if (
        isinstance(limits, dict)
        and window not in limits
        and any(isinstance(limits.get(w), dict) for w in ("five_hour", "seven_day") if w != window)
    ):
        logger.debug("usage file has no %s window yet (fresh reset): counting 0%%", window)
        return 0.0
    try:
        value = data["rate_limits"][window]["used_percentage"]
        return float(value)
    except (KeyError, TypeError, ValueError) as exc:
        raise UsageLimitError(
            f"usage file has no valid rate_limits.{window}.used_percentage"
        ) from exc


def usage(path: Path | str, now: float | None = None) -> dict[str, float]:
    """Return {"five_hour": pct, "seven_day": pct}; raise UsageLimitError if unreadable."""
    p = Path(path).expanduser()
    when = time.time() if now is None else now
    try:
        mtime = p.stat().st_mtime
    except OSError as exc:
        raise UsageLimitError(f"Claude usage file {p} missing or unreadable: {exc}") from exc
    if when - mtime > STALE_AFTER_SECONDS:
        raise UsageLimitError(f"Claude usage file {p} is stale (>{STALE_AFTER_SECONDS // 60} min)")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageLimitError(f"Claude usage file {p} missing or unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise UsageLimitError(f"Claude usage file {p} is not a JSON object")
    return {
        "five_hour": _percentage(data, "five_hour"),
        "seven_day": _percentage(data, "seven_day"),
    }


def check(path: Path | str, now: float | None = None) -> None:
    """Raise UsageLimitError unless usage is under both thresholds."""
    values = usage(path, now=now)
    for window in ("five_hour", "seven_day"):
        pct = values[window]
        if not math.isfinite(pct):
            raise UsageLimitError(f"Claude {window} usage is not finite: {pct!r}")
    if values["five_hour"] >= FIVE_HOUR_LIMIT:
        raise UsageLimitError(
            f"Claude 5-hour usage window at {values['five_hour']:g}% (limit {FIVE_HOUR_LIMIT:g}%)"
        )
    if values["seven_day"] >= SEVEN_DAY_LIMIT:
        raise UsageLimitError(
            f"Claude 7-day usage window at {values['seven_day']:g}% (limit {SEVEN_DAY_LIMIT:g}%)"
        )
    logger.debug("Claude usage ok: %s", values)
