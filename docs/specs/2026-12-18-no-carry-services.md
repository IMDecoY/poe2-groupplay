# Filter out carry services (leech / AFK carries) from group-play results

**Status:** done (2026-12-18)
**Base commit:** 5a6b676

## 1. Goal
"Group play" on this site means every party member plays an active role: carry,
aurabot, cursebot, bannerbot, rarity bot / culler, other support builds, or duo/trio/
quad/6-man mapping and co-op campaign. Carry *services* are not group play: one (or a
few) strong players do all the work while 2-5 others are passive/AFK, leech XP, or pay
for the result. These must not show up as farm methods, must not be searched for, and
must not take a place in rankings.

User statement (2026-12-18): "there are 'carry' methods that are not groupplay, its 1
player carrying 2-5 players through a map/trial with them just being afk, i want
groupplay with carrys, aurabots, cursebots, bannerbots, other bots/support builds".
The user's own group sizes (a duo and a 4-player group) are background only and must
NOT become a filter or a search term.

## 2. Definitions (used in prompts and tests)
The deciding number is how many players actively play (kill, buff, curse, cull, ...).
Passive members (AFK, leeching, following, paying) don't count.
- **service** (unwanted): exactly ONE active player and everyone else passive. Examples:
  one carry dragging 2-5 AFK leechers through maps; a solo trial/ascendancy carry; a solo
  boss or campaign carry; "the carry takes all loot while the others only sit in the
  party for quantity".
- **party** (wanted): TWO OR MORE active players, whatever the rest do. Examples: carry +
  culler, carry + aurabot, carry + cursebot/bannerbot, carry + other support, duo/trio/
  quad/6-man mapping, co-op campaign, party bossing where everyone fights. A method
  built around 2-3 active players (e.g. carry + culler) that fills the remaining slots
  with leechers is still **party** (user clarification 2026-12-18).
- The word "carry" alone does NOT make a service. Leechers alone do not make a service.
  Unclear number of active players → party.

## 3. Current data (preview DB, all leagues)
Likely services (backfill decides per method with the §2 rule): "XP leech train" (ids 12,
36, 44; one of them names a carry + a support role → may stay party), "Trial co-op / carry
(Sekhemas, Chaos)" (9, 18, 34; CoW conf 0.60), "Pinnacle boss carry / boss rush" (51,
conf 0.55), "Selling Services" (55), "Six-player carry with carry taking all loot" (6, 32).
Party (keep): Aurabot + Carry + Culler (1, 27), Rarity bot / culler (35, 50), Duo
mapping (4, 30), Co-op campaign (21, 48), 3-man stack (22), Aurabot + carry (16),
Monk carry party mapping (45).
Planner seeds that pull services: MECHANICS "pinnacle boss carry", SITES
"boostmatch.gg" (a boosting marketplace), FORUM_TARGETS "6 man party carry".

## 4. Design
- **Schema:** `farm_methods.participation TEXT CHECK(participation IN ('party','service'))`
  (NULL = not yet classified, treated as party). Migration 016 (or next free number).
- **Extraction:** `research/schemas.py` Method gains `participation: Literal["party",
  "service"] = "party"`; extract.py system prompt gets the §2 definitions as a rule; the
  pipeline agent prompts get the same short rule. Merge: a method becomes `service`
  when a new extraction says service and the method is not `locked`; never flips back
  automatically from service to party (admin can edit).
- **Planner:** replace "pinnacle boss carry" with "pinnacle boss party"; drop
  "boostmatch.gg" from SITES; "6 man party carry" → "6 man party aurabot". No query may
  contain leech / boost / service / "carry service" (test).
- **Scoring/lists:** service methods are excluded from the methods list, overview,
  rankings, trend alerts and the "emerging" detection by default. Methods page shows a
  muted line "N carry services hidden" with a toggle (`?services=1`) that lists them
  with a "carry service" badge. Admin method edit form gets the participation field.
- **Backfill:** CLI `poe2gp participation-backfill --league <slug> [--all]`: classifies
  methods with NULL participation via the LLM (name + summary + up to 3 claim quotes,
  §2 definitions, JSON {participation, reason}); prints a table; `--dry-run` default
  off; locked methods skipped. Run on the preview DB after a backup.

