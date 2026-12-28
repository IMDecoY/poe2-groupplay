# Spec: public-copy parity — planning notes, rendered-source readers, their tests

- **Status:** in progress
- **Created:** 2026-12-28 · **Updated:** 2026-12-28
- **Owner:** you · **Orchestrator:** main session (Hermes)
- **Base commit:** internal `3f4883c` (main) · public `a7fa16a` (github IMDecoY/poe2-groupplay main)

## 1. Goal
The public GitHub copy (`IMDecoY/poe2-groupplay`) carries the same research story as the
internal repo: the planning notes, the rendered-source page readers (Reddit retry render,
Mobalytics permission gate, poe.ninja full render) and their tests — while keeping the
established sanitisation scan (no passwords, keys, private addresses, character names).

## 2. Non-goals
- Making the public copy a git mirror (history stays Claude's squashed feature commits).
- Changing internal behaviour: this is a sync, no new features in `src/`.
- Adopting rae/reverseapi.dev (separate spike; tracked under Follow-ups).

## 3. Context
- Public copy = GitHub repo, pushed from elsewhere by Claude Code; no local checkout existed
  (one made at `~/.hermes/cache/scratch/poe2gp-public` for this task). File-list diff: 18
  files missing there (`docs/specs/*.md` ×15, `docs/research-*.md` ×3 = "internal planning
  notes"). Content diff of shared files: 10 files differ — 6 sanitisation-only
  (`config.py`, `deploy/unraid/poe2gp.xml`, `docs/deploy.md`, `tests/research/test_rank.py`,
  `tests/research/test_security.py`, plus the qwen line of `.env.example`) and 4 that lack
  the T35/T36 work (`src/poe2gp/research/fetch.py`, `src/poe2gp/research/sources.py`,
  `tests/research/test_fetch.py` 27 vs 34 tests, `tests/research/test_t34.py`).
- Public `_fetch_reddit` is the pre-T35 direct reader (reddit `.json` + optional Data API);
  no `_fetch_ninja`, no `MAX_*_RENDER_ATTEMPTS`, no `only_main_content`/`waitFor` kwargs, no
  `POE2GP_MOBALYTICS_PERMITTED` knob. Firecrawl IS in the public deployment
  (`config.py:34`, `.env.example:14`, `docs/deploy.md:201`), so the readers work there.
- Claude's last push note (2026-12-28): "no passwords, keys, private addresses or character
  names … internal planning notes and the Reddit/Mobalytics and poe.ninja page readers stay
  out of it. That's also why it has fewer tests." The user wants those back.

## 4. Design
Copy the missing/differing files from internal main into the public clone, apply the
sanitisation substitution table to the notes, keep the five sanitisation-only public files
as they are after verifying every hunk is a substitution (no feature drift), run the public
suite, then one squashed commit + push on GitHub main. Sanitisation substitutions
(established precedents from Claude's earlier pushes):

| Internal string | Public replacement |
|---|---|
| tailnet LLM host, with port | `http://localhost:<port>…` |
| bare tailnet host | `localhost` |
| machine name in prose | `the worker host` |
| home-directory path | `/home/you/…` |
| NAS hostname | `nas-box` |
| local registry image ref | `registry.example.com/you/poe2-groupplay[:latest]` |
| git-host URL | `https://github.com/IMDecoY/poe2-groupplay` |
| NAS IP in prose | `the NAS` |
| preview-host IP | `the preview host` |
| admin password literal | removed / `<admin password>` |
| PoE character names in examples | generic wording ("an example character") |

Scan list (must be zero hits in the synced content): the tailnet host suffix, the
machine name, the NAS hostname, both private IPs, the admin-password literal and the
local registry host:port.
(`127.0.0.1:3002` Firecrawl, `localhost:11434`, `100.100.100.100` are already public and stay.)

## 5. Tasks

| ID | Task | Depends on | Risk | Batch | Status |
|---|---|---|---|---|---|
| T1 | Sync 18 planning notes + substitution table | — | medium | B1 | todo |
| T2 | Sync readers, registry, env knob, tests | — | low | B1 | todo |
| T3 | Verify the 5 sanitisation-only files have no feature drift | — | low | B1 | todo |
| T4 | Scan synced content against the scan list | T1,T2 | low | B1 | todo |
| T5 | Public suite green | T1–T4 | low | B1 | todo |
| T6 | One squashed commit + push on GitHub main | T5 | low | B1 | todo |

### T1 — Sync planning notes
- **Files:** `docs/specs/*.md` (16 incl. this one), `docs/research-2026-12-08.md`,
  `docs/research-2026-12-22-crafting-1.0.md`, `docs/research-2026-12-23-tags-conditions.md`
- **Do:** copy from internal main, apply the substitution table, fix prose leftovers by hand.
- **Acceptance criteria:**
  - [ ] T1.1 WHEN the sync completes THE PUBLIC TREE SHALL contain all note files with zero
    scan-list hits — test: `grep -rn` over `docs/` in the clone (T4 command)
- **Notes:** the substitution table in §4 is the contract; judgement calls go in the report.

### T2 — Sync readers, registry, env knob, tests
- **Files:** `src/poe2gp/research/fetch.py`, `src/poe2gp/research/sources.py`,
  `.env.example` (mobalytics block + reddit comment), `tests/research/test_fetch.py`,
  `tests/research/test_t34.py`
- **Do:** copy byte-identical from internal main (they carry no private strings).
- **Acceptance criteria:**
  - [ ] T2.1 WHEN the sync completes THE PUBLIC copies of these 5 files SHALL equal internal
    main byte-for-byte — test: `diff` loop in T4
  - [ ] T2.2 IF Firecrawl/SearXNG are unreachable THEN the 7 new reader tests SHALL still
    pass (mock transports) — test: `pytest tests/research/test_fetch.py tests/research/test_t34.py -q`

### T3 — Verify sanitisation-only files
- **Files:** `src/poe2gp/config.py`, `deploy/unraid/poe2gp.xml`, `docs/deploy.md`,
  `tests/research/test_rank.py`, `tests/research/test_security.py`
- **Do:** diff each against internal main; every hunk must be a substitution-table hit.
- **Acceptance criteria:**
  - [ ] T3.1 FOR each of the 5 files EVERY diff hunk SHALL be a substitution, not a feature
    — test: reviewer slice S2

### T4 — Scan + parity checks
- **Do:** scan-list grep over the whole public tree; file-list diff (must be empty);
  content diff restricted to the 5+1 known-sanitised files.
- **Acceptance criteria:**
  - [ ] T4.1 WHEN checked THE FILE-LIST DIFF SHALL be empty and THE CONTENT DIFF SHALL touch
    only the sanitisation-only files — test: the two diff commands

### T5 — Public suite green
- **Acceptance criteria:**
  - [ ] T5.1 WHEN `uv run pytest -q` runs in the public tree THE SUITE SHALL exit 0 with zero
    FAILED/ERROR lines — test: that command (tail recorded in §8)

### T6 — Push
- **Acceptance criteria:**
  - [ ] T6.1 WHEN pushed THE GITHUB main SHALL carry the sync commit — test:
    `gh api repos/IMDecoY/poe2-groupplay/commits/main --jq .sha`

## 6. Open questions / decisions
- [x] Scope = all three exclusions (notes + readers + tests) → decided 2026-12-28 (clarify
  form timed out; the quoted push note lists all three, and the user said "we want them back").
- [x] Sanitisation = substitution table §4 → decided 2026-12-28 (Claude's scan rule stands).
- [x] Push style = one squashed commit on GitHub main → decided 2026-12-28 (matches history).
- [ ] rae/reverseapi.dev spike → separate child, result under Follow-ups.

## 7. Review log
| Round | Slice (files) | Lines | Verdict | Key findings | Resolution |
|---|---|---|---|---|---|
| 1 | S1: `docs/specs/*.md`, `docs/research-*.md` (sanitisation) | — | — | — | — |
| 1 | S2: `src/poe2gp/research/*`, `tests/research/*`, `.env.example`, 5 sanitised files | — | — | — | — |

## 8. Outcome
<filled at close>

### Follow-ups
- rae/reverseapi.dev spike result (poe.ninja client vs the render route).