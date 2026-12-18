"""poe2gp command line: serve, leagues sync, seed, research, report, backtest."""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from poe2gp import db, kb, leagues
from poe2gp.config import ConfigError, Settings, load_settings
from poe2gp.research.pipeline import (
    Deps,
    LeagueNotFound,
    RunInProgress,
    execute_run,
    start_run,
)

logger = logging.getLogger(__name__)

BACKENDS = ("local", "hermes", "claude-code")
MODES = ("normal", "backtest")
# stages whose info events are echoed live; warnings/errors are always shown
_LIVE_STAGES = frozenset({"plan", "search", "rank", "extract", "score", "report", "run", "gear"})

DepsFactory = Callable[[Settings, str], Deps]
ClientFactory = Callable[[Settings], httpx.Client]


def _out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def _err(text: str) -> None:
    sys.stderr.write(text + "\n")


def _write(path: str | None, text: str, what: str) -> None:
    if path:
        Path(path).write_text(text, encoding="utf-8")
        _out(f"{what} written to {path}")


_INVITE_CODE_RE = re.compile(r"/(invite|reset)/[^/\s?&\"']*")


def _redact_invite_codes(value: str) -> str:
    """Redact /invite/<code> and /reset/<token> anywhere in the string (paths and full URLs)."""
    return _INVITE_CODE_RE.sub(lambda m: f"/{m.group(1)}/<redacted>", value)


