"""Lever "goal" (planner_goal): ideas from the goal build, measured on the current build.

Everything runs on the real ``Runner`` with a fake engine whose numbers follow the build XML
(gems present, attribute lists), the swapped item text and the tree edit, and a real
``TradeClient`` on a mock transport (no network). The current build is the planner fixture.
"""

from __future__ import annotations

import json
import sqlite3
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from poe2gp import db
from poe2gp import planner_finder as pf
from poe2gp import planner_goal as pg
from poe2gp import planner_market as pm
from poe2gp import planner_value as pv
from poe2gp.planner_options import Option, Variant
from poe2gp.pob_engine import xmlswap
from poe2gp.pob_engine.types import (
    EngineError,
    EngineInputError,
    EngineUnavailable,
    EquippedItem,
    EvalResult,
    Swap,
)
from poe2gp.trade_api import RateLimiter, TradeClient
from poe2gp.trade_stats import StatIndex

FIX = Path(__file__).parent / "fixtures"
LEAGUE = "Conquerors of Wraeclast"
PLAN_XML = (FIX / "pob" / "planner_build.xml").read_text()
ITEMS = xmlswap.item_texts(PLAN_XML)

# --------------------------------------------------------------------------- items

GOLD = "Rarity: RARE\n{name}\n{base}\nItem Level: 80\nImplicits: 0\n{mods}\n"


def rare(name: str, base: str, *mods: str) -> EquippedItem:
    """A rare in PoB item text (one explicit mod per line)."""
    return xmlswap.equipped_item("x", "1", GOLD.format(name=name, base=base, mods="\n".join(mods)))


def unique(name: str, base: str, *mods: str) -> EquippedItem:
    text = f"Rarity: UNIQUE\n{name}\n{base}\nItem Level: 80\nImplicits: 0\n" + "\n".join(mods)
    return xmlswap.equipped_item("x", "1", text)


COLD = "{range:0.5}+(10-30)% to Cold Resistance"
LIFE = "{range:0.5}+(30-50) to maximum Life"
CHAOS = "-20% to Chaos Resistance"
STATS = StatIndex(
    [
        {
            "id": "explicit",
            "entries": [
                {"id": "explicit.cold", "text": "+#% to Cold Resistance"},
                {"id": "explicit.life", "text": "+# to maximum Life"},
                {"id": "explicit.chaos", "text": "#% to Chaos Resistance"},
            ],
        }
    ]
)

# --------------------------------------------------------------------------- the fake engine


class GoalEngine:
    """EHP = 10000 plus: gem gains per occurrence of the gem in the XML, ``attr_gain`` when node
    3025 is a dex node, per swapped text the gain of each marker it contains plus the slot's
    bonus, and 300 per tree node added / minus 100 per node removed. A text with "FIRECAP" drops
    Fire resistance under its cap (a fixable break), "BROKEN" zeroes the EHP (not fixable)."""

    def __init__(self) -> None:
        self.gem_gain: dict[str, float] = {}
        self.attr_gain = 0.0
        self.marker_gain: dict[str, float] = {}
        self.slot_bonus: dict[str, float] = {}
        self.path_extra = 0  # path nodes PoB adds on top of the requested ones
        self.unspent = 5
        self.fixed: set[int] = set()  # node ids tree_info lists as ascendancy
        self.refuse: set[str] = set()  # XML text PoB rejects
        self.unavailable = False
        self.tree_error = False
        self.tree_break = False  # every tree edit drops Fire resistance under its cap
        self.break_text = ""  # XML text that does the same (set after the base measurement)
        self.refuse_swap: set[str] = set()  # swap text PoB rejects
        self.listing_text: dict[str, str] = {}
        self.evaluated: list[tuple[str, ...]] = []

    def available(self) -> bool:
        return True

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
        for text in self.refuse:
            if text in pob_xml:
                raise EngineInputError(f"refused {text}")
        for swap in swaps:
            if any(text in swap.item_text for text in self.refuse_swap):
                raise EngineInputError("refused item")
        self.evaluated.append(tuple(s.slot for s in swaps))
        ehp = 10_000.0 + sum(g * pob_xml.count(f'nameSpec="{n}"') for n, g in self.gem_gain.items())
        if "3025" in _dex_nodes(pob_xml):
            ehp += self.attr_gain
        fire = 75.0
        for swap in swaps:
            ehp += self.slot_bonus.get(swap.slot, 0.0)
            ehp += sum(g for m, g in self.marker_gain.items() if m in swap.item_text)
            fire = 60.0 if "FIRECAP" in swap.item_text else fire
            ehp = 0.0 if "BROKEN" in swap.item_text else ehp
        fire = 60.0 if self.break_text and self.break_text in pob_xml else fire
        info: dict[str, Any] = {}
        if tree:
            fire = 60.0 if self.tree_break else fire
            added = list(tree.get("alloc", [])) + [900_000 + i for i in range(self.path_extra)]
            removed = list(tree.get("dealloc", []))
            ehp += 300 * len(added) - 100 * len(removed)
            info["tree_delta"] = {"added": added, "removed": removed, "points_delta": 0}
        stats: dict[str, float | None] = {
            "TotalEHP": ehp,
            "PhysicalMaximumHitTaken": 6000.0,
            "FireResist": fire,
            "FireResistMax": 75.0,
        }
        return EvalResult(stats, {}, {}, {}, info)

    def tree_info(self, xml: str, max_points: int = 6) -> dict[str, Any]:
        if self.tree_error:
            raise EngineError("tree_info failed")
        allocated = [{"id": n, "name": "Ascendant", "ascendancy": True} for n in self.fixed]
        return {"points_budget": 10, "points_used": 10 - self.unspent, "allocated": allocated}

    def item_texts_from_trade(self, listings: Sequence[dict[str, Any]]) -> list[str]:
        return [self.listing_text[str(x["id"])] for x in listings]


def _dex_nodes(xml: str) -> str:
    root = ET.fromstring(xml)
    node = root.find(".//AttributeOverride")
    return "" if node is None else str(node.get("dexNodes", ""))


# --------------------------------------------------------------------------- the goal build


def edit_xml(xml: str, change: Callable[[ET.Element], None]) -> str:
    root = ET.fromstring(xml)
    change(root)
    return ET.tostring(root, encoding="unicode")


def skill(root: ET.Element, index: int) -> ET.Element:
    return list(root.iter("Skill"))[index]


def gem_tag(root: ET.Element, name: str) -> ET.Element:
    return next(g for g in root.iter("Gem") if g.get("nameSpec") == name)


