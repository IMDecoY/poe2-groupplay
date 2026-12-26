"""Data passed to and from the PoB engine (pure data, picklable across processes).

Shared by the engine (``poe2gp.pob_engine``) and the build planner (``poe2gp.planner``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

# limits for anything a user can send to the engine (see spec 2026-12-22-build-planner §4.1)
MAX_ITEM_TEXT = 6_000  # chars per pasted item
MAX_CODE_CHARS = 256_000  # PoB code (base64) accepted from a user
MAX_SWAPS = 16  # a full route can touch every slot
MAX_CUSTOM_MODS = 40
MAX_CUSTOM_MOD_CHARS = 200


class EngineError(RuntimeError):
    """The engine failed (Lua error, timeout, crashed child)."""


class EngineBusy(EngineError):
    """The engine is occupied by another call and did not free up in time (nothing died)."""


class EngineUnavailable(EngineError):
    """No PoB source installed (``settings.pob_dir`` missing or incomplete)."""


class EngineInputError(ValueError):
    """Input rejected before it reached Lua (too large, malformed, unknown slot)."""


@dataclass(frozen=True)
class Swap:
    """Put an item into a slot before calculating.

    ``slot``: PoB slot name ("Weapon 2", "Ring 1", "Body Armour", ...) or "Jewel <nodeId>".
    ``item_text``: game Ctrl+C / Ctrl+Alt+C text or PoB item text.
    ``keep_runes``: copy the replaced item's rune lines into the new item's free sockets.
    """

    slot: str
    item_text: str
    keep_runes: bool = False


@dataclass(frozen=True)
class EquippedItem:
    """One equipped item as the build XML stores it (``xmlswap.item_texts``).

    ``text`` is the ``<Item>`` body (PoB item text) with the surrounding whitespace removed.
    ``runes`` has one entry per socket, "None" for an empty one (the ``Rune:`` lines).
    ``quality`` / ``catalyst_quality`` are None when the item has no such line.
    """

    slot: str
    item_id: str
    text: str
    name: str
    base: str
    rarity: str
    quality: int | None
    catalyst: str | None
    catalyst_quality: int | None
    sockets: int
    runes: tuple[str, ...]
    corrupted: bool


@dataclass(frozen=True)
class EvalResult:
    """One PoB calculation.

    ``stats``: whitelisted output stats; ``None`` stands for an infinite value (immune).
    ``sources``: per stat, (label, value) rows, e.g. ("Item: Nightfall (Weapon 2)", 36.0).
    ``slots``: slot -> equipped item name after the swaps.
    ``sockets``: slot -> {"count": n, "runes": [rune line, ...]} after the swaps.
    ``info``: class, ascendancy, level, main_skill, tree_version; ``tree_delta`` (a dict
    {added, removed, points_delta}) when the evaluation edited the passive tree.
    ``warnings``: human-readable notes (e.g. an item line PoB did not understand).
    ``conditions``: the conditional lines of the items the swaps put in (each {slot, line, kind,
    range, conditions, config_var?}, see ``PobEngine.conditional_lines``), so the advisor learns
    in the same calculation whether a variant depends on a condition.
    """

    stats: dict[str, float | None]
    sources: dict[str, list[tuple[str, float]]] = field(default_factory=dict)
    slots: dict[str, str] = field(default_factory=dict)
    sockets: dict[str, dict] = field(default_factory=dict)
    info: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    conditions: list[dict[str, Any]] = field(default_factory=list)


class Engine(Protocol):
    """What the planner needs from a PoB engine (the real one or a test fake)."""

    def available(self) -> bool: ...

    def evaluate(
        self, pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()
    ) -> EvalResult:
        """The planner adds ``tree={"alloc": [...], "dealloc": [...]}`` only for a step that
        edits the passive tree (the real engine takes it; simple fakes need not)."""
        ...

    def list_slots(self, pob_xml: str) -> list[str]: ...

    def apply_swaps(self, pob_xml: str, swaps: Sequence[Swap]) -> str:
        """The build XML with the swaps written in (what "Bought" stores)."""
        ...
