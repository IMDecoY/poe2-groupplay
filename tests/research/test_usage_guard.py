from __future__ import annotations

import json
from pathlib import Path

import pytest

from poe2gp.research import usage_guard
from poe2gp.research.errors import BackendUnavailable
from poe2gp.research.usage_guard import UsageLimitError


def _write(tmp_path: Path, five: float, seven: float) -> Path:
    path = tmp_path / "usage.json"
    path.write_text(
        json.dumps(
            {
                "rate_limits": {
                    "five_hour": {"used_percentage": five},
                    "seven_day": {"used_percentage": seven},
                }
            }
        )
    )
    return path


def test_under_thresholds(tmp_path: Path) -> None:
    path = _write(tmp_path, 89.9, 79.9)
    usage_guard.check(path)
    assert usage_guard.usage(path) == {"five_hour": 89.9, "seven_day": 79.9}


def test_five_hour_over(tmp_path: Path) -> None:
    with pytest.raises(UsageLimitError, match=r"5-hour.*90%"):
        usage_guard.check(_write(tmp_path, 90, 10))


def test_seven_day_over(tmp_path: Path) -> None:
    with pytest.raises(UsageLimitError, match=r"7-day.*80%"):
        usage_guard.check(_write(tmp_path, 10, 80))


def test_is_backend_unavailable(tmp_path: Path) -> None:
    with pytest.raises(BackendUnavailable):
        usage_guard.check(_write(tmp_path, 95, 0))


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(UsageLimitError, match="missing or unreadable"):
        usage_guard.check(tmp_path / "nope.json")


def test_bad_content(tmp_path: Path) -> None:
    path = tmp_path / "u.json"
    path.write_text('{"rate_limits": {}}')
    with pytest.raises(UsageLimitError):
        usage_guard.check(path)
    path.write_text("not json")
    with pytest.raises(UsageLimitError):
        usage_guard.check(path)


def test_nan_percentage_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, float("nan"), 10)
    with pytest.raises(UsageLimitError, match="not finite"):
        usage_guard.check(path)


def test_stale_file_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, 10, 10)
    now = path.stat().st_mtime + usage_guard.STALE_AFTER_SECONDS + 1
    with pytest.raises(UsageLimitError, match="stale"):
        usage_guard.check(path, now=now)
    # exactly at the boundary is still fresh
    usage_guard.check(path, now=path.stat().st_mtime + usage_guard.STALE_AFTER_SECONDS)


def test_missing_five_hour_after_reset_counts_zero(tmp_path: Path) -> None:
    """Right after a 5h reset the status line omits five_hour; that is 0 %, not an error."""
    path = tmp_path / "u.json"
    path.write_text(json.dumps({"rate_limits": {"seven_day": {"used_percentage": 15}}}))
    assert usage_guard.usage(path) == {"five_hour": 0.0, "seven_day": 15.0}
    usage_guard.check(path)  # does not raise
    path.write_text(json.dumps({"rate_limits": {"seven_day": {"used_percentage": 85}}}))
    with pytest.raises(UsageLimitError, match="7-day"):
        usage_guard.check(path)