def swap_gem(old: str, new: str, index: int = 10) -> Callable[[ET.Element], None]:
    """In group ``index`` (default: Orb of Storms) replace ``old`` by a copy of the gem ``new``."""

    def change(root: ET.Element) -> None:
        group = skill(root, index)
        copy = ET.fromstring(ET.tostring(gem_tag(root, new)))
        copy.set("level", "14")
        for i, gem in enumerate(list(group)):
            if gem.get("nameSpec") == old:
                group.remove(gem)
                group.insert(i, copy)

    return change


def add_gem(new: str, index: int = 10) -> Callable[[ET.Element], None]:
    def change(root: ET.Element) -> None:
        skill(root, index).append(ET.fromstring(ET.tostring(gem_tag(root, new))))

    return change


def add_new_active(name: str, index: int = 12) -> Callable[[ET.Element], None]:
    """An ACTIVE gem the current build does not have, in group ``index`` (a renamed Frost Bomb)."""

    def change(root: ET.Element) -> None:
        gem = ET.fromstring(ET.tostring(gem_tag(root, "Frost Bomb")))
        gem.set("nameSpec", name)
        skill(root, index).append(gem)

    return change


def duplicate_group(index: int) -> Callable[[ET.Element], None]:
    """A second goal group identical to group ``index`` (it matches the same current group)."""

    def change(root: ET.Element) -> None:
        group = skill(root, index)
        sets = root.find("Skills/SkillSet")
        assert sets is not None
        sets.append(ET.fromstring(ET.tostring(group)))

    return change


def disable(index: int, gem: str | None = None) -> Callable[[ET.Element], None]:
    """Switch off group ``index`` (or only its gem ``gem``)."""

    def change(root: ET.Element) -> None:
        group = skill(root, index)
        if gem is None:
            group.set("enabled", "false")
        else:
            gem_tag_ = next(g for g in group if g.get("nameSpec") == gem)
            gem_tag_.set("enabled", "false")

    return change


# --------------------------------------------------------------------------- the runner


@pytest.fixture()
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "goal.db")
    db.migrate(c)
    c.execute(
        "INSERT INTO leagues (slug, name, status, trade_id) VALUES ('cow', ?, 'current', ?)",
        (LEAGUE, LEAGUE),
    )
    league_id = int(c.execute("SELECT id FROM leagues").fetchone()["id"])
    for item_id, name, value in (("divine", "Divine Orb", 1.0), ("chaos", "Chaos Orb", 0.05)):
        c.execute(
            "INSERT INTO price_cache (league_id, item_id, name, value_div, fetched_at) "
            "VALUES (?, ?, ?, ?, '2026-12-25T00:00:00Z')",
            (league_id, item_id, name, value),
        )
    yield c
    c.close()


def make_runner(
    conn: sqlite3.Connection,
    engine: GoalEngine,
    *,
    goal_xml: str | None,
    goal_items: dict[str, EquippedItem] | None = None,
    trade: TradeClient | None = None,
    max_evals: int = 1900,
    xml: str = PLAN_XML,
) -> pf.Runner:
    stats = engine.evaluate(xml).stats
    ctx = pf.Context(
        conn=conn,
        plan=SimpleNamespace(id=1, league_id=1, budget_div=None),  # type: ignore[arg-type]
        snapshot=None,  # type: ignore[arg-type]
        xml=xml,
        base_stats=stats,
        base_sources={},
        base=pv.measure(stats, None),
        items=dict(ITEMS),
        targets=[],
        targets_norm=[],
        steps=[],
        book={},
        level=90,
        gaps=[],
        goal_xml=goal_xml,
        goal_items=goal_items or {},
    )
    engine.evaluated.clear()  # the base measurement is not the lever's
    env = pf.FinderEnv(
        engine=engine,
        league_name=LEAGUE,
        trade=trade,
        stat_id=STATS.stat_id_for,
        clock=lambda: 0.0,
        max_evals=max_evals,
    )
    return pf.Runner(conn, 1, ctx, env)


def spy_scores(runner: pf.Runner) -> list[Variant]:
    """Every variant the lever hands to ``Runner.score``."""
    seen: list[Variant] = []
    real = runner.score

    def score(variant: Variant, cost: Any) -> Option | None:
        seen.append(variant)
        return real(variant, cost)

    runner.score = score  # type: ignore[method-assign]
    return seen


# --------------------------------------------------------------------------- the trade fake

HEADERS = {
    "x-rate-limit-ip": "5:10:60,15:60:300",
    "x-rate-limit-ip-state": "1:10:0,1:60:0",
}


def listing(lid: str, amount: float = 2.0) -> dict[str, Any]:
    return {
        "id": lid,
        "listing": {
            "method": "psapi",
            "price": {"type": "~price", "amount": amount, "currency": "divine"},
        },
        "item": {"name": f"Item {lid}", "typeLine": "Base", "rarity": "Rare"},
    }


