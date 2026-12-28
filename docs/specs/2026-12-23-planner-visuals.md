# Spec: Planner visuals (item cards + tree view)

- **Status:** done (2026-12-23; not committed yet)
- **Created:** 2026-12-23 · **Owner:** user · **Orchestrator:** main session
- **Base commit:** 121c827 (+ quest-node fix, see §6)
- **Runs in parallel with:** 2026-12-23-craft-planner-rebuild.md (disjoint files)

## 1. Goal
User: "if the planner says something about the tree, show me the tree where to change it" and
"when i should change an item, show me the item visually, like an item looks like, currently
the whole site is just text on top of text".

The planner page shows gear as in-game-style item cards (icon, rarity colour, mods) and every
tree suggestion as a passive-tree view zoomed to the change, with added, removed and path nodes
highlighted.

## 2. Non-goals
- No site-wide redesign in this spec (other pages keep their look; the components are reusable).
- No tree editing on the site.
- No new item data source: icons come from the existing catalog (`gear_view.item_icon`);
  unknown icons fall back to a slot/class placeholder.

## 3. Context
- Item cards exist for build pages: `src/poe2gp/gear_view.py:108` `item_card(...)`,
  `templates/_item_card.html` (26 lines), icons via `item_icon` (:73).
- Tree viewer exists: `templates/_tree.html` macro `passive_tree(version, nodes, ascendancy,
  class_name, notables)`, client-side `static/tree.js` (595 lines), data
  `static/tree/0_4.json`, `0_5.json` made by `tree.convert_tree` (`tree.py:109`) from GGG's
  tree export. **No 1.0 data**: PoB's `.cache/pob/src/TreeData/1_0/tree.json` is the same
  format (GGG export) under PoB's licence (`static/tree/LICENSE-PathOfBuilding.txt` already
  shipped).
- Planner advisor: suggestions in `planner_suggestions` (migration 023) with `variant_json`
  (tree `{"alloc":[...],"dealloc":[...]}`, swaps with item text) — the PoB path nodes the
  engine adds (`EvalResult.info["tree_delta"]` = added/removed ids) are NOT stored yet.
- Show box `templates/_planner_suggestion_show.html` (55 lines), advisor list
  `_planner_advisor.html`, steps `_planner_step.html`, page `planner.html`, view code
  `web/planner_advisor_view.py`, styles `static/planner.css`.
- Quest-reward passives (Act 4 tattoos, The Flame Core, Clan Relics, Karui Lesson, Goddess of
  Justice) are free, unconnected nodes: `isFreeAllocate`/`isQuestReward` in tree.json.

## 4. Requirements (EARS)
- **V-1** WHEN the planner page shows a plan THE SYSTEM SHALL show the current build's gear as
  a character-sheet grid of item cards (icon, name in rarity colour, base, mods; hover/focus
  shows the full card) with the slots of the top suggestions marked.
  *Test:* route test: grid present with one card per equipped slot, rarity class set.
- **V-2** WHEN a suggestion replaces or changes an item (replace, rolls, quality, catalyst,
  runes) THE SYSTEM SHALL show "now" and "after" item cards side by side in its Show box, with
  changed lines highlighted (added / removed / changed value).
  *Test:* view test with a swap suggestion: two cards, diff classes on the changed lines.
- **V-3** WHEN a plan step or pasted candidate has item text THE SYSTEM SHALL render it as an
  item card instead of raw text (raw text stays available in a details/copy box).
- **V-4** WHEN a suggestion is a tree change THE SYSTEM SHALL show the passive tree of the
  current build zoomed to the change: nodes to allocate (incl. the path PoB takes) in green,
  nodes to remove in red, with a legend and the notable names/stats listed below (no-JS
  fallback).
  *Test:* view test: data attributes for added/removed/path ids; JS unit-free (manual check
  by screenshot in the review).
- **V-5** WHEN the finder scores a tree variant THE SYSTEM SHALL store PoB's actual
  added/removed node ids (tree_delta) with the suggestion.
  *Test:* finder test with the fake engine: stored variant_json has `tree_delta`.
- **V-6** THE SYSTEM SHALL ship 1.0 tree data (`static/tree/1_0.json`, converted from PoB's
  1_0 tree.json) and pick the tree version from the build's PoB `treeVersion`; 1.0 builds
  render with 1.0 data on build pages and the planner.
  *Test:* tree.py test converting the 1_0 file; a node known in 1.0 (e.g. Chillproof) present.
- **V-7** Quest-reward nodes are drawn as such (distinct style) and never offered as a removal.
  *Test:* covered by §6 tests (finder + engine).
- **V-8** Accessibility: cards and tree have text alternatives; colours are not the only
  signal (icons/labels "+", "−"); keyboard focus shows hover content.

