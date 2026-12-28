# Evidence quality: PoB matching, PoB weight, claim stance

- **Status:** done
- **Base commit:** 19aa836
- **Risk:** high (changes what the site calls "confident")

## 1. Problem (bugfix)

Checked the top builds of Forbidden Rites (league 3) and Conquerors of Wraeclast (league 7) in
the preview DB on 2026-12-14. About 2 of the top 10 FR builds are correct.

### Current behavior
1. `gear.match_pob` (gear.py:171) accepts any PoB with the build's ascendancy when the main skill
   is unknown. `_update_skills` (gear.py:718) then writes the PoB's gem groups into
   `build_skills`, and `main_skill_of` (gear.py:198) takes the first `build_skills` row, so a wrong
   PoB becomes the build's "main skill" and pulls in more wrong PoBs.
   - Gemling Adonia Temporalis Tank (conf 0.69): 1 YouTube video, 6 Flameblast/Glacial Bolt/Arc PoBs.
   - Chronomancer Aurabot (0.57): Jan-2025 forum post + 5 Comet/Spark/Frostbolt/Ice Nova PoBs.
   - Slow Chronomancer, Chronomancer Support, Ritualist Aura Bot: DPS PoBs on support builds.
   - Chronomancer Rarity culler (0.39): no text claim at all, only Inevitable Agony PoBs.
2. Each PoB claim is its own source (weight 1.0 × recency 0.5 for undated) and `pob` counts as a
   kind for `diversity_cap` (score.py:144), so 6 PoBs ≈ 3 videos plus a diversity bonus.
3. Claims carry no stance. Boostmatch quotes "The rarity bot fantasy is over…", "The old meta …
   Gone." raise the confidence of Ritualist Rarity culler.

### Expected behavior
1. A PoB matches a build only if the build has a **text-sourced** main skill (from research text,
   seed, manual edit, or an imported PoB) and that skill is an enabled gem in the PoB. Support
   roles additionally need a role signal in the PoB (§3.2). Skills taken from PoBs never become
   the main skill.
2. All PoB claims of one entity together count as at most one source, and PoBs never count as a
   kind for diversity.
3. Extraction records a stance per build/method claim. `nerfed`/`outdated` claims do not support
   confidence, evidence, group score or trend; the build/method page warns about them.
4. A maintenance command cleans the existing data (with a DB backup) and rescores.

### Unchanged behavior
- Quote verification, before_league handling, recency/half-life, imported and locked refs
  (`source == "import"`, `locked`) are never touched by research or cleanup.
- Version gate in `match_pob` (major.minor, CN two-digit fold) unchanged.
- Methods/mechanics scoring other than the stance exclusion unchanged.

## 2. Design decisions (orchestrator)

- D1 `build_skills.origin TEXT NOT NULL DEFAULT 'text'` with values `text` | `pob` | `import`
  (migration 015). merge/seed/KB edits → `text`; gear → `pob`; PoB import route → `import`.
  When a text skill is added whose name already exists as a `pob` row, that row is upgraded to
  `text` (no duplicate row).
- D2 `main_skill_of` = first row by id with origin in (`text`,`import`); else None. Builds list
  column (`builds_routes._first_skill`) uses the same rule.
- D3 No text main skill → `match_pob` returns `(False, "no text-sourced main skill", False)`.
- D4 Role signals (PoB enabled gems, lower-cased compare), from RePoE 1.0 gem tags:
  - AURAS = Alchemist's Boon, Blasphemy, Discipline, Fulmination, Heart of Ice, Impurity, Malice,
    Overwhelming Presence, Purity of Fire, Purity of Ice, Purity of Lightning, Transience, Warmth,
    Withering Presence (+ banners below)
  - CURSES = Conductivity, Despair, Elemental Weakness, Enfeeble, Flammability, Hypothermia,
    Temporal Chains, Vulnerability, Blasphemy
  - BANNERS = Defiance Banner, Dread Banner, War Banner, Ezomyte Standard
  - CULL = gem names containing "culling strike" or "cull the weak"; or ≥2 items whose explicit
    mods mention "rarity of items".
  - role aurabot → ≥2 AURAS; curse → ≥1 CURSES; banner → ≥1 BANNERS; culler → CULL;
    support → any of the above; carry/flex/solo → no extra check.
