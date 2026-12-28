# Spec: Advisor that tests combinations and works toward the goal build

- **Status:** done (2026-12-26; approved 2026-12-25)
- **Base commit:** 8cba4d5
- **Extends:** 2026-12-22-upgrade-advisor.md (value scale, hard rules, patch check stay as they are)
- **Plan confidence:** see section 8

## 1. Goal
The advisor tests one change at a time and ignores the plan's goal build. It must also
(a) take ideas from the goal build, (b) test combinations of two or three changes, so that a strong item
that breaks one requirement is offered together with its fix, and (c) show an ordered route from
the current build to the goal with cumulative cost and numbers.

## 2. Non-goals
Crafting costs; auto-buying; fetching characters from poe.ninja; judging slows, curses' utility or
Presence effects in numbers (they are named as losses, never scored); weapon-set-2 calculations.

## 3. Research (measured 2026-12-25 on plan 1: snapshot 4 = current, 5 = goal; PoB 0.28.0)
| Finding | Evidence | Conf. |
|---|---|---|
| Goal belt Mageblood alone: armour 7,942 -> 28,432, EHP 89,988 -> 213,560; rejected today: Int 137 of 157 | engine run | 97 |
| Setting 4 allocated attribute nodes from Str to Int makes Mageblood pass every hard rule, same EHP; 2 nodes are not enough. 37 Str / 2 Dex / 7 Int nodes allocated | engine run, `<AttributeOverride>` edit | 97 |
| Enfeeble in place of Temporal Chains (Blasphemy group): EHP +43.3%, carry damage 0.0%; in place of Elemental Weakness: carry -7.3%. The slow that is lost is not in any PoB number | engine run with the linked carry | 95 |
| Charm "For Utopia" shows +36.9% EHP, but its line only works "during effect" (used when Stunned); PoB counts charms as active. The finder skips charms (`_EQUIPMENT_SKIP`) | item text, engine run | 95 |
| Trees: 142 nodes shared, 2 only current, 5 only goal; applying the whole difference at once is refused ("removing node 61836 would also remove node 65243") | engine run | 95 |
| Singly, many goal items are worse on the current build (gloves, boots, amulet, Ring 2); the goal's Ring 1 is +3.5% EHP and brings fire res to 75 | engine run | 95 |
| Instant-buyout prices: Mageblood from 350 div (wrong legacies), Kalandra's Touch 51 div, For Utopia 10 chaos. poe.ninja price book holds no uniques | trade2, price_cache | 92 |
| `engine.evaluate` takes up to 8 swaps + tree edit + custom mods in one call; about 0.4 s, 0.8 s with the carry | types.py MAX_SWAPS, run timings | 92 |
| `planner_suggestions.lever` has a CHECK list: new levers need a table rebuild | migration 023 | 98 |
| `planner._recalc` applies only `item_text` and `custom_mods`; tree, gem and attribute steps have no numbers | planner.py `_recalc` | 95 |

| Goal rares map to trade stats once the rolled value is filled into the `(48-60)` ranges (`variants.rolled_lines` + `displayed_value`): gloves 7/7, boots 6/6, amulet 6/7; similar listings: 273, 2,835, 2. Mageblood with the goal's own legacies: 49 listings from 449 div | trade2 searches | 92 |
| Last three runs: 856-896 evaluations, 14 searches, 11-12 min each | planner_finder_runs | 97 |
| Uncut gem prices are not in the price book | price_cache | 92 |

## 4. Design
### 4.1 Build edits (`src/poe2gp/pob_engine/xmledit.py`, pure XML, no Lua)
`BuildEdits(gems: list[GemEdit], attributes: dict[int, "str"|"dex"|"int"])`, JSON round trip, and
`apply_edits(xml, edits) -> xml`:
- `GemEdit(group: int, anchor: str, replace: str | None, gem_xml: str)`: group = index of `<Skill>` in the
  active SkillSet, `anchor` = nameSpec of a gem that must be in it (else the first group holding the anchor, else
  `EngineInputError`); replaces the gem with that `nameSpec`, or appends when `replace` is None. `gem_xml` must
  parse to one `<Gem>` with known attributes only; anything else raises `EngineInputError`.
- attributes: moves an allocated attribute node between the lists of the active Spec's
  `<AttributeOverride>`; a node that is not allocated or not in a list raises `EngineInputError`.
