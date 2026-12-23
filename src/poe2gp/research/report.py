"""Stage 7: plain-Markdown run report (stored in research_runs.report_md) + minimal HTML."""

from __future__ import annotations

import html
import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from poe2gp import kb
from poe2gp.links import item_trade_url, ninja_builds_url, ninja_league_url, poe2db_url
from poe2gp.research import score as score_mod
from poe2gp.research.cluster import variants
from poe2gp.research.score import kind_weight

TOP_SOURCES = 2
TOP_VARIANTS = 5
QUOTE_SHOW = 220
MAX_METHODS = 25
MAX_BUILDS = 25
MAX_FACTS = 40
EMERGING_TREND = 2.0
EMERGING_SOURCES = 2
GROUP_MIN = 0.2  # below this group_score an entity is "solo or unclear"
GROUP_FLOOR = 0.25  # rank key = confidence * (GROUP_FLOOR + (1 - GROUP_FLOOR) * group_score)
LEGACY_TIME_MACHINE = ("week-1", "week-4")
LEGACY_TOP_BUILDS = 3
_FACT_ORDER = {"verified": 0, "unverified": 1, "contradicted": 2}


def _flat(text: str | None, limit: int | None = None) -> str:
    """One-line untrusted text. Brackets are neutralized so no field can smuggle a Markdown
    link (the HTML renderer linkifies `[x](https://...)`; only our own source links may)."""
    out = " ".join((text or "").split()).replace("[", "(").replace("]", ")")
    return out[:limit] + "…" if limit and len(out) > limit else out


def _label(text: str | None) -> str:
    return _flat(text) or "(untitled)"


def _day(ts: str | None) -> str:
    return (ts or "")[:10] or "?"


@dataclass
class _Ctx:
    conn: sqlite3.Connection
    league: sqlite3.Row
    new_ids: dict[str, set[int]] = field(default_factory=dict)
    updated_ids: dict[str, set[int]] = field(default_factory=dict)
    builds: dict[int, dict[str, Any]] = field(default_factory=dict)

    @property
    def ninja(self) -> str | None:
        return self.league["ninja_url"] or None

    @property
    def trade(self) -> str | None:
        return self.league["trade_id"] or None

    def tag(self, entity_type: str, entity_id: int) -> str:
        if entity_id in self.new_ids.get(entity_type, ()):
            return " [new]"
        if entity_id in self.updated_ids.get(entity_type, ()):
            return " [updated]"
        return ""

    def build(self, build_id: int) -> dict[str, Any] | None:
        if build_id not in self.builds:
            row = kb.get_build(self.conn, build_id)
            if row is not None:
                self.builds[build_id] = row
        return self.builds.get(build_id)


def _top_sources(conn: sqlite3.Connection, entity_type: str, entity_id: int) -> list[str]:
    claims = kb.claims_for(conn, entity_type, entity_id)
    claims.sort(
        key=lambda c: (
            -float(c["quote_verified"]),
            -kind_weight(c["source_kind"]),
            c["published_at"] or "",
        ),
    )
    lines: list[str] = []
    seen: set[int] = set()
    for c in claims:
        if c["source_id"] in seen:
            continue
        seen.add(c["source_id"])
        tag = {1.0: "verified", 0.5: "source blocked"}.get(float(c["quote_verified"]), "unverified")
        quote = _flat(c["quote"], QUOTE_SHOW)
        lines.append(
            f"  - [{_label(c['title'])}]({c['url']}) ({c['source_kind']}, {tag})"
            + (f': "{quote}"' if quote else "")
        )
        if len(seen) >= TOP_SOURCES:
            break
    return lines


def _build_ninja(ctx: _Ctx, b: dict[str, Any], timemachine: str | None = None) -> str | None:
    if not ctx.ninja:
        return None
    uniques = [i["item_name"] for i in b["items"] if i["kind"] == "unique"]
    return ninja_builds_url(
        ctx.ninja,
        cls=b["ascendancy"] or b["class_name"],
        skills=[s["skill_name"] for s in b["skills"]],
        items=uniques,
        timemachine=timemachine,
    )


