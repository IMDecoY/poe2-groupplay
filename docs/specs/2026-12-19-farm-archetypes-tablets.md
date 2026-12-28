# General farm archetypes + tablet setups (type, count, mods)

**Status:** done (2026-12-19) · **Base:** b34957f · lite spec

## Goal
1. Since research collects ALL farm methods (spec 2026-12-18-all-farm-methods), name variants of
   general strategies stay separate ("Castle Hunting Grounds", "Castle Sieges", "Faction Castle
   Conquest" …) because only group-play archetypes exist. Add general farming archetypes so they
   merge, without forcing solo farms into party archetypes.
2. User priority: for each method show **which tablets, how many, and which tablet mods**. Today a
   method stores tablet names only (`method_items.kind='tablet'`).

## Decisions
- D1 New NON-party archetypes in `seed/taxonomy.json` (ids not ending in `-party`, so not in
  `taxonomy.PARTY_ARCHETYPES`; the play label stays evidence-based):
  `castle-conquest` (castle, hunting grounds, castle siege, faction castle, territorial war,
  treasury), `citadel-farming`, `high-tier-waystones` (T15/T16 juiced mapping), `ritual-farming`,
  `expedition-farming`, `essence-farming`, `breach-farming`, `delirium-farming`, `abyss-farming`,
  `gold-farming`. (`atlas-strategy` was tried and dropped at T5: it pooled distinct tablet/atlas
  strategies — Nine-Tablet Tower, Lighthouse stacking, Mageblood belts — and mixed their tablet setups.)
- D2 The mechanic party archetypes (`breach-party`, `ritual-party`, `delirium-party`,
  `abyss-party`, `juiced-expedition-party`) lose their bare mechanic keywords ("breach",
  "delirium", "abyss", "expedition farming" …) to the general ones and keep / gain party
  phrases ("breach party", "party breach", "6 man expedition" …). Existing cluster keys are
  sticky (`plan_recluster` keeps a stored key), so current party clusters are not moved.
- D3 The LLM archetype classifier prompt (cluster.py `_CLASSIFY_SYSTEM`) says "farm method"
  (not "group-play farm method") and: pick a `-party` archetype only when the method is played as
  a party; a solo / unspecified farm of that mechanic → the general archetype.
- D4 Tablets become structured: extraction `tablets` items may be a string (old form) or an
  object `{"name": str, "count": int|null, "mods": [str], "note": str|null}`; the schema
  normalises both to objects. `count` = how many of that tablet the document says to use (per
  map / tower / setup, wording kept in `note`); `mods` = tablet modifiers as written (max 8,
  ≤120 chars each). Never guessed: absent → null / [].
- D5 Storage: migration 019 adds `method_items.count INTEGER` and `method_items.mods_json TEXT`
  (JSON list). Merge stays add-only for names; for an existing tablet row: `count` is set when
  null (a later different count goes to `note` only if note is empty), `mods` are unioned
  (case-insensitive, max 12), `note` set when null.
- D6 Planner: the general family gets tablet-setup queries (EN: "<league> tablet setup",
  "best tablet mods", "precursor tablet strategy"; CN: "石板 词缀 配置"). Budgets unchanged.
- D7 Method page Setup → Tablets table gains **Count** and **Mods** columns (mods as a list;
  "—" when unknown). The methods list shows nothing new. No trade-by-mod links (mod text →
  trade stat id mapping is out of scope; type trade link stays).
- D8 Existing methods keep their name-only tablets; counts and mods come from the next runs
  (sources keep only an excerpt, so no re-extraction backfill).

## Acceptance criteria
- A1 WHEN a method named "Faction Castle Conquest" / "Castle Hunting Grounds" is classified THE
  SYSTEM SHALL return `castle-conquest` (test_taxonomy/test_cluster).
- A2 WHEN a method is "Breach farming" (no party words) THE SYSTEM SHALL classify it
  `breach-farming`; "Breach party farming" stays `breach-party`.
- A3 `PARTY_ARCHETYPES` contains none of the D1 ids.
- A4 WHEN extraction returns `tablets: ["Breach Tablet", {"name": "Precursor Tablet",
  "count": 4, "mods": ["Map has 2 additional Breaches"]}]` THE SYSTEM SHALL store both, the second
  with count 4 and its mod (test_schemas + test_merge).
- A5 WHEN a later claim adds a mod to an existing tablet THE SYSTEM SHALL union the mods and keep
  the first count.
- A6 THE method page SHALL show Count and Mods for tablets (test on the method route).
- A7 The general planner family SHALL include the tablet queries (test_plan).
- A8 Recluster dry run on the preview merges the castle / waystone / ritual variants; applied
  only after a DB backup.

## Tasks
| ID | Batch | Files | Status |
|---|---|---|---|
| T1 | W1 | seed/taxonomy.json, research/cluster.py (prompt), tests/research/test_cluster.py (+taxonomy tests) | done (Qwen 67d2f424) |
| T2 | W1 | migrations/019_method_item_details.sql, research/schemas.py, research/merge.py, kb.py (add/get method items), tests | done (Sonnet; Qwen run stalled in reasoning) |
| T3 | W2 | research/extract.py, research/pipeline.py (agent prompt copies), research/plan.py, tests | done (Qwen fed40764) |
| T4 | W2 | web method route + templates/method.html, tests | done (Qwen 81cbd1c6) |
| T5 | — | preview: deploy, backup, recluster dry run → apply | done: CoW methods 71 → 58 (castle ×7, ritual ×5, T15/T16 ×3 merged); #45 re-keyed by hand to rarity-culler-party ("仪式行者" = Ritualist, mistranslated as "Ritual Monk"); FR/RoA nothing to merge; backups poe2gp.db.bak-pre-archetypes, .bak-pre-recluster-cow |

## Review log
- Gates (base b34957f): PASS after implementation and after fix round 1.
- R1 archetypes + prompts (Opus): CHANGES_REQUESTED → 2 major (party names fell into general
  archetypes through nested keyword phrases; "juiced mapping" took duo/aurabot names), 3 minor.
  Fix: `party_variant` + PARTY_MARKERS, a matching party archetype beats a general one, nested
  phrases dropped, service archetypes listed first, rule 7 in extract.py, CN tablet query first.
  Re-check: APPROVE; I also made "solo" block the party handover and tested _GENERAL_IDS both ways.
- R2 tablet storage (Opus): APPROVE with minors (note validator, "also seen with xN", cluster
  merge lost tablet details) → fixed; re-check APPROVE + 1 new minor (spelling-variant row moved
  as a second row) → fixed by deleting folded rows.
- R3 method page (Opus): APPROVE with minors (empty-mods "—" not asserted, escape test, wrap) → fixed; re-check APPROVE.

## Follow-ups
- CJK-glued party words ("组队打宝party ritual farming") don't trigger the party handover; add CJK markers with substring matching.
- Ambiguous "Campaign breach farming" ties go to campaign-coop (listed first).
- Method-page tests depend on the bundled catalog (mod categories, tooltip ids).
- No trade links filtered by tablet mods (mod text → trade stat id mapping).

