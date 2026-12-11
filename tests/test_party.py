"""Unit tests for the shared party-size label (poe2gp.party)."""

from __future__ import annotations

import pytest

from poe2gp.party import party_label

#: (low, high, long form, short form)
CASES: list[tuple[int | None, int | None, str, str]] = [
    (None, None, "any party size", "—"),
    (3, 4, "3–4 players", "3–4"),
    (1, 6, "1–6 players", "1–6"),
    (6, 6, "6 players", "6"),
    (1, 1, "1 player", "1"),
    (2, None, "2+ players", "2+"),
    (None, 4, "up to 4 players", "≤4"),
    (4, 2, "2–4 players", "2–4"),  # low > high -> swapped
    (0, 4, "up to 4 players", "≤4"),  # 0 < 1 -> unknown
    (2, 0, "2+ players", "2+"),  # 0 -> unknown, only low left
    (8, None, "any party size", "—"),  # 8 > 6 -> unknown
    (None, 7, "any party size", "—"),
    (0, 0, "any party size", "—"),
    (7, 8, "any party size", "—"),
    (0, 3, "up to 3 players", "≤3"),
    (3, 8, "3+ players", "3+"),
]


@pytest.mark.parametrize(("low", "high", "long_form", "short_form"), CASES)
def test_party_label(low: int | None, high: int | None, long_form: str, short_form: str) -> None:
    assert party_label(low, high) == long_form
    assert party_label(low, high, short=True) == short_form


def test_range_uses_en_dash() -> None:
    assert party_label(3, 4) == "3–4 players"
    assert "–" in party_label(3, 4) and "-" not in party_label(3, 4)
