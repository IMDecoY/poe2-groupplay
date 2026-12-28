"""Plain data of the upgrade advisor: variants (what to evaluate) and options (the scored
result). No logic beyond small helpers; shared by the finder, market sweep and patch check."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .planner_costs import Cost
from .planner_value import Breakdown
from .pob_engine.types import Swap
from .pob_engine.xmledit import BuildEdits

LEVERS = ("rolls", "quality", "catalyst", "runes", "tree", "goal", "replace", "combo")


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
    edits: BuildEdits | None = None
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
    # small losses the percentages hide ("0.4% of the carry's damage"), set by every scoring
    # under the run's config and stored together with ``loses``
    side_losses: list[str] = field(default_factory=list)
    # lines of the replaced items that go away: [{slot, line, effect}] (effect: what the line
    # does for this build, measured for stored options; "" when not measured)
    gives_up: list[dict[str, str]] = field(default_factory=list)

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
        # only with edits: stored rows of other variants must stay byte-identical
        if self.edits is not None:
            out["edits"] = self.edits.as_json()
        if self.tree_delta is not None:
            out["tree_delta"] = self.tree_delta
        if self.needs:
            out["needs"] = self.needs
        if self.loses or self.side_losses:
            out["loses"] = [*self.loses, *self.side_losses]
        if self.gives_up:
            out["gives_up"] = self.gives_up
        return out


@dataclass(frozen=True)
class Change:
    """What a step or variant does to a build; steps, combinations and the route fold these.

    WHY a separate type: ``Variant`` and ``Step`` are mutable rows of different owners, but
    folding several changes into one evaluation needs a small immutable value with one set
    of merge rules (``merge``); both turn into a ``Change`` (``variant_change`` / the step's
    fields) so the rules live in exactly one place.
    """

    swaps: tuple[Swap, ...] = ()
    custom_mods: tuple[str, ...] = ()
    edits: BuildEdits = field(default_factory=BuildEdits)
    tree: dict[str, list[int]] | None = None

    def __bool__(self) -> bool:
        """True when the change asks for an engine call (something to apply).

        WHY ``tree`` is checked for content and not just for being set: the engine's
        ``validate_tree`` drops an empty {"alloc": [], "dealloc": []}, so a change carrying
        only that is the no-op the caller means.
        """
        tree = self.tree or {}
        return bool(
            self.swaps or self.custom_mods or self.edits or tree.get("alloc") or tree.get("dealloc")
        )


def merge(a: Change, b: Change) -> Change:
    """Fold ``b`` (later) into ``a`` (earlier); the inputs are never mutated.

    Fold from the left, one change at a time in step order: with a node that is taken, dropped
    and taken again, merging two later changes first would give another tree.

    Rules (spec §4.4, shared by the route, combinations and ``planner._recalc``):
    swaps by slot — the later one wins but keeps the slot's first position (a slot replaced
    twice still appears once, where it first appeared, which is what ``planner._recalc``'s
    dict does today); custom mods appended (both sets are real, hypothetical lines); gem
    edits appended in order (each applies after the previous ones); attributes by node —
    the later one wins; tree alloc/dealloc as sets where a later opposite edit cancels the
    earlier one (alloc 5 then dealloc 5 leaves node 5 untouched), sorted lists, ``None``
    when nothing is left.
    """
    order: list[str] = []
    by_slot: dict[str, Swap] = {}
    for change in (a, b):
        for swap in change.swaps:
            if swap.slot not in by_slot:
                order.append(swap.slot)
            by_slot[swap.slot] = swap
    swaps = tuple(by_slot[s] for s in order)
    custom_mods = a.custom_mods + b.custom_mods
    edits = BuildEdits(
        gems=a.edits.gems + b.edits.gems, attributes={**a.edits.attributes, **b.edits.attributes}
    )

    def _ids(tree: dict[str, list[int]] | None, key: str) -> set[int]:
        return set((tree or {}).get(key, ()))

    a_add, a_drop = _ids(a.tree, "alloc"), _ids(a.tree, "dealloc")
    b_add, b_drop = _ids(b.tree, "alloc"), _ids(b.tree, "dealloc")
    alloc = (a_add - b_drop) | (b_add - a_drop)
    dealloc = (a_drop - b_add) | (b_drop - a_add)
    tree: dict[str, list[int]] | None = {"alloc": sorted(alloc), "dealloc": sorted(dealloc)}
    if not alloc and not dealloc:
        tree = None
    return Change(swaps=swaps, custom_mods=custom_mods, edits=edits, tree=tree)


def variant_change(v: Variant) -> Change:
    """What a stored/advisor variant does to the build (its tree edits included)."""
    return Change(
        swaps=tuple(v.swaps),
        custom_mods=tuple(v.custom_mods),
        edits=v.edits if v.edits is not None else BuildEdits(),
        tree=v.tree,
    )


@dataclass
class Near:
    """An option dropped only for reasons another change can repair. Its U assumes the carry's
    damage is unchanged (no extra evaluation)."""

    option: Option
    reasons: list[str]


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
