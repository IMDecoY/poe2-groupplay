"""Combinations and the route to the goal (planner_combos).

Everything runs on the real ``Runner`` with a fake engine whose numbers follow tokens in the
swapped item texts (``[EHP+800]``, ``[REQINT+50]``, ...), the attribute lists of the build XML
and the tree edit. One real-engine test at the end checks the main case (A1) against a fresh
PoB evaluation.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from poe2gp import db
from poe2gp import planner_combos as pc
from poe2gp import planner_costs as costs
from poe2gp import planner_finder as pf
from poe2gp import planner_value as pv
from poe2gp.planner_options import Option, Variant
from poe2gp.pob_engine import xmledit, xmlswap
from poe2gp.pob_engine.types import (
    EngineError,
    EngineInputError,
    EngineUnavailable,
    EvalResult,
    Swap,
)
from poe2gp.pob_engine.xmledit import BuildEdits

FIX = Path(__file__).parent / "fixtures"
PLAN_XML = (FIX / "pob" / "planner_build.xml").read_text()
ITEMS = xmlswap.item_texts(PLAN_XML)
_NODES = xmledit.attribute_nodes(PLAN_XML)
N0 = {k: sum(1 for v in _NODES.values() if v == k) for k in ("str", "dex", "int")}
TOKEN = re.compile(r"\[([A-Z]+)([+-]\d+(?:\.\d+)?)\]")

# --------------------------------------------------------------------------- items


def rare(name: str, *tokens: str) -> str:
    return f"Rarity: RARE\n{name}\nBase of {name}\nItem Level: 80\nImplicits: 0\n" + " ".join(
        tokens
    )


def unique(name: str, *tokens: str, extra: str = "") -> str:
    head = f"Rarity: UNIQUE\n{name}\nBase of {name}\nItem Level: 80\n"
    return head + extra + "Implicits: 0\n" + " ".join(tokens)


# --------------------------------------------------------------------------- the fake engine


class ComboEngine:
    """EHP 10000 plus the ``EHP`` tokens of the swapped texts, 400 per tree node added, 100
    less per node removed, ``synergy`` per pair of added nodes and 5 per Intelligence point
    above 90. Str / Dex / Int start at 200 / 100 / 90 and move ``per_node`` per attribute node
    switched (at most ``node_cap`` nodes count); tokens ``STR`` ``DEX`` ``INT`` add to them and
    ``REQSTR`` ``REQDEX`` ``REQINT`` to the requirements 100 / 50 / 60. Fire resistance is 75
    (the cap) plus the ``FIRE`` tokens, damage 1000 plus ``DPS`` percent."""

    def __init__(self) -> None:
        self.per_node = 5.0
        self.node_cap: int | None = None
        self.synergy = 0.0
        self.base_attr = {"str": 200.0, "dex": 100.0, "int": 90.0}
        self.base_fire = 75.0
        self.refuse_text = ""
        self.unavailable = False
        self.error = False
        # stats to overwrite for a given tuple of swapped slots (an interaction between parts)
        self.override: Callable[[tuple[str, ...]], dict[str, float]] | None = None
        self.evaluated: list[tuple[tuple[str, ...], dict | None, tuple[tuple[int, str], ...]]] = []

    def available(self) -> bool:
        return True

    def tree_info(self, xml: str, max_points: int = 6) -> dict[str, Any]:
        return {"points_budget": 10, "points_used": 0, "allocated": []}

    def _attributes(self, xml: str) -> dict[str, float]:
        now = xmledit.attribute_nodes(xml)
        out = dict(self.base_attr)
        for kind in out:
            moved = sum(1 for v in now.values() if v == kind) - N0[kind]
            if self.node_cap is not None and moved > 0:
                moved = min(moved, self.node_cap)
            out[kind] += self.per_node * moved
        return out

    def evaluate(
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
        imported_buffs: str | None = None,
        config_overrides: dict | None = None,
    ) -> EvalResult:
        if self.unavailable:
            raise EngineUnavailable("no PoB")
        if self.error:
            raise EngineError("PoB failed")
        if self.refuse_text and any(self.refuse_text in s.item_text for s in swaps):
            raise EngineInputError("refused item")
        attrs = xmledit.attribute_nodes(pob_xml)
        self.evaluated.append((tuple(s.slot for s in swaps), tree, tuple(sorted(attrs.items()))))
        tok: dict[str, float] = {}
        for swap in swaps:
            for name, value in TOKEN.findall(swap.item_text):
                tok[name] = tok.get(name, 0.0) + float(value)
        a = self._attributes(pob_xml)
        ehp = 10_000.0 + tok.get("EHP", 0.0) + 5.0 * (a["int"] + tok.get("INT", 0.0) - 90.0)
        info: dict[str, Any] = {}
        if tree:
            added, removed = list(tree.get("alloc", [])), list(tree.get("dealloc", []))
            ehp += 400 * len(added) - 100 * len(removed)
            ehp += self.synergy * len(added) * (len(added) - 1) / 2
            info["tree_delta"] = {"added": added, "removed": removed, "points_delta": 0}
        stats: dict[str, float | None] = {
            "TotalEHP": ehp,
            "PhysicalMaximumHitTaken": 6000.0,
            "FireResist": self.base_fire + tok.get("FIRE", 0.0),
            "FireResistMax": 75.0,
            "DamageDPS": 1000.0 * (1.0 + tok.get("DPS", 0.0) / 100.0),
            "Str": a["str"] + tok.get("STR", 0.0),
            "Dex": a["dex"] + tok.get("DEX", 0.0),
            "Int": a["int"] + tok.get("INT", 0.0),
            "ReqStr": 100.0 + tok.get("REQSTR", 0.0),
            "ReqDex": 50.0 + tok.get("REQDEX", 0.0),
            "ReqInt": 60.0 + tok.get("REQINT", 0.0),
        }
        if self.override is not None:
            stats.update(self.override(tuple(sorted(s.slot for s in swaps))))
        return EvalResult(stats, {}, {}, {}, info)


# --------------------------------------------------------------------------- the runner


@pytest.fixture()
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "combos.db")
    db.migrate(c)
    c.execute(
        "INSERT INTO leagues (slug, name, status, trade_id) "
        "VALUES ('cow', 'League', 'current', 'L')"
    )
    yield c
    c.close()


def make_runner(
    conn: sqlite3.Connection,
    engine: ComboEngine,
    *,
    goal: bool = False,
    budget_div: float | None = None,
    xml: str = PLAN_XML,
    max_evals: int = 1900,
    goal_stats: dict[str, float | None] | None = None,
) -> pf.Runner:
    stats = engine.evaluate(xml).stats
    ctx = pf.Context(
        conn=conn,
        plan=SimpleNamespace(id=1, league_id=1, budget_div=budget_div),  # type: ignore[arg-type]
        snapshot=None,  # type: ignore[arg-type]
        xml=xml,
        base_stats=stats,
        base_sources={},
        base=pv.measure(stats, stats["DamageDPS"]),
        items=dict(ITEMS),
        targets=[],
        targets_norm=[],
        steps=[],
        book={},
        level=90,
        gaps=pv.base_gaps(stats, []),
        goal_xml=xml if goal else None,
        goal_stats=goal_stats or {},
    )
    engine.evaluated.clear()
    env = pf.FinderEnv(engine=engine, league_name="League", clock=lambda: 0.0, max_evals=max_evals)
    return pf.Runner(conn, 1, ctx, env)


def swap_variant(slot: str, text: str, key: str | None = None, **meta: Any) -> Variant:
    return Variant(
        "replace",
        slot,
        f"{xmlswap.item_name(text)} in {slot}",
        key or f"replace:{slot}:{xmlswap.item_name(text)}",
        swaps=[Swap(slot, text)],
        meta=dict(meta),
    )


def tree_variant(node: int) -> Variant:
    return Variant(
        "tree",
        "Passive tree",
        f"Allocate {node}",
        f"tree:add:{node}",
        tree={"alloc": [node], "dealloc": [node + 5000]},  # every passive taken gives one back
        meta={"alloc": [f"node {node}"], "dealloc": [f"node {node + 5000}"]},
    )


def add(runner: pf.Runner, variant: Variant, cost: costs.Cost | None = None) -> Option:
    """Score a variant like a lever does and collect it (it must pass)."""
    option = runner.score(variant, cost or costs.free())
    assert option is not None, runner.dropped
    runner.collect(option)
    return option


def combos(runner: pf.Runner) -> list[Option]:
    return [o for o in runner.options.values() if o.lever == "combo"]


def fresh(engine: ComboEngine, runner: pf.Runner, variant: Variant) -> dict[str, float | None]:
    """A new evaluation of exactly ``variant`` (the numbers a stored combination must equal)."""
    xml = xmledit.apply_edits(runner.ctx.xml, variant.edits) if variant.edits else runner.ctx.xml
    return engine.evaluate(xml, variant.swaps, variant.custom_mods, tree=variant.tree).stats


# --------------------------------------------------------------------------- compatible


def ctx_of(runner: pf.Runner) -> pf.Context:
    return runner.ctx


def test_compatible_accepts_two_independent_parts(conn: sqlite3.Connection) -> None:
    ctx = ctx_of(make_runner(conn, ComboEngine()))
    a = swap_variant("Helmet", rare("Hat", "[EHP+100]"))
    b = swap_variant("Gloves", rare("Mitts", "[EHP+100]"))
    assert pc.compatible(a, b, ctx)
    assert pc.compatible(a, tree_variant(7), ctx)


def test_compatible_refuses_the_same_slot(conn: sqlite3.Connection) -> None:
    ctx = ctx_of(make_runner(conn, ComboEngine()))
    a = swap_variant("Helmet", rare("Hat"))
    b = swap_variant("Helmet", rare("Cap"))
    assert not pc.compatible(a, b, ctx)
    assert "two changes to Helmet" in pc.incompatibility([a, b], ctx)


def test_the_same_unique_twice_is_allowed_unless_limited_to_says_otherwise(
    conn: sqlite3.Connection,
) -> None:
    """C10: two rings of the same name can be worn in PoE."""
    ctx = ctx_of(make_runner(conn, ComboEngine()))
    a = swap_variant("Ring 1", unique("Sunlit Ring"), key="a")
    b = swap_variant("Ring 2", unique("Sunlit Ring"), key="b")
    assert pc.compatible(a, b, ctx)
    worn = next(i for i in ctx.items.values() if i.rarity.upper() == "UNIQUE")
    other = next(s for s in ctx.items if s != worn.slot and not s.startswith("Jewel"))
    assert pc.compatible(swap_variant(other, unique(worn.name), key="c"), tree_variant(1), ctx)
    limited = unique("Sunlit Ring", extra="Limited to: 1\n")
    la = swap_variant("Ring 1", limited, key="la")
    lb = swap_variant("Ring 2", limited, key="lb")
    assert not pc.compatible(la, lb, ctx)  # "Limited to" still counts


def test_compatible_refuses_what_exceeds_limited_to(conn: sqlite3.Connection) -> None:
    ctx = ctx_of(make_runner(conn, ComboEngine()))
    text = rare("Rune Jewel", "[EHP+1]").replace("Implicits: 0", "Limited to: 1\nImplicits: 0")
    a = swap_variant("Ring 1", text, key="a")
    b = swap_variant("Ring 2", text, key="b")
    assert not pc.compatible(a, b, ctx)
    assert "limited to 1" in pc.incompatibility([a, b], ctx)
    two = text.replace("Limited to: 1", "Limited to: 2")
    assert pc.compatible(
        swap_variant("Ring 1", two, key="a"), swap_variant("Ring 2", two, key="b"), ctx
    )


def test_compatible_refuses_a_shared_tree_node(conn: sqlite3.Connection) -> None:
    ctx = ctx_of(make_runner(conn, ComboEngine()))
    a, b = tree_variant(5), tree_variant(5)
    b.key = "tree:other"
    assert not pc.compatible(a, b, ctx)
    c = tree_variant(6)
    c.tree_delta = {"added": [5, 6], "removed": []}  # PoB's real path includes node 5
    assert not pc.compatible(tree_variant(5), c, ctx)


def test_compatible_refuses_a_shared_attribute_node(conn: sqlite3.Connection) -> None:
    ctx = ctx_of(make_runner(conn, ComboEngine()))
    node = sorted(_NODES)[0]
    a = Variant("combo", "Passive tree", "a", "a", edits=BuildEdits(attributes={node: "int"}))
    b = Variant("combo", "Passive tree", "b", "b", edits=BuildEdits(attributes={node: "dex"}))
    assert not pc.compatible(a, b, ctx)
    drop = Variant("tree", "Passive tree", "d", "d", tree={"dealloc": [node]})
    assert not pc.compatible(a, drop, ctx)  # the node would no longer be allocated


def test_compatible_never_takes_more_passives_than_it_removes(conn: sqlite3.Connection) -> None:
    runner = make_runner(conn, ComboEngine())
    ctx = runner.ctx
    big = Variant("tree", "Passive tree", "big", "big", tree={"alloc": [1, 2]})
    small = Variant("tree", "Passive tree", "small", "small", tree={"alloc": [3, 4]})
    assert not pc.compatible(big, small, ctx)
    assert not pc.compatible(big, swap_variant("Helmet", rare("Hat")), ctx)
    freed = Variant("tree", "Passive tree", "freed", "freed", tree={"dealloc": [8, 9]})
    assert pc.compatible(big, freed, ctx)  # 2 added - 2 removed


def test_compatible_caps_swaps_gems_and_attribute_nodes(conn: sqlite3.Connection) -> None:
    ctx = ctx_of(make_runner(conn, ComboEngine()))
    many = [swap_variant(f"Slot {i}", rare(f"I{i}"), key=f"s{i}") for i in range(17)]
    assert pc.incompatibility(many[:16], ctx) == ""
    assert pc.incompatibility(many, ctx) == "too many item changes"
    gem = xmledit.GemEdit(0, "A", None, "<Gem/>")
    gems = Variant("goal", "Skill gems", "g", "g", edits=BuildEdits(gems=(gem,) * 11))
    gems2 = Variant("goal", "Skill gems", "h", "h", edits=BuildEdits(gems=(gem,) * 10))
    assert pc.incompatibility([gems, gems2], ctx) == "too many gem changes"
    nodes = Variant(
        "goal", "Passive tree", "n", "n", edits=BuildEdits(attributes={i: "int" for i in range(31)})
    )
    nodes2 = Variant(
        "goal",
        "Passive tree",
        "m",
        "m",
        edits=BuildEdits(attributes={i: "int" for i in range(100, 130)}),
    )
    assert pc.incompatibility([nodes, nodes2], ctx) == "too many attribute nodes"


def test_the_same_part_twice_is_refused(conn: sqlite3.Connection) -> None:
    ctx = ctx_of(make_runner(conn, ComboEngine()))
    a = swap_variant("Helmet", rare("Hat"))
    assert not pc.compatible(a, a, ctx)


# --------------------------------------------------------------------------- the fixer

NEEDS_INT = rare("Mind Belt", "[EHP+800]", "[REQINT+50]")  # Int 90 < 110: misses 20 Int


def near_belt(runner: pf.Runner, text: str = NEEDS_INT, slot: str = "Belt") -> Option:
    """Score an item that breaks the Intelligence requirement: it lands in ``runner.near``."""
    variant = swap_variant(slot, text)
    assert runner.score(variant, costs.Cost(2.0, "trade", "listing")) is None
    return runner.near[variant.key].option


def test_the_item_alone_is_a_near_miss(conn: sqlite3.Connection) -> None:
    runner = make_runner(conn, ComboEngine())
    near = near_belt(runner)
    assert runner.near[near.variant.key].reasons == ["Intelligence requirement no longer met"]
    assert near.stats["Int"] == 90 and near.stats["ReqInt"] == 110


def test_the_fixer_switches_as_few_nodes_as_work_at_5_points(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = make_runner(conn, engine)
    near = near_belt(runner)
    engine.evaluated.clear()
    variants = pc.attribute_fix(runner, near)
    assert [v.title for v in variants] == ["Switch 4 attribute nodes from Strength to Intelligence"]
    assert variants[0].slot == "Passive tree" and variants[0].lever == "combo"
    nodes = sorted(variants[0].edits.attributes)  # type: ignore[union-attr]
    strs = sorted(n for n, k in _NODES.items() if k == "str")
    assert nodes == strs[:4]  # ascending node ids
    assert set(variants[0].edits.attributes.values()) == {"int"}  # type: ignore[union-attr]
    assert len(engine.evaluated) == 2  # one try (4 x 5 = 20) and the final measurement
    assert len(runner.dropped) == 1 and len(runner.near) == 1  # only the item's own drop


def test_the_fixer_measures_10_points_per_node_and_retries_with_fewer(
    conn: sqlite3.Connection,
) -> None:
    engine = ComboEngine()
    engine.per_node = 10.0
    runner = make_runner(conn, engine)
    near = near_belt(runner)
    engine.evaluated.clear()
    variants = pc.attribute_fix(runner, near)
    assert [len(v.edits.attributes) for v in variants] == [2]  # type: ignore[union-attr]
    assert len(engine.evaluated) == 3  # 4 nodes (too many), 2 nodes, final measurement


def test_the_fixer_adds_nodes_when_a_node_gives_less(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.per_node = 2.5
    runner = make_runner(conn, engine)
    near = near_belt(runner)
    variants = pc.attribute_fix(runner, near)
    assert [len(v.edits.attributes) for v in variants] == [8]  # type: ignore[union-attr]


def test_the_fixer_never_takes_the_donor_below_its_requirement(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.base_attr = {"str": 105.0, "dex": 50.0, "int": 90.0}  # Str spare 5, Dex spare 0
    runner = make_runner(conn, engine)
    near = near_belt(runner)
    assert pc.attribute_fix(runner, near) == []  # 4 nodes would leave Strength at 85 < 100


def test_the_fixer_gives_up_after_four_evaluations(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.node_cap = 3  # nodes beyond the third give nothing: 15 of the 20 points
    runner = make_runner(conn, engine)
    near = near_belt(runner)
    engine.evaluated.clear()
    assert pc.attribute_fix(runner, near) == []
    assert len(engine.evaluated) == pc.FIX_EVALS


def test_the_fixer_leaves_other_breaks_alone(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = make_runner(conn, engine)
    near = near_belt(runner, rare("Cold Belt", "[EHP+800]", "[REQINT+50]", "[FIRE-30]"))
    assert set(runner.near[near.variant.key].reasons) == {
        "Intelligence requirement no longer met",
        "Fire resistance cap no longer met",
    }
    engine.evaluated.clear()
    assert pc.attribute_fix(runner, near) == []
    assert engine.evaluated == []  # nodes cannot repair a resistance: no evaluation spent


def test_the_fixer_does_not_touch_the_nodes_the_option_switches(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = make_runner(conn, engine)
    strs = sorted(n for n, k in _NODES.items() if k == "str")
    taken = Variant(
        "goal",
        "Passive tree",
        "Set 2 attribute nodes like the goal",
        "goal:attributes",
        edits=BuildEdits(attributes={strs[0]: "dex", strs[1]: "dex"}),
    )
    # the goal's own change leaves Intelligence short through a requirement of its own
    taken.swaps = [Swap("Belt", NEEDS_INT)]
    assert runner.score(taken, costs.respec(2)) is None
    variants = pc.attribute_fix(runner, runner.near[taken.key].option)
    used = set(variants[0].edits.attributes)  # type: ignore[union-attr]
    assert used.isdisjoint({strs[0], strs[1]}) and sorted(used) == strs[2:6]
    assert variants[0].lever == "goal"  # a goal option: its repair is a goal part too


# --------------------------------------------------------------------------- the lever


def test_a_near_miss_and_its_fix_become_one_combination(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = make_runner(conn, engine)
    near = near_belt(runner)
    dropped, near_keys = list(runner.dropped), set(runner.near)
    pc.lever_combo(runner)
    [combo] = combos(runner)
    assert [p["title"] for p in combo.variant.meta["parts"]] == [
        near.title,
        "Switch 4 attribute nodes from Strength to Intelligence",
    ]
    assert combo.title == f"{near.title} + Switch 4 attribute nodes from Strength to Intelligence"
    assert combo.cost.div == 2.0 and combo.cost.kind == "trade"
    assert combo.variant.slot == "Belt"  # the part with the highest price
    assert combo.stats == fresh(engine, runner, combo.variant)  # one evaluation of the fold
    assert combo.stats["Int"] >= combo.stats["ReqInt"]
    assert runner.dropped == dropped and set(runner.near) == near_keys  # failures leave no trace
    assert combo.variant.key.startswith("combo:")
    assert combo.value_u >= pv.MIN_VALUE


def test_the_stored_parts_describe_each_change(conn: sqlite3.Connection) -> None:
    runner = make_runner(conn, ComboEngine())
    near_belt(runner)
    pc.lever_combo(runner)
    [combo] = combos(runner)
    item, nodes = combo.variant.meta["parts"]
    assert item["lever"] == "replace" and item["slot"] == "Belt"
    assert item["change"]["swaps"][0]["item_text"] == NEEDS_INT
    assert item["cost"] == {"div": 2.0, "kind": "trade", "note": "listing", "trade_url": None}
    assert nodes["slot"] == "Passive tree" and nodes["cost"]["kind"] == "respec"
    assert len(nodes["change"]["edits"]["attributes"]) == 4
    assert combo.variant.edits is not None and len(combo.variant.edits.attributes) == 4
    assert combo.variant.detail.count("\n") == 1  # one line per part


# --------------------------------------------------------------------------- the keep rules


def pair_runner(
    conn: sqlite3.Connection, engine: ComboEngine, a: Variant, b: Variant
) -> tuple[pf.Runner, Option, Option]:
    runner = make_runner(conn, engine)
    return runner, add(runner, a), add(runner, b)


def test_a_pair_that_beats_the_sum_of_its_parts_is_kept(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0  # two new nodes together give more than each alone
    runner, a, b = pair_runner(conn, engine, tree_variant(1), tree_variant(2))
    pc.lever_combo(runner)
    [pair] = combos(runner)
    assert pair.value_u >= a.value_u + b.value_u + pc.GAIN_OVER_PARTS
    assert pair.stats == fresh(engine, runner, pair.variant)
    assert pair.variant.tree == {"alloc": [1, 2], "dealloc": [5001, 5002]}


def test_a_pair_that_only_adds_up_is_not_kept(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner, a, b = pair_runner(conn, engine, tree_variant(1), tree_variant(2))
    pc.lever_combo(runner)
    assert combos(runner) == []  # U(pair) is about U(a) + U(b), not 0.01 more


def test_a_pair_that_closes_a_gap_no_part_closes_alone_is_kept(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.base_fire = 60.0  # 15 under the cap: a gap
    gloves = swap_variant("Gloves", rare("Mitts", "[EHP+100]", "[FIRE+8]"))
    boots = swap_variant("Boots", rare("Greaves", "[EHP+100]", "[FIRE+8]"))
    runner, a, b = pair_runner(conn, engine, gloves, boots)
    assert runner.ctx.gaps and not any(g["closed"] for o in (a, b) for g in o.gaps)
    pc.lever_combo(runner)
    [pair] = combos(runner)
    assert any(g["closed"] for g in pair.gaps)  # 60 + 16 >= 75
    assert pair.value_u < a.value_u + b.value_u + pc.GAIN_OVER_PARTS  # only the gap rule keeps it


def test_a_pair_is_not_kept_for_a_gap_one_part_closes_alone(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.base_fire = 60.0
    gloves = swap_variant("Gloves", rare("Mitts", "[EHP+100]", "[FIRE+16]"))
    boots = swap_variant("Boots", rare("Greaves", "[EHP+100]", "[FIRE+8]"))
    runner, a, b = pair_runner(conn, engine, gloves, boots)
    assert any(g["closed"] for g in a.gaps)
    pc.lever_combo(runner)
    assert combos(runner) == []


def test_a_pair_with_a_near_miss_is_kept_when_it_passes(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = make_runner(conn, engine)
    cold = swap_variant("Amulet", rare("Cold Pendant", "[EHP+1500]", "[FIRE-20]"))
    assert runner.score(cold, costs.free()) is None  # breaks the fire cap: a near miss
    assert cold.key in runner.near
    fire = add(runner, swap_variant("Gloves", rare("Mitts", "[FIRE+20]")))  # U 0, fixes the cap
    pc.lever_combo(runner)
    [pair] = combos(runner)
    assert "Cold Pendant" in pair.title and "Mitts" in pair.title
    assert pair.value_u < runner.near[cold.key].option.value_u + fire.value_u + pc.GAIN_OVER_PARTS
    assert pair.stats["FireResist"] == 75.0  # the cap holds again
    assert cold.key in runner.near and len(runner.near) == 1  # the near miss itself stays


def test_a_pair_below_the_list_threshold_is_not_kept(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 30.0
    runner, a, b = pair_runner(conn, engine, tree_variant(1), tree_variant(2))
    pc.lever_combo(runner)
    assert combos(runner) == []


def test_a_triple_that_adds_nothing_beyond_its_pair_keeps_the_pair(
    conn: sqlite3.Connection,
) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine)
    add(runner, tree_variant(1))
    add(runner, tree_variant(2))
    add(runner, swap_variant("Gloves", rare("Mitts")))  # changes nothing: U 0
    pc.lever_combo(runner)
    titles = sorted(o.title for o in combos(runner))
    assert titles == ["Allocate 1 + Allocate 2"]


def test_a_triple_that_gains_is_kept_beside_its_pair(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine)
    for node in (1, 2, 3):
        add(runner, tree_variant(node))
    pc.lever_combo(runner)
    sizes = sorted(len(o.variant.meta["parts"]) for o in combos(runner))
    assert 3 in sizes and 2 in sizes
    triple = next(o for o in combos(runner) if len(o.variant.meta["parts"]) == 3)
    assert triple.stats == fresh(engine, runner, triple.variant)


# --------------------------------------------------------------------------- the pool


def test_no_you_decide_option_is_in_the_pool_or_a_combination(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine)
    add(runner, tree_variant(1))
    add(runner, tree_variant(2))
    charm = Variant(
        "goal",
        "Charm 1",
        "A charm",
        "goal:charm",
        swaps=[Swap("Charm 1", rare("Charm", "[EHP+5000]"))],
    )
    decide = runner.score(charm, costs.free())
    assert decide is not None
    decide.variant.meta["decide"] = "only while the charm is active"
    runner.decide.append(decide)
    marked = add(runner, swap_variant("Gloves", rare("Marked", "[EHP+4000]")))
    marked.variant.meta["decide"] = "also marked"  # a mark alone keeps it out as well
    keys = {o.variant.key for o in pc.pool(runner)}
    assert "goal:charm" not in keys and marked.variant.key not in keys
    pc.lever_combo(runner)
    assert all("A charm" not in o.title and "Marked" not in o.title for o in combos(runner))
    assert combos(runner) and all(
        "decide" not in p["change"]["meta"] for o in combos(runner) for p in o.variant.meta["parts"]
    )


def test_the_pool_takes_the_best_singles_gap_options_and_near_misses(
    conn: sqlite3.Connection,
) -> None:
    engine = ComboEngine()
    engine.base_fire = 60.0
    runner = make_runner(conn, engine)
    for i in range(12):  # twelve tree nodes with growing value: only the best 8 are taken
        runner.options[f"tree:add:{i}"] = Option(
            tree_variant(i),
            {},
            pv.Breakdown(0.01 * (i + 1), 0, 0, None, 0),
            costs.free(),
        )
    low = add(runner, swap_variant("Gloves", rare("Low", "[FIRE+16]")))  # closes the fire gap
    # the fire cap is not met at base here, so a fire loss would break nothing: break Intelligence
    near = swap_variant("Amulet", rare("Pendant", "[EHP+900]", "[REQINT+50]"))
    assert runner.score(near, costs.free()) is None
    keys = [o.variant.key for o in pc.pool(runner)]
    assert keys[:8] == [f"tree:add:{i}" for i in range(11, 3, -1)]  # the 8 best by U
    assert low.variant.key in keys  # the gap's best
    assert near.key in keys  # the near miss
    assert len(keys) == len(set(keys))


def test_a_combination_is_never_a_part_of_the_pool(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine)
    add(runner, tree_variant(1))
    add(runner, tree_variant(2))
    pc.lever_combo(runner)
    assert combos(runner)
    assert all(o.lever != "combo" for o in pc.pool(runner))


# --------------------------------------------------------------------------- caps, cost, budget


def test_pairs_triples_and_kept_are_capped(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine)
    monkeypatch.setattr(pc, "POOL_SINGLES", 16)
    for node in range(1, 17):
        add(runner, tree_variant(node))
    sizes: list[int] = []
    real = pc._measure

    def spy(r: pf.Runner, parts: Sequence[pc.Part]) -> Option | None:
        sizes.append(len(parts))
        return real(r, parts)

    monkeypatch.setattr(pc, "_measure", spy)
    pc.lever_combo(runner)
    assert sizes.count(2) == pc.MAX_PAIRS == 60
    assert sizes.count(3) == pc.MAX_TRIPLES == 60
    assert len(combos(runner)) == pc.KEEP == 10
    best = sorted((o.value_u for o in combos(runner)), reverse=True)
    assert best[0] >= best[-1]


def test_the_cost_of_a_combination_is_the_sum_of_its_parts(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine)
    add(runner, tree_variant(1), costs.Cost(3.5, "trade", "x", "https://t/1"))
    add(runner, tree_variant(2), costs.Cost(1.5, "estimate", "about 2 orbs"))
    pc.lever_combo(runner)
    [pair] = combos(runner)
    assert pair.cost.div == 5.0 and pair.cost.kind == "estimate"  # C9: the weakest price
    assert pair.cost.trade_url == "https://t/1"  # the dearest part's search
    assert [p["cost"]["div"] for p in pair.variant.meta["parts"]] == [3.5, 1.5]


def test_a_part_without_a_price_makes_the_combination_unknown(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine)
    add(runner, tree_variant(1), costs.Cost(3.5, "trade", "x"))
    add(runner, tree_variant(2), costs.unknown("a level 20 gem; price not known"))
    pc.lever_combo(runner)
    [pair] = combos(runner)
    assert pair.cost.div is None and pair.cost.kind == "unknown"
    assert "Allocate 2" in pair.cost.note  # names the part
    assert pair.variant.slot == "Passive tree"


def test_a_budget_stop_keeps_the_combinations_found(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine)
    for node in (1, 2, 3, 4):
        add(runner, tree_variant(node))
    runner.env.max_evals = runner.evals + 4  # 4 measurements
    pc.lever_combo(runner)
    assert pc.NOTE_COMBO_BUDGET in runner.notes
    assert 1 <= len(combos(runner)) <= 4
    for option in combos(runner):
        assert option.stats == fresh(engine, runner, option.variant)


def test_the_combinations_leave_the_route_its_share_with_a_goal(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine, goal=True, max_evals=pc.ROUTE_KEEP_EVALS + 4)
    for node in (1, 2, 3, 4):
        add(runner, tree_variant(node))
    pc.lever_combo(runner)
    assert pc.NOTE_COMBO_BUDGET in runner.notes
    assert runner.env.max_evals - runner.evals >= pc.ROUTE_KEEP_EVALS - 1


def test_engine_unavailable_passes_through(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine)
    add(runner, tree_variant(1))
    add(runner, tree_variant(2))
    engine.unavailable = True
    with pytest.raises(EngineUnavailable):
        pc.lever_combo(runner)


def test_one_refused_combination_does_not_end_the_lever(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine)
    add(runner, swap_variant("Gloves", rare("Mitts", "[EHP+100]")))
    for node in (1, 2, 3):
        add(runner, tree_variant(node))
    engine.refuse_text = "Mitts"
    pc.lever_combo(runner)
    assert combos(runner) and all("Mitts" not in o.title for o in combos(runner))
    assert runner.dropped == []  # a refused combination is no drop either


# --------------------------------------------------------------------------- the route


def route_runner(conn: sqlite3.Connection, engine: ComboEngine, **kw: Any) -> pf.Runner:
    runner = make_runner(conn, engine, goal=True, **kw)
    return runner


def buy(
    runner: pf.Runner, slot: str, name: str, ehp: int, div: float | None, *tokens: str
) -> Option:
    """An item option in ``slot`` for ``div`` divines (None: no price)."""
    cost = costs.free() if div == 0 else costs.Cost(div, "trade", "listing" if div else "")
    if div is None:
        cost = costs.unknown("no price")
    return add(runner, swap_variant(slot, rare(name, f"[EHP+{ehp}]", *tokens)), cost)


def titles(route: dict[str, Any]) -> list[str]:
    return [s["title"] for s in route["steps"]]


def fold_stats(engine: ComboEngine, runner: pf.Runner, steps: list[Option]) -> dict[str, Any]:
    """A fresh evaluation of the swaps of ``steps`` in order (a later swap of a slot wins)."""
    by_slot: dict[str, Swap] = {}
    for option in steps:
        for swap in option.variant.swaps:
            by_slot[swap.slot] = swap
    return engine.evaluate(runner.ctx.xml, list(by_slot.values())).stats


def test_no_goal_no_route_but_combinations(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = make_runner(conn, engine)  # no goal
    add(runner, tree_variant(1))
    add(runner, tree_variant(2))
    assert pc.build_route(runner) is None
    pf._LEVER_FUNCS["combo"](runner)
    assert runner.route is None and combos(runner)  # A6: combinations without a route


def test_free_steps_come_first_then_value_per_div(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    buy(runner, "Gloves", "Free Mitts", 1500, 0)
    buy(runner, "Boots", "Dear Boots", 6000, 20)
    buy(runner, "Amulet", "Cheap Amulet", 2500, 1)
    buy(runner, "Belt", "Fair Belt", 3500, 5)
    route = pc.build_route(runner)
    assert route is not None
    assert titles(route) == [
        "Free Mitts in Gloves",
        "Cheap Amulet in Amulet",  # 2500 for 1 div beats 6000 for 20
        "Fair Belt in Belt",
        "Dear Boots in Boots",
    ]
    assert [s["total_cost_div"] for s in route["steps"]] == [0.0, 1.0, 6.0, 26.0]
    assert route["partial"] is False


def test_a_step_without_a_price_or_over_the_budget_is_not_reached(
    conn: sqlite3.Connection,
) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine, budget_div=4.0)
    buy(runner, "Gloves", "Mystery Mitts", 4000, None)
    buy(runner, "Boots", "Dear Boots", 4000, 20)
    buy(runner, "Amulet", "Fair Amulet", 1000, 2)
    route = pc.build_route(runner)
    assert route is not None
    assert titles(route) == ["Fair Amulet in Amulet"]
    reasons = {n["title"]: n["reason"] for n in route["not_reached"]}
    assert reasons["Mystery Mitts in Gloves"] == "price unknown"
    assert reasons["Dear Boots in Boots"] == "over your budget"


def test_goal_items_without_a_listing_are_listed_as_not_reached(conn: sqlite3.Connection) -> None:
    runner = route_runner(conn, ComboEngine())
    runner.goal_missing.append(
        {"kind": "item", "title": "Goal Grip (Gloves)", "reason": "no listing"}
    )
    route = pc.build_route(runner)
    assert route is not None and route["steps"] == []
    assert {"title": "Goal Grip (Gloves)", "reason": "no listing"} in route["not_reached"]


def test_a_better_item_replaces_the_earlier_step_of_its_slot(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    first = buy(runner, "Gloves", "Old Mitts", 1000, 0)
    better = buy(runner, "Gloves", "New Mitts", 3000, 2)
    other = buy(runner, "Boots", "Boots", 1500, 0)
    route = pc.build_route(runner)
    assert route is not None
    assert titles(route) == ["Boots in Boots", "New Mitts in Gloves"]  # never two gloves (A13)
    slots = [p["slot"] for s in route["steps"] for p in s["parts"]]
    assert len(slots) == len(set(slots))
    assert (
        route["steps"][-1]["stats"]["TotalEHP"]
        == fold_stats(engine, runner, [other, better])["TotalEHP"]
    )
    assert first.title not in titles(route)


def test_a_cap_an_earlier_step_won_is_not_lost_again(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.base_fire = 60.0  # the cap is not met at base: a later step may lose it only if...
    runner = route_runner(conn, engine)
    buy(runner, "Gloves", "Cap Mitts", 8000, 0, "[FIRE+15]")  # reaches the cap (75)
    buy(runner, "Boots", "Greedy Boots", 5000, 0, "[FIRE-20]")  # fine at base, loses the cap
    route = pc.build_route(runner)
    assert route is not None
    assert titles(route) == ["Cap Mitts in Gloves"]
    assert route["steps"][0]["stats"]["FireResist"] == 75.0


def test_a_step_that_no_longer_holds_is_dropped_and_the_rest_measured_again(
    conn: sqlite3.Connection,
) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    boots = buy(runner, "Boots", "Boots", 4000, 0)
    buy(runner, "Gloves", "Old Mitts", 2000, 0)
    new = buy(runner, "Gloves", "New Mitts", 9000, 2)

    def override(slots: tuple[str, ...]) -> dict[str, float]:
        # the boots only keep the fire cap together with gloves
        return {"FireResist": 60.0} if slots == ("Boots",) else {}

    engine.override = override
    route = pc.build_route(runner)
    assert route is not None
    assert titles(route) == ["New Mitts in Gloves"]
    dropped = {n["title"]: n["reason"] for n in route["not_reached"]}
    assert dropped[boots.title] == "Fire resistance cap no longer met"
    assert route["steps"][0]["stats"] == pc._RouteBuilder(runner)._stats_json(
        fold_stats(engine, runner, [new])
    )


def test_every_step_equals_one_evaluation_of_all_steps_so_far(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.synergy = 2000.0
    runner = route_runner(conn, engine)
    buy(runner, "Gloves", "Mitts", 1500, 0)
    buy(runner, "Boots", "Greaves", 2500, 1)
    add(runner, tree_variant(1))
    add(runner, tree_variant(2))
    pf._LEVER_FUNCS["combo"](runner)  # combinations first, as in a run
    route = runner.route
    assert route is not None and len(route["steps"]) >= 2
    by_slot: dict[str, Swap] = {}
    alloc: list[int] = []
    dealloc: list[int] = []
    for step in route["steps"]:
        for part in step["parts"]:  # fold every PART of the step, one after the other
            for raw in part["change"]["swaps"]:
                by_slot[raw["slot"]] = Swap(raw["slot"], raw["item_text"])
            alloc += (part["change"]["tree"] or {}).get("alloc", [])
            dealloc += (part["change"]["tree"] or {}).get("dealloc", [])
        tree = {"alloc": sorted(set(alloc)), "dealloc": sorted(set(dealloc))} if alloc else None
        want = engine.evaluate(runner.ctx.xml, list(by_slot.values()), tree=tree).stats
        for key, value in step["stats"].items():
            assert value == want[key], (step["title"], key)


def test_the_goal_shares_start_and_follow_each_step(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine, goal_stats={"TotalEHP": 20_000.0, "Armour": 0.0})
    buy(runner, "Gloves", "Mitts", 2000, 0)
    route = pc.build_route(runner)
    assert route is not None
    assert route["goal"] == {"TotalEHP": 0.5, "Armour": None, "EnergyShield": None}
    assert route["steps"][0]["goal"]["TotalEHP"] == pytest.approx(0.6)
    assert route["start"]["TotalEHP"] == 10_000.0 and route["start"]["Str"] == 200.0
    assert route["steps"][0]["suggestion_key"] == "replace:Gloves:Mitts"


def test_the_route_has_at_most_eight_steps(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    slots = ["Gloves", "Boots", "Amulet", "Belt", "Ring 1", "Ring 2", "Helmet", "Body Armour"]
    for i, slot in enumerate(slots + ["Weapon 1", "Weapon 2"]):
        buy(runner, slot, f"Item{i}", 1000 + 100 * i, 0)
    route = pc.build_route(runner)
    assert route is not None and len(route["steps"]) == pc.MAX_ROUTE_STEPS


def test_you_decide_options_never_enter_the_route(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    marked = buy(runner, "Gloves", "Marked", 9000, 0)
    marked.variant.meta["decide"] = "only while active"
    listed = buy(runner, "Boots", "Listed", 9000, 0)
    runner.decide.append(listed)
    ok = buy(runner, "Amulet", "Plain", 1000, 0)
    route = pc.build_route(runner)
    assert route is not None and titles(route) == [ok.title]


def test_a_combination_is_folded_part_by_part_onto_the_route(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    near = swap_variant("Belt", NEEDS_INT)
    assert runner.score(near, costs.Cost(2.0, "trade", "listing")) is None
    pc.lever_combo(runner)
    [combo] = combos(runner)
    route = pc.build_route(runner)
    assert route is not None and titles(route) == [combo.title]
    [step] = route["steps"]
    assert len(step["parts"]) == 2 and step["stats"]["Int"] >= step["stats"]["ReqInt"]
    assert step["stats"]["TotalEHP"] == combo.stats["TotalEHP"]
    assert step["suggestion_key"] == combo.variant.key and step["cost"]["div"] == 2.0


def test_a_route_budget_stop_keeps_what_was_measured_and_is_partial(
    conn: sqlite3.Connection,
) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    first = buy(runner, "Gloves", "Mitts", 3000, 0)
    buy(runner, "Boots", "Greaves", 2000, 0)
    buy(runner, "Amulet", "Pendant", 1000, 0)
    runner.env.max_evals = runner.evals + 4  # round 1 (3 candidates) and one more measurement
    route = pc.build_route(runner)
    assert route is not None and route["partial"] is True
    assert titles(route) == [first.title]
    assert route["steps"][0]["stats"]["TotalEHP"] == fold_stats(engine, runner, [first])["TotalEHP"]
    assert pc.NOTE_ROUTE_BUDGET in runner.notes


def test_a_route_without_any_budget_left_is_empty_and_partial(conn: sqlite3.Connection) -> None:
    runner = route_runner(conn, ComboEngine())
    buy(runner, "Gloves", "Mitts", 3000, 0)
    runner.env.max_evals = runner.evals
    route = pc.build_route(runner)
    assert route == {**route, "steps": [], "partial": True}  # type: ignore[dict-item]


def test_the_route_stays_within_80_evaluations(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    for i in range(40):
        buy(runner, "Gloves" if i % 2 else "Boots", f"Item{i}", 100 + 10 * i, 0)
    before = len(engine.evaluated)
    pc.build_route(runner)
    assert len(engine.evaluated) - before <= pc.MAX_ROUTE_EVALS


# --------------------------------------------------------------------------- refit on the route

NEEDS_INT_GLOVES = rare("Mitts", "[EHP+700]", "[REQINT+55]")  # misses 25 Int alone: 5 nodes


def attribute_nodes_of(route: dict[str, Any]) -> list[int]:
    """The nodes switched by all steps of the route, with repeats."""
    return [
        int(n)
        for step in route["steps"]
        for part in step["parts"]
        for n in ((part["change"].get("edits") or {}).get("attributes") or {})
    ]


def two_near_items(conn: sqlite3.Connection, engine: ComboEngine) -> pf.Runner:
    runner = route_runner(conn, engine)
    near_belt(runner)
    near_belt(runner, NEEDS_INT_GLOVES, "Gloves")
    pc.lever_combo(runner)
    return runner


def test_the_fixer_switches_are_marked_for_the_route(conn: sqlite3.Connection) -> None:
    runner = make_runner(conn, ComboEngine())
    near_belt(runner)
    pc.lever_combo(runner)
    [combo] = combos(runner)
    item, nodes = combo.variant.meta["parts"]
    assert nodes["change"]["meta"]["switch"] is True
    assert "switch" not in item["change"]["meta"]


def test_two_items_whose_fixes_overlap_end_up_on_the_route_with_disjoint_nodes(
    conn: sqlite3.Connection,
) -> None:
    engine = ComboEngine()
    runner = two_near_items(conn, engine)
    first = {o.title: o for o in combos(runner)}
    assert len(first) == 2  # both fixers worked on the base build and chose the same low nodes
    route = pc.build_route(runner)
    assert route is not None and len(route["steps"]) == 2
    nodes = attribute_nodes_of(route)
    assert len(nodes) == len(set(nodes)) == 15  # 4 for the belt, 11 more for the gloves
    last = route["steps"][-1]
    assert last["stats"]["Int"] >= last["stats"]["ReqInt"]
    # the numbers are ONE evaluation of every folded part
    swaps = [
        Swap(r["slot"], r["item_text"])
        for step in route["steps"]
        for part in step["parts"]
        for r in part["change"]["swaps"]
    ]
    edits = BuildEdits(attributes={n: "int" for n in nodes})
    want = engine.evaluate(xmledit.apply_edits(runner.ctx.xml, edits), swaps).stats
    for key, value in last["stats"].items():
        assert value == want[key], key
    # the first step is the stored combination; the other one was made again: no suggestion
    keys = [s["suggestion_key"] for s in route["steps"]]
    assert keys.count(None) == 1
    kept = next(s for s in route["steps"] if s["suggestion_key"] is not None)
    assert kept["title"] in first and kept["suggestion_key"] == first[kept["title"]].variant.key
    again = next(s for s in route["steps"] if s["suggestion_key"] is None)
    assert again["title"] == " + ".join(p["title"] for p in again["parts"])
    assert again["title"].startswith("Mitts in Gloves + Switch 11 attribute nodes")
    assert again["cost"]["div"] == 2.0 and again["cost"]["kind"] == "trade"


def test_the_nodes_of_a_kept_step_are_not_used_again(conn: sqlite3.Connection) -> None:
    """Break: the overlay / exclusion of the kept steps' nodes -> the second fix would take the
    same lowest ids again and the route could not meet the requirement."""
    engine = ComboEngine()
    runner = two_near_items(conn, engine)
    route = pc.build_route(runner)
    assert route is not None
    strs = sorted(n for n, k in _NODES.items() if k == "str")
    assert sorted(attribute_nodes_of(route)) == strs[:15]


def test_a_second_item_that_needs_no_switch_any_more_gets_none(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    add(runner, swap_variant("Belt", rare("Gem Belt", "[EHP+500]", "[INT+30]")))
    near_belt(runner, rare("Mitts", "[EHP+900]", "[REQINT+50]"), "Gloves")  # short alone
    pc.lever_combo(runner)
    route = pc.build_route(runner)
    assert route is not None
    assert titles(route) == ["Gem Belt in Belt", "Mitts in Gloves"]
    mitts = route["steps"][1]
    assert [p["title"] for p in mitts["parts"]] == ["Mitts in Gloves"]  # no node switch at all
    assert mitts["suggestion_key"] is None  # not the stored combination any more
    assert attribute_nodes_of(route) == []
    assert mitts["stats"]["Int"] >= mitts["stats"]["ReqInt"]


def test_a_donor_requirement_holds_on_the_route_state(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.base_attr = {
        "str": 130.0,
        "dex": 60.0,
        "int": 90.0,
    }  # Str spare 30: 6 nodes (Dex has less spare)
    runner = route_runner(conn, engine)
    near_belt(runner)  # 4 nodes: fine at base
    near_belt(runner, NEEDS_INT_GLOVES, "Gloves")  # 5 nodes: fine at base, not after the belt
    pc.lever_combo(runner)
    assert len(combos(runner)) == 2
    route = pc.build_route(runner)
    assert route is not None and len(route["steps"]) == 1
    step = route["steps"][0]
    assert step["stats"]["Str"] >= step["stats"]["ReqStr"]
    other = "Mitts in Gloves" if "Belt" in step["title"] else "Mind Belt in Belt"
    reasons = {n["title"]: n["reason"] for n in route["not_reached"]}
    assert reasons[other] == "Intelligence requirement no longer met"


def test_a_refit_failure_is_listed_once_per_item_with_its_reason(
    conn: sqlite3.Connection,
) -> None:
    engine = ComboEngine()
    engine.base_attr = {"str": 130.0, "dex": 60.0, "int": 90.0}
    runner = route_runner(conn, engine)
    near_belt(runner)
    near_belt(runner, NEEDS_INT_GLOVES, "Gloves")
    pc.lever_combo(runner)
    twin = next(o for o in combos(runner) if "Mitts" in o.title)
    clone = Option(
        Variant(**{**twin.variant.__dict__, "key": "combo:twin", "title": twin.title + "!"}),
        twin.stats,
        twin.breakdown,
        twin.cost,
    )
    runner.options[clone.variant.key] = clone  # a second combination of the same item
    route = pc.build_route(runner)
    assert route is not None
    entries = [n for n in route["not_reached"] if n["title"] == "Mitts in Gloves"]
    assert len(entries) == 1  # not one per combination of the item


def three_free_items(runner: pf.Runner) -> list[Option]:
    return [
        buy(runner, "Gloves", "Mitts", 3000, 0),
        buy(runner, "Boots", "Greaves", 2000, 0),
        buy(runner, "Amulet", "Pendant", 1000, 0),
    ]


def test_the_reasons_of_candidates_that_failed_in_the_last_state(
    conn: sqlite3.Connection,
) -> None:
    engine = ComboEngine()
    engine.base_fire = 60.0
    runner = route_runner(conn, engine)
    buy(runner, "Gloves", "Cap Mitts", 8000, 0, "[FIRE+15]")
    buy(runner, "Boots", "Greedy Boots", 5000, 0, "[FIRE-20]")  # loses the cap again
    buy(runner, "Amulet", "Late Pendant", 1000, 0)
    add(runner, tree_variant(1))
    far = Variant(
        "tree",
        "Passive tree",
        "Allocate five nodes",
        "tree:add:far",
        tree={"alloc": [11, 12, 13, 14, 15]},
    )
    add(runner, far)
    engine.override = lambda slots: {"TotalEHP": 18000.0} if slots == ("Amulet", "Gloves") else {}
    route = pc.build_route(runner)
    assert route is not None
    reasons = {n["title"]: n["reason"] for n in route["not_reached"]}
    assert reasons["Greedy Boots in Boots"] == "Fire resistance cap no longer met"
    assert reasons["Allocate five nodes"] == "takes more passives than it removes"
    assert reasons["Late Pendant in Amulet"] == "adds too little on top of the route"


def test_pob_that_cannot_measure_a_candidate_is_the_reason(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    buy(runner, "Gloves", "Good Mitts", 3000, 0)
    buy(runner, "Boots", "Bad Boots", 2000, 0)
    engine.refuse_text = "Bad"
    route = pc.build_route(runner)
    assert route is not None and titles(route) == ["Good Mitts in Gloves"]
    assert {"title": "Bad Boots in Boots", "reason": "PoB could not measure it"} in (
        route["not_reached"]
    )


def test_a_sixth_candidate_is_tried_when_the_first_five_fail(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    slots = ["Gloves", "Boots", "Amulet", "Belt", "Ring 1", "Helmet"]
    for i, slot in enumerate(slots[:5]):
        buy(runner, slot, f"Bad{i}", 5000 - 100 * i, 0)
    good = buy(runner, slots[5], "Good", 1000, 0)
    engine.refuse_text = "Bad"
    route = pc.build_route(runner)
    assert route is not None and titles(route) == [good.title]
    failed = [n for n in route["not_reached"] if n["reason"] == "PoB could not measure it"]
    assert len(failed) == 5


def test_not_reached_lists_one_entry_per_item_best_first_and_at_most_ten(
    conn: sqlite3.Connection,
) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    for i in range(12):
        buy(runner, "Gloves", f"Bad{i:02d}", 1000 + 100 * i, 0)
    engine.refuse_text = "Bad"
    route = pc.build_route(runner)
    assert route is not None and route["steps"] == []
    listed = [n["title"] for n in route["not_reached"]]
    assert len(listed) == pc.MAX_REASONS
    assert listed == [f"Bad{i:02d} in Gloves" for i in range(11, 1, -1)]  # best own U first


def test_an_item_a_step_replaced_is_not_listed(conn: sqlite3.Connection) -> None:
    runner = route_runner(conn, ComboEngine())
    buy(runner, "Gloves", "Old Mitts", 1000, 0)
    buy(runner, "Gloves", "New Mitts", 3000, 2)
    route = pc.build_route(runner)
    assert route is not None and titles(route) == ["New Mitts in Gloves"]
    assert route["not_reached"] == []  # the better item of the slot is a step: nothing to say


def test_candidates_never_tried_are_listed_when_the_budget_ends(conn: sqlite3.Connection) -> None:
    runner = route_runner(conn, ComboEngine())
    first, second, third = three_free_items(runner)
    runner.env.max_evals = runner.evals + 4
    route = pc.build_route(runner)
    assert route is not None and route["partial"] is True and titles(route) == [first.title]
    reasons = {n["title"]: n["reason"] for n in route["not_reached"]}
    assert reasons == {
        second.title: "not measured: budget reached",
        third.title: "not measured: budget reached",
    }


def test_a_budget_stop_during_a_refit_keeps_the_route_valid_and_partial(
    conn: sqlite3.Connection,
) -> None:
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    near_belt(runner)
    pc.lever_combo(runner)  # the belt and its node switches: one combination
    mitts = buy(runner, "Gloves", "Free Mitts", 1500, 0)
    # round 1: the mitts (1) and the belt made again (3); round 2: the belt again, stopped
    runner.env.max_evals = runner.evals + 6
    route = pc.build_route(runner)
    assert route is not None and route["partial"] is True
    assert titles(route) == [mitts.title]
    assert route["steps"][0]["stats"]["TotalEHP"] == fold_stats(engine, runner, [mitts])["TotalEHP"]
    assert route["not_reached"] == [
        {"title": "Mind Belt in Belt", "reason": "not measured: budget reached"}
    ]
    assert pc.NOTE_ROUTE_BUDGET in runner.notes


def test_a_failed_refit_is_not_repeated_on_the_same_route(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    engine.base_attr = {"str": 130.0, "dex": 60.0, "int": 90.0}
    runner = route_runner(conn, engine)
    near_belt(runner)
    near_belt(runner, NEEDS_INT_GLOVES, "Gloves")
    pc.lever_combo(runner)
    builder = pc._RouteBuilder(runner)
    cands = builder.candidates()
    builder.greedy(cands)
    before = len(engine.evaluated)
    for cand in builder._open(cands):
        assert builder._try(cand) is None
    assert len(engine.evaluated) == before  # the same failure is answered from memory


def test_the_final_re_measure_makes_a_step_again_before_it_drops_it(
    conn: sqlite3.Connection,
) -> None:
    """A later, better item for the belt's slot leaves the gloves' switches too few: the gloves
    are made again on the state they now have instead of being dropped."""
    engine = ComboEngine()
    runner = two_near_items(conn, engine)
    steps = [pc._cand_of(o) for o in combos(runner)]
    builder = pc._RouteBuilder(runner)
    belt, gloves = (c for c in steps if c is not None)
    if "Belt" not in belt.slots:
        belt, gloves = gloves, belt
    builder.steps = [pc._Step(gloves, None), pc._Step(belt, None)]  # as if the belt came last
    builder.remeasure()
    assert [s.cand.item_title for s in builder.steps] == [gloves.item_title, belt.item_title]
    assert builder.not_reached == []
    nodes = [n for s in builder.steps for c in s.cand.changes for n in c.edits.attributes]
    assert len(nodes) == len(set(nodes))
    last = builder.steps[-1].option
    assert last is not None and last.stats["Int"] >= last.stats["ReqInt"]


# --------------------------------------------------------------------------- near-identical


def fake_combo(
    nodes: int,
    parts: int,
    u: float,
    text: str = "Belt text",
    key: str = "",
    div: float | None = 0.0,
) -> pc._Combo:
    variant = Variant(
        "combo",
        "Belt",
        key or f"{text}+{nodes}+{parts}",
        key or f"combo:{text}:{nodes}:{parts}:{u}:{div}",
        swaps=[Swap("Belt", text)] if text else [],
        edits=BuildEdits(attributes={100 + i: "int" for i in range(nodes)}),
    )
    option = Option(variant, {}, pv.Breakdown(u, 0, 0, None, 0), paid(div))
    return pc._Combo([option] * parts, option, False)


def test_near_identical_combinations_are_reduced_to_the_simplest() -> None:
    four = fake_combo(4, 2, 0.30)
    five = fake_combo(5, 2, 0.30)
    many = fake_combo(14, 2, 0.3004)  # a hair better: within MIN_VALUE, not a real gain
    more_parts = fake_combo(4, 3, 0.30)
    kept = pc._dedupe([many, five, more_parts, four])
    assert [c.option.variant.key for c in kept] == [four.option.variant.key]


def test_a_really_better_combination_of_the_same_items_is_kept() -> None:
    simple = fake_combo(4, 2, 0.30)
    better = fake_combo(4, 3, 0.30 + 2 * pv.MIN_VALUE)
    dearer_same = fake_combo(5, 3, 0.30 + 2 * pv.MIN_VALUE)
    kept = pc._dedupe([dearer_same, better, simple])
    assert {c.option.variant.key for c in kept} == {
        simple.option.variant.key,
        better.option.variant.key,
    }


def test_other_items_and_combinations_without_items_are_not_grouped() -> None:
    a, b = fake_combo(4, 2, 0.3, "A"), fake_combo(4, 2, 0.3, "B")
    t1, t2 = fake_combo(2, 2, 0.2, "", "t1"), fake_combo(2, 2, 0.2, "", "t2")
    assert len(pc._dedupe([a, b, t1, t2])) == 4


# --------------------------------------------------------------------------- fix round 1


def paid(div: float | None) -> costs.Cost:
    if div is None:
        return costs.unknown("no price")
    return costs.free() if div == 0 else costs.Cost(div, "trade", "listing")


def test_a_dearer_try_that_gains_more_does_not_beat_a_cheaper_one() -> None:
    """R1: 2 parts, gain 1.0 for 2 div against one part, gain 3.0 for 60 div: the first."""

    def tried(key: str, n_parts: int, gain: float, div: float) -> pc._Try:
        option = Option(
            Variant("combo", "Belt", key, key), {}, pv.Breakdown(gain, 0, 0, None, 0), paid(div)
        )
        cand = pc._Cand(option, [], [{}] * n_parts, frozenset())
        return pc._Try(cand, option, gain, [])

    combination, single = tried("a-combo", 2, 1.0, 2.0), tried("b-single", 1, 3.0, 60.0)
    assert pc._choose([single, combination]) is combination
    # as good both ways within MIN_VALUE: the shorter one; dearer for the same gain: not level
    dear_short = tried("c", 1, 1.0, 5.0)
    assert pc._choose([combination, dear_short]) is combination
    cheap_short = tried("d", 1, 1.0 - pv.MIN_VALUE / 2, 1.0)
    assert pc._choose([combination, cheap_short]) is cheap_short


def test_salvage_keeps_a_later_step_only_behind_the_same_candidates(
    conn: sqlite3.Connection,
) -> None:
    """R2: a step made again (another candidate object) takes the later numbers with it."""
    runner = route_runner(conn, ComboEngine())
    a, b, c = (
        buy(runner, slot, name, 1000, 0)
        for slot, name in (("Gloves", "A"), ("Boots", "B"), ("Amulet", "C"))
    )
    ca, cb, cc = (pc._cand_of(o) for o in (a, b, c))
    assert ca and cb and cc
    builder = pc._RouteBuilder(runner)
    todo = [pc._Step(ca, a), pc._Step(cb, b), pc._Step(cc, c)]
    again = pc._Step(pc._cand_of(a) or ca, a)  # the first step, made again: another object
    assert builder._salvage([again], todo, 1) == []
    assert builder._salvage([todo[0]], todo, 1) == todo[1:]
    assert builder._salvage([], todo, 1) == []  # the first one was dropped


def test_a_refit_without_evaluations_left_is_not_measured_not_a_break(
    conn: sqlite3.Connection,
) -> None:
    """R6: the re-measure has no evaluation left for the refit: that is what it says."""
    engine = ComboEngine()
    runner = two_near_items(conn, engine)
    cands = [c for c in (pc._cand_of(o) for o in combos(runner)) if c is not None]
    gloves = next(c for c in cands if "Gloves" in c.slots)
    belt = next(c for c in cands if "Belt" in c.slots)
    builder = pc._RouteBuilder(runner)
    builder.steps = [pc._Step(gloves, None), pc._Step(belt, None)]
    builder.used = pc.MAX_ROUTE_EVALS - 2  # the gloves take one; the belt's refit finds none
    builder.remeasure()
    assert [s.cand.item_title for s in builder.steps] == [gloves.item_title]
    builder.finish()
    assert builder.not_reached == [{"title": belt.item_title, "reason": pc.NO_BUDGET}]
    assert builder.partial is True


def test_the_cut_is_reset_for_each_round_and_a_full_budget_makes_it_partial(
    conn: sqlite3.Connection,
) -> None:
    """R7."""
    runner = route_runner(conn, ComboEngine())
    buy(runner, "Gloves", "Mitts", 1000, 0)
    builder = pc._RouteBuilder(runner)
    cands = builder.candidates()
    builder.cut = True  # left from a round before
    assert builder._round([]) == [] and builder.cut is False
    builder.used = pc.MAX_ROUTE_EVALS - 1
    assert builder._round(cands) == [] and builder.cut and builder.partial


def test_damage_lost_is_said_only_when_damage_was_lost(conn: sqlite3.Connection) -> None:
    """R8."""
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    buy(runner, "Gloves", "Mitts", 3000, 0)
    engine.override = lambda slots: {"DamageDPS": 0.0}
    route = pc.build_route(runner)
    assert route is not None and route["steps"] == []
    assert route["not_reached"] == [{"title": "Mitts in Gloves", "reason": "damage lost"}]
    engine.override = None

    def broken(*_args: Any, **_kw: Any) -> Any:
        raise EngineError("carry failed")

    runner._dps = broken  # type: ignore[method-assign]
    route = pc.build_route(runner)
    assert route is not None and route["steps"] == []
    assert route["not_reached"] == [
        {"title": "Mitts in Gloves", "reason": "PoB could not measure it"}
    ]


def test_a_candidate_that_edits_a_node_an_earlier_step_switched_is_not_valid(
    conn: sqlite3.Connection,
) -> None:
    """R9: not refittable -> its own reason; the step before keeps its nodes."""
    engine = ComboEngine()
    engine.per_node = 20.0  # one node repairs the belt
    runner = route_runner(conn, engine)
    near_belt(runner)
    pc.lever_combo(runner)
    strs = sorted(n for n, k in _NODES.items() if k == "str")
    attrs = Variant(
        "goal",
        "Passive tree",
        "Set 2 attribute nodes like the goal",
        "goal:attrs",
        edits=BuildEdits(attributes={strs[0]: "int", strs[1]: "int"}),
    )
    add(runner, attrs, costs.Cost(3.0, "trade", "x"))
    route = pc.build_route(runner)
    assert route is not None
    assert titles(route) == [
        "Mind Belt in Belt + Switch 1 attribute node from Strength to Intelligence"
    ]
    reasons = {n["title"]: n["reason"] for n in route["not_reached"]}
    assert reasons[attrs.title] == pc.CONFLICT


def test_the_cache_knows_a_step_by_its_number_not_its_key(conn: sqlite3.Connection) -> None:
    """R10: a failed try is not repeated on the same route, but a step made again with the
    same key is another route."""
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    mitts = buy(runner, "Gloves", "Mitts", 1000, 0)
    boots = buy(runner, "Boots", "Boots", 1000, 0)
    first, other = pc._cand_of(mitts), pc._cand_of(boots)
    assert first and other
    builder = pc._RouteBuilder(runner)
    builder.steps = [pc._Step(first, mitts)]
    engine.refuse_text = "Boots"
    assert builder._try(other) is None
    engine.refuse_text = ""
    assert builder._try(other) is None  # the same route: answered from memory
    builder.steps = [pc._Step(first, mitts)]  # the same key, made again: a new step
    assert builder._try(other) is not None


def test_one_entry_per_item_from_every_source_and_none_for_a_step(
    conn: sqlite3.Connection,
) -> None:
    """R4: no price + a goal part of the same item + a failed try = ONE entry; an item or
    slot of a step is never listed."""
    engine = ComboEngine()
    runner = route_runner(conn, engine)
    buy(runner, "Gloves", "Free Mitts", 3000, 0)
    buy(runner, "Boots", "Mystery Boots", 2000, None)
    runner.goal_missing.extend(
        [
            {"kind": "item", "title": "Mystery Boots (Boots)", "reason": "no listing"},
            {"kind": "item", "title": "Free Mitts (Gloves)", "reason": "trade not available"},
            {"kind": "item", "title": "Goal Nails (Gloves)", "reason": "no listing"},
            {"kind": "item", "title": "Other Cap (Helmet)", "reason": "no listing"},
        ]
    )
    route = pc.build_route(runner)
    assert route is not None and titles(route) == ["Free Mitts in Gloves"]
    assert route["not_reached"] == [
        {"title": "Mystery Boots in Boots", "reason": "price unknown"},
        {"title": "Goal Nails (Gloves)", "reason": "no listing"},  # other gloves are a step
        {"title": "Other Cap (Helmet)", "reason": "no listing"},
    ]


def test_a_dropped_step_is_listed_by_its_item_title(conn: sqlite3.Connection) -> None:
    """R5."""
    runner = two_near_items(conn, ComboEngine())
    cand = next(c for c in (pc._cand_of(o) for o in combos(runner)) if c and "Belt" in c.slots)
    builder = pc._RouteBuilder(runner)
    builder._drop(pc._Step(cand, None), "Intelligence requirement no longer met")
    builder.finish()
    assert builder.not_reached == [
        {"title": "Mind Belt in Belt", "reason": "Intelligence requirement no longer met"}
    ]


def test_a_node_switch_never_comes_into_a_combination_alone(conn: sqlite3.Connection) -> None:
    """C1: "Hat + 4 switched nodes" is no answer; the belt with its nodes is."""
    engine = ComboEngine()
    runner = make_runner(conn, engine)
    near_belt(runner)
    add(runner, swap_variant("Helmet", rare("Hat", "[EHP+3000]")))
    pc.lever_combo(runner)
    assert [o.title for o in combos(runner)] == [
        "Mind Belt in Belt + Switch 4 attribute nodes from Strength to Intelligence"
    ]
    assert pc.pool(runner, {}) and all(
        not o.variant.meta.get("switch") for o in pc.pool(runner, {})
    )


def test_a_repaired_item_can_be_combined_with_another_good_item(conn: sqlite3.Connection) -> None:
    engine = ComboEngine()
    runner = make_runner(conn, engine)
    near_belt(runner)
    add(runner, swap_variant("Helmet", rare("Hat", "[EHP+3000]")))
    engine.override = lambda slots: {"TotalEHP": 40_000.0} if slots == ("Belt", "Helmet") else {}
    pc.lever_combo(runner)
    both = [o for o in combos(runner) if "Hat" in o.title]
    assert [o.title for o in both] == [
        "Hat in Helmet + Mind Belt in Belt + Switch 4 attribute nodes from Strength to Intelligence"
    ]
    assert both[0].stats == fresh(engine, runner, both[0].variant)


def test_an_unrelated_item_does_not_ride_along_with_a_repaired_one(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repaired belt is extended as one part (no pair was measured): the hat adds only what
    it gives alone, so the near miss inside the unit must not carry it in."""
    engine = ComboEngine()
    runner = make_runner(conn, engine)
    near_belt(runner)
    add(runner, swap_variant("Helmet", rare("Hat", "[EHP+3000]")))
    monkeypatch.setattr(pc, "MAX_PAIRS", 0)
    pc.lever_combo(runner)
    assert [o.title for o in combos(runner)] == [
        "Mind Belt in Belt + Switch 4 attribute nodes from Strength to Intelligence"
    ]


