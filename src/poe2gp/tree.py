"""Passive tree data: Path of Building PoE2 `tree.json` -> compact per-version JSON.

Source: github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2 (MIT), src/TreeData/<ver>/tree.json.
The compact files ship in `static/tree/<ver>.json` and are rendered client-side by static/tree.js.

Compact format (all coordinates are rounded integers in tree units, y grows downwards):
  v        version string ("0_5")
  bounds   [minx, miny, maxx, maxy] of the main (non-ascendancy) tree
  nodes    [[id, x, y, type, name, stats, asc, extra?], ...]
             type: 0 small, 1 notable, 2 keystone, 3 jewel socket, 4 class start, 5 ascendancy start
             asc:  index into `ascs` (ascendancy nodes) or -1 (main tree)
             extra (only on some nodes, 8th element): {"q": true} quest reward (free, unconnected,
             never offered as a removal) and/or {"options": [{name, stats}]} multiple-choice
             variants (PoB `<VariantOverride effectId nodeId>`); the viewer styles/uses them
  ascs     [{"name", "bounds", "classes"}]  ascendancy clusters at their true position
  edges    [[a, b] | [a, b, r], ...]  straight line, or SVG arc of radius |r| (r > 0: sweep flag 1)
  starts   {class name: node id}
  classes  {class name: [ascendancy names]}
Edges between the main tree and an ascendancy are dropped (the game does not draw them either).
"""

from __future__ import annotations

import functools
import json
import math
import re
from pathlib import Path
from typing import Any

import httpx

TREE_DIR = Path(__file__).parent / "static" / "tree"
RAW_URL = (
    "https://raw.githubusercontent.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/dev/"
    "src/TreeData/{version}/tree.json"
)
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
MIN_NODES = 1000  # a download with fewer nodes is not a passive tree
_VERSION_RE = re.compile(r"^\d{1,3}_\d{1,3}$")
_NO_CURVE = 2147483647  # PoB marks "no curve" connections with INT_MAX

T_SMALL, T_NOTABLE, T_KEYSTONE, T_JEWEL, T_START, T_ASC_START = range(6)


def _extra(node: dict[str, Any]) -> dict[str, Any] | None:
    """The optional 8th element of a compact node: quest-reward flag and multiple-choice
    options. Returns None for plain nodes so the compact files stay small."""
    extra: dict[str, Any] = {}
    if node.get("isQuestReward"):  # free ascendancy notables (isFreeAllocate only) stay normal
        extra["q"] = True
    options = node.get("options")
    if isinstance(options, list):
        opts = [
            {"name": str(o.get("name", "")), "stats": list(o.get("stats") or [])}
            for o in options
            if isinstance(o, dict)
        ]
        if opts:
            extra["options"] = opts
    return extra or None


class TreeError(Exception):
    """The tree data could not be downloaded or is not a passive tree."""


def valid_version(version: str) -> bool:
    return bool(_VERSION_RE.match(version))


def _angles(constants: dict[str, Any]) -> list[list[float]]:
    raw = constants["orbitAnglesByOrbit"]
    return json.loads(raw) if isinstance(raw, str) else raw


def _group(groups: Any, gid: Any) -> dict[str, Any] | None:
    """PoB group ids are 1-based; the JSON list has null holes (a dict is accepted as well)."""
    if isinstance(groups, dict):
        return groups.get(str(gid))
    try:
        idx = int(gid) - 1
    except (TypeError, ValueError):
        return None
    return groups[idx] if 0 <= idx < len(groups) else None


def _node_type(node: dict[str, Any]) -> int:
    if node.get("classesStart"):
        return T_START
    if node.get("isAscendancyStart"):
        return T_ASC_START
    if node.get("isKeystone"):
        return T_KEYSTONE
    if node.get("isJewelSocket"):
        return T_JEWEL
    if node.get("isNotable"):
        return T_NOTABLE
    return T_SMALL