class InviteRedactingFilter(logging.Filter):
    """Redact invite codes and reset tokens from uvicorn access-log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not isinstance(record.args, tuple):
            return True  # no positional args (None) or a mapping: nothing to redact
        args = list(record.args)
        if isinstance(record.msg, str):
            record.msg = _redact_invite_codes(record.msg)
        for i, arg in enumerate(args):
            if isinstance(arg, str):
                args[i] = _redact_invite_codes(arg)
        record.args = tuple(args)
        return True


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="poe2gp")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="Run the web server")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    lg = sub.add_parser("leagues", help="League maintenance")
    lg_sub = lg.add_subparsers(dest="leagues_command")
    lg_sub.add_parser("sync", help="Sync leagues from poe.ninja + trade2 and seed upcoming")

    sub.add_parser("seed", help="Load the bundled Forbidden Rites seed data")

    rs = sub.add_parser("research", help="Run the research pipeline for a league")
    rs.add_argument("--league", required=True, help="league slug, e.g. forbiddenrites")
    rs.add_argument("--mode", choices=MODES, default="normal")
    rs.add_argument("--backend", choices=BACKENDS, default=None, help="default: RESEARCH_BACKEND")
    rs.add_argument("--max-fetches", type=int, default=None)
    rs.add_argument("--max-queries", type=int, default=None)
    rs.add_argument(
        "--windows",
        default=None,
        metavar="week-1,week-2,week-4",
        help="backtest mode: date windows to target; --max-fetches/--max-queries and the agent "
        "sessions are split across them by weight (default week-1,week-2,week-4)",
    )
    rs.add_argument(
        "--reprocess",
        action="store_true",
        help="re-extract documents even if their content is unchanged since an earlier run",
    )
    rs.add_argument("--report", metavar="PATH", help="write the Markdown report here")
    rs.add_argument("--html", metavar="PATH", help="also write a standalone HTML report")

    gr = sub.add_parser("gear", help="Find PoBs / build guides and fill build gear for a league")
    gr.add_argument("--league", required=True)
    gr.add_argument(
        "--build", type=int, action="append", default=None, metavar="ID",
        help="only this build id (repeatable; ignores the 24 h recheck window)",
    )  # fmt: skip

    rp = sub.add_parser("report", help="Re-render the report of a stored run")
    rp.add_argument("--run", type=int, required=True, help="research run id")
    rp.add_argument("--out", metavar="PATH", help="write Markdown here (default: stdout)")
    rp.add_argument("--html", metavar="PATH", help="write a standalone HTML report")

    bt = sub.add_parser("backtest", help="How early could each method/build have been known?")
    bt.add_argument("--league", required=True)
    bt.add_argument("--out", metavar="PATH", help="write Markdown here (default: stdout)")

    wk = sub.add_parser("worker", help="Run agent research jobs claimed from a poe2gp site")
    wk.add_argument("--site", default=None, help="site URL (default: POE2GP_SITE_URL)")
    wk.add_argument("--once", action="store_true", help="claim at most one run, then exit")

    rc = sub.add_parser(
        "recluster", help="Merge a league's near-duplicate entities into archetypes"
    )
    rc.add_argument("--league", required=True)
    rc.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    rc.add_argument("--no-llm", action="store_true", help="keyword matching only (default)")
    rc.add_argument(
        "--llm",
        action="store_true",
        help="also ask Qwen to classify unmatched entities (experimental)",
    )
    rc.add_argument("--max-llm-calls", type=int, default=150, help="Qwen classification budget")

    gl = sub.add_parser("glossary", help="Refresh the CN→EN name glossary from poe2db.tw")
    gl_sub = gl.add_subparsers(dest="glossary_command")
    gl_refresh = gl_sub.add_parser("refresh", help="Re-scrape poe2db.tw and save the glossary")
    gl_refresh.add_argument(
        "--out", metavar="PATH", help="where to save (default: bundled seed file)"
    )
    gl_refresh.add_argument(
        "--force", action="store_true", help="save even if far fewer entries than before"
    )

    ct = sub.add_parser(
        "catalog", help="Refresh the item/tablet/map catalog from poe2db and the wiki"
    )
    ct_sub = ct.add_subparsers(dest="catalog_command")
    ct_refresh = ct_sub.add_parser(
        "refresh", help="Re-scrape the source pages and save the catalog"
    )
    ct_refresh.add_argument(
        "--out", metavar="PATH", help="where to save (default: bundled seed file)"
    )
    ct_refresh.add_argument(
        "--force",
        action="store_true",
        help="save even if a kind is empty or far smaller than before",
    )

    cdta = sub.add_parser(
        "craft-data", help="Rebuild the craft planner dataset from RePoE and poe2db"
    )
    cdta_sub = cdta.add_subparsers(dest="craft_data_command")
    cdta_refresh = cdta_sub.add_parser(
        "refresh", help="Download mods/bases and the essence pages, save the seed file"
    )
    cdta_refresh.add_argument(
        "--out", metavar="PATH", help="where to save (default: bundled seed file)"
    )
    cdta_refresh.add_argument(
        "--force",
        action="store_true",
        help="save even if a page failed or the counts are far smaller than before",
    )

    tr = sub.add_parser("tree", help="Passive tree data (Path of Building PoE2, MIT)")
    tr_sub = tr.add_subparsers(dest="tree_command")
    tr_fetch = tr_sub.add_parser("fetch", help="Download a tree version and write the compact file")
    tr_fetch.add_argument("--version", required=True, help="tree version, like 0_5")
    tr_fetch.add_argument("--out", metavar="DIR", help="target directory (default: static/tree)")

    sub.add_parser(
        "tidy-setup",
        help="Re-classify method setup items (waystone tiers out of map types)",
    )
    sub.add_parser(
        "tidy-methods",
        help="Canonicalise method mechanics, move sentence facts to key facts, reject memes",
    )

    ec = sub.add_parser(
        "evidence-cleanup",
        help="Back up the DB, classify skill origins, delete research PoB artefacts, "
        "normalise class/ascendancy, rescore",
        description=(
            "Per league: classify build_skills origins (one time; later runs skip it unless "
            "--reclassify), delete the research-PoB artefacts of unlocked builds, normalise "
            "their class/ascendancy values and rescore. "
            "Runs for ONE league (--league, default: the top league) unless --all-leagues."
        ),
    )
    _add_league_scope(ec)
    ec.add_argument("--dry-run", action="store_true", help="roll back all DB changes")
    ec.add_argument(
        "--regear", action="store_true", help="rerun the gear pass for the league afterwards"
    )
    ec.add_argument(
        "--reclassify",
        action="store_true",
        help="redo the skill origin classification even if this league was classified before",
    )

    sb = sub.add_parser(
        "stance-backfill",
        help="Classify stance of claims that have none",
        description=(
            "Per league: ask the local LLM for the stance of stance-less build/method claims, "
            "store it and rescore. Runs for ONE league (--league, default: the top league) "
            "unless --all-leagues."
        ),
    )
    _add_league_scope(sb)
    sb.add_argument("--dry-run", action="store_true", help="classify, but store nothing")

    pb = sub.add_parser(
        "participation-backfill",
        help="Classify party/service of farm methods that have no participation",
        description=(
            "Per league: ask the local LLM to classify methods with NULL participation "
            "(name + summary + claim quotes, spec §2 rule) and store the decision. Locked "
            "methods and already-set values are skipped. Runs for ONE league (--league, "
            "default: the top league) unless --all."
        ),
    )
    pgroup = pb.add_mutually_exclusive_group()
    pgroup.add_argument("--league", default=None, help="league slug (default: the top league)")
    pgroup.add_argument("--all", action="store_true", help="run for every league")
    pb.add_argument("--dry-run", action="store_true", help="classify, but store nothing")
    return parser


def _add_league_scope(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--league", default=None, help="league slug (default: the top league)")
    group.add_argument("--all-leagues", action="store_true", help="run for every league")


def _settings(settings: Settings | None) -> Settings:
    if settings is not None:
        return settings
    env = dict(os.environ)
    env.setdefault("POE2GP_SECRET_KEY", "cli-unused")  # only the web app needs a real key
    return load_settings(env)


def _open_db(settings: Settings) -> sqlite3.Connection:
    db.init_db(settings)
    return db.connect(settings.db_path)


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    deps_factory: DepsFactory | None = None,
    client_factory: ClientFactory | None = None,
    llm_factory: Callable[[Settings], Any] | None = None,
) -> int:
    """CLI entry. `settings`, `deps_factory`, `client_factory` and `llm_factory` are test hooks."""
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 2
    if args.command == "leagues" and args.leagues_command is None:
        parser.parse_args(["leagues", "--help"])
        return 2

    if args.command == "serve":
        import uvicorn

        from poe2gp.app import create_app

        logging.getLogger("uvicorn.access").addFilter(InviteRedactingFilter())
        logger.info("Starting server on %s:%s", args.host, args.port)
        uvicorn.run(create_app(settings), host=args.host, port=args.port)
        return 0

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    try:
        cfg = _settings(settings)
    except ConfigError as exc:
        _err(f"configuration error: {exc}")
        return 2
    if args.command == "worker":
        return _cmd_worker(cfg, args)
    if args.command == "glossary":
        return _cmd_glossary(cfg, args, client_factory)
    if args.command == "catalog":
        return _cmd_catalog(cfg, args, client_factory)
    if args.command == "craft-data":
        return _cmd_craft_data(cfg, args, client_factory)
    if args.command == "tree":
        return _cmd_tree(cfg, args, client_factory)
    conn = _open_db(cfg)
    try:
        if args.command == "leagues":
            return _cmd_leagues_sync(conn, cfg, client_factory)
        if args.command == "seed":
            return _cmd_seed(conn)
        if args.command == "research":
            return _cmd_research(conn, cfg, args, deps_factory, client_factory)
        if args.command == "gear":
            return _cmd_gear(conn, cfg, args, deps_factory, client_factory)
        if args.command == "report":
            return _cmd_report(conn, args)
        if args.command == "backtest":
            return _cmd_backtest(conn, args)
        if args.command == "recluster":
            return _cmd_recluster(conn, cfg, args, deps_factory, client_factory)
        if args.command == "tidy-setup":
            return _cmd_tidy_setup(conn)
        if args.command == "tidy-methods":
            return _cmd_tidy_methods(conn)
        if args.command == "evidence-cleanup":
            return _cmd_evidence_cleanup(conn, cfg, args, deps_factory, client_factory)
        if args.command == "stance-backfill":
            return _cmd_stance_backfill(conn, cfg, args, client_factory, llm_factory)
        if args.command == "participation-backfill":
            return _cmd_participation_backfill(conn, cfg, args, client_factory, llm_factory)
    finally:
        conn.close()
    parser.print_help()
    return 2


def _cmd_worker(cfg: Settings, args: argparse.Namespace) -> int:
    from poe2gp.worker import WorkerError, run_worker

    site = args.site or cfg.site_url
    if not site:
        _err("worker: pass --site URL or set POE2GP_SITE_URL")
        return 2
    if not cfg.worker_token:
        _err("worker: POE2GP_WORKER_TOKEN is not set")
        return 2
    logging.getLogger().setLevel(logging.INFO)
    try:
        done = run_worker(site, cfg.worker_token, cfg, once=args.once)
    except WorkerError as exc:
        _err(f"worker: {exc}")
        return 1
    _out(f"worker finished; {done} run(s) processed")
    return 0


def _cmd_glossary(cfg: Settings, args: argparse.Namespace, factory: ClientFactory | None) -> int:
    from poe2gp.research.deps import make_web_client
    from poe2gp.research.glossary import (
        BUNDLED_PATH,
        fetch_all_glossaries,
        load_glossary,
        save_glossary,
    )

    if args.glossary_command is None:
        _parser().parse_args(["glossary", "--help"])
        return 2
    out = Path(args.out) if args.out else BUNDLED_PATH
    with (factory or make_web_client)(cfg) as client:
        glossary = fetch_all_glossaries(client)
    current = load_glossary(out)
    if not getattr(args, "force", False) and (
        not glossary or len(glossary) < len(current) // 2
    ):  # poe2db down or its markup changed: never replace a good glossary with a broken one
        _out(
            f"refusing to save {len(glossary)} entries over {len(current)} existing ones"
            " (use --force)"
        )
        return 1
    save_glossary(glossary, out)
    _out(f"glossary saved: {len(glossary)} entries -> {out}")
    return 0


def _cmd_catalog(cfg: Settings, args: argparse.Namespace, factory: ClientFactory | None) -> int:
    from poe2gp.research.catalog import BUNDLED_PATH, fetch_catalog, load_catalog, save_catalog
    from poe2gp.research.deps import make_web_client

    if args.catalog_command is None:
        _parser().parse_args(["catalog", "--help"])
        return 2
    out = Path(args.out) if args.out else BUNDLED_PATH
    failed: list[str] = []
    with (factory or make_web_client)(cfg) as client:
        data = fetch_catalog(client, failed=failed)
    current = load_catalog(out)
    if not args.force:
        if failed:
            # kinds like "base" span many pages: the per-kind guard below cannot see one gone
            names = ", ".join(failed)
            _out(f"refusing to save: {len(failed)} page(s) failed ({names}) (use --force)")
            return 1
        for kind, rows in data.items():
            before = len(current.by_kind(kind))
            if not rows or len(rows) < before // 2:
                # a page was down or its markup changed: never replace a good catalog with it
                _out(
                    f"refusing to save {len(rows)} {kind} entries over {before} existing ones"
                    " (use --force)"
                )
                return 1
    save_catalog(out, data)
    _out("catalog saved: " + ", ".join(f"{k} {len(v)}" for k, v in data.items()) + f" -> {out}")
    return 0


def _cmd_craft_data(cfg: Settings, args: argparse.Namespace, factory: ClientFactory | None) -> int:
    from poe2gp.craft_data import BUNDLED_PATH, fetch_craft_data, load_craft_data, save_craft_data
    from poe2gp.research.deps import make_web_client

    if args.craft_data_command is None:
        _parser().parse_args(["craft-data", "--help"])
        return 2
    out = Path(args.out) if args.out else BUNDLED_PATH
    with (factory or make_web_client)(cfg) as client:
        data, failures, skipped = fetch_craft_data(client)
    current = load_craft_data(out)
    _out(f"{len(skipped)} pages skipped by robots.txt")
    if not args.force:
        if failures:
            _out(f"refusing to save: {len(failures)} page(s) failed ({', '.join(failures)})")
            return 1
        counts = {
            "bases": (len(data["bases"]), len(current.base_index)),
            "mods": (len(data["mods"]), len(current.mods)),
            # flattened effects on both sides: the seed stores them per currency,
            # CraftData flattens them into ``essences``
            "effects": (
                sum(
                    len(v.get("effects") or [])
                    for k in ("essences", "alloys")
                    for v in data[k].values()
                ),
                len(current.essences),
            ),
        }
        for key, (new, before) in counts.items():
            if not new or new < before // 2:
                # a source was down or its markup changed: never replace a good seed with it
                _out(f"refusing to save {new} {key} entries over {before} existing ones")
                return 1
    save_craft_data(out, data)
    size_mb = out.stat().st_size / 1_000_000
    _out(
        f"craft data saved (version {data['version']}): {len(data['bases'])} bases, "
        f"{len(data['mods'])} mods, {len(data['essences'])} essences, "
        f"{len(data['alloys'])} alloys, {len(data['currencies'])} currencies; "
        f"{size_mb:.2f} MB -> {out}"
    )
    return 0


def _cmd_tree(cfg: Settings, args: argparse.Namespace, factory: ClientFactory | None) -> int:
    from poe2gp import tree
    from poe2gp.research.deps import make_web_client

    if args.tree_command is None:
        _parser().parse_args(["tree", "--help"])
        return 2
    try:
        with (factory or make_web_client)(cfg) as client:
            raw = tree.fetch_tree(client, args.version)
        try:
            compact = tree.convert_tree(raw, args.version)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
            raise tree.TreeError(f"unexpected tree data ({type(exc).__name__}: {exc})") from exc
    except tree.TreeError as exc:
        _err(f"tree: {exc}")
        return 1
    if len(compact["nodes"]) < tree.MIN_NODES:
        _err(f"tree: only {len(compact['nodes'])} nodes, not saving")
        return 1
    path = tree.save_compact(compact, args.version, Path(args.out) if args.out else None)
    _out(
        f"tree {args.version} saved: {len(compact['nodes'])} nodes, "
        f"{len(compact['edges'])} edges, {path.stat().st_size // 1024} KB -> {path}"
    )
    return 0


def _client(cfg: Settings, factory: ClientFactory | None) -> httpx.Client:
    from poe2gp.research.deps import make_http_client

    return (factory or make_http_client)(cfg)


def _cmd_leagues_sync(
    conn: sqlite3.Connection, cfg: Settings, factory: ClientFactory | None
) -> int:
    with _client(cfg, factory) as client:
        result = leagues.sync_leagues(conn, client)
    leagues.seed_upcoming(conn)
    if result["error"]:
        _err(f"leagues sync failed: {result['error']}")
        _out("upcoming league seeded (sync itself failed)")
        return 1
    _out(f"leagues sync: {result['added']} added, {result['updated']} updated")
    return 0


def _cmd_seed(conn: sqlite3.Connection) -> int:
    try:
        from poe2gp.seed import load_seed
    except ImportError:
        _err("seed data is not available in this install (poe2gp.seed missing)")
        return 1
    counts = load_seed(conn)
    _out("seed loaded: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    return 0


def _cmd_research(
    conn: sqlite3.Connection,
    cfg: Settings,
    args: argparse.Namespace,
    deps_factory: DepsFactory | None,
    client_factory: ClientFactory | None,
) -> int:
    from poe2gp.research.report import build_report_html, build_report_md

    backend = args.backend or cfg.research_backend
    overrides: dict[str, object] = {"research_backend": backend}
    if args.max_fetches is not None:
        overrides["research_max_fetches"] = args.max_fetches
    if args.max_queries is not None:
        overrides["research_max_queries"] = args.max_queries
    cfg = dataclasses.replace(cfg, **overrides)  # type: ignore[arg-type]

    try:
        run_id = start_run(conn, args.league, mode=args.mode, backend=backend, trigger="cli")
    except LeagueNotFound as exc:
        _err(str(exc))
        return 2
    except RunInProgress as exc:
        _err(str(exc))
        return 3

    def live(stage: str, level: str, message: str) -> None:
        if level == "info" and stage not in _LIVE_STAGES:
            return
        prefix = "" if level == "info" else f"{level.upper()} "
        _out(f"[{stage}] {prefix}{message}")

    _out(f"run #{run_id}: {args.league} ({args.mode}, backend {backend})")
    if deps_factory is not None:
        deps = deps_factory(cfg, backend)
    else:
        from poe2gp.research.deps import build_deps

        deps = build_deps(cfg, backend, _client(cfg, client_factory))
    deps.on_event = live
    deps.reprocess = args.reprocess
    if args.windows:
        deps.windows = tuple(w.strip() for w in args.windows.split(",") if w.strip())
    status = execute_run(conn, run_id, deps, cfg)

    row = conn.execute(
        "SELECT stats_json, error FROM research_runs WHERE id = ?", (run_id,)
    ).fetchone()
    st = json.loads(row["stats_json"] or "{}")
    _out(
        f"run #{run_id} {status}: fetched {st.get('fetched', 0)}, relevant docs "
        f"{st.get('docs_relevant', 0)}, items {st.get('items', 0)}, new entities "
        f"{st.get('new_entities', 0)}, updated {st.get('updated_entities', 0)}"
        + (f"; error: {row['error']}" if row["error"] else "")
    )
    for name, w in (st.get("windows") or {}).items():
        _out(
            f"  {name} {w['from']}..{w['to']}: fetched {w['fetched']}/{w['budget']}, "
            f"candidates {w['candidates']} of {w['results']} results, "
            f"off-window {w['off_window']}, undated {w['undated']}, "
            f"relevant {w['relevant']}, items {w['items']}"
        )
    _write(args.report, build_report_md(conn, run_id), "report")
    if args.html:
        _write(args.html, build_report_html(conn, run_id), "html report")
    return 0 if status in ("done", "budget_exhausted") else 1


def _cmd_gear(
    conn: sqlite3.Connection,
    cfg: Settings,
    args: argparse.Namespace,
    deps_factory: DepsFactory | None,
    client_factory: ClientFactory | None,
) -> int:
    from poe2gp.research.gear import enrich_builds

    league = leagues.get_league(conn, args.league)
    if league is None:
        _err(f"unknown league {args.league!r}")
        return 2

    def live(stage: str, level: str, message: str) -> None:
        if level == "info" and stage not in _LIVE_STAGES:
            return
        prefix = "" if level == "info" else f"{level.upper()} "
        _out(f"[{stage}] {prefix}{message}")

    if deps_factory is not None:
        deps = deps_factory(cfg, "local")
    else:
        from poe2gp.research.deps import build_deps

        deps = build_deps(cfg, "local", _client(cfg, client_factory))
    deps.on_event = live
    try:
        summary = enrich_builds(conn, deps, cfg, int(league["id"]), args.build)
    except RunInProgress as exc:
        _err(str(exc))
        return 3
    _out(
        f"gear run #{summary.run_id} {summary.status}: {summary.builds} builds, "
        f"{summary.pobs_seen} PoB pages ({summary.pobs_matched} matched), {summary.guides} guides, "
        f"{summary.items} items, {summary.skills} skills, {summary.fetched} fetches"
    )
    return 0 if summary.status in ("done", "budget_exhausted") else 1


def _cmd_report(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    from poe2gp.research.report import build_report_html, build_report_md

    try:
        md = build_report_md(conn, args.run)
    except ValueError as exc:
        _err(str(exc))
        return 2
    if args.out:
        _write(args.out, md, "report")
    elif not args.html:
        sys.stdout.write(md)
    if args.html:
        _write(args.html, build_report_html(conn, args.run), "html report")
    return 0


def _cmd_backtest(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    from poe2gp.research.backtest import compute_backtest, render_backtest_md

    league = leagues.get_league(conn, args.league)
    if league is None:
        _err(f"unknown league {args.league!r}")
        return 2
    try:
        rows = compute_backtest(conn, int(league["id"]))
    except ValueError as exc:
        _err(str(exc))
        return 2
    md = render_backtest_md(conn, int(league["id"]), rows)
    if args.out:
        _write(args.out, md, "backtest")
    else:
        sys.stdout.write(md)
    return 0


def _cmd_tidy_setup(conn: sqlite3.Connection) -> int:
    from poe2gp.research.gear import tidy_single_pob_priorities
    from poe2gp.research.merge import classify_setup_item

    with db.transaction(conn):
        changed = kb.tidy_method_items(conn, classify_setup_item)
        demoted = tidy_single_pob_priorities(conn)
    _out(f"{changed} method setup item(s) re-classified")
    _out(f"{demoted} single-PoB build item(s) demoted from core to optional")
    return 0


def _cmd_tidy_methods(conn: sqlite3.Connection) -> int:
    from poe2gp.research.mechanics import tidy_methods

    with db.transaction(conn):
        report = tidy_methods(conn)
    _out(
        f"{report.methods} method(s) checked, {report.methods_changed} changed: "
        f"{report.mechanics_canonicalised} mechanic(s) canonicalised, "
        f"{report.facts_moved} fact(s) moved to key facts, {len(report.rejected)} rejected"
    )
    for mid, name, reason in report.rejected:
        _out(f"  rejected #{mid} {name}: {reason}")
    for mid, name, reason in report.candidates:
        _out(f"  candidate (not rejected) #{mid} {name}: {reason}")
    return 0


def _resolve_league(conn: sqlite3.Connection, slug: str | None):
    """The --league row, else the default league (leagues.default_league); None when unknown."""
    if slug is not None:
        return leagues.get_league(conn, slug)
    return leagues.default_league(conn)


def _cleanup_leagues(conn: sqlite3.Connection, args: argparse.Namespace) -> list[sqlite3.Row]:
    """Leagues a maintenance command runs for: all, the --league one, else the default one."""
    if args.all_leagues:
        return leagues.list_leagues(conn)
    league = _resolve_league(conn, args.league)
    return [league] if league is not None else []


class _DryRun(Exception):
    """Raised as the last statement of a dry-run transaction so it rolls back."""


def _cmd_evidence_cleanup(
    conn: sqlite3.Connection,
    cfg: Settings,
    args: argparse.Namespace,
    deps_factory: DepsFactory | None,
    client_factory: ClientFactory | None,
) -> int:
    from poe2gp.research import cleanup, score

    targets = _cleanup_leagues(conn, args)
    if not targets:
        _err(f"unknown league {args.league!r} and no default league")
        return 2
    if args.dry_run:
        _out("dry run: no backup, changes rolled back")
    else:
        backup = cleanup.backup_database(cfg.db_path)
        _out(f"backup written: {backup}")
    failed = False
    for league in targets:
        league_id = int(league["id"])
        _out(f"== {league['slug']}")
        done: list[Any] = []
        try:
            with db.transaction(conn):
                origins = cleanup.classify_skill_origins(
                    conn, league_id, reclassify=True if args.reclassify else None
                )
                if not origins.skipped:
                    cleanup.mark_origins_done(conn, league_id)
                reset = cleanup.reset_research_pobs(conn, league_id)
                normalized = cleanup.normalize_build_classes(conn, league_id)
                rescored = score.rescore_league(conn, league_id)
                done.extend([origins, reset, normalized, rescored])
                if args.dry_run:
                    raise _DryRun
        except _DryRun:
            pass
        origins, reset, normalized, rescored = done
        _out(origins.render())
        _out(reset.render())
        _out(normalized.render())
        _out(f"{rescored} entity/entities rescored" + (" (rolled back)" if args.dry_run else ""))
        if args.regear and not args.dry_run:
            failed |= not _regear_after_cleanup(conn, cfg, league_id, deps_factory, client_factory)
    return 1 if failed else 0


def _regear_after_cleanup(
    conn: sqlite3.Connection,
    cfg: Settings,
    league_id: int,
    deps_factory: DepsFactory | None,
    client_factory: ClientFactory | None,
) -> bool:
    """`--regear` hook of evidence-cleanup: run the gear pass; False (reported) on failure."""
    from poe2gp.research import gear as gear_mod
    from poe2gp.research.deps import build_deps

    try:
        if deps_factory is not None:
            summary = gear_mod.enrich_builds(conn, deps_factory(cfg, "local"), cfg, league_id)
        else:
            # the HTTP client must stay open for the whole pass (same pattern as `gear`)
            with _client(cfg, client_factory) as client:
                deps = build_deps(cfg, "local", client)
                summary = gear_mod.enrich_builds(conn, deps, cfg, league_id)
    except Exception as exc:  # noqa: BLE001 - reported; the cleanup itself already committed
        _err(f"regear failed: {type(exc).__name__}: {exc}")
        return False
    _out(
        f"regear {summary.status}: {summary.builds} build(s), {summary.pobs_matched} PoB(s) "
        f"matched, {summary.items} item(s), {summary.skills} skill(s)"
    )
    return summary.status in ("done", "budget_exhausted")


def _cmd_stance_backfill(
    conn: sqlite3.Connection,
    cfg: Settings,
    args: argparse.Namespace,
    client_factory: ClientFactory | None,
    llm_factory: Callable[[Settings], Any] | None = None,
) -> int:
    from poe2gp.research import cleanup, score

    targets = _cleanup_leagues(conn, args)
    if not targets:
        _err(f"unknown league {args.league!r} and no default league")
        return 2
    if llm_factory is not None:
        llm = llm_factory(cfg)
    else:
        from poe2gp.research.llm import QwenLlm

        llm = QwenLlm(_client(cfg, client_factory), cfg.qwen_url, cfg.qwen_model)
    classifier = cleanup.llm_stance_classifier(llm)
    for league in targets:
        league_id = int(league["id"])
        _out(f"== {league['slug']}")
        # the LLM batches run outside any transaction: an interrupt leaves the DB untouched
        classification = cleanup.classify_stances(conn, league_id, classifier)
        if args.dry_run:
            counts: dict[str, int] = {}
            for stance in classification.answers.values():
                counts[stance] = counts.get(stance, 0) + 1
            _out(cleanup.result_of(classification, counts).render())
            _out("dry run: nothing stored, nothing rescored")
            continue
        with db.transaction(conn):
            stored = cleanup.apply_stances(conn, classification.answers)
            rescored = score.rescore_league(conn, league_id)
        _out(cleanup.result_of(classification, stored).render())
        _out(f"{rescored} entity/entities rescored")
    return 0


def _cmd_participation_backfill(
    conn: sqlite3.Connection,
    cfg: Settings,
    args: argparse.Namespace,
    client_factory: ClientFactory | None,
    llm_factory: Callable[[Settings], Any] | None = None,
) -> int:
    from poe2gp.research.participation import backfill_participation

    if args.all:
        league_id: int | None = None
    else:
        league = _resolve_league(conn, args.league)
        if league is None:
            _err(f"unknown league {args.league!r} and no default league")
            return 2
        league_id = int(league["id"])
    if llm_factory is not None:
        llm = llm_factory(cfg)
    else:
        from poe2gp.research.llm import QwenLlm

        llm = QwenLlm(_client(cfg, client_factory), cfg.qwen_url, cfg.qwen_model)
    decisions = backfill_participation(conn, llm, league_id, dry_run=args.dry_run)
    if not decisions:
        _out("no methods need a participation decision")
    for decision in decisions:
        _out(f"{decision.method_id}\t{decision.name}\t{decision.participation}\t{decision.reason}")
    if args.dry_run:
        _out("dry run: nothing stored")
    return 0


def _cmd_recluster(
    conn: sqlite3.Connection,
    cfg: Settings,
    args: argparse.Namespace,
    deps_factory: DepsFactory | None,
    client_factory: ClientFactory | None,
) -> int:
    from poe2gp.research.cluster import recluster_league

    league = leagues.get_league(conn, args.league)
    if league is None:
        _err(f"unknown league {args.league!r}")
        return 2
    llm = None
    if args.llm and not args.no_llm and args.max_llm_calls > 0:
        if deps_factory is not None:
            llm = deps_factory(cfg, "local").llm
        else:
            from poe2gp.research.llm import QwenLlm

            llm = QwenLlm(_client(cfg, client_factory), cfg.qwen_url, cfg.qwen_model)
    counts = {
        t: conn.execute(
            f"SELECT COUNT(*) FROM {tbl} WHERE league_id = ?", (league["id"],)
        ).fetchone()[0]
        for t, tbl in (("methods", "farm_methods"), ("builds", "builds"))
    }
    plan = recluster_league(
        conn,
        int(league["id"]),
        llm,
        dry_run=args.dry_run,
        max_llm_calls=args.max_llm_calls,
    )
    _out(plan.render())
    after = {
        t: conn.execute(
            f"SELECT COUNT(*) FROM {tbl} WHERE league_id = ?", (league["id"],)
        ).fetchone()[0]
        for t, tbl in (("methods", "farm_methods"), ("builds", "builds"))
    }
    _out(
        f"{'dry run, nothing changed' if args.dry_run else 'reclustered'}: "
        f"before {counts}, after {after}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