def test_the_fixer_tries_the_next_donor_when_one_has_too_few_nodes(
    conn: sqlite3.Connection,
) -> None:
    """C2 + C3: Dexterity has the most spare points but only 2 nodes (5 each: not enough)."""
    engine = ComboEngine()
    engine.base_attr = {"str": 200.0, "dex": 300.0, "int": 90.0}
    runner = make_runner(conn, engine)
    near = near_belt(runner)
    engine.evaluated.clear()
    variants = pc.attribute_fix(runner, near)
    assert [v.title for v in variants] == ["Switch 4 attribute nodes from Strength to Intelligence"]
    assert len(engine.evaluated) <= pc.FIX_EVALS + 1  # the same evaluations, tries + final


def test_a_donor_with_few_nodes_gives_what_it_has_when_a_node_is_worth_10(
    conn: sqlite3.Connection,
) -> None:
    """C3: the first count (4) is larger than the donor's usable nodes (2): try with all."""
    engine = ComboEngine()
    engine.per_node = 10.0
    engine.base_attr = {"str": 200.0, "dex": 300.0, "int": 90.0}
    runner = make_runner(conn, engine)
    near = near_belt(runner)
    variants = pc.attribute_fix(runner, near)
    assert [v.title for v in variants] == [
        "Switch 2 attribute nodes from Dexterity to Intelligence"
    ]