def _arc(
    a: dict[str, Any],
    b: dict[str, Any],
    conn_orbit: int,
    radii: list[float],
    angles: list[list[float]],
) -> int | None:
    """Signed arc radius for a connection a -> b, or None for a straight line."""
    dist = math.dist(a["_p"], b["_p"])
    same_ring = a["group"] == b["group"] and a["orbit"] == b["orbit"] and a["orbit"] > 0
    curved = bool(conn_orbit) and conn_orbit != _NO_CURVE and abs(conn_orbit) < len(radii)
    if same_ring and (not curved or conn_orbit == a["orbit"]):
        # plain ring segment: arc round the group centre, the shorter way
        radius = round(radii[a["orbit"]])
        ang_a = angles[a["orbit"]][a["orbitIndex"]]
        diff = (angles[b["orbit"]][b["orbitIndex"]] - ang_a) % math.tau
        return radius if diff < math.pi else -radius
    if curved:
        # PoE2 curved connector: circle of this radius through both nodes; the sign of the
        # connection's orbit picks the side. Calibrated on the data: with a positive orbit the
        # arc turns anticlockwise (sweep 0), with a negative one clockwise; the opposite choice
        # makes ~75 arcs run straight through other nodes, this one none.
        radius = radii[abs(conn_orbit)]
        if 0 < dist <= radius * 2:
            return -round(radius) if conn_orbit > 0 else round(radius)
    return None


def convert_tree(raw: dict[str, Any], version: str = "") -> dict[str, Any]:
    """Convert a PoB PoE2 tree.json into the compact structure described in the module doc."""
    constants = raw["constants"]
    radii: list[float] = constants["orbitRadii"]
    angles = _angles(constants)
    groups = raw["groups"]
    kept: dict[int, dict[str, Any]] = {}
    for key, node in raw["nodes"].items():
        if node.get("isOnlyImage"):  # mastery backdrops: images, not allocatable passives
            continue
        grp = _group(groups, node.get("group"))
        orbit, idx = node.get("orbit"), node.get("orbitIndex")
        if grp is None or orbit is None or idx is None:
            continue
        try:
            ang, rad = angles[orbit][idx], radii[orbit]
        except IndexError:
            continue
        kept[int(key)] = {
            **node,
            "_p": (grp["x"] + rad * math.sin(ang), grp["y"] - rad * math.cos(ang)),
        }

    asc_names = sorted({n["ascendancyName"] for n in kept.values() if n.get("ascendancyName")})
    asc_index = {name: i for i, name in enumerate(asc_names)}
    classes = {c["name"]: [a["name"] for a in c.get("ascendancies", [])] for c in raw["classes"]}
    asc_classes: dict[str, list[str]] = {}
    for cls, ascs in classes.items():
        for a in ascs:
            asc_classes.setdefault(a, []).append(cls)

    nodes: list[list[Any]] = []
    starts: dict[str, int] = {}
    main_pts: list[tuple[float, float]] = []
    asc_pts: dict[str, list[tuple[float, float]]] = {n: [] for n in asc_names}
    for nid, node in kept.items():
        x, y = node["_p"]
        asc = node.get("ascendancyName")
        ntype = _node_type(node)
        name = node.get("name", "")
        if ntype == T_START:
            for cls in node["classesStart"]:
                starts[cls] = nid
            name = " / ".join(node["classesStart"])
        row: list[Any] = [
            nid,
            round(x),
            round(y),
            ntype,
            name,
            node.get("stats") or [],
            asc_index.get(asc, -1),
        ]
        extra = _extra(node)
        if extra is not None:
            row.append(extra)
        nodes.append(row)
        (asc_pts[asc] if asc else main_pts).append((x, y))

    edges: list[list[int]] = []
    seen: set[tuple[int, int]] = set()
    for nid, node in kept.items():
        for conn in node.get("connections", []):
            tid = conn.get("id")
            other = kept.get(tid) if isinstance(tid, int) else None
            if other is None or tid == nid:
                continue
            # quest rewards are free, unconnected: never draw a line to them
            if node.get("isQuestReward") or other.get("isQuestReward"):
                continue
            if node.get("ascendancyName") != other.get("ascendancyName"):
                continue
            pair = (min(nid, tid), max(nid, tid))
            if pair in seen:
                continue
            seen.add(pair)
            r = _arc(node, other, int(conn.get("orbit", 0)), radii, angles)
            edges.append([nid, tid] if r is None else [nid, tid, r])

    def bounds(pts: list[tuple[float, float]]) -> list[int]:
        if not pts:
            return [0, 0, 0, 0]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return [round(min(xs)), round(min(ys)), round(max(xs)), round(max(ys))]

    return {
        "v": version,
        "bounds": bounds(main_pts),
        "nodes": nodes,
        "ascs": [
            {"name": n, "bounds": bounds(asc_pts[n]), "classes": asc_classes.get(n, [])}
            for n in asc_names
        ],
        "edges": edges,
        "starts": starts,
        "classes": classes,
    }


