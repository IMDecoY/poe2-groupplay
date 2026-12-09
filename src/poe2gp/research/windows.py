"""Date windows for historical (backtest) research: week-1 / week-2 / week-4 of a league.

Backtest windows are cumulative cut-offs (`start + N weeks`); for research they are made
disjoint: week-1 = (start day .. +1w], week-2 = (+1w .. +2w], week-4 = (+2w .. +4w]. Each window
gets its own queries and its own share of the fetch/session budget (earlier = more weight).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from poe2gp.research.backtest import _window_end
from poe2gp.research.score import parse_ts

DEFAULT_WINDOWS: tuple[str, ...] = ("week-1", "week-2", "week-4")
WEIGHTS = {"week-1": 4, "week-2": 3, "week-4": 2}
DEFAULT_WEIGHT = 2

Verdict = Literal["in", "out", "undated"]


@dataclass(frozen=True)
class Window:
    name: str
    start: datetime  # exclusive, except for the first window (starts at the league's start day)
    end: datetime  # inclusive cut-off
    first: bool = False

    @property
    def weight(self) -> int:
        return WEIGHTS.get(self.name, DEFAULT_WEIGHT)

    @property
    def date_from(self) -> str:
        return self.start.strftime("%Y-%m-%d")

    @property
    def date_to(self) -> str:
        return self.end.strftime("%Y-%m-%d")

    def contains(self, at: datetime) -> bool:
        lower_ok = at >= self.start if self.first else at > self.start
        return lower_ok and at <= self.end

    def verdict(self, published: str | None) -> Verdict:
        """Where a date falls, by the backtest rule (`at <= start + N weeks`)."""
        dt = parse_ts(published)
        if dt is None:
            return "undated"
        return "in" if self.contains(dt) else "out"


def backtest_windows(
    league_start: str | None, names: tuple[str, ...] = DEFAULT_WINDOWS
) -> list[Window]:
    """Disjoint research windows for a league (empty when it has no usable start date)."""
    start = parse_ts(league_start)
    if start is None:
        return []
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    windows: list[Window] = []
    previous = day
    for i, name in enumerate(names):
        end = _window_end(name, start)
        if end is None or end <= previous:
            continue  # 'end' (everything) and out-of-order windows have nothing to target
        windows.append(Window(name, previous, end, first=i == 0 or not windows))
        previous = end
    return windows


def split_budget(total: int, windows: list[Window]) -> dict[str, int]:
    """Split `total` over windows by weight (largest remainder); every window gets >= 1 if able."""
    if not windows or total <= 0:
        return {w.name: 0 for w in windows}
    weight_sum = sum(w.weight for w in windows)
    exact = {w.name: total * w.weight / weight_sum for w in windows}
    out = {name: int(v) for name, v in exact.items()}
    if total >= len(windows):
        out = {name: max(1, v) for name, v in out.items()}
    left = total - sum(out.values())
    for name in sorted(exact, key=lambda n: exact[n] - int(exact[n]), reverse=True):
        if left <= 0:
            break
        out[name] += 1
        left -= 1
    while sum(out.values()) > total:  # the >=1 floor can overshoot a tiny budget
        biggest = max(out, key=lambda n: out[n])
        out[biggest] -= 1
    return out