def _rank_key(e: dict[str, Any]) -> float:
    return float(e["confidence"]) * (GROUP_FLOOR + (1 - GROUP_FLOOR) * float(e["group_score"]))


def _all_unverified(conn: sqlite3.Connection, entity_type: str, e: dict[str, Any]) -> bool:
    """Researched entity whose every claim has an unverifiable quote."""
    if e["created_by"] != "research":
        return False
    row = conn.execute(
        "SELECT COUNT(*) AS n, MAX(quote_verified) AS best FROM claims "
        "WHERE entity_type = ? AND entity_id = ?",
        (entity_type, e["id"]),
    ).fetchone()
    return bool(row["n"]) and float(row["best"] or 0.0) < 0.25


def _all_before_league(conn: sqlite3.Connection, entity_type: str, e: dict[str, Any]) -> bool:
    """Entity with at least one claim, all published before the league started (or with a
    nerfed/outdated stance, which supports nothing either)."""
    row = conn.execute(
        "SELECT COUNT(*) AS n, SUM(COALESCE(json_extract(data_json, '$.before_league'), 0) != 0 "
        "OR lower(trim(COALESCE(json_extract(data_json, '$.stance'), ''))) "
        "IN ('nerfed', 'outdated')) AS b "
        "FROM claims WHERE entity_type = ? AND entity_id = ?",
        (entity_type, e["id"]),
    ).fetchone()
    n = int(row["n"] or 0)
    b = float(row["b"] or 0.0)
    return n > 0 and b == n


