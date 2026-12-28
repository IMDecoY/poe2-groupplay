# Craft section rework: craft list, craft paths, automatic prices

**Status:** done (2026-12-18)
**Base commit:** 5a6b676
**Builds on:** docs/specs/2026-12-14-craft-planner.md (planner engine, parser, craft log)

## 1. Goal
The craft section becomes one list of items the group wants to craft. Clicking an item
shows its craft path: the steps, the currencies each step uses, an estimated number of
tries and the expected cost from live poe.ninja prices. Items come from two places: the
user adds them (base + wanted mods, or by pasting an item), and the site suggests rare
items from the PoBs of the builds the group plays. Prices refresh by themselves; nobody
types prices or presses refresh.

User decisions (2026-12-18):
- List source: both (own items + suggestions from our builds).
- Path detail: steps + estimated tries + expected cost; tries assume equal mod odds and are
  labelled as estimates.
- Pain points to fix: too many separate forms, clumsy mod picker, tedious craft log,
  unpolished look.
- Workers: Qwen for backend batches, Sonnet for the UI batches.

## 2. Non-goals
- No real mod weights (game data has none; see 2026-12-14 spec). Estimates use equal odds.
- No trade API calls; no new scraping. Prices only from poe.ninja's exchange overview
  (already used).
- No uniques, jewels, waystones, flasks, charms, tablets (same scope as the planner).
- T35 files (`research/fetch.py`, `research/sources.py`) are not touched.
- The planner's route logic (which action comes next) is not redesigned here; only
  estimates are added on top of it.

## 3. Current state (problems)
- Five separate forms on /craft (plan, pool, picker, paste, results) plus /crafts and
  /crafts/{id}; no list of "items I want".
- Prices: only Currency, Essences, Ritual, Abyss are fetched, and only when someone presses
  "Refresh prices" (`_craft_prices.html`, POST /craft/prices). No scheduler job.
- Craft log: user types action, attempts, "own currencies, one per line".
- Costs are per attempt only; no tries or totals.
- Data: 110 PoB rare items with mod lines exist in `build_items` (kind='rare',
  source='pob', mods_json {implicits, explicits}); party characters link builds via
  `characters.build_id`.

## 4. Design

### 4.1 Prices (automatic)
- `prices.TYPES` = Currency, Essences, Ritual (omens live here), Abyss, Breach, Delirium,
  Expedition, Runes, SoulCores, Idols, Fragments. Store poe.ninja's `image` URL too
  (new nullable column `price_cache.image`), used for currency icons if the CSP allows
  assets.poe.ninja; otherwise no icons.
- Scheduler job `prices` per active league: on startup if the newest price is older than
  60 min, then every 60 min. Failures are logged; old prices stay.
- Remove the refresh button and POST /craft/prices. The page shows "prices from
  poe.ninja, N min old" and a "stale" badge after 3 h.

### 4.2 Estimates (equal odds)
- New module `craft_estimate.py`. For each planner `Action`:
  - `certainty == "certain"` → tries 1.
  - random actions that add or reroll one mod on a side → p = (tiers of wanted families
    that are allowed on that side at this ilvl and meet min tier) / (all tiers of all
    families that can roll on that side, minus blocked groups); each tier counts once.
    Omen side restrictions narrow the denominator to that side.
  - actions whose odds can't be modelled (e.g. chaos on many targets, removals) → tries
    unknown, cost shown per try only, with the reason.
- `tries_est = 1/p` (rounded up), `cost_est_div = cost_div × tries_est`. Plan total =
  sum of known step estimates, plus a flag if any step is unknown ("at least …").
- Every estimate in the UI is labelled "estimate, equal mod odds".

### 4.3 Craft list data
- Migration 017 (016 was taken): rebuild `crafts` with status `planned|crafting|done|abandoned`
  (old `open` → `crafting` if it has steps, else `planned`), new columns
  `source TEXT NOT NULL DEFAULT 'user' CHECK(source IN ('user','build'))`,
  `build_item_id INTEGER REFERENCES build_items(id) ON DELETE SET NULL`.
- `craft_steps` gains `attempts INTEGER NOT NULL DEFAULT 1`, `step_index INTEGER`
  (which path step it logs, NULL for free steps).
- Suggestions: rare PoB `build_items` of builds linked by party `characters.build_id` in
  the league; if none, rare PoB items of the league's top 10 builds by confidence.
  Converting a PoB item to targets: match each explicit line to a mod family of that base
  (reuse `craft_item` matching); min tier = the tier the rolled value falls in;
  unmatched lines are listed as "not craftable as a normal mod". Already-added items are
  marked "on list".

### 4.4 Pages (one flow)
- **/l/{slug}/craft — Craft list** (replaces planner start and /crafts):
  - "My list" and "Group" tabs; cards grouped by status (Crafting, Planned, Done).
  - Card = item-card look from the build pages: base, ilvl, wanted mods (tier chips),
    expected total cost (div + ex), status, owner.
  - "Suggested from our builds": cards per build/slot with "Add to list".
  - Button "New item".
