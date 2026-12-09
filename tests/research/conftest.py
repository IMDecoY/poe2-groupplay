from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from .helpers import conn  # noqa: F401  (shared research DB fixture)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "research"


class FakeClock:
    """Deterministic clock; `sleep` advances time and records the requested delays."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def load_json() -> Callable[[str], Any]:
    return lambda name: json.loads((FIXTURES / name).read_text())


@pytest.fixture
def load_text() -> Callable[[str], str]:
    return lambda name: (FIXTURES / name).read_text()
