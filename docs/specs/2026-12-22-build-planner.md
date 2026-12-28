# Spec: Build planner (PoB inside the site)

- **Status:** done (approved by user 2026-12-22: "yes, accepted. I expect you not to cut corners.")
- **Created:** 2026-12-22 · **Updated:** 2026-12-22
- **Owner:** user · **Orchestrator:** main session
- **Base commit:** f50af3a

## 1. Goal
A per-character **build planner** on the site that the user and Claude fill
in together. The user imports the current character (pobb.in link or PoB
code). Claude, in chat, writes the goal and an ordered upgrade plan into the
site (CLI). The site shows the plan visually: which slot, jewel or tree change
comes next, what it gains, what it costs. In between, the user can **paste an
item** (Ctrl+C / Ctrl+Alt+C text) they are thinking of buying. The site runs
Path of Building on it right away and shows:
- the stats before and after,
- caps and requirements (resistances at cap without being too far over,
  attributes, spirit),
- the gap to the goal,
- tweak hints.

Bought items become history.

## 2. Non-goals
- No automatic plan generation: Claude writes the steps. The site only
  calculates and shows.
- No DPS or skill optimisation. The focus is defence, caps, gear and jewels.
- No tree editor. Tree changes are plan steps. Their effect can be estimated
  with custom modifier lines.
- No poe.ninja character import. The user chose pobb.in or a PoB code.
- No trade search automation. Steps may carry a trade link that Claude made.

## 3. Context
- **Headless PoB proven:** `/tmp/claude-1000/s/192439046079/scratchpad/pobhl/run.py` and `scen.py`.
  - Runs on lupa (`luajit21`) with a `lua-utf8` shim.
  - Strips the `#@` first line in a custom `dofile`/loader.
  - Uses `loadBuildFromXML(xml)` and `build.calcsTab.mainOutput`.
  - It reproduces PoB's EHP exactly: 60829.73 for the user's build `pobb.in/KCyN5XFdnzYD`.
  - Speed: init 2.7 s, load + calc 0.35 s per build, ~520 MB RSS.
  - It swaps items by replacing an `<Item>` body. PoB's own item text and game text both parse. It applies custom mods through `<CustomModifierBlock>`.
- **PoB-PoE2:** MIT licence. Pinned commit `4ca8cb203a5220c38c9be970bf7124c62391b790` (2026-12-20).
  - Needs `src/` and `runtime/lua/`. With images (`*.png`, `*.jpg`, `*.dds*`) and old `TreeData` versions stripped, it is well under 100 MB.
- **Existing code to reuse:**
  - PoB import: `web/pob_import_routes.py`
    - `pobb_page_url` :68 (host allow-list)
    - `_code_from_source` :96 (Fetcher, robots, SSRF guard)
    - `decode_source` :145
    - rate limit :162
  - Decode: `research/pob.py:472`.
  - Item cards: `gear_view.py:108` `item_card(...)`, partial `templates/_item_card.html`.
  - Pasted item parse: `craft_item.py:125` `parse_item`.
  - Auth: `auth.py:288` `require_user`, `:295` `require_admin`, `csrf_protect`.
  - Owner pattern: `web/craft_routes.py:448` `_can_edit`, `crafts.py:169`. The group sees everything, the owner (or an admin) edits.
  - Migrations: `migrations/NNN_*.sql`, latest 021. Applied by `db.py:60`.
  - Routes: `app.py:191-198` (`include_router`). Render via `web/deps.py:57`.
  - Nav: `templates/base.html:26-71`, covered by `tests/test_nav.py`.
  - Tests: `tests/conftest.py` (`client`, `admin_client`, `member_client`, `fake_dns`).
  - CLI group pattern: `cli.py:202-206`, dispatch :287, `_open_db` :282.
  - Charts: `charts.py`.
  - Docker: `python:3.12-slim` + uv, single stage, `USER 99:100`, data volume `/data`.

## 4. Design

### 4.1 PoB engine (`src/poe2gp/pob_engine/`)
- **Location:** PoB source sits at `settings.pob_dir`.
  - Env `POE2GP_POB_DIR`. Default `/opt/pob` in the image, `<data_dir>/pob` locally.
  - `poe2gp pob fetch [--ref <commit>]` downloads it (sparse clone or tarball, then strip).
  - If the source is missing: `engine.available()` is False and the UI says "PoB engine not installed".