- **/l/{slug}/craft/new — Item builder** (one page, HTMX):
  1. Base: type-ahead search across bases + item-class filter + ilvl.
  2. Wanted mods: search box; prefix and suffix columns; one row per mod family with tier
     chips (click = min tier); live counter "prefixes 2/3, suffixes 1/3"; essence-only
     badge; blocked/conflicting mods greyed with reason.
  3. Save to list (title optional, defaults to base name).
  Second tab "Start from my item": paste Ctrl+Alt+C text → base, ilvl and current mods
  prefilled; user picks wanted mods; path starts from the pasted state.
- **/l/{slug}/crafts/{id} — Craft path**:
  - Header item card: target mods; current state if an item was pasted.
  - Path as numbered timeline: action, currencies (icon, qty, live price), estimated
    tries, cost per try, expected cost, running total; deterministic steps marked
    "certain".
  - Each step: "Done" button with attempts (default = estimate rounded) and an optional
    paste field; logging computes cost automatically from live prices; a pasted item
    replans the remaining path from that state.
  - "Other step" (not from the path): pick currencies from a dropdown of priced items +
    qty; no free text prices.
  - Status buttons (Planned → Crafting automatically on first logged step; Done;
    Abandon). History of logged steps collapsed below.
- Old URLs (/craft/plan, /craft/paste, /craft/pool, /crafts) redirect or are removed;
  the planner engine endpoints used by the builder stay as HTMX partials.
- Layout works on phones (single column under 700 px), consistent with the site's
  existing mobile CSS.

## 5. Acceptance criteria
| ID | Criterion | Test |
|---|---|---|
| P1 | WHEN the app starts and the newest price for a league is older than 60 min THE SYSTEM SHALL fetch all `TYPES` from poe.ninja without user action. | test_prices_job_startup |
| P2 | WHILE the app runs THE SYSTEM SHALL refresh prices every 60 min and keep old prices when a fetch fails. | test_prices_job_interval, test_prices_job_failure_keeps_old |
| P3 | THE SYSTEM SHALL NOT offer a manual price refresh or price input anywhere. | test_no_refresh_route, template grep test |
| P4 | WHEN an omen, catalyst, rune or soul core is used in a step THE SYSTEM SHALL price it from the cache (Ritual/Breach/Runes/SoulCores types). | test_price_map_new_types |
| E1 | WHEN an action is "certain" THE SYSTEM SHALL estimate 1 try. | test_estimate_certain |
| E2 | WHEN an action adds one random mod to a side THE SYSTEM SHALL estimate tries as 1/p with equal tier odds, honouring ilvl, min tier, blocked groups and omen side. | test_estimate_exalt_side, test_estimate_min_tier, test_estimate_omen_side |
| E3 | WHEN odds can't be modelled THE SYSTEM SHALL show cost per try only and mark the plan total "at least". | test_estimate_unknown |
| L1 | WHEN a user saves an item from the builder THE SYSTEM SHALL create a `planned` craft with its targets and show it in "My list". | test_create_planned_craft |
| L2 | WHEN party characters have builds with PoB rare items THE SYSTEM SHALL suggest those items, with matched targets and unmatched lines listed. | test_suggestions_from_party, test_pob_item_to_targets |
| L3 | WHEN no party builds exist THE SYSTEM SHALL suggest rare PoB items from the league's top 10 builds. | test_suggestions_fallback |
| L4 | WHEN the first step is logged on a planned craft THE SYSTEM SHALL set it to `crafting`. | test_status_auto_crafting |
| L5 | WHEN a path step is logged with N attempts THE SYSTEM SHALL compute its cost from live prices × N without user-entered prices. | test_log_path_step_cost |
| L6 | WHEN a pasted item is logged THE SYSTEM SHALL replan the remaining path from that item. | test_replan_from_paste |
| M1 | THE migration SHALL map old `open` crafts to `crafting`/`planned` and keep all steps. | test_migration_016 |
| U1 | The list, builder and path pages render for a member, 403/redirect for guests, and work at 375 px width (no horizontal scroll). | test_craft_pages_render, manual phone check |

