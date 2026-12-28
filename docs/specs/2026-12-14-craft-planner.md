# Spec: Craft planner + craft log

- **Status:** done
- **Created:** 2026-12-14 · **Updated:** 2026-12-14
- **Owner:** user · **Orchestrator:** main session
- **Base commit:** 1d8c9b1

## 1. Goal
A logged-in member can (a) plan a craft from scratch: pick base, item level and target mods,
and see the mod pool (prefix/suffix, tiers, ilvl locks, blocking groups) plus a suggested
route with poe.ninja currency costs; and (b) paste an item copied with Ctrl+Alt+C and get
the next step. Crafts are saved per user in a craft log (steps, pasted item after each
step, currency spent) that the group can see. The rules learned in the live sceptre
craft (2026-12-13) are built in.

## 2. Non-goals
- No probabilities / expected attempt counts: PoE2 game data has no real mod weights
  (all spawn weights are 0/1). Odds → link to Craft of Exile (PoE2 mode).
- No copying of Craft of Exile data or UI. No scraping of any site beyond what is below.
- No trade API calls (trade links only, like the rest of the site).
- No unique items, jewels, waystones, flasks/charms or tablets in v1 (equipment with
  prefix/suffix pools only: weapons, armour, jewellery, quivers, shields/foci).
- T35 files (`research/fetch.py`, `research/sources.py`) are not touched.

## 3. Context
- Game data: RePoE PoE2 fork, MIT (Copyright (c) 2016 brather1ng),
  `https://repoe-fork.github.io/poe2/` — `mods.json` (18,697 mods; fields: name,
  domain, generation_type, groups, required_level, spawn_weights (ordered tag list,
  first matching base tag wins), stats, text (with `[Key|Shown]` markup), type,
  implicit_tags, is_essence_only), `base_items.json` (tags, item_class, drop_level,
  properties.description for currencies/omens/bones). Version at spec time 1.0.0.2.8.
  `stat_translations.json` does not exist; use `mods.json` `text`.
- In-game tier numbers = rank by required_level descending within a mod group for that
  base (T1 = highest level). Verified against 4 pasted items (Mana 150–164 = T1;
  cold attack dmg 11–13/18–21 = T4 at ilvl 75; etc.).
- Essences / Alloys: which mod each gives per item class is NOT in RePoE; poe2db pages
  (`https://poe2db.tw/us/<Name>`, robots allow) have a table
  "Class | Modifier | Pre/Suf | Required Level". Lesser/normal/Greater essences:
  magic→rare + guaranteed mod; Perfect essences and all Alloys: "Removes a random
  modifier and augments a Rare item with a new guaranteed modifier". Essence mods show
  in-game as "Crafted … Modifier \"of the Essence\"".
- Omen texts (from base_items, verbatim meaning): Sinistral/Dextral Coronation (Regal),
  Exaltation (Exalted), Annulment (Annul), Erasure (Chaos), Crystallisation (Alloy,
  Perfect or Corrupted Essence), Necromancy (Desecration) → that side only;
  Greater Exaltation (two mods); Greater Annulment (two); Homogenising Exaltation /
  Coronation ("same type as an existing modifier"); Whittling (Chaos removes the lowest
  level modifier); Light (Annul removes only desecrated); Abyssal Echoes (reroll reveal
  options once); Sovereign/Liege/Blackblooded (guaranteed Ulaman/Amanamu/Kurgal mod on
  weapon/jewellery desecration); Putrefaction (replace all mods).
- Bones: Jawbone → rare weapon/quiver; Rib → rare armour; Collarbone → rare
  amulet/ring/belt (Gnawed/Preserved/Ancient). Desecrated mods on weapons come from the
  normal pool (no desecrated-domain sceptre mods in data); some classes have extra
  desecrated-domain mods (e.g. Amanamu amulet suffixes).