def _partition(
    conn: sqlite3.Connection, entity_type: str, entities: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """(top by group-weighted confidence, solo/unclear, low evidence)."""
    top: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    low: list[dict[str, Any]] = []
    for e in entities:
        if _all_before_league(conn, entity_type, e):
            low.append(e)
        elif _all_unverified(conn, entity_type, e):
            low.append(e)
        elif float(e["group_score"]) < GROUP_MIN:
            other.append(e)
        else:
            top.append(e)
    top.sort(key=_rank_key, reverse=True)
    return top, other, low


def _one_source(conn: sqlite3.Connection, entity_type: str, entity_id: int) -> str:
    claims = kb.claims_for(conn, entity_type, entity_id)
    if not claims:
        return ""
    claims.sort(key=lambda c: (-float(c["quote_verified"]), -kind_weight(c["source_kind"])))
    return f" - [{_label(claims[0]['title'])}]({claims[0]['url']})"


def _variants_line(conn: sqlite3.Connection, entity_type: str, entity_id: int, own: str) -> str:
    """'- Variants: name (n), ...' when the cluster has more than one distinct name."""
    names = variants(conn, entity_type, entity_id)
    if len(names) < 2 and not (names and names[0][0].lower() != own.lower()):
        return ""
    shown = ", ".join(f"{_flat(n, 80)} ({c})" for n, c in names[:TOP_VARIANTS])
    more = f", +{len(names) - TOP_VARIANTS} more" if len(names) > TOP_VARIANTS else ""
    return f"- Variants: {shown}{more}"


def _method_block(ctx: _Ctx, rank: int, mid: int) -> list[str]:
    m = kb.get_method(ctx.conn, mid)
    if m is None:
        return []
    lines = [
        f"### {rank}. {_flat(m['name'])} (confidence {m['confidence']:.2f}, "
        f"group {m['group_score']:.2f}, {m['status']}, "
        f"first seen {_day(m['first_seen_at'])}){ctx.tag('method', mid)}"
    ]
    variant_line = _variants_line(ctx.conn, "method", mid, m["name"])
    if variant_line:
        lines.append(variant_line)
    if m["party_size_min"] or m["party_size_max"]:
        lines.append(f"- Party size: {m['party_size_min'] or '?'}-{m['party_size_max'] or '?'}")
    for r in m["roles"]:
        text = f"- Role: {r['role']} x{r['count']}"
        if r["build_hint"]:
            text += f" ({_flat(r['build_hint'])})"
        build = ctx.build(r["build_id"]) if r["build_id"] else None
        if build is not None:
            text += f", build: {_flat(build['name'])}"
        url = _build_ninja(ctx, build) if build is not None else None
        if url is None and ctx.ninja:
            url = ninja_league_url(ctx.ninja)
        if url:
            text += f" - [find players on poe.ninja]({url})"
        lines.append(text)
    if m["mechanics"]:
        lines.append(f"- Mechanics: {', '.join(_flat(x) for x in m['mechanics'])}")
    if m["atlas_setup"]:
        lines.append(f"- Atlas setup: {_flat(m['atlas_setup'], 300)}")
    if m["profit_claim"]:
        lines.append(f"- Profit claim: {_flat(m['profit_claim'], 200)}")
    lines.append("- Sources:")
    lines += _top_sources(ctx.conn, "method", mid)
    return lines + [""]


def _build_block(ctx: _Ctx, rank: int, bid: int, time_machine: bool) -> list[str]:
    b = ctx.build(bid)
    if b is None:
        return []
    lines = [
        f"### {rank}. {_flat(b['name'])} (confidence {b['confidence']:.2f}, "
        f"group {b['group_score']:.2f}, {b['status']}, "
        f"first seen {_day(b['first_seen_at'])}){ctx.tag('build', bid)}",
        f"- Role: {b['role']}"
        + (f" | {_flat(b['class_name'])}" if b["class_name"] else "")
        + (f" / {_flat(b['ascendancy'])}" if b["ascendancy"] else ""),
    ]
    variant_line = _variants_line(ctx.conn, "build", bid, b["name"])
    if variant_line:
        lines.append(variant_line)
    if b["skills"]:
        lines.append(f"- Key skills: {', '.join(_flat(s['skill_name']) for s in b['skills'])}")
    if b["items"]:
        lines.append("- Key items:")
        for i in b["items"]:
            name = _label(i["item_name"])
            parts = [f"[poe2db]({poe2db_url(i['item_name'])})"]
            if ctx.trade:
                trade = item_trade_url(
                    ctx.trade, i["item_name"], kind=i["kind"], base_type=i["base_type"]
                )
                parts.insert(0, f"[trade]({trade})")
            lines.append(f"  - {name}: " + ", ".join(parts))
    url = _build_ninja(ctx, b)
    if url:
        lines.append(f"- [Find players on poe.ninja]({url})")
    if time_machine and ctx.ninja:
        links = ", ".join(f"[{w}]({_build_ninja(ctx, b, w)})" for w in LEGACY_TIME_MACHINE)
        lines.append(f"- poe.ninja time machine: {links}")
    lines.append("- Sources:")
    lines += _top_sources(ctx.conn, "build", bid)
    return lines + [""]


def _fact_block(ctx: _Ctx, f: sqlite3.Row) -> list[str]:
    lines = [
        f"### {_flat(f['topic'])} ({f['status']}, confidence {f['confidence']:.2f})"
        f"{ctx.tag('mechanic', f['id'])}",
        f"- {_flat(f['statement'], 400)}",
        "- Sources:",
    ]
    lines += _top_sources(ctx.conn, "mechanic", int(f["id"]))
    return lines + [""]


def build_report_md(conn: sqlite3.Connection, run_id: int) -> str:
    run = conn.execute(
        "SELECT r.*, l.name AS league_name FROM research_runs r "
        "JOIN leagues l ON l.id = r.league_id WHERE r.id = ?",
        (run_id,),
    ).fetchone()
    if run is None:
        raise ValueError(f"run {run_id} not found")
    league = conn.execute("SELECT * FROM leagues WHERE id = ?", (run["league_id"],)).fetchone()
    st: dict[str, Any] = json.loads(run["stats_json"] or "{}")
    ctx = _Ctx(
        conn,
        league,
        {t: set(ids) for t, ids in st.get("new_ids", {}).items()},
        {t: set(ids) for t, ids in st.get("updated_ids", {}).items()},
    )
    lid = int(league["id"])

    lines = [
        f"# Research run #{run_id}: {run['league_name']}",
        "",
        f"- Status: {run['status']} (mode {run['mode']}, backend {run['backend']}, "
        f"trigger {run['trigger']})",
        f"- Started: {run['started_at'] or '-'}  Finished: {run['finished_at'] or '-'}",
        "",
    ]

    seeds: list[str] = json.loads(run["seed_urls_json"] or "[]")
    if seeds:
        lines += ["## Links researched", ""]
        lines += [f"- {url}" for url in seeds]
        lines.append("")

    methods, other_methods, low_methods = _partition(conn, "method", kb.list_methods(conn, lid))
    builds, other_builds, low_builds = _partition(conn, "build", kb.list_builds(conn, lid))
    methods, builds = methods[:MAX_METHODS], builds[:MAX_BUILDS]
    if methods:
        lines += ["## Top group-play methods (ranked by confidence x group focus)", ""]
        for i, m in enumerate(methods, 1):
            lines += _method_block(ctx, i, int(m["id"]))

    if builds:
        lines += ["## Builds", ""]
        legacy = league["status"] == "legacy"
        for i, b in enumerate(builds, 1):
            lines += _build_block(ctx, i, int(b["id"]), legacy and i <= LEGACY_TOP_BUILDS)

    facts = sorted(
        kb.list_facts(conn, lid),
        key=lambda f: (_FACT_ORDER.get(f["status"], 3), -float(f["confidence"]), f["topic"]),
    )[:MAX_FACTS]
    if facts:
        lines += ["## Mechanics", ""]
        for f in facts:
            lines += _fact_block(ctx, f)

    # spec 4.9: trend >= 2 AND >= 2 distinct verified sources in 72 h, judged over every entity
    # (before the top-N cut and the solo/low-evidence split)
    recent = score_mod.recent_verified_sources(
        conn, lid, now=score_mod.parse_ts(run["finished_at"])
    )
    emerging = sorted(
        (
            (float(e["trend_score"]), kind, e, recent.get((kind, int(e["id"])), 0))
            for kind, rows in (
                ("method", kb.list_methods(conn, lid)),
                ("build", kb.list_builds(conn, lid)),
            )
            for e in rows
            if e["status"] != "rejected"
            and float(e["trend_score"]) >= EMERGING_TREND
            and recent.get((kind, int(e["id"])), 0) >= EMERGING_SOURCES
        ),
        key=lambda t: -t[0],
    )
    if emerging:
        lines += [
            f"## Emerging (trend >= {EMERGING_TREND:g}, >= {EMERGING_SOURCES} verified sources "
            "in 72 h)",
            "",
        ]
        for trend, kind, e, n_sources in emerging:
            lines.append(
                f"- {kind}: {_flat(e['name'])} - trend {trend:.1f}, {n_sources} sources in 72 h, "
                f"confidence {float(e['confidence']):.2f}"
            )
        lines.append("")

    others = [("method", e) for e in other_methods] + [("build", e) for e in other_builds]
    if others:
        lines += ["## Other methods/builds (solo or unclear)", ""]
        for kind, e in others:
            lines.append(
                f"- {kind}: {_flat(e['name'])} (confidence {float(e['confidence']):.2f}, "
                f"group {float(e['group_score']):.2f})" + _one_source(conn, kind, int(e["id"]))
            )
        lines.append("")
    lows = [("method", e) for e in low_methods] + [("build", e) for e in low_builds]
    if lows:
        lines += [
            "## Low evidence or older content (no verified quote, or published before this league)",
            "",
        ]
        for kind, e in lows:
            lines.append(f"- {kind}: {_flat(e['name'])}" + _one_source(conn, kind, int(e["id"])))
        lines.append("")

    lines += [
        "## Run stats",
        "",
        f"- Queries: {st.get('queries', 0)}; search results: {st.get('results', 0)} "
        f"({st.get('unique_urls', 0)} unique URLs)",
        f"- Fetched: {st.get('fetched', 0)} (blocked {st.get('blocked', 0)}, snippet-only "
        f"{st.get('snippets', 0)}, unchanged since an earlier run {st.get('unchanged', 0)})",
    ]
    yt: dict[str, Any] = st.get("youtube_pass") or {}
    if yt:
        lines.append(
            f"- YouTube pass: {yt.get('queries', 0)} queries, {yt.get('fetched', 0)} fetched, "
            f"{yt.get('relevant', 0)} relevant, {yt.get('items', 0)} items"
        )
    lines += [
        f"- Relevant documents: {st.get('docs_relevant', 0)}; "
        f"extracted items: {st.get('items', 0)}",
        f"- Entities: {st.get('new_entities', 0)} new, {st.get('updated_entities', 0)} updated",
        f"- LLM calls: {st.get('llm_calls', 0)}; Claude/agent sessions: "
        f"{st.get('claude_sessions', 0)}; cost: ${float(st.get('cost_usd', 0.0)):.2f}",
        "",
    ]
    blocked: dict[str, int] = st.get("blocked_hosts", {})
    if blocked:
        lines += ["## Blocked hosts", ""]
        lines += [f"- {host}: {n}" for host, n in sorted(blocked.items(), key=lambda x: -x[1])]
        lines.append("")
    errors: list[str] = st.get("error_messages", [])
    if run["error"]:
        errors = [run["error"], *errors]
    if errors:
        lines += [f"## Errors ({len(errors)})", ""]
        lines += [f"- {_flat(e, 300)}" for e in errors]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# --- minimal HTML ---------------------------------------------------------------------

_LINK = re.compile(r"\[([^\]]*)\]\((https?://[^\s)]+)\)")
_CSS = (
    "body{font:15px/1.5 system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem}"
    "h1,h2,h3{line-height:1.2}li{margin:.15rem 0}code,td,th{font-size:.9em}"
    "table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:.2rem .5rem}"
    "a{color:#06c}"
)


def _inline(text: str) -> str:
    escaped = html.escape(text, quote=True)
    # links are only made clickable for http(s) targets, after everything else is escaped
    return _LINK.sub(
        lambda m: f'<a href="{m.group(2)}" rel="noopener nofollow">{m.group(1)}</a>', escaped
    )


def markdown_to_html(md: str, title: str = "poe2gp report") -> str:
    """Convert the report's Markdown subset (headings, nested bullets, tables, links) to HTML.

    All text is HTML-escaped first; only http(s) links become anchors.
    """
    out: list[str] = []
    depth = 0
    in_table = False

    def close_lists(to: int = 0) -> None:
        nonlocal depth
        while depth > to:
            out.append("</ul>")
            depth -= 1

    def close_table() -> None:
        nonlocal in_table
        if in_table:
            out.append("</table>")
            in_table = False

    for raw in md.splitlines():
        line = raw.rstrip()
        if not line.strip():
            close_lists()
            close_table()
            continue
        if line.startswith("|"):
            close_lists()
            cells = [c.strip() for c in line.strip("|").split("|")]
            if all(set(c) <= {"-", ":"} and c for c in cells):
                continue
            if not in_table:
                out.append("<table>")
                in_table = True
                tag = "th"
            else:
                tag = "td"
            out.append("<tr>" + "".join(f"<{tag}>{_inline(c)}</{tag}>" for c in cells) + "</tr>")
            continue
        close_table()
        heading = re.match(r"^(#{1,3}) (.*)$", line)
        if heading:
            close_lists()
            n = len(heading.group(1))
            out.append(f"<h{n}>{_inline(heading.group(2))}</h{n}>")
            continue
        bullet = re.match(r"^(\s*)- (.*)$", line)
        if bullet:
            want = len(bullet.group(1)) // 2 + 1
            while depth < want:
                out.append("<ul>")
                depth += 1
            close_lists(want)
            out.append(f"<li>{_inline(bullet.group(2))}</li>")
            continue
        close_lists()
        out.append(f"<p>{_inline(line)}</p>")
    close_lists()
    close_table()
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        f"<title>{html.escape(title)}</title><style>{_CSS}</style></head><body>\n"
        + "\n".join(out)
        + "\n</body></html>\n"
    )


def build_report_html(conn: sqlite3.Connection, run_id: int) -> str:
    return markdown_to_html(build_report_md(conn, run_id), f"Research run #{run_id}")
