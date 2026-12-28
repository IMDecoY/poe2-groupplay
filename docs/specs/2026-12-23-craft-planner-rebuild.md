# Spec: Craft planner rebuild (part 2 of the upgrade advisor)

- **Status:** done (2026-12-23; not committed yet)
- **Created:** 2026-12-23 · **Owner:** user · **Orchestrator:** main session
- **Base commit:** 121c827
- **Runs in parallel with:** 2026-12-23-planner-visuals.md (disjoint files)
- **Facts:** docs/research-2026-12-22-crafting-1.0.md + §3 below

## 1. Goal
User (2026-12-22): "The crafting part of the site also doesnt include the new crafting methode
of the league, what about deterministic crafting for fracturing. even the most basic omens you
got wrong at first, rn i cant really put my trust in that part of the side because me a
beginner has to correct the basics of the basics."

The craft planner must be trustworthy:
- every rule it applies comes from the game's own text, or is labelled;
- several methods per target are compared by simulated cost on live prices, including the
  1.0 league mechanics (Forgemark, Fracturing) and buying the finished item;
- it says plainly what it can't know.

## 2. Non-goals
- No exact odds. GGG ships no mod weights in PoE2's game data: RePoE `mods.json` has only 0/1
  `spawn_weights` (18,293 entries, all 0 or 1) and poe2db shows weight 1 for every mod
  (checked 2026-12-23). Odds are estimates under a stated assumption (§4 K-3).
- No automatic buying. No quality-per-use costs: unverified in 1.0, so not modelled; shown as
  "unknown".
- No crafting of uniques or corruption outcomes (Vaal) beyond what exists today.

## 3. Context
**Code today** (research 2026-12-23):
- Data: `seed/craft_data.json`, version 1.0.0.2.8 (pre-1.0.0c names). Built by
  `craft_data.py` from RePoE mods/base_items plus poe2db essence/alloy pages; refreshed with
  `poe2gp craft-data refresh` (`cli.py:198,471-506`).
  - Keys: classes, bases (1764), mods (1568), essences (82), alloys (13), currencies (164,
    name → description, including 45 omens).
- Planner: `craft_plan.py`, 1657 lines.
  - Action kinds: start, essence, exalt, regal, augment, desecrate, annul, chaos, whittle,
    divine, route_*.
  - Omens are hard-coded (`_SIDE_OMEN` :45, `_omen_name` :668).
  - Basis label `_BASIS_UNV` :52.
- Estimate: `craft_estimate.py`. p = good tiers / available tiers (equal weight per tier);
  desecration counts 3 options; tries = ceil(1/p); cost = tries × price.
- Item paste: `craft_item.py` (advanced text with tiers). Log: `crafts.py`, migrations
  014/017/018.
- Suggestions from builds: `craft_suggest.py`.
- Web: `web/craft_routes.py`, 13 routes; templates craft_list/new/detail plus partials.
- Tests: 153 in 9 files.
- Prices: `prices.py`, poe.ninja exchange types.
  - Currency (alch, exalted, chaos, perfect-exalted, fracturing-orb ~2.6 div, scrap, etcher,
    whetstone)
  - Essences (82)
  - Ritual = omens (36, e.g. omen-of-light ~12 div, abyssal-echoes ~2 div)
  - Abyss = bones (15)
  - Forgemark materials are not on poe.ninja: price unknown, the gold cost is shown.

**Game data (GAME = base_items description text, RePoE 1.0.0.5.3):**
- **Currency:**
  - Chaos: "Removes a random modifier and augments a Rare item with a new random modifier".
  - Annulment: removes a random modifier. Exalted: adds one. Alchemy: Normal/Magic → Rare
    with 4 mods. Transmutation and Augmentation as named.
- **Essences:**
  - Lesser, normal and Greater: Magic → Rare plus a guaranteed mod.
  - Perfect: removes a random mod and adds a guaranteed one.
  - Corrupted essences (Hysteria, Delirium, Horror, Insanity, Abyss, Breach): same, and
    Breach adds a Fractured Crafted mod.
  - Per-class outcomes come from poe2db (LIKELY).
- **Desecration:**
  - Bones: Jawbone = weapon/quiver, Rib = armour, Collarbone = jewellery, Cranium = jewel.
  - Gnawed caps item level at 64; Ancient sets min mod level 40 (LIKELY, poe2db).
  - Desecrated pools by spawn tag: ulaman_mod 97, amanamu_mod 80, kurgal_mod 76,
    breach_desecration 36 (470 desecrated mods).
  - Reveal choice count: UNVERIFIED; the code assumes 3.