- Prices: poe.ninja `/poe2/api/economy/exchange/current/overview?league=&type=` — types
  needed: Currency, Essences, Ritual (omens), Abyss (bones). Alloys and the
  Coronation/Alchemy omens have no poe.ninja price (show "no market price").
- Item level requirement of an item = 80% of its highest mod level (rounded down) —
  verified: Perfect Essence mod (level 72) → "Requires Level 57".
- Lessons from the live craft (must be encoded as rules + tests):
  L1 side omens (Exaltation/Coronation/Necromancy) only when BOTH sides have room;
     if one side is full the omen is wasted.
  L2 Perfect Essence / Alloy + Crystallisation omen on the side whose mods are all
     junk; exactly one mod on that side → removal is certain.
  L3 Desecration = choose 1 of 3 revealed options (verified in 1.0); Preserved Jawbone
     gave a T7 (lowest) tier in one observation; Ancient Jawbone higher tiers unconfirmed.
  L4 Whittling + Chaos removes the LOWEST-LEVEL mod: compute which mod that is; only
     suggest when that mod is junk.
  L5 PoE2 has no Orb of Alteration: every failed Transmute/Augment start burns a base.
  L6 With all suffixes full, any added mod (Exalted, Chaos replacement, desecration)
     must be a prefix (and vice versa).
- Codebase conventions: see researcher report (filled into §3a below).

## 3a. Codebase map (researcher, 2026-12-14)
- Route pattern to copy: `web/sessions_routes.py:163` (GET) / `:186` (POST, `csrf_protect` `:201`, 303 redirect);
  `web/deps.py:44` `league_dep`, `:81` `render(request, tpl, ctx, league=...)`; `auth.py:288` `require_user`,
  `:295` `require_admin`, `:318` `csrf_protect`. Routers included in `app.py:184-200`.
- Nav: `templates/base.html:34-38` primary tabs, `:41-54` More dropdown, `:55-66` flat drawer copy, `:31` `more_active`.
  "Craft" goes into the primary tabs (both places if it renders twice).
- Migrations: `migrations/NNN_*.sql`, latest 013; `db.py:60` `migrate()`; `tests/test_db.py:42` asserts `[1..13]`,
  `:11` `EXPECTED_TABLES` → both updated by T5.
- Farm sessions (pattern for the log): tables `migrations/003_tracker.sql:45,62`; `farmlog.py:49` `add_session`;
  list query `sessions_routes.py:113-125`; template `templates/sessions.html`.
- Prices: `prices.py:39` `refresh_prices`, `:112` `price_map`, `:125` `price_of` (divines), `:135` `is_stale`;
  `price_cache(league_id, item_id=poe.ninja id, name, value_div, fetched_at)`; `TYPES` `:19` used `:49`;
  refresh is manual only (POST `sessions_routes.py:256`), not scheduled.
- Catalog builder pattern: `research/catalog.py:506` `fetch_catalog`, `:542` `save_catalog` (refuses on failures /
  halved counts unless `--force`), `:586` `load_catalog` + `:571` lru cache on mtime; CLI `cli.py:160`, `:312`.
  Notice pattern: `static/tree/LICENSE-PathOfBuilding.txt` + source line in module docstring.
- Item cards: `templates/_item_card.html` (`card_body` `:2`, `item_tip` `:13`, `slot_tip` `:22`), CSS `static/app.css:198-223`,
  dict builder `gear_view.py:108` (keys name, base_type, rarity, implicits, explicits, notes, origin).
- Tests: `tests/conftest.py` `admin_client` (`:56`), `member_client` (`:62`), both with `.csrf_token`; leagues inserted
  by SQL in each test file (e.g. `tests/tracker/test_sessions.py:19`).
- No Ctrl+C item-text parser exists (only PoB item blocks in `research/pob.py:262`).
- Decision: crafts are readable by every logged-in member of the site (small private group), editable by the owner
  and admins; not tied to tracker groups.

## 4. Design