def test_the_fixer_retries_with_fewer_nodes_when_the_donor_would_fall_short(
    conn: sqlite3.Connection,
) -> None:
    """C3: 10 points per node, Str spare 25: 4 nodes would take Str to 85; 2 nodes do it."""
    engine = ComboEngine()
    engine.per_node = 10.0
    engine.base_attr = {"str": 125.0, "dex": 50.0, "int": 90.0}
    runner = make_runner(conn, engine)
    near = near_belt(runner)
    engine.evaluated.clear()
    variants = pc.attribute_fix(runner, near)
    assert [len(v.edits.attributes) for v in variants] == [2]  # type: ignore[union-attr]
    assert len(engine.evaluated) == 3  # 4 nodes (donor falls short), 2 nodes, final


def test_the_combinations_group_by_item_and_prefer_the_cheaper_simpler_answer() -> None:
    """C4: priced before unpriced, cheaper first; another listing of the same item is another
    answer; a dearer one stays only when it is really better."""
    cheap = fake_combo(5, 2, 0.30, div=1.0)
    dear = fake_combo(4, 2, 0.30, div=9.0)
    unknown = fake_combo(4, 2, 0.30, div=None)
    kept = pc._dedupe([unknown, dear, cheap])
    assert [c.option.variant.key for c in kept] == [cheap.option.variant.key]
    better = fake_combo(4, 2, 0.30 + 2 * pv.MIN_VALUE, div=9.0)
    assert len(pc._dedupe([cheap, better])) == 2
    listing = fake_combo(4, 2, 0.30, "Belt text, other listing", div=1.0)
    assert len(pc._dedupe([cheap, listing])) == 2  # same name, another text: not grouped
    near = fake_combo(4, 2, 0.30 + pv.MIN_VALUE / 2, div=1.0)
    assert len(pc._dedupe([cheap, near])) == 1  # within MIN_VALUE: the same answer