- **Process model:**
  - One long-lived child process (multiprocessing, spawn) holds the warm Lua runtime.
  - Requests are serialised with a lock and a 30 s timeout. On timeout or crash, kill and restart.
  - Lazy start on first use. Stop after 10 min idle to free ~0.5 GB.
  - The Lua runtime is never shared between threads.
- **Interface (pure data, picklable):**
  ```python
  @dataclass(frozen=True)
  class Swap:            # put item text into a slot
      slot: str          # PoB slot name ("Weapon 2", "Ring 1", …) or "Jewel <nodeId>"
      item_text: str     # game Ctrl+C / Ctrl+Alt+C text or PoB item text
      keep_runes: bool = False  # copy the replaced item's rune lines into free sockets
  @dataclass(frozen=True)
  class EvalResult:
      stats: dict[str, float | str]      # whitelist, see below
      sources: dict[str, list[tuple[str, float]]]  # per stat: (source label, value), for res/attrs/spirit
      slots: dict[str, str]              # slot -> item name currently equipped (after swaps)
      info: dict[str, str]               # class, ascendancy, level, main skill, tree version
      warnings: list[str]                # PoB parse warnings (e.g. item text not understood)
      sockets: dict[str, dict]           # slot -> {"count": n, "runes": [rune line texts]} (after swaps)
  def evaluate(pob_xml: str, swaps: Sequence[Swap] = (), custom_mods: Sequence[str] = ()) -> EvalResult
  def list_slots(pob_xml: str) -> list[str]   # equippable slots incl. allocated jewel sockets
  ```
- **Stat whitelist:**
  - TotalEHP; Physical/Fire/Cold/Lightning/Chaos MaximumHitTaken.
  - Life, EnergyShield, Mana, Ward, Armour, Evasion, PhysicalDamageReduction.
  - EffectiveBlockChance, EffectiveSpellBlockChance.
  - Fire/Cold/Lightning/Chaos Resist, ResistOverCap and the max-res value.
  - Str/Dex/Int and ReqStr/ReqDex/ReqInt.
  - Spirit and spirit reserved/unreserved.
  - MovementSpeed (if present).
  - The implementer confirms the exact `mainOutput` key names and documents the mapping.
- **Sources:** `modDB:Tabulate("BASE", nil, <stat>)` plus INC where relevant. Labels:
  - "Item: Nightfall (Weapon 2)"
  - "Tree: Prism Guard"
  - "Jewel: Pale Sovereign's Demand"
  - "Config/Custom"
- **Swaps:** done at XML level.
  - Add `<Item id=new>escaped text</Item>` and point the active ItemSet `<Slot name=…>` at it.
  - For jewels, the active Spec `<Sockets><Socket nodeId=… itemId=…>`.
  - Verified quirk: exported XML has `<Slot itemId="4" itemPbURL="" name="Weapon 2"/>` (itemId BEFORE name). Parse attributes order-independently: `xml.etree.ElementTree` for reading, never a regex that assumes attribute order.
  - `keep_runes=True`: copy the replaced item's rune lines (`{enchant}{rune}…` in PoB text, `… (rune)` in game text) into the new item, up to its socket count.
  - No Lua string is ever built from user input. User text only enters through XML escaping and PoB's item parser.
- **Verified PoB facts** (probe on the fixture, 2026-12-22, `scratchpad/pobhl/probe.py`):
  - `build.calcsTab.mainOutput` keys: TotalEHP, Physical/Fire/Cold/Lightning/ChaosMaximumHitTaken, Life, EnergyShield,
    Mana, Ward, Armour, Evasion, PhysicalDamageReduction, BlockChance, EffectiveBlockChance,
    EffectiveSpellBlockChance, Fire/Cold/Lightning/ChaosResist, …ResistOverCap, Missing…Resist, Str/Dex/Int,
    ReqStr/ReqDex/ReqInt, Spirit, SpiritReserved, SpiritUnreserved, MovementSpeedMod.
  - Max res is not an output key: max = `<X>Resist + Missing<X>Resist` (54 + 21 = 75; −170 + 245 = 75).
  - Values can be `inf` (CI build: ChaosMaximumHitTaken, ChaosDotEHP). JSON stores them as `null`, flagged with "immune".
    `Life == 1` and `ChaosMaximumHitTaken == inf` → chaos-immune (Chaos Inoculation): hide the chaos res check.
  - Sources: `build.calcsTab.mainEnv.player.modDB:Tabulate("BASE", nil, stat)` → rows with `row.value` and
    `row.mod.source`, e.g. `"Item:3:Hate Pendant, Solar Amulet"`, `"Tree:61559"`, `"Skill:PurityOfFirePlayer"`, `"Base"`.
    Labels: Item → "Item: <name> (<slot>)" (slot from the item id → active ItemSet); Tree → "Tree: <node name>"
    (`build.spec.nodes[id].dn`); Skill → "Skill: <skill id>"; Base → "Base".
  - Info: `build.spec.treeVersion` ("1_0"), `build.spec.curClassName`, `build.spec.curAscendClassName`, `build.characterLevel`.
  - Stripped install (no images): PoB prints "Image '…' not found" WITHOUT newlines. The child must swallow PoB's
    console output (override `print`/`ConPrintf` in Lua; log at DEBUG at most). Nothing may reach the server's stdout.
  - Local test install: `.cache/pob` (gitignored, 67 MB, only TreeData `1_0` + `legion`, ref in `.cache/pob/POB_REF`).
    Engine tests use `POE2GP_TEST_POB_DIR` or `<repo>/.cache/pob`, and skip with a clear reason if both are missing.