### 4.1 Data (`seed/craft_data.json`, built by CLI, committed)
`poe2gp craft-data refresh` downloads `mods.json` + `base_items.json` from RePoE,
fetches the poe2db pages of every essence (`* Essence of *`, from base_items names) and
every Alloy (1 request/second, own User-Agent, abort on robots disallow), and writes a
compact JSON:
- `version`, `fetched_at`, `source` attribution;
- `classes`: equipment item classes in scope;
- `bases`: id, name, item_class, tags, drop_level (only classes in scope);
- `mods`: only `domain in (item, desecrated)` with `generation_type in (prefix, suffix)`
  and spawn weight > 0 for some in-scope tag, plus essence-only mods; fields: id, name,
  side, groups, level, text (markup stripped: `[A|B]` → B, `[A]` → A), type, tags
  (implicit_tags), domain, spawn (list of [tag, weight]);
- `essences`: name, tier (lesser|normal|greater|perfect|other), applies_to
  (magic|rare), removes_random (bool), per item class: text, side, req_level;
- `alloys`: same shape as essences (applies_to rare, removes_random true);
- `currencies`: name → description for all omens, bones, essences, alloys, orbs used.
Runtime loader `craft_data.py` (cached; failure-tolerant like the catalog loader).

### 4.2 Item text parser (`craft_item.py`)
Parses the advanced (Ctrl+Alt+C) format: header lines (`Item Class:`, `Rarity:`,
name + base line(s)), `Item Level:`, sections split by `--------`, mod headers
`{ [Desecrated |Crafted |Fractured ]Prefix|Suffix Modifier "Affix" (Tier: N) — tags }`
followed by 1..n value lines (hybrids), implicit/rune/enchant/corrupted headers kept
as non-craftable. Also accepts plain Ctrl+C text (no headers): mods then matched by
text pattern against the pool (best effort, flagged "plain copy: tiers unknown").
`resolve()` matches each parsed mod to a craft_data mod by (affix name, side, base pool),
falling back to text match; unresolved lines are reported, never dropped silently.

### 4.3 Planner engine (`craft_plan.py`, pure functions)
- `ItemState` (base, ilvl, rarity, mods with side/group/level/tier/kind).
- `Target` (group, side, min_tier optional). Targets on the same side > 3 or blocked
  by group conflicts → validation error.