## 5. Acceptance criteria
| ID | Criterion | Test |
|---|---|---|
| C1 | WHEN an extracted method has exactly one active player and only passive/AFK/leeching/paying others THE SYSTEM SHALL store participation='service'. | test_extract_participation_service |
| C2 | WHEN a method has two or more active players (e.g. carry + culler) THE SYSTEM SHALL keep participation='party', also when the remaining slots are leechers. | test_extract_participation_party_with_carry, test_participation_two_active_plus_leechers |
| C3 | WHILE a method is 'service' THE SYSTEM SHALL exclude it from the methods list, overview, rankings and trend alerts. | test_service_hidden_lists, test_service_not_in_alerts |
| C4 | WHEN `?services=1` is set THE SYSTEM SHALL list services with a "carry service" badge. | test_services_toggle |
| C5 | THE planner SHALL NOT produce queries containing leech, boost, boostmatch or "carry service". | test_plan_no_service_queries |
| C6 | WHEN backfill runs THE SYSTEM SHALL classify only NULL, unlocked methods and report each decision. | test_participation_backfill |
| C7 | Merge never turns 'service' back into 'party' automatically. | test_merge_service_sticky |

## 6. Tasks
| Task | Batch | Worker | Files | Status | Run |
|---|---|---|---|---|---|
| T1 Migration + schema field + extract/pipeline prompt rule + merge | S1 | Qwen | migrations, research/schemas.py, research/extract.py, research/pipeline.py (prompt text), research/merge.py, tests | done (prompt trimmed by orchestrator to the 70-line cap) | c0c7ba8c |
| T2 Planner seeds + test | S2 | Qwen | research/plan.py, tests/research/test_plan.py | done | S2 |
| T3 Hide services in lists/overview/rankings/alerts + toggle + admin field | S3 | Qwen | web routes for methods/overview, kb.py / alerts, templates (methods list, method edit), tests | todo | |
| T4 Backfill CLI | S4 | Qwen | research/participation.py (new), cli.py, tests | done | S4 |
| T5 Run backfill on preview (backup first), check the §3 list | — | orchestrator | — | todo | |

## 6a. Notes
- taxonomy archetypes trial-carry / pinnacle-boss-carry / leech-train stay as ids; the participation field decides visibility.

## 7. Review log
- Gates before review (base 5a6b676): all PASS (1350 tests).
- R1 (Opus): CHANGES_REQUESTED — [major] new canonical-archetype methods (leech-train, trial-carry, pinnacle-boss-carry) lose 'service' because merge skips participation when created via cluster.canonical_method (tests stub classify_text) → set participation on that path + test without the stub; [minor] recluster _merge_method_fields must carry 'service' over (C7); [minor] methods filter form loses ?services=1; [minor] plan_queries final guard against leech/boost/"carry service" (dynamic method names); [minor] hidden count must respect the outdated filter; [minor] prompt nuance lost in rules 7/11 (acceptable); [info] one wrong 'service' extraction can hide a whole canonical party cluster.
- Decision on the [info] risk: canonical archetypes that are party by definition (aurabot-carry-mapping, rarity-culler-party, duo-mapping, campaign-coop, party-currency-farming and the mechanic *-party archetypes) are never auto-flipped to 'service' by extraction; only admin can. leech-train, trial-carry, pinnacle-boss-carry and "other" follow the extraction.

- Fix round 1 (snapshot 5eb651fd): Qwen CF. Re-check R1: APPROVE with 2 minors on the party-archetype guard → fixed by orchestrator (apply_plan keys the keep before merging; merge also checks the stored cluster key), tests test_apply_plan_keys_keep_before_merging / test_merge_stored_party_archetype_not_flipped (verified failing without the fix).
- Final gates: all PASS (1372 passed in 97.33s (0:01:37)).

- Preview backfill (2026-12-18): dry run showed sold Sekhema carries as 'party' (#34) and solo atlas strategies as 'service' (#54 Castle Hunting Grounds, #59 Citadel Farming). Both prompts now say: sold/bought carries → service; strategies with nobody carried → party. Re-run correct; applied after backup (poe2gp.db.bak-pre-participation): CoW 22 party / 6 service, FR 16/2, RoA 7/2.

## 8. Outcome
Methods carry participation party|service (count of ACTIVE players); services are hidden from lists, overview, rankings, trends and alerts (toggle ?services=1), never searched for, and party-by-definition archetypes can only be marked service by an admin. Backfill CLI `poe2gp participation-backfill`. Open: run the backfill on the preview/Unraid DB.

