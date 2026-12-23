"""Passive tree: PoB tree.json -> compact conversion, bundled files, CLI fetch, template macro."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import httpx
import pytest
from jinja2 import Environment, FileSystemLoader

from poe2gp import tree
from poe2gp.cli import main
from poe2gp.config import Settings, load_settings

TEMPLATES = Path(tree.__file__).parent / "templates"


def _raw() -> dict[str, Any]:
    quarter = [0, math.pi / 2, math.pi, 3 * math.pi / 2]
    return {
        "constants": {
            "orbitRadii": [0, 100, 300],
            "skillsPerOrbit": [1, 4, 4],
            # PoB ships this as a JSON string
            "orbitAnglesByOrbit": json.dumps([[0], quarter, quarter]),
        },
        "groups": [
            {"x": 1000, "y": 2000, "orbits": [0, 1], "nodes": [1, 2, 3]},
            {"x": 5000, "y": 0, "orbits": [0], "nodes": [4]},
            {"x": 20000, "y": 0, "orbits": [0], "nodes": [5, 6]},
            {"x": 1000, "y": 2400, "orbits": [0], "nodes": [9]},
            {"x": 0, "y": 0, "orbits": [0], "nodes": [10]},
            None,
        ],
        "classes": [{"name": "Foo", "ascendancies": [{"name": "Bar"}]}],
        "nodes": {
            "1": {
                "group": 1,
                "orbit": 0,
                "orbitIndex": 0,
                "name": "Centre",
                "isNotable": True,
                "stats": ["+1 thing"],
                "connections": [{"id": 4, "orbit": 0}, {"id": 9, "orbit": -2}],
            },
            "2": {
                "group": 1,
                "orbit": 1,
                "orbitIndex": 1,
                "name": "East",
                "connections": [{"id": 3, "orbit": 0}],
            },
            "3": {
                "group": 1,
                "orbit": 1,
                "orbitIndex": 2,
                "name": "South",
                "connections": [{"id": 2, "orbit": 0}, {"id": 1, "orbit": 2147483647}],
            },
            "4": {
                "group": 2,
                "orbit": 0,
                "orbitIndex": 0,
                "name": "Far",
                "isKeystone": True,
                "connections": [{"id": 5, "orbit": 0}],
            },
            "5": {
                "group": 3,
                "orbit": 0,
                "orbitIndex": 0,
                "name": "AscStart",
                "ascendancyName": "Bar",
                "isAscendancyStart": True,
                "connections": [{"id": 6, "orbit": 0}],
            },
            "6": {
                "group": 3,
                "orbit": 0,
                "orbitIndex": 0,
                "name": "AscNode",
                "ascendancyName": "Bar",
                "isNotable": True,
                "connections": [],
            },
            "7": {
                "group": 1,
                "orbit": 0,
                "orbitIndex": 0,
                "name": "Mastery",
                "isOnlyImage": True,
                "connections": [],
            },
            "8": {"group": 99, "orbit": 0, "orbitIndex": 0, "name": "Orphan", "connections": []},
            "9": {
                "group": 4,
                "orbit": 0,
                "orbitIndex": 0,
                "name": "Socket",
                "isJewelSocket": True,
                "connections": [],
            },
            "10": {
                "group": 5,
                "orbit": 0,
                "orbitIndex": 0,
                "name": "FOO",
                "classesStart": ["Foo"],
                "connections": [],
            },
        },
    }


def _by_id(compact: dict[str, Any]) -> dict[int, list[Any]]:
    return {n[0]: n for n in compact["nodes"]}


def test_convert_positions_and_types() -> None:
    compact = tree.convert_tree(_raw(), "9_9")
    nodes = _by_id(compact)
    assert compact["v"] == "9_9"
    assert nodes[1][1:4] == [1000, 2000, tree.T_NOTABLE]  # orbit 0: the group centre
    # orbit 1 (r=100): angle pi/2 -> east, angle pi -> south (y grows downwards)
    assert nodes[2][1:3] == [1100, 2000]
    assert nodes[3][1:3] == [1000, 2100]
    assert nodes[4][3] == tree.T_KEYSTONE
    assert nodes[9][3] == tree.T_JEWEL
    assert nodes[10][3] == tree.T_START and compact["starts"] == {"Foo": 10}
    assert nodes[1][4:6] == ["Centre", ["+1 thing"]]


def test_convert_skips_hidden_nodes_and_flags_ascendancy() -> None:
    compact = tree.convert_tree(_raw())
    nodes = _by_id(compact)
    assert 7 not in nodes  # mastery image
    assert 8 not in nodes  # group missing
    assert [a["name"] for a in compact["ascs"]] == ["Bar"]
    assert nodes[5][3] == tree.T_ASC_START and nodes[5][6] == 0
    assert nodes[6][6] == 0 and nodes[1][6] == -1
    asc = compact["ascs"][0]
    assert asc["bounds"] == [20000, 0, 20000, 0] and asc["classes"] == ["Foo"]
    assert compact["classes"] == {"Foo": ["Bar"]}


def test_convert_bounds_exclude_ascendancy() -> None:
    compact = tree.convert_tree(_raw())
    assert compact["bounds"] == [0, 0, 5000, 2400]


def test_convert_edges_arcs_lines_and_dedupe() -> None:
    compact = tree.convert_tree(_raw())
    edges = {(min(e[0], e[1]), max(e[0], e[1])): e for e in compact["edges"]}
    assert len(edges) == len(compact["edges"])  # 2->3 and 3->2 appear once
    assert len(edges[(2, 3)]) == 3 and edges[(2, 3)][2] == 100  # same ring: arc, clockwise
    assert len(edges[(1, 4)]) == 2  # different groups: straight
    assert edges[(1, 9)][2] == 300  # curved connector: negative orbit -> clockwise (sweep 1)
    assert len(edges[(1, 3)]) == 2  # INT_MAX orbit means "no curve"
    assert (4, 5) not in edges  # main tree <-> ascendancy edges are dropped
    assert len(edges[(5, 6)]) == 2


def test_arc_direction_is_the_shorter_way() -> None:
    raw = _raw()
    raw["nodes"]["2"]["connections"] = [{"id": 3, "orbit": 0}]
    raw["nodes"]["3"]["connections"] = []
    assert {tuple(e) for e in tree.convert_tree(raw)["edges"] if e[0] == 2} == {(2, 3, 100)}
    raw["nodes"]["2"]["connections"] = []
    raw["nodes"]["3"]["connections"] = [{"id": 2, "orbit": 0}]  # south -> east is anticlockwise
    assert {tuple(e) for e in tree.convert_tree(raw)["edges"] if e[0] == 3} == {(3, 2, -100)}


def test_group_dict_form_is_accepted() -> None:
    raw = _raw()
    raw["groups"] = {str(i + 1): g for i, g in enumerate(raw["groups"]) if g}
    assert 1 in _by_id(tree.convert_tree(raw))


def test_allocated_notables() -> None:
    compact = tree.convert_tree(_raw())
    got = tree.allocated_notables(compact, ["1", "2", 4, "6", "x"])
    assert [g["name"] for g in got] == ["Far", "AscNode", "Centre"]  # keystones first
    assert got[0]["keystone"] and not got[2]["keystone"]


@pytest.mark.parametrize("version", ["0_4", "0_5", "1_0"])
def test_bundled_files(version: str) -> None:
    compact = tree.load_compact(version)
    assert compact is not None
    assert len(compact["nodes"]) > 3000 and compact["edges"]
    size = tree.tree_path(version).stat().st_size
    assert size <= 800 * 1024
    assert any(len(e) == 3 for e in compact["edges"])
    assert {"Huntress", "Witch"} <= set(compact["starts"])
    node_ids = {n[0] for n in compact["nodes"]}
    assert all(e[0] in node_ids and e[1] in node_ids for e in compact["edges"])


def test_convert_quest_and_choice_nodes() -> None:
    raw = _raw()
    raw["nodes"]["11"] = {
        "group": 1,
        "orbit": 0,
        "orbitIndex": 0,
        "name": "Quest Reward",
        "isQuestReward": True,
        "isFreeAllocate": True,
        "connections": [{"id": 1, "orbit": 0}],  # a connection the viewer must not draw
    }
    raw["nodes"]["12"] = {
        "group": 2,
        "orbit": 0,
        "orbitIndex": 0,
        "name": "Choice",
        "isMultipleChoiceVariant": True,
        "options": [{"name": "A", "stats": ["+1"]}, {"name": "B"}],
        "connections": [],
    }
    raw["nodes"]["13"] = {
        "group": 2,
        "orbit": 0,
        "orbitIndex": 0,
        "name": "Free notable",
        "isFreeAllocate": True,  # free, but not a quest reward
        "connections": [],
    }
    compact = tree.convert_tree(raw, "9_9")
    nodes = _by_id(compact)
    assert len(nodes[13]) == 7
    assert nodes[11][7] == {"q": True}
    assert not any(11 in (e[0], e[1]) for e in compact["edges"])
    # multiple-choice nodes keep their option names/stats (PoB <VariantOverride effectId nodeId>)
    assert nodes[12][7] == {"options": [{"name": "A", "stats": ["+1"]}, {"name": "B", "stats": []}]}
    assert len(nodes[1]) == 7  # plain nodes keep the 7-element shape


def test_bundled_10_quest_and_choice_nodes() -> None:
    compact = tree.load_compact("1_0")
    assert compact is not None
    nodes = _by_id(compact)
    assert nodes[5686][4] == "Chillproof" and nodes[5686][3] == tree.T_NOTABLE
    flame = nodes[49123]
    assert flame[4] == "The Flame Core" and len(flame) > 7 and flame[7] == {"q": True}
    tattoo = nodes[7855]
    assert tattoo[7]["q"] is True
    assert [o["name"] for o in tattoo[7]["options"]] == [
        "Strength Tattoo of Ngamahu",
        "Fire Tattoo of Ngamahu",
    ]
    assert not any(49123 in (e[0], e[1]) or 7855 in (e[0], e[1]) for e in compact["edges"])
    # free ascendancy notables are not quest rewards: no q flag, they keep their edges
    free = [n for n in compact["nodes"] if n[4] == "Sanguimancy"]
    assert free and all(len(n) == 7 or "q" not in n[7] for n in free)
    assert any(free[0][0] in (e[0], e[1]) for e in compact["edges"])


def test_tree_version_pick_uses_the_pob_version() -> None:
    from poe2gp import build_view

    ctx = build_view.tree_context(
        {"tree_version": "1_0", "tree_nodes": [5686], "class_name": "Witch"}
    )
    assert ctx is not None and ctx["version"] == "1_0" and ctx["note"] is None
    # a version without bundled data falls back to the newest tree and says so
    ctx2 = build_view.tree_context({"tree_version": "9_9", "tree_nodes": [5686]})
    assert ctx2 is not None and ctx2["note"] is not None
    assert ctx2["version"] == build_view.available_tree_versions()[0]


def test_bundled_05_known_node() -> None:
    compact = tree.load_compact("0_5")
    assert compact is not None
    node = _by_id(compact)[30]
    assert node[4] == "Gathering Winds" and node[3] == tree.T_NOTABLE
    assert compact["ascs"][node[6]]["name"] == "Deadeye"
    assert "Ritualist" in {a["name"] for a in compact["ascs"]}


def test_load_compact_rejects_bad_versions() -> None:
    assert tree.load_compact("../app") is None
    assert tree.load_compact("0_5/../0_4") is None
    assert tree.load_compact("9_9") is None


def _cfg(tmp_path: Path) -> Settings:
    return load_settings({"POE2GP_SECRET_KEY": "k" * 32, "POE2GP_DATA_DIR": str(tmp_path)})


def _big_raw() -> dict[str, Any]:
    raw = _raw()
    raw["groups"].append({"x": 1, "y": 1, "orbits": [0], "nodes": []})
    gid = len(raw["groups"])
    for i in range(100, 100 + tree.MIN_NODES):
        raw["nodes"][str(i)] = {"group": gid, "orbit": 0, "orbitIndex": 0, "name": f"n{i}"}
    return raw


def _factory(body: bytes, status: int = 200, seen: list[str] | None = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        return httpx.Response(status, content=body)

    return lambda cfg: httpx.Client(transport=httpx.MockTransport(handler))


def test_cli_fetch_writes_compact_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[str] = []
    factory = _factory(json.dumps(_big_raw()).encode(), seen=seen)
    out = tmp_path / "trees"
    code = main(
        ["tree", "fetch", "--version", "7_7", "--out", str(out)],
        settings=_cfg(tmp_path),
        client_factory=factory,
    )
    assert code == 0
    assert seen == [tree.RAW_URL.format(version="7_7")]
    assert "7_7" in seen[0] and seen[0].startswith("https://raw.githubusercontent.com/")
    saved = tree.load_compact("7_7", out)
    assert saved is not None and saved["v"] == "7_7" and len(saved["nodes"]) > tree.MIN_NODES
    assert "tree 7_7 saved" in capsys.readouterr().out


def test_cli_fetch_failures(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg, out = _cfg(tmp_path), str(tmp_path / "t")
    args = ["tree", "fetch", "--version", "7_7", "--out", out]
    assert main(args, settings=cfg, client_factory=_factory(b"nope", 404)) == 1
    assert main(args, settings=cfg, client_factory=_factory(b"<html>")) == 1
    assert main(args, settings=cfg, client_factory=_factory(json.dumps(_raw()).encode())) == 1
    assert main(["tree", "fetch", "--version", "../x"], settings=cfg) == 1
    assert tree.load_compact("7_7", tmp_path / "t") is None
    assert "tree:" in capsys.readouterr().err


@pytest.mark.parametrize(
    "exc", [KeyError("group"), IndexError("x"), TypeError("t"), ValueError("v")]
)
def test_cli_fetch_unexpected_data_is_a_clean_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
) -> None:
    def boom(raw: dict[str, Any], version: str = "") -> dict[str, Any]:
        raise exc

    monkeypatch.setattr(tree, "convert_tree", boom)
    out = tmp_path / "t"
    code = main(
        ["tree", "fetch", "--version", "7_7", "--out", str(out)],
        settings=_cfg(tmp_path),
        client_factory=_factory(json.dumps(_big_raw()).encode()),
    )
    captured = capsys.readouterr()
    assert code == 1 and "tree: unexpected tree data" in captured.err
    assert tree.load_compact("7_7", out) is None


def test_load_compact_is_cached_but_sees_rewrites(tmp_path: Path) -> None:
    def compact(extra: int) -> dict[str, Any]:
        return {"v": "7_7", "nodes": [[1, 0, 0, 0]] * extra}

    tree.save_compact(compact(1), "7_7", tmp_path)
    first = tree.load_compact("7_7", tmp_path)
    assert first is not None and tree.load_compact("7_7", tmp_path) is first  # parsed once
    tree.save_compact(compact(5), "7_7", tmp_path)  # size changes -> new key, no stale hit
    again = tree.load_compact("7_7", tmp_path)
    assert again is not None and len(again["nodes"]) == 5
    assert tree.load_compact("7_7", tmp_path / "missing") is None


def test_compact_rev_is_the_file_mtime(tmp_path: Path) -> None:
    assert tree.compact_rev("../x") == 0 and tree.compact_rev("9_9") == 0
    assert tree.compact_rev("0_5") == int(tree.tree_path("0_5").stat().st_mtime) > 0


def test_fetch_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tree, "MAX_DOWNLOAD_BYTES", 100)
    client = _factory(b"{" + b" " * 500 + b"}")(None)
    with pytest.raises(tree.TreeError, match="larger"):
        tree.fetch_tree(client, "0_5")


def _render(**kwargs: Any) -> str:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=True)
    tpl = env.from_string(
        '{% from "_tree.html" import passive_tree %}'
        "{{ passive_tree(version, nodes, ascendancy, class_name, notables) }}"
    )
    return tpl.render(**kwargs)


def test_macro_renders_escaped_attributes_and_fallback() -> None:
    out = _render(
        version='0_5"><b>',
        nodes=[1, 2, 3],
        ascendancy='Rit"ualist',
        class_name="<Huntress>",
        notables=[
            {"name": "Ancestral <b>Bond</b>", "keystone": True, "stats": ["+1 & more"]},
            {"name": "Plain Notable", "keystone": False, "stats": []},
            "Just A Name",
        ],
    )
    assert 'class="passive-tree"' in out and 'role="img"' in out
    assert 'data-version="0_5&#34;&gt;&lt;b&gt;"' in out
    assert 'data-nodes="1,2,3"' in out
    assert 'data-ascendancy="Rit&#34;ualist"' in out
    assert 'data-class="&lt;Huntress&gt;"' in out
    assert "3 allocated passives, keystones: Ancestral &lt;b&gt;Bond&lt;/b&gt;" in out
    assert "<details" in out and "Plain Notable" in out and "Just A Name" in out
    assert "+1 &amp; more" in out
    assert "<b>" not in out and 'src="/static/tree.js"' in out


def test_macro_without_notables() -> None:
    out = _render(version="0_5", nodes=[], ascendancy="", class_name="", notables=None)
    assert "0 allocated passives" in out and "keystones:" not in out
    assert "No notable passives allocated" in out


def test_macro_data_rev_comes_from_the_tree_rev_global(client: Any) -> None:
    env = client.app.state.templates.env  # the app registers tree_rev (compact file mtime)
    tpl = env.from_string(
        '{% from "_tree.html" import passive_tree %}{{ passive_tree("0_5", [1], "", "", []) }}'
    )
    assert f'data-rev="{tree.compact_rev("0_5")}"' in tpl.render()
    assert 'data-rev="0"' in _render(version="0_5", nodes=[1], ascendancy="", class_name="")


def test_tree_js_cache_buster_wheel_gate_and_observer_cleanup() -> None:
    js = (Path(tree.__file__).parent / "static" / "tree.js").read_text(encoding="utf-8")
    assert '"?v=" +' in js and "data-rev" in js  # versioned file URL
    assert "e.ctrlKey" in js and "e.metaKey" in js and "pt-active" in js  # gated wheel zoom
    assert "Click the tree to zoom with the wheel" in js
    assert "isConnected" in js and "ro.disconnect()" in js  # observer cleanup
    assert "scope.matches" in js  # htmx target can itself be the host