def make_trade(
    answer: Callable[[dict[str, Any]], tuple[int, list[str]]],
    sent: list[dict[str, Any]] | None = None,
    status: int = 200,
) -> TradeClient:
    """A real client on a mock transport: ``answer(body)`` gives (total, listing ids); every
    search body as the client SENT it (status included) lands in ``sent``. A ``status`` other
    than 200 makes every search fail with that HTTP status."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/trade2/search/"):
            body = json.loads(request.content)
            if sent is not None:
                sent.append(body)
            if status != 200:
                return httpx.Response(status, json={}, headers=HEADERS)
            total, ids = answer(body)
            return httpx.Response(
                200, json={"id": "S1", "result": ids, "total": total}, headers=HEADERS
            )
        ids = request.url.path.rsplit("/", 1)[-1].split(",")
        return httpx.Response(200, json={"result": [listing(i) for i in ids]}, headers=HEADERS)

    return TradeClient(
        httpx.Client(transport=httpx.MockTransport(handler)),
        limiter=RateLimiter(sleep=lambda _s: None),
        sleep=lambda _s: None,
    )


def goal_of(*changes: Callable[[ET.Element], None]) -> str:
    def change(root: ET.Element) -> None:
        for one in changes:
            one(root)

    return edit_xml(PLAN_XML, change)


def run_lever(
    conn: sqlite3.Connection, engine: GoalEngine, goal_xml: str | None, **kw: Any
) -> pf.Runner:
    runner = make_runner(conn, engine, goal_xml=goal_xml, **kw)
    pg.lever_goal(runner)
    return runner


# --------------------------------------------------------------------------- no goal / basics


def test_without_a_goal_nothing_happens(conn: sqlite3.Connection) -> None:
    engine = GoalEngine()
    runner = run_lever(conn, engine, None)
    assert runner.lever == "goal"
    assert engine.evaluated == []
    assert (runner.options, runner.near, runner.decide, runner.goal_missing) == ({}, {}, [], [])


def test_the_search_cap_matches_what_the_finder_grants() -> None:
    assert pg.SEARCH_CAP == pf.GOAL_SEARCHES


def test_third_party_text_is_cleaned() -> None:
    assert (
        pg._clean("Evil <script>alert(1)</script>\x00name") == "Evil  script alert(1) /script  name"
    )
    assert len(pg._clean("x" * 500)) == pg.MAX_TEXT


# --------------------------------------------------------------------------- attributes


def move_attr(root: ET.Element) -> None:
    over = root.find(".//AttributeOverride")
    assert over is not None
    over.set("strNodes", ",".join(n for n in over.get("strNodes", "").split(",") if n != "3025"))
    over.set("dexNodes", over.get("dexNodes", "") + ",3025")


def test_attribute_nodes_become_one_variant(conn: sqlite3.Connection) -> None:
    engine = GoalEngine()
    engine.attr_gain = 600
    runner = run_lever(conn, engine, goal_of(move_attr))
    option = runner.options["goal:attributes"]
    assert option.variant.edits is not None
    assert dict(option.variant.edits.attributes) == {3025: "dex"}
    assert option.title == "Set 1 attribute node like the goal"
    assert option.slot == "Passive tree"
    assert (option.cost.kind, option.cost.note) == ("respec", "respec, 1 point")
    assert list(runner.options) == ["goal:attributes"] and runner.decide == []


def test_an_attribute_change_that_does_not_help_is_not_offered(conn: sqlite3.Connection) -> None:
    runner = run_lever(conn, GoalEngine(), goal_of(move_attr))
    assert runner.options == {}


# --------------------------------------------------------------------------- gems


def gem_engine() -> GoalEngine:
    engine = GoalEngine()
    engine.gem_gain = {"Magnified Area II": 900.0, "Overabundance I": 200.0, "Unleash": 100.0}
    return engine


def test_a_replacement_is_a_decision_with_what_is_lost(conn: sqlite3.Connection) -> None:
    goal = goal_of(swap_gem("Overabundance I", "Magnified Area II"))
    runner = run_lever(conn, gem_engine(), goal)
    assert not any(k.startswith("goal:gem") for k in runner.options)  # never ranked
    assert [o.title for o in runner.decide] == [
        "Use Magnified Area II instead of Unleash in Orb of Storms",
        "Use Magnified Area II instead of Overabundance I in Orb of Storms",
    ]
    first = runner.decide[0]
    assert first.variant.loses == ["Unleash"]  # appended after scoring (score() resets it)
    assert first.variant.meta["decide"] == (
        "Unleash is lost; PoB does not score what it does besides damage and defence"
    )
    assert first.cost.kind == "unknown" and "a level 14 gem; price not known" in first.cost.note
    assert first.variant.slot == "Skill gems" and first.variant.edits is not None
    edit = first.variant.edits.gems[0]
    assert (edit.anchor, edit.replace, edit.group) == ("Orb of Storms", "Unleash", 10)


def test_only_the_best_two_replacements_of_a_gem_are_offered(conn: sqlite3.Connection) -> None:
    goal = goal_of(swap_gem("Heightened Curse", "Magnified Area II", 12))
    engine = gem_engine()
    engine.gem_gain.update({"Slow Potency": 50.0, "Ritualistic Curse": 25.0})
    runner = run_lever(conn, engine, goal)
    spied = [o.variant.meta["replaces"] for o in runner.decide]
    assert len(runner.decide) == pg.DECIDE_PER_GEM == 2
    # Heightened Curse (not in the goal group) is tried first; the dearest gem to lose is left out
    assert spied == ["Heightened Curse", "Ritualistic Curse"]


def test_an_added_support_is_a_normal_option(conn: sqlite3.Connection) -> None:
    runner = run_lever(conn, gem_engine(), goal_of(add_gem("Magnified Area II")))
    added = runner.options["goal:gem:10:+:Magnified Area II"]
    assert added.title == "Add Magnified Area II to Orb of Storms"
    assert added.variant.edits is not None and added.variant.edits.gems[0].replace is None
    assert added.variant.loses == [] and "decide" not in added.variant.meta
    assert all(o.variant.meta.get("replaces") for o in runner.decide)  # replacements: decide


def test_the_anchor_is_never_replaced_and_known_gems_are_never_proposed(
    conn: sqlite3.Connection,
) -> None:
    goal = goal_of(add_new_active("Spark Test"))  # an extra ACTIVE gem in the curse group
    engine = gem_engine()
    engine.gem_gain["Spark Test"] = 900.0
    runner = make_runner(conn, engine, goal_xml=goal)
    seen = spy_scores(runner)
    pg.lever_goal(runner)
    edits = [v.edits.gems[0] for v in seen if v.edits is not None and v.edits.gems]
    assert {e.replace for e in edits} == {None, "Elemental Weakness", "Temporal Chains"}
    assert all(e.anchor == "Blasphemy" and e.replace != e.anchor for e in edits)
    assert {v.meta["goal_gem"] for v in seen if "goal_gem" in v.meta} == {"Spark Test"}


def test_a_gem_the_group_has_is_not_proposed_again(conn: sqlite3.Connection) -> None:
    # the goal group holds Unleash twice (a level change only): nothing to offer
    goal = goal_of(add_gem("Unleash"))
    runner = make_runner(conn, gem_engine(), goal_xml=goal)
    seen = spy_scores(runner)
    pg.lever_goal(runner)
    assert not [v for v in seen if v.lever == "goal" and v.slot == "Skill gems"]


def new_skill(name: str, **attrs: str) -> Callable[[ET.Element], None]:
    def change(root: ET.Element) -> None:
        sets = root.find("Skills/SkillSet")
        assert sets is not None
        group = ET.SubElement(sets, "Skill", {"enabled": "true", **attrs})
        gem = ET.fromstring(ET.tostring(gem_tag(root, "Frost Bomb")))
        gem.set("nameSpec", name)
        group.append(gem)

    return change


def test_a_goal_skill_without_a_group_is_reported(conn: sqlite3.Connection) -> None:
    goal = goal_of(
        new_skill("Brand New Skill"),
        new_skill("Item Skill", source="Item:99:Foo"),  # comes with an item: silent
        new_skill("Tree Skill", source="Tree:5"),
        new_skill("Gone Skill", removed="true"),  # PoB keeps it, it does nothing
    )
    runner = run_lever(conn, gem_engine(), goal)
    assert runner.goal_missing == [
        {
            "kind": "gem",
            "title": "Skill: Brand New Skill",
            "reason": "not in your build; needs its own gem socket and Spirit check",
        }
    ]


def test_a_refused_gem_variant_does_not_end_the_lever(conn: sqlite3.Connection) -> None:
    goal = goal_of(add_gem("Magnified Area II"), swap_gem("Heightened Curse", "Spell Echo", 12))
    engine = gem_engine()
    engine.gem_gain["Spell Echo"] = 900.0
    runner = make_runner(conn, engine, goal_xml=goal)
    engine.refuse = {'level="14"'}  # PoB rejects the swapped-in copy (level 14) every time
    pg.lever_goal(runner)
    assert "goal:gem:10:+:Magnified Area II" in runner.options
    assert not [o for o in runner.decide if o.variant.meta["goal_gem"] == "Spell Echo"]


# --------------------------------------------------------------------------- tree


def set_nodes(add: Sequence[int], drop: Sequence[int]) -> Callable[[ET.Element], None]:
    def change(root: ET.Element) -> None:
        tree = root.find("Tree")
        assert tree is not None
        specs = tree.findall("Spec")
        spec = specs[int(tree.get("activeSpec", "1")) - 1]
        nodes = [n for n in spec.get("nodes", "").split(",") if n and int(n) not in drop]
        spec.set("nodes", ",".join([*nodes, *(str(a) for a in add)]))

    return change


def tree_engine(unspent: int) -> GoalEngine:
    engine = GoalEngine()
    engine.unspent = unspent
    engine.path_extra = 1  # PoB walks one more node to reach the goal's node
    return engine


def test_tree_parts_within_the_unspent_points_are_kept(conn: sqlite3.Connection) -> None:
    goal = goal_of(set_nodes([99001], [440]))
    runner = run_lever(conn, tree_engine(unspent=2), goal)
    free, swap = runner.options["goal:tree:99001:"], runner.options["goal:tree:99001:440"]
    assert free.cost.kind == "free" and "2 of your 2 unspent" in free.cost.note
    assert swap.cost.kind == "respec" and swap.cost.note == "respec, 3 points"
    assert free.title == "Take node 99001 from the goal's tree"
    assert swap.variant.tree == {"alloc": [99001], "dealloc": [440]}
    assert swap.variant.meta["alloc"] == ["node 99001"]


def test_tree_parts_over_the_unspent_points_are_dropped(conn: sqlite3.Connection) -> None:
    goal = goal_of(set_nodes([99001], [440]))
    runner = run_lever(conn, tree_engine(unspent=1), goal)
    # 2 nodes added with nothing removed needs 2 points: dropped; with 440 removed it fits
    assert list(runner.options) == ["goal:tree:99001:440"]


def test_ascendancy_nodes_are_not_compared(conn: sqlite3.Connection) -> None:
    engine = tree_engine(unspent=3)
    engine.fixed = {440}
    runner = run_lever(conn, engine, goal_of(set_nodes([99001], [440])))
    assert list(runner.options) == ["goal:tree:99001:"]  # 440 is not a node to drop


def test_trees_that_differ_too_much_are_reported(conn: sqlite3.Connection) -> None:
    many = range(99_000, 99_000 + pg.MAX_TREE_NODES + 1)
    runner = make_runner(conn, tree_engine(3), goal_xml=goal_of(set_nodes(list(many), [])))
    seen = spy_scores(runner)
    pg.lever_goal(runner)
    assert seen == []
    assert runner.goal_missing == [
        {
            "kind": "tree",
            "title": "Passive tree",
            "reason": "the trees differ too much to compare node by node",
        }
    ]


def test_tree_evaluations_are_capped_and_the_best_five_kept(conn: sqlite3.Connection) -> None:
    goal = goal_of(set_nodes(range(99_001, 99_041), []))  # 40 goal-only nodes
    runner = make_runner(conn, tree_engine(unspent=10), goal_xml=goal)
    seen = spy_scores(runner)
    pg.lever_goal(runner)
    assert len([v for v in seen if v.tree is not None]) == pg.MAX_TREE_EVALS
    assert len(runner.options) == pg.TREE_KEEP


# --------------------------------------------------------------------------- trade filters


def test_mod_filters_read_only_the_items_own_lines() -> None:
    item = xmlswap.equipped_item(
        "x",
        "1",
        "Rarity: RARE\nGoal Grip\nSirenscale Gloves\nItem Level: 80\nImplicits: 1\n"
        "{range:0.5}+(10-30)% to Cold Resistance\n"  # implicit: left out
        "{rune}+(5-9) to maximum Life\n"
        "{enchant}+7 to maximum Life\n"
        "{range:0.5}+(30-50) to maximum Life\n"
        "{range:0.5}Adds (1-3) to (5-9) Fire Damage\n"  # no id in the map
        "{crafted}-20% to Chaos Resistance\n",
    )
    assert pg.mod_filters(item, STATS.stat_id_for) == [
        ("explicit.life", 40.0),
        ("explicit.chaos", -20.0),
    ]


def test_mod_filters_tries_the_groups_in_order() -> None:
    asked: list[tuple[str, str]] = []

    def stat_id(line: str, group: str) -> str | None:
        asked.append((line, group))
        return "crafted.life" if group == "crafted" else None

    item = rare("Goal Grip", "Sirenscale Gloves", "{crafted}+(30-50) to maximum Life")
    assert pg.mod_filters(item, stat_id) == [("crafted.life", 40.0)]
    assert [g for _, g in asked] == ["explicit", "fractured", "crafted"]
    assert asked[0][0] == "+40 to maximum Life"  # the rolled value in, the tags out


def test_similar_query_scales_positive_and_negative_values() -> None:
    item = rare("Goal Grip", "Sirenscale Gloves", COLD, LIFE, CHAOS)
    assert pg.similar_query(item, STATS.stat_id_for) == {
        "query": {
            "type": "Sirenscale Gloves",
            "stats": [
                {
                    "type": "count",
                    "filters": [
                        {"id": "explicit.cold", "value": {"min": 14}},  # floor(0.7 * 20)
                        {"id": "explicit.life", "value": {"min": 28}},  # floor(0.7 * 40)
                        {"id": "explicit.chaos", "value": {"max": -14}},  # ceil(0.7 * -20)
                    ],
                    "value": {"min": 2},  # ceil(0.6 * 3)
                }
            ],
        },
        "sort": {"price": "asc"},
    }


def test_similar_query_needs_two_mapped_mods() -> None:
    assert pg.similar_query(rare("G", "Base", COLD), STATS.stat_id_for) is None
    assert pg.similar_query(rare("G", "Base", COLD, "Unknown line"), STATS.stat_id_for) is None


# --------------------------------------------------------------------------- items


def goal_gloves(*extra: str, name: str = "Goal Grip") -> dict[str, EquippedItem]:
    return {"Gloves": rare(name, "Sirenscale Gloves", COLD, LIFE, *extra)}


def item_engine(listing_marker: str = "GOODLIST") -> GoalEngine:
    engine = GoalEngine()
    engine.marker_gain = {"GOODGOAL": 700.0, "GOODLIST": 500.0, "WORSE": -700.0}
    engine.listing_text = {
        "L1": GOLD.format(name="Listed", base="Sirenscale Gloves", mods=listing_marker)
    }
    return engine


def near_filler(
    runner: pf.Runner, slot: str, count: int = 5, first: float = 0.02
) -> dict[str, pf.Near]:
    for i in range(count):
        key = f"filler:{slot}:{i}"
        variant = Variant("rolls", slot, f"t{i}", key)
        option = Option(
            variant, {}, pv.Breakdown(first + i * 0.01, 0, 0, None, 0), pf.costs.unknown("-")
        )
        runner.near[key] = pf.Near(option, ["Fire Resistance cap no longer met"])
    return dict(runner.near)


def test_the_goal_probe_never_reaches_options_or_near(conn: sqlite3.Connection) -> None:
    engine = item_engine()
    sent: list[dict[str, Any]] = []
    trade = make_trade(lambda body: (1, ["L1"]), sent)
    # the goal's exact gloves cap-break Fire (a fixable near miss with U ~ 0.02)
    goal_items = goal_gloves("FIRECAP GOODGOAL")
    runner = make_runner(conn, engine, goal_xml=PLAN_XML, goal_items=goal_items, trade=trade)
    fillers = near_filler(runner, "Gloves")  # a full slot: a leaked probe would push one out
    pg.lever_goal(runner)
    assert set(runner.near) == set(fillers)  # untouched, nothing evicted
    assert not any(":probe:" in k for k in [*runner.near, *runner.options])
    assert [k for k in runner.options] == ["goal:Gloves:L1"]  # only the real listing


def test_a_helping_rare_is_searched_by_its_mods_and_the_listing_is_offered(
    conn: sqlite3.Connection,
) -> None:
    sent: list[dict[str, Any]] = []
    engine = item_engine()
    # the second listing breaks the Fire cap: a near miss THIS search produced
    engine.listing_text["L2"] = GOLD.format(
        name="Listed", base="Sirenscale Gloves", mods="FIRECAP GOODLIST"
    )
    trade = make_trade(lambda body: (2, ["L1", "L2"]), sent)
    runner = make_runner(
        conn, engine, goal_xml=PLAN_XML, goal_items=goal_gloves("GOODGOAL"), trade=trade
    )
    fillers = near_filler(runner, "Gloves", 1)
    pg.lever_goal(runner)
    assert len(sent) == 1
    body = sent[0]
    assert body["query"]["status"] == {"option": "securable"}  # instant buyout, set by the client
    assert body["query"]["type"] == "Sirenscale Gloves"
    group = body["query"]["stats"][0]
    assert group["type"] == "count" and group["value"] == {"min": 2}
    assert [f["id"] for f in group["filters"]] == ["explicit.cold", "explicit.life"]
    option = runner.options["goal:Gloves:L1"]
    assert option.variant.lever == "goal" and option.variant.meta["goal_item"] == "Goal Grip"
    assert option.cost.kind == "trade" and option.cost.div == 2.0
    assert option.cost.trade_url and option.cost.trade_url.startswith("https://")
    assert "like the goal's Goal Grip" in option.variant.detail
    fresh = runner.near["goal:Gloves:L2"]
    assert fresh.option.cost.trade_url == option.cost.trade_url  # this search's near miss
    other = next(iter(fillers.values()))
    assert other.option.cost.trade_url is None  # another lever's near miss keeps its own
    assert runner.goal_missing == []


def goal_unique(*mods: str) -> dict[str, EquippedItem]:
    return {"Helmet": unique("Goal Crown GOODGOAL", "Plumed Cap", *mods)}


def test_a_unique_is_searched_by_name_and_lines_then_by_name_alone(
    conn: sqlite3.Connection,
) -> None:
    sent: list[dict[str, Any]] = []
    trade = make_trade(lambda body: (0, []) if "stats" in body["query"] else (1, ["L1"]), sent)
    engine = item_engine()
    engine.listing_text["L1"] = GOLD.format(name="Listed", base="Plumed Cap", mods="GOODLIST")
    runner = make_runner(
        conn, engine, goal_xml=PLAN_XML, goal_items=goal_unique(COLD, LIFE), trade=trade
    )
    pg.lever_goal(runner)
    assert [b["query"].get("stats") for b in sent] == [
        [{"type": "and", "filters": [{"id": "explicit.cold"}, {"id": "explicit.life"}]}],
        None,
    ]
    assert all(b["query"]["name"] == "Goal Crown GOODGOAL" for b in sent)
    assert all(b["query"]["status"] == {"option": "securable"} for b in sent)
    option = runner.options["goal:Helmet:L1"]
    assert option.variant.detail.endswith("(your goal build does not use Alpha's Howl)")
    assert trade.searches == 2


def test_the_goal_lever_never_spends_more_than_eight_searches(conn: sqlite3.Connection) -> None:
    slots = [s for s in ITEMS if s.startswith(("Weapon", "Helmet", "Body", "Gloves", "Boots"))]
    slots += ["Amulet", "Ring 1", "Ring 2", "Belt", "Jewel 7960", "Jewel 50864"]
    slots = [s for s in slots if "Swap" not in s]
    goal_items = {s: rare(f"Goal {s} GOODGOAL", ITEMS[s].base or "Base", COLD, LIFE) for s in slots}
    assert len(goal_items) >= 10
    trade = make_trade(lambda body: (1, ["L1"]))
    engine = item_engine()
    engine.listing_text["L1"] = GOLD.format(name="Listed", base="Base", mods="GOODLIST")
    runner = make_runner(conn, engine, goal_xml=PLAN_XML, goal_items=goal_items, trade=trade)
    pg.lever_goal(runner)
    assert trade.searches == pg.SEARCH_CAP == 8
    left = [m for m in runner.goal_missing if m["reason"].startswith("not searched")]
    assert len(left) == len(goal_items) - 8


def test_a_worse_goal_item_is_reported_not_searched(conn: sqlite3.Connection) -> None:
    trade = make_trade(lambda body: (1, ["L1"]))
    items = goal_gloves("WORSE", name="Goal Grip")
    runner = run_lever(conn, item_engine(), PLAN_XML, goal_items=items, trade=trade)
    assert runner.goal_missing == [
        {"kind": "item", "title": "Goal Grip (Gloves)", "reason": "worse on your current build"}
    ]
    assert trade.searches == 0 and runner.options == {} and runner.near == {}


def test_an_item_that_breaks_the_build_says_why(conn: sqlite3.Connection) -> None:
    items = goal_gloves("BROKEN")
    runner = run_lever(conn, item_engine(), PLAN_XML, goal_items=items)
    assert [m["reason"] for m in runner.goal_missing] == ["EHP could not be calculated"]
    assert runner.near == {}


def test_without_trade_the_items_are_reported(conn: sqlite3.Connection) -> None:
    runner = run_lever(conn, item_engine(), PLAN_XML, goal_items=goal_gloves("GOODGOAL"))
    assert runner.goal_missing == [
        {"kind": "item", "title": "Goal Grip (Gloves)", "reason": "trade not available"}
    ]
    assert "market skipped: trade not available" in runner.notes and runner.options == {}


def test_magic_and_mod_poor_items_cannot_be_searched(conn: sqlite3.Connection) -> None:
    magic = xmlswap.equipped_item(
        "x",
        "1",
        "Rarity: MAGIC\nGood GOODGOAL Gloves of Life\nItem Level: 80\nImplicits: 0\n" + LIFE,
    )
    trade = make_trade(lambda body: (1, ["L1"]))
    runner = run_lever(conn, item_engine(), PLAN_XML, goal_items={"Gloves": magic}, trade=trade)
    assert [m["reason"] for m in runner.goal_missing] == ["cannot be searched on trade"]
    poor = {"Boots": rare("Poor GOODGOAL", "Sekhema Sandals", LIFE)}
    runner = run_lever(conn, item_engine(), PLAN_XML, goal_items=poor, trade=trade)
    assert [m["reason"] for m in runner.goal_missing] == ["cannot be searched on trade"]
    assert trade.searches == 0


def test_no_listing_and_no_helpful_listing_are_told_apart(conn: sqlite3.Connection) -> None:
    items = goal_gloves("GOODGOAL")
    none = run_lever(
        conn, item_engine(), PLAN_XML, goal_items=items, trade=make_trade(lambda b: (0, []))
    )
    assert [m["reason"] for m in none.goal_missing] == ["no listing found"]
    engine = item_engine("WORSE")  # the one listing is worse than the build's gloves
    worse = run_lever(
        conn, engine, PLAN_XML, goal_items=items, trade=make_trade(lambda b: (1, ["L1"]))
    )
    assert [m["reason"] for m in worse.goal_missing] == ["no listing helps your current build"]
    assert worse.options == {}


def test_worn_uniques_identical_items_and_missing_sockets(conn: sqlite3.Connection) -> None:
    ring = unique("Ventor's Gamble", "Gold Ring", COLD)  # worn already (another roll)
    same = {
        "Gloves": ITEMS["Gloves"],
        "Ring 1": ring,
        "Jewel 11111": rare("J", "Diamond", COLD, LIFE),
    }
    runner = make_runner(conn, item_engine(), goal_xml=PLAN_XML, goal_items=same)
    seen = spy_scores(runner)
    pg.lever_goal(runner)
    assert seen == []  # nothing probed
    assert runner.goal_missing == [
        {
            "kind": "item",
            "title": "J (Jewel 11111)",
            "reason": "your tree has no jewel socket there",
        }
    ]


def test_a_trade_failure_stops_only_the_trade_part(conn: sqlite3.Connection) -> None:
    trade = make_trade(lambda body: (1, ["L1"]))
    trade.max_searches = 0  # the budget is gone before the first search
    items = {
        **goal_gloves("GOODGOAL"),
        "Boots": rare("Goal Boots GOODGOAL", "Sekhema Sandals", COLD, LIFE),
    }
    runner = run_lever(conn, item_engine(), PLAN_XML, goal_items=items, trade=trade)
    assert pm.NOTE_TRADE_BUDGET in runner.notes
    assert {m["reason"] for m in runner.goal_missing} == {
        "not searched: the trade search stopped early"
    }
    assert len(runner.goal_missing) == 2


# --------------------------------------------------------------------------- charms


def goal_charm(name: str = "Goal Charm", rarity: str = "UNIQUE") -> dict[str, EquippedItem]:
    text = (
        f"Rarity: {rarity}\n{name} GOODGOAL\nAntidote Charm\nItem Level: 80\nImplicits: 0\n"
        "Used when you become Poisoned\n"
    )
    return {"Charm 1": xmlswap.equipped_item("Charm 1", "1", text)}


def test_a_goal_charm_is_a_decision_in_its_best_slot(conn: sqlite3.Connection) -> None:
    engine = item_engine()
    engine.slot_bonus = {"Charm 2": 200.0}
    runner = run_lever(conn, engine, PLAN_XML, goal_items=goal_charm())
    assert runner.options == {}
    assert len(runner.decide) == 1
    option = runner.decide[0]
    assert option.slot == "Charm 2"  # the better of the two current charm slots
    assert option.variant.meta["decide"] == (
        "only works while the charm is active; PoB counts it as always active"
    )
    assert option.variant.loses == [ITEMS["Charm 2"].name]
    assert option.cost.kind == "unknown"  # no trade: no price


def test_a_unique_charm_is_priced_by_a_search_when_one_is_left(conn: sqlite3.Connection) -> None:
    sent: list[dict[str, Any]] = []
    trade = make_trade(lambda body: (1, ["L1"]), sent)
    runner = run_lever(conn, item_engine(), PLAN_XML, goal_items=goal_charm(), trade=trade)
    option = runner.decide[0]
    assert (option.cost.kind, option.cost.div) == ("trade", 2.0)
    assert sent[0]["query"]["name"] == "Goal Charm GOODGOAL" and trade.searches == 1


def test_a_charm_is_not_priced_when_the_searches_are_used_up(conn: sqlite3.Connection) -> None:
    trade = make_trade(lambda body: (1, ["L1"]))
    allowance = pg._Allowance(make_runner(conn, item_engine(), goal_xml=PLAN_XML, trade=trade))
    runner = make_runner(
        conn, item_engine(), goal_xml=PLAN_XML, goal_items=goal_charm(), trade=trade
    )
    for _ in range(pg.SEARCH_CAP):
        trade.search(LEAGUE, {"query": {}})
    pg._charms(runner, allowance)
    assert runner.decide[0].cost.kind == "unknown" and trade.searches == pg.SEARCH_CAP


def test_a_charm_that_is_worn_or_does_not_help_is_left_out(conn: sqlite3.Connection) -> None:
    worn = {"Charm 1": ITEMS["Charm 2"]}
    assert run_lever(conn, item_engine(), PLAN_XML, goal_items=worn).decide == []
    worse = {"Charm 1": goal_charm("Bad WORSE")["Charm 1"]}
    assert run_lever(conn, item_engine(), PLAN_XML, goal_items=worse).decide == []


# --------------------------------------------------------------------------- pass-through


def test_budget_reached_passes_through(conn: sqlite3.Connection) -> None:
    engine = gem_engine()
    runner = make_runner(
        conn, engine, goal_xml=goal_of(move_attr, add_gem("Magnified Area II")), max_evals=2
    )
    with pytest.raises(pf.BudgetReached):
        pg.lever_goal(runner)


def test_engine_unavailable_passes_through(conn: sqlite3.Connection) -> None:
    engine = gem_engine()
    runner = make_runner(conn, engine, goal_xml=goal_of(move_attr))
    engine.unavailable = True
    with pytest.raises(EngineUnavailable):
        pg.lever_goal(runner)


def test_a_part_that_fails_does_not_stop_the_next(conn: sqlite3.Connection) -> None:
    engine = item_engine()
    engine.tree_error = True  # the tree part cannot start; the items part still runs
    runner = make_runner(conn, engine, goal_xml=PLAN_XML, goal_items=goal_gloves("WORSE"))
    pg.lever_goal(runner)
    assert [m["reason"] for m in runner.goal_missing] == ["worse on your current build"]


def test_a_worn_unique_the_goal_wears_elsewhere_gets_no_note(conn: sqlite3.Connection) -> None:
    runner = make_runner(
        conn,
        item_engine(),
        goal_xml=PLAN_XML,
        goal_items={"Ring 1": unique("Ventor's Gamble", "Gold Ring", COLD)},
    )
    variant = pf.Variant("goal", "Ring 2", "t", "k", detail="d")
    pg._tag(runner, variant, "Goal Band", unique("Ventor's Gamble", "Gold Ring", LIFE))
    assert variant.detail == "d"
    pg._tag(runner, variant, "Goal Band", unique("Alpha's Howl", "Pelt", LIFE))
    assert variant.detail == "d (your goal build does not use Alpha's Howl)"


def test_a_goal_item_for_an_empty_slot_is_reported(conn: sqlite3.Connection) -> None:
    engine = item_engine()
    runner = make_runner(conn, engine, goal_xml=PLAN_XML, goal_items=goal_gloves("GOODGOAL"))
    del runner.ctx.items["Gloves"]
    pg.lever_goal(runner)
    assert [m["reason"] for m in runner.goal_missing] == [
        "this slot is empty on your build; not checked"
    ]


# --------------------------------------------------------------------------- fix round 1


def test_a_rare_with_no_result_is_searched_once(conn: sqlite3.Connection) -> None:
    """Without its stats a rare search is its bare base type: random rares, not the goal's."""
    sent: list[dict[str, Any]] = []
    trade = make_trade(lambda body: (0, []), sent)
    runner = run_lever(
        conn, item_engine(), PLAN_XML, goal_items=goal_gloves("GOODGOAL"), trade=trade
    )
    assert [m["reason"] for m in runner.goal_missing] == ["no listing found"]
    assert trade.searches == 1 and "stats" in sent[0]["query"]


