"""poe2gp command line: serve, leagues sync, seed, research, report, backtest."""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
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

# PoB-PoE2 commit the planner engine is pinned to; must equal `ARG POB_REF` in the Dockerfile.
POB_REF_DEFAULT = "e149e23ace8f0af29a50b385d0703c28b3b74701"
POB_REPO_URL = "https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2"
_POB_REF_RE = re.compile(r"[0-9a-fA-F]{7,40}|[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
_POB_KEEP_ROOT = frozenset({"src", "runtime", "manifest.xml"})
_POB_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".dds", ".dds.zst", ".webp")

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
    rs.add_argument(
        "--url",
        action="append",
        default=None,
        metavar="URL",
        help="research this specific link instead of searching (repeatable, max 10)",
    )
    rs.add_argument("--report", metavar="PATH", help="write the Markdown report here")
    rs.add_argument("--html", metavar="PATH", help="also write a standalone HTML report")

    gr = sub.add_parser("gear", help="Find PoBs / build guides and fill build gear for a league")
    gr.add_argument("--league", required=True)
    gr.add_argument(
        "--build", type=int, action="append", default=None, metavar="ID",
        help="only this build id (repeatable; ignores the 24 h recheck window)",
    )  # fmt: skip

    ch = sub.add_parser("characters", help="Read poe.ninja example characters for a league")
    ch.add_argument("--league", required=True)
    ch.add_argument(
        "--build", type=int, action="append", default=None, metavar="ID",
        help="only this build id (repeatable)",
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

    pob = sub.add_parser("pob", help="Path of Building (PoE2) engine source for the planner")
    pob_sub = pob.add_subparsers(dest="pob_command")
    pob_fetch = pob_sub.add_parser(
        "fetch", help="Install the pinned PoB source (sparse checkout) into the pob dir"
    )
    pob_fetch.add_argument("--ref", default=None, help=f"commit (default: {POB_REF_DEFAULT})")
    pob_fetch.add_argument("--dest", metavar="DIR", help="target directory (default: POB_DIR)")

    _add_planner_parser(sub)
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
    if args.command == "pob":
        return _cmd_pob(cfg, args)
    conn = _open_db(cfg)
    try:
        if args.command == "planner":
            return _cmd_planner(conn, cfg, args)
        if args.command == "leagues":
            return _cmd_leagues_sync(conn, cfg, client_factory)
        if args.command == "seed":
            return _cmd_seed(conn)
        if args.command == "research":
            return _cmd_research(conn, cfg, args, deps_factory, client_factory)
        if args.command == "gear":
            return _cmd_gear(conn, cfg, args, deps_factory, client_factory)
        if args.command == "characters":
            return _cmd_characters(conn, cfg, args, deps_factory, client_factory)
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
            "desecrated": (
                sum(len(v) for v in data["desecrated"].values()),
                sum(len(v) for v in current.desecrated.values()),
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
        f"{len(data['alloys'])} alloys, {len(data['currencies'])} currencies, "
        f"{sum(len(v) for v in data['desecrated'].values())} desecrated; "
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
        run_id = start_run(
            conn,
            args.league,
            mode=args.mode,
            backend=backend,
            trigger="cli",
            seed_urls=tuple(args.url or ()),
        )
    except LeagueNotFound as exc:
        _err(str(exc))
        return 2
    except ValueError as exc:  # invalid seed URLs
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


def _cmd_characters(
    conn: sqlite3.Connection,
    cfg: Settings,
    args: argparse.Namespace,
    deps_factory: DepsFactory | None,
    client_factory: ClientFactory | None,
) -> int:
    from poe2gp.research.characters import character_pass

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
    summary = character_pass(
        conn,
        deps.fetcher,
        int(league["id"]),
        now=deps.clock(),
        build_ids=args.build,
        on_event=lambda _kind, message: _out(f"[characters] {message}"),
    )
    _out(f"characters: {summary}")
    return 0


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


# --------------------------------------------------------------------------- pob fetch


def _run_git(argv: list[str]) -> None:
    """Run one git command (list argv, no shell). Test hook: tests monkeypatch this."""
    subprocess.run(argv, check=True, capture_output=True, text=True, timeout=1800)


def _drop_symlinks(root: Path) -> None:
    """Unlink (never follow) every symlink in the checkout, so cleanup stays inside `root`."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in (*dirnames, *filenames):
            path = Path(dirpath) / name
            if path.is_symlink():
                logger.warning("pob fetch: removing symlink %s from the checkout", path)
                path.unlink()


def _remove_inside(root: Path, path: Path) -> None:
    """Delete a file or directory only if it lives inside `root` (never follows links)."""
    if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
        return
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def _prune_pob_root(root: Path) -> None:
    """Keep only src/, runtime/lua, LICENSE*, manifest.xml; cone mode checks out every root file.

    manifest.xml stays on purpose: Launch.lua reads it, and its presence switches PoB into dev
    mode (no update check), which is what a headless engine wants.
    """
    for entry in root.iterdir():
        if entry.name in _POB_KEEP_ROOT or entry.name.upper().startswith("LICENSE"):
            continue
        _remove_inside(root, entry)
    runtime = root / "runtime"
    if runtime.is_dir():
        for entry in runtime.iterdir():
            if entry.name != "lua":
                _remove_inside(root, entry)


def _strip_pob_tree(root: Path) -> None:
    """Prune the root, drop images and all but the newest two TreeData versions (= Dockerfile)."""
    _drop_symlinks(root)
    real_root = root.resolve()
    _prune_pob_root(root)
    for path in root.rglob("*"):
        if path.is_file() and path.name.lower().endswith(_POB_IMAGE_SUFFIXES):
            if path.resolve().is_relative_to(real_root):
                path.unlink()
    tree_dir = root / "src" / "TreeData"
    if tree_dir.is_dir() and tree_dir.resolve().is_relative_to(real_root):
        versions = sorted(
            tuple(int(n) for n in p.name.split("_"))
            for p in tree_dir.iterdir()
            if p.is_dir() and re.fullmatch(r"\d+_\d+", p.name)
        )
        for major, minor in versions[:-2]:
            shutil.rmtree(tree_dir / f"{major}_{minor}")


def _install_pob(dest: Path, ref: str) -> None:
    """Sparse-clone PoB-PoE2 at `ref` into a temp dir next to `dest`, then swap it in."""
    dest = dest.absolute()
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{dest.name}-new-", dir=dest.parent))
    backup = dest.with_name(f".{dest.name}-old-{os.getpid()}")
    try:
        _run_git(
            [
                "git",
                "clone",
                "-c",
                "core.symlinks=false",
                "--filter=blob:none",
                "--no-checkout",
                POB_REPO_URL,
                str(work),
            ]
        )
        _run_git(["git", "-C", str(work), "sparse-checkout", "init", "--cone"])
        _run_git(["git", "-C", str(work), "sparse-checkout", "set", "src", "runtime/lua"])
        # `ref` passed _POB_REF_RE: it starts alphanumeric, so git cannot read it as an option
        _run_git(["git", "-C", str(work), "checkout", "--detach", ref])
        _strip_pob_tree(work)
        if not (work / "src" / "HeadlessWrapper.lua").is_file():
            raise RuntimeError("checkout has no src/HeadlessWrapper.lua (wrong ref?)")
        (work / "POB_REF").write_text(ref + "\n", encoding="utf-8")
        work.chmod(0o755)  # mkdtemp is 0700; the engine may run as another user
        moved = False
        if dest.exists():
            shutil.rmtree(backup, ignore_errors=True)
            dest.rename(backup)
            moved = True
        try:
            work.rename(dest)
        except OSError:
            if moved:
                backup.rename(dest)  # keep the old install
            raise
        if moved:
            shutil.rmtree(backup, ignore_errors=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _cmd_pob(cfg: Settings, args: argparse.Namespace) -> int:
    if args.pob_command != "fetch":
        _parser().parse_args(["pob", "--help"])
        return 2
    dest = Path(args.dest) if args.dest else cfg.pob_dir
    ref = args.ref or POB_REF_DEFAULT
    if not _POB_REF_RE.fullmatch(ref):
        _err(f"pob fetch: invalid --ref {ref!r} (commit hash, tag or branch name expected)")
        return 2
    try:
        _install_pob(dest, ref)
    except FileNotFoundError as exc:
        _err(f"pob fetch: git not found ({exc}); install git and retry")
        return 1
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip().splitlines()[-3:]
        _err(f"pob fetch: {' '.join(map(str, exc.cmd[:4]))} failed: {' | '.join(detail)}")
        return 1
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        _err(f"pob fetch: {exc}")
        return 1
    _out(f"PoB (PoE2) {ref} installed in {dest}")
    return 0


# --------------------------------------------------------------------------- planner

# Test hooks: tests monkeypatch these (engine without PoB, fetcher without network).
_engine_factory: Callable[[Settings], Any] | None = None
# `planner find`: settings -> (conn, plan) -> FinderEnv (default: default_env_factory)
_finder_env_factory: Callable[[Settings], Any] | None = None


class _CliError(Exception):
    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


@dataclasses.dataclass
class _CliUser:
    """The CLI runs on the server and is trusted: it acts as the plan owner with admin rights."""

    id: int
    is_admin: bool = True


class _PlannerCtx:
    def __init__(self, conn: sqlite3.Connection, cfg: Settings) -> None:
        self.conn = conn
        self.cfg = cfg
        self._engine: Any = None

    def engine(self) -> Any:
        """The PoB engine (created once); exits with a clear message when not installed."""
        if self._engine is None:
            if _engine_factory is not None:
                self._engine = _engine_factory(self.cfg)
            else:
                from poe2gp.pob_engine import get_engine

                self._engine = get_engine(self.cfg.pob_dir)
        if not self._engine.available():
            raise _CliError("PoB engine not installed: run `poe2gp pob fetch`")
        return self._engine

    def close(self) -> None:
        if self._engine is not None:
            close = getattr(self._engine, "close", None)
            if callable(close):
                close()
        from poe2gp.pob_engine import close_default

        close_default()

    def user_for(self, plan_id: int) -> tuple[Any, _CliUser]:

        plan = self.plan(plan_id)
        return plan, _CliUser(id=plan.user_id)

    def plan(self, plan_id: int) -> Any:
        from poe2gp import planner

        try:
            return planner.get_plan(self.conn, plan_id)
        except KeyError:
            raise _CliError(f"plan {plan_id} not found") from None

    def require_current(self, plan: Any) -> None:
        if plan.current_snapshot_id is None:
            raise _CliError(f"plan {plan.id} has no current snapshot (use `planner import`)")


def _add_planner_parser(sub: Any) -> None:
    pl = sub.add_parser("planner", help="Build planner (PoB calculations) for Claude and admins")
    ps = pl.add_subparsers(dest="planner_command")

    p = ps.add_parser("list", help="One line per plan")
    p.add_argument("--league", default=None, help="league slug (default: all leagues)")

    p = ps.add_parser("create", help="Create a plan with a current snapshot")
    p.add_argument("--league", required=True, help="league slug")
    p.add_argument("--owner", required=True, help="username of the plan owner")
    p.add_argument("--title", required=True)
    p.add_argument("--char", default="", help="character name")
    _add_source_args(p, required=True)

    p = ps.add_parser("show", help="Everything about a plan (stats, steps, checks, ...)")
    p.add_argument("plan_id", type=int)
    p.add_argument("--json", action="store_true", help="stable JSON for Claude")

    p = ps.add_parser("goal", help="Set the goal build (snapshot) or the goal text")
    p.add_argument("plan_id", type=int)
    _add_source_args(p, required=True).add_argument("--text", help="set goal_text only")

    p = ps.add_parser("import", help="Import a new current snapshot")
    p.add_argument("plan_id", type=int)
    _add_source_args(p, required=True)

    p = ps.add_parser("steps", help="Set the upgrade steps from a JSON file / set step prices")
    p.add_argument("plan_id", type=int)
    p.add_argument("--from", dest="from_file", default=None, metavar="steps.json")
    p.add_argument("--replace", action="store_true", help="replace all steps (default: append)")
    p.add_argument(
        "--cost-div",
        action="append",
        default=[],
        metavar="POS=DIV",
        help="price in divines of the step at position POS ('none' clears it); repeatable, "
        "applied after --from",
    )

    p = ps.add_parser("target", help="Set or clear the stat targets")
    p.add_argument("plan_id", type=int)
    p.add_argument("--set", dest="targets", action="append", default=[], metavar="'STAT<=VALUE'")
    p.add_argument("--label", action="append", default=[], help="label per --set, in order")
    p.add_argument("--clear", action="store_true")

    p = ps.add_parser("eval", help="Evaluate an item in a slot against the current build")
    p.add_argument("plan_id", type=int)
    p.add_argument("--slot", required=True, help='PoB slot, e.g. "Weapon 2"')
    p.add_argument("--item-file", required=True, metavar="F", help="item text (game or PoB)")
    p.add_argument("--mods-file", metavar="F", help="extra custom mod lines, one per line")
    p.add_argument("--keep-runes", action="store_true")
    p.add_argument("--save-candidate", action="store_true", help="store the result as candidate")

    p = ps.add_parser("carry", help="Link or unlink the carry build of a support plan")
    p.add_argument("plan_id", type=int)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--pobb", metavar="URL", help="pobb.in link of the carry")
    group.add_argument("--code-file", metavar="F", help="file with the carry's PoB export code")
    group.add_argument("--unlink", action="store_true", help="remove the carry link")
    p.add_argument("--label", default="", help="name of the carry build")

    p = ps.add_parser("budget", help="Set the advisor budget in divines")
    p.add_argument("plan_id", type=int)
    p.add_argument("budget", metavar="DIV|none", help="divines, or 'none' for no limit")

    p = ps.add_parser(
        "conditions",
        help="Show or set the PoB config conditions the owner confirms (e.g. companionInPresence)",
    )
    p.add_argument("plan_id", type=int)
    p.add_argument("--confirm", action="append", default=[], metavar="VAR", help="confirm one")
    p.add_argument("--unconfirm", action="append", default=[], metavar="VAR", help="drop one")
    p.add_argument("--clear", action="store_true", help="drop every confirmed condition")
    p.add_argument("--force", action="store_true", help="confirm names PoB does not list")

    p = ps.add_parser("find", help="Run the upgrade advisor now and print its rankings")
    p.add_argument("plan_id", type=int)
    p.add_argument("--json", action="store_true", help="the advisor section as JSON")


def _add_source_args(parser: argparse.ArgumentParser, *, required: bool) -> Any:
    group = parser.add_mutually_exclusive_group(required=required)
    group.add_argument("--pobb", metavar="URL", help="pobb.in link")
    group.add_argument("--code-file", metavar="F", help="file with a PoB export code")
    return group


def _cmd_planner(conn: sqlite3.Connection, cfg: Settings, args: argparse.Namespace) -> int:
    from poe2gp.pob_engine import EngineError, EngineUnavailable
    from poe2gp.web.pob_import_routes import ImportProblem

    handlers = {
        "list": _pl_list,
        "create": _pl_create,
        "show": _pl_show,
        "goal": _pl_goal,
        "import": _pl_import,
        "steps": _pl_steps,
        "target": _pl_target,
        "eval": _pl_eval,
        "carry": _pl_carry,
        "budget": _pl_budget,
        "conditions": _pl_conditions,
        "find": _pl_find,
    }
    handler = handlers.get(args.planner_command or "")
    if handler is None:
        _parser().parse_args(["planner", "--help"])
        return 2
    ctx = _PlannerCtx(conn, cfg)
    try:
        return handler(ctx, args)
    except _CliError as exc:
        _err(f"planner: {exc}")
        return exc.code
    except EngineUnavailable:
        _err("planner: PoB engine not installed: run `poe2gp pob fetch`")
        return 1
    except EngineError as exc:
        _err(f"planner: PoB engine failed: {exc}")
        return 1
    except ImportProblem as exc:
        _err(f"planner: {exc.message}")
        return 2
    except (ValueError, PermissionError) as exc:  # includes EngineInputError, field paths
        _err(f"planner: invalid input: {exc}")
        return 2
    finally:
        ctx.close()


def _read_file(path: str, what: str, *, max_bytes: int | None = None) -> str:
    """Read a regular UTF-8 file (no devices, pipes or directories), at most `max_bytes` big."""
    try:
        file = Path(path)
        if not file.is_file():
            raise _CliError(f"{what} {path} is not a regular file", 2)
        size = file.stat().st_size
        if max_bytes is not None and size > max_bytes:
            raise _CliError(f"{what} {path} is too large ({size} bytes, at most {max_bytes})", 2)
        return file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _CliError(f"cannot read {what} {path}: {exc}", 2) from exc


def _source_code(ctx: _PlannerCtx, args: argparse.Namespace) -> tuple[str, str | None]:
    """(PoB code, pobb.in url or None) from --pobb / --code-file."""
    from poe2gp.pob_engine.types import MAX_CODE_CHARS
    from poe2gp.web.pob_import_routes import code_from_source

    text = (
        args.pobb
        if args.pobb
        else _read_file(args.code_file, "code file", max_bytes=MAX_CODE_CHARS)
    )

    def factory() -> Any:
        from poe2gp.research.deps import make_fetcher

        return make_fetcher(ctx.cfg)

    return code_from_source(text, factory)


def _fmt_stat(value: float | None) -> str:
    if value is None:
        return "immune"
    return f"{value:,.0f}" if abs(value) >= 1000 else f"{value:g}"


def _plan_owner(conn: sqlite3.Connection, user_id: int) -> str:
    row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    return str(row["username"]) if row else f"#{user_id}"


def _plan_league(conn: sqlite3.Connection, league_id: int) -> str:
    row = conn.execute("SELECT slug FROM leagues WHERE id = ?", (league_id,)).fetchone()
    return str(row["slug"]) if row else f"#{league_id}"


def _pl_list(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner

    if args.league:
        league = leagues.get_league(ctx.conn, args.league)
        if league is None:
            raise _CliError(f"unknown league {args.league!r}")
        rows = [league]
    else:
        rows = leagues.list_leagues(ctx.conn)
    count = 0
    for league in rows:
        for plan in planner.list_plans(ctx.conn, int(league["id"])):
            current = planner.get_current(ctx.conn, plan)
            ehp = current.stats.get("TotalEHP") if current else None
            steps = planner.get_steps(ctx.conn, plan.id)
            open_n = sum(1 for s in steps if s.status in planner.OPEN_STEP_STATUSES)
            _out(
                f"#{plan.id} {league['slug']} {_plan_owner(ctx.conn, plan.user_id)} "
                f"{plan.title!r} char={plan.char_name or '-'} "
                f"EHP={_fmt_stat(ehp) if current else '-'} steps={open_n}/{len(steps)} open"
            )
            count += 1
    if not count:
        _out("no plans")
    return 0


def _pl_create(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner

    league = leagues.get_league(ctx.conn, args.league)
    if league is None:
        raise _CliError(f"unknown league {args.league!r}")
    owner = ctx.conn.execute("SELECT id FROM users WHERE username = ?", (args.owner,)).fetchone()
    if owner is None:
        raise _CliError(f"unknown owner {args.owner!r}")
    user = _CliUser(id=int(owner["id"]))
    code, url = _source_code(ctx, args)
    engine = ctx.engine()
    plan = planner.create_plan(
        ctx.conn, league_id=int(league["id"]), user=user, title=args.title, char_name=args.char
    )
    try:
        planner.import_snapshot(
            ctx.conn,
            engine,
            plan.id,
            user,
            code=code,
            pob_url=url,
            role="current",
            source="pobb" if url else "code",
        )
    except Exception:
        planner.delete_plan(ctx.conn, plan.id, user)  # no half-created plan
        raise
    _out(f"created plan {plan.id}")
    return 0


def _snapshot_json(snap: Any) -> dict[str, Any] | None:
    if snap is None:
        return None
    return {
        "id": snap.id,
        "role": snap.role,
        "source": snap.source,
        "label": snap.label,
        "pob_url": snap.pob_url,
        "created_at": snap.created_at,
        "stats": snap.stats,
        "sources": {k: [list(p) for p in v] for k, v in snap.sources.items()},
        "slots": snap.slots,
        "sockets": snap.sockets,
        "info": snap.info,
    }


def _show_data(ctx: _PlannerCtx, plan_id: int) -> dict[str, Any]:
    from poe2gp import planner, planner_checks

    plan = ctx.plan(plan_id)
    current = planner.get_current(ctx.conn, plan)
    goal = planner.get_goal(ctx.conn, plan)
    targets = planner.active_targets(ctx.conn, plan)
    checks = planner_checks.all_checks(current, goal, targets, plan.overcap_warn) if current else []
    adv = _advisor_data(ctx, plan)
    return {
        "plan": {
            **dataclasses.asdict(plan),
            "league": _plan_league(ctx.conn, plan.league_id),
            "owner": _plan_owner(ctx.conn, plan.user_id),
        },
        "current": _snapshot_json(current),
        "goal": _snapshot_json(goal),
        "steps": [dataclasses.asdict(s) for s in planner.get_steps(ctx.conn, plan_id)],
        "candidates": [dataclasses.asdict(c) for c in planner.list_candidates(ctx.conn, plan_id)],
        "targets": [dataclasses.asdict(t) for t in targets],
        "checks": checks,
        "advisor": adv,
        "route": adv["route"],
        "decide": adv["decide"],
    }


def _step_line(step: dict[str, Any]) -> str:
    expected = step.get("expected")
    ehp = f"TotalEHP {_fmt_stat(expected.get('TotalEHP'))}" if expected else "expected n/a"
    stale = ""
    if step.get("stale"):
        reason = step.get("stale_reason")
        stale = f" (stale: {reason})" if reason else " (stale)"
    where = f" {step['slot']}" if step.get("slot") else ""
    cost = f" [{step['est_cost']}]" if step.get("est_cost") else ""
    if step.get("cost_div") is not None:
        cost += f" ~{step['cost_div']:g} div"
    return (
        f"{step['position']:>2}. [{step['status']}] {step['kind']}{where}: "
        f"{step['title']}{cost} -> {ehp}{stale}"
    )


def _pl_show(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner_checks

    data = _show_data(ctx, args.plan_id)
    if args.json:
        _out(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    plan, cur, goal = data["plan"], data["current"], data["goal"]
    _out(
        f"Plan #{plan['id']} {plan['title']!r} ({plan['league']}, {plan['owner']}, "
        f"char {plan['char_name'] or '-'})"
    )
    if plan["goal_text"]:
        _out(f"Goal: {plan['goal_text']}")
    if cur is None:
        _out("no current snapshot")
    else:
        _out(f"{'stat':<26}{'current':>12}{'goal':>12}")
        for stat in planner_checks.WHITELIST:
            if stat not in cur["stats"]:
                continue
            g = _fmt_stat(goal["stats"].get(stat)) if goal and stat in goal["stats"] else ""
            _out(f"{stat:<26}{_fmt_stat(cur['stats'][stat]):>12}{g:>12}")
    for t in data["targets"]:
        _out(f"target: {t['stat']} {t['op']} {t['value']:g} {t['label']}".rstrip())
    if data["checks"]:
        _out("Checks:")
        _print_checks(data["checks"])
    if data["steps"]:
        _out("Steps:")
        for s in data["steps"]:
            _out("  " + _step_line(s))
    open_c = [c for c in data["candidates"] if c["status"] == "open"]
    if open_c:
        _out("Open candidates:")
        for c in open_c:
            ehp = _fmt_stat(c["result"]["stats"].get("TotalEHP"))
            _out(f"  #{c['id']} {c['slot']}: {c['item_name']} -> TotalEHP {ehp}")
    _print_advisor(data["advisor"])
    return 0


def _print_checks(checks: Sequence[dict[str, Any]]) -> None:
    for c in checks:
        _out(f"  [{c['status']}] {c['message']}")


def _pl_goal(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner

    plan, user = ctx.user_for(args.plan_id)
    if args.text is not None:
        planner.update_plan(ctx.conn, plan.id, user, goal_text=args.text)
        _out(f"plan {plan.id}: goal text set")
        return 0
    if not (args.pobb or args.code_file):
        raise _CliError("goal needs --pobb, --code-file or --text", 2)
    code, url = _source_code(ctx, args)
    snap = planner.import_snapshot(
        ctx.conn,
        ctx.engine(),
        plan.id,
        user,
        code=code,
        pob_url=url,
        role="goal",
        source="pobb" if url else "code",
    )
    ehp = _fmt_stat(snap.stats.get("TotalEHP"))
    _out(f"plan {plan.id}: goal snapshot {snap.id} (TotalEHP {ehp})")
    return 0


def _pl_import(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner

    plan, user = ctx.user_for(args.plan_id)
    code, url = _source_code(ctx, args)
    engine = ctx.engine()
    snap = planner.import_snapshot(
        ctx.conn,
        engine,
        plan.id,
        user,
        code=code,
        pob_url=url,
        role="current",
        source="pobb" if url else "code",
    )
    _out(
        f"plan {plan.id}: current snapshot {snap.id} "
        f"(TotalEHP {_fmt_stat(snap.stats.get('TotalEHP'))})"
    )
    steps = planner.recalc_steps(ctx.conn, engine, plan.id, user)
    for step in steps:
        _out(_step_line(dataclasses.asdict(step)))
    if steps:
        _out(f"{len(steps)} step(s) recalculated")
    return 0


def _pl_steps(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner

    plan, user = ctx.user_for(args.plan_id)
    if not args.from_file and not args.cost_div:
        raise _CliError("steps needs --from steps.json and/or --cost-div POS=DIV", 2)
    if args.replace and not args.from_file:
        raise _CliError("--replace only makes sense together with --from", 2)
    costs = [_parse_cost_div(text) for text in args.cost_div]
    steps = None
    if args.from_file:
        raw = _read_file(args.from_file, "steps file")
        try:
            steps = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise _CliError(f"{args.from_file}: invalid JSON: {exc}", 2) from exc
        # validate before touching the engine: bad input is exit 2 even without PoB installed
        planner.validate_steps(steps)  # ValueError names the field path
    ctx.require_current(plan)
    engine = ctx.engine()
    result = planner.get_steps(ctx.conn, plan.id)
    if steps is not None:
        result = planner.set_steps(ctx.conn, engine, plan.id, user, steps, replace=args.replace)
    if costs:
        by_position = {s.position: s for s in result}
        for position, _ in costs:
            if position not in by_position:
                raise _CliError(f"--cost-div: no step at position {position}", 2)
        for position, cost in costs:
            planner.update_step(
                ctx.conn, engine, plan.id, by_position[position].id, user, cost_div=cost
            )
        result = planner.get_steps(ctx.conn, plan.id)
    for step in result:
        _out(_step_line(dataclasses.asdict(step)))
    if not result:
        _out("no steps")
    return 0


def _parse_cost_div(text: str) -> tuple[int, float | None]:
    """'2=18' -> (2, 18.0); '2=none' -> (2, None)."""
    from poe2gp.planner import MAX_COST_DIV

    pos, sep, value = text.partition("=")
    try:
        if not sep:
            raise ValueError
        position = int(pos.strip())
        cost = None if value.strip().lower() == "none" else float(value)
    except ValueError:
        raise _CliError(
            f"bad --cost-div {text!r}: expected POSITION=DIVINES or POSITION=none", 2
        ) from None
    if cost is not None and not (math.isfinite(cost) and 0 <= cost <= MAX_COST_DIV):
        raise _CliError(f"bad --cost-div {text!r}: divines must be 0..{MAX_COST_DIV:g}", 2)
    return position, cost


_TARGET_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_]*)\s*(>=|<=)\s*(-?\d+(?:\.\d+)?)\s*$")


def _pl_target(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner

    plan, user = ctx.user_for(args.plan_id)
    if args.clear and args.targets:
        raise _CliError("use either --set or --clear", 2)
    if args.label and len(args.label) != len(args.targets):
        raise _CliError("give one --label per --set (or none)", 2)
    if not args.clear and not args.targets:
        targets = planner.get_targets(ctx.conn, plan_id=plan.id)
    else:
        parsed: list[dict[str, Any]] = []
        for i, text in enumerate(args.targets):
            m = _TARGET_RE.match(text)
            if m is None:
                raise _CliError(f"bad target {text!r}: expected e.g. LightningResist<=-200", 2)
            parsed.append(
                {
                    "stat": m.group(1),
                    "op": m.group(2),
                    "value": float(m.group(3)),
                    "label": args.label[i] if args.label else "",
                }
            )
        targets = planner.set_targets(ctx.conn, plan.id, user, parsed)
    for t in targets:
        _out(f"{t.stat} {t.op} {t.value:g} {t.label}".rstrip())
    if not targets:
        _out("no targets")
    if plan.goal_snapshot_id:
        _out("note: not used while the plan has a goal build; the goal build sets the targets")
    return 0


def _pl_eval(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner

    plan, user = ctx.user_for(args.plan_id)
    ctx.require_current(plan)
    item_text = _read_file(args.item_file, "item file")
    mods = (
        [m.strip() for m in _read_file(args.mods_file, "mods file").splitlines() if m.strip()]
        if args.mods_file
        else []
    )
    result, checks = planner.evaluate_candidate(
        ctx.conn,
        ctx.engine(),
        plan.id,
        user,
        slot=args.slot,
        item_text=item_text,
        keep_runes=args.keep_runes,
        save=args.save_candidate,
        custom_mods=mods,
    )
    _out(f"{args.slot}: {result.slots.get(args.slot, '?')}")
    deltas = [c for c in checks if c.get("kind") == "delta"]
    if deltas:
        _out(f"{'stat':<26}{'before':>12}{'after':>12}{'diff':>10}")
        for c in deltas:
            if "before" in c and "after" in c:
                _out(
                    f"{c['stat']:<26}{_fmt_stat(c['before']):>12}{_fmt_stat(c['after']):>12}"
                    f"{c['value']:>+10,.4g}"
                )
            else:
                _out(f"{c['message']}")
    else:
        _out("no stat changes")
    _out("Checks:")
    _print_checks([c for c in checks if c.get("kind") != "delta"])
    for w in result.warnings:
        _out(f"  [warn] {w}")
    _out("saved as candidate" if args.save_candidate else "not saved (use --save-candidate)")
    return 0


# --------------------------------------------------------------------------- advisor


def _sug_json(sug: Any) -> dict[str, Any]:
    """One stored suggestion for the CLI/JSON (no item texts or full stat blocks)."""
    from poe2gp import planner_value

    meta = (sug.variant or {}).get("meta") or {}
    real_listing = bool(
        meta.get("real_listing") or meta.get("listing_id") or sug.cost_kind == "trade"
    )
    patch = sug.patch or {}
    return {
        "id": sug.id,
        "lever": sug.lever,
        "slot": sug.slot,
        "title": sug.title,
        "detail": sug.detail,
        "value_u": sug.value_u,
        "value_per_div": planner_value.value_per_div_known(sug),  # null = price unknown
        "real_listing": real_listing,  # priced by a real instant-buyout listing, not an estimate
        "cost_div": sug.cost_div,
        "net_cost_div": sug.net_cost_div,
        "cost_kind": sug.cost_kind,
        "cost_note": sug.cost_note,
        "delta": sug.delta,
        "temporary_step_id": sug.temporary_step_id,
        "fulfils_step_id": patch.get("fulfils_step_id"),
        "patch_warning": sug.patch_warning,
        "patch": patch,
        "gaps": sug.gaps,
        "trade_url": sug.trade_url,
    }


def _advisor_data(ctx: _PlannerCtx, plan: Any) -> dict[str, Any]:
    """The `advisor` section of `planner show --json` (read-only, no engine)."""
    from poe2gp import planner_finder as pf

    conn = ctx.conn
    run = pf.latest_run(conn, plan.id)
    fresh = pf.current_run(conn, plan.id)
    best = pf.list_suggestions(conn, plan.id, "best", limit=10)
    biggest = pf.list_suggestions(conn, plan.id, "biggest", limit=10)
    gaps = pf.gap_view(conn, plan.id)
    warnings: dict[int, Any] = {}
    route, decide = _route_data(ctx, plan, fresh)
    for sug in [*best, *biggest, *(o for g in gaps for o in g.options)]:
        if sug.patch_warning:
            warnings.setdefault(sug.id, sug)
    return {
        "run": None
        if run is None
        else {
            **dataclasses.asdict(run),
            "active": run.active,
            "partial": run.partial,
            "waiting": run.waiting,
            "queue_position": pf.queue_position(conn, run.id) if run.waiting else None,
        },
        "fresh": fresh is not None,
        "budget_div": plan.budget_div,
        "carry": (
            {"label": plan.carry_label, "imported_at": plan.carry_imported_at}
            if plan.has_carry
            else None
        ),
        "best": [_sug_json(x) for x in best],
        "biggest": [_sug_json(x) for x in biggest],
        "gaps": [
            {"key": g.key, "label": g.label, "options": [_sug_json(o) for o in g.options]}
            for g in gaps
        ],
        "patch_warnings": [
            {
                "suggestion_id": x.id,
                "title": x.title,
                "temporary_step_id": x.temporary_step_id,
                "warning": x.patch_warning,
            }
            for x in warnings.values()
        ],
        "audit": [dataclasses.asdict(a) for a in pf.audit(conn, plan.id)],
        "route": route,
        "decide": decide,
    }


def _route_data(ctx: _PlannerCtx, plan: Any, fresh: Any) -> tuple[dict | None, list[dict]]:
    """The route to the goal (numbers only, no item cards) and the "You decide" options of
    the fresh run; (None, []) without them. Never raises: a broken stored route is skipped."""
    from poe2gp import planner_finder as pf
    from poe2gp.web import planner_advisor_view as av

    if fresh is None:
        return None, []
    carry = bool(plan.has_carry and (fresh.base or {}).get("has_damage"))
    from poe2gp import planner

    route = av.build_route(
        fresh.route, carry=carry, open_steps=planner.get_steps(ctx.conn, plan.id)
    )
    if route is not None:  # the web-only keys of the page (buttons and their labels)
        for step in route["steps"]:
            step.pop("add_label", None)
            step.pop("addable", None)
    decide = [{**_sug_json(x), "reason": x.decide} for x in pf.decide_view(ctx.conn, plan.id)]
    return route, decide


def _clean(text: Any) -> str:
    """Text for the terminal: control characters (escape codes, line breaks) become spaces."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(text)).split())


def _route_line(step: dict[str, Any]) -> str:
    ehp, goal = step["ehp"], step["goal"]["ehp"]["after"]
    change = f" ({ehp['diff']}, {ehp['pct']})" if ehp["diff"] else ""
    share = f" | goal {goal['text']}" if goal else ""
    plan_note = " [in your plan]" if step["in_plan"] else ""
    return (
        f"{step['number']:>2}. {_clean(step['title'])}{plan_note} | "
        f"cost {step['cost']['text']} | "
        f"total {step['total']['text']} | EHP {ehp['before']} -> {ehp['after']}{change}{share}"
    )


def _print_route(adv: dict[str, Any]) -> None:
    """ "Route to goal", "Not reached" and "You decide" (nothing when the run has none)."""
    route = adv.get("route")
    if route:
        _out("Route to goal:" + (" (partial)" if route["partial"] else ""))
        for step in route["steps"]:
            _out("  " + _route_line(step))
        if not route["steps"]:
            _out("  no step found")
        if route["not_reached"]:
            _out("Not reached:")
            for item in route["not_reached"]:
                _out(f"  {_clean(item['title'])}: {_clean(item['reason'])}")
    if adv.get("decide"):
        _out("You decide:")
        for sug in adv["decide"]:
            _out("  " + _sug_line(sug))
            _out(f"      reason: {_clean(sug['reason'])}")


def _pct(value: Any) -> str:
    return "-" if not isinstance(value, int | float) else f"{value * 100:+.1f}%"


def _sug_line(s: dict[str, Any]) -> str:
    from poe2gp import planner_value

    d = s["delta"]
    if s["cost_div"] is None:
        cost = "price unknown"
    else:
        cost = f"{s['cost_div']:g} div"
        if s["net_cost_div"] is not None and s["net_cost_div"] != s["cost_div"]:
            cost += f" (net {s['net_cost_div']:g})"
        kind = "real listing" if s["real_listing"] else s["cost_kind"]
        if kind and kind != "unknown":
            cost += f", {kind}"
    per_div = (
        ""
        if s["value_per_div"] is None
        else f" {planner_value.format_per_div(s['value_per_div'])}/div"
    )
    fulfils = ""
    if s.get("fulfils_step_id") is not None:
        fulfils = f" | fulfils step {s['patch'].get('step_position', '?')}"
    return (
        f"#{s['id']} [{s['lever']}] {_clean(s['slot'])}: {_clean(s['title'])} | "
        f"U {s['value_u']:+.3f}"
        f"{per_div} | EHP {_pct(d.get('ehp'))} hit {_pct(d.get('hit'))} "
        f"DPS {_pct(d.get('dps'))} | {cost}{fulfils}"
    )


def _print_advisor(adv: dict[str, Any]) -> None:
    from poe2gp import planner_value

    run = adv["run"]
    if run is None:
        _out("Advisor: no run yet (poe2gp planner find <id>)")
        return
    if run.get("waiting"):
        place = run.get("queue_position")
        where = f" (position {place})" if place is not None else ""
        _out(f"Advisor: run #{run['id']} waiting for a free slot{where} ({run['trigger']})")
        return
    note = f", {run['budget_note']}" if run["budget_note"] else ""
    err = f", {run['error']}" if run["error"] else ""
    fresh = "" if adv["fresh"] else " (no fresh results: current build or carry changed)"
    if run.get("rerun"):
        fresh += " (a newer run is queued)"
    _out(
        f"Advisor: run #{run['id']} {run['status']} ({run['trigger']}), "
        f"{run['evals']}/{run['max_evals']} evaluations, {run['searches']} searches"
        f"{note}{err}{fresh}"
    )
    base = run["base"]
    if adv["carry"]:
        gain = base.get("buff_gain")
        extra = f", your buffs add {_pct(gain)} to its damage" if gain is not None else ""
        _out(f"  carry: {adv['carry']['label']}{extra}")
    elif not base.get("has_damage", True):
        _out("  no damage term: link a carry (planner carry) to score damage")
    if adv["budget_div"] is not None:
        _out(f"  budget: {adv['budget_div']:g} div")
    for title, key in (("Best value", "best"), ("Biggest upgrades", "biggest")):
        if adv[key]:
            _out(f"{title}:")
            for sug in adv[key]:
                _out("  " + _sug_line(sug))
                if sug["patch_warning"]:
                    _out(f"      patch: {sug['patch_warning']}")
    if adv["gaps"]:
        _out("Fix gaps:")
        for group in adv["gaps"]:
            _out(f"  {group['label']}:")
            if not group["options"]:
                _out("      no option found")
            for sug in group["options"][:3]:
                _out("      " + _sug_line(sug))
    _print_route(adv)
    if adv["patch_warnings"]:
        _out("Patch warnings:")
        for w in adv["patch_warnings"]:
            _out(f"  #{w['suggestion_id']} {w['title']}: {w['warning']}")
    if adv["audit"]:
        _out("Step audit:")
        for a in adv["audit"]:
            value = (
                "-"
                if a["value_per_div"] is None
                else f"{planner_value.format_per_div(a['value_per_div'])}/div"
            )
            flags = []
            if a["patch_warning"]:
                flags.append(f"patch: {a['patch_warning']}")
            elif a["temporary_until"]:
                flags.append("temporary")
            if a["cheaper_alternative"]:
                partly = set(a.get("alternative_partly") or [])
                ids = ", ".join(
                    f"#{i}{' partly' if i in partly else ''}" for i in a["alternative_ids"]
                )
                flags.append(f"cheaper alternative found ({ids})")
            tail = f" | {'; '.join(flags)}" if flags else ""
            _out(f"  {a['position']:>2}. {a['title']} | value {value}{tail}")


def _pl_find(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner_finder as pf

    plan, _user = ctx.user_for(args.plan_id)
    ctx.require_current(plan)
    factory = (_finder_env_factory or pf.default_env_factory)(ctx.cfg)
    env = factory(ctx.conn, plan)
    if not env.engine.available():
        if env.close is not None:
            env.close()
        raise _CliError("PoB engine not installed: run `poe2gp pob fetch`")
    run = pf.run_sync(ctx.conn, plan.id, "cli", env)  # closes the env's engine
    if run is None:
        raise _CliError(f"plan {plan.id} has no current snapshot (use `planner import`)")
    if run.active:
        raise _CliError(f"an advisor run is already active for plan {plan.id} (run #{run.id})")
    if run.status != "done":
        raise _CliError(f"advisor run #{run.id} {run.status}: {run.error or 'no result'}")
    adv = _advisor_data(ctx, ctx.plan(plan.id))
    if args.json:
        _out(json.dumps(adv, ensure_ascii=False, indent=2))
    else:
        _print_advisor(adv)
    return 0


def _pl_carry(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner

    plan, user = ctx.user_for(args.plan_id)
    if args.unlink:
        planner.unlink_carry(ctx.conn, plan.id, user)
        _out(f"plan {plan.id}: carry unlinked")
        return 0
    code, _url = _source_code(ctx, args)
    linked = planner.link_carry(
        ctx.conn, ctx.engine(), plan.id, user, code=code, label=args.label
    )  # ValueError (exit 2) when the carry shows no damage
    _out(f"plan {plan.id}: carry linked: {linked.carry_label}")
    return 0


def _pl_budget(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner

    plan, user = ctx.user_for(args.plan_id)
    text = args.budget.strip().lower()
    try:
        value = None if text == "none" else float(text)
    except ValueError:
        raise _CliError(f"bad budget {args.budget!r}: expected divines or 'none'", 2) from None
    updated = planner.set_budget(ctx.conn, plan.id, user, value)
    _out(
        f"plan {plan.id}: budget "
        f"{'none' if updated.budget_div is None else f'{updated.budget_div:g} div'}"
    )
    return 0


def _check_condition_names(ctx: _PlannerCtx, names: list[str]) -> None:
    """Refuse a name that is not a PoB check-box option (a typo would never match). Skipped when
    the engine cannot list the options (not installed, a stand-in without the API)."""
    from poe2gp.pob_engine import EngineError

    try:
        engine = ctx.engine()
        listing = getattr(engine, "config_options", None)
        if listing is None:
            return
        known = {o["var"] for o in listing() if o.get("type") == "check"}
    except (_CliError, EngineError):
        _err("planner: could not list PoB config options; names not checked")
        return
    unknown = [n for n in names if n not in known]
    if unknown:
        raise _CliError(
            f"unknown PoB config option(s): {', '.join(unknown)} (use --force to confirm anyway)",
            2,
        )


def _pl_conditions(ctx: _PlannerCtx, args: argparse.Namespace) -> int:
    from poe2gp import planner

    plan, user = ctx.user_for(args.plan_id)
    current = [] if args.clear else list(plan.confirmed_conditions)
    current = [v for v in current if v not in args.unconfirm]
    if args.confirm and not args.force:
        _check_condition_names(ctx, args.confirm)
    current += [v for v in args.confirm if v not in current]
    if args.clear or args.confirm or args.unconfirm:
        plan = planner.set_confirmed_conditions(ctx.conn, plan.id, user, current)
    _out(f"plan {plan.id}: confirmed conditions: {', '.join(plan.confirmed_conditions) or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