- `next_actions(state, targets, prices, data) -> list[Action]` ranked; each Action has:
  kind, currencies [(name, qty, price_div|None)], omen (or explicit "no omen: <side>
  full"), certainty (certain | choice | random), explanation, `pool_count`
  ("k of n groups on that side are targets" — counts, not odds), notes with
  `verified` flag (game data / observed in 1.0 / unverified), removal target for
  removal actions.
- `route(base, ilvl, targets, prices, data) -> list[Action]` from a white base, using
  the same rules forward (simulated states, no randomness: each step lists what you
  hope for and what to do if it misses).
- Rules (in this order of preference): guaranteed adds (essences/alloys that give a
  target: magic→rare essences on magic, Perfect/Alloy + Crystallisation on rare when
  L2 holds) → desecration for a side with room (choice of 3) → Exalted (side omen only
  under L1) → removals (Annul/Chaos with side omen; Whittling only under L4; Omen of
  Light for desecrated junk) → done / Divine for low values.
- Costs: per attempt only, in exalted and divine; missing prices shown as such. Prices older than
  6 h → the page offers a refresh (members), reusing `refresh_prices`.

### 4.4 Prices
`prices.py` refresh fetches the four types (Currency, Essences, Ritual, Abyss) into
`price_cache`; a `price_book(conn, league_id)` helper returns name → divines.

### 4.5 Craft log (migration 014)
Tables `crafts` (id, league_id, user_id, title, base_name, item_class, ilvl,
targets_json, status open|done|abandoned, created_at, updated_at) and `craft_steps`
(id, craft_id, action, currencies_json, cost_div, item_text, created_at). A step stores
the pasted item after the step; the page shows the parsed diff (added/removed mods) and
the running total. Owner edits; group members read. GGG OAuth (M4) moves to 015.

### 4.6 UI
`/l/{slug}/craft` (members): two tabs — "Plan" (class → base → ilvl → target mods from
the pool, grouped by side, tiers with ilvl locks) and "Paste item" (textarea → parsed
item card + next actions). Results: pool table, next-step box, route, cost totals,
"Simulate odds in Craft of Exile" link, trade link for the finished item type.
"Save as craft" → craft log. `/l/{slug}/crafts` lists the group's crafts;
`/l/{slug}/crafts/{id}` shows steps, diff per step, spent currency, "log step" form.
Nav: "Craft" in the main nav. RePoE MIT notice shipped like the PoB notice. Phone
layout like the rest of the site.

## 5. Tasks

| ID | Task | Depends on | Risk | Batch | Status |
|---|---|---|---|---|---|
| T1 | craft data builder + loader | — | low | B1 (Qwen d976adff) | done (9 tests; seed 1.07 MB, 30 classes, 1568 mods, 82 essences, 13 alloys) |
| T2 | price types + price_book | — | low | B2 (Qwen 0a92077c) | done |
| T3 | item text parser + resolver | T1 | low | B3 (Qwen 3f59d299) | done (8 tests; first run died at the 8k output cap, resumed with small writes) |
| T4 | planner engine | T1 | high | B4 (Sonnet ad71fcb) | done (35 tests; fix rounds: verbatim mod text, synthetic essence targets, value triples, ilvl-aware labels, stop action) |
| T5 | migration 014 + craft log module | — | low | B5 (Qwen 61a09e87) | done (also touched tests/test_prices.py:89 migration list) |
| T6 | routes, templates, nav, CSS, notice | T1–T5 | low | B6 (Sonnet a1b4ca5) | done (24 page tests; fix rounds: public planner API, first-paste UX, stop box, grouped list query) |

### T1 — craft data builder + loader
- **Files:** `src/poe2gp/craft_data.py`, `src/poe2gp/cli.py` (subcommand),
  `src/poe2gp/seed/craft_data.json` (generated), `src/poe2gp/seed/LICENSE-RePoE.txt`,
  `tests/test_craft_data.py`, small fixtures under `tests/fixtures/craft/`.
- **Acceptance criteria:**
  - [ ] T1.1 WHEN the builder runs on fixture RePoE + poe2db pages THE SYSTEM SHALL
    write craft_data.json with bases, mods, essences, alloys, currencies as in §4.1 —
    test: `test_build_from_fixtures`
  - [ ] T1.2 WHEN `pool(base, ilvl)` is called for Clasped Sceptre ilvl 76 THE SYSTEM
    SHALL return 9 prefix and 13 suffix groups, tiers ranked T1 = highest level, and
    mark tiers above ilvl unavailable — test: `test_sceptre_pool`
  - [ ] T1.3 WHEN spawn weights list several tags THE SYSTEM SHALL use the first tag
    present on the base — test: `test_first_matching_tag`
  - [ ] T1.4 WHEN mod text contains `[A|B]` markup THE SYSTEM SHALL show `B` —
    test: `test_text_markup`
  - [ ] T1.5 WHEN essences_for("Sceptres") is called THE SYSTEM SHALL include
    Perfect Essence of Command → suffix "Aura Skills have (15—20)% increased
    Magnitudes", applies_to rare, removes_random — test: `test_essence_mapping`
  - [ ] T1.6 IF the seed file is missing or corrupt THEN THE SYSTEM SHALL load an empty
    dataset and log a warning (page shows "craft data not built") — test:
    `test_missing_seed`
  - [ ] T1.7 WHEN poe2db robots.txt disallows a path THE SYSTEM SHALL skip it —
    test: `test_robots_respected`
  - [ ] T1.8 THE generated seed SHALL stay under 3 MB and tier ranking SHALL ignore
    essence-only/corrupted/unique/desecrated-domain mods — test: `test_seed_size_and_tiers`

### T2 — price types + price_book
- **Files:** `src/poe2gp/prices.py`, `tests/test_prices.py`
- **Acceptance criteria:**
  - [ ] T2.1 WHEN prices refresh THE SYSTEM SHALL fetch Currency, Essences, Ritual and
    Abyss and upsert all lines — test: `test_refresh_all_types`
  - [ ] T2.2 IF one type fails THEN THE SYSTEM SHALL keep the others — test:
    `test_refresh_partial_failure`
  - [ ] T2.3 WHEN `price_book` is asked for a name without a price THE SYSTEM SHALL
    return None — test: `test_price_book_missing`

### T3 — item text parser + resolver
- **Files:** `src/poe2gp/craft_item.py`, `tests/test_craft_item.py`,
  `tests/fixtures/craft/items/*.txt` (the 6 items pasted on 2026-12-13).
- **Acceptance criteria:**
  - [ ] T3.1 WHEN the Entropy Crusher (final) text is parsed THE SYSTEM SHALL return
    6 mods with side, affix, tier, kind (desecrated hybrid with 2 lines, crafted
    essence mod) and ilvl 76 — test: `test_parse_final_sceptre`
  - [ ] T3.2 WHEN resolved against craft_data THE SYSTEM SHALL map every mod to a mod
    id/group/level — test: `test_resolve_all_fixtures`
  - [ ] T3.3 WHEN plain Ctrl+C text is pasted THE SYSTEM SHALL match mods by text and
    flag tiers as unknown — test: `test_plain_copy`
  - [ ] T3.4 IF the text is not an item THEN THE SYSTEM SHALL return an error, not
    raise — test: `test_garbage_input`

### T4 — planner engine (risk: high — core advice logic)
- **Files:** `src/poe2gp/craft_plan.py`, `tests/test_craft_plan.py`
- **Acceptance criteria:**
  - [ ] T4.1 (L1) WHEN suffixes are full and a prefix is open THE SYSTEM SHALL suggest
    Exalted WITHOUT an omen and say why — test: `test_no_omen_when_side_full`
  - [ ] T4.2 (L1) WHEN both sides have room and only prefixes are targets THE SYSTEM
    SHALL suggest Omen of Sinistral Exaltation — test: `test_side_omen_both_open`
  - [ ] T4.3 (L2) WHEN a rare has exactly one junk prefix, two target suffixes and the
    target is the Perfect Essence of Command mod THE SYSTEM SHALL suggest Perfect
    Essence + Omen of Sinistral Crystallisation with certainty "certain" — test:
    `test_crystallisation_certain`
  - [ ] T4.4 (L2) WHEN the removable side mixes target and junk mods THE SYSTEM SHALL
    mark the essence step "random" and name the risk — test: `test_crystallisation_risk`
  - [ ] T4.5 (L3) WHEN a slot is open on a weapon THE SYSTEM SHALL offer desecration
    with Jawbone, certainty "choice", and the low-tier note for Preserved — test:
    `test_desecration_offer`
  - [ ] T4.6 (L4) WHEN Whittling is considered THE SYSTEM SHALL name the lowest-level
    mod and only suggest it if that mod is junk — test: `test_whittling_target`
  - [ ] T4.7 (L5) WHEN the route starts from a white base THE SYSTEM SHALL note that
    a failed Transmute/Augment burns the base — test: `test_route_burns_base`
  - [ ] T4.8 WHEN targets exceed 3 on a side or two targets share a group THE SYSTEM
    SHALL reject them with a message — test: `test_invalid_targets`
  - [ ] T4.9 THE SYSTEM SHALL never output a probability; counts only ("k of n") —
    test: `test_no_probabilities`
  - [ ] T4.10 WHEN replaying the 2026-12-13 sceptre states THE SYSTEM SHALL
    reproduce the steps taken (Perfect Essence + Sinistral Crystallisation; then
    Exalted without omen) — test: `test_replay_sceptre_craft`
  - [ ] T4.11 IF the item is corrupted THEN THE SYSTEM SHALL return no actions and say
    why — test: `test_corrupted_no_actions`
  - [ ] T4.12 WHEN a removable side contains a fractured mod, or the added mod's group is
    already present, or its side has no room after removal THE SYSTEM SHALL NOT mark the
    step "certain" (or offer it at all if impossible) — test: `test_certainty_conditions`

### T5 — migration 014 + craft log module
- **Files:** `src/poe2gp/migrations/014_crafts.sql`, `src/poe2gp/crafts.py`,
  `tests/test_crafts.py`
- **Acceptance criteria:**
  - [ ] T5.1 WHEN a craft and steps are saved THE SYSTEM SHALL return them with the
    running cost total — test: `test_craft_roundtrip`
  - [ ] T5.2 IF a non-owner edits a craft THEN THE SYSTEM SHALL refuse — test:
    `test_owner_only`
  - [ ] T5.3 WHEN a league is listed THE SYSTEM SHALL list all members' crafts —
    test: `test_list_group_crafts`

### T6 — UI
- **Files:** `src/poe2gp/web/craft_routes.py`, templates `craft*.html`,
  `static/craft.css`, nav template, `app.py`, `tests/test_craft_pages.py`
- **Acceptance criteria:**
  - [ ] T6.1 WHEN a member opens /l/{slug}/craft THE SYSTEM SHALL show Plan and Paste
    tabs; guests are redirected to login — test: `test_craft_page_auth`
  - [ ] T6.2 WHEN a valid item is pasted THE SYSTEM SHALL show the parsed card and
    next actions with costs — test: `test_paste_flow`
  - [ ] T6.3 WHEN a plan is saved THE SYSTEM SHALL create a craft and redirect to it;
    POSTs require CSRF — test: `test_save_craft`
  - [ ] T6.4 WHEN a step is logged with an item THE SYSTEM SHALL show the mod diff —
    test: `test_log_step_diff`
  - [ ] T6.5 THE SYSTEM SHALL link Craft of Exile (PoE2) and ship the RePoE notice —
    test: `test_links_and_notice`
  - [ ] T6.6 IF pasted text exceeds 8 KB THEN THE SYSTEM SHALL reject it; stored item text
    SHALL render escaped — test: `test_paste_limits_and_escaping`

## 5a. Self-challenge (2026-12-14, before implementation)
Decisions questioned and what changed:
1. "certain" is the most dangerous word in the planner. A Crystallisation step is only certain if: exactly one
   removable mod on that side, none of the removable mods is fractured, the item is not corrupted, the essence
   mod's side has room after the removal, and its group is not already on the item. → T4.11/T4.12 added; the
   engine computes certainty from these conditions, never from the action type.
2. Tier numbers: groups are shared with essence-only, corrupted, unique and desecrated-domain mods. Ranking all of
   them would shift tiers. → Tiers rank only `domain=item` normal prefix/suffix mods of the base's pool
   (T1.2 already pins the sceptre numbers that match the game).
3. Essence mods ignore item level (observed: level-72 essence mod on an ilvl 49 sceptre). → essence/alloy options
   are never filtered by ilvl; noted as "observed in 1.0".
4. Corrupted items can't be modified. → planner returns no actions, only that note (T4.11).
5. Seed size: committing the whole RePoE mods file would be ~15 MB. → only in-scope classes, compact keys;
   T1.8 caps the seed at 3 MB.
6. Pasted item text is user input that gets stored and rendered. → 8 KB cap, escaped rendering, never
   evaluated; T6.6.
7. Plain Ctrl+C support is best effort; tiers can't be known → kept but flagged, and the page tells users to
   use Ctrl+Alt+C.
8. Greater/Perfect Exalted and Ancient Jawbone "higher minimum tier" is folklore, not data. → shown only as
   "unverified" notes, never as a recommendation.
9. Prices are manual-only today. → planner shows price age and offers a refresh, no new scheduler job.
10. The from-scratch route can't simulate randomness. → it is a fixed sequence of decision points ("hope for X;
    if Y lands, do Z"), never a promised outcome.

## 5b. Implementation notes
- Item classes are RePoE internal names ("Sceptre", "Body Armour"); the game text says "Sceptres". Class always
  comes from the resolved base. Omens are RePoE item_class "Omen".
- Desecrated-domain mods only join tier ranking for source="desecration".
- Targets are keyed by RePoE `Mod.type` (family), not group: groups like AllDamage are shared across families.
- Essence/alloy effects without a RePoE mod (58 texts, mostly alloys) get synthetic families `essence:<normalised>`.
- Orchestrator check of real advice (entropy fixtures) found: labels showed ilvl-82 tiers on an ilvl-76 item, and no
  "stop" option on a full item where every removal risks a target → both fixed in T4 round 3.

## 6. Open questions / decisions
- [x] Entry points → both Plan and Paste (user, 2026-12-14)
- [x] Craft log → yes, per user, visible to group (user, 2026-12-14)
- [x] Probabilities → none; counts + Craft of Exile link (2026-12-13)

## 7. Review log
- Gates before review: syntax, format, lint, full suite PASS; hygiene flags only the intended 1 MB bundled seed
  (src/poe2gp/seed/craft_data.json, same pattern as seed/catalog.json) → accepted.
- Final review, 4 parallel Opus slices (snapshot d5685688):
  - R1 data + prices: CHANGES_REQUESTED → 2 major (shrink guard compared records vs effects, so every refresh was
    refused; Divine name overwritten by the new price types → Divine steps unpriced), 4 minor (robots 401/403/5xx,
    is_essence_only, essences_for dupes) → fixed by Qwen → APPROVE.
  - R2 planner (risk high): CHANGES_REQUESTED → 2 blockers (unreadable lines still allowed "certain" removals;
    Omen of Light claimed "targets stay safe" with a desecrated target) + 3 minor + cross-slice (alloy lines never
    resolved → same Alloy recommended again) → round 2: new major (unknown alloy level guessed as 0 → Whittling named
    it lowest) → round 3: new blocker (TypeError on min over None, fixed by orchestrator) → APPROVE.
  - R3 parser + craft log: CHANGES_REQUESTED → 1 major (plain copy with "Item Class:" dropped all mods) + 6 minor →
    round 2: new major (property lines of armour/weapons reported as unrecognised mods; new fixtures
    armour_plain_props, weapon_props_flavour) → APPROVE; remaining minor (number-less mod block after an implicit
    skipped as flavour) fixed by orchestrator with a test.
  - R4 UI: CHANGES_REQUESTED → 1 major (non-ASCII/huge digits → 500) + 5 minor (refresh cooldown on attempts,
    currency name cap, stale targets after a new paste, stale base on class change, CRLF vs 8 KB) → APPROVE
    (htmx 2.0.4 oob swap verified).
- Orchestrator browser check (playwright, 390–1440 px): header overflowed 13 px at 1280 and more at 760–1100 after
  the Craft tab → nav.css breakpoints; picker labels showed ilvl-82 tiers on an ilvl-76 item → target_label.

## 8. Outcome
- Craft planner at /l/{slug}/craft (Plan + Paste item), craft log at /l/{slug}/crafts and /crafts/{id}; "Craft"
  primary tab. Data: RePoE 1.0.0.2.8 (MIT, notice shipped) + poe2db essences/alloys, refresh via
  `poe2gp craft-data refresh`; prices for Essences/Ritual(omens)/Abyss(bones) added to the price refresh.
- The real sceptre craft of 2026-12-13 replays step by step (entropy_1→4 fixtures).
- Tests: 1160 collected, full suite green. Review: 4 slices, up to 3 rounds, all APPROVE.
- Follow-ups: advanced-copy flavour text of uniques lands in `unresolved` (uniques are not planned); price-refresh
  cooldown is per process (fine with one worker); route omen pricing is a heuristic (text says to switch side).