def test_replacements_and_charms_that_break_a_cap_leave_no_near_miss(
    conn: sqlite3.Connection,
) -> None:
    engine = gem_engine()
    runner = make_runner(
        conn, engine, goal_xml=goal_of(swap_gem("Overabundance I", "Magnified Area II"))
    )
    engine.break_text = 'level="14"'  # every swapped-in gem copy breaks the Fire cap
    pg.lever_goal(runner)
    assert runner.near == {} and runner.decide == []
    charm = run_lever(conn, item_engine(), PLAN_XML, goal_items=goal_charm("Cap FIRECAP"))
    assert charm.near == {} and charm.decide == []
    # an APPENDED gem is a normal option: its near miss is kept
    engine = gem_engine()
    runner = make_runner(conn, engine, goal_xml=goal_of(add_gem("Magnified Area II")))
    engine.break_text = 'level="19"'
    pg.lever_goal(runner)
    assert "goal:gem:10:+:Magnified Area II" in runner.near


def test_tree_near_misses_over_the_unspent_points_are_dropped(conn: sqlite3.Connection) -> None:
    engine = tree_engine(unspent=1)
    engine.tree_break = True
    runner = run_lever(conn, engine, goal_of(set_nodes([99001], [440])))
    assert list(runner.near) == ["goal:tree:99001:440"]  # the 2-point part does not fit
    near = runner.near["goal:tree:99001:440"].option
    assert (near.cost.kind, near.cost.note) == ("respec", "respec, 3 points")