def test_the_fixer_respects_the_room_the_route_needs(conn: sqlite3.Connection) -> None:
    """C7: with a goal the fixer stops before a near miss when the route would starve."""
    engine = ComboEngine()
    runner = make_runner(conn, engine, goal=True, max_evals=pc.ROUTE_KEEP_EVALS)
    near_belt(runner)
    engine.evaluated.clear()
    pc.lever_combo(runner)
    assert engine.evaluated == []
    assert pc.NOTE_COMBO_BUDGET in runner.notes


def test_too_many_engine_errors_end_the_lever_and_the_run(conn: sqlite3.Connection) -> None:
    """C8: single errors are skipped, the one past ENGINE_ERRORS_MAX goes through."""
    from poe2gp import planner_goal

    variant = swap_variant("Gloves", rare("Mitts", "[EHP+100]"))
    for call in (
        lambda r: pc._score(r, variant, costs.free()),
        lambda r: pc._probe(r, variant),
        lambda r: planner_goal._score(r, variant, costs.free()),
    ):
        engine = ComboEngine()
        runner = make_runner(conn, engine)
        engine.error = True
        for _ in range(pf.ENGINE_ERRORS_MAX):
            assert call(runner) is None
        with pytest.raises(EngineError):
            call(runner)


def test_a_sum_of_prices_is_as_uncertain_as_its_weakest_price() -> None:
    """C9."""
    v = Variant("tree", "Passive tree", "x", "k")
    parts = [
        pc.Part(v, costs.Cost(1.0, "trade", "a", "https://t/a")),
        pc.Part(v, costs.Cost(3.0, "assumed", "b", "https://t/b")),
        pc.Part(v, costs.Cost(0.0, "unknown", "free part", None)),
    ]
    total = pc.sum_cost(parts)
    assert (total.div, total.kind, total.trade_url) == (4.0, "assumed", "https://t/b")
    assert pc.sum_cost([pc.Part(v, costs.respec(2))]).kind == "respec"


