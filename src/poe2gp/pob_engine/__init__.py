"""Headless Path of Building (PoE2) as a calculation engine for the build planner.

Public API: ``evaluate`` / ``list_slots`` / ``apply_swaps`` / ``available`` (module-level, use the
process-wide engine for ``settings.pob_dir``), or ``PobEngine`` for a dedicated instance. The data
types, limits and errors live in ``types``; item-text edits in ``variants``; advisor ops:
``item_texts`` / ``export_buffs`` / ``tree_info`` / ``rune_catalog`` / ``trade_weights`` /
``item_text_from_trade``; PoB code <-> XML in ``codec``.
"""

from __future__ import annotations

from . import variants
from .codec import code_to_xml, xml_to_code
from .engine import (
    PobEngine,
    apply_swaps,
    available,
    close_default,
    condition_sources,
    conditional_lines,
    config_options,
    default_on_config,
    evaluate,
    export_buffs,
    get_engine,
    item_text_from_trade,
    item_texts,
    list_slots,
    rune_catalog,
    rune_names,
    trade_weights,
    tree_info,
)
from .types import (
    MAX_CODE_CHARS,
    MAX_CUSTOM_MOD_CHARS,
    MAX_CUSTOM_MODS,
    MAX_ITEM_TEXT,
    MAX_SWAPS,
    Engine,
    EngineBusy,
    EngineError,
    EngineInputError,
    EngineUnavailable,
    EquippedItem,
    EvalResult,
    Swap,
)

__all__ = [
    "MAX_CODE_CHARS",
    "MAX_CUSTOM_MODS",
    "MAX_CUSTOM_MOD_CHARS",
    "MAX_ITEM_TEXT",
    "MAX_SWAPS",
    "Engine",
    "EngineBusy",
    "EngineError",
    "EngineInputError",
    "EngineUnavailable",
    "EquippedItem",
    "EvalResult",
    "PobEngine",
    "Swap",
    "apply_swaps",
    "available",
    "close_default",
    "code_to_xml",
    "condition_sources",
    "conditional_lines",
    "config_options",
    "default_on_config",
    "evaluate",
    "export_buffs",
    "get_engine",
    "item_text_from_trade",
    "item_texts",
    "list_slots",
    "rune_catalog",
    "rune_names",
    "trade_weights",
    "tree_info",
    "variants",
    "xml_to_code",
]