def test_a_tree_near_miss_within_the_unspent_points_gets_the_real_cost(
    conn: sqlite3.Connection,
) -> None:
    engine = tree_engine(unspent=2)
    engine.tree_break = True
    runner = run_lever(conn, engine, goal_of(set_nodes([99001], [])))
    near = runner.near["goal:tree:99001:"].option
    assert near.cost.kind == "free" and "2 of your 2 unspent" in near.cost.note


def with_attr_node(node: int, attr: str) -> Callable[[ET.Element], None]:
    def change(root: ET.Element) -> None:
        over = root.find(".//AttributeOverride")
        assert over is not None
        key = f"{attr}Nodes"
        over.set(key, over.get(key, "") + f",{node}")

    return change


def test_a_goal_attribute_node_without_a_choice_is_named(conn: sqlite3.Connection) -> None:
    goal = goal_of(set_nodes([99001], []), with_attr_node(99001, "int"))
    runner = run_lever(conn, tree_engine(unspent=3), goal)
    detail = runner.options["goal:tree:99001:"].variant.detail
    assert "attribute not chosen yet (node 99001" in detail
    plain = run_lever(conn, tree_engine(unspent=3), goal_of(set_nodes([99002], [])))
    assert "attribute" not in plain.options["goal:tree:99002:"].variant.detail