# --------------------------------------------------------------------------- real engine (A1)

ROOT = Path(__file__).resolve().parent.parent
MAGEBLOOD = """Rarity: UNIQUE
Mageblood
Heavy Belt
Item Level: 80
LevelReq: 60
Implicits: 1
{range:0.5}Has (1-2) Charm Slot
+(380-420) to maximum Energy Shield
{range:0.5}(20-30)% increased Flask Charges gained
"""


def _pob_dir() -> Path | None:
    import os

    for cand in (os.environ.get("POE2GP_TEST_POB_DIR"), str(ROOT / ".cache" / "pob")):
        if cand and (Path(cand) / "src" / "HeadlessWrapper.lua").is_file():
            return Path(cand)
    return None


@pytest.fixture(scope="module")
def real_engine() -> Iterator[Any]:
    pob = _pob_dir()
    if pob is None:
        pytest.skip("no PoB install (POE2GP_TEST_POB_DIR or <repo>/.cache/pob)")
    from poe2gp.pob_engine import PobEngine

    engine = PobEngine(pob, timeout=120)
    yield engine
    engine.close()


def real_runner(conn: sqlite3.Connection, engine: Any) -> pf.Runner:
    stats = engine.evaluate(PLAN_XML).stats
    ctx = pf.Context(
        conn=conn,
        plan=SimpleNamespace(id=1, league_id=1, budget_div=None),  # type: ignore[arg-type]
        snapshot=None,  # type: ignore[arg-type]
        xml=PLAN_XML,
        base_stats=stats,
        base_sources={},
        base=pv.measure(stats, stats.get("DamageDPS")),
        items=engine.item_texts(PLAN_XML),
        targets=[],
        targets_norm=[],
        steps=[],
        book={},
        level=90,
        gaps=pv.base_gaps(stats, []),
    )
    env = pf.FinderEnv(engine=engine, league_name="League", clock=lambda: 0.0)
    return pf.Runner(conn, 1, ctx, env)