- the rest of the document stays byte-identical.
`Variant.edits` (default None) is applied by one Runner helper, `variant_xml(variant)`, used
by `_evaluate`, `_dps` (carry buffs) and `attach_needs`; `as_json` stores it.

### 4.2 Lever "goal" (`src/poe2gp/planner_goal.py`)
Runs only with a goal snapshot. Order: attributes, gems, tree, charms, items.
- **Gems:** groups are matched by shared active gems. Each goal gem missing in the current
  group is tried in place of each current gem of the same kind (active / support) of that group; max 40.
  `loses` names the removed gem. Cost: unknown ("a level N gem; price not known"), never "free".
  Removing a curse, aura or other active gem has effects PoB does not score, so such an option is a
  **"You decide"** option (see Charms), not a ranked one.
- **Tree:** connected parts of goal-minus-current, within unspent points plus removable current-only
  nodes; a part PoB refuses is skipped.
- **Charms:** scored, marked `conditional` ("only while the charm is active"); a
  "You decide" option.
- **"You decide" options** (charms, removed active gems) are kept in `runner.decide`, a separate list that never enters
  `runner.options`, `select_options`, the patch check, combinations or the route. Stored with
  `variant.meta.decide = <reason>`; every ranked read model (`list_suggestions`, `gap_view`) leaves them out; the page shows
  them in their own block with the reason and both numbers (EHP, carry damage). At most 8.
- **Items:** the goal's exact text is measured first (no price). Kept if it helps or is a near miss.
  Then real listings: a unique is searched by name plus the goal's own explicit lines (e.g. its
  legacies); a rare by the goal's mods (count group, at least 60% of the mods at 70% of
  their value) plus the existing resistance filters. Only listings are offered as options; without
  one the item appears only in the route's "not reached" list as "no listing found", never as a candidate. Magic
  goal items are skipped (their base name is not a trade type). A worn unique is replaced only if the goal itself
  uses a different item there; the reason is shown.

### 4.3 Near misses and combinations (`src/poe2gp/planner_combos.py`)
- The Runner keeps variants dropped only for fixable reasons (attribute, resistance cap, Spirit, lost
  target) with stats and U. Presence loss and lost damage are never fixable.
- **Attribute fixer:** missing N points -> the fewest allocated nodes of an attribute with spare points
  (5 per node, 10 when PoB says so: measured, not assumed), keeping both requirements met.
- Pool: 8 best singles, 3 per open gap, 8 best near misses. Parts must differ in slot, share no tree
  node, fit the points, respect "Limited to" and MAX_SWAPS.
- Pairs are pre-ranked by the sum of their stat changes, the best 60 are measured; the best 12 pairs are
  extended to at most 60 triples. Always measured in PoB; the sum only orders.
- Kept when it passes every hard rule and (contains a near miss, or fully closes a gap no part
  closes, or U >= sum of parts + 0.01). At most 10. Cost = sum of parts, unknown if one is unknown.

### 4.4 Route
Greedy, max 8 steps / 80 evaluations: from the current build, measure the best candidates (singles,
combinations, goal items) on top of what is already in the route; take free ones first, then the best
value per div; candidates without a price are not steps and are listed under "not reached" as "price unknown"; never a step that breaks a hard rule or that a later step replaces in the same slot
(then the later item is the step). Stored as `route_json` on the run: per step parts, cost, cumulative
cost, EHP, armour, res, carry damage, and share of the goal's EHP / armour / Energy Shield. The route is one
cumulative variant built by `merge(a, b)` (planner_options.py): swaps by slot (later wins), custom mods appended, gem edits
in order, attributes by node (later wins), tree alloc/dealloc as sets where a later opposite edit cancels the earlier. `_recalc` uses the
same `merge`. The rest
of the way to the goal is listed as "not reached", with the reason.

### 4.5 Budgets
MAX_SECONDS 20 -> 30 min, of which 8 min are reserved for combinations and route; MAX_EVALS 1500 ->
1900; trade searches 20 -> 28. Mechanism: `Runner.reserve_s` / `reserve_evals` (480 s / 300) are subtracted from the limits in
`check_budget` and from the time left in `trade_client()`; the lever loop catches `BudgetReached` per run of the early levers,
notes it, sets both reserves to 0 and starts "combo". Searches: the goal lever may use 8 of the 28, so "rolls"
and "replace" keep the 20 they have today; "goal" runs before "replace". Without a goal and without an early
budget stop, the single options are the same as today (A10). `MAX_SWAPS` 8 -> 16, because a full route can touch every slot.