def test_a_full_slot_of_better_near_misses_does_not_hide_the_probe(
    conn: sqlite3.Connection,
) -> None:
    sent: list[dict[str, Any]] = []
    trade = make_trade(lambda body: (1, ["L1"]), sent)
    runner = make_runner(
        conn,
        item_engine(),
        goal_xml=PLAN_XML,
        goal_items=goal_gloves("FIRECAP GOODGOAL"),  # a near miss of U ~ 0.02
        trade=trade,
    )
    fillers = near_filler(runner, "Gloves", first=0.1)  # five near misses, all better
    pg.lever_goal(runner)
    assert len(sent) == 1  # the probe was a near miss and was searched
    assert set(runner.near) == set(fillers)
    assert runner.goal_missing == []


def test_the_probe_reasons_are_honest(conn: sqlite3.Connection) -> None:
    engine = item_engine()
    engine.marker_gain["TINY"] = 100.0
    engine.refuse_swap = {"REFUSED"}

    def reason(mod: str) -> str:
        runner = run_lever(conn, engine, PLAN_XML, goal_items=goal_gloves(mod))
        return runner.goal_missing[0]["reason"]

    assert reason("REFUSED") == "PoB could not measure it"
    assert reason("TINY") == "helps too little on your current build"
    assert reason("WORSE") == "worse on your current build"
    assert reason("BROKEN") == "EHP could not be calculated"