## 6. Tasks and batches
| Task | Batch | Worker | Files | Status | Run |
|---|---|---|---|---|---|
| T1 Prices: TYPES, image column, scheduler job, remove refresh route/button | B1 | Qwen | prices.py, scheduler.py, jobs.py, migration 018, craft_routes.py (route removal only), _craft_prices.html, tests | done; open: failed fetch retries every 60 s tick → needs backoff (review round) | c3a95263 |
| T2 Estimates module + wire into plan results | B2 | Sonnet (Qwen run died on the 8k output cap) | craft_estimate.py (new), craft_plan.py (fields + 4 call sites), tests | done | sonnet B2 |
| T3 Migration 017 + crafts.py (planned status, source, attempts, step_index, auto-crafting, path-step logging cost) | B3 | Qwen | migrations/017_craft_list.sql, crafts.py, tests | done (orchestrator: craft_routes.py:705 + craft_detail.html status values) | 684f7f9a |
| T4 Suggestions + PoB item → targets | B3b | Qwen | craft_suggest.py (new), tests | done (orchestrator: accept sqlite3.Row). Real data: 110/110 PoB rares convert, 499 targets, 48 unmatched lines (mostly values above normal tier ranges) | B3b |
| T5 Craft list page | U1 | Sonnet | craft_routes.py, templates/craft_list*.html, craft.css | done (one Sonnet run U1-U4) | sonnet UI |
| T6 Item builder (base search, mod picker, paste tab) | U2 | Sonnet | craft_routes.py, templates/craft_new*.html, _craft_picker.html, craft.css | done (one Sonnet run U1-U4) | sonnet UI |
| T7 Craft path page (timeline, log per step, replan, other step) | U3 | Sonnet | craft_routes.py, templates/craft_detail.html, craft.css | done (one Sonnet run U1-U4) | sonnet UI |
| T8 Old routes redirect/remove, nav link, mobile pass | U4 | Sonnet | craft_routes.py, nav, craft.css | done (one Sonnet run U1-U4) | sonnet UI |

Order: B1, B2, B3 in parallel (disjoint files) → B3b → U1–U4 (one Sonnet implementer,
same files, sequential) → gates → final Opus review.

## 7. Open questions / decisions
- Desecrate reveals 3 options, pick 1: modelled as 1-(1-p)^3 (implementer choice, accepted).
- Modelled: exalt, regal, augment, desecrate (+ route variants); certain kinds = 1 try; start (transmute+augment), chaos, whittle, divine, annul = unknown → plan total "at least".
- UI: no currency icons (CSP/proxy unclear); craft.js + 375 px untested in a browser → manual check on the preview.
- UI must label estimates "estimate, equal mod odds" itself (estimate_note only carries unknown reasons).

## 8. Review log
- Gates before review (base 5a6b676): all PASS (1350 tests).
- R4 craft routes (Opus): APPROVE with 7 minors — cache check before list_steps (N+1 on hits); atomic cache get; add craft-data version to cache key; store step_index only in route mode; tab=paste old URL → redirect instead of 422; Group tab limit 100 silently drops crafts; list-card "unpriced" display untested. All go to the fix batch.
- R3 craft backend (Opus): CHANGES_REQUESTED — [major] route_regal has no estimate (E2); [minor] route exalt/desecrate estimate = first hit only → decision: model tries until ALL k targets (sum of 1/p_j as targets drop out); [minor] _derive_tier ignores tier availability at ilvl; [minor] build_item_id is nulled on every research re-import → decision: migration 017 (not deployed yet) also stores build_id + slot on the craft, on_list falls back to (build_id, slot, base); [minor] _party_build_ids must also filter b.league_id; [minor] ~6 ms per conversion on every list render → cache conversions per (item, mods, data version); [minor] log_path_step is_admin param (optional); [minor] spec says migration 016 → it is 017.
- R5 craft templates/JS (Opus): APPROVE with 7 minors — currency chips truncate price on phones; visible "estimate, equal mod odds" on cards/totals; all-unknown total shows "at least 0" → "unknown so far"; Enter in base search loses picked base; no-JS search box submits save form; unticking keeps min-tier chips; MAX from data-max, aria-live churn, history summary triangle.
- R2 prices (Opus): CHANGES_REQUESTED — [major] failed fetch retries every 60 s tick → add 15-min retry gate on sched last-run + test; [major] Sessions page still has a manual "Refresh prices" route/button → decision: remove it (prices are automatic; loot "@ price" and total override stay — they are the user's own sale values, not price fetching); [minor] only current leagues priced (spec 4.1, noted); [minor] validate image URL (https only); [minor] EOF newlines.

- Fix round 1 (snapshot 5eb651fd): backend + UI fixes by the Sonnet implementers, prices by Qwen (PF). Re-check: R2 APPROVE (leftover Sessions wording fixed by orchestrator), R3 APPROVE (2 new minors fixed by orchestrator: build_slot IS ?, no-bone classes keep the desecration target in the Exalt estimate), R4 APPROVE, R5 APPROVE.
- Final gates: all PASS (1372 passed in 97.33s (0:01:37)).

- Post-review (deploy check): with POE2GP_SCHEDULE=off (default, and the preview) the scheduler never started, so prices were not automatic. Fix: new setting POE2GP_PRICE_REFRESH (default true from env, false for code-built settings/tests); schedule=off starts the scheduler with only the price job; Scheduler skips unregistered jobs. Tests: test_price_refresh_runs_even_when_schedule_off, test_scheduler_skips_unregistered_jobs. Gates PASS.

## 9. Outcome
Craft section is one flow: list (My list / Group, suggestions from party builds' PoB rares) → builder → path timeline with equal-odds estimates and automatic costs. Prices refresh hourly (15-min retry on failure), no manual price refresh anywhere. 1372 tests. Open: phone/JS check on the preview; currency icons (CSP/proxy) not shown; only current leagues are priced.