- **V-9 Conditions** (user 2026-12-23: "research all the tags that exist so you dont recommend
  something that doesnt work, a companion is not the carry"; facts:
  docs/research-2026-12-23-tags-conditions.md) WHEN the advisor scores a variant whose new or
  changed lines carry a condition that PoB takes from a default-ON config option (list in the
  research doc, e.g. CompanionInPresence) or from any config-only condition THE SYSTEM SHALL
  also evaluate it with that condition off. The option's ranking value then uses the
  conservative result unless the plan owner confirmed the condition for this plan (plan
  setting, e.g. "I keep my Werewolf Pack summoned"). The suggestion shows "needs: <condition in
  plain words> (<source, e.g. Werewolf Pack from Alpha's Howl>)" and both values.
  WHEN a suggestion removes the item that grants the condition's source (e.g. replaces Alpha's
  Howl) THE SYSTEM SHALL say what is lost.
  *Test:* fake-engine finder test: a conditional variant is ranked by its condition-off value
  and carries `needs`; engine test: the shim lists the Idol of Ralakesh sceptre line with
  `CompanionInPresence`; evaluate with the config forced off drops the defence gain.
- **V-10 Base config** THE SYSTEM SHALL evaluate the base build with the same conservative
  config (default-ON condition options that the build's PoB export didn't set explicitly are
  forced off) and list which were forced, so the before/after numbers compare like with like.

## 5. Tasks / batches
| Batch | Tasks | Files | Worker |
|---|---|---|---|
| V-B1 | V-6 1.0 tree data + version pick; V-5 store tree_delta | tree.py, static/tree/1_0.json, build_view.py (version), planner_finder.py (store delta), tests | Qwen |
| V-B3 | V-9, V-10 conditions (after V-B1: same planner_finder.py) | pob_engine shim + engine/types, planner_finder.py, planner_value.py, migration for the plan setting, tests | Qwen (or Sonnet if it outgrows a slot) |
| V-B2 | V-1..V-4, V-7, V-8 UI (+ the V-9 "needs" badge) | planner_advisor_view.py, templates (planner*, _planner_*, _item_card, _tree), static tree.js/tree.css/planner.css, planner routes if needed, tests | Sonnet (multi-file UI) |

## 6. Done before this spec
- Quest-node fix (2026-12-23): the shim marks quest rewards `free`; the tree lever never drops
  them. Both "Swap … for Chillproof" suggestions were invalid (Fire Tattoo of Ngamahu and The
  Flame Core are quest rewards; removing them frees no point).

## 7. Review log
- V-B1 (Qwen, session 35cae7f4) done: static/tree/1_0.json (5009 nodes), quest `q` flag + options in compact data, version pick works without build_view change, Variant.tree_delta stored; 31 tree + 49 finder tests pass. Context 98% with a failed compaction, but finished.
- V-B3 (conditions) and V-B2 (UI) started on Sonnet in parallel (disjoint files; V-B2 renders V-B3's `needs`/`loses`/`confirmed_conditions`).

- Final review round 1 (snapshot 702ef99a): R7 tree APPROVE (minors: q flag also on 10 free ascendancy notables, quest hit radius, asc marks, legend), R8 planner UI APPROVE (minors: route pre-check vs setter limits, KeyError→404, dead 501 branch, range-line diff key, wording). Minors sent to the V-B2 implementer. R6 conditions review pending.

- Fix round 1 done (all findings fixed; full suite 2067 passed; gates green except the known seed size). Delta index .git/sdd/delta-1 vs snapshot 702ef99a; re-checks sent to all 8 reviewers.
- R7 re-check APPROVE (follow-up: legend quest entry keyed on version 1_0, pass a has-quest flag later). R6 re-check APPROVE. Decision recorded: a default-OFF option the user ticked in their own PoB export counts as their assumption (ranked by its on value, origin "pob", still listed in needs with both values, shown as 'set in your PoB' without a toggle).
- R8 re-check APPROVE; its one new minor (a PoB-set var already confirmed in the plan was not posted → cleared on save) fixed by the orchestrator with a hidden input; planner tests pass.
- All visuals slices APPROVE (R6 conditions after 1 fix round, R7 tree and R8 planner UI after a minors round). Gates green (2077 passed).

## 8. Outcome
- V-1..V-10 done: paper-doll gear grid of item cards; now/after cards with +/−/↑/↓ line diff; steps and candidates as cards with copy-able raw text; Show box for tree suggestions renders the build's 1.0 tree zoomed on the change (added/path green +, removed red −, quest nodes as hexagons, ascendancy marks, no-JS list); 1.0 tree data with quest/choice nodes (19 quest nodes; free ascendancy notables not flagged).
- Conditions: PoB's 14 default-ON options are forced off unless the plan owner confirms them; conditional item lines (e.g. Idol of Ralakesh "while your Companion is in your Presence", +16% EHP only with the default on) are ranked by their value without the condition and carry "needs: … (source)" with both values, "loses: …" when the source item is replaced; options ticked in the user's own PoB count as their assumption ("set in your PoB"). Owner-only toggle on the planner page + `poe2gp planner conditions` CLI.

## 9. Follow-ups
- Tree legend: show "Quest reward" from a has-quest-nodes flag, not the version string.
- Tree nodes have no keyboard focus (pre-existing; the text list covers it).