- **Omens (GAME text, 46):**
  - Whittling; Sinistral/Dextral Erasure, Alchemy, Coronation, Exaltation, Annulment,
    Crystallisation, Necromancy.
  - Greater Exaltation (two mods), Greater Annulment (two mods), Homogenising
    Exaltation/Coronation, Catalysing Exaltation.
  - Abyssal Echoes; Light; Sovereign/Liege/Blackblooded (guaranteed Ulaman/Amanamu/Kurgal mod
    on weapon/jewellery desecration); Putrefaction; the Blessed; Sanctification.
  - Recombination has no text (excluded).
- **Fracturing Orb (GAME):** fractures a random mod on a rare with ≥ 4 fracturable mods
  (CONFIRMED by the 1.0 notes mirror). Desecrated mods can't be fractured.
- **Forgemark:** see the research doc. GAME: "in place of a modifier of your choice". The
  result is a new random fractured mod: CONFIRMED. Same side, and Greater 35+ / Perfect 50+:
  LIKELY. Item-level cap 64: CONFLICT. Upgrading Forgemark: LIKELY.

## 4. Requirements (EARS)
- **K-1 Data** WHEN the craft data is refreshed THE SYSTEM SHALL load 1.0.0.5.3 (or newer)
  RePoE data incl. desecrated mod pools (by spawn tag) and every currency/omen/essence/bone/
  Forgemark description, and show the data version on every craft page.
  *Test:* refresh from fixture files → version, desecrated pools, omen texts present.
- **K-2 Rules registry** THE SYSTEM SHALL model every crafting action from a rules table:
  name → effect kind + parameters + label (GAME / CONFIRMED / LIKELY / UNVERIFIED / CONFLICT) +
  source + the game text it was derived from.
  - WHEN the game text in the data differs from the text a rule was written for, THE SYSTEM
    SHALL mark the rule "game text changed, unverified" instead of silently applying it.
  - Items whose text the planner doesn't model are listed as "not modelled".
  *Test:* every crafting omen/currency in the bundled data maps to a rule or the "not
  modelled" list; changing a description in a fixture flips the rule to unverified; the
  hard-coded omen table in craft_plan.py is gone (grep test).
- **K-3 Simulator** THE SYSTEM SHALL estimate per-step success probability and expected
  attempts by exact enumeration or Monte Carlo over the item's mod pool. It honours:
  - item level, mod groups/families, prefix/suffix caps;
  - fractured and desecrated locks, min mod level of Greater/Perfect currencies;
  - omen side/count rules, essence guaranteed mods, desecration options (count from the rule).
  The weight assumption is "every eligible tier equally likely". It is stated on the page,
  and the simulator takes a weights function so real weights can be plugged in later.
  *Test:* closed-form cases (e.g. 1 target of n eligible → p = k/n), side omens halve the
  pool, group exclusion, Greater Exalt min level, Monte Carlo within tolerance of exact.
- **K-4 Methods** WHEN the user plans a target (base, ilvl, wanted mods with min tier) THE
  SYSTEM SHALL compare candidate methods. Each shows success chance per step, expected total
  cost (mean and p90) at live prices, currencies used, and the labels of every rule involved.
  Methods:
  - essence start + exalt with side omens;
  - alchemy/chaos with Erasure/Whittling;
  - desecration with bone and Necromancy/Echoes omens;
  - Perfect essence;
  - Forgemark reforge to a fractured mod;
  - Fracturing Orb lock (1/n);
  - buy-finished (K-5).
  The cheapest method is recommended. Any method using an UNVERIFIED/CONFLICT rule carries
  the badge and is never recommended over a GAME/CONFIRMED-only method within 25% of its cost.
  *Test:* method ranking on fixture prices; badge rule; Forgemark shown as fractured result.
- **K-5 Buy-finished baseline** THE SYSTEM SHALL search trade (instant buyout only;
  count/and stat filters, no weighted groups) for the finished target and for "2 of 3 mods"
  bases. It shows the cheapest real listings as methods with their prices.
  *Test:* recorded trade fixture → method rows with real prices; status securable in every
  query.
- **K-6 Next step for a pasted item** WHEN an item is pasted THE SYSTEM SHALL use the same
  rules and simulator to rank the next actions (existing craft_plan route logic rewired, not
  duplicated).
  *Test:* existing craft_plan tests keep passing or are updated with reasons; pasted sceptre
  fixture from 2026-12-12 gets a next step whose omen rule text matches the game text.