### 4.6 Storage, steps, web, CLI
Migration 025 (with the `-- poe2gp:rebuild-table` marker, so `db.migrate` turns foreign keys off and runs the key check; both
indexes recreated, all CHECKs and columns copied): rebuild `planner_suggestions` with levers + 'goal','combo' (data, FK and
index kept), `planner_finder_runs.route_json`, `planner_steps.edits_json` (gem, attribute and tree
edits). `select_options` reserves 10 of the 60
rows for combinations. `_recalc` applies them, so these steps get real numbers. "Add as step" on a combination adds one
step per part, in order, in one transaction. Page: tab "Route to goal" (first, when a goal exists) with
a progress line and numbered steps using the existing item cards and tree view; combinations show their
parts. CLI `planner show` prints the route.

## 5. Acceptance criteria
- **A1** WHEN a goal item breaks only an attribute requirement and spare attribute nodes exist, THE SYSTEM SHALL offer item + node switches as one combination. (real engine: planner_build.xml + Mageblood)
- **A2** WHEN a goal gem replaces a worn active gem, THE SYSTEM SHALL measure it with the carry and name the lost gem as not scored.
- **A3** WHEN a charm only works during its effect, THE SYSTEM SHALL store it only under "You decide" (checked in the database, not only on the page).
- **A4** WHEN a combination breaks a hard rule, THE SYSTEM SHALL not store it.
- **A5** WHEN a route is stored, every step's numbers SHALL equal one PoB evaluation of all steps so far.
- **A6** WHEN no goal is set, THE SYSTEM SHALL still offer combinations and show no route tab.
- **A7** WHEN earlier levers use up their time, THE SYSTEM SHALL still run combinations in the reserved time.
- **A8** Migration 025 SHALL keep every existing suggestion, patch link and step.
- **A9** WHEN a combination is added as steps, recalculated numbers SHALL match the combination's.
- **A10** WHEN a run has no goal and no budget stop, its single options and their ranking SHALL equal today's.
- **A11** WHEN 60 or more single options exist, THE SYSTEM SHALL still store the kept combinations.
- **A12** WHEN a change removes an active gem, THE SYSTEM SHALL list it only under "You decide".
- **A13** A route SHALL never contain two items for the same slot or a step without a price.

