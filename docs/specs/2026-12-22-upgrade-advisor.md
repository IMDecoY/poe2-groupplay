# Spec: Upgrade advisor (part 1 of 2; part 2 = craft planner rebuild)

- **Status:** done (2026-12-22)
- **Created:** 2026-12-22 · **Updated:** 2026-12-22
- **Owner:** user · **Orchestrator:** main session
- **Base commit:** ab597bf
- **Replaces:** the unapproved draft `2026-12-22-upgrade-finder.md` (its design is kept here and extended)

## 1. Goal
The planner should find the best way to spend the user's currency by itself. Recommendations have to be airtight: before anything costs real divines, every reasonable option has been priced and measured in PoB, so a beginner can't beat the advice with 30 seconds of thinking.

Two failures this has to prevent:
1. **Cheap fix missed.** Claude suggested an ~18 div jewel for a 21% cold res hole. The user fixed it for ~8c (a better-rolled Alpha's Howl plus Esh's Catalysts on both Ventor's Gambles).
2. **Patch bought instead of saving.** The 18 div jewel goes into the same socket as the planned ~60 div Greater Aegis jewel. That spends a third of the real upgrade on a stopgap that gets thrown away later. User: "should i really spend almost 20 div just to get 20% cold res … that cant be right".

What the advisor does, automatically after every import or "Bought":
- Measures every option in headless PoB on **one value scale** (§4.0): EHP, weakest max hit, and damage. For a support build, damage means **the linked carry's full DPS with the support's buffs and curses applied**, through PoB's Party tab.
- Generates options from five sources:
  1. **Roll headroom:** each rolled mod at its best roll.
  2. **Quality and catalysts.**
  3. **Runes and soul cores.**
  4. **Tree:** respecs and nearby notables.
  5. **Market sweep:** for every slot, the best replacement items on trade within budget. PoB's own trade-query generator builds the search; the hits are fetched and each one is evaluated in PoB.
- Prices every option with live data: instant-buyout trade searches, poe.ninja, or a Divine Orb estimate.
- Ranks the options by value per divine, with a second view of the biggest upgrades within budget. Free options come first.
- **Patch check:** flags any option or plan step that a later plan step throws away, and shows what saving instead would mean. It also audits the plan's own steps.
- **Gap view:** for each failing check (missing res, attributes, spirit, a missed target), every way to fix it, cheapest first.

User decisions (2026-12-22):
- All five levers; live prices; runs automatically after import/buy.
- Damage for support plans = the carry's DPS; the user will send the monk's pobb.in.
- Ranking is not a user setting: "obviously if there is an upgrade that doubles my ehp that should be weighted more than an upgrade that fixes my rescaps, but also if there is an upgrade that triples my carry's dps that should weigh more than like 10% more ehp".
- Advisor first, then part 2 (craft planner rebuild on real game data: spawn-weighted odds, every omen checked against the game's text, Forgemark and Fracturing, simulated cost per method, buy-finished baseline). Part 2 then feeds "craft it for ≈ X" into the advisor's Replace options.

## 2. Non-goals
- No crafting routes in part 1. Replace options show trade prices only; craft estimates come with part 2.
- No automatic buying and no automatic plan edits. The owner clicks "Keep" / "Add as step".
- No in-person trade listings: instant buyout only, `status: securable`.
- No user-tunable ranking weights. The value scale is fixed and documented (§4.0) and shown as a breakdown on every option.

## 3. Context (research 2026-12-22)
**PoB item text** (`.cache/pob/src/Classes/Item.lua`):
- Parser `ParseRaw` :516, writer `BuildRaw` :2038.
- Editable lines:
  - `Quality:` :888
  - `Catalyst:` :1018 (the name must be in `catalystList` :15)
  - `CatalystQuality:` :1024
  - `Rune: <name|None>` :901 (the stats are re-derived from the name via `data.itemMods.Runes`, `UpdateRunes` :2343)
  - `Sockets:` :890
  - `{range:r}` on mod lines :983
- `NormaliseQuality` :2009 raises quality to 20 for non-unique, non-corrupted items. Uniques keep their own value.

**Roll value:** `ItemTools.lua:433` `applyRange`: `min + r*(max-min)`, then sign, then catalyst/quality scaling via `modScalability`. Rounding helpers are in `Common.lua:754`. We never recompute values in Python: we edit `{range:r}` and let PoB evaluate. Python computes a displayed "rolled X of A–B" only for single-range lines.

**Catalysts:** `catalystList` / `catalystTags` (`Item.lua:15-31`). Scalar `(100+q)/100` on mods with matching tags (`:33-64`). Jewellery takes them (ItemsTab :792). Per-use amount and max: see §6 R1.

**Quality:** defences ×(1+q/100) (`Item.lua:2817`); weapons phys ×(1+q/100).

**Runes:**
- Data in `src/Data/ModRunes.lua`: ~318 names. Each entry has type Rune/SoulCore/Idol/…, slot keys, `levelReq`, stat lines.
- Slot resolution: `GetSocketedAugmentTypes` `Item.lua:2602`.
- Socket count: `Sockets:` S count, else the base's inferred count.

**Tree** (`src/Classes/PassiveSpec.lua`):
- Data: `src/TreeData/1_0/tree.json` (5443 nodes, `connections`).
- Load: `ImportFromNodeList` :429 silently drops disconnected nodes.
- Path and allocation helpers:
  - `GetAllocationPath` :1003
  - `AllocNode(node, altPath)` :1096
  - `DeallocSingleNode` :1175
  - `DeallocNode` :1190 (removes all `node.depends`)
- Points: `CountAllocNodes` :1205; budget at `Build.lua:1018` (warning only).
- Attribute choice: `<Overrides><AttributeOverride>`. Weapon-set nodes: `<WeaponSetN nodes=…>`.
- Headless: `build.spec` via `HeadlessWrapper.lua:53`.

**Project:**
- Background-run pattern to copy: `research/pipeline.py:115` (a row is the lock, a partial unique index), `:219` startup sweep "interrupted: server restarted", `:176` stale heartbeat, `web/research_routes.py:218` daemon thread, `_research_events.html:4` htmx poll every 3 s.
- Engine: one process-wide singleton (`pob_engine/engine.py:252`) with a 15 s lock. The finder must use **its own `PobEngine` instance**, so the user's paste/eval never gets "busy".
- `xmlswap.py`: `_summary` :253 and `_slot_item_ids` :177 read items. There is no raw-text-per-slot helper and no tree edit yet.
- Trade: `links.py:14` `trade_query` / `trade_url` only build links; `leagues.py:17` is the only trade API call (`leagues.name` = trade league name).
- Prices: `prices.py`, `price_cache.value_div` per league and item id. It includes `divine` = 1, `exalted`, `chaos` (verified in the preview DB). Read via `price_by_name` / `price_of`.
- HTTP: `leagues.py:21-22` UA and timeout. Rate-limit handling pattern: `research/reddit_api.py:217`.

**Trade API, verified live 2026-12-22** (anonymised fixtures in `/tmp/claude-1000/s/192439046079/scratchpad/tradefx/`, to be moved to `tests/fixtures/trade/`):
- `GET /api/trade2/data/stats`: groups pseudo/explicit/implicit/fractured/crafted/enchant/rune/desecrated/…. Entries look like `{id:"explicit.stat_4220027924", text:"#% to Cold Resistance"}` (no leading `+`).
- `POST /api/trade2/search/poe2/<League>` with `{"query":{"status":{"option":"securable"},"name","type","stats":[{"type":"and","filters":[{"id","value":{"min"}}]}]},"sort":{"price":"asc"}}` returns `{id, complexity, result:[hashes], total}`.
- Rate limits:
  - search: `x-rate-limit-ip: 5:10:60,15:60:300,30:300:1800` (+ 600/6 h); state in `x-rate-limit-ip-state` as `hits:period:penalty`.
  - fetch (`GET /api/trade2/fetch/<≤10 hashes>?query=<id>`): `12:4:10,16:12:300,50:300:300`.
- Fetch result: `listing.price {type:"~b/o", amount, currency:"chaos"|"exalted"|"divine"…}` and `listing.method` "psapi". `item.explicitMods` are objects `{description, hash, mods:[{magnitudes:[{min,max}]}]}`.
- Example: Alpha's Howl, Plumed Cap, cold res ≥ 70, instant buyout: 1082 listings, cheapest 5 chaos.


**Additional research for the advisor (2026-12-22, PoB pinned at 4ca8cb2):**
- **Damage outputs:**
  - `FullDPS` = the sum over the Full DPS skill list (`Modules/Calcs.lua:277` calcFullDPS, written by `:527-531`). It's the number PoB's power report and compare tab use.
  - `CombinedDPS` = the main skill's total (`CalcOffence.lua:6956`).
  - Fallback when FullDPS is missing: `Data.lua:198-206` GetFromOutput.
  - Our wrapper returns none of them today (`pob_engine/_lua.py:26-61` STAT_KEYS). Adding numeric keys is a one-line change; `SkillDPS` is a table.
- **Support effect on a carry (Party tab):**
  - The support exports buffs via `CalcPerform.lua:3920` setBuffExports when `partyTab.enableExportBuffs` is on (`PartyTab.lua:26` defaults to false; `CalcPerform.lua:1436` needs a mode other than CALCULATOR).
  - The carry imports them: `PartyTab.lua:162-286` finishImport (Aura, Curse, Warcry, Link, EnemyConditions, EnemyMods, PartyMemberStats). Saved as `<ImportedBuffs name=…>` (`:575-620`), loaded at `:516-558`, applied at `CalcPerform.lua:1434` (`env.partyMembers`): auras `:3100-3155`, curses `:3259-3285`.
  - Support stat names: `CurseEffectMod`, `AuraEffectMod`, `EnemyCurseLimit`, `PresenceRadius`.
- **PoB's trade-query generator** is present in PoB-PoE2:
  - `Classes/TradeQueryGenerator.lua`: StartQuery :826 uses `calcsTab:GetMiscCalculator()` :913; GenerateModWeights :694 tests each trade mod in the slot and stores `weight = meanStatDiff / value`; GeneratePassiveNodeWeights :761; FinishQuery :996 builds a `type = "weight"` stat group :1051 / :1099.
  - Mod data: `Data/QueryMods.lua`, `Data/TradeSiteStats.lua`.
  - Trade item JSON → PoB item text: `TradeQueryRequests.lua:288-455` FetchResultBlock (`item_string`).
  - Scoring a fetched item: `TradeQuery.lua:845` getTradeStatRatio, `:895` GetResultEvaluation (`new("Item"):Item(item_string)`, then the calc with `repSlotName`/`repItem`).
  - `Calcs.lua:91` getMiscCalculator is the fast calculator.
  - We reuse the Lua weight generation and the JSON → text conversion. HTTP stays in Python (our rate limiter); PoB's own `TradeQueryRateLimiter` and `TradeQueryRequests` HTTP code are not used.

## 4. Design

### 4.0 Value scale (fixed, no user setting)
Every option is one variant of the current build. It is evaluated in PoB, and compared with the base by **relative** change, so doubling EHP is worth the same as doubling DPS.

- **Measured per evaluation:**
  - `EHP` = TotalEHP.
  - `hit` = the weakest max hit: the minimum over phys/fire/cold/lightning/chaos max hit. Res holes show up here.
  - `DPS`:
    - support plan with a linked carry → the **carry's** FullDPS with this variant's exported buffs imported (§4.5);
    - otherwise → the build's own FullDPS (CombinedDPS fallback);
    - support plan without a carry → none (damage term 0, the panel says "link your carry to score damage").
- **Value:** `U = 0.30·ln(EHP'/EHP) + 0.20·ln(hit'/hit) + 0.50·ln(DPS'/DPS) + Σ_targets 0.05·progress`.
  - `progress` = the fraction of a user target's gap that the variant closes (−1..1, e.g. lightning ≤ −200).
  - So defence and damage weigh the same (0.5 each).
  - A 2× EHP option ≈ 0.21 + its max-hit gain. A 3× carry-DPS option = 0.55. +10% EHP ≈ 0.03 + max hit.
  - The user's examples come out in the requested order.
- **Hard rules (variant dropped):**
  - an attribute or spirit requirement that passes at base fails;
  - a resistance cap met at base is no longer met;
  - a met target is lost.
  - These are the "breaks" from the planner's checks.
- **Ranking:**
  - **Best value** (default tab): options with `U ≥ 0.005`, sorted by `U / max(cost_div, 0.02)`. Free options (cost 0: tree, already owned) first, by U.
  - **Biggest upgrades:** options with cost ≤ the plan budget (or any cost if no budget is set), sorted by U.
  - Both views use the same stored rows. Each row shows the breakdown: ΔEHP %, Δweakest hit %, Δdamage % (carry or own), target progress, cost, value per div.
- **Patch flag:** see §4.6. A flagged option is never hidden. It shows "temporary until step N" with its real net cost, and ranks by that net cost.
- **Noise floor:** a ΔDPS or ΔEHP under 0.5% counts as 0 (PoB rounding, flask/config jitter).
- The constants live in `planner_value.py`; changing them needs a spec change. Unit tests pin the user's three example orderings.

### 4.1 Engine extensions (`src/poe2gp/pob_engine/`)
- **Pure Python (no Lua):**
  - `xmlswap.item_texts(xml) -> dict[slot, EquippedItem]`. EquippedItem is `{slot, item_id, text, name, base, rarity, quality, catalyst, catalyst_quality, sockets, runes, corrupted}`. It covers the active item set and the socketed jewels (`Jewel <nodeId>`).
  - `pob_engine/variants.py`:
    - `rolled_lines(text) -> list[RolledLine]`: index, text, kind (implicit/explicit/rune/enchant), flags (crafted/fractured/desecrated), ranges [(min, max)], r, tags.
    - `with_range(text, line_index, r)`
    - `with_quality(text, q)`
    - `with_catalyst(text, name, q)`
    - `with_rune(text, socket_index, name)`
    - `displayed_value(line, r)`, only for single-range lines; otherwise None.
  - All functions are pure, keep every other line byte-identical, and raise `EngineInputError` on items they can't edit.
- **Lua ops** (child-process protocol, same safety as `evaluate`):
  - `tree_info(xml)`: returns:
    - points used and budget (`CountAllocNodes`, usedMax/ascMax)
    - allocated nodes: id, name, type, stats, ascendancy, `len(depends)`
    - candidate notables/keystones/jewel sockets within `max_points` path length (default 6): id, name, stats, path ids, path length, from `GetAllocationPath`
  - `evaluate(..., tree={"alloc":[ids], "dealloc":[ids]})`: a new optional argument.
    - Deallocation goes through `DeallocNode`. It is refused (`EngineInputError`) if it would remove nodes outside the given dealloc set. Ascendancy and class-start nodes are refused.
    - Allocation goes through `AllocNode` with the shortest path.
    - The returned `EvalResult.info["tree_delta"]` is `{added, removed, points_delta}`.
    - The XML stays the source of truth (no persistent Lua state between calls).
  - `rune_catalog(xml, slot)`: runes, soul cores and idols that fit the item in `slot`: name, type, levelReq, stat lines. Python then keeps the highest tier ≤ character level per family (the name without Lesser/Greater/Perfect prefixes).
- Every new op is covered by real-PoB tests on `tests/fixtures/pob/planner_build.xml`.

- **More stat keys:** `FullDPS`, `FullDotDPS`, `CombinedDPS`, `TotalDPS`, `CurseEffectMod`, `AuraEffectMod`, `EnemyCurseLimit`, `PresenceRadius`, plus the per-type max-hit keys if they aren't in STAT_KEYS yet. Missing keys are simply absent.
- **Party ops (risk high):**
  - `export_buffs(xml) -> str`: evaluates with `partyTab.enableExportBuffs = true` in MAIN mode. Returns the exported buff block (the XML text PoB's Party import reads: Aura, Curse, Link, EnemyConditions, EnemyMods, PartyMemberStats).
  - `evaluate(carry_xml, imported_buffs=str)`: replaces the carry's `<ImportedBuffs>` with the given block, then evaluates. Python-side XML edit, so the XML stays the source of truth.
  - **Proof test:** the support fixture's curses imported into the carry fixture raise the carry's FullDPS by > 5% compared with no import.
  - **Fallback if PoB doesn't carry an enemy effect over** (e.g. Doryani's "Enemies in your Presence have Lightning Resistance equal to yours"): we set the carry's matching config input (enemy lightning resistance) from the support's LightningResist. That's a documented per-mechanic shim with its own test; it's added only if the proof test shows the effect is missing.
- **Curse shim (added in review round 1):** PoB fills the carry's curse slots with its own curses first; ally curses (priority 0) only take empty slots, and with too few slots it picked curses by hash order (nondeterministic). Lua `__p2gp_curse_shim` (runs when `imported_buffs` is given):
  - it reads the curses the carry applies alone (`env.curseSlots`, priority > 0);
  - it adds `max(0, imported non-mark curses not already applied − free own slots)` extra slots (cap 10);
  - it disables the carry's surplus own curse gems; item-granted surplus is reported as `unmanaged`;
  - `EnemyCurseLimit` is reported pre-shim; `info["curse_shim"]` holds the details.
  - Result = each player applies their own curses up to their own limit, as in game. Measured: carry 374,069 → 870,674.
- **Trade ops (risk high):**
  - `trade_weights(xml, slot, stat_weights, max_mods=30) -> {query_stats, weights, base_filters}`: runs TradeQueryGenerator's mod-weight generation for the slot, headless, with no HTTP. `stat_weights` mirror §4.0: TotalEHP and the carry/own DPS stat. Support plans also get the buff stats (CurseEffectMod, AuraEffectMod) with weights calibrated per run by one carry evaluation per stat. Returns the weighted stat group, ready to send.
  - `item_text_from_trade(json_item) -> str`: PoB's FetchResultBlock conversion.
  - `evaluate(..., swaps=[(slot, item_text)])` already exists and scores fetched items.

### 4.2 Advisor domain (`src/poe2gp/planner_finder.py`, `planner_value.py`, `planner_costs.py`, migration 023)
- **Variants per lever** (base = the plan's current snapshot):
  - **Rolls:** for each equipped item, each explicit/implicit line with `0 < r < 1` → `r=1`. If `min < 0`, or the stat has a `<=` target → also `r=0`. Multi-range lines set all ranges. Fractured lines: skipped (Divine does not reroll fractured values; research 2026-12-22, LIKELY). Runes/enchants: skipped.
  - **Unique rolls are priced by real listings:** the cheapest 3–5 instant-buyout copies (filtered on every other rolled line the build depends on) are evaluated as swaps; the cheapest one with no hard-rule break and U ≥ the roll variant's U sets the price. A Divine estimate on a unique says "rerolls every line".
  - **Quality:** each non-corrupted item with quality < 20 (gear and weapons; flasks and charms skipped) → 20.
  - **Catalysts:** each non-corrupted jewellery item × each catalyst at max quality (§6 R1). Keep the best catalyst per item. An item that already has a catalyst is also tested with the others.
  - **Runes:** each item with sockets: for each socket that is empty or holds a rune, try each eligible rune from `rune_catalog`. Keep the best 3 per item.
  - **Tree:** from `tree_info`:
    - (a) removal of allocated nodes that only feed an overcapped res;
    - (b) addition of candidate notables (path ≤ 6 points) when points are unspent;
    - (c) pairs: each safe removal + each of the 5 best additions that fit the freed points.
  - **Replace (market sweep, §4.4).**
- **Budget per run:** at most 1500 engine evaluations and 20 minutes. Order: rolls, quality, catalysts, runes, tree, then market. A run that hits the budget is marked "partial: budget reached".
- **Scoring:** §4.0. Dedupe per (slot, lever), and for rolls per (slot, line, direction). Store at most 60 options per run (top 30 per view, merged).
- **Costs** (`planner_costs.py`; everything converted to divines via `price_cache`):
  - **Roll on a unique:** trade search for the same unique with that stat ≥ the needed value. Cheapest instant buyout, plus a trade link.
  - **Roll on a rare/magic:** Divine Orb estimate: p = P(line ≥ needed) over the integer range, expected divines = 1/p. Labelled "estimate".
  - **Quality / catalyst:** uses × price, using the §6 R1/R2 per-use values; the note says "assumed" while they're unverified.
  - **Rune:** poe.ninja price by name.
  - **Tree:** cost 0 ("respec, N points"; gold isn't converted).
  - **Replace:** the listing's own instant-buyout price.
- **Trade client** (`trade_api.py`):
  - A process-wide limiter parses `x-rate-limit-ip` / `-ip-state` per policy and keeps one hit of headroom. It honours 429 `Retry-After`.
  - Fixed host `www.pathofexile.com`, the project UA, 20 s timeout.
  - At most 20 searches and 40 fetches per run.
  - `trade_price_cache` TTL 1 h.
  - Only `~b/o` / `~price` listings with method psapi/securable, in a currency known to `price_cache`.
- **Stat-id map** (`trade_stats.py`): `/api/trade2/data/stats` cached for 24 h; `stat_id_for(line_text, group)`.

### 4.3 Market sweep (lever "Replace")
For each equipped gear slot and each socketed jewel:
1. Lua `trade_weights` gives the weighted stat group for that slot. Python adds:
   - the base category of the current item (same item class; weapon type kept for weapons and off-hands);
   - a level requirement ≤ the character level;
   - `status: securable`;
   - `price ≤ plan budget` (if set);
   - sort by the weighted sum, descending.
2. **Resistance safety:** if the current item provides res that a cap needs, the query also requires that res ≥ the amount the cap needs. This keeps the search from returning items that would break a cap.
3. One search, then fetch the top 20 (2 fetches). Each item is converted to PoB text and evaluated as a swap. For support plans the carry is evaluated too.
4. Keep the 3 best per slot by value per div, and the best overall per slot by U.
5. **Uniques:** each unique currently worn is also searched by name, sorted by price (better rolls are covered by the Rolls lever).
- **Defining uniques** (e.g. Doryani's Prototype, Nightfall) are never replaced by a rare unless the variant passes every hard rule and the carry's DPS doesn't drop.

### 4.4 Plan budget
- `planner_plans.budget_div` (nullable), set by the owner on the plan page.
- It filters the market sweep and the "Biggest upgrades" view. Empty = no filter.

### 4.5 Carry link (support plans)
- `planner_plans.carry_snapshot` (PoB XML via pobb.in or code, same import code and limits as the current build) and `carry_label`.
- Owner-only: "Link carry build", "Re-import carry", "Unlink".
- On link, the engine checks the carry: FullDPS > 0. If not, the error is "the carry build shows no damage in PoB; set its main skill / Full DPS list".
- Every support variant with buff-relevant changes is evaluated in two steps: `export_buffs(variant)`, then `evaluate(carry, imported_buffs)`. A variant that changes only defences (no buff stats changed) reuses the base carry DPS. That halves the evaluations.
- The panel header shows the base carry DPS with and without the support's buffs ("your buffs add +X% to the monk's damage").

### 4.6 Patch check
- For every option and every **plan step**, find the later plan steps that touch the same slot or the same jewel socket.
- If one exists, the option is **temporary**:
  - `net_cost = cost × (1 − RESALE)`, with `RESALE = 0.6` (assumed, labelled);
  - value per div is computed on net_cost;
  - the row says "temporary until step N (<title>, ≈ X div)".
- **Patch warning** when a temporary option's cost ≥ 25% of the replacing step's cost. The warning shows:
  - the cheapest non-temporary options that close the same gaps (from the same run);
  - "save instead: step N needs X div; you'd be Y div closer".
- **Step audit:** each plan step's own U, cost and value per div (from the existing step evaluation and its cost note). Steps worse than an available option for the same gap get "cheaper alternative found" with a link to that option.
- This is exactly the 18-div-jewel case: same socket as the Greater Aegis step, 18 ≥ 25% of ~58, and the Alpha's Howl roll (5c) closes the same cold gap.

### 4.7 Lifecycle and storage (migration 023)
- `planner_finder_runs` (id, plan_id, snapshot_id, carry_hash, trigger import|bought|carry|manual|cli, status queued|running|done|failed|interrupted, evals, searches, budget_note, error, timestamps, heartbeat_at). A partial unique index allows one active run per plan.
- `planner_suggestions` (id, run_id, plan_id, lever, slot, title, detail, variant_json, stats_json, delta_json {ehp, hit, dps, targets}, value_u, cost_div, net_cost_div, cost_note, temporary_step_id, patch_warning, gaps_json, trade_url).
- `trade_price_cache`. Plus the `planner_plans` columns `budget_div`, `carry_snapshot`, `carry_label`, `carry_imported_at`.
- `start_finder(conn, plan_id, trigger)`:
  - It runs in a daemon thread with its **own PobEngine instance**. Heartbeat every 10 s.
  - The startup sweep marks running → interrupted. A heartbeat older than 30 min → failed.
  - A new current snapshot or carry during a run → the results are marked stale; the panel shows only results that match the current snapshot and carry.
  - The finder never writes steps or candidates.
  - Error texts stored for users are fixed strings.

### 4.8 Triggers, CLI
- **Web:**
  - import, bought, candidate bought and carry link/re-import start a run after commit.
  - Owner button "Check again": at most 6 runs per plan per hour, limit key `plannerfind:<plan>`.
- **CLI:**
  - `planner import` now also runs `recalc_steps`.
  - `planner carry <id> --pobb URL|--code-file F`, `planner budget <id> <div|none>`.
  - `planner find <id> [--json]` runs synchronously.
  - `planner show` gets an advisor section (top 10 per view, patch warnings, gaps).

### 4.9 Web (`planner.html`, `section#advisor` between Candidates and Equipment)
- **Header:** "Upgrade advisor". Status line: running "checking 420/1500 · market 6/14 slots …" (htmx poll every 3 s); done "checked 3 min ago"; partial / failed / interrupted with a fixed text.
- **Carry line:** "Carry: Oil Barrage Monk · your buffs add +38% damage" or "Link your carry to score damage" (owner gets the link form).
- **Tabs:** "Best value" | "Biggest upgrades" | "Fix gaps". Fix gaps = per failing check, the options that close it, cheapest first.
- **Each row:**
  - a lever badge;
  - the title;
  - the breakdown chips (EHP %, weakest hit %, damage %, target progress);
  - cost (instant buyout / estimate / respec);
  - value per div;
  - a temporary/patch note;
  - a trade link.
- **Owner buttons:** "Show" (result card from stored data, no engine call), "Keep as candidate", "Add as step".
- **Step list:** the audit badge per step ("value 0.8/div · cheaper alternative found" / "patch: replaced by step 3").
- Phone: single column. State is never shown by colour alone.

## 5. Tasks
| ID | Task | Depends | Risk | Batch | Status |
|---|---|---|---|---|---|
| T1 | Engine: `item_texts`, `variants.py`, more stat keys, Lua `tree_info` + tree edits, `rune_catalog` | — | high | B1 | done, approved (acea07b) |
| T2 | Engine: Party ops (`export_buffs`, imported buffs), trade ops (`trade_weights`, `item_text_from_trade`) | T1 (same files) | high | B1 | done, approved (acea07b) |
| T3 | `trade_api.py` (limiter, search/fetch, cache), `trade_stats.py`, fixtures | — | med | B2 | done (Qwen B2, resume 5c9620d4-7d8a-46d7-8906-841c05d2c894; 25 tests) |
| T4 | `planner_value.py` (value scale), `planner_costs.py`, `planner_finder.py` (levers, market sweep, carry, patch check, step audit), migration 023, lifecycle | T1–T3 | high | B3 | done, in review (afbb236; 185 tests) |
| T5 | Web: advisor panel, tabs, carry link, budget, step audit badges; triggers | T4 | med | B4 | done (aac6b4e; 12 advisor route tests) — uses private planner helpers for no-engine Keep/Add → public helpers requested |
| T6 | CLI: `find`, `carry`, `budget`, import recalc, show; docs/build-planner.md | T4 | low | B5 | done (abc837a; 48 CLI tests, full suite 1787) |

### T1 — Engine basics
- T1.1 WHEN `item_texts` reads the fixture THE SYSTEM SHALL return every equipped slot and socketed jewel, with text identical to the `<Item>` body. Test `test_item_texts_fixture`.
- T1.2 WHEN `with_range(helmet, cold_line, 1)` is evaluated THE SYSTEM SHALL raise ColdResist from 54 to the top-roll value (real PoB). Test `test_top_roll_alpha_howl`.
- T1.3 WHEN Esh's Catalyst at 20% is put on both Ventor's Gambles THE SYSTEM SHALL lower LightningResist from −170 to −182. Test `test_esh_catalyst_rings`.
- T1.4 WHEN `tree_info` runs THE SYSTEM SHALL report the points used and the budget, and list The Flame Core with fire-res stats. Test `test_tree_info`.
- T1.5 WHEN `evaluate(tree={"dealloc":[flame_core]})` runs THE SYSTEM SHALL lower FireResistOverCap by 10 and keep FireResist at 75. A dealloc that would orphan other nodes SHALL raise EngineInputError. Test `test_tree_dealloc`.
- T1.6 WHEN `rune_catalog` runs for a socketed slot THE SYSTEM SHALL list the valid runes with levelReq. Test `test_rune_catalog`.
- T1.7 THE SYSTEM SHALL return FullDPS (or CombinedDPS) and CurseEffectMod when PoB outputs them. Test `test_damage_keys`.

### T2 — Party and trade ops
- T2.1 WHEN the support fixture's exported buffs are imported into the carry fixture THE SYSTEM SHALL raise the carry's FullDPS by > 5% compared with no import (real PoB). Test `test_party_buffs_raise_carry_dps`.
- T2.2 WHEN the support's LightningResist changes (Doryani setup) THE SYSTEM SHALL change the carry's damage accordingly. If PoB doesn't carry it over, the documented config shim SHALL. Test `test_doryani_enemy_res_reaches_carry`.
- T2.3 WHEN `trade_weights` runs for the helmet slot THE SYSTEM SHALL return a weighted stat group whose top weights include cold resistance (the build lacks cold res) with no HTTP call. Test `test_trade_weights_helmet`.
- T2.4 WHEN `item_text_from_trade` converts the fixture listing THE SYSTEM SHALL produce text that PoB parses to the same mods. Evaluating it as a swap SHALL work. Test `test_trade_item_roundtrip`.

### T3 — Trade client
- T3.1 WHEN the state header shows a rule one hit below its limit THE SYSTEM SHALL wait for the period first (fake clock). Test `test_limiter_waits`.
- T3.2 WHEN a 429 arrives with Retry-After THE SYSTEM SHALL wait that long and retry at most once. Test `test_429_retry_after`.
- T3.3 WHEN searching the fixture THE SYSTEM SHALL return the cheapest instant-buyout price in divines and cache it for 1 h. In-person listings SHALL never count. Test `test_search_cheapest_fixture`.
- T3.4 WHEN `stat_id_for("+75% to Cold Resistance")` is called THE SYSTEM SHALL return `explicit.stat_4220027924`. Test `test_stat_id_for`.

### T4 — Advisor domain
- T4.1 THE value scale SHALL order: 2× EHP > a res-cap fix worth +10% EHP; 3× carry DPS > +10% EHP; and a free option before a paid one with equal U. Test `test_value_orderings`.
- T4.2 WHEN the advisor runs on the user's old build THE SYSTEM SHALL list the Alpha's Howl top roll in the top 3 of "Best value" and in "Fix gaps → Cold". Real PoB. Test `test_finds_helmet_roll`.
- T4.3 WHEN a `LightningResist <= -200` target is set THE SYSTEM SHALL list Esh's Catalyst on the Ventor's Gambles. Test `test_finds_esh_catalyst`.
- T4.4 WHEN a plan has a step "Pale Sovereign 18 div" in jewel socket S and a later step "Greater Aegis 58 div" in S THE SYSTEM SHALL flag the first as a patch, and show the 5c helmet roll as a cheaper way to close the cold gap. Test `test_patch_warning_jewel_case`.
- T4.5 THE SYSTEM SHALL never store a variant that breaks a hard rule. Test `test_drops_breaking_variants`.
- T4.6 WHEN the market sweep runs on recorded trade fixtures THE SYSTEM SHALL evaluate each fetched item, keep the 3 best per slot by value per div, and respect the budget and the res-safety filter. Test `test_market_sweep_fixture` (no network).
- T4.7 WHEN a carry is linked THE SYSTEM SHALL score buff-changing variants by the carry's FullDPS, and defence-only variants SHALL reuse the base carry DPS. Test `test_carry_scoring`.
- T4.8 Lifecycle: one active run per plan; restart → interrupted; own engine (no EngineBusy for web evals); budget → partial. Tests `test_finder_lifecycle`, `test_finder_uses_own_engine`, `test_finder_budget`.

### T5 — Web
- T5.1 WHEN a member imports, marks Bought or links a carry THE SYSTEM SHALL start a run; the panel SHALL show progress, then the three tabs. Test `test_advisor_triggered`.
- T5.2 Keep / Add as step create the candidate/step without an engine call. Test `test_suggestion_actions_no_engine`.
- T5.3 Owner checks and CSRF on all POSTs (carry link, budget, check again, actions); viewers see no buttons. Test `test_advisor_authz`.
- T5.4 The step list shows audit badges, and the patch warning is visible on the step it concerns. Test `test_step_audit_badges`.

### T6 — CLI and docs
- T6.1 WHEN `planner import` runs THE SYSTEM SHALL recalculate the steps. Test `test_cli_import_recalcs`.
- T6.2 `planner find`, `planner carry`, `planner budget` work and `planner show --json` includes `advisor`. Tests `test_cli_find`, `test_cli_carry_budget`.
- T6.3 docs/build-planner.md explains the value scale, the patch check and the carry link.

## 6. Open questions / decisions
- R1 catalysts (poe2db.tw/us/Quality, /Catalysts): breach catalysts apply to rings/amulets (refined catalysts to jewels; some items say "Catalysts can be applied to this item"). Default max 20% (Breach Ring and some uniques higher). A different catalyst **replaces** the quality type. Per-use amount: **unconfirmed**, ask the user. Until confirmed, `CATALYST_USES_TO_MAX` is a config constant and the cost note says "assumed N uses".
- R2 quality currencies: Armourer's Scrap (armour), Whetstone (martial weapon), Etcher (wand/staff/sceptre); max 20%. Per-use by rarity and whether uniques/corrupted can take quality: **unconfirmed**, same treatment (`QUALITY_PER_USE` table constant, note "assumed"). Corrupted items are skipped for quality and catalysts.
- R3 Divine Orb (poe2db): "Randomises the numeric values of modifiers on an item". Fractured and corrupted behaviour unconfirmed. The finder labels the Divine route "estimate". It doesn't offer it for corrupted items, and treats fractured lines as unchangeable (conservative). There is no single-mod reroll omen; Omen of the Blessed = implicits only (not used).
- Decision: the finder reads only the current snapshot, never the goal. Goal-gap suggestions can come later.

- R4 Carry fixture: `tests/fixtures/pob/carry_build.xml` = DreMixOil (L89 Martial Artist, Oil Barrage main skill, CombinedDPS 374k, FullDPS list empty → use CombinedDPS fallback), read once from the poe.ninja page in a browser at the user's request 2026-12-22. No private names in the XML.
- R5 RESALE = 0.6 is an assumption (no market data for resale). Labelled "assumed" in the UI; a later round can measure it from listing history.
- R6 Value constants (§4.0) are fixed; the user asked that ranking not be a question. A change needs a spec update.
- R7 Forgemark / Fracturing / quality per-use facts: researched for part 2. Anything unconfirmed is labelled "unverified" on the site.

## 7. Review log
- B1 (engine) done 2026-12-22: 86 pob tests, full suite 1735 passed. Measured: carry CombinedDPS 374,069 → 870,674 with the support's buffs imported (2.3×); Doryani lightning res reaches the carry natively (no shim); one shim: +1 curse slot per imported curse (PoB otherwise picks curses by hash order, nondeterministic). Immediate review of the engine slice: R-E1 (Lua ops/process, ac56e20) CHANGES_REQUESTED (2 major: joint tree dealloc can orphan nodes; curse-slot shim overstates carry with spare own curses / name overlap / marks), R-E2 (variants/xmlswap, a4a48b8) CHANGES_REQUESTED (1 major: item_texts lists unallocated jewel sockets). Snapshot 2eda3ba2 before fix round 1 → sent to engine agent acea07b. Re-check 1: R-E2 APPROVE (open: with_rune `known` made mandatory, finder must pass it → domain agent); R-E1 3 items (failing test from the `known` change; unmanaged item-granted curses nondeterministic; main-skill gem disabled) → fix round 2 → R-E1 APPROVE. Engine slice approved, 98 pob tests.
- B3 (domain) done: 185 targeted tests. Measured on the old build (target lightning ≤ −200): Alpha's Howl roll rank 2 of Best value (0.25 div, cold gap 21 → 1); Esh's Catalyst in the lightning-target group; the 18-div step flagged "temporary until step 2" with a patch warning (31% of the 58-div step) and the 0.25-div rolls as alternatives; manual real-PoB run of runes+tree: 350 evals / 223 s (Idol of Ralakesh U 0.057, Perfect Glacial Rune in Doryani's 0.027, Insightfulness respec). Domain review: R1 (finder+planner.py, a70e836) CHANGES_REQUESTED (2 major: 0-DPS variants unpenalised; triggers absorbed by an active run → no run for the new snapshot); R2 (value/patch/costs, a84f4a4) CHANGES_REQUESTED (blocker: unique-roll price ignores the item's other lines — Ventor's +40 cold could be +40 lightning; majors: r=0 direction unpriced, unknown price ranked as 1 div, partial gap closers counted as alternatives); R-M (market+trade, a36546a) CHANGES_REQUESTED (majors: limiter race across threads → IP penalty risk; network/JSON errors kill the run; divine budget filter drops chaos/exalt listings; no method/fee check on listings). Snapshot 5ceb6637 → fix round 1: trade_api/trade_stats → Qwen B2 (resume); everything else → domain agent afbb236.
- Domain fix round 1 done (findings 1–17 + public no-engine helpers add_step(recalc=False), keep_candidate_from_stored): planner tests 36+23+34 pass. Re-measured: Alpha's Howl cold roll now #1 (U 0.0327, priced by a real PoB-checked listing, 5c); the Ventor's cold rolls are gone (no safe real copy); 18-div step still flagged as patch, Howl roll shown as "partly" closing the cold gap (21 → 1). Web/CLI follow-ups sent (public helpers, price unknown, new fields).
- Trade fix round (Qwen B2 resume; context 98%, compaction failed once → verified by hand: 17 trade tests, each fix present in code). Re-checks: R1 APPROVE (3 minors); R2 1 new major (rolls on the worn item counted as "fulfils step"); R-M 1 major (limiter still over-sends with server-known hits / queued waiters firing together). Snapshot e526b25b → domain fix round 2 (afbb236, now also owns trade_api/trade_stats).
- Gates on 52 files since ab597bf: all PASS. Final sliced review: R-routes CHANGES_REQUESTED (carry unlink bypasses run limit; no server-wide cap on active runs → PoB processes OOM risk), R-views APPROVE (5 minors: polling wipes forms, "Temporary: temporary", see-option anchor, trade_href, carry chip), R-CLI APPROVE (5 minors), plus R-M minor (429 penalty under lock) and own finding (partly marks not persisted). Snapshot c4069114 → final fix round: domain afbb236 (global cap 2, unlink bool, 429, partly ids), web aac6b4e, CLI abc837a.
- Re-checks: R-routes APPROVE (2 minors fixed by orchestrator: duplicate slot claim, thread.start leak, with tests), R-views APPROVE (minor: Show box gets `alternatives` but doesn't render them; the patch text already names them).

## 8. Outcome
- Delivered: headless-PoB levers (rolls, quality, catalysts, runes, tree), carry DPS via the Party tab with a curse shim, trade sweep via PoB's TradeQueryGenerator, live instant-buyout prices with a serialised rate limiter, one value scale (EHP 0.30 / weakest hit 0.20 / damage 0.50 / targets 0.05) with hard rules, Best value / Biggest upgrades / Fix gaps, patch check + step audit, background runs (max 2 server-wide, follow-ups, sweeps), web panel + CLI + docs.
- Measured on the user's old build: Alpha's Howl cold roll is #1 (real 5c listing, cold gap 21 → 1); the 18-div jewel step is flagged as a patch for the 58-div Greater Aegis step with the Howl roll as the cheaper (partly) fix. Carry: 374,069 → 870,674 DPS with the support's buffs.
- Gates: all PASS on 53 files since ab597bf; full suite 1863 passed.
- Review: engine 2 rounds, domain 3 rounds, trade 3 rounds, routes/views/CLI 1 round + re-check.
- Open / assumed: CATALYST_USES_TO_MAX, QUALITY_PER_USE and RESALE 0.6 are assumptions (labelled); step audit does not score the carry; Insulation's taken-as-cold can't be modelled in PoB; part 2 (craft planner rebuild) next.

## 9. Post-deploy fixes (2026-12-23)
- First live run on the preview: every slot search failed with HTTP 400 "Query is too complex …
  Logging in will increase this limit". Probing showed anonymous trade2 searches refuse ANY
  `weight` stat group (even one stat), while `count` groups work (tested up to 12 stats). The
  fixture tests never saw this. Fix: PoB's weights become a count group (at least 3 of the 8
  highest positive weights, lowered once to 2 when nothing matches), cheapest first; PoB still
  evaluates every fetched listing, so the ranking stays PoB's. Effect: biased toward cheap items
  with several useful stats; very expensive top items are found less often.
- A 400 now skips only that slot (`TradeQueryRejected`, note "partial: trade refused some
  searches") instead of ending the whole sweep; trade errors carry GGG's error message.
- Tree sweep: swaps (drop overcap node + add notable) are only offered when the notable needs
  exactly one point more than is unspent; before, every "Allocate X" was repeated as two swaps
  with the same value.
- Value per div shown with 3 significant digits (an 18-div step showed "0.00").
- Live re-run (run #3): 20 searches, real listings found (e.g. a 15-div helmet fixing the cold gap,
  +31% EHP; a 2-div helmet +27% weakest max hit).


- 2026-12-24 (user): worn uniques are worn for their effect. The sweep only compares them with copies of themselves; a smaller Presence radius or uncovered Spirit rejects any variant.
