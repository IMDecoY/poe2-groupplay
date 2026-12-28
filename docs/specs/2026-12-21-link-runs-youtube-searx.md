# Link runs + YouTube search via SearXNG

**Status:** A–C, E done 2026-12-21; D queued (waiting for the user's go) · **Base:** e1b6e08 · **Mode:** usage 100 % → Qwen only (implement + review)

## Why
Snap's "Party Builds for POE2 1.0" (youtube 0K_bOE_ExX0) was never found, and there is no way to hand
research a known link. The YouTube search scraped youtube.com/results, which YouTube's robots.txt
disallows.

## A. Link runs
- A1 WHEN a run is started with seed URLs (CLI `poe2gp research --league X --url U [--url U2 ...]`,
  or the site form), THE SYSTEM SHALL store them in `research_runs.seed_urls_json` (migration 020)
  and fetch/extract/merge/score ONLY those URLs: no planning, no search, no site watch, no gear pass.
- A2 Seed URLs: http(s) only, max 10, deduped by canonical_url; invalid ones rejected with a clear
  error (CLI exit 2 / form error). They go through the normal Fetcher (robots, SSRF, host blocks).
- A3 A seed URL already in `sources` is re-fetched and re-extracted (as `--reprocess` does), so a
  hand-given link always gets processed.
- A4 Site: research page gets a "Research specific links" textarea (one URL per line) + button
  (admin only, CSRF) → POST `/l/{slug}/research/links` → queues a local run with the seeds,
  same busy/409 rules as `/research/run`. Run detail shows the seed URLs.
- A5 Run stats record `seed_urls` (count) and the report lists them.

## B. Example characters on builds
- B1 BuildItem gains `character_urls: list[str]` (max 3). Extraction keeps only poe.ninja PoE2
  character URLs (`https://poe.ninja/poe2/...character/...`) that appear verbatim in the page text
  (same rule as pob_url); others are dropped.
- B2 Extract prompt: "character_urls: poe.ninja character links the source gives for this build
  (e.g. in a video description), verbatim".
- B3 Merge unions them into `builds.character_urls_json` (canonical, max 6, oldest kept first).
- B4 Build page shows them as "Example characters (poe.ninja)" links (rel=noopener, external).
  poe.ninja pages are NOT fetched (no permission) — links only.

## C. YouTube search without youtube.com/results
- C1 `YoutubeSearch` default search = SearXNG `categories=videos`, keeping only youtube.com/watch
  and youtu.be results (canonical watch URL), upload date from the result's publishedDate when
  present. `_default_ytdlp_search` and `_YT_SEARCH_URL` are removed. Injection hooks
  (`search_fn`, `info_fn`, `max_probe`) and window filtering stay.
- C2 deps.py builds `YoutubeSearch(searx=...)` from the shared SearxngSearch.
- C3 deploy/searxng/settings.yml disables SearXNG's `youtube` engine (it scrapes /results);
  bing/duckduckgo/brave video engines still return YouTube links.

## Tasks
| ID | Batch | Files | Runner | Status |
|---|---|---|---|---|
| M | migration 020 + test_db | migrations/020, tests/test_db.py | me | done |
| Y1 | C1–C2 | research/search.py, research/deps.py, tests/research/test_search.py, test_windows.py, test_security.py | Qwen a17139b7 (+ my fix: time_range, 2x fetch) | done |
| L1 | A1–A3, A5 | research/pipeline.py, cli.py, tests/research/test_link_runs.py | Qwen 3999c74e (compaction failed; tests verified by me) | done |
| L2 | B1–B4 | research/schemas.py, research/extract.py, research/merge.py, kb.py, templates/build.html, tests | Qwen 5865dcbf (compaction failed; verified; + my fix: fragment-free names) | done |
| L3 | A4 | web/research_routes.py, templates/research*.html, tests/test_research_links_page.py | Qwen 9527ee73 | done |
| C3 | settings.yml | deploy/searxng/settings.yml (+ live config) | me | done (live SearXNG restarted, backup settings.yml.bak-2026-12-21) |

## Review log
- Gates PASS (format, lint, full suite). Usage 100 % → 3 Qwen reviewers (RV1 b8ebc0fd, RV2 05882849, RV3 e626853d): all APPROVE, minors only.
- Applied minors: seed cap counted after dedupe; SearXNG results labelled engine "searxng"; build page renders only https://poe.ninja/ character links. Left: loose "/character/" match (verbatim + prefix check suffice), seed videos counted in stats["videos"].

## D. Build-defining uniques (queued after the Y1/L1/L2/L3 wave)
Real miss: MazBro "-200% Ele Res Banner Aura Bot" (Doryani's Prototype + Sacred Flame, yt fvzxTmGzCPQ,
uploaded 2026-09-20, retitled "Works in 1.0") was merged into generic "Tactician Banner support" (#57)
and counted as before-league. The user plays this tech as a cursebot (Elemental Weakness, -170 %
lightning res).
- D1 Builds whose key_items include a build-defining unique (list in taxonomy, start: Doryani's
  Prototype, Sacred Flame) are not merged into builds lacking it; new archetype
  "resistance-shred support" (Doryani's Prototype / negative resistance in Presence).
- D2 Queries: "Doryani's Prototype support", "negative lightning resistance party",
  "resistance shred bot", "Sacred Flame Doryani" + Chinese equivalents.
- D3 A before-league source whose text says it works in the current league/patch (explicit league
  name or patch in a "works in" / "updated for" statement) counts at reduced weight (0.5) instead
  of being outdated.
Design (approved 2026-12-21, "yes build both with qwen"):
- D1 `seed/taxonomy.json` gets `"defining_uniques": ["Doryani's Prototype", "Sacred Flame"]`;
  `taxonomy.defining_uniques() -> tuple[str, ...]`. `taxonomy.build_key(..., key_items=())`: when
  a key item matches a defining unique (taxonomy.norm equality, first in taxonomy order), the key
  gets `|<norm(unique)>` and the canonical name ` (<Unique>)` — for support roles and carries.
  Callers: merge._merge_build passes its key_items; cluster (re-cluster) passes the build's item
  names from build_items with text/import origin only (PoB items never split a build, same rule as
  skills). No method archetype (methods taxonomy is about farm methods, not builds).
- D2 plan.py: a "defining" query family: "{league/patch} Doryani's Prototype support",
  "negative lightning resistance party", "resistance shred bot", "Sacred Flame Doryani" on YOUTUBE,
  VIDEOS and web, plus CN "负抗 辅助" and "抗性 削减 辅助" in the Chinese family.
- D3 merge: a claim published before the league start whose extracted `league_or_patch` names the
  current league (name or slug, case/space-insensitive) or the current patch (leagues.patch,
  major.minor) gets `data.before_league_confirmed = true` instead of `before_league`. score: such a
  claim counts, weight × `CONFIRMED_OLD_FACTOR = 0.5`, and is never "fresh evidence".
- Ops (local-llm-box, not this repo): firecrawl-playwright quadlet gets a render health check
  (about:blank scrape via node, 2 min interval, 3 retries) with HealthOnFailure=kill so systemd
  restarts a hung browser.


## E. Read poe.ninja example characters (2026-12-21, user: "skills are on the poe.ninja pages … it should and it can, you will")
Builds carry poe.ninja character URLs (section B) but the tool never opened them. The T36 ninja render
route (Firecrawl, onlyMainContent=false, hydration wait) returns the full character page
(measured: Snap_help → 23.6k chars: "Level 97 Blood Mage", items as poecdn image URLs, stats,
"### Main Skills", "### Ascendancy & Keystones" (`#### Name` + description + a final
"Keystone"/"Ascendancy" line), "[Skills](…#skills)" list: gem line, then a level line
(`20` or `18 / 20`), then its supports (lines without a level line) until the next gem;
the list ends at "[Account](https://poe.ninja/account)"). Fixture:
tests/fixtures/research/ninja_character_snap.md. robots.txt of poe.ninja allows these pages.
Ops note: Firecrawl's playwright container hung after 6 weeks uptime (even example.com timed
out); a restart fixed it.

- E1 `src/poe2gp/research/ninja_char.py` (pure, no I/O):
  `SkillGroup(gem, level: str|None, supports: tuple[str,...])`,
  `CharacterSnapshot(url, name, account, level: int|None, ascendancy: str|None,
  main_skills, skills: tuple[SkillGroup,...], keystones, ascendancy_nodes, uniques, uniques_unmatched, stats: dict[str,str])`
  with `to_dict()`/`from_dict()`; `parse_character_page(markdown, url, *, unique_icons: Mapping[str,str] = {}) -> CharacterSnapshot|None`
  (None when no `Level N <Class>` line). Uniques: decode the base64 JSON segment of
  `web.poecdn.com/gen/image/<seg>/…` → its `"f"` path; keep paths containing `/Uniques/`; name =
  `unique_icons[stem]` (stem = last path part, lower-cased); unmatched stems go to `uniques_unmatched` as a humanized CamelCase split (`KaomsRoots` → `Kaoms Roots`, `_Ruby` suffix dropped), shown with a "~" marker (catalog misses some 1.0 uniques, e.g. Kaom's Roots, The Hallowed Monarch). Duplicates removed, order kept.
  Stats: life, energy_shield, mana, spirit, resistances, movement_speed (raw strings). Name and
  account from the URL path (`/character/<account>/<name>`), name unescaped (`Snap\_help` → `Snap_help`).
  `unique_icons_from_catalog(catalog) -> dict[str,str]` (icon stem lower → unique name).
- E2 migration `021_build_characters.sql`: `build_characters(build_id INTEGER NOT NULL REFERENCES
  builds(id) ON DELETE CASCADE, url TEXT NOT NULL, fetched_at TEXT NOT NULL, snapshot_json TEXT
  NOT NULL, PRIMARY KEY(build_id, url))`. kb: `save_character_snapshot(conn, build_id, url,
  snapshot_dict, now)` (upsert), `get_build_characters(conn, build_id) -> list[dict]`
  (snapshot dict + url + fetched_at, in character_urls order). When the build's ascendancy is
  empty and the snapshot has one, set it (respecting field locks). Snapshot skills are NOT written
  to build_skills and never become the main skill (lesson from 2026-12-14).
- E3 pipeline `_character_stage(run)` after the gear stage, for every normal-mode run incl. link runs (not backtests),
  best-effort (never fails the run; cancel → cancelled): for builds of the run's league whose
  character URLs have no snapshot or one older than 24 h, fetch via `run.deps.fetcher.fetch(url)`
  (ninja route), at most `MAX_CHARACTER_FETCHES = 8` per run, parse, save; events
  `characters: read N, failed M`; stats `characters_read`. CLI `poe2gp characters --league X
  [--build ID]` runs the same pass outside a run (backfill).
- E4 build page: the "Example characters (poe.ninja)" block shows per character: name link,
  level + ascendancy, main skills, curses/auras/other skill groups as "gem (supports…)",
  keystones, ascendancy nodes, uniques, life/ES/resistances, "read <date>"; a character without
  snapshot keeps the plain link.
- Tests: parser on the fixture (ascendancy "Blood Mage", level 97, Elemental Weakness group with
  supports Focused Curse/Cursed Ground/Heightened Curse/Magnified Area II, keystone Whispers of
  Doom, ascendancy node Crimson Power, main skills Bonestorm + Bone Cage, Guiding Palm of the Heart + Darkness Enthroned + Grand Spectrum from the bundled catalog,
  Kaoms Roots unmatched, non-character page → None); kb upsert/order/ascendancy fill + lock;
  stage cap/24 h skip/failure tolerance with a fake fetcher; CLI; build page render.

- E review log (2026-12-21): NC1 (parser), NC2 (data/stage/CLI; COMPACTION FAILED, verified + fixed by
  orchestrator: cancel check passed through, link-run test seeds its build), NC3 (page). Gates PASS.
  Qwen RV4 APPROVE with 9 minors; applied: naive timestamps in recheck, CLI live events, orphan order,
  main skills with "(trigger)" suffix, stats scoped to the Stats section, safe_href + name fallback,
  migration newline, E3 wording (normal-mode runs). Skipped: partial count on cancel (rows are saved).
  Extra: stat values drop Markdown escapes (\-14% → -14%), seen on Teiph_help.