## 6. Tasks
Anchors are symbols, re-checked against the files right before each batch starts.
### B1 Build edits [92%] (4.1)
New `pob_engine/xmledit.py`: dataclasses `GemEdit`, `BuildEdits` (`as_json`, `from_json`, `__bool__`), `apply_edits(xml, edits) -> str`,
`attribute_nodes(xml) -> dict[int, str]` (allocated ones only), `skill_groups(xml) -> list[SkillGroup]` (index, enabled, gems with nameSpec, raw xml,
is_support = gemId contains "SupportGem"). Text splicing on the active SkillSet / Spec only. `types.MAX_SWAPS = 16`.
Tests `tests/test_pob_xmledit.py`: replace, append, anchor moved to another group, anchor missing, bad gem XML, attribute move, unallocated node, rest
byte-identical, no-op returns the same string. No engine needed. `tests/test_planner.py` `test_…` line with the literal
"(max 8)" uses MAX_SWAPS instead (packet fix found at the anchor check). XML comments in a build are refused by `apply_edits`.
### B2 Storage and steps [90%, risk high] (4.6, A8, A9)
Migration 025; `planner_options.merge`; `planner.Step.edits`, `_validate_step` / `_insert_step` / `_STEP_UPDATE_FIELDS` + `edits`; `_recalc` folds
open steps with `merge` and passes `tree=` and the edited XML. A step without edits gives the numbers it gives today. Tests: migration keeps
rows, links, indexes and CHECKs; steps with gem / attribute / tree edits; merge rules; the existing MAX_SWAPS tests still pass.
Decided at the anchor check: `merge` works on a small `Change` (swaps, mods, edits, tree) that steps and variants both turn into;
`update_step` keeps stored edits; an edit that no longer applies makes its step and the later ones stale (not the earlier ones);
`tree=` is passed only when there is a tree edit; `_fingerprint` includes the edits.
### B3 Runner and goal lever [88%, risk high; doubt: PoB refusing some gem or tree parts] (4.2, 4.5, A2, A3, A7, A10, A12)
`Variant.edits`; `Runner.variant_xml`, `.near`, `.decide`, `.reserve_s`, `.reserve_evals`; `Context.goal_xml`, `.goal_items`; `LEVERS` + "goal" before
"replace", "combo" last; `planner_goal.py` with `lever_goal(runner)` and `similar_query(item, stat_id)`; `planner_market.evaluate_listings` reused as is.
Tests with FakeEngine and the existing trade fake; one real-engine test for a gem edit with the carry fixture.
Decided at the anchor check, B3 is split into **B3a** (planner_value.fixable, Near, Runner, storage and read models of "You decide") and **B3b** (planner_goal.py):
- every change that REMOVES a gem (support gems too: their utility is not scored either) is a "You decide" option; only an added gem is ranked (extends A12);
- the goal's exact item is a probe: never stored, never a near miss; only listings are; `evaluate_listings` gets a `lever` parameter;
- goal skills without a matching group, magic items, items without a listing go to `runner.goal_missing` [{kind, title, reason}] for "not reached";
- tree parts: goal-only nodes singly and together, with none / all / one of the current-only nodes removed (max 30 evaluations); kept only when
  added - removed <= the really unspent points (checked on PoB's `tree_delta`);
- near misses carry U with the carry's damage assumed unchanged (no extra evaluation); at most 5 per slot;
- trade budget grows by 8 searches / 16 fetches only when a goal is set.
### B4 Combinations and route [85%, risk high; doubt: useful pairs outside the best 60] (4.3, 4.4, A1, A4, A5, A6, A11, A13)
`planner_combos.py`: `attribute_fix(ctx, stats)`, `pool(runner)`, `compatible(a, b)`, `lever_combo(runner)`, `build_route(runner) -> dict`; `_store` writes
`route_json` and the reserved rows. Real-engine test A1: planner_build.xml + Mageblood text -> one combination of belt + attribute switches; the
step count is asserted against a fresh evaluation, not a constant.
### B5 Web and CLI [90%] (4.6)
Tab "Route to goal", "You decide" block, combination parts, step adding in one transaction, `planner show`. Same escaping, CSRF and owner checks as
the existing suggestion routes. Screenshots at 390 px and 1280 px.
Order: B1 -> B2 -> B3 -> B4 -> B5 (shared files). High-risk batches are reviewed right away, everything once more at the end.

## 7. Challenge log
**Qwen (C1, 2026-12-25): NEEDS CHANGES, 10 objections.** Accepted: 1 time reservation had no mechanism; 2 the 8-swap limit; 3 charms would have been
ranked by the storage path; 4 combinations could be crowded out; 6 A10 wording; 7 migration mechanics; 8 steps with unknown price; 9 tree
merge rules; 10 search split. Partly: 5 (appending a gem does not move group indexes, but groups are now anchored by gem name anyway).
**Self-challenge:** (a) "Enfeeble for Temporal Chains" would have topped the list as a free +43% although the lost slow is not scored: now a "You decide"
option. (b) Copying the goal is wrong item by item (gloves, boots, amulet, Ring 2 are worse on the current build): every goal idea is measured on the current build.
(c) A simpler alternative, only listing the differences to the goal, exists already (`slot_diff`) and could not find the Mageblood + nodes case.
(d) Runs get longer, up to 30 min instead of about 12.

## 8. Confidence
Plan: **85%**. Weakest load-bearing point: whether ranking pairs by summed stat changes puts the good ones into the 60 that are measured. The main case
(strong item + its fix) does not depend on it.

## 9. Review log
- Baseline at 8cba4d5: hygiene, syntax, format, lint and tests pass; no typecheck configured.
- B1 done [95%] (Qwen 5249b457-ac3d-4275-9c13-96dfc67a419c, 65% of budget). Orchestrator fixes: attribute lists with nested `<other>` entries, linear indent lookup. Checked in
  real PoB on snapshot 4: 4 nodes Str -> Int = Str 217 -> 197, Int 159 -> 179.
- B2 built (Qwen a7d0cb38-223e-4134-93c7-2edfe54717dc, budget overrun). Found by the orchestrator and fixed with tests: `merge` put a node in both alloc and dealloc when it was
  removed and then taken again; a non-fitting edit marked the whole plan stale instead of its step and the later ones. Migration 025 applied to a copy of the preview database:
  all 17 suggestions, 3 runs, 6 steps, 5 snapshots identical, foreign keys and integrity ok. Full suite (109 files) green.
- Review 1 of B1+B2 (two Opus reviewers): CHANGES_REQUESTED. Accepted: gem group lookup quadratic (60k groups about 270 s, now 1.0 s); edits could land outside the places PoB
  reads (now one expat pass, elements found by their place in the tree); a bought gem step was applied a second time after a re-import (an edit already present is now a no-op);
  active set / enabled / removed groups read like PoB; duplicate attribute node entries; limits checked on input; edit-only steps counted in the recalculation budget. Fixed by
  the orchestrator, 12 new tests. Full suite: 2195 tests pass.
- Notes for B4 from the review: fold combination parts onto the route one at a time in step order (never merge a combination first); attribute edits only touch nodes that are
  allocated in the snapshot, not ones a tree edit of the same route adds.
- Re-check 1: plan steps and migration APPROVE [85%]; XML editing CHANGES_REQUESTED, 5 findings, all fixed with tests: odd digit keys crashed `from_json`; a gem already present now
  gets the level/quality the edit names (identical = no-op); a replace never creates a second copy; a replaced anchor is found by the new gem; negative group numbers.
  Full suite: 2204 tests pass. B3a starts while the reviewer re-checks this delta (disjoint files).
- Follow-ups for the final review: bought dealloc of a node an earlier open step allocates; a comment without assertion in `test_invalid_edits_valueerror`.
- Re-check 2: one finding, fixed with tests: re-applying a gem dropped its PoB settings (stages, minion, stat sets); now only the attributes the edit names change. New helper
  `portable_gem_xml` for gems copied from the goal build. This last delta is covered by the final review.
- B3a code built (Qwen 613086be-6f31-4f86-ac7e-b3ca9198ed7d; ran out of context before writing tests, a fresh run B3at writes them). Orchestrator fixes: near misses recognise a
  lost target on any stat; any engine error on the goal build leaves the goal unset instead of ending the run; duplicate EARLY_LEVERS removed.
- B3a tests written by Qwen (240a84db-e9bc-42e7-92b2-39b1b4523e2a; items 9-10 missing, now job G0). Full suite: 2218 tests pass. Fixed by the orchestrator: a "You decide" option
  without a reason used up one of the MAX_DECIDE places although it is not stored.
- B3b produced nothing twice (8000-token reply limit). Split into G1 gems + attributes, G2 tree, G3 query helpers, G4 items, G5 charms, run one after another; the chain stops when a
  job writes nothing or its tests fail.
- G0 done (Qwen e5fa9218-2187-4697-9a99-a64f319edf35): goal context and trade budget tests, no bugs found. G1 wrote nothing: about 55k characters of thinking filled its context
  (MAX_THINKING_TOKENS did not hold). Third empty run, so B3b as a whole goes to a Sonnet implementer (fallback rule), usage 5h 0 %, 7d 4 %.
- B3b built by the Sonnet implementer (39 tests). Orchestrator fixes with tests: the "your goal build does not use X" note was wrong when the goal wears the unique in another slot;
  a goal item for a slot that is empty on the current build is now reported instead of skipped silently. Full suite before these two: 2262 tests pass.
- Real-engine check on a copy of plan 1 (no trade): 72 evaluations, 55 s. Mageblood and Blight Nails miss only the Intelligence requirement (candidates for the attribute fixer);
  boots, Kalandra's Touch and the jewel are worse on the current build; amulet breaks Intelligence, Presence and cold cap. "You decide": Enfeeble for Temporal Chains (EHP 89,988 ->
  128,980), Enfeeble for Elemental Weakness, charm For Utopia (123,247). Copying all 12 attribute nodes breaks Dexterity (near miss).