def test_real_engine_a_belt_that_breaks_only_intelligence_gets_node_switches(
    conn: sqlite3.Connection, real_engine: Any
) -> None:
    """A1: the belt is good, but without the old belt's Intelligence the build misses its
    Intelligence requirement; the answer is ONE combination of the belt and a few switched
    attribute nodes, and its numbers are a fresh PoB evaluation of exactly that change."""
    runner = real_runner(conn, real_engine)
    belt = Variant(
        "replace",
        "Belt",
        "Mageblood in Belt",
        "replace:Belt:mageblood",
        swaps=[Swap("Belt", MAGEBLOOD)],
    )
    assert runner.score(belt, costs.Cost(8.0, "trade", "listing")) is None
    near = runner.near[belt.key]
    assert near.reasons == ["Intelligence requirement no longer met"]
    assert near.option.value_u > pv.MIN_VALUE  # the belt itself helps
    pc.lever_combo(runner)
    [combo] = combos(runner)
    item, nodes = combo.variant.meta["parts"]
    assert item["slot"] == "Belt" and nodes["slot"] == "Passive tree"
    switched = combo.variant.edits.attributes  # type: ignore[union-attr]
    assert 1 <= len(switched) <= 4 and set(switched.values()) == {"int"}
    fresh_stats = real_engine.evaluate(
        xmledit.apply_edits(PLAN_XML, combo.variant.edits), combo.variant.swaps
    ).stats
    assert combo.stats == fresh_stats
    assert pv.breaks(runner.ctx.base_stats, combo.stats) == []
    assert combo.cost.div == 8.0 and combo.value_u >= near.option.value_u - 0.02


