# ruff: noqa: F811  (fixtures imported from test_planner_routes are used as arguments)
"""Planner visuals (spec 2026-12-23-planner-visuals, V-1..V-4, V-7, V-8, the V-9 UI): the paper
doll, the now/after item cards, the tree change view, steps and candidates as cards, the
needs/loses badges and the conditions form."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from test_planner_advisor_routes import (  # noqa: F401  (fixtures are imported on purpose)
    SWAP_ITEM,
    seed_run,
    seed_suggestion,
    started,
)
from test_planner_routes import (  # noqa: F401
    HX,
    FakeEngine,
    _db,
    _league,
    _user,
    engine,
    owner,
    plan_url,
    post,
    stranger,
    use_engine,
)

from poe2gp import planner
from poe2gp import tree as tree_data
from poe2gp.pob_engine.codec import xml_to_code
from poe2gp.web import planner_visuals as pvis

FIXTURE = Path(__file__).parent / "fixtures" / "pob" / "planner_build.xml"


def real_plan(owner: TestClient, xml: str | None = None) -> planner.Plan:
    """A plan whose current snapshot carries a real PoB export (items and a passive tree)."""
    xml = xml if xml is not None else FIXTURE.read_text()
    conn = _db(owner)
    try:
        user = _user(owner, "owner")
        plan = planner.create_plan(
            conn, league_id=_league(conn), user=user, title="Visual plan", char_name="Tester"
        )
        planner.import_snapshot(conn, FakeEngine(), plan.id, user, code=xml_to_code(xml))
        return planner.get_plan(conn, plan.id)
    finally:
        conn.close()


def tree_ids() -> tuple[str, list[int], int, int]:
    """(xml with a fixed node list, allocated ids, a notable to add, an allocated one to drop)."""
    compact = tree_data.load_compact("1_0")
    assert compact is not None
    plain = [n for n in compact["nodes"] if n[3] == 0 and n[6] < 0 and len(n) < 8]
    notables = [n for n in compact["nodes"] if n[3] == 1 and n[6] < 0 and len(n) < 8]
    alloc = [int(n[0]) for n in plain[:6]]
    xml = FIXTURE.read_text()
    xml = re.sub(r'(<Spec [^>]*?)nodes="[^"]*"', rf'\1nodes="{",".join(map(str, alloc))}"', xml)
    return xml, alloc, int(notables[0][0]), alloc[0]


def tree_suggestion(owner: TestClient, plan: planner.Plan, run_id: int, variant: dict) -> int:
    return seed_suggestion(
        owner,
        plan,
        run_id,
        lever="tree",
        slot="Passive tree",
        title="Allocate a notable",
        variant_json=json.dumps(variant),
        cost_div=0.0,
        cost_kind="respec",
        trade_url=None,
        gaps_json="[]",
    )


# --------------------------------------------------------------------------- V-1 paper doll


def test_paper_doll_one_card_per_equipped_slot(owner: TestClient, engine: FakeEngine) -> None:
    plan = real_plan(owner)
    html = owner.get(plan_url(plan)).text
    assert "{{" not in html and "Traceback" not in html
    tiles = re.findall(r'<li class="(pl-doll-slot[^"]*)" data-slot="([^"]+)"', html)
    slots = {slot for _, slot in tiles}
    assert {"Weapon 1", "Weapon 2", "Helmet", "Body Armour", "Gloves", "Boots"} <= slots
    assert {"Amulet", "Ring 1", "Ring 2", "Belt"} <= slots
    assert len(slots) == len(tiles)  # one card per slot
    classes = {slot: cls for cls, slot in tiles}
    assert "pl-r-unique" in classes["Body Armour"]  # Doryani's Prototype
    assert all(re.search(r"pl-r-(unique|rare|magic|normal)", cls) for cls in classes.values())
    # name in the rarity colour, the full card on hover/focus, an accessible focus target
    assert "pl-name-unique" in html and 'tabindex="0"' in html
    assert "Doryani&#39;s Prototype" in html or "Doryani's Prototype" in html
    assert "Scale Mail" in html  # the base line
    assert "Lightning Resistance does not affect Lightning damage taken" in html
    # swap slots and jewels get their own rows
    assert "Weapon swap" in html and "Jewels" in html


def test_paper_doll_marks_slots_of_top_suggestions(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = real_plan(owner)
    run_id = seed_run(owner, plan)
    sug_id = seed_suggestion(owner, plan, run_id, slot="Helmet", title="Better helmet")
    html = owner.get(plan_url(plan)).text
    tile = html[html.index('data-slot="Helmet"') :]
    tile = tile[: tile.index("</li>")]
    assert f'href="?tab=best#sug-{sug_id}"' in tile and "pl-idea" in tile
    assert (
        "pl-has-idea"
        in html[html.index('data-slot="Helmet"') - 200 : html.index('data-slot="Helmet"')]
    )


def test_paper_doll_without_items_does_not_break(owner: TestClient, engine: FakeEngine) -> None:
    from test_planner_routes import make_plan

    plan = make_plan(owner)  # stub export without an item list: names come from the snapshot
    page = owner.get(plan_url(plan))
    assert page.status_code == 200 and 'aria-label="Equipped items"' in page.text
    assert 'data-slot="Helmet"' in page.text and "Alpha" in page.text
    assert "pl-doll-empty" in page.text  # empty main slots are placeholders, not cards


# --------------------------------------------------------------------------- V-2 diff


def test_diff_lines_marks_added_removed_changed() -> None:
    now, after = pvis.diff_lines(
        ["+12 to Strength", "15% increased Block chance", "gone line"],
        ["+15 to Strength", "15% increased Block chance", "brand new line"],
    )
    assert [(x["state"], x["mark"]) for x in now] == [("chg", "~"), ("same", ""), ("rem", "−")]
    assert [(x["state"], x["mark"]) for x in after] == [
        ("chg", "↑"),
        ("same", ""),
        ("add", "+"),
    ]
    assert after[0]["was"] == "+12 to Strength" and "raised" in after[0]["word"]
    lowered = pvis.diff_lines(["+20 to Life"], ["+10 to Life"])[1][0]
    assert lowered["mark"] == "↓"


def test_show_box_item_pair_with_diff_classes(owner: TestClient, engine: FakeEngine) -> None:
    plan = real_plan(owner)
    now_text = pvis.equipped_texts(planner.get_current(_conn(owner), plan).pob_code)["Weapon 2"]
    name = [ln for ln in now_text.splitlines() if ln.strip()][1]
    after_text = "Rarity: UNIQUE\n" + name + "\nSome Base\nImplicits: 0\n+99 to Dexterity\n"
    run_id = seed_run(owner, plan)
    sug_id = seed_suggestion(
        owner,
        plan,
        run_id,
        variant_json=json.dumps(
            {
                "lever": "replace",
                "slot": "Weapon 2",
                "swaps": [{"slot": "Weapon 2", "item_text": after_text}],
            }
        ),
    )
    shown = post(owner, plan_url(plan) + f"/suggestions/{sug_id}/show", headers=HX)
    assert shown.status_code == 200
    html = shown.text
    assert html.count('class="item-card pl-dcard') == 2  # now + after side by side
    assert ">Now<" in html and ">After<" in html
    assert "pl-line-add" in html and "+99 to Dexterity" in html
    assert "pl-line-rem" in html  # lines of the old item that are gone
    assert "(added)" in html and "(removed)" in html  # not colour only
    assert "Raw item text" in html and "data-pl-copy" in html


def test_show_box_quality_lever_shows_changed_property(
    owner: TestClient, engine: FakeEngine
) -> None:
    plan = real_plan(owner)
    body = pvis.equipped_texts(planner.get_current(_conn(owner), plan).pob_code)["Body Armour"]
    assert "Quality: 20" in body
    better = body.replace("Quality: 20", "Quality: 30")
    run_id = seed_run(owner, plan)
    sug_id = seed_suggestion(
        owner,
        plan,
        run_id,
        lever="quality",
        slot="Body Armour",
        variant_json=json.dumps(
            {
                "lever": "quality",
                "slot": "Body Armour",
                "swaps": [{"slot": "Body Armour", "item_text": better}],
            }
        ),
    )
    html = post(owner, plan_url(plan) + f"/suggestions/{sug_id}/show", headers=HX).text
    assert "Quality: 30%" in html and "Quality: 20%" in html
    assert "pl-line-chg" in html and "raised, was Quality: 20%" in html


# --------------------------------------------------------------------------- V-4 / V-7 tree


def test_tree_show_with_tree_delta(owner: TestClient, engine: FakeEngine, started: Any) -> None:
    xml, alloc, add_id, drop_id = tree_ids()
    plan = real_plan(owner, xml)
    run_id = seed_run(owner, plan)
    path = [alloc[1], alloc[2]]
    variant = {
        "lever": "tree",
        "slot": "Passive tree",
        "swaps": [],
        "tree": {"alloc": [add_id], "dealloc": [drop_id]},
        "tree_delta": {"added": [add_id, *path], "removed": [drop_id]},
        "meta": {"alloc": ["N"], "dealloc": ["M"], "points": 3},
    }
    sug_id = tree_suggestion(owner, plan, run_id, variant)
    html = post(owner, plan_url(plan) + f"/suggestions/{sug_id}/show", headers=HX).text
    assert 'class="passive-tree"' in html and 'data-version="1_0"' in html
    assert f'data-added="{add_id},{path[0]},{path[1]}"' in html
    assert f'data-removed="{drop_id}"' in html
    assert f'data-focus="{add_id},{path[0]},{path[1]},{drop_id}"' in html
    assert f'data-nodes="{",".join(map(str, alloc))}"' in html  # the current build's nodes
    assert 'role="img"' in html and "to allocate" in html and "to remove" in html
    assert "Legend" in html and "Quest reward" in html
    assert "pt-chg-add" in html and "pt-chg-rem" in html  # no-JS list
    assert "not stored for this older result" not in html


def test_tree_show_falls_back_to_alloc_dealloc(owner: TestClient, engine: FakeEngine) -> None:
    xml, alloc, add_id, drop_id = tree_ids()
    plan = real_plan(owner, xml)
    run_id = seed_run(owner, plan)
    variant = {
        "lever": "tree",
        "slot": "Passive tree",
        "swaps": [],
        "tree": {"alloc": [add_id], "dealloc": [drop_id]},
        "meta": {"alloc": ["N"], "dealloc": ["M"], "points": 2},
    }
    sug_id = tree_suggestion(owner, plan, run_id, variant)
    html = post(owner, plan_url(plan) + f"/suggestions/{sug_id}/show", headers=HX).text
    assert f'data-added="{add_id}"' in html and f'data-removed="{drop_id}"' in html
    assert "not stored for this older result" in html


def test_tree_show_without_readable_tree_keeps_the_text(
    owner: TestClient, engine: FakeEngine
) -> None:
    from test_planner_routes import make_plan

    plan = make_plan(owner)  # stub export: no passive tree
    run_id = seed_run(owner, plan)
    sug_id = tree_suggestion(
        owner,
        plan,
        run_id,
        {
            "lever": "tree",
            "slot": "Passive tree",
            "tree": {"dealloc": [1]},
            "meta": {"dealloc": ["Overcap node"]},
        },
    )
    html = post(owner, plan_url(plan) + f"/suggestions/{sug_id}/show", headers=HX).text
    assert "Overcap node" in html and "passive-tree" not in html


def test_tree_ids_prefers_delta_and_ignores_junk() -> None:
    assert pvis.tree_ids({"tree": {"alloc": [1, 1, True, "x"], "dealloc": [2]}}) == (
        [1],
        [2],
        False,
    )
    delta = {"tree": {"alloc": [1]}, "tree_delta": {"added": [1, 5], "removed": []}}
    assert pvis.tree_ids(delta) == ([1, 5], [], True)
    assert pvis.tree_ids({"tree_delta": {"added": [], "removed": []}, "tree": None}) == (
        [],
        [],
        False,
    )


def test_tree_js_and_css_handle_changes_and_quest_nodes() -> None:
    root = Path(__file__).parent.parent / "src" / "poe2gp" / "static"
    js = (root / "tree.js").read_text()
    css = (root / "tree.css").read_text()
    for needle in ("data-added", "data-removed", "data-focus", "isQuest", "pt-quest", "pt-glyph"):
        assert needle in js or needle in css
    assert ".pt-node.pt-add" in css and ".pt-node.pt-rem" in css and ".pt-node.pt-quest" in css


# --------------------------------------------------------------------------- V-3 steps / candidates


def test_step_and_candidate_render_as_cards(owner: TestClient, engine: FakeEngine) -> None:
    from test_planner_routes import make_plan

    plan = make_plan(owner, steps=True)
    html = owner.get(plan_url(plan)).text
    step = html[html.index('id="step-') :]
    assert 'class="pl-itemcard"' in step and "Glacial Fortress" in step  # card, not raw text
    assert "<summary>Raw item text</summary>" in step and "data-pl-copy" in step
    kept = post(
        owner,
        plan_url(plan) + "/candidates",
        {
            "slot": "Weapon 2",
            "item_text": SWAP_ITEM,
            "step_id": "",
            "keep_runes": "",
            "custom_mods": "",
        },
    )
    assert kept.status_code in (200, 303)
    page = owner.get(plan_url(plan)).text
    cand = page[page.index('id="cand-h"') :]
    assert 'class="item-card' in cand and "Raw item text" in cand


# --------------------------------------------------------------------------- V-9 UI


def test_needs_and_loses_render_from_stored_variant(
    owner: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = real_plan(owner)
    run_id = seed_run(
        owner, plan, base={"has_damage": False, "gaps": [], "forced_off": ["CompanionInPresence"]}
    )
    variant = {
        "lever": "replace",
        "slot": "Weapon 2",
        "swaps": [{"slot": "Weapon 2", "item_text": SWAP_ITEM}],
        "needs": [
            {
                "config_var": "CompanionInPresence",
                "text": "a Companion in your Presence",
                "source": "Werewolf Pack from Alpha's Howl",
                "value_on": 0.2,
                "value_off": 0.04,
                "confirmed": False,
            }
        ],
        "loses": ["Werewolf Pack (Companion)"],
    }
    sug_id = seed_suggestion(owner, plan, run_id, variant_json=json.dumps(variant))
    page = owner.get(plan_url(plan)).text
    assert "needs: a Companion in your Presence (Werewolf Pack from Alpha" in page
    assert "with it <strong>+20.0%</strong>" in page and "without it <strong>+4.0%</strong>" in page
    assert "loses: Werewolf Pack (Companion)" in page
    assert 'name="vars" value="CompanionInPresence"' in page  # the owner's toggle form
    assert 'action="' + plan_url(plan) + '/conditions"' in page
    shown = post(owner, plan_url(plan) + f"/suggestions/{sug_id}/show", headers=HX).text
    assert "needs: a Companion in your Presence" in shown and "loses: Werewolf Pack" in shown


def test_conditions_form_hidden_from_read_only_viewers(
    owner: TestClient, stranger: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = real_plan(owner)
    run_id = seed_run(
        owner, plan, base={"has_damage": False, "gaps": [], "forced_off": ["CompanionInPresence"]}
    )
    seed_suggestion(owner, plan, run_id)
    use_engine(stranger, engine)
    page = stranger.get(plan_url(plan)).text
    assert 'name="vars"' not in page and "/conditions" not in page


def test_conditions_route_owner_only_and_persists(
    owner: TestClient, stranger: TestClient, engine: FakeEngine, started: Any
) -> None:
    plan = real_plan(owner)
    use_engine(stranger, engine)
    url = plan_url(plan) + "/conditions"
    denied = post(stranger, url, {"vars": "CompanionInPresence"})
    assert denied.status_code == 403
    assert post(owner, url, {"vars": "not valid!"}).status_code == 400
    many = post(
        owner, url, {"vars": [f"Opt{i}" for i in range(planner.MAX_CONFIRMED_CONDITIONS + 1)]}
    )
    assert many.status_code == 400 and "At most" in many.text
    ok = post(owner, url, {"vars": ["CompanionInPresence", "Other_1"]})
    assert ok.status_code == 303 and "conditions_saved" in ok.headers["location"]
    assert started  # a new check was queued
    conn = _db(owner)
    try:
        assert planner.get_plan(conn, plan.id).confirmed_conditions == [
            "CompanionInPresence",
            "Other_1",
        ]
    finally:
        conn.close()
    # ticked in the form (shown once a fresh run exists; the options hold the confirmed names)
    seed_run(owner, plan)
    page = owner.get(plan_url(plan)).text
    assert re.search(r'name="vars" value="CompanionInPresence"\s+checked', page)
    cleared = post(owner, url, {})
    assert cleared.status_code == 303
    conn = _db(owner)
    try:
        assert planner.get_plan(conn, plan.id).confirmed_conditions == []
    finally:
        conn.close()


def test_diff_pairs_catalog_range_lines_with_rolled_lines() -> None:
    now, after = pvis.diff_lines(
        ["Adds (5-10) to (15-20) Fire Damage"], ["Adds 7 to 18 Fire Damage"]
    )
    assert now[0]["state"] == "chg" and after[0]["state"] == "chg"


def _conn(owner: TestClient) -> Any:
    return _db(owner)


def test_condition_set_in_pob_is_not_a_toggle(owner: TestClient, engine: FakeEngine) -> None:
    plan = real_plan(owner)
    run_id = seed_run(owner, plan)
    need = {
        "config_var": "CompanionInPresence",
        "text": "a Companion in your Presence",
        "source": "Werewolf Pack",
        "value_on": 0.2,
        "value_off": 0.04,
        "confirmed": True,
        "origin": "pob",
    }
    variant = {"swaps": [{"slot": "Weapon 2", "item_text": SWAP_ITEM}], "needs": [need]}
    seed_suggestion(owner, plan, run_id, variant_json=json.dumps(variant))
    page = owner.get(plan_url(plan)).text
    assert "set in your PoB" in page
    assert 'name="vars" value="CompanionInPresence"' not in page


# --------------------------------------------------------------------------- every tree change


def _attr_code() -> tuple[str, list[int], int, int]:
    xml, alloc, add_id, drop_id = tree_ids()
    xml = re.sub(
        r"<AttributeOverride[^>]*/>",
        f'<AttributeOverride strNodes="{alloc[1]}" dexNodes="{alloc[2]}" intNodes=""/>',
        xml,
    )
    return xml_to_code(xml), alloc, add_id, drop_id


def test_tree_view_for_attribute_switches_lists_what_each_node_was() -> None:
    code, alloc, _add, _drop = _attr_code()
    variant = {"edits": {"gems": [], "attributes": {str(alloc[1]): "int", str(alloc[2]): "str"}}}
    assert pvis.has_tree_change(variant)
    view = pvis.tree_view(code, variant)
    assert view is not None
    changes = view["changes"]
    assert [(r["id"], r["from"], r["to"]) for r in changes["switched"]] == sorted(
        [(alloc[1], "str", "int"), (alloc[2], "dex", "str")],
        key=lambda t: next(r["name"] for r in changes["switched"] if r["id"] == t[0]),
    )
    assert all(r["name"] for r in changes["switched"])
    assert set(changes["focus"]) == {alloc[1], alloc[2]}
    assert changes["added"] == [] and changes["removed"] == []
    # a node the build does not know as an attribute node has no "from"
    odd = pvis.tree_view(code, {"edits": {"attributes": {str(alloc[4]): "dex"}}})
    assert odd is not None and odd["changes"]["switched"][0]["from"] == ""


def test_tree_view_keeps_its_keys_and_switched_is_empty_without_switches() -> None:
    code, _alloc, add_id, drop_id = _attr_code()
    view = pvis.tree_view(code, {"tree": {"alloc": [add_id], "dealloc": [drop_id]}})
    assert view is not None
    assert set(view["changes"]) == {
        "added", "removed", "focus", "added_rows", "removed_rows", "switched", "exact",
    }  # fmt: skip
    assert view["changes"]["switched"] == [] and view["changes"]["focus"] == [add_id, drop_id]
    assert pvis.tree_view(code, {"swaps": []}) is None and not pvis.has_tree_change({})


def test_tree_view_merges_all_parts_of_a_combination() -> None:
    code, alloc, add_id, drop_id = _attr_code()
    part = lambda change: {"title": "p", "change": change}  # noqa: E731
    variant = {
        "swaps": [],
        "meta": {
            "parts": [
                part({"tree": {"alloc": [add_id], "dealloc": []}}),
                part({"tree": {"alloc": [], "dealloc": [drop_id]}}),
                part({"edits": {"attributes": {str(alloc[1]): "dex"}}}),
                part({"swaps": [{"slot": "Belt", "item_text": "x"}]}),
            ]
        },
    }
    assert pvis.tree_ids(variant) == ([add_id], [drop_id], False)
    view = pvis.tree_view(code, variant)
    assert view is not None
    changes = view["changes"]
    assert changes["added"] == [add_id] and changes["removed"] == [drop_id]
    assert [r["id"] for r in changes["switched"]] == [alloc[1]]
    assert changes["focus"] == [add_id, drop_id, alloc[1]]
    # a later part that takes back an earlier node cancels it, like planner_options.merge
    undo = {
        "meta": {
            "parts": [
                part({"tree": {"alloc": [add_id], "dealloc": []}}),
                part({"tree": {"alloc": [], "dealloc": [add_id]}}),
            ]
        }
    }
    assert pvis.tree_ids(undo)[:2] == ([], [])
    # the delta of the whole combination, when there is one, wins
    exact = {**variant, "tree_delta": {"added": [add_id, 5], "removed": []}}
    assert pvis.tree_ids(exact) == ([add_id, 5], [], True)


def test_tree_view_never_raises_on_hostile_variants() -> None:
    code, *_ = _attr_code()
    for junk in (
        {"edits": {"attributes": {"x": "int", "5": "bogus", "7": None}}},
        {"edits": "x", "meta": {"parts": "x"}},
        {"meta": {"parts": [1, {"change": 2}, {"change": {"tree": 3}}]}},
    ):
        assert pvis.tree_view(code, junk) is None, junk
    assert pvis.tree_view("not a code", {"tree": {"alloc": [1]}}) is None


def test_f10_a_node_is_listed_once_and_equal_lines_are_grouped() -> None:
    from jinja2 import Environment, FileSystemLoader

    code, alloc, add_id, drop_id = _attr_code()
    variant = {
        "tree": {"alloc": [add_id], "dealloc": [drop_id]},
        "edits": {
            "attributes": {
                str(alloc[1]): "int",
                str(alloc[2]): "int",
                str(drop_id): "dex",
                str(add_id): "str",
            },
        },
    }
    view = pvis.tree_view(code, variant)
    assert view is not None
    changes = view["changes"]
    listed = {r["id"] for r in changes["switched"]}
    assert drop_id not in listed and add_id not in listed  # removed wins; added has its line
    assert {r["id"]: r["attribute"] for r in changes["added_rows"]}[add_id] == "str"
    assert {alloc[1], alloc[2]} <= listed
    root = Path(__file__).parent.parent / "src" / "poe2gp" / "templates"
    macro = (
        Environment(loader=FileSystemLoader(root), autoescape=True)
        .get_template("_tree.html")
        .module.passive_tree
    )
    html = str(macro(view["version"], [], "", "Monk", [], changes))
    assert html.count("pt-chg-sw") == 2  # two different "from": two lines
    rows = [{"id": i, "name": "Attribute", "from": "str", "to": "int"} for i in (1, 2, 3)]
    grouped = str(macro(view["version"], [], "", "Monk", [], {**changes, "switched": rows}))
    assert grouped.count("pt-chg-sw") == 1 and "&times; 3" in grouped


# --------------------------------------------------------------------------- goal build


def _goal_plan(owner: TestClient, goal_xml: str, own_xml: str | None = None) -> planner.Plan:
    plan = real_plan(owner, own_xml)
    conn = _db(owner)
    try:
        user = _user(owner, "owner")
        planner.import_snapshot(
            conn, FakeEngine(), plan.id, user, code=xml_to_code(goal_xml), role="goal"
        )
        return planner.get_plan(conn, plan.id)
    finally:
        conn.close()


def _goal_section(html: str) -> str:
    return html[html.index('id="goal-build"') :]


def test_goal_build_is_shown_with_gear_skills_and_tree(
    owner: TestClient, engine: FakeEngine
) -> None:
    own_xml, alloc, notable, dropped = tree_ids()
    nodes = [n for n in alloc if n != dropped] + [notable]
    goal_xml = re.sub(r'nodes="[\d,]*"', f'nodes="{",".join(map(str, nodes))}"', own_xml, count=1)
    assert "Doryani&apos;s Prototype" in goal_xml
    goal_xml = goal_xml.replace("Doryani&apos;s Prototype", "Goal Only Chest")
    html = owner.get(plan_url(_goal_plan(owner, goal_xml, own_xml))).text
    assert 'href="#goal-build"' in html
    section = _goal_section(html)
    assert "Goal Only Chest" in section and "You wear this" in section
    body = section[section.index('data-slot="Body Armour"') :]
    assert "You don&#39;t wear this" in body[: body.index("</li>")]
    assert 'class="pl-gems"' in section
    assert f'data-added="{notable}"' in section and f'data-removed="{dropped}"' in section
    ids = re.findall(r'\sid="([^"]+)"', html)
    assert len(ids) == len(set(ids))  # two dolls on one page keep their tooltip ids apart


def test_goal_build_equal_to_the_current_one_has_nothing_marked(
    owner: TestClient, engine: FakeEngine
) -> None:
    xml = FIXTURE.read_text()
    section = _goal_section(owner.get(plan_url(_goal_plan(owner, xml))).text)
    assert "You don&#39;t wear this" not in section and "other mods" not in section
    assert "data-added=" not in section  # the plain tree, no change view
    assert "passive-tree" in section and "<a href=" in section
    gems = section[section.index('class="pl-gems"') : section.index('id="gb-tree"')]
    assert "pl-gem-new" not in gems


def test_goal_build_without_a_current_build_is_shown_unmarked() -> None:
    code = xml_to_code(FIXTURE.read_text())
    view = pvis.goal_view(code, {}, "", {}, None)
    assert view["doll"]["count"] > 0 and view["gems"] and view["tree"]
    assert view["counts"] is None and not view["tree_marked"] and not view["gems_compared"]


def test_goal_view_never_raises_on_an_unreadable_code() -> None:
    view = pvis.goal_view("not a code", {"Helmet": "Some Hat"}, "also not", {}, None)
    assert view["doll"]["count"] == 1 and view["gems"] == [] and view["tree"] is None


def test_goal_tiles_same_unique_other_roll() -> None:
    xml = FIXTURE.read_text()
    code = xml_to_code(xml)
    text = pvis.equipped_texts(code)["Body Armour"]
    line = next(ln for ln in reversed(text.splitlines()) if re.search(r"\d", ln))
    other = xml.replace(line, re.sub(r"\d+", "7", line, count=1))
    if other == xml:  # XML-escaped line
        from xml.sax.saxutils import escape

        other = xml.replace(escape(line), escape(re.sub(r"\d+", "7", line, count=1)))
    view = pvis.goal_view(xml_to_code(other), {}, code, {}, None)
    body = next(t for t in view["doll"]["main"] if t["slot"] == "Body Armour")
    assert body["goal_state"] == "roll"