- **Limits:** item text ≤ 6 KB; PoB code ≤ 256 KB; decoded XML ≤ 4 MB; ≤ 8 swaps; ≤ 40 custom lines of ≤ 200 chars.

### 4.2 Planner domain (`src/poe2gp/planner.py`, `src/poe2gp/planner_checks.py`)
Migration `022_build_planner.sql`:
- `planner_plans`
  - Columns: id, league_id FK, user_id FK, title, char_name, goal_text (markdown, short), overcap_warn INT DEFAULT 10, current_snapshot_id, goal_snapshot_id, created_at, updated_at.
- `planner_snapshots`
  - Columns: id, plan_id FK, role ('current'|'goal'|'history'), source ('pobb'|'code'|'bought'|'cli'), label, pob_url, pob_code (the code string), stats_json, sources_json, slots_json, info_json, created_by, created_at.
  - Every import or "bought" creates one. The plan points at current and goal. Old ones are the history.
- `planner_steps`
  - Columns: id, plan_id FK, position, title, kind ('gear'|'jewel'|'tree'|'gem'|'other'), slot NULL, detail (markdown), item_text NULL, custom_mods NULL (newline list), trade_url NULL, est_cost TEXT NULL (e.g. "18 div"), status ('planned'|'next'|'bought'|'done'|'skipped'), expected_json NULL (stats after applying this and all earlier open steps, computed), base_snapshot_id NULL, updated_at.
- `planner_candidates`
  - Columns: id, plan_id FK, step_id NULL FK, slot, item_text, item_name, result_json (EvalResult after), checks_json, base_snapshot_id, status ('open'|'bought'|'discarded'), created_by, created_at.
- `planner_targets`
  - Columns: id, plan_id FK, stat, op ('>='|'<='), value REAL, label.
  - Example: `LightningResist <= -200`, `TotalEHP >= 90000`.

`planner_checks.py` holds pure functions on EvalResult dicts:
- **Resistances:**
  - fire/cold/lightning: at max → ok; below → "missing X%".
  - Overcap > `overcap_warn` → "Y% over, could free a res affix/node".
  - Chaos: informational (Chaos Inoculation detected → hidden).
  - A target on a res (e.g. lightning ≤ -200 for Doryani builds) replaces the cap rule for that res.
- **Attributes:** required > have → missing.
- **Spirit:** reserved > available → missing.
- **Targets:** each target met / unmet with distance.
- **Goal gap:** for each whitelisted stat, goal − current, with direction. Plus a per-slot diff: same item name or different.
- **Empty sockets:** if the swapped-in item has more sockets than rune lines → warning "N empty socket(s); the replaced item had: <rune lines>". The UI offers "recalculate with the old runes" (`keep_runes=True`). Verified: the user's Svalinn game text has no rune lines → block 49 % instead of 54 %, EHP 54.2k instead of 60.8k.
- **Tweak hints** (rule-based, from `sources`):
  - On overcap, list the contributors that alone are ≤ the overcap amount: "Tree: X +15% cold res, the overcap is 19%, could respec".
  - Same for item affixes.
  - On undercap, show the deficit plus the biggest flexible contributors (jewel/tree) seen in the goal snapshot.
  - Hints are wording only, never auto-applied.
- **Delta:** before/after per stat with sign colouring rules (higher is better, except targets with `<=`).