def test_the_route_folds_each_part_of_a_combination_onto_its_state(
    conn: sqlite3.Connection,
) -> None:
    """Merging a combination first would give another tree: state alloc 5, then the parts
    "drop 5" and "drop 5". Part by part, the second drop wins (the node is dropped);
    pre-merged, the two drops are one and the state's allocation cancels it (nothing)."""
    from poe2gp.planner_options import Change, merge

    drop = Change(tree={"alloc": [], "dealloc": [5]})
    take = Change(tree={"alloc": [5], "dealloc": []})
    assert pc.fold([take, drop, drop]).tree == {"alloc": [], "dealloc": [5]}
    assert merge(take, merge(drop, drop)).tree is None  # the other order of folding differs

    engine = ComboEngine()
    runner = route_runner(conn, engine)
    first = Option(
        Variant(
            "tree", "Passive tree", "Take 5", "tree:add:5", tree={"alloc": [5], "dealloc": [6]}
        ),
        {},
        pv.Breakdown(0.2, 0, 0, None, 0),
        costs.free(),
    )
    runner.options[first.variant.key] = first
    parts = [
        {"title": "Drop 5", "lever": "tree", "slot": "Passive tree", "cost": {"div": 0.0}}
        | {"change": {"tree": {"dealloc": [5]}, "swaps": [], "custom_mods": []}}
    ] * 2
    both = Option(
        Variant("combo", "Passive tree", "Drop twice", "combo:drops", meta={"parts": parts}),
        {},
        pv.Breakdown(0.1, 0, 0, None, 0),
        costs.free(),
    )
    runner.options[both.variant.key] = both
    pc.build_route(runner)
    trees = [t for _slots, t, _attrs in engine.evaluated if t is not None]
    # on top of the first step the second drop wins (pre-merged only the 6 would be dropped)
    assert {"alloc": [], "dealloc": [5, 6]} in [
        {"alloc": t["alloc"], "dealloc": sorted(t["dealloc"])} for t in trees
    ]