- Gates after B3: hygiene, syntax, format, lint, tests pass (no typecheck configured). Review of B3a and B3b started (two Opus reviewers).
- B4 packet written (.git/sdd/qwen/B4.packet.md), goes to Sonnet (many interacting rules; Qwen came back empty three times on B3b). Added to the design of 4.4: a route step must also
  hold against the previous step (a cap won by step 2 may not be lost in step 4); a better item for a slot removes the earlier step of that slot; the finished route is measured
  again step by step. The attribute fixer runs on every good near miss first and does not depend on the pair ranking.
- Review of B3a (Opus a19053093750d626f): CHANGES_REQUESTED [80%], no blocker. Accepted and fixed: "You decide" variants could become near misses and so reach combinations; near misses
  now carry `loses`/`cond_vars` and own damage; damage targets are not fixable; one trade wait at most 20 min (below the stale limit); decide order; docs numbers; two weak tests.
  Not changed: searches the goal lever leaves over may be used by "replace" (only with a goal; 4.5 reads "at least 20", harmless).
- **Must be in B5** (same review): `_step_values` passes neither `edits` nor `tree`, so "Add as step" on a goal gem, attribute or tree row would save a step without effect (A9); `tree_view`
  and `slot=None` only look at lever "tree"; keep / step routes must refuse or deliberately handle "You decide" rows.