### 4.3 CLI for Claude (`poe2gp planner …`)
- `planner list [--league slug]`
- `planner show <id> [--json]`: everything Claude needs to plan (stats, slots, sources, steps, candidates, targets, checks).
- `planner goal <id> (--pobb URL | --code-file F | --text "…")`
- `planner steps <id> --from steps.json [--replace]`: schema documented in `docs/build-planner.md`; recalculates `expected_json`.
- `planner target <id> --set "LightningResist<=-200" … | --clear`
- `planner eval <id> --slot "Weapon 2" --item-file F [--mods-file F]`: prints the delta and checks; nothing is stored unless `--save-candidate`.
- `planner import <id> --pobb URL | --code-file F`: new current snapshot.
- Claude runs these with `podman exec poe2gp-preview /app/.venv/bin/poe2gp planner …` (and later on Unraid).

### 4.4 Web (`web/planner_routes.py`, templates)
- **Nav:** "Planner" in the league links (after Craft).
- **`/l/{slug}/planner`:** list of plans, tabs "Mine" / "Group", plus "New plan" (title + pobb link or PoB code).
- **`/l/{slug}/planner/{id}`**, the visual plan:
  - **Header:** character (class/ascendancy/level/main skill), goal text, goal build link.
  - **Stat board:** current, goal and targets side by side.
    - Res bars with a cap line and an overcap warning band.
    - EHP and max hits as horizontal bars.
    - Checks list (✓ / ✗ / ⚠).
  - **Next up:** the steps as an ordered card list.
    - Each card shows kind icon, slot, title, detail, est cost, trade link, status pill, and the expected EHP / max-hit gain versus the previous step.
    - The owner can change status, reorder (up/down), edit and delete.
  - **Paste box** (owner): textarea + slot dropdown (pre-selected from Item Class; jewels list the allocated sockets) + optional "for step".
    - Result card: the item card (hover like the build pages), before → after table, checks, tweak hints.
    - Buttons: "Bought" (creates a new current snapshot with the swap), "Keep as candidate", "Discard".
  - **Equipment grid:** slots with the current item card. The goal's item for the slot appears on hover / below. Slots that a step targets are highlighted.
  - **History:** timeline of snapshots (import / bought) with an EHP sparkline (`charts.py`). Each entry shows its delta to the previous one.
  - **Stale marker:** a step or candidate calculated against an older snapshot shows "recalculate" (owner action).
- **Permissions:** any logged-in member sees every plan in the league. Edits require owner or admin (`require_user` + owner check + `csrf_protect`).
- **Rate limit:** evaluations per user 30 / 10 min.
- **Engine missing:** pages still work, numbers show "PoB engine not installed".
- **Phone view:** single column, same as the rest of the site.

### 4.5 Image (`Dockerfile`)
- New stage `pob`: `git clone --filter=blob:none --sparse` at `ARG POB_REF=4ca8cb2…`.
  - Keep `src` and `runtime/lua`.
  - Delete images and every `src/TreeData/<ver>` except the newest two.
  - Copy to `/opt/pob` (read-only).
- Add the `lupa` dependency. Ship the lua-utf8 shim inside the package.
- Licence note (PoB MIT) in README and `docs/build-planner.md`.

## 5. Tasks

| ID | Task | Depends on | Risk | Batch | Status |
|---|---|---|---|---|---|
| T1 | PoB engine package + child process (types.py + codec.py by orchestrator) | — | high | B1 | done: Sonnet after Qwen stalled; 2 review rounds (E1/E2) APPROVE + round-2 minors; 56 engine tests; mutation-checked rune fix; RSS flat ~360 MB; timeout 15 s |
| T2 | Migration + planner domain + checks | (T1 interface only) | med | B2 | done: Qwen 0af4fa4e built it; integration fix round finished by Sonnet (items 1–7 + goal-source hints + step.<field> errors); 46 planner tests |
| T3 | CLI `planner …` + `pob fetch` + docs/build-planner.md | T1, T2 | low | B3 | done (Sonnet; 22 tests; smoke run real engine 60,830 / 72,144 / 54,190; real `pob fetch` by orchestrator: 21 s, 79 MB, evaluates 60829.73) |
| T4 | Web routes, templates, CSS, nav, close_default on shutdown | T1, T2 | med | B4 | done (Sonnet; U1–U7, V1–V7, R1–R7, N1–N2; 41 route + item tests; Firefox desktop/phone checked) |
| T5 | Dockerfile pob stage + docs | T1 | low | B5 | done: T5.1 OK; T5.2 in container 60829.73; image +49.6 MB (424.5 vs 374.9 MB, after root trim: /opt/pob 50 MB = src, runtime/lua, LICENSE.md, manifest.xml (Launch.lua:59 devMode = no update check), POB_REF) |