def test_equal_gains_prefer_the_candidate_with_fewer_parts() -> None:
    def tried(key: str, n_parts: int, gain: float) -> pc._Try:
        option = Option(
            Variant("combo", "Belt", key, key), {}, pv.Breakdown(gain, 0, 0, None, 0), paid(1.0)
        )
        cand = pc._Cand(option, [], [{}] * n_parts, frozenset())
        return pc._Try(cand, option, gain, [])

    big, small = tried("a-big", 3, 0.2940), tried("b-small", 2, 0.2938)
    assert pc._choose([big, small]) is small  # within MIN_VALUE, same price: the shorter one
    clear = tried("c-clear", 3, 0.31)
    assert pc._choose([clear, small]) is clear  # a real difference still wins


def test_many_listings_of_one_item_do_not_push_out_the_next_item(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = route_runner(conn, ComboEngine())
    same = [buy(runner, "Boots", "Mystery Boots", 2000 + i, None) for i in range(4)]
    other = buy(runner, "Gloves", "Rare Mitts", 1000, None)
    monkeypatch.setattr(pc, "MAX_NOT_REACHED", 2)
    builder = pc._RouteBuilder(runner)
    builder._note_options([*same, other], "price unknown", 2)
    builder.finish()
    assert [n["title"] for n in builder.not_reached] == [
        "Mystery Boots in Boots",
        "Rare Mitts in Gloves",
    ]


def test_every_kept_number_is_true_wherever_the_budget_ends_in_the_re_measure(
    conn: sqlite3.Connection,
) -> None:
    """A5 / R2, the whole chain: the belt is made again in the re-measure and the boots behind it
    carry numbers from the old route. Whatever evaluation is the last one, each step that is
    kept has the numbers of one evaluation of all steps so far."""
    lengths: set[int] = set()
    for budget in range(12):
        runner = two_near_items(conn, ComboEngine())
        cands = [c for c in (pc._cand_of(o) for o in combos(runner)) if c is not None]
        gloves = next(c for c in cands if "Gloves" in c.slots)
        belt = next(c for c in cands if "Belt" in c.slots)
        stale = buy(runner, "Boots", "Greaves", 1000, 0)  # measured alone, not on the route
        boots = pc._cand_of(stale)
        assert boots is not None
        builder = pc._RouteBuilder(runner)
        builder.steps = [pc._Step(gloves, None), pc._Step(belt, None), pc._Step(boots, stale)]
        runner.env.max_evals = runner.evals + budget
        builder.remeasure()
        lengths.add(len(builder.steps))
        assert builder.partial is (len(builder.steps) < 3)
        runner.env.max_evals = runner.evals + 50
        for i, step in enumerate(builder.steps):
            change = pc.fold([c for s in builder.steps[: i + 1] for c in s.cand.changes])
            again = builder._assess(change, dict(runner.ctx.base_stats), guard=False).option
            assert again is not None and step.option is not None
            assert step.option.stats == again.stats, (budget, i)
    assert lengths == {0, 1, 2, 3}


def test_a_small_gain_does_not_pay_for_a_resistance_that_is_already_short(
    conn: sqlite3.Connection,
) -> None:
    """The finished build needs its caps: 7 % under the cap, the gloves' little EHP does not pay
    for 11 % more; the belt's big gain does pay for 3 %."""
    engine = ComboEngine()
    engine.base_fire = 68.0
    runner = route_runner(conn, engine)
    buy(runner, "Gloves", "Cold Nails", 400, 1, "[FIRE-11]")
    buy(runner, "Belt", "Big Belt", 9000, 1, "[FIRE-3]")
    route = pc.build_route(runner)
    assert route is not None and titles(route) == ["Big Belt in Belt"]
    assert {
        "title": "Cold Nails in Gloves",
        "reason": pc.GAP_LOSS.format(names="Fire resistance"),
    } in (route["not_reached"])


def test_a_step_that_closes_a_resistance_gap_is_worth_taking(conn: sqlite3.Connection) -> None:
    """Hardly any EHP, but the cap is reached: a step. The stored value stays the plain U."""
    engine = ComboEngine()
    engine.base_fire = 68.0
    runner = route_runner(conn, engine)
    ring = buy(runner, "Ring 1", "Warm Ring", 20, 1, "[FIRE+7]")
    assert ring.value_u < pv.MIN_VALUE
    route = pc.build_route(runner)
    assert route is not None and titles(route) == ["Warm Ring in Ring 1"]
    assert route["steps"][0]["stats"]["FireResist"] == 75.0
    assert route["steps"][0]["value_u"] == ring.value_u


def test_a_build_without_open_gaps_is_compared_by_its_value_alone(
    conn: sqlite3.Connection,
) -> None:
    runner = route_runner(conn, ComboEngine())
    gloves = buy(runner, "Gloves", "Mitts", 1000, 1)
    builder = pc._RouteBuilder(runner)
    assert [g for g in builder.open_gaps if g["kind"] == "res"] == []
    assert builder._worth(gloves) == gloves.value_u


def test_an_item_that_costs_a_resistance_fits_once_another_step_brings_enough(
    conn: sqlite3.Connection,
) -> None:
    """The ring lifts fire far over the cap: then the gloves' loss costs nothing."""
    engine = ComboEngine()
    engine.base_fire = 68.0
    runner = route_runner(conn, engine)
    buy(runner, "Gloves", "Cold Nails", 400, 1, "[FIRE-11]")
    buy(runner, "Ring 1", "Hot Ring", 3000, 1, "[FIRE+20]")
    route = pc.build_route(runner)
    assert route is not None
    assert titles(route) == ["Hot Ring in Ring 1", "Cold Nails in Gloves"]
    assert route["steps"][1]["stats"]["FireResist"] >= 75.0