- **K-7 UI** Craft detail shows a method comparison table:
  - columns: method, chance, expected cost, p90, labels;
  - the chosen method's steps with currency icons, per-step odds and the rule text on hover;
  - an "assumptions" box: equal tier weights, unknown quality per use, Forgemark material
    prices unknown.
  Item previews use the shared item card (from the planner-visuals spec) when available.
  *Test:* page tests for the table, badges and assumptions box.
- **K-8 Advisor link** WHEN the upgrade advisor finds a Replace option for a rare item THE
  SYSTEM MAY show "craft it for ≈ X" if a method for the item's key mods costs less than the
  listing (last batch, after K-1…K-7).

## 4.1 Shared contract (K-B1 rules ↔ K-B2 simulator)
`craft_rules.py` exposes `Rule` (frozen dataclass): `name`, `kind`, `params: Mapping`,
`label` (GAME|CONFIRMED|LIKELY|UNVERIFIED|CONFLICT), `source`, `game_text` (the description
the rule was written for), `applies_to` (rarity / item classes). Omens are rules with
`modifies` = the currency rule name they change; `combine(currency_rule, *omen_rules) -> Rule`
returns the effective rule.

Effect kinds and params (the simulator implements exactly these):
- `upgrade` {from: normal|magic, to: magic|rare, add: int, side: prefix|suffix|None,
  max_side: bool (Sinistral/Dextral Alchemy), min_level: int}
- `add` {count: 1|2, side, min_level, homogenise: bool (same type as an existing mod),
  catalyst_bias: bool}
- `remove` {count: 1|2, side, only_desecrated: bool, lowest_level: bool}
- `remove_add` {remove_side, add_side, min_level, lowest_level: bool} (Chaos, Erasure,
  Whittling)
- `essence` {mode: upgrade|remove_add, remove_side, guaranteed: per-item-class mod text}
- `desecrate` {options: int, side, pool_tags: [..], max_ilvl: int|None, min_level,
  guaranteed_pool: tag|None, reroll_options: int (Abyssal Echoes)} → adds an unrevealed mod;
  reveal picks the best of `options` (simulator: success if any option hits a target)
- `fracture` {min_mods: 4, exclude_desecrated: true} → one random eligible mod becomes
  fractured
- `reforge` {tier_min_level: 0|35|50, same_side: true} → each marked mod becomes a new
  random fractured mod of the same side
- `upgrade_tier` {max_ilvl: 35} (Upgrading Forgemark)
- `reroll_values` {implicits_only: bool} (Divine, the Blessed)
- `not_modelled` {}

Weights: the simulator takes `weight(mod_option, item) -> float`; default
`equal_tier_weight` returns 1.0 for every eligible tier.

## 5. Batches
| Batch | Tasks | Files | Worker |
|---|---|---|---|
| K-B1 | K-1 data refresh, K-2 rules registry | craft_data.py, new craft_rules.py, seed/craft_data.json, cli (refresh), tests | Qwen |
| K-B2 | K-3 simulator | new craft_sim.py, tests | Qwen |
| K-B3 | K-4 methods + K-6 rewire | new craft_methods.py, craft_plan.py, craft_estimate.py (replaced), tests | Sonnet (large refactor of 1657-line module) |
| K-B4 | K-5 buy-finished | new craft_market.py (uses trade_api/trade_stats read-only), tests | Qwen |
| K-B5 | K-7 UI | web/craft_routes.py, craft templates, css, tests | Sonnet |
| K-B6 | K-8 advisor link | planner_market.py/planner_finder.py (after planner-visuals V-B1/B3 are merged) | later |

Waves: K-B1 ‖ K-B2 ‖ K-B4 → K-B3 → K-B5 → K-B6.

## 6. Review log
- K-B2 (Qwen, session 7b4a83e6) done: craft_sim.py ~610 lines, 13 tests; craft data/item/plan tests 83 pass.
- K-B1 (Qwen, session 0f51aa2b): data refreshed to 1.0.0.5.3 with desecrated pools; craft_rules.py written (725 lines); run hit 96% context and a compaction failed before tests → split: K-B1b (fresh Qwen run) writes tests/test_craft_rules.py.
- K-B1b (Qwen) done: tests/test_craft_rules.py, 42 craft tests pass; fixed Alloy pattern; check_rules all ok, not modelled: Gold, Vaal Orb.
- K-B3 (Sonnet, agent a43365d) done: craft_effects.py + craft_methods.py (plan_methods → MethodPlan), craft_plan rewired (hard-coded omens gone, grep test), craft_estimate thin; 17+5 tests, full suite green. Found 7 sim bugs + 2 rules bugs, worked around in bridge code.
- K-B2 fix round 1 (Qwen resume 7b4a83e6): the 10 sim/rules fixes. Afterwards the bridge workarounds in craft_plan/craft_methods/craft_effects go back to the K-B3 agent for removal.

