"""Plain data of the upgrade advisor: variants (what to evaluate) and options (the scored
result). No logic beyond small helpers; shared by the finder, market sweep and patch check."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .planner_costs import Cost
from .planner_value import Breakdown
from .pob_engine.types import Swap

LEVERS = ("rolls", "quality", "catalyst", "runes", "tree", "replace")


@dataclass
class Variant:
    """One change to the current build. ``key`` dedupes (slot, lever, ...); ``meta`` carries
    lever details for the UI (item name, line, rune, node names, ...)."""

    lever: str
    slot: str
    title: str
    key: str
    detail: str = ""
    swaps: list[Swap] = field(default_factory=list)
    custom_mods: list[str] = field(default_factory=list)
    tree: dict[str, list[int]] | None = None
    # PoB's actual path nodes for a tree variant (set from the engine's tree_delta after scoring)
    tree_delta: dict[str, Any] | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    # PoB config options the variant's new lines depend on (set when scored; not stored)
    cond_vars: list[str] = field(default_factory=list)
    # [{config_var, text, source, value_on, value_off, confirmed}] (spec V-9), filled for the
    # options that get stored
    needs: list[dict[str, Any]] = field(default_factory=list)
    # what the variant takes away, e.g. ["Werewolf Pack (Companion)"] when it replaces the item
    # that grants the skill a condition assumes
    loses: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        """What "Keep as candidate" / "Add as step" need, without an engine call."""
        out: dict[str, Any] = {
            "lever": self.lever,
            "slot": self.slot,
            "swaps": [
                {"slot": s.slot, "item_text": s.item_text, "keep_runes": s.keep_runes}
                for s in self.swaps
            ],
            "custom_mods": list(self.custom_mods),
            "tree": self.tree,
            "meta": self.meta,
        }
        if self.tree_delta is not None:
            out["tree_delta"] = self.tree_delta
        if self.needs:
            out["needs"] = self.needs
        if self.loses:
            out["loses"] = self.loses
        return out


@dataclass
class Option:
    """A scored variant. Satisfies ``planner_value.Rankable`` (value_u, cost_div,
    net_cost_div)."""

    variant: Variant
    stats: dict[str, float | None]
    breakdown: Breakdown
    cost: Cost
    gaps: list[dict[str, Any]] = field(default_factory=list)
    # patch check (planner_patch)
    net_cost_div: float | None = None
    temporary_step_id: int | None = None
    patch_warning: str = ""
    patch_json: dict[str, Any] = field(default_factory=dict)
    alternatives: list[Option] = field(default_factory=list)
    alternatives_partly: list[bool] = field(default_factory=list)  # parallel to alternatives
    fulfils_step_id: int | None = None  # the option IS what a later open step plans
    suggestion_id: int | None = None

    @property
    def value_u(self) -> float:
        return self.breakdown.u

    @property
    def cost_div(self) -> float | None:
        return self.cost.div

    @property
    def lever(self) -> str:
        return self.variant.lever

    @property
    def slot(self) -> str:
        return self.variant.slot

    @property
    def title(self) -> str:
        return self.variant.title

    @property
    def gap_keys(self) -> set[str]:
        return {str(g["key"]) for g in self.gaps}
