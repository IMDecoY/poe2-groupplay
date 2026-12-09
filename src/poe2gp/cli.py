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

import httpx

from poe2gp import db, leagues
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
_LIVE_STAGES = frozenset({"plan", "search", "rank", "extract", "score", "report", "run"})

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
    return parser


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
) -> int:
    """CLI entry. `settings`, `deps_factory` and `client_factory` are test hooks."""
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
    conn = _open_db(cfg)
    try:
        if args.command == "leagues":
            return _cmd_leagues_sync(conn, cfg, client_factory)
        if args.command == "seed":
            return _cmd_seed(conn)
        if args.command == "research":
            return _cmd_research(conn, cfg, args, deps_factory, client_factory)
        if args.command == "report":
            return _cmd_report(conn, args)
        if args.command == "backtest":
            return _cmd_backtest(conn, args)
        if args.command == "recluster":
            return _cmd_recluster(conn, cfg, args, deps_factory, client_factory)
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
    from poe2gp.research.glossary import BUNDLED_PATH, fetch_glossary, load_glossary, save_glossary

    if args.glossary_command is None:
        _parser().parse_args(["glossary", "--help"])
        return 2
    out = Path(args.out) if args.out else BUNDLED_PATH
    with (factory or make_web_client)(cfg) as client:
        glossary = fetch_glossary(client)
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