def test_queries_carry_the_character_level(conn: sqlite3.Connection) -> None:
    sent: list[dict[str, Any]] = []
    trade = make_trade(lambda body: (0, []) if "stats" in body["query"] else (1, ["L1"]), sent)
    engine = item_engine()
    engine.listing_text["L1"] = GOLD.format(name="Listed", base="Plumed Cap", mods="GOODLIST")
    items = {**goal_unique(COLD, LIFE), **goal_gloves("GOODGOAL"), **goal_charm()}
    run_lever(conn, engine, PLAN_XML, goal_items=items, trade=trade)
    names = [b["query"].get("name", b["query"].get("type")) for b in sent]
    assert len(sent) == 4  # unique, its name-only fallback, the gloves, the charm
    assert "Goal Charm GOODGOAL" in names and "Sirenscale Gloves" in names
    for body in sent:
        assert body["query"]["filters"]["req_filters"]["filters"]["lvl"] == {"max": 90}


def test_the_charms_do_not_search_after_the_items_stopped_trade(conn: sqlite3.Connection) -> None:
    sent: list[dict[str, Any]] = []
    trade = make_trade(lambda body: (1, ["L1"]), sent, status=500)  # the site is down
    items = {**goal_gloves("GOODGOAL"), **goal_charm()}
    runner = run_lever(conn, item_engine(), PLAN_XML, goal_items=items, trade=trade)
    assert len(sent) == 1  # the item search failed; the charm did not try again
    assert pm.NOTE_TRADE_DOWN in runner.notes
    assert runner.decide[0].cost.kind == "unknown"