def tree_path(version: str, directory: Path | None = None) -> Path:
    return (directory or TREE_DIR) / f"{version}.json"


@functools.lru_cache(maxsize=8)
def _load_cached(path_str: str, _version: tuple[int, int]) -> dict[str, Any] | None:
    try:
        data = json.loads(Path(path_str).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and "nodes" in data else None


def load_compact(version: str, directory: Path | None = None) -> dict[str, Any] | None:
    """The bundled compact tree for a version ("0_5"), or None if unknown/unreadable.

    Parsed once per (file, mtime, size): the ~550 KB JSON is not re-read per page request, and
    a rewritten file (``poe2gp tree``, tests) is picked up. The returned dict is shared: treat
    it as read-only.
    """
    if not valid_version(version):
        return None
    path = tree_path(version, directory)
    try:
        st = path.stat()
    except OSError:
        return None
    return _load_cached(str(path), (st.st_mtime_ns, st.st_size))


def compact_rev(version: str) -> int:
    """Cache-buster for /static/tree/<version>.json: the bundled file's mtime (0 if absent)."""
    if not valid_version(version):
        return 0
    try:
        return int(tree_path(version).stat().st_mtime)
    except OSError:
        return 0


def save_compact(compact: dict[str, Any], version: str, directory: Path | None = None) -> Path:
    path = tree_path(version, directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    path.write_text(text + "\n", encoding="utf-8")
    return path


def fetch_tree(client: httpx.Client, version: str) -> dict[str, Any]:
    """Download one version's tree.json (size-capped) and return the parsed raw dict."""
    if not valid_version(version):
        raise TreeError(f"bad version {version!r} (expected like 0_5)")
    url = RAW_URL.format(version=version)
    chunks: list[bytes] = []
    total = 0
    try:
        with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                raise TreeError(f"{url} returned HTTP {resp.status_code}")
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise TreeError(f"{url} is larger than {MAX_DOWNLOAD_BYTES} bytes")
                chunks.append(chunk)
    except httpx.HTTPError as exc:
        raise TreeError(f"download failed: {exc}") from exc
    try:
        raw = json.loads(b"".join(chunks))
    except ValueError as exc:
        raise TreeError(f"{url} is not JSON") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("nodes"), dict):
        raise TreeError(f"{url} is not a passive tree")
    return raw


def allocated_notables(compact: dict[str, Any], node_ids: Any) -> list[dict[str, Any]]:
    """Allocated keystones and notables (keystones first) for the template's no-JS list."""
    wanted = {int(i) for i in node_ids if str(i).strip().lstrip("-").isdigit()}
    rows = [n for n in compact["nodes"] if n[0] in wanted and n[3] in (T_NOTABLE, T_KEYSTONE)]
    rows.sort(key=lambda n: (n[3] != T_KEYSTONE, n[4]))
    return [{"name": n[4], "keystone": n[3] == T_KEYSTONE, "stats": n[5]} for n in rows]