- Review of B3b (Opus a378add6dd12574a5): CHANGES_REQUESTED [85%]. Accepted (fix round 1, Sonnet aa14289e244f255db): bare-base fallback search for rares; gem / charm / over-budget tree
  near misses; probe pushed out of a full slot; search link on foreign near misses; missing level filter; untrue reasons; trade kept going after a stop; duplicate gem tries;
  "disabled" told as "not in your build"; socket need not shown.
  Rejected: "each support gem only once per character" (removed in 0.3.0, official notes: "You can use as many copies as you like"; both real builds repeat supports, one 5 times).
  From the same notes: the same SKILL gem may not be socketed twice, so that check is added. Rejected: negative values as a match (the build wants negative lightning resistance).
  4.2 order is attributes, gems, tree, items, charms: items get the searches first.
- Fix round 1 of B3b done (11 points, each test fails without its fix). Full suite: 2277 tests pass; the real-build run gives the same result as before (72 evaluations, 54 s).
  Re-check of both slices running. Limit kept: an attribute node only the goal has is allocated with PoB's default attribute; the option says "attribute not chosen yet".
- B4 started (Sonnet, fresh agent). The patch check has to look at every slot of a combination, so planner_patch.py joins the batch.
- Re-check of B3a: APPROVE [85%]. Open and minor, to fix after B4 (same file): a near miss that also loses the build's own damage (no carry linked) must be skipped with
  `pv.damage_lost`; check whether targets can be set on other damage stats than DamageDPS and exclude them in `fixable`.
- Re-check of B3b: APPROVE [85%]. Two minor points fixed with tests: a tree part over the unspent points could push a real near miss (e.g. the attribute nodes) out of its slot before it was
  removed; the link of a search with a level cap now opens that search itself (trade_api.py). A target can be set on any stat, so `fixable` now excludes all five damage stats.
- B4 built (Sonnet ad3246bbc0598ce17, 56 tests). Real build: Mageblood + 4 nodes Str -> Int = EHP 213,560 (from 89,988), Str 197/147, Dex 54/51, Int 157/157. Found by the orchestrator before the review: fixes are computed on the base build and overlap on the route (gloves drop out); a round ends the route when its best five fail; failed candidates are not explained; three near-identical Mageblood combinations. Batch B4b (.git/sdd/qwen/B4b.packet.md), fresh Sonnet agent.
- B4b done (Sonnet a14ee5aaabac6d336, 19 more tests). Real build: route = Mageblood + 4 nodes (EHP 213,560), then Blight Nails + 6 other nodes (EHP 220,520; Str 167/147, Dex 55/51,
  Int 160/157); made-up prices of 1 div. Orchestrator: `Runner.last_result` replaces a method swap at run time. Full suite 2364 pass. Review of B4 started (two Opus reviewers).
- B5 split: B5a (steps, routes, view models, CLI) and B5b (templates, CSS, screenshots). Packet check found an existing gap: market options move the worn runes to the new item (keep_runes), steps drop the flag, so recalculated numbers differ (A9) -> column in migration 025 (not deployed yet).
- Review of B4 (two Opus reviewers): CHANGES_REQUESTED [82% / 88%]. Accepted, fix round 1 (.git/sdd/qwen/B4-fix1.md): value per div ignored when choosing a step; stale numbers after refit + budget stop (A5);
  combination not recognised as fulfilling its plan step; contradictory "not reached" entries; pointless item + foreign switches; fixer gives up on the wrong donor / at 10 points per node; price ignored among
  identical items; sick engine never ends the run; mixed prices labelled "trade"; same unique twice always refused. Rejected: dropping the simpler combination next to a clearly better one.
