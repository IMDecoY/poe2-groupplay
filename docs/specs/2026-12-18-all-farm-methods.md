# All farm methods, group play as a filter

**Status:** done (2026-12-18)
**Base commit:** c24a5ae
**Date:** 2026-12-18

## 1. Goal

User (2026-12-18): "We look for all farming methodes but we can filter for groupplay methodes".

Today the research only keeps group-play content: the extraction prompt skips solo content and marks
documents without group play as not relevant, every search topic says "party"/"group", and the
methods ranking multiplies confidence by group focus (solo methods sink to the bottom).

After this change the research also collects solo farm strategies, and the methods page shows all
methods with a "Group play" filter.

## 2. Decisions (proposed, need approval)

- D1 **Only methods change.** Builds and mechanics stay group-play focused (the user asked about
  methods; support-build recall stays the first goal).
- D2 **Extraction:** methods = any PoE2 farm strategy (solo or party). A document is relevant if
  it has concrete PoE2 farming content OR group-play content. `group_focus` keeps recording
  whether a source ties the method to a party ("party"), to solo play ("solo") or neither.
- D3 **Search:** a new general-farming query family (atlas strategies, per-mechanic farming,
  currency/profit per hour, also Chinese) is added ON TOP of the group-play queries. Group-play
  queries keep their full budget, so group-play recall does not drop. New settings
  `POE2GP_RESEARCH_GENERAL_QUERIES` (default 12) and `POE2GP_RESEARCH_GENERAL_FETCHES`
  (default 24). Runs take longer by about that share.
- D4 **Methods page:** default = all methods (carry services still hidden behind their toggle),
  sorted by confidence. Filter chip "Group play" keeps only group methods; the chosen column sort
  stays (the list already sorts by plain confidence, not group-weighted). Each row shows a small "Group" / "Solo" / "?" label.
- D4a **Play label** (one helper, `research/playstyle.py`, used by page, overview and alerts):
  - "group" if group_score >= 0.5 (party/mixed sources), OR party_size_min >= 2, OR the method's
    cluster key is a party archetype (`taxonomy.PARTY_ARCHETYPES`);
  - else "solo" if party_size_max == 1 OR group_score < 0.2;
  - else "unknown" (shown as "?").
  Why not the old 0.2 threshold: sources that say nothing about group size give 0.3, so general
  farm strategies would pass as group play; and 0.0 also means "no evidence that still counts"
  (e.g. "2/3/4/5/6 Man Party Options"), which party size / archetype catch.
- D5 **Overview and alerts stay group play:** the league overview's top methods and the
  emerging/watch alerts only consider group-play methods (link "all methods" next to it).
- D6 **No backfill:** earlier runs skipped solo documents, so solo methods appear from the next
  research run on.

## 3. Acceptance criteria

| ID | Criterion | Test |
|---|---|---|
| A1 | WHEN a document describes only a solo farm strategy THE SYSTEM SHALL extract it as a method with relevant=true and group_focus "solo" | tests/research/test_extract.py (fake LLM + prompt assertions) |
| A2 | WHEN a document has neither farming nor group-play content THE SYSTEM SHALL still mark it not relevant | test_extract.py |
| A3 | WHEN builds or mechanics appear in solo-only content THE SYSTEM SHALL still skip them | test_extract.py |
| A4 | WHEN a run is planned THE SYSTEM SHALL add up to RESEARCH_GENERAL_QUERIES general-farming queries without reducing the group-play query count, none of them service queries | tests/research/test_plan.py |
| A5 | WHEN the general family has fetched RESEARCH_GENERAL_FETCHES pages THE SYSTEM SHALL fetch no more from it, while the group-play budget is unchanged | tests/research/test_pipeline.py |
| A6 | WHEN the methods page is opened THE SYSTEM SHALL list solo and group methods (services hidden), sorted by confidence | tests/test_methods_group_filter.py |
| A7 | WHEN the "Group play" filter is on THE SYSTEM SHALL list only methods labelled group (D4a), keep the column sort, and keep the filter while sorting/filtering | test_methods_group_filter.py |
| A8 | WHEN a method row is shown THE SYSTEM SHALL show Group / Solo / ? per D4a | test_methods_group_filter.py |
| A9 | WHEN the overview or alerts pick top/emerging methods THE SYSTEM SHALL ignore methods not labelled group (D4a) | tests/test_trends.py, tests/test_league_overview*.py |

## 4. Tasks

| ID | Task | Files | Worker | Status |
|---|---|---|---|---|
| T1 | Extraction prompt + relevance (A1-A3); keep the 70-line prompt cap | research/extract.py, research/pipeline.py (prompt text), tests | Qwen | done |
| T2a | General-farming query family `plan_general_queries` + settings (A4) | research/plan.py, config.py, .env.example, tests/research/test_plan.py | Qwen | done |
| T2b | Pipeline: append general queries, tag their hits, separate fetch budget (A4, A5) | research/pipeline.py, tests/research/test_pipeline*.py | Qwen | done |
| T3 | Play label helper + methods page: all by default, Group play chip, label, sorting (A6-A8) | research/playstyle.py (new), web/methods_routes.py, web/kbview.py, templates/methods.html, _methods_results.html, tests | Qwen | done |
| T4 | Overview + alerts stay group play (A9) | web/league_routes.py, trends.py, tests | Qwen | done |

Waves: W1 = T1 + T3, W2 = T2a + T4, W3 = T2b (pipeline.py shared with T1).

## 5. Review log
- Implementation (Qwen): T1 0560c82b, T3 f078465d, T2a 81bc71fe, T4 368c02b6, T2b b40f1543. Gates PASS (1404 tests).
- Review round 1 (Opus, 3 slices): S2 APPROVE (minors); S1 CHANGES_REQUESTED (mechanics no longer party-only; LLM cap raised on YouTube/backtest runs; general topics crowd agent sessions; misleading budget log; missing tests); S3 CHANGES_REQUESTED (carry-service fixture hid the service rule; order/HTMX tests; empty state; hidden count; subtitle).
- Orchestrator fixes: mechanics party-only in SYSTEM_PROMPT and both agent prompts (+ test); carry fixture gives services group evidence too (verified: removing the service rule now fails test_carry_services).
- Decisions: general queries only on the local backend (agent runs keep their sessions/budget for group topics; their prompt still asks for general farming). A run whose GENERAL budget ran out still ends "done" — the outcome follows the group budget as before. Archetype-prefix parsing exists in playstyle and cluster (kept; same behaviour).
- Fix round (Qwen, resumed runs): FX_B (pipeline), FX_M (methods page, badge CSS).

- Fix round: FX_B (pipeline: LLM cap only when general applies, local-only general queries, log only for group skips, 4 tests), FX_M (empty state, hidden count with group filter, subtitle, badge CSS, 6 tests); orchestrator: CSS var --line-strong (missing) → --muted. Re-check: S1 APPROVE, S3 APPROVE (open minor, accepted: group empty-state text is wrong only for hand-edited URLs with q of spaces / non-numeric party). Gates PASS (1416 tests).

## 6. Outcome
Research now collects every farm strategy (solo or party) on the local backend with its own budget (12 queries / 24 fetches on top of the group-play budget); builds and mechanics stay party-only. Methods page lists all methods with Group / Solo / ? labels and a "Group play" filter; overview and alerts only use group methods; carry services stay hidden. Solo methods appear from the next research run on.