Waves:
- W1: B1 (Qwen) ∥ B2 (Qwen). Disjoint files; B2 uses a fake engine.
- W2: B3 (Qwen) ∥ B4 (Sonnet, multi-file UI) ∥ B5 (Qwen).
- B1 is `risk: high`, so its slice gets an immediate review.

### T1 — PoB engine
- **Files:** `src/poe2gp/pob_engine/__init__.py`, `engine.py` (public API + process manager), `_lua.py` (runs inside the child process: lupa runtime, loader shim, evaluate), `xmlswap.py` (pure XML swap/escape/custom-mod injection), `shim/lua-utf8.lua`, `src/poe2gp/config.py` (`pob_dir`), `pyproject.toml` (lupa), `tests/test_pob_engine.py`, `tests/test_pob_xmlswap.py`, `tests/fixtures/pob/planner_build.xml` (the user's build, account/character names scrubbed).
- **Do:** see 4.1. Reference implementation: `scratchpad/pobhl/run.py` + `scen.py` (paths in §3).
- **Acceptance criteria:**
  - [ ] T1.1 WHEN the fixture build is evaluated with no swaps THE SYSTEM SHALL return TotalEHP within 0.5 of 60829.7 — test: `test_pob_engine.py::test_baseline_matches_pob` (skipped if PoB is not installed)
  - [ ] T1.2 WHEN the fixture's Weapon 2 is swapped for `tests/fixtures/pob/nightfall_pob.txt` THE SYSTEM SHALL return TotalEHP within 0.5 % of 72144.0, Armour 8294, ColdResist 75 (verified with the reference script) — test: `::test_swap_nightfall`
  - [ ] T1.3 WHEN game Ctrl+C text `tests/fixtures/pob/svalinn_game.txt` (no rune lines) is swapped into Weapon 2 THE SYSTEM SHALL parse it: Armour 5999 (±1 %), BlockChance 49, EffectiveBlockChance ≈ 73.99, TotalEHP ≈ 54190 (±1 %), `sockets["Weapon 2"] == {"count": 1, "runes": []}` — test: `::test_swap_game_text`
  - [ ] T1.3b WHEN the same swap uses `keep_runes=True` THE SYSTEM SHALL carry over the Ox Idol lines of the replaced Svalinn → BlockChance 54, EffectiveBlockChance ≈ 78.84, TotalEHP ≈ 60830 (±1 %) — test: `::test_keep_runes`
  - [ ] T1.4 WHEN custom mods `+27% to Cold Resistance`, `+2% to Maximum Cold Resistance` are given THE SYSTEM SHALL raise ColdResist from 54 to 77 — test: `::test_custom_mods`
  - [ ] T1.5 WHEN item text contains `</Item>`, `<`, `&` or quotes THE SYSTEM SHALL escape it so the XML stays well-formed and the text is not interpreted as XML — test: `test_pob_xmlswap.py::test_escaping`
  - [ ] T1.6 IF the input exceeds the size limits in 4.1 THEN THE SYSTEM SHALL raise `EngineInputError` without starting Lua — test: `test_pob_xmlswap.py::test_limits`
  - [ ] T1.7 IF an evaluation exceeds the timeout or the child dies THEN THE SYSTEM SHALL raise `EngineError` and serve the next call with a fresh child — test: `test_pob_engine.py::test_timeout_restarts` (uses a fake slow child)
  - [ ] T1.8 WHEN `sources["ColdResist"]` is read for the Nightfall swap THE SYSTEM SHALL include a labelled entry "Item: Nightfall (Weapon 2)" with +40 (PoB rolls `+(30-40)%` at range 1; corrected 2026-12-22) — test: `::test_sources_labels`
  - [ ] T1.9 WHEN `list_slots` runs on the fixture THE SYSTEM SHALL list the gear slots and the allocated jewel sockets as `Jewel <nodeId>` — test: `::test_list_slots`
  - [ ] T1.10 IF PoB is not installed THEN `available()` SHALL be False and `evaluate` SHALL raise `EngineUnavailable` — test: `::test_unavailable`

### T2 — Planner domain
- **Files:** `src/poe2gp/migrations/022_build_planner.sql`, `src/poe2gp/planner.py`, `src/poe2gp/planner_checks.py`, `tests/test_planner.py`, `tests/test_planner_checks.py`
- **Do:** 4.2. CRUD with owner checks (`PermissionError`, like `crafts.py:169`). `import_snapshot(plan, code|url, role)`, `evaluate_candidate`, `mark_bought` (new current snapshot = current code + swap; re-encode the PoB code), `set_steps(plan, steps, replace)`, `recalc_steps` (cumulative expected stats), `set_targets`. The engine is injected (protocol), so tests use a fake.
- **Acceptance criteria:**
  - [ ] T2.1 WHEN fire/cold/lightning are 75/76/75 at max 75/77/75 with overcap 0/33/10 and overcap_warn=10 THE SYSTEM SHALL report cold "33 % over" as a warning and the others ok — `test_planner_checks.py::test_res_overcap`
  - [ ] T2.2 WHEN a target `LightningResist <= -200` exists THE SYSTEM SHALL judge lightning by the target, not the cap — `::test_target_overrides_cap`
  - [ ] T2.3 WHEN ReqStr 249 > Str 224 THE SYSTEM SHALL report "missing 25 Strength" — `::test_attribute_deficit`
  - [ ] T2.4 WHEN cold is 19 % over and the sources contain a tree node with +15 % cold THE SYSTEM SHALL emit a hint naming that node — `::test_tweak_hint_overcap`
  - [ ] T2.4b WHEN an eval result has `sockets[slot].count > len(runes)` and the base had runes in that slot THE SYSTEM SHALL emit the empty-socket warning listing the old rune lines — `::test_empty_socket_warning`
  - [ ] T2.5 WHEN a candidate is marked bought THE SYSTEM SHALL create a history snapshot, move `current_snapshot_id`, mark the linked step `bought`, and leave older snapshots intact — `test_planner.py::test_mark_bought`
  - [ ] T2.6 WHEN steps are set THE SYSTEM SHALL compute `expected_json` cumulatively (step n includes steps 1..n that are not done/skipped) — `::test_recalc_cumulative`
  - [ ] T2.7 IF a non-owner non-admin edits a plan THEN THE SYSTEM SHALL raise PermissionError — `::test_owner_only`
  - [ ] T2.8 WHEN the current snapshot changes THE SYSTEM SHALL mark open candidates and steps with an older base as stale — `::test_stale`

### T3 — CLI + docs
- **Files:** `src/poe2gp/cli.py`, `docs/build-planner.md`, `tests/test_cli_planner.py`
- **Do:** 4.3, plus `pob fetch`. `planner show --json` is stable and documented, because Claude reads it.
- **Acceptance criteria:**
  - [ ] T3.1 WHEN `planner steps <id> --from f.json --replace` runs THE SYSTEM SHALL replace the steps and print a one-line summary per step with the expected EHP — `test_cli_planner.py::test_steps_replace`
  - [ ] T3.2 WHEN `planner show <id> --json` runs THE SYSTEM SHALL output valid JSON with keys plan, current, goal, steps, candidates, targets, checks — `::test_show_json`
  - [ ] T3.3 IF steps.json fails schema validation THEN THE SYSTEM SHALL exit 2 with the field path and change nothing — `::test_steps_invalid`

### T4 — Web
- **Files:** `src/poe2gp/web/planner_routes.py`, `src/poe2gp/app.py` (include), `src/poe2gp/templates/planner_list.html`, `planner.html`, `_planner_stats.html`, `_planner_step.html`, `_planner_paste.html`, `src/poe2gp/templates/base.html` (nav), `src/poe2gp/static/*.css`, `tests/test_planner_routes.py`, `tests/test_nav.py`
- **Do:** 4.4. Reuse `_item_card.html`, `gear_view.item_card`, the PoB fetch path from `pob_import_routes`, and `charts.py`. HTMX for paste → result.
- **Acceptance criteria:**
  - [ ] T4.1 WHEN a member opens another user's plan THE SYSTEM SHALL show it read-only (no paste box, no edit buttons) — `test_planner_routes.py::test_group_read_only`
  - [ ] T4.2 WHEN the owner pastes an item and picks a slot THE SYSTEM SHALL render the before/after table, checks and the item card (fake engine) — `::test_paste_renders_delta`
  - [ ] T4.3 WHEN "Bought" is posted with a valid CSRF token THE SYSTEM SHALL create the snapshot and redirect to the plan — `::test_bought_flow`
  - [ ] T4.4 IF the engine is unavailable THEN the plan page SHALL render with "PoB engine not installed" and no 500 — `::test_engine_missing`
  - [ ] T4.5 IF a user exceeds 30 evaluations / 10 min THEN THE SYSTEM SHALL answer 429 — `::test_rate_limit`
  - [ ] T4.6 WHEN a pobb.in link that is not a canonical build URL is given THE SYSTEM SHALL reject it without fetching (reusing `pobb_page_url`) — `::test_pobb_validation`
  - [ ] T4.7 the nav SHALL show "Planner" for the league — `tests/test_nav.py`

### T5 — Image
- **Files:** `Dockerfile`, `README.md`, `docs/deploy.md`
- **Acceptance criteria:**
  - [ ] T5.1 WHEN the image is built THE SYSTEM SHALL contain `/opt/pob/src/HeadlessWrapper.lua`, no `*.png` under `/opt/pob`, and at most two TreeData versions — check: `podman run --rm img sh -c 'test -f … && ! find /opt/pob -name "*.png" | grep -q .'`
  - [ ] T5.2 WHEN the container runs `poe2gp planner eval` on the fixture THE SYSTEM SHALL print TotalEHP ≈ 60830 — manual check, recorded in the review log
  - [ ] T5.3 the image size increase SHALL be ≤ 150 MB (recorded)


### Integration findings (orchestrator, 2026-12-22: real engine + Firefox screenshots, desktop 1280 / phone 390)
- OK: numbers match PoB (60,830 → 72,144 Nightfall; Svalinn game text 54,190), no horizontal scroll at 390/1280, phone single column, tweak hints name real tree nodes.
- B2 fix round (Qwen): res checks used Missing* keys (engine emits *ResistMax) → "Cold at cap (54%)"; candidate checks judged the old build; mark_bought ignored keep_runes; no single-step API; old goals mixed into history.
- B4 fix round (Sonnet), after B2:
  - U1: item card for pasted PoB item text shows `<ModRange …>` lines as mods and as base type → parse PoB text properly (drop ModRange / meta lines like Unique ID, Item Level, Quality, Sockets, Rune, LevelReq, Implicits, {tags}/{range}); show runes.
  - U2: game text: flavour text renders as mod lines (Svalinn's "The priests found …").
  - U3: "Next up" panel stretches to the right column's height (big empty box) → align grid items to start.
  - U4: before column coloured like after → only the change column gets colour.
  - U5: step without item text says "EHP no change" → say "no item yet — paste one for this step".
  - U6: switch the routes to the new planner step functions (no raw SQL), list_history, keep_runes on candidates.
  - U7 (added): owner-only Targets form in plan settings (set_targets/get_targets); res bars judge by a ≤/≥ target and show its marker. Reason: without it a Doryani build's −170 lightning reads as "245 short of the cap" in red until Claude sets a target via CLI.
  - Also an optional "Extra modifier lines" textarea on the paste box (custom_mods, e.g. tree nodes).
- B2 follow-up (Sonnet): all_checks passes goal sources to tweak_hints (undercap hint with goal contributors); single-step errors named `step.<field>`.
- B2 wording: tweak hints say "could respec" for items too → items: "an affix could be swapped or rerolled".

## 6. Open questions / decisions
- [x] Engine location → inside the site container (user, 2026-12-22).
- [x] Visibility → the group sees everything, the owner edits (user, 2026-12-22).
- [x] Paste checks → before/after, caps & requirements, gap to goal, tweak hints (user, 2026-12-22).
- [x] Character input → pobb.in link or PoB code (user, 2026-12-22).
- [x] `code_from_source` = public alias of the hardened pobb/code reader in web/pob_import_routes.py (orchestrator, shared by B3/B4).
- [x] Public mirror: the planner may go public. The fixture build must have account/character names scrubbed.

- [x] Previous change (spec D) → local commit after a clean review (user OK, 2026-12-22). Qwen review APPROVE; 3 minors fixed (whole-word league match, key items only from research/seed, hotfix note).
- [x] Fixtures: `tests/fixtures/pob/planner_build.xml` (user's build, character hash blanked, no account names), `nightfall_pob.txt`, `svalinn_game.txt`. Reference numbers verified with `/tmp/claude-1000/s/192439046079/scratchpad/pobhl/swapcheck.py`.

## 7. Review log
- gate round (final, 2026-12-22): PASS all (hygiene, syntax, format, lint, test) on 51 files since f50af3a.
- Final review round 0: R1–R5 CHANGES_REQUESTED (domain 9, checks 9, routes 7, views 7, CLI/docs 8); E1 re-check APPROVE + cross-slice same-slot. Fix round 1 → same implementers; engine: ElementalResist/ResistMax sources + EngineBusy. Gates after fix round 1: PASS all (52 files); full suite 1688 passed. Re-check round 1 sent to the same reviewers with delta-1.
- Re-check round 1: R1 domain APPROVE (+3 minors), R4 views APPROVE (+2 minors), R5 CLI APPROVE (typo fixed), R2 checks CHANGES (all-elemental hint + 2 minors), R3 routes CHANGES (charge cap + recalc 503). Fix round 2 done; orchestrator: _engine_unavailable matches REASON_* constants (removed .lower()). Gates PASS; full suite 1697. Re-check round 2 (R2, R3) with delta-2.
- Re-check round 2: R2 checks APPROVE, R3 routes APPROVE. Orchestrator minors: /recalc maps REASON_BUSY→503 busy text and REASON_FAILED→503; all-elemental hint triggers when any element > overcap_warn (safety: value ≤ lowest overcap). All five slices + E1 APPROVE.
- Close: gates PASS (52 files); full suite 1697 passed; end-to-end with real PoB: Nightfall 60,830→72,144; two jewel steps in the same socket → later replaces earlier (+10 cold/+20 lightning difference exactly); no-effect step reuses numbers; real `pob fetch` installs 50 MB and evaluates 60829.73; T5.2 in container 60829.73; image +49.6 MB.
- Final review: R1 domain, R2 checks, R3 routes, R4 views/templates, R5 CLI/Docker/docs (Opus, parallel) + E1 reviewer re-check of engine round-2 changes.
Gates (`gates.py 85ef95a+D`), one line per run:

| Round | Slice (files) | Lines | Verdict | Key findings | Resolution |
|---|---|---|---|---|---|
| 1 | E1: xmlswap, types, codec, research/pob, test_pob_xmlswap, test_pob_codec | ~720 | CHANGES_REQUESTED | 3 major (control chars break stored XML; legacy customMods newlines/migration; keep_runes counting with "Rune: None" and merged runes), 4 minor (depth limit, allocated jewel sockets, 4 MB cap, str custom_mods) | fix round 1 → Sonnet B1 |
| 1 | E2: _lua, engine, __init__, shim, config, test_pob_engine | ~650 | CHANGES_REQUESTED | 3 major (relative pob_dir, child RSS grows to 1.2 GB, jewel source label), 6 minor (lock timeout, idle race, startup check, Lua-error test, stale comment, CI env) | fix round 1 → Sonnet B1 (snapshot 529528f) |
| 2 | E1 delta (engine-r2) | ~480 | APPROVE | all 7 fixed; new minors: Rune: None in line-copy path drops carried runes, CDATA edge | fix round 2 → Sonnet B1 (+ timeout 30→15 s) |
| 2 | E2 delta (engine-r2) | ~430 | APPROVE | all 9 fixed; kill-child-on-error deviation accepted; tip: weight engine errors 5× in the web rate limit | sent to B4 |

## 8. Outcome
Done 2026-12-22. The site has a per-character build planner backed by an in-process headless PoB-PoE2 (pinned 4ca8cb20, MIT):
- **Import:** pobb.in link or PoB code; current and goal snapshots.
- **Steps:** an ordered plan with cumulative expected numbers. Same-slot steps replace each other. At most 30 steps. Stale steps show a reason.
- **Paste box:** before/after numbers, res caps with an overcap warning, attributes and spirit, gap to the goal, tweak hints (tree/item/jewel only; all-elemental affixes hinted only when safe), an empty-socket warning, a keep-runes option and extra modifier lines.
- **Candidates:** Keep / Bought (the new current snapshot plus history) / Discard.
- **Targets** (e.g. LightningResist ≤ −200) with bars.
- **Access:** the group reads, the owner/admin writes.
- **CLI** (`poe2gp planner …`, `poe2gp pob fetch`) for Claude to write plans.
- **Docker:** PoB baked into the image (+49.6 MB).
- **Safety:** every PoB evaluation is rate-limited (30 per 10 min, failures ×5, busy not charged). No engine call happens inside a DB write transaction. The item parser is hardened against ReDoS. Stale reasons are fixed strings.

Review: 5 Opus slices + the engine reviewer. Round 0 found 40 findings (8 major in the domain/routes/views/CLI); two fix rounds; all APPROVE. Tests: 1697 passed.

### Follow-ups
- First plan to seed after the deploy: the user's cursebot. Steps: Nightfall back in → Pale Sovereign (Lesser Aegis + Moderate Insulation) → Greater Aegis → Prism Guard + armour-to-lightning node. Target: LightningResist ≤ -200.