- B5a done (Sonnet a4df1a235dbec82e1, [85%], all six sections; three route defaults in planner_routes.py changed by the orchestrator so the route tab opens first). B5b packet written.
- Fix round 1 of B4 done (Sonnet a14ee5aaabac6d336, [87%]): R1-R10, C1-C4, C6-C10, a test per point; real build unchanged (route: Mageblood + 4 nodes, Blight Nails + 6 nodes, 42 evaluations, 28.7 s).
  Orchestrator: full suite 2441 of 2442 pass (the one failure is a test of the unfinished B5b); R3 tests proven against the old planner_patch.py. Re-check by the same two reviewers started.
- Re-check of B4: APPROVE from both reviewers (route [85%], combinations [88%]). Three leftovers fixed by the orchestrator, each with a test: goal parts are hidden only by their own item, not by the slot;
  the "not reached" limit counts items, not listings; an unrelated item no longer rides along with a repaired one. Full-chain test for A5 (budget ends at every possible evaluation of the re-measure); fails without the R2 fix.
- B5b done (Sonnet aa0dd0cdb9667edbd, [85%]); pictures at 390 and 1280 px checked by the orchestrator. Seen on the picture, not in any test: route step 2 (gloves) took fire resistance from 68 to 57 % for 3 % EHP;
  `breaks` only protects caps that are met, and the user wants every resistance capped in the finished build. Orchestrator: the route compares `_worth` = U + 0.05 per 10 points closer to / further from every open
  gap (resistance, attribute, Spirit); stored U and all other tabs unchanged (A10). Real build: route = Mageblood + 4 nodes; gloves listed with the reason. 4 tests.
- Gates after B5 + route gaps: all passed (2449 tests). Final review started: three Opus reviewers (storage + calculations, page logic + access, templates + tree).
- Final review, storage + calculations (Opus a392c5f88aeaa6b8a): CHANGES_REQUESTED [80%]. Fixed by the orchestrator with tests (each fails without its fix): bought step that drops a node an earlier open step takes,
  and the reverse (`_step_change` gets the steps so far); another slot resets `keep_runes`; a gap whose value is missing counts as unchanged; the path test now tests paths. Open: `_same_step` and `keep_runes` (web batch).
  A9 wording: the numbers of added steps are cumulative, so they equal the combination's only when no other open step comes before. Rollback note: an app before 025 would show "You decide" rows as ranked.
- Final review, templates + tree (Opus a53a7c6b5f14c2884): CHANGES_REQUESTED [85%]: "Hide" dead in "You decide"; panel falls back to "Best value" after the first check; step count in the button; headings; repeated lines.
- Final review, page logic + access (Opus af7568d060bfc0f1f): APPROVE [82%], minor points. All accepted points of the two web reviews are in .git/sdd/qwen/B5-fix1.md (F1-F12); not done: caching of current_run.
- B5 fix round 1 (F1-F12) done by the page agent, clicked through in Firefox. Orchestrator afterwards: an option that widens a gap that is already open says so ("Fire resistance: 18% under its cap instead of 7%")
  in every list, "You decide" and the details; phone table no longer splits words. Gates before that: all PASS, 2467 tests. Re-check on `.git/sdd/delta-final1/*.delta`.
- Final review, round 2 and 3 (deltas): all three reviewers APPROVE [85/82/85%]. Fixed on the way: missing route steps each go to their own place (`add_steps(before=[...])`, `route_places`),
  renaming a step in the form keeps `keep_runes`. Left as is: `route_places` validates the whole chain, so a route of more than 30 plan steps would be refused (a route has at most 8 steps).
- Closing gates on the final state: all PASS (no typecheck in the project), 2482 tests collected and run.

## Outcome
- Built as specified: goal ideas, combinations, "Route to goal", "You decide", `keep_runes`, migration 025. Not committed, not deployed at the time of writing.
- Real build (copy, made-up listings, trade off): route = Mageblood + 4 nodes Strength -> Intelligence, EHP 89,988 -> 213,560, all requirements met.
- Changed after seeing the pages: the route counts a step that widens an open resistance gap against it, and every option says when it does.
- Not proven yet: a run with live trade prices (run time up to 30 minutes, whether listings like the goal's ring exist). Pairs outside the 60 most promising are not tested.