- Gates (base 83af297, all batches incl. planner visuals): syntax/format/lint/test PASS; hygiene flags seed/craft_data.json 1095 KB — pre-existing generated data (1.07 MB at base, +48 KB for desecrated pools + game text), accepted.
- Final review started: 8 Opus slices R1–R8 (scratchpad slices.txt): R1 rules/data, R2 sim, R3 methods, R4 plan/estimate, R5 market + craft UI, R6 conditions/engine (visuals spec), R7 tree view, R8 planner UI.
- Final review round 1 (snapshot 702ef99a): R1 rules/data CHANGES (bone labels, Sovereign scope, missing Greater/Perfect orbs, combine conflicts); R2 sim CHANGES (2 blockers: same-family pairs on add≥2, biased Chaos/Erasure/Whittling odds; Sinistral/Dextral Alchemy impossible; desecrate side cap + model mismatch; add=4 sampled 256×); R3 methods CHANGES (partial buy listings recommended; double Annulment removal; tolerance double-counted; destroyed-progress misses free; unknown prices as free; unpriced recommended); R4 plan CHANGES (fill goal uses all targets → estimates 2–5× too low); R5 market/UI CHANGES (junk finished search when nothing maps). Full lists: scratchpad findings.md.
- Fix round 1: rules/data/sim → new Sonnet implementer; methods/plan/market/routes → K-B3 implementer (disjoint files, parallel).

- Fix round 1 done (all findings fixed; full suite 2067 passed; gates green except the known seed size). Delta index .git/sdd/delta-1 vs snapshot 702ef99a; re-checks sent to all 8 reviewers.
- Re-checks round 1: R1 rules APPROVE (follow-up: Greater/Perfect Transmutation/Augmentation min levels assumed 35/50 — game text has none, UNVERIFIED, check poe2db), R4 plan APPROVE (minor keep-mode edge → round 2), R5 market/UI APPROVE, R3 methods CHANGES (restore cost priced as plain Exalt only; exalt tier choice ignores fix cost) → fix round 2. Decision: CLEAN_LABELS = {GAME, CONFIRMED} (LIKELY badged) per spec K-4 comparison wording; stricter than badging only UNVERIFIED/CONFLICT.
- Fix round 2 (R3 restore pricing, exalt tier choice by full cost, R4 keep-mode, sim single_hit flag + desecration needs rare) and round 3 (slot-freeing Annulment repeated: (A+p·R)/(1-p); restore goal = lost mod only; p90 samples the real Chaos walk). R3 final re-check APPROVE. All 8 slices APPROVE. Gates green (2077 passed); hygiene flags only the generated seed size (accepted above).

## 7. Outcome
- K-1..K-7 done. Rules table from game text with honest labels (bones UNVERIFIED, Forgemark LIKELY + ilvl-cap CONFLICT, Fracturing CONFIRMED, Greater/Perfect orbs, catalysts/fluxes listed as not modelled); combine() refuses invalid omen use.
- Simulator: exact sequential, group-aware odds (add≥2, Alchemy incl. Sinistral/Dextral), fair Chaos/Erasure/Whittling removal odds, desecration with side caps and goal-aware reveals, deterministic MC only where exact is too wide.
- Methods: essence/desecration/Alchemy+Chaos/fracture/Forgemark/buy compared at live poe.ninja prices with mean + p90; misses that destroy progress are priced (Chaos walk, repeated Annulment); unpriced never recommended; only complete buy listings ranked; badge unless GAME/CONFIRMED. Fixture sceptre: fracture 17.22 div recommended (desecration 16.20 badged UNVERIFIED, Alchemy+Chaos 23.34).
- UI: method table, step sequence with icons + game text, assumptions box, buy panel (instant buyout only), shared item cards, loss chance on Annulment steps.
- Review: 8 Opus slices, 3 fix rounds.

## 8. Follow-ups
- Greater/Perfect Transmutation/Augmentation/Regal minimum modifier levels (game text has none; assumed 35/50, UNVERIFIED) — check poe2db.
- Chaos restore with the restricted goal ignores losses of other wanted mods (slight underprice); Whittling _lossable without side and _junked at ilvl//2.
- p_loss ≥ ~0.9: consider skipping the method instead of pricing it at the 0.99 cap.
- Partial buy listings as the start state of a crafted method (listing + cost of the missing mod).
- Bone rules: add explicit `from: rare` (sim already defaults to rare).
- Forgemark material prices unknown (not on poe.ninja); mod weights unknown (equal tier weight).