- D5 Scoring: PoB claims of one entity collapse into one pseudo-source (max weight). Diversity
  kinds exclude `pob`. An entity whose only non-before claims are PoBs gets `diversity_cap` 0.3.
- D6 Stance field on BuildItem and MethodItem: `recommends` | `neutral` | `nerfed` | `outdated`,
  default `neutral`, unknown strings → `neutral`. Old claims without the key = `neutral`.
  Negative claims are excluded like before_league claims from evidence/diversity/group/trend.
- D7 Cleanup (`poe2gp evidence-cleanup [--league SLUG] [--dry-run] [--regear]`):
  sqlite backup file first; set `origin` on existing skill rows (text if the name appears as
  main_skill/key_skills in a non-pob claim of that build or build is seed/locked/admin-edited;
  import if in an imported ref's gem groups; else pob); delete research-PoB artefacts of
  unlocked builds (pob claims, `build_items.source='pob'`, `origin='pob'` skills, research refs,
  pob_count=0, gear_checked_at NULL); optional `--regear` reruns the gear pass for the league;
  rescore. Prints counts.
- D8 Stance backfill (`poe2gp stance-backfill [--league SLUG] [--dry-run]`): classifies existing
  build/method claims without a stance through the configured local LLM (chat_json, batches of
  ≤20: entity name + quote + party_notes), writes `stance` into data_json, rescore.

## 3. Acceptance criteria (EARS)

| ID | Criterion | Test |
|---|---|---|
| A1 | WHEN a build has no text/import skill THE SYSTEM SHALL reject every PoB | test_gear: test_no_text_main_skill_rejects_pob |
| A2 | WHEN gear stores PoB skills THE SYSTEM SHALL mark them `pob` and `main_skill_of` SHALL ignore them | test_gear: test_pob_skills_never_main |
| A3 | WHEN merge adds a text skill that exists as a `pob` row THE SYSTEM SHALL upgrade it to `text` | test_merge |
| A4 | WHEN role is aurabot/curse/banner/culler/support and the PoB lacks the role signal THE SYSTEM SHALL reject it | test_gear: parametrized role cases (Chronomancer Comet PoB vs aurabot) |
| A5 | WHEN an entity has N PoB claims THE SYSTEM SHALL count them as one source and not as a diversity kind | test_score |
| A6 | WHEN a claim's stance is nerfed/outdated THE SYSTEM SHALL exclude it from evidence, diversity, group and trend | test_score (Boostmatch quotes) |
| A7 | WHEN the LLM returns an unknown stance THE SYSTEM SHALL store `neutral` | test_schemas |
| A8 | WHEN a build/method has verified nerfed/outdated claims THE SYSTEM SHALL show a warning with the quotes and a per-claim badge | test_build_page, test_methods_pages |
| A9 | WHEN evidence-cleanup runs THE SYSTEM SHALL write a backup first, keep imported refs/locked builds, remove research PoB artefacts and rescore | test_cleanup |
| A10 | WHEN stance-backfill runs THE SYSTEM SHALL only touch claims without a stance and rescore | test_cleanup (fake LLM) |
| A11 | Replay of the real cases: Temporalis tank and Chronomancer Aurabot get 0 PoBs; Deadeye Ice Shot keeps its Ice Shot PoBs | test_gear |

## 4. Tasks

| Batch | Worker | Files | Status | Run |
|---|---|---|---|---|
| B1 risk:high origin + matching | Sonnet | migrations/015_skill_origin.sql, kb.py, research/merge.py, research/gear.py, web/pob_import_routes.py, seed.py (if it writes skills), tests/research/test_gear.py, tests/research/test_merge.py | done | Sonnet a10c298 |
| B2 scoring | Qwen | research/score.py, tests/research/test_score.py | done | Qwen E2/E2b failed twice (8k cap, overflow) → Sonnet a10c298 |
| B3 stance in extraction | Qwen | research/schemas.py, research/extract.py (prompt), research/pipeline.py (agent prompt ~1029/1076), tests/research/test_schemas.py, test_extract.py | done | Qwen E3 |
| B4 UI warning + list main skill | Sonnet (B1 agent) | web/builds_routes.py, web/methods_routes.py, templates/build.html, templates/method.html, tests/test_build_page.py, tests/test_methods_pages.py | done | Sonnet a10c298 |
| B5 cleanup + backfill CLI | Qwen | research/cleanup.py (new), cli.py, tests/research/test_cleanup.py | done | Qwen E5/E5c + Sonnet review fixes |

Wave 1: B1, B2, B3. Wave 2: B4, B5.

## 5. Review log

- Round 2 (re-check of delta-1): R1, R2 and R3 all APPROVE. R4 was already approved. Gates green (full suite).

## 6. Outcome
- PoBs attach only with a text-sourced main skill and role signals. PoB skills carry origin 'pob' and never become the main skill.
- PoBs count as one source with no diversity bonus.
- Negative stances are excluded from scoring, trends/notify, backtest and report, and shown as a warning on the pages.
- New commands: `evidence-cleanup` and `stance-backfill`.
- Preview 2026-12-14:
  - cleanup run on FR, RoA and CoW (backups /data/poe2gp.db.bak-evidence-*, plus poe2gp.db.bak-before-evidence-fix);
  - FR: 144 PoB skills, 363 PoB items, 36 PoB claims and 11 refs removed.

### Follow-ups
- gear_checked_at is not reset when a build later gains its first text skill (up to 24 h delay).
- Skill names have no alias/spelling folding (false rejections only).
- The extract SYSTEM_PROMPT is at the 70-line test limit.
- `--all-leagues --regear` regears every league, including legacy ones.
- Seed/carry rows keep max(stored, computed) confidence.
- Ops: run evidence-cleanup on any DB before its next research run (Unraid go-live DB too).
- Gates 2026-12-14: hygiene/syntax/format/lint/test PASS (base 19aa836).
- Round 1 (Opus, 4 slices):
  - R4 UI: APPROVE (minors only).
  - R1 matching: CHANGES_REQUESTED. Missing Chronomancer aurabot end-to-end replay; cluster merge origin; import note and double count; no-main early return; build_view main label.
  - R2 scoring: CHANGES_REQUESTED. trends.py emerging and notify still count nerfed claims; backtest and report consistency; STANCES duplicated.
  - R3 cleanup: CHANGES_REQUESTED.
    - --regear uses a closed httpx client.
    - The OperationalError dry-run hack hides errors.
    - The backfill holds the write lock during LLM calls.
    - Carry builds are classified as text.
    - Not safe to re-run (downgrades import rows).
    - Reply ids are not scoped to the batch.
  - Snapshot before fixes: 0a3b9d1f09d775b04735a2db63dfd3beeeb520ec. All 21 items sent to the B1 Sonnet agent.

## 7. Follow-up F1 (2026-12-14): support builds' main skill

Problem: support builds have no real main skill, or the text names a damage skill / buff (Ritualist Aura Bot → "Rake", Ritualist Rarity culler → "Convalescence"). A text skill (main_skill or key_skills) becomes main_skill_of, so PoB matching and search hunt for that damage skill.
- F1-D1: support roles = aurabot, curse, banner, culler, support. For them, a text skill counts for matching/search only if it is a role-signal gem (aura/curse/banner/cull) or a GENERIC_SKILLS key; otherwise the build is treated as having no main skill.
- F1-D2: a support build without a usable skill matches a PoB only on STRONG role signals:
  - aurabot ≥3 aura/banner gems, Blasphemy not counted;
  - curse ≥2 curse gems, Blasphemy NOT counted (review F1 r1: Blasphemy is always socketed with a curse, so DPS builds hit 2);
  - banner ≥2 banner gems;
  - culler a cull gem AND ≥2 rarity items;
  - support: any of these.
  With a usable signal skill: the skill must be in the PoB, plus the normal D4 signals. Carry/flex/solo are unchanged (A1 still holds).
- F1-D3: the search for such builds uses "site:pobb.in <asc> <role keyword>" (recent first); the role search includes them.
- F1-D4: the extraction prompt states: for support builds, main_skill = the defining aura/curse/banner/culling skill if named, else null; never a damage skill.
- F1 review:
  - Round 1: CHANGES_REQUESTED. Blasphemy counted toward the strong curse threshold, so DPS PoBs passed; Alchemist's Boon was not normalised; test_role_signals lost normal-path coverage; prompt wording.
  - Round 2: APPROVE. Its 3 minors were fixed by the orchestrator.
  - Follow-ups: role-search cap order (6 keywords/ascendancy); duplicate support search queries.
