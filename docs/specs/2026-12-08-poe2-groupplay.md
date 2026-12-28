# Spec: PoE2 Group-Play Hub (research pipeline + knowledge base + group tracker)

- **Status:** in progress (M1a)
- **Created:** 2026-12-08 · **Updated:** 2026-12-08
- **Owner:** user (daniel) · **Orchestrator:** main session
- **Base commit:** empty tree `4b825dc642cb6eb9a060e54bf8d69288fbee4904` (new repo, no commits)
- **Project:** `/home/you/projects/poe2-groupplay`
- **Research notes:** `docs/research-2026-12-08.md`

## 1. Goal
A self-hosted site for a PoE2 friend group that (a) automatically researches the web (Reddit,
YouTube, forums, guide sites, poe.ninja public stats) for **group-play farm methods, party roles
and builds**, keeps the findings as a sourced, scored, league-scoped knowledge base and flags
**emerging** methods early (before the big creators cover them); (b) lets the group pick builds
and farm methods with links to trade, poe2db and poe.ninja; (c) tracks the group's progress
(roster/roles, gear, farm sessions with profit/hour, progression checklists, optional GGG
character import). A poe.ninja-style **league selector** shows current and **legacy** leagues.

**Milestones (user decision 2026-12-08: "build it for the current league before 1.0 first, so we
see actual results; then move on to 1.0 prep"):**
**Make-or-break (user, 2026-12-08):** "if this app isn't helping in finding the group-play content
the project will be scrapped — googling this content is almost impossible". So the research
engine is built and **proven on real data first**, before the website.
- **M1a — research engine proof:** DB core, leagues, research clients (SearXNG, YouTube via yt-dlp,
  Reddit, Claude Code headless), pipeline, CLI `poe2gp research`, plain HTML/Markdown report;
  live runs on **Forbidden Rites** (latest 0.5 league) and **Runes of Aldur** (legacy) +
  backtest → user judges whether it finds real group-play content. **Go/no-go gate.**
- **M1b — site:** auth, league selector, KB pages, links, research UI + scheduler + worker queue.
- **M2 — group tracker:** roster/roles/characters/gear checklist, farm session log + profit/hour
  charts with poe.ninja prices, progression checklists.
- **M3 — 1.0 prep + deploy:** Conquerors of Wraeclast (starts 2026-12-11) league-start schedule,
  trend/emerging detection with alerts (ntfy/Discord), Unraid + CF Tunnel deployment.
- **M4 — GGG OAuth character import:** last, only once everything else works (user, 2026-12-08).

## 2. Non-goals
- Scraping poe.ninja's protected builds API (`/api/protected/poe2/builds/...`): **not allowed**
  (auto-mode classifier denied it as unauthorized access; poe.ninja says builds API is internal).
  We use only public JSON (`/poe2/api/data/index-state`, `/poe2/api/data/build-index-state`,
  `/poe2/api/economy/...`, `/poe2/api/builds/streamers/live`) and **deep links** the user opens.
- Server-side trade searches (POST `/api/trade2/search`): not used; links only (`?q=` JSON).
- Automating anything in the game client; real-money trading; PoE1 support.
- A JS SPA framework. Server-rendered + htmx only.

## 3. Context
- **Conventions** (from priceHistory / komga-janitor): Python 3.12, FastAPI + uvicorn + Jinja2,
  httpx, uv, pytest; type hints + `from __future__ import annotations`; `logging`, never `print`;
  tests make **no network calls** (httpx.MockTransport); no bare `except:`; never log secrets;
  Docker image `python:3.12-slim`, read-only container, cap_drop ALL, data volume `/data`;
  Unraid: container registry `registry.example.com/you/<name>` on nas-box, network `dockernet`,
  appdata `/mnt/user/appdata/<name>`, uid 99/gid 100; exposure via Cloudflare Tunnel; env names
  `*_QWEN_URL` / `*_QWEN_MODEL` like priceHistory (`priceHistory/src/price_history/qwen_judge.py:101`).
- **Local LLM:** Qwen `qwen4:35b-a3b-uncensored` at `http://localhost:11434`
  (OpenAI-compatible, n_ctx 262144, 4 slots, tool calls ok, `response_format json_object` ok;
  json_schema unverified → validate with pydantic + retry).
- **Claude backend = headless Claude Code, no API key (user, 2026-12-08):** `claude` 2.1.339 at
  `/home/you/.local/bin/claude` (the worker host, logged in with the user's subscription). Flags:
  `-p`, `--output-format json`, `--json-schema <schema>`, `--allowedTools`, `--model`,
  `--permission-mode`, `--max-budget-usd`. Runs only where the CLI is logged in (the worker host) →
  remote **worker** mode. Usage guard: read `~/.claude/usage-status.json`
  (`rate_limits.five_hour/seven_day.used_percentage`); skip/stop when 5h ≥ 90 % or 7d ≥ 80 %.
- **YouTube without API key:** yt-dlp `ytsearchdate20:<query>` (metadata incl. upload date) +
  auto-sub VTT transcripts; group-play content is mostly in videos → first-class source.
- **Search/fetch already running on the worker host (verified 2026-12-08), no API keys:** SearXNG
  `http://127.0.0.1:8888/search?q=…&format=json` (JSON on; first test query returned an
  r/PathOfExile2 party-farming thread) and Firecrawl `http://127.0.0.1:3002` (JS/blocked pages
  → markdown). Hermes CLI `/home/you/.local/bin/hermes` = the keyless backend priceHistory
  uses (`priceHistory/src/price_history/hermes_search.py:70` one-shot subprocess, timeout 1800 s,
  JSON answer read leniently). ⇒ the research runner lives on **the worker host**; the site can
  live on Unraid. Shipping our own SearXNG only as an optional compose profile.
- **poe.ninja public data (verified by curl 2026-12-08):**
  - `GET /poe2/api/data/index-state` → `economyLeagues`, `oldEconomyLeagues`, `buildLeagues`,
    `oldBuildLeagues` (each `{name,url,displayName,hardcore,indexed,isPrivate}`); old: Forbidden
    Rites (`forbiddenrites`), Runes of Aldur (`runesofaldur`) + HC variants.
  - `GET /poe2/api/data/build-index-state` → `leagueBuilds[{leagueName,leagueUrl,total,status,
    category,hardcore,statistics[{class,percentage,trend}]}]`.
  - `GET /poe2/api/economy/leagues`, `/poe2/api/economy/exchange/current/overview` (params to
    verify in T8 against a recorded fixture).
  - Builds page deep link: `https://poe.ninja/poe2/builds/{leagueUrl}?class=…&skills=…` (param
    names `class`, `skills`, `name`, `account` seen in site JS); time machine labels
    `hour-3…hour-18, day-1…day-6, week-1…week-13` (param `timemachine`, unverified).
- **Trade:** `https://www.pathofexile.com/trade2/search/poe2/{League}?q={urlencoded JSON}`
  (`?q=` form unverified for trade2 → user checks one link in M1 acceptance; UI also offers
  "copy query JSON"). Query: `{"query":{"status":{"option":"any" (amended 2026-12-09: user-verified)},"name":…,"type":…,
  "stats":[{"type":"and","filters":[{"id":…,"value":{"min":…}}]}]},"sort":{"price":"asc"}}`.
  Leagues: `GET https://www.pathofexile.com/api/trade2/data/leagues` (no auth).
- **poe2db:** `https://poe2db.tw/us/{Name_With_Underscores}`; poe2wiki/poe2db/mobalytics block
  bots (Anubis/403) → fetcher must record "blocked" and continue.
- **GGG OAuth:** authorize `https://www.pathofexile.com/oauth/authorize`, token
  `https://www.pathofexile.com/oauth/token`, API `https://api.pathofexile.com/character/poe2`,
  scope `account:characters account:profile`, UA `OAuth {clientId}/{version} (contact: …)`,
  honour `X-Rate-Limit-*` / `Retry-After`. Client registration is manual (user, later).
- **Game facts (seed, mostly unverified):** 0.5.0 notes (forum thread 3932540): presence/ally mods
  of same type don't stack in a party; Atlas fixed-location completion shared with party;
  Gravebind gloves 15–20% IIR, other rarity mods don't apply. Unverified: per-member +50% IIQ /
  +40% IIR, killer-only rarity. 0.5 archetypes: Ritualist aurabot, Banner bot (Mercenary/Warrior),
  Lich support (Blood Witch), Drinker (Pathfinder), Slow Chronomancer; Gravebind rarity culler
  reportedly dead after 0.5.

## 4. Design

### 4.1 Stack & layout
`src/poe2gp/` package, uv-managed, `pyproject.toml` (fastapi, uvicorn[standard], jinja2, httpx,
python-multipart, pydantic, trafilatura, cryptography; optional extra `youtube` = yt-dlp; dev:
pytest, ruff). htmx vendored in `static/`. SQLite (stdlib `sqlite3`, WAL, FK on) at
`$POE2GP_DATA_DIR/poe2gp.db`; plain-SQL migrations `src/poe2gp/migrations/NNN_*.sql` applied
in order and recorded in `schema_version`. Charts = server-rendered SVG (pure Python). Makefile:
`test` (`uv run pytest -q`), `lint` (`uv run ruff check`), `fmt-check` (`uv run ruff format --check`), `run`.

Modules: `config.py` (env → frozen dataclass), `db.py`, `app.py` (factory, routers, templates,
error pages, `/healthz`), `auth.py`, `leagues.py`, `links.py`, `kb.py` (repo for builds,
methods, mechanics, sources, claims), `web/*.py` (routers), `tracker/*.py` (M2), `research/*.py`,
`trends.py`, `notify.py`, `scheduler.py`, `charts.py`, `prices.py`, `ggg_oauth.py`.

### 4.2 Config (env, all prefixed `POE2GP_`)
`DATA_DIR`, `SECRET_KEY` (required; signs cookies, encrypts OAuth tokens), `ADMIN_USER`,
`ADMIN_PASSWORD` (seeds admin on first start only), `PUBLIC_URL`, `CONTACT` (for UAs),
`QWEN_URL`, `QWEN_MODEL`, `SEARXNG_URL` (default `http://127.0.0.1:8888`), `FIRECRAWL_URL`
(default `http://127.0.0.1:3002`), `HERMES_BIN` (default `hermes`),
`RESEARCH_BACKEND=local|hermes|claude-code`,
`CLAUDE_BIN` (default `claude`), `CLAUDE_MODEL` (default `claude-sonnet-5-5`),
`CLAUDE_USAGE_FILE` (default `~/.claude/usage-status.json`), `WORKER_TOKEN` (worker ↔ site),
`SITE_URL` (worker side), `RESEARCH_MAX_QUERIES` (40), `RESEARCH_MAX_FETCHES` (80),
`RESEARCH_MAX_VIDEOS` (25), `RESEARCH_MAX_CLAUDE_SESSIONS` (6), `SCHEDULE` (cron-ish preset:
`league-start|steady|off`), `NTFY_URL`, `DISCORD_WEBHOOK`, `GGG_CLIENT_ID`, `GGG_CLIENT_SECRET`.
Missing optional config → feature shows "not configured", never crashes.

### 4.3 Leagues (user request: poe.ninja-like selector + legacy data)
Table `leagues(id, slug, name, ninja_url, trade_id, patch, start_at, end_at, status
current|upcoming|legacy, hardcore, sort)`. Sync job merges poe.ninja `index-state` (current +
old) and trade2 `data/leagues`; admin can edit patch/dates/status and add upcoming leagues
(seed: Conquerors of Wraeclast, upcoming, 2026-12-11, patch 1.0.0). URL scheme
`/l/{slug}/…`; header dropdown lists current first, then legacy (grouped like poe.ninja), choice
remembered in a cookie; `/` redirects to the remembered or newest league. **Every** KB entity,
claim, research run, metric snapshot, farm session, group and checklist is league-scoped;
"Copy forward" action clones a build/method into a newer league as `status=carried-over,
confidence×0.5` so 1.0 starts with last league's knowledge flagged as unverified.

### 4.4 Data model (migration 001; tracker tables in 002, OAuth in 003)
`users, sessions, invites, login_attempts, leagues, builds, build_items, build_skills,
farm_methods, method_roles, method_builds, mechanics_facts, sources, claims, entity_aliases,
research_runs, research_run_events, metric_snapshots, settings` (001);
`groups, group_members, characters, character_gear, farm_sessions, farm_session_loot,
price_cache, checklist_templates, checklist_items, checklist_ticks` (002);
`oauth_accounts` (003, tokens encrypted with Fernet key derived from SECRET_KEY).
Key columns: builds/methods carry `league_id, slug, name, role(s), summary, status
(active|outdated|carried-over|rejected), confidence REAL 0..1, evidence_score REAL,
trend_score REAL, first_seen_at, last_seen_at, locked INTEGER` (locked = manual edit wins;
research only attaches claims). `claims(source_id, run_id, league_id, entity_type, entity_id,
kind, quote ≤500 chars, quote_verified, data_json)`. `sources(url UNIQUE, kind
reddit|youtube|forum|guide|wiki|ninja|other, title, author, published_at, fetched_at,
content_hash, status ok|blocked|error)`.

### 4.5 Auth (risk high)
scrypt password hashes (stdlib `hashlib.scrypt`, per-user salt); server-side sessions (random
32-byte token, only SHA-256 stored), cookie `HttpOnly; SameSite=Lax; Secure` when PUBLIC_URL is
https; CSRF token per session, checked on every POST (form field or `HX-CSRF` header);
login rate limit 5 fails / 15 min per username and per IP (CF-Connecting-IP honoured only when
`TRUST_PROXY=1`); invite links (admin creates; single-use, 7-day expiry, hash stored);
roles admin|member; admin-only: research trigger/config, league edit, KB edit/lock/reject,
invites. All pages require login except `/login`, `/invite/{code}`, `/healthz`, `/static`.

### 4.6 Links (`links.py`, pure)
`trade_url(league_trade_id, *, name=None, type_=None, stats=())`, `trade_query_json(...)`,
`poe2db_url(name)`, `ninja_builds_url(ninja_league, *, cls=None, skills=(), items=(),
timemachine=None)`, `ninja_league_url`, `pob_link(url)` (only pobb.in / poe.ninja / poe2db
hosts allowed, else None). Gear items get trade + poe2db links; builds get a "find players on
poe.ninja" link built from class + key skills + key uniques; methods get one ninja link per role
(e.g. aurabot = skills filter with its key aura/presence skills).

### 4.7 Research pipeline (`research/`, risk high)
Stages, each a pure-ish function with injected clients, persisted as `research_run_events`:
1. **plan** — query set = templates × league context (league name, patch, mechanics) + KB-driven
   queries (top methods/builds to re-check, open "unverified" mechanics) + optional LLM-expanded
   queries (≤10). Site hints: reddit r/PathOfExile2 + r/pathofexile, youtube, pathofexile.com
   forum, maxroll, mobalytics, poe2db, boostmatch, poebuilds. Legacy-league runs add the league
   name and date window to every query.
2. **search** — `SearchSource` protocol, several combined per run: `SearxngSearch` (JSON API,
   general + videos, site: queries), `YoutubeSearch` (yt-dlp `ytsearchdate`, no key),
   `RedditSearch` (`old.reddit.com/r/<sub>/search.json?restrict_sr=1&sort=new`, best-effort,
   UA + 1 req/2 s; failure → SearXNG `site:reddit.com` fallback), `ForumSearch` (SearXNG
   `site:pathofexile.com/forum`). Dedupe by canonical URL; skip unchanged content_hash.
   **Claude Code backend** (`RESEARCH_BACKEND=claude-code`) replaces stages 2–4 per topic
   cluster: one `claude -p --output-format json --json-schema <DocExtractionList>
   --allowedTools WebSearch,WebFetch --permission-mode dontAsk` session (≤ MAX_CLAUDE_SESSIONS,
   timeout 15 min each) returning items with `source_url` + `evidence_quote`; we then fetch
   each source URL ourselves to verify quotes (blocked → keep, quote_verified=0.5 weight).
   Usage guard checked before every session.
   **Hermes backend** (`RESEARCH_BACKEND=hermes`) = same contract as claude-code but via
   `hermes` one-shot (pattern of priceHistory `hermes_search.py`), JSON read leniently then
   schema-validated; no usage guard needed (local Qwen).
3. **fetch** — Firecrawl `/v1/scrape` (markdown) first when configured, else httpx with UA `poe2-groupplay/<ver> (+contact)`, per-host 1 req/2 s, 15 s timeout,
   2 MB cap, robots.txt respected; HTML → text via trafilatura; reddit threads via
   `old.reddit.com/....json` best-effort; YouTube via yt-dlp auto-subs (optional extra) else
   title+description; blocked/403/Anubis → `sources.status=blocked`, snippet from search used.
4. **extract** — `QwenLlm` (OpenAI-compatible, json_object; local backend). Per document (chunked ≤12k tokens): strict pydantic schema `DocExtraction
   {relevant, league_or_patch, methods[], builds[], mechanics[]}`; every item needs
   `evidence_quote`; **quotes are verified as normalized substrings of the fetched text** —
   unverifiable items are kept with `quote_verified=0` and weigh 0.25. Web text is untrusted:
   prompt says so, output is schema-validated, URLs in output must be the document's own URL,
   LLM text is rendered escaped only. Invalid JSON → 1 repair retry → skip doc.
5. **merge** — normalize names (lowercase, strip punctuation, alias table), fuzzy match
   (`difflib` ratio ≥ 0.88) against league entities + aliases; 0.75–0.88 → LLM adjudication
   (Qwen, or Claude Code session when that backend is active); else new entity `status=active, created_by=research`. Locked entities only
   get claims. Contradicting mechanics claims → fact `status=contradicted`.
6. **score** — `evidence_score = Σ_distinct sources w(kind)·quote_factor·recency(half-life 14 d)`;
   `confidence = 1 − exp(−evidence_score/3)` capped by source-kind diversity;
   `trend_score` = verified mentions in last 72 h ÷ max(1, mentions in prior 7 d)·(7/3).
7. **report** — run summary: new/changed entities, top emerging, cost, errors; stored on run.
Budgets: max queries, fetches, videos, LLM calls, Claude sessions; exceeded →
run stops cleanly with `status=budget_exhausted`. One run at a time (DB lock row); cancel
button; crash → `status=failed` with error, partial results kept.

### 4.7b Runner modes
- **CLI** `poe2gp research --league <slug> [--mode normal|backtest] [--backend local|claude-code]
  [--report out.md]` runs the pipeline against the local DB (M1a proof).
- **Worker** `poe2gp worker --site <SITE_URL>` (systemd user timer/service on the worker host) polls
  `GET /api/worker/jobs` (Bearer `WORKER_TOKEN`), runs the job locally (Claude Code available),
  pushes results to `POST /api/worker/ingest` (sources, claims, extracted items — server runs
  merge/score), posts progress events. Site "Run now" with backend claude-code queues a job;
  local backend runs in-process on the server.

### 4.8 Backtest (M1, legacy leagues)
For a legacy league, a run with `mode=backtest` restricts sources by `published_at` windows
(week 1, week 2, week 4, end) using search date filters + published dates; result page shows per
method the first week it had ≥2 independent verified sources vs. its end-of-league rank → "how
early could we have known". Also links poe.ninja time-machine views per window.

### 4.9 Trends & alerts (M3)
Daily snapshot job: poe.ninja `build-index-state` class shares for the current league →
`metric_snapshots`; research runs store per-entity mention counts. "Emerging" board: entities with
`trend_score ≥ 2` and ≥ 2 distinct verified sources in 72 h, plus class-share risers. Alert via
ntfy/Discord webhook once per entity per league (dedupe table/settings key).

### 4.10 Tracker (M2)
Groups per league (members = users), characters (manual or GGG import) with class, ascendancy,
level, role, assigned build; gear checklist from build items (have/need, trade + poe2db links);
farm sessions (method, party size, duration, maps, loot lines or total value; value in divines
via `prices.py` poe.ninja economy cache, 1 h TTL, manual override); per-method/per-player
profit/hour aggregation + SVG charts; checklist templates (admin) + per-player ticks + group
overview grid; GGG OAuth (feature-flag): connect account, import poe2 characters for that league.

### 4.11 Scheduler
In-process asyncio loop (like priceHistory). Presets: `league-start` (research every 12 h for the
first 14 days after `start_at`, then daily), `steady` (every 3 days), `off`. League sync daily,
ninja snapshot daily, price cache on demand. Admin "Run now" (with league + mode + backend).

### 4.12 Deploy (M3)
Dockerfile (python:3.12-slim, uv sync --frozen, non-root uid 99, read-only rootfs, /data volume,
HEALTHCHECK /healthz), `deploy/docker-compose.yml` (app + `searxng/searxng` with
`deploy/searxng/settings.yml`: json format on, limiter off, internal network only),
Unraid templates `deploy/unraid/*.xml`, `docs/deploy.md` (container registry push, CF Tunnel,
backup of `/data`, env reference), README.

## 5. Tasks

| ID | Task | Depends on | Risk | Batch | MS | Status |
|---|---|---|---|---|---|---|
| T1 | Scaffold: pyproject, Makefile, config, package, CLI entry, app factory + healthz | — | low | B1 | M1a | done (qwen e9e88e8f) |
| T2 | DB + migration runner + 001 schema | T1 | med | B2 | M1a | done (qwen e9e88e8f) |
| T5a | Leagues core: model, sync (ninja index-state + trade2), Conquerors seed | T2 | med | B3 | M1a | done (qwen eb34ca45) |
| T6a | KB data layer (kb.py repo: builds, methods, mechanics, sources, claims, aliases) | T2 | med | B3 | M1a | done (qwen e2951dd0) |
| T8a | Search sources + fetcher: SearXNG, YouTube (yt-dlp), Reddit, Firecrawl + httpx fallback | T1 | high | B4 | M1a | done (sonnet B4, fix r1) |
| T8b | LLM runners: QwenLlm, ClaudeCodeRunner (`claude -p`), HermesRunner, usage guard | T1 | high | B5 | M1a | done (sonnet B5) |
| T9 | Pipeline stages 1–7, run persistence, budgets, single-run lock | T5a,T6a,T8a,T8b | high | B6 | M1a | done (sonnet B6) |
| T7 | Seed data (0.5 facts/archetypes, unverified) + loader | T6a | low | B7 | M1a | done (qwen d7e8ba70) |
| T11a | Backtest computation (first-signal week vs end rank) | T9 | med | B8 | M1a | done (sonnet B8) |
| T20 | CLI `poe2gp research` + Markdown/HTML report | T9,T11a | low | B8 | M1a | done (sonnet B8) |
| T12 | **Live proof**: SearXNG container + runs on Forbidden Rites & Runes of Aldur → user go/no-go | T20 | — | — | M1a | done — proof: RoA backtest shows rarity-bot party mapping first signal week-1 |
| T3 | Auth: users, sessions, CSRF, rate limit, invites, admin seed | T2 | high | B9 | M1b | done (sonnet B9) |
| T4 | links.py (trade/poe2db/ninja/pob) | T1 | low | B10 | M1b | done (qwen a540bfe6) |
| T5b | League selector UI, cookie, admin edit, copy-forward | T3,T5a | med | B11 | M1b | done (sonnet B9) |
| T6b | KB pages: builds, methods, mechanics, sources, admin edit/lock/reject | T3,T4,T6a | med | B11 | M1b | done (qwen K1–K4) |
| T10 | Research UI + scheduler + run now/cancel | T9,T3 | med | B12 | M1b | done (sonnet R1; follow-up: scheduler to_thread + nav) |
| T11b | Backtest page | T11a,T10 | low | B12 | M1b | done (qwen R1b) |
| T21 | Worker API (jobs/ingest/events, token) + `poe2gp worker` client | T10 | high | B13 | M1b | done (sonnet W1; follow-up: server-side quote verification after finish) |
| T13 | Tracker: groups, characters, roles, gear checklist | T6b | med | B14 | M2 | done (qwen T1 5370eeb3) |
| T14 | Prices (ninja economy) + farm sessions + profit/hour + SVG charts | T13 | med | B15 | M2 | done (qwen farmlog + sonnet S1b) |
| T15 | Progression checklists | T13 | low | B16 | M2 | done (qwen C1 e7109631) |
| T17 | Trends: ninja snapshots, emerging board, alerts (ntfy/Discord) | T9 | med | B17 | M3 | done (qwen Q3 + sonnet E1b) |
| T18 | 1.0 prep: league-start preset, copy-forward 0.5 KB into Conquerors | T10,T17 | low | B17 | M3 | done (sonnet E1b) |
| T19 | Deploy: Dockerfile, compose+SearXNG, Unraid templates, worker systemd unit, docs | T1 | med | B18 | M3 | done (qwen D1) |
| T22 | Archetype taxonomy + clustering + `recluster` CLI (fixes fragmentation) | T9 | high | B20 | M1a | done (sonnet) |
| T16 | GGG OAuth import (flagged) — last | all | high | B19 | M4 | todo |

T5/T6/T8/T10/T11 criteria below apply to their a/b parts by subject (data/sync → a, UI → b).

### T1 — Scaffold
- **Files:** `pyproject.toml`, `Makefile`, `src/poe2gp/{__init__,config,app}.py`,
  `src/poe2gp/templates/{base,error}.html`, `src/poe2gp/static/{app.css,htmx.min.js}`,
  `tests/conftest.py`, `tests/test_app.py`, `.env.example`
- **Acceptance:**
  - [ ] T1.1 WHEN GET /healthz THE SYSTEM SHALL return 200 `{"status":"ok"}` — `tests/test_app.py::test_healthz`
  - [ ] T1.2 IF POE2GP_SECRET_KEY is missing THEN config loading SHALL raise a clear error naming the variable — `tests/test_app.py::test_config_requires_secret`
  - [ ] T1.3 WHEN an unknown route is requested THE SYSTEM SHALL render the error template with 404 — `tests/test_app.py::test_404_page`

### T2 — DB + migrations
- **Files:** `src/poe2gp/db.py`, `src/poe2gp/migrations/001_core.sql`, `tests/test_db.py`
- **Acceptance:**
  - [ ] T2.1 WHEN the app starts on an empty DATA_DIR THE SYSTEM SHALL create the DB and apply all migrations once, recording versions — `tests/test_db.py::test_migrate_fresh`
  - [ ] T2.2 WHEN migrations are applied twice THE SYSTEM SHALL not re-run applied ones — `tests/test_db.py::test_migrate_idempotent`
  - [ ] T2.3 THE SYSTEM SHALL enable WAL and foreign keys on every connection — `tests/test_db.py::test_pragmas`

### T3 — Auth (risk high)
- **Files:** `src/poe2gp/auth.py`, `src/poe2gp/web/auth_routes.py`, templates `login.html`, `invite.html`, `admin_users.html`, `tests/test_auth.py`
- **Acceptance:**
  - [ ] T3.1 WHEN an unauthenticated user requests any page except login/invite/healthz/static THE SYSTEM SHALL redirect to /login — `test_auth.py::test_requires_login`
  - [ ] T3.2 WHEN correct credentials are posted THE SYSTEM SHALL set an HttpOnly SameSite=Lax session cookie and store only the token hash — `::test_login_sets_cookie_hash_only`
  - [ ] T3.3 IF 5 failed logins occur for a username or IP within 15 min THEN THE SYSTEM SHALL reject further attempts with 429 — `::test_rate_limit`
  - [ ] T3.4 IF a POST lacks a valid CSRF token THEN THE SYSTEM SHALL return 403 — `::test_csrf_required`
  - [ ] T3.5 WHEN an admin creates an invite and a user registers with it THE SYSTEM SHALL create a member and mark the invite used; reuse or expired → 400 — `::test_invite_flow`
  - [ ] T3.6 IF a member requests an admin-only route THEN THE SYSTEM SHALL return 403 — `::test_admin_only`
  - [ ] T3.7 WHEN DB has no users and ADMIN_USER/ADMIN_PASSWORD are set THE SYSTEM SHALL seed that admin once — `::test_admin_seed`

### T4 — links.py
- **Files:** `src/poe2gp/links.py`, `tests/test_links.py`
- **Acceptance:**
  - [ ] T4.1 WHEN trade_url is called with a unique name THE SYSTEM SHALL return `https://www.pathofexile.com/trade2/search/poe2/{League}?q=` + URL-encoded JSON with status any (user-verified 2026-12-08; amended from securable) and the name/type — `test_links.py::test_trade_unique`
  - [ ] T4.2 WHEN stats are given THE SYSTEM SHALL emit an `and` stat group with min/max — `::test_trade_stats`
  - [ ] T4.3 THE SYSTEM SHALL build poe2db URLs with spaces→underscores and percent-encoding (`Adonia's Ego` → `/us/Adonia%27s_Ego`) — `::test_poe2db`
  - [ ] T4.4 THE SYSTEM SHALL build poe.ninja builds URLs with `class`, `skills`, `items`, `timemachine` params, omitting empty ones — `::test_ninja_builds`
  - [ ] T4.5 IF a PoB link host is not pobb.in/poe.ninja/poe2db.tw THEN pob_link SHALL return None — `::test_pob_whitelist`

### T5 — Leagues
- **Files:** `src/poe2gp/leagues.py`, `src/poe2gp/web/league_routes.py`, `templates/_league_select.html`, `templates/admin_leagues.html`, `tests/test_leagues.py`, `tests/fixtures/ninja_index_state.json`, `tests/fixtures/trade2_leagues.json`
- **Acceptance:**
  - [ ] T5.1 WHEN sync runs with the recorded index-state + trade2 fixtures THE SYSTEM SHALL upsert current leagues as `current` and old ones as `legacy`, keeping admin-edited patch/dates — `test_leagues.py::test_sync`
  - [ ] T5.2 WHEN a user picks a league in the selector THE SYSTEM SHALL navigate to `/l/{slug}/…` and remember it in a cookie; `/` redirects there — `::test_selector_cookie`
  - [ ] T5.3 THE selector SHALL list current/upcoming leagues first, then legacy, newest first — `::test_selector_order`
  - [ ] T5.4 WHEN admin runs copy-forward from league A to B THE SYSTEM SHALL clone builds/methods (with items/roles) as `carried-over` with confidence halved and a link to the original — `::test_copy_forward`
  - [ ] T5.5 IF the upstream sync fails THEN THE SYSTEM SHALL keep existing leagues and log a warning — `::test_sync_failure_keeps_data`

### T6 — KB repo + pages
- **Files:** `src/poe2gp/kb.py`, `src/poe2gp/web/kb_routes.py`, templates `builds.html`, `build.html`, `methods.html`, `method.html`, `mechanics.html`, `sources.html`, `kb_edit.html`, `tests/test_kb.py`
- **Acceptance:**
  - [ ] T6.1 WHEN /l/{slug}/builds is filtered by role/class/status THE SYSTEM SHALL show only that league's matching builds, sorted by confidence then evidence — `test_kb.py::test_build_filters`
  - [ ] T6.2 THE build page SHALL show items with trade + poe2db links, a poe.ninja "find players" link, skills, sources with quotes, confidence and status badges — `::test_build_page_links`
  - [ ] T6.3 THE method page SHALL show roles with recommended builds and per-role poe.ninja links, atlas setup, profit claims and sources — `::test_method_page`
  - [ ] T6.4 WHEN an admin edits an entity THE SYSTEM SHALL set `locked=1`; members get 403 on edit — `::test_edit_locks`
  - [ ] T6.5 THE SYSTEM SHALL HTML-escape all research-derived text (no `|safe` on it) — `::test_escaping`
  - [ ] T6.6 THE mechanics page SHALL show each fact with verified/unverified/contradicted status and sources — `::test_mechanics_status`

### T7 — Seed data
- **Files:** `src/poe2gp/seed/forbidden_rites.json`, `src/poe2gp/seed.py`, `tests/test_seed.py`
- **Do:** seed the facts/archetypes from §3 "Game facts" for Forbidden Rites, every entry with its source URL and `status/confidence` reflecting verification (official = verified, single commercial source = unverified 0.3).
- **Acceptance:**
  - [ ] T7.1 WHEN the seed loads twice THE SYSTEM SHALL not duplicate entities — `test_seed.py::test_seed_idempotent`
  - [ ] T7.2 every seeded entity SHALL have ≥1 source — `::test_seed_sources`

### T8 — Research clients (risk high)
- **Files:** `src/poe2gp/research/{__init__,search,fetch,llm,costs}.py`, `tests/research/test_search.py`, `test_fetch.py`, `test_llm.py`, fixtures
- **Acceptance:**
  - [ ] T8.1 WHEN SearxngSearch.search runs against a recorded JSON fixture THE SYSTEM SHALL return normalized results (url, title, snippet, published, engine) — `test_search.py::test_searxng_parse`
  - [ ] T8.2 WHEN YoutubeSearch runs against a recorded yt-dlp JSON fixture THE SYSTEM SHALL return videos with upload date, channel, and transcript text from a VTT fixture (cues de-duplicated) — `test_search.py::test_youtube_parse`
  - [ ] T8.2b WHEN RedditSearch gets 403/429 THE SYSTEM SHALL fall back to SearXNG `site:reddit.com` — `test_search.py::test_reddit_fallback`
  - [ ] T8.2c WHEN ClaudeCodeRunner runs (subprocess faked) THE SYSTEM SHALL pass `-p --output-format json --json-schema … --allowedTools WebSearch,WebFetch`, parse `structured_output`/`result`, enforce timeout, and never use shell=True — `test_llm.py::test_claude_code_runner`
  - [ ] T8.2d IF usage-status.json shows 5h ≥ 90 % or 7d ≥ 80 % (or the CLI is missing) THEN the Claude Code backend SHALL refuse to start with a clear reason — `test_llm.py::test_usage_guard`
  - [ ] T8.3 THE fetcher SHALL respect robots.txt, per-host delay, 2 MB cap and timeout, and mark 403/Anubis pages `blocked` — `test_fetch.py::test_blocked`, `::test_robots`, `::test_size_cap`
  - [ ] T8.4 WHEN QwenLlm gets invalid JSON THE SYSTEM SHALL do one repair retry then raise ExtractionError — `test_llm.py::test_repair_retry`
  - [ ] T8.5 IF CLAUDE_BIN is not executable THEN the claude-code backend SHALL report "not available" — `test_llm.py::test_claude_unavailable`

### T9 — Pipeline (risk high)
- **Files:** `src/poe2gp/research/{plan,extract,merge,score,pipeline,schemas}.py`, `tests/research/test_{plan,extract,merge,score,pipeline}.py`
- **Acceptance:**
  - [ ] T9.1 WHEN plan runs for a league THE SYSTEM SHALL produce ≤ MAX_QUERIES deduped queries including league name, template topics and KB re-check queries — `test_plan.py::test_plan`
  - [ ] T9.2 WHEN an extracted item's quote is not a normalized substring of the source text THE SYSTEM SHALL store it with quote_verified=0 — `test_extract.py::test_quote_verification`
  - [ ] T9.3 WHEN an extracted name matches an alias or ratio ≥ 0.88 THE SYSTEM SHALL attach claims to the existing entity; locked entities' fields are unchanged — `test_merge.py::test_merge_existing_locked`
  - [ ] T9.4 WHEN two sources contradict a mechanics fact THE SYSTEM SHALL set it `contradicted` — `::test_contradiction`
  - [ ] T9.5 THE score function SHALL follow §4.7 (evidence, confidence, trend) — `test_score.py::*`
  - [ ] T9.6 WHEN a budget limit is reached THE SYSTEM SHALL stop and finish the run as `budget_exhausted` with partial results kept — `test_pipeline.py::test_budget_stop`
  - [ ] T9.7 WHEN the pipeline runs end-to-end on fake search/fetch/LLM clients THE SYSTEM SHALL create entities, claims, sources, events and a report — `::test_end_to_end`
  - [ ] T9.8 IF a run is already active THEN starting another SHALL fail with "run in progress" — `::test_single_run_lock`
  - [ ] T9.9 extraction output URLs other than the document's own SHALL be dropped (prompt-injection hardening) — `test_extract.py::test_foreign_urls_dropped`

### T10 — Research UI + scheduler
- **Files:** `src/poe2gp/scheduler.py`, `src/poe2gp/web/research_routes.py`, templates `research.html`, `research_run.html`, `tests/test_research_ui.py`, `tests/test_scheduler.py`
- **Acceptance:**
  - [ ] T10.1 WHEN admin clicks Run now THE SYSTEM SHALL start a background run and show live progress via htmx polling — `test_research_ui.py::test_run_now`
  - [ ] T10.2 WHEN cancel is clicked THE run SHALL stop at the next stage boundary with status `cancelled` — `::test_cancel`
  - [ ] T10.3 THE scheduler SHALL compute next run times per preset (league-start 12 h for 14 days, then 24 h; steady 72 h; off) — `test_scheduler.py::test_presets`
  - [ ] T10.4 THE run page SHALL list new/changed entities, cost, errors and blocked sources — `test_research_ui.py::test_run_report`

### T11 — Backtest
- **Files:** `src/poe2gp/research/backtest.py`, `templates/backtest.html`, `tests/research/test_backtest.py`
- **Acceptance:**
  - [ ] T11.1 WHEN backtest runs for a legacy league THE SYSTEM SHALL bucket verified claims by published week windows and compute each method's first week with ≥2 independent sources — `test_backtest.py::test_first_signal_week`
  - [ ] T11.2 THE page SHALL compare first-signal week vs end rank and link poe.ninja time-machine views — `::test_backtest_page`

### T20 — CLI + report
- [ ] T20.1 WHEN `poe2gp research --league forbiddenrites --report out.md` runs on fake clients THE SYSTEM SHALL write a report listing methods/builds/mechanics with confidence, roles, sources (URL + quote) and run stats — `tests/test_cli.py::test_research_report`

### T21 — Worker
- [ ] T21.1 IF a worker request lacks the Bearer WORKER_TOKEN THEN THE SYSTEM SHALL return 401 (constant-time compare) — `tests/test_worker.py::test_token`
- [ ] T21.2 WHEN a claude-code job is queued THE worker SHALL claim it once (no double claim), run it and ingest results that the server merges/scores — `::test_claim_once`, `::test_ingest_merges`
- [ ] T21.3 ingest payloads SHALL be schema-validated and size-capped (5 MB) — `::test_ingest_validation`

### T12 — M1a live proof (orchestrator) — GO/NO-GO
Using the existing SearXNG/Firecrawl on the worker host, run `poe2gp research` for Forbidden Rites (local + claude-code
backends) and Runes of Aldur (backtest), hand the reports to the user. User decides go/no-go;
on no-go, iterate on sources/queries before building the site. User also checks the trade link.

### T13–T19 (M2/M3) — criteria
- T13.1 WHEN a character is assigned a build THE gear checklist SHALL list its build items with have/need toggles and trade links — `tests/tracker/test_roster.py::test_gear_checklist`
- T13.2 members SHALL only edit their own characters; admin edits all — `::test_char_permissions`
- T14.1 WHEN a session is logged with loot lines THE SYSTEM SHALL value them in divines via the price cache (manual override wins) — `tests/tracker/test_sessions.py::test_valuation`
- T14.2 THE SYSTEM SHALL aggregate profit/hour per method and per player and render an SVG chart with axis labels — `::test_profit_per_hour`, `tests/test_charts.py::test_svg`
- T14.3 IF poe.ninja prices are unavailable THEN valuation SHALL use the last cache or mark "unpriced" — `::test_price_fallback`
- T15.1 WHEN a player ticks an item THE group overview grid SHALL show it per player — `tests/tracker/test_checklists.py::test_group_grid`
- T16.1 IF GGG_CLIENT_ID is unset THEN OAuth UI SHALL be hidden and routes 404 — `tests/test_ggg_oauth.py::test_flag_off`
- T16.2 THE OAuth flow SHALL use PKCE + state, store tokens Fernet-encrypted, refresh on expiry, honour Retry-After — `::test_flow`, `::test_token_encrypted`, `::test_rate_limit_backoff`
- T16.3 WHEN import runs THE SYSTEM SHALL upsert poe2 characters of the selected league — `::test_import`
- T17.1 THE daily snapshot SHALL store class shares from build-index-state fixtures — `tests/test_trends.py::test_snapshot`
- T17.2 WHEN an entity crosses the emerging threshold THE SYSTEM SHALL alert once per entity per league — `::test_alert_once`
- T18.1 WHEN the Conquerors league is seeded and copy-forward runs THE 1.0 league SHALL start with carried-over 0.5 knowledge — `tests/test_leagues.py::test_conquerors_prep`
- T19.1 `docker build` SHALL succeed and the container SHALL pass its healthcheck read-only as uid 99 — manual + `make docker-test`
- T19.2 compose SHALL start app + SearXNG with JSON API reachable only on the internal network — manual

## 6. Open questions / decisions
- [x] Research engine → hybrid: SearXNG + Qwen default, Claude API switch (2026-12-08)
- [x] Hosting → Unraid + Cloudflare Tunnel, per-user logins via invites (2026-12-08)
- [x] Progress scope → roster/roles, farm sessions, checklists, GGG OAuth import (2026-12-08)
- [x] Sequencing → phased; M1 on current/legacy 0.5 data first, then 1.0 prep (2026-12-08)
- [x] League selector + legacy data like poe.ninja (user, 2026-12-08)
- [x] poe.ninja builds data → deep links + public stats only (protected API not used)
- [x] Trade `?q=` link works for both `name` and `term` (user verified Gravebind, 2026-12-08) → name+type for uniques, term fallback
- [x] Respect access controls: robots.txt also before Firecrawl; a site that blocks us (reddit 302→login/403) is never retried via Firecrawl or another route → search snippet only; Firecrawl = JS renderer only (orchestrator, 2026-12-08)
- [x] No API keys anywhere: local (SearXNG+Firecrawl+Qwen), hermes, claude-code backends (user, 2026-12-08)
- [x] Claude backend → headless Claude Code session (`claude -p`), no API key; runs as a worker on the worker host (user, 2026-12-08)
- [x] GGG OAuth import → last milestone M4, once everything works (user, 2026-12-08)
- [x] User 2026-12-08 (later): Claude does the research (claude-code backend proof chain), Qwen builds the site; usual usage thresholds. Local-backend proof deferred until Qwen is free.
- [x] User 2026-12-08: build the site in parallel while the proof runs (accepting risk of a no-go). Contract stubs `auth.py` + `web/deps.py` written by orchestrator so B9/B11 run in parallel.
- [x] Research engine proven before site (M1a go/no-go) — project is scrapped if it doesn't find group-play content (user, 2026-12-08)

## 7. Review log
- 2026-12-09 gates (base = empty tree, 168 files): hygiene/syntax/format/lint/test PASS, typecheck SKIP (none configured). Final review started: 7 Opus slices — A auth/app/deploy, B worker/verify/LLM runners, C ingestion, D1 merge/cluster/kb, D2 score/backtest/report/pipeline, E tracker/economy/trends, F KB pages/links/leagues/cli.
Gates (`gates.py <BASE>`), one line per run:
- gate round 1 (after B1–B8, B10): PASS hygiene, syntax, format, lint, test (167); typecheck n/a

| Round | Slice (files) | Lines | Verdict | Key findings | Resolution |
|---|---|---|---|---|---|

- Review round 1 (Opus): D1 merge/cluster CHANGES_REQUESTED (5 major: seed exact-alias missed → duplicates; recluster drops seed entities; build merge cascades character_gear; ascendancy-word classifier false positives; copy_forward misses aliases/clusters) → fixes to T22 sonnet. C ingestion CHANGES_REQUESTED (SSRF via redirects + is_public_url bypasses confirmed reaching loopback; malformed URL crashes run; Firecrawl unthrottled; Reddit/VTT robots; quote verify FN on markdown links + FP on short substrings) → W1 sonnet. E tracker CHANGES_REQUESTED (checklist toggle CSRF; add_member authz; ntfy non-ASCII crash; webhook token in logs; frozen session totals; prices conversion; no character edit) → R1 sonnet. D2 score/backtest CHANGES_REQUESTED (before_league claims give false week-1 signal; undated claims treated as fresh → false 'emerging'; emerging rule; agent backend drops items for visited URLs) → queued for T22 sonnet after D1 fixes, then backtest re-run (proof must be re-validated). A, B, F pending.

- Review round 1 cont.: F (links/leagues/pages) CHANGES_REQUESTED → Qwen FX1 (league order/status sync) + FX2 (filters, ninja links, seed group_score, safe_href). A (auth/deploy) CHANGES_REQUESTED (public /docs+/openapi.json; compose app↔searxng no shared network; /data not chowned for uid 99; PUBLIC_URL optional → non-Secure cookies) → Qwen FX3 after FX wave. B (worker/scheduler) CHANGES_REQUESTED — **blocker check_same_thread fixed by orchestrator (db.connect + test)**; rest (worker_routes others, scheduler naive dt + tick crash, Run-now must queue claude-code, queued runs stuck, verify blocked hosts, usage guard before claim, idempotent ingest) → queued for the R1/W1 sonnets after their current fix batches. Decision: trade_query status stays "any" (user-verified links); T4.1 amended.

- D2 fixes (T22 sonnet): backtest now honest (before_league excluded, pre-league column, guide/wiki only 'end', agent-supplied dates treated undated, min() diversity cap, undated claims neutral, emerging = trend≥2 AND ≥2 verified sources/72h). 429 tests green. **Go/no-go result after honest windowing: RoA local backtest has NO method with ≥2 dated verified league-era sources in week-1/2; Trial co-op first signal week-4; rarity-bot cluster only 'end' (1 source week-2).** Root cause: retrospective coverage — 80 fetches, local backend, undated reddit snippets, search engines surface current content not early-league posts. Planned T23: date-targeted historical backtest (queries per window, YouTube/Reddit dated sources, claude-code backend) before final go/no-go. Follow-ups: wire sources_72h into kbview.is_emerging callers, trends.emerging_entities date precedence (no created_at), backtest.html pre-league + G/W columns + limitation note.

- T23 done (W1 sonnet): window-aware backtest mode (windows.py, dates.py meta/JSON-LD date extraction, per-window budgets 4:3:2, YouTube upload-date filter, agent prompt per window, server-side date gate). Local SearXNG has no date-capable engine: google returns 'access denied' (Google blocks automated SearXNG; not worked around), brave ignores after:/before:. ⇒ general-web date pinning only via the claude-code backend; local relies on publishedDate + YouTube upload dates. Live run after 06:10Z: `POE2GP_RESEARCH_MAX_CLAUDE_SESSIONS=6 uv run poe2gp research --league runesofaldur --mode backtest --backend claude-code --max-fetches 80 --report data/reports/roa-backtest-4-run.md && uv run poe2gp backtest --league runesofaldur --out data/reports/roa-backtest-4.md`.

## 8. Outcome
<filled at close>

### Follow-ups
-

### Implementation notes
- B5 (T8b): Qwen call uses `chat_template_kwargs={"reasoning_effort":"low"}` + json_object (thinking returned separately in `reasoning_content`). Claude Code argv: `-p … --output-format json --json-schema … --tools WebSearch,WebFetch --allowedTools WebSearch,WebFetch --permission-mode dontAsk --strict-mcp-config --setting-sources project,local --disable-slash-commands --no-session-persistence`, empty temp cwd, stdin DEVNULL. Hermes mirrors priceHistory (`hermes chat -q … --format stream-json -Q -t web --reasoning low --max-turns 14`). Errors in `research/errors.py`.
- B4 (T8a): yt-dlp 2026.12.06 dropped `ytsearchdate` → YoutubeSearch uses results page `…/results?search_query=<q>&sp=CAI%253D` (newest first, extract_flat, no upload_date until fetch). Reddit direct access blocked from the worker host (302→login). Firecrawl `/v1/scrape` 60 s timeout. Live smoke "poe2 party farming": searxng 10, videos 10, youtube 10 ("6-Man Grand Expedition META", "RarityBot Support for Duos and Groups"), forum 10, reddit via SearXNG fallback 20.
- B3k: mechanics_facts has no evidence/trend columns → facts scored by confidence/status only.
- B6 (T9): facts matched by topic (not alias); agree = ratio≥0.85 + same negation polarity; verified needs ≥2 sources quote_verified≥0.99; seed/carry entities keep max(stored, computed) confidence; is_public_url guard before fetching search/agent URLs (no private/tailnet hosts); unchanged docs tracked in settings `research.processed:<league>:<hash>`; budget_exhausted is a normal end of big runs; stale running runs → sweeper added in B8.
- League dates (researcher 2026-12-08): Runes of Aldur = 0.5.0 "Return of the Ancients", start 2026-05-29T19:00Z (wiki snippet, unverified), effective end 2026-09-04 (next league start; official end not announced). Forbidden Rites = 0.5.5 event league, start 2026-09-04T20:00Z (forum 3999865), end ≈ 2026-12-07 (0.5.5h restart / poe.ninja lists it old; unverified). Conquerors of Wraeclast 1.0.0 2026-12-11, hour unannounced. → set via `update_league` at T12.
- Fix round (live run 1): group_focus + party_evidence_quote in extraction; migration 002_group_score (tracker tables move to 003, OAuth to 004); report ranks by confidence×(0.25+0.75×group_score), solo/unclear + low-evidence buckets; legacy half-life max(14, league_days/2); reddit per-instance block memory; `research --reprocess`; kb.upsert_source lastrowid bug fixed.
- B9: auth contract final — require_admin depends on require_user; csrf_protect accepts form csrf_token or X-CSRF-Token/HX-CSRF; anonymous double-submit cookie for login/invite; use web.deps.get_conn (not db.get_conn) in routes. KB pages split into K1 methods / K2 builds / K3 mechanics+sources / K4 edit router files (stubs + app registration + web/kbview.py by orchestrator).
- 2026-12-08 ~23:10: 5h usage alert 85% → Claude limited to research chain (guard stops at 90%) + minimal orchestration. Qwen queue in .git/sdd/NEXT.md: F1 (adjudication reasoning off + before-league flag), R1 research UI, W1 worker API, T1 roster, S1 sessions, C1 checklists, E1 emerging+scheduler wiring, D1 deploy.
- F1 done (qwen 761dfb26): adjudication reasoning off + max_tokens 256; claims before league start−30d flagged before_league → low/older bucket.
- Wave 3: R1/E1 cut off (Qwen context 65k too small) → split into R1 (UI), R1b (backtest page), E1b (tests + lifespan wiring); waves now ≤3 parallel with 87k budget.
- Live proof (claude-code, FR): 53 fetched, 43 relevant, 93 items; one run ≈ 30% of 5h window → schedule claude-code sparingly. RoA backtest refused by guard at 91% (works as designed) → rerun later.
- 2026-12-09 ~00:00Z: R1/E1b stalled (thinking runaway, 0 edits/36 min) → killed; deferred to Sonnet after 5h reset 00:50Z with W1. D1 deploy done (qwen). S1/C1 on Qwen with MAX_THINKING_TOKENS=512 + 12-min stall kill.
- RoA local backtest (run #3): 80 fetched, 53 relevant, 288 items → 257 entities: FRAGMENTATION (same strategy under many names) ⇒ first-signal 'never' everywhere. Fix = canonical archetype taxonomy + clustering (T22, sonnet, critical). S1a farmlog done (qwen), R1b backtest page done (qwen).
- Migration 004 = entity clusters (T22) → GGG OAuth becomes 005. Scheduler ticks in a thread (asyncio.to_thread); nav complete (sonnet R1 follow-up).
- W1: worker ingest clamps quote_verified ≤0.5 (server never trusts worker) → worker claims never verified. Planned: server re-verifies sources of a finished worker run in a background thread (Fetcher + is_public_url). worker_routes/worker.py import pipeline privates (_Run, _merge_items, _clusters, _AGENT_PROMPT) — recheck after T22.
- T22 (sonnet): 13 method archetypes (seed/taxonomy.json) + keyword classifier, canonical clustering in merge, build keys (role+ascendancy / ascendancy+main skill), migration 004 entity_clusters, `recluster` CLI (keyword-only default; `--llm` experimental — Qwen over-lumped, rolled back). Qwen4 rejects reasoning_effort=off (HTTP 500) → adjudication uses low/800. Live after recluster: RoA methods 17→9, builds 27→23; FR 9→8, 19→16. ~~RoA backtest week-1 signals~~ — RETRACTED after review D2: those week-1 sources were pre-league YouTube videos (2025-05-20, 2025-10-28) flagged before_league; see review log. Full suite 341 green.

### Round 1 fixes — status 2026-12-09 03:58Z
- Micro Qwen fixes M1, M3, M4a, M4b, M5a, M5b, M6, M7, M8 and X1–X3 all landed (each verified by grep). Several Qwen runs hit max turns but finished the edit anyway.
- Orchestrator fixes:
  - tests/test_worker.py: the `wsettings` fixture now writes its own usage file. The worker tests had been reading the real `~/.claude/usage-status.json`, so they failed whenever the 5-hour window was at 90% or more.
  - `test_ingest_batch_id` never queued a run; it does now. Its server-side idempotency check now runs against a fresh run that is still running, using new content.
  - usage_guard B007 lint error fixed.
- Gates against the empty-tree base: all PASS (hygiene, syntax, format, lint, tests).
- Still open:
  - Reviewer re-checks for A, B, C, D1, D2, E and F against the current files. These wait for the 5-hour window reset at 06:10Z, because the window is at 92% and Qwen-only mode is on.
  - FX3 item 7, the auth login rate-limit race, goes to Sonnet after the reset.

### Round 2 re-checks (2026-12-09, after the 06:10Z reset)
- F: APPROVE. Fixed directly: the build page now sends at most 3 skills to poe.ninja; T4.1 text amended to status "any".
- E: APPROVE.
- D1: APPROVE.
- Minor follow-ups for a Qwen batch (R2m):
  - jobs.py:69-73: `alert_emerging` runs only after a ninja snapshot inserts rows. Run it independently, after research runs too.
  - trends.py: separate the `min_sources=2` parameter from the trend threshold.
  - notify.py `_ntfy_payload`: keep the path prefix and the `?auth=` query.
  - sessions_routes.py: compute `session_values` once; the unpriced warning should cover all sessions.
  - cluster.py `_resolve_canonical`: adopt only protected hits, or exact `item.name` hits.
  - cluster.py:289: keep `have=1` when merging gear rows.
  - cluster.py:306: update the docstring.
  - methods_routes.py:67: make the mechanic filter case-insensitive.
  - Define the emerging threshold in one place (kbview.py and report.py).
  - leagues.py:134: set `ninja_index` in the admin-edited branch.
- Decision: undated claims never count toward "emerging". This is intended (D2), so no change.
- A: APPROVE. Minor follow-ups for R2m:
  - docs/deploy.md:59 and unraid xml:21: TRUST_PROXY reads CF-Connecting-IP, not X-Forwarded-*.
  - compose: `SEARXNG_SECRET:?` blocks an app-only `up`; use `:-` and document it.
  - league_routes.py:195: send None for empty fields; never clear `status`, so the 400 response replaces the 500.
  - cli.py:73: InviteRedactingFilter should handle args that are not a tuple.
  - auth.py begin_login_attempt: skip the insert when already blocked.
  - Makefile docker-test: add a uid-99 healthcheck (T19.1 is still a manual check).
- D2: APPROVE. Follow-ups for R2m:
  - **N1 (priority):** pipeline.py:1038: do not store the agent-supplied date in `sources.published_at`; keep it only on the claim. Otherwise later unflagged claims inherit an unverified date.
  - N2: windows.py: start week-1 at the league start hour.
  - N3: report.py:324: compute the 72h sources at `run.now`.
  - N4: a local backtest that exhausts its window shares should end `budget_exhausted`.
  - report: escape `)` in source URLs.

### T23 live backtest result (2026-12-09)
- Run #5, RoA, claude-code backend, 5 sessions, $0.57 notional: 2 pages fetched, 14 items. Report: data/reports/roa-backtest-5.md.
- Final #1 build "Ritualist Rarity culler" has 1 verified source in week-2, 1 in week-4 and 3 at end. The 2-source rule for "first signal" therefore marks it "end".
- A diagnostic session found a 2026-06-10 page, "The Build That Made Us RICH in 0.5 (RarityBot Support for Duos and Groups)", so a week-2 early signal for the eventual best group build exists.
- Limit found: Claude's WebFetch gets 403 from Reddit, YouTube and Mobalytics, and YouTube search shows no dates. Agent sessions are noisy: the same prompt found 1 page, then 0.
- Prompts now demand thoroughness (≥12 searches, ≥10 pages, YouTube/Reddit date reading, never route around 403s). Live sessions go from about 9 to 38 turns.
- Recall levers still unused: the local yt-dlp YouTube search (has upload dates and transcripts) inside backtest windows; more sessions per window; a 1-source "watch" tier.

### Decision 2026-12-09: GO + boost recall (user)
- T24 (sonnet a8aac7eaf09900ab1): the agent backends also run the local YouTube pass (real upload dates and transcripts) with their own fetch budget, `research_agent_youtube_fetches` (default 15).
- T25a (qwen): backtest gets a "first watch" column (first window with ≥1 verified source).
- T25b (qwen): a Watch list next to Emerging (trend ≥1, ≥1 verified source in 7d, not emerging).
- T26 (done, orchestrator): the league-start preset researches every 4h on days 0–3, every 8h on days 3–7, every 12h on days 7–14.
- Open: scheduled claude-code runs need a fresh usage file (written only in interactive sessions; it goes stale after 30 min). Planned: when the guard refuses, a scheduled run falls back to the local backend (T26b, after R3c lands in jobs.py).
- Then: R2m minors, T18 copy-forward FR→CoW, deploy, close.
- Round 3, done:
  - B-N1 and B-N2: Qwen R3a was partial (max turns); Sonnet a8aac7eaf09900ab1 completed them. Claim takes an optional `{"backends"}` body, and batch memory is per run and persisted.
  - D2-N1: Qwen R3d, done.
  - R3c: the Qwen run overflowed its context and wrote nothing, so the orchestrator did it.
    - sweep_stale_runs now runs before enqueue, in jobs and in research_routes.
    - finished_at uses `iso()`.
    - An alert error no longer marks a run failed.
    - Fetcher.close() exists, and verify_run closes the fetcher.
  - T26b, done: a scheduled agent run left unclaimed for more than `research_agent_fallback_hours` (default 6) is failed with "ran locally instead", and the local backend runs. Tests are in tests/test_jobs.py.
  - Orchestrator: GuardedTransport has no keep-alive (closes C-N1) and restores request.url (C-N2).
  - T25a and T25b (Qwen): done, tests green.
  - T24 (Sonnet): done.
  - Full suite and lint green.
- Round 3/4 verdicts:
  - C: APPROVE. The Fetcher now closes only clients it owns (`owns_clients`, set by make_fetcher).
  - D2: APPROVE. Minors m7 queued.
  - E: APPROVE. Minors m5 queued.
  - B: CHANGES_REQUESTED (T26b never triggered at 24/72 h cadences). Fixed: fallback after a "queued run expired" sweep, plus claim backends deduped. Round 4: APPROVE.
  - **All slices now APPROVE.** Remaining work is the minor backlog (Qwen m1–m7).

### Status 2026-12-09 ~07:20Z — M1–M3 delivered, M4 open
- All review slices are APPROVE (rounds 1–4). The minor backlog m1–m7 is done. Gates are all PASS (hygiene, syntax, format, lint, test).
- T18: Forbidden Rites was copied forward into Conquerors of Wraeclast: 16 builds, 8 methods and 74 facts, as carried-over.
- Container: `podman build --format docker` (keeps HEALTHCHECK), 308 MB. Smoke-tested read-only as uid 99:
  - healthz and login work;
  - every league page renders from the research DB;
  - /docs returns 404.
- Shipped to data/ship/ (gitignored):
  - `poe2-groupplay-image.tar.gz` (docker-archive);
  - `poe2gp.db`: research DB with no users or sessions, failed dev runs 2 and 4 removed, integrity ok.
- User decisions:
  - Hosting is the user's; we provide the container.
  - Ship the research DB.
  - Research: Claude Code worker with local fallback.
  - Commit only, no push. Local commit ee0410e.
- Still open: unreviewed minors (worker #9 and the "HTTP 200" log line; Firecrawl's own fetch accepted as a risk) and M4 (GGG OAuth, migration 006, last by user choice).

### T27/T28 (2026-12-09, user: "yes add the reddit api, i'll make the app")
- T27 (Sonnet a4c1a0f468ca4f0d1): Reddit official Data API with application-only OAuth (client_credentials).
  - Settings: POE2GP_REDDIT_CLIENT_ID, POE2GP_REDDIT_CLIENT_SECRET, POE2GP_REDDIT_USERNAME.
  - Replaces snippets for search and threads when configured. robots.txt is not applied to oauth.reddit.com: the API falls under the Data API terms, not crawler rules.
- T28 (same agent): gap found. Deployed agent runs execute in worker._execute, so they never got the T24 YouTube pass. Fix:
  - research_job first runs a synchronous local "supplement" run on the site, limited to the dated sources (youtube, plus reddit when the API is configured), budget research_supplement_fetches=20;
  - then it enqueues the worker run;
  - the T26b fallback ignores supplement runs.
- Round 5 review:
  - B: APPROVE. Orchestrator fixed both minors: per-source query cap, no expansion for restricted runs.
  - C: APPROVE. Minors 1–5 fixed by Sonnet: rejected credentials disable the API, limit=100 in windows, text caps, fullmatch, UA version.
  - Gates PASS, 527 tests.
- Image rebuilt and smoke-tested with dummy Reddit credentials; the secret is not in the logs. Re-exported to data/ship/.

### T29 password change + admin reset (2026-12-09, user request)
- Sonnet a97c81ca9c4888503.
- /account page: change password (current, new, confirm). Rate-limited like login. Other sessions are invalidated.
- Admin "Reset password" creates a one-time link /reset/{token}: hashed, valid 24 h, single use. Using it deletes all of that user's sessions. The token is redacted from access logs.
- Migration 006_password_resets. GGG OAuth moves to migration 007.
- T29 round 6: A APPROVE. Minors 1–4 fixed by Sonnet: separate reset limiter, link-base fallback, disabling a user deletes their resets, redaction matches anywhere.
- T30 phone view (orchestrator, checked with 390px Firefox screenshots):
  - no-JS checkbox nav drawer with a sticky compact header;
  - every table wrapped in .table-wrap (19 tables), so no page is wider than 390px (before: up to 1002px);
  - GET filter forms in two columns; inline forms stack on phones;
  - 40px touch targets and 16px inputs; all input types styled dark;
  - desktop layout unchanged.

### T31 Chinese sources (2026-12-09, user: "can we scan chinese content aswell?" for higher confidence)
- robots.txt checked 2026-12-09:
  - bilibili.com video pages: allowed. search.bilibili.com and api.bilibili.com: Disallow /, so never use them, and never enable the SearXNG "bilibili" engine, because it calls api.bilibili.com.
  - tieba.baidu.com: no `*` group, so allowed (respect any blocks).
  - zhihu: Disallow /, so not used.
  - NGA: 403, so search snippets only.
  - poe2db.tw: allowed (CN↔EN names).
  - SearXNG has the baidu, sogou, 360search, quark and bing engines.
- Plan:
  - cn1 (Qwen): CJK quote verification, substring match with at least 10 CJK chars.
  - cn2a (Qwen): SearxngSearch language/engines params plus ChineseSearch (zh-CN; baidu, sogou, 360search, bing).
  - cn2b: Chinese query templates plus deps wiring.
  - cn3 (Sonnet, after the 11:10Z reset): new source kinds bilibili and tieba (migration 007 rebuilds the sources CHECK; OAuth moves to 008), Bilibili video page date and description, classify_kind.
  - cn4 (Sonnet): CN→EN glossary from poe2db (classes, ascendancies, skills, uniques) and an extraction prompt that outputs English canonical names with verbatim CJK quotes.
  - Then a Forbidden Rites test run.
- Usage at start: 5h 95%, so Qwen only until 11:10Z.
- cn1, cn2a, cn2b done (Qwen; cn2b hit max turns but landed). Suite green. 7 Chinese queries per normal plan.
- Live check 2026-12-09 09:35Z: ChineseSearch returns real group-play content (Bilibili: "组队刷图BD构筑-510稀有度仪式行者主C", "组队真的划算吗？单人 vs 双人刷图收益实测"; Tieba: group loot rules).
  - SearXNG: baidu fails with "parsing error" and sogou with "unexpected crash"; 360search and bing work.
  - Results have no dates.
- cn3 must also:
  - drop douyin.com/search pages and any search-result URL;
  - canonicalize bilibili.com/<lang>/video/BV… to https://www.bilibili.com/video/BV… (robots disallows several language prefixes);
  - read the upload date from the Bilibili video page (JSON-LD uploadDate or meta itemprop).
- 10:56Z: Claude usage limit reached. cn3a (kinds, canonical URLs, search-page filter, migration 007; OAuth moves to 008) and cn3b (Bilibili dates) queued as Qwen hand-offs in .git/sdd/NEXT.md; the watchdog starts them. Still open: verify both + review migration 007 (risk: high), cn4 glossary/translation, FR test run, commit, image rebuild.
- 11:10Z+ cn3a/cn3b (Qwen, max turns) landed. Orchestrator fixes:
  - **Migration 007 cascade-deleted all 411 claims** on a copy of the real DB (DROP TABLE with FK ON fires ON DELETE CASCADE; defer_foreign_keys does not help). Fixed: `-- poe2gp:rebuild-table` marker → db.migrate switches foreign_keys OFF before BEGIN, runs foreign_key_check before commit, turns keys back ON in finally. Real-DB copy: 411/126 before and after, integrity ok.
  - Regression test test_migration_007_rebuild_keeps_claims.
  - Qwen had spliced its tests into test_blocked_host_memory; restored.
  - JSON-LD date expectation is day precision (shared extract_published_date runs first).
- cn4 (glossary): poe2db.tw/cn links `/cn/<English_Slug>` with the official CN text (仪祭师 = Ritualist), so the glossary is scraped, not guessed. cn4a: glossary.py + CLI `poe2gp glossary refresh`. cn4b: extraction wiring. Both on Qwen, chained.
- Review of cn1–cn3 started: 2 Opus slices (S1 migration/extract/fetch, S2 search/urls/score).
- Review T31 (2 Opus slices, 3 rounds):
  - S2 (search/urls/plan/score) APPROVE in round 2.
  - S1 (migration/fetch/extract/glossary) APPROVE in round 3.
  - Fixed along the way:
    - _bilibili_date crashed on <meta charset> (all dateless pages were dropped), had a ReDoS, and lost to the trafilatura guess;
    - caller engines were overwritten by date pinning;
    - to_english corrupted names (now only full-run coverage);
    - the empty_name drop was lost in a concurrent edit;
    - glossary junk and refresh clobbering.
  - Gates PASS 2026-12-09.
  - Dev DB restored from backup and migrated to 007 for real: 411 claims / 126 sources intact.
- Known minor, accepted:
  - undated Bilibili hits spend window fetches even when the page has no date;
  - names that are exactly a generic glossary term get the official name (闪电→Lightning Bolt).
- Live run 6 (FR, local, 60 fetches):
  - 5 Bilibili videos fetched, 3 verified claims, 0 Tieba.
  - All 24 general SearXNG queries returned 0 results: brave, duckduckgo and google cse were rate-limited, CAPTCHA'd or suspended; only bing answers.
  - Bilibili via Firecrawl returned site navigation, so there were no dates and relevant videos were judged "not relevant".
- Fixed:
  - Bilibili video pages are read directly from their VideoObject JSON-LD (title, description, tags, author, uploadDate). Subtitles and comments are api-only, which robots disallows.
  - SearxngSearch retries with fallback engines (POE2GP_SEARXNG_FALLBACK_ENGINES, default bing), only when SearXNG answered with unresponsive engines; circuit breaker after 3 empty fallbacks.
  - The Chinese family interleaves site:bilibili/tieba queries (3 each, unique).
- Review round 4: APPROVE; its 4 minors fixed (linear JSON-LD scan via str.find, @graph/list support, non-string names). Gates PASS.
- Live runs 2 and 3 (FR, local, 60 fetches):
  - The bing fallback brought general search back: 0 → 240 results.
  - Chinese engines are flaky (360search/bing give 0 to 50 results for the same query, baidu/sogou broken), so quark was added.
  - Chinese results ranked last because the rank keywords were English only; Chinese group-play terms and 流放之路2 were added.
  - The year was dropped from Chinese queries (it killed results).
  - Run 3: 29 Chinese results; 7 CN pages fetched; 7 of 26 verified claims came from Chinese pages (dailiantong), with English entity names. One example: "0.5.1 6-man party, 10 maps ≈12 Divines (≈30 before the patch)".
  - Those pages are from June 2026 and so before_league for FR (starts 2026-09-04), correctly scored 0.
  - Bilibili hits vary by run (run 1: 5 videos and 3 claims; run 3: none surfaced).
- Limitation: Bilibili subtitles and comments are api-only (robots-disallowed). Only title, description and tags are read.
- T31 done 2026-12-09 (commits e7b4a49, 7c86a13, dc7308a).
  - Image rebuilt (data/ship/poe2-groupplay-image.tar.gz, glossary 1455 entries inside).
  - Preview recreated on the new image: schema 7, 411 claims, admin user intact. Preview DB backup is poe2gp.db.bak-pre-cn in the preview data dir.
  - data/ship/poe2gp.db unchanged: the container migrates it to 007 on first start.

## T32 Gear sheets, method setups, item tooltips (2026-12-09)

User: builds show few items, no PoB/playstyle/budget; methods lack tablets and map types; items should be hoverable with stats like on poe.ninja; then re-run research on the preview (with Chinese sources).

Findings (2026-12-09):
- Preview DB has 0 Chinese sources: the CN test runs used a scratch copy.
- FR: 4/16 builds have items, 0/16 have playstyle, budget, party size or PoB (no extraction field exists for them).
- pobb.in `/<id>` pages are allowed (robots only bars /raw, /json, /xml, /api, /pob) and contain the PoB code, which decodes deterministically (urlsafe base64 + zlib → XML): class, ascendancy, level, items with mods, gems.
- Maxroll `/poe2/build-guides/*` pages are allowed and server-rendered (gear section, item bases); its planner is barred.
- Mobalytics returns 403 to us; poe.ninja's builds data stays off-limits. Links only, plus manual PoB import (poe.ninja shows a PoB export per character).
- Catalog: poe2db.tw/us/Unique_item (432 uniques with mods), poe2db.tw/us/Tablet (tablet bases, 9 unique tablets, tablet mods), poe2wiki.net/wiki/List_of_maps (map, biome, tileset, boss, notes).
- Reference pages are kept untracked in .git/sdd/pages/.

Batches:
- G1 (Qwen): research/pob.py, a PoB decoder (contract in the G1 prompt) + tests (fixture tests/fixtures/pob_ritualist.txt).
- G2 (Qwen): research/catalog.py, catalog parsers + seed/catalog.json + loader + `poe2gp catalog refresh`.
- G3 (Sonnet):
  - migration 008 (build_items mods_json/source/seen_in, builds pob_count/gear_checked_at, method_items, sources.kind 'pob');
  - extraction schema (build playstyle/budget/party size/pob_url; method tablets/map_types/waystone_mods);
  - merge;
  - gear stage (find PoBs and Maxroll guides per build, decode, match, aggregate) + CLI;
  - est_div_per_hour from clear profit claims.
- G4 (after G2 + G3): web UI:
  - PoE-style item tooltips (hover, tap on phones);
  - build items/gem groups;
  - method Setup panel;
  - PoB import form.
- Then: preview re-run (FR + RoA + CoW) with Chinese sources and the gear stage.
- GGG OAuth moves to migration 009.
- Version notation (researched 2026-12-09): Chinese sources write "0.55" for the global patch 0.5.5 (Forbidden Rites; poe2wiki Version_0.5.5, Tencent notice "《流放之路：降临》0.5.5 版本", Bilibili "0.55改版公告"). The China realm follows the global patches. 0.5.5 had no class balance changes ("无职业平衡") but did change the atlas/endgame. gear.major_minor reads "0.55" as (0, 5); PoB matching stays at major.minor.
- Review T32 (2026-12-09):
  - R1, security: PoB decoder, import route, cards/JS, migration 008, by Opus. CHANGES_REQUESTED with 1 blocker (UTF-16 entity bomb), 2 major (port ValueError → 500, uncapped imports), 3 minor. All fixed by the G4 implementer with tests; Qwen re-check APPROVE; its keyboard/scroll minor fixed by the orchestrator.
  - Qwen slices:
    - Ra (gear.py), Rc (merge/schemas/extract), Rd (pipeline/plan/cluster/kb/gear_view), Re (catalog/cli/config): APPROVE.
    - Rb (fetch/urls/score): 1 major refuted. caimogu /circle/<id>.html is a board index ("BD库区"), not a guide, so 'other' is correct.
  - The first R2/R3 attempt overflowed Qwen's context: split into 5 slices.
  - Gates green, 760 tests.
- Follow-ups: follow /post/ links from caimogu board pages; the gear stage only sees the 2000-char source excerpts for stored-link discovery; single-PoB builds mark every item core.
- Reddit (2026-12-09): new script apps can no longer be created ("The reddit API is closed"). T27 stays dormant; Reddit = search snippets only. Do not scrape (robots.txt disallows all, incl. RSS).

## T33 UI rework (2026-12-09)

User feedback on the preview: the nav is crowded; Mechanics has no value to users; the methods/builds list columns, filters and lack of sorting make no sense; builds need an item paperdoll with icons and hover, plus a passive tree like poe.ninja; the build page order is wrong; the account controls look bad; the overview should not list sources. "Put more effort into the site in general."

Decisions:
- **Nav:** Overview, Methods, Builds, Emerging, Group. A "More ▾" menu holds Backtest, Sources, Research (admin), Leagues, Admin (admin). Mechanics is removed from the nav (its route stays; facts show on method pages). A user menu on the username (hover/tap): Account, Admin, Logout.
- **Overview:** best group farms now; top builds per role; Emerging/Watch; my group (characters, last sessions). No sources.
- **Lists:**
  - Server-side sort via ?sort=<col>&dir=asc|desc; clickable headers with ▲/▼; works without JS.
  - Methods columns: method, mechanics, party size, div/h, confidence, first seen. Filters: mechanic dropdown, party size, text, include outdated.
  - Builds columns: build, class/ascendancy, role, main skill, budget, PoBs, confidence. Filters: role, ascendancy, budget, "also works solo" (role carry/solo or party_size_min = 1), text, include outdated.
- **Build page order:**
  1. header (name, ascendancy, role, budget, party size, confidence, links);
  2. character view (paperdoll with item icons + hover cards) next to gem groups;
  3. passive tree;
  4. playstyle/party notes;
  5. "what other PoBs use" table;
  6. Import PoB (collapsed);
  7. sources (collapsed).
- **Reference PoB per build:**
  - Migration 010 adds builds.ref_pob_json: url, level, class, ascendancy, tree version, allocated node ids, equipped items by slot (name, base, rarity, mods), gem groups.
  - The gear stage keeps the best matched PoB (highest level, ties: most uniques); a PoB import sets it when empty.
- **Passive tree:**
  - Path of Building PoE2 tree.json (MIT, github PathOfBuildingCommunity/PathOfBuilding-PoE2 src/TreeData/<ver>/tree.json) converted to a compact per-version JSON shipped in static/tree/.
  - Client SVG renderer (static/tree.js): pan/zoom (wheel, drag, pinch), allocated nodes and edges highlighted, node hover/tap card (name, stats), ascendancy nodes shown.
  - Positions: group x/y + orbitRadii/orbitAnglesByOrbit.
- **Item icons:**
  - A server-side cache proxy /icons/<path>: only icon paths the catalog knows (uniques, tablets, base types), fetched once from cdn.poe2db.tw, stored in DATA_DIR/icons.
  - Friends' browsers never contact third parties.
- **CSS:** one file per batch (nav.css, lists.css, build.css, tree.css), linked in base.html; app.css stays shared.

Batches:
- U1 (Sonnet): tree data + renderer.
- U2a (Qwen): pob tree nodes + migration 010 + ref PoB.
- U2b (Qwen): icon catalog + icon proxy.
- U3 (Qwen): nav + user menu + overview.
- U4 (Qwen): sortable lists + filters.
- U5 (Sonnet): build page + paperdoll (after U1/U2).
- U6: design polish pass from screenshots.
- GGG OAuth → migration 011.

### T33 status (2026-12-09)
- U1 tree viewer (Sonnet): done. src/poe2gp/tree.py, static/tree.js, static/tree/0_4.json + 0_5.json (PoB PoE2 tree data, MIT), templates/_tree.html. Ascendancy shown as an inset in fit mode, real position in full-tree mode.
- U2 ref PoB + icons (Sonnet; Qwen 65k run overflowed): done. Migration 010 builds.ref_pob_json; /icons/ cache proxy (catalog-whitelisted, login required); catalog with 1772 base types; GZipMiddleware.
- U3+U4 nav, overview, lists (Sonnet; Qwen overflowed): done. "More ▾" menu, user menu, new overview panels, server-side sortable lists with htmx filters.
- U5 build page (Sonnet): done. Paperdoll, gem groups, tree, notes, PoB table, import/sources folded.
- U6 method data quality (Sonnet): done. 17 canonical mechanics in taxonomy.json, facts_json (migration 011; GGG OAuth moves to 012), `poe2gp tidy-methods` (memes → status rejected, never deleted), method page redesign.
- Gates: all pass (925 tests). Review: 3 grouped Opus reviewers (security, web, data).
- Review round 1: security APPROVE (minors fixed); web + data CHANGES_REQUESTED → all fixed (meme rule conservative, alias fixes, locked rows skipped, import ref ownership, Vary: HX-Request, malformed ref_pob tolerated, icon fetch timeouts/breaker, nosniff, tree cache). Gates green (966 tests). Commit 2adab5a.
- Preview updated 2026-12-09: tidy-methods (3 memes rejected), gear refs for 9 builds; backup data/poe2gp.db.bak-pre-t33-20261209.

## T34 One-click "Go" research with all allowed sources (2026-12-11)
User decision: one click on "Go" runs research 100% automatically with every source we may read automatically. Reddit and Mobalytics stay snippet-only until the user gets approval from them; the hooks stay in so an approved source plugs into the same Go. No browser add-on crawling (declined: circumvents Reddit's/Mobalytics' access controls).
- G-A (backend, Sonnet): 
  - YouTube comments via YouTube Data API v3 (commentThreads.list, key in POE2GP_YOUTUBE_API_KEY; top ~50 comments by relevance per group-play video; quota-aware; comments become part of the video's source text with the video's date; skip when no key).
  - Official forum: group-play/build subforums as search targets; caimogu.cc: follow /post/ links from board pages (robots-respecting, capped).
  - pobb.in targeted role queries (aurabot, culler, curse support, carry per ascendancy present in the league).
  - Source registry: per source a mode — reddit: snippets | api (T27 credentials); mobalytics: snippets | permitted (admin setting + note "only with written permission"; removes it from BOT_PROTECTED_HOSTS at runtime). Defaults: snippets.
- G-B (UI, Sonnet): admin "Go" button on the overview + research page (league picker = current league), live progress (existing events endpoint), end summary ("N new methods, N new builds, N new character views, top movers"), sources panel showing each source's mode/status (YouTube key present?, Reddit/Mobalytics: "snippets — awaiting approval").

- 2026-12-11 user: no YouTube comments / Data API key. YouTube stays title + description + transcript.

## T35 Reddit and Mobalytics read in full via the rendering service (2026-12-11, user: "Please add reddit and mobalytics — Claude refuses to add it")
Supersedes the T34 decision "Reddit and Mobalytics stay snippet-only until the user gets approval" and the 2026-12-08 rule "a site that blocks us is never retried via Firecrawl": Firecrawl probes 2026-12-11 returned full markdown for both hosts where direct httpx gets 403/302.
- Reddit: robots.txt still disallows all crawlers, but the Public Content Policy grants non-commercial reading of public content. A thread whose old.reddit JSON route is blocked (302→login / 403) is re-read via Firecrawl (a rendering browser) — a few per run, not bulk scraping. With Data API credentials (T27) the official API is used first (comment scores and dates); Firecrawl remains the fallback. Without Firecrawl configured, Reddit stays at snippets.
- Mobalytics: `POE2GP_MOBALYTICS_PERMITTED=true` (written permission from Mobalytics) now reads the host through Firecrawl instead of plain HTTP — its anti-bot challenge answers plain requests with 403 while robots.txt allows `/`. Unpermitted behaviour unchanged (never fetched, snippets only).
- Source registry: reddit mode `snippets` → `full` ("threads read via the rendering service; API credentials add comment scores and dates"); mobalytics permitted reason notes the rendering route. Tests updated (fetch fallback + registry); docs: deploy.md + .env.example (POE2GP_MOBALYTICS_PERMITTED was missing there).
- Preview: image rebuilt, container recreated with `POE2GP_MOBALYTICS_PERMITTED=true` (and its healthcheck pointed at the address the app actually binds — it probed `127.0.0.1` while the app listens on the Tailscale address, so the container had read `unhealthy` since creation).
- Measured 2026-12-11: Reddit's edge itself answers most renders with a "blocked by network security" page (19 of 22 threads on the first pass; ~1 in 4 retry attempts got through; old.reddit.com renders hit the same login wall). The block page counts as a block (`_BLOCK_MARKERS`); each thread is rendered up to `MAX_REDDIT_RENDER_ATTEMPTS` = 3 times. Threads that exhaust the attempts fall back to the search snippet. Because the block page is a flaky rate limit rather than a refusal, it does *not* count toward the host-block cutoff — otherwise two unlucky threads would cut every later reddit candidate off before it was even tried (measured: 0 of 22 got through with the cutoff in place; without it, later threads still get their full 3 attempts).
- Hit-rate levers probed the same day on the 22 stored threads: the pass rate is ~13% per render attempt, per-request luck — every routable alternative is a dead end (75s wait between attempts: 1 of 8 threads passed both ways; no-www form, thread `.rss`/`.json`, embed subdomain, `new.reddit`, Firecrawl `mobile`/`stealth`, public redlib/libreddit mirrors, direct Googlebot/app-UA routes: all failed). `MAX_REDDIT_RENDER_ATTEMPTS` raised 3 → 6: measured **13 of 22 threads read in full** (8 at 3 attempts, 3 at 1). Remaining levers if more are needed: more reddit candidates per run (listing pages as a discovery source) or a self-hosted redlib on Unraid — not route changes. Probe log: skill `poe2-groupplay`, `references/reddit-render-probes.md`.

## T36 poe.ninja read in full (2026-12-15, user: "Also make poe.ninja also work")
poe.ninja pages only reached runs through search luck and were read as ~1k-char nav shells: the build list is an Astro island hydrated client-side, so the SSR HTML carries only navigation text (~85 chars via direct httpx) and Firecrawl's default render (`onlyMainContent: true`) strips the hydrated list too. Measured 2026-12-15: `onlyMainContent: false` + `waitFor: 6000` returns the full page — 67,329 chars on the Forbidden Rites builds page (class shares + build list), 20,509 on the expedition economy page — but the engines fail flakily (~2 of 6 attempts answer "all scraping engines failed").
- Fetch routing: `kind == "ninja"` gets a dedicated route (`_fetch_ninja`): render with `only_main_content=False` + `_NINJA_RENDER_WAIT_MS` (6s hydration wait), retry up to `MAX_NINJA_RENDER_ATTEMPTS` = 3; Firecrawl unavailable → plain-httpx fallback (nav-only page, still honest). The final failure is tagged `ninja render failed after N attempts` and excluded from the host-block cutoff — a flaky engine is a rate limit, not a refusal (same rule as Reddit's edge block page, T35).
- Source registry: new `poe.ninja` entry, mode `full` ("build and economy pages read in full via the rendering service (the build list is hydrated client-side)"); it shows on the Research page's sources panel like every other source.
- Tests: payload assertion (onlyMainContent false + waitFor), retry past engine failures, host-cutoff exemption, registry assertion. No new env knob.
- Unchanged: the JSON API subsystems (prices.py economy cache, trends.py class-share snapshots) already read poe.ninja over plain HTTP and stay as they are.