def test_two_goal_groups_on_one_current_group_offer_a_swap_once(conn: sqlite3.Connection) -> None:
    goal = goal_of(swap_gem("Overabundance I", "Magnified Area II"), duplicate_group(10))
    runner = make_runner(conn, gem_engine(), goal_xml=goal)
    seen = spy_scores(runner)
    pg.lever_goal(runner)
    keys = [v.key for v in seen if v.slot == "Skill gems"]
    assert keys and len(keys) == len(set(keys))
    decided = [o.variant.key for o in runner.decide]
    assert decided and len(decided) == len(set(decided))


def test_a_skill_the_build_has_switched_off_says_so(conn: sqlite3.Connection) -> None:
    group_off = edit_xml(PLAN_XML, disable(9))  # Convalescence's group is disabled
    runner = run_lever_on(conn, group_off)
    assert runner.goal_missing == [
        {"kind": "gem", "title": "Skill: Convalescence", "reason": "disabled in your build"}
    ]
    gem_off = edit_xml(PLAN_XML, disable(9, "Convalescence"))
    assert run_lever_on(conn, gem_off).goal_missing == runner.goal_missing


def run_lever_on(conn: sqlite3.Connection, current_xml: str) -> pf.Runner:
    """The lever with ``current_xml`` as the current build and the planner fixture as the goal."""
    runner = make_runner(conn, GoalEngine(), goal_xml=PLAN_XML, xml=current_xml)
    pg.lever_goal(runner)
    return runner


def test_appended_gems_say_what_socket_they_need(conn: sqlite3.Connection) -> None:
    engine = gem_engine()
    engine.gem_gain["Spark Test"] = 900.0
    support = run_lever(conn, engine, goal_of(add_gem("Magnified Area II")))
    added = support.options["goal:gem:10:+:Magnified Area II"].variant.detail
    assert added.endswith("; needs a free support socket on that skill")
    active = run_lever(conn, engine, goal_of(add_new_active("Spark Test")))
    assert active.options["goal:gem:12:+:Spark Test"].variant.detail.endswith(
        "; needs a free gem socket"
    )


def test_an_active_gem_the_build_already_uses_is_not_proposed(conn: sqlite3.Connection) -> None:
    # Convalescence is active in the build's own group 9: PoE2 allows a skill gem once
    goal = goal_of(add_gem("Convalescence", 12), add_gem("Purity of Fire", 12))
    runner = make_runner(conn, gem_engine(), goal_xml=goal)
    seen = spy_scores(runner)
    pg.lever_goal(runner)
    proposed = {v.meta["goal_gem"] for v in seen if "goal_gem" in v.meta}
    assert "Convalescence" not in proposed
    assert "Purity of Fire" in proposed  # only an item grants it: a gem socket is free to use it
    # a SUPPORT may be used any number of times (Magnified Area II is in group 1 already)
    runner = make_runner(conn, gem_engine(), goal_xml=goal_of(add_gem("Magnified Area II")))
    seen = spy_scores(runner)
    pg.lever_goal(runner)
    assert any(v.meta.get("goal_gem") == "Magnified Area II" for v in seen)


def test_a_tree_part_that_does_not_fit_pushes_no_near_miss_out(conn: sqlite3.Connection) -> None:
    engine = tree_engine(unspent=0)
    engine.tree_break = True
    runner = make_runner(conn, engine, goal_xml=goal_of(set_nodes([99001], [])))
    fillers = near_filler(runner, "Passive tree", first=-5.0)  # all worse than the tree part
    pg.lever_goal(runner)
    assert set(runner.near) == set(fillers)


def test_the_link_of_a_filtered_search_is_the_search_itself() -> None:
    query = {"query": {"name": "Mageblood", "type": "Utility Belt"}}
    assert "/abc" not in pm.search_page_url("L", "abc", query)
    query["query"]["filters"] = {"req_filters": {"filters": {"lvl": {"max": 95}}}}
    assert pm.search_page_url("L", "abc", query).endswith("/abc")
