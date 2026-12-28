# Spec: Set the plan's goal from a guide, video or player link

- **Status:** done (approved 2026-12-23)
- **Created:** 2026-12-23 · **Updated:** 2026-12-23
- **Owner:** Daniel · **Orchestrator:** main session
- **Base commit:** fe8e1ea

## 1. Goal
On a plan page the owner pastes a link (pobb.in, YouTube video, official forum thread, Maxroll, Mobalytics,
poe.ninja character) or a PoB code as the goal build. Where the site may read the page, it takes the PoB from it.
Where it may not, it says exactly what to copy and keeps the link next to the goal. The page then compares the
current build with that goal (stats, slots), as it already does for goals set with the CLI.

## 2. Non-goals
- No automated reading of poe.ninja character/PoB data, Maxroll or Mobalytics (see 3, External).
- No rebuilding of a PoB from an article's text; no choice between loadouts inside one PoB (the active one is used).
- Current-build import, carry link and the CLI stay as they are. The advisor does not start using the goal.
- No change to `research/fetch.py` or other T35/T36 files.

## 3. Context
### Coverage
| Area | Question | Answer (source) | Conf. | State |
|---|---|---|---|---|
| Code to change + callers | Can the web set a goal today? | No. `role="goal"` import exists only in `cli.py` (`_pl_goal`); the page only has the free text. Resolver `code_from_source` (`web/pob_import_routes.py:96`) takes pobb.in or a code; used by planner create/import, carry and CLI | 97% | answered |
| Data, config, state | Migration needed? | No. `planner_snapshots.pob_url` accepts any http(s) URL (`planner._check_url`), `label` <= 200, `source` in pobb/code/bought/cli | 97% | answered |
| Errors, edge cases | Several / zero PoB links on a page | Chooser / paste step (section 4) | 90% | answered |
| Tests | Fixtures | `tests/test_planner_routes.py`: `FakeEngine`, `FakeFetcher`, `use_fetcher`, `make_plan`, `post` | 97% | answered |
| External: YouTube | Do descriptions arrive complete, with links? | Yes. Live 2026-12-23: 10/10 videos read, 2-6 s each; 2 had pobb.in links, most others only Mobalytics/Maxroll/poe.ninja | 95% | answered |
| External: GGG forum | Readable? | Yes, robots.txt allows `/forum/view-thread/` (only view-post etc. are barred); 3/3 threads read, link targets kept by Firecrawl. None of the 3 had a pobb link. Plain-HTTP fallback drops link targets, then the paste step appears | 85% | answered |
| External: poe.ninja | Allowed? | No: poe.ninja/docs/api says character, Path of Building and profile endpoints are "internal ... not available for third-party use" and misbehaving clients are blocked. The site needs their prices | 97% | answered |
| External: Maxroll | Allowed? | No: robots.txt text prohibits "any robot, crawler, or other tool" without written permission | 97% | answered |
| External: Mobalytics | Allowed? | No: bot challenge, `BOT_PROTECTED_HOSTS` in fetch.py | 95% | answered |
| Project rules | | Gates via Makefile; public export leaves out docs/specs; no T35/T36 edits | 95% | answered |
| Existing similar code | | `planner_import` route is the pattern (rate limit, engine check, resolve, budget, import) | 97% | answered |
| Security | SSRF, XSS | Only allow-listed URL shapes reach the fetcher, which has its own SSRF/robots guard; links rendered through `safe_href`, Jinja autoescape | 93% | answered |
| Performance | | A page goal needs two fetches in a sync route (page, then pobb.in); YouTube 2-6 s | 90% | answered |
| Compatibility | | Existing CLI goals keep working; template text "Goal build on pobb.in" becomes host-aware | 95% | answered |
| Concurrency | | Same as import: limits `plannerimport` and `plannereval`, no transaction during fetch/engine | 93% | answered |
| What could break | `form.source` is echoed into the current-build form | Goal forms use their own keys `goal_*` | 95% | answered |

Also found: the advisor (`planner_finder.py`) does not read the goal at all; its patch check uses the plan's steps. [95%]

## 4. Design
| Option | Fit | Conf. | Weight | Main doubt |
|---|---|---|---|---|
| A. Read allowed pages, guided paste for the rest | 8 | 92% | 7.4 | one extra copy/paste for players |
| B. Site fetches poe.ninja/Maxroll too | 9 | 30% | 2.7 | forbidden by both; could cost us the price data |
| C. Only a goal box for pobb.in/code | 5 | 97% | 4.9 | no guide support |

Decision: A. New module `web/goal_source.py`; `code_from_source` unchanged. [92%]

**Plan confidence:** 85% (forum threads: PoB links there were not seen live, only link targets in general).

## 5. Tasks
| ID | Task | Depends on | Risk | Batch | Conf. | Run | Status |
|---|---|---|---|---|---|---|---|
| T1 | Goal source resolver | - | low | B1 | 95% | Qwen 806d85f3 + orchestrator | done |
| T2 | `planner.clear_goal` | - | low | B1 | 95% | Qwen 806d85f3 | done |
| T3 | Routes, goal panel, docs | T1, T2 | low | B2 | 95% | Qwen G2 + orchestrator | done |

### T1 - Goal source resolver
- **Files:** new `src/poe2gp/web/goal_source.py`, new `tests/test_goal_source.py`
- **Do:** no FastAPI import. Contents:
```python
@dataclass(frozen=True)
class GoalCode:      # ready to import
    code: str
    url: str | None  # link shown next to the goal
    label: str       # "" or the page title, at most 200 characters

@dataclass(frozen=True)
class BuildLink:
    url: str
    text: str

class GoalNeedsChoice(Exception):   # .title: str, .choices: list[BuildLink]
class GoalNeedsPaste(Exception):    # .site: str, .link: str, .message: str, .links: list[BuildLink]

def resolve_goal(source: str, link: str, factory: Callable[[], Any]) -> GoalCode: ...
```
  `resolve_goal`, in this order (`text = source.strip()`; `ImportProblem`, `code_from_source`, `pobb_page_url`,
  `MAX_SOURCE_CHARS` come from `poe2gp.web.pob_import_routes`; `find_codes`, `pobb_links` from
  `poe2gp.research.pob`; `canonical_url`, `classify_kind` from `poe2gp.research.urls`):
  0. `text` empty and `clean_link(link)` valid: use that link as `text`. If `text` holds no code (`find_codes`), has whitespace, and
     `urls_in(text)` has exactly one entry: use that URL as `text` (a shared "title + link").
  1. Empty or longer than `MAX_SOURCE_CHARS`: call `code_from_source(text, factory)` (it raises the right message).
  2. `pobb_page_url(text)` is set: `code, url = code_from_source(text, factory)` -> `GoalCode(code, clean_link(link) or url, "")` (the player/guide link of the paste step wins).
  3. `find_codes(text)` is non-empty, or `text` is not a single link: `code, _ = code_from_source(text, factory)`;
     url = `clean_link(link)`, else the first entry of `urls_in(text)`, else None -> `GoalCode(code, url, "")`.
     Single link = no whitespace, and (starts with http:// or https://, or its host without a scheme is one of the hosts below).
     A missing scheme is completed with `https://`, and that completed URL is the one fetched, stored and shown.
  4. Single link, `canonical_url()` contains `youtube.com/watch?v=` and `classify_kind()` is "youtube", or host is
     `pathofexile.com`/`www.pathofexile.com` with path matching `^/forum/view-thread/\d+(/|$)`: read it with `factory()`
     (`fetch(url)`; always `close()` like `_code_from_source`; an exception or `status != "ok"` or empty text ->
     `ImportProblem("Could not read that page right now. Try again later, or paste the PoB code or pobb.in link from it.")`).
     `title = (getattr(doc, "title", None) or "").strip()[:200]`; `links = pobb_links(doc.text)`:
     - exactly 1 -> `code, url = code_from_source(links[0], factory)` -> `GoalCode(code, url, title)`
     - 2 or more -> `GoalNeedsChoice(title, choices)` (the template says "That page" when empty), at most 12, `text` from `link_context`
     - 0 -> `GoalNeedsPaste(site="", link=url, message="No pobb.in link was found on that page. Open the build, copy its Path of Building code or pobb.in link, and paste it below.", links=<other build links>)`
  5. Single link whose host is, or is a subdomain of, `poe.ninja`, `maxroll.gg`, `mobalytics.gg` or `moba.lol` (Mobalytics' short
     links): `GoalNeedsPaste(site="poe.ninja" | "Maxroll" | "Mobalytics", link=url, links=[], message=...)` WITHOUT any fetch. Message:
     `"{site} does not allow other sites to read its pages. Open the link, copy the Path of Building code or pobb.in link there, and paste it below."`
  6. Any other link: `ImportProblem("That site is not supported. Paste a pobb.in link, a YouTube video, a pathofexile.com forum thread or the PoB code.")`
  - Exceptions take keyword arguments and set them as attributes.
  - `urls_in(text) -> list[str]`: matches of `https?://[^\s<>"'\[\]()]+`, each stripped of trailing `.,;:!?*`, kept if `clean_link` accepts it, in order, no duplicates.
  - `clean_link(value) -> str | None`: strip; None if empty, longer than 2000, contains whitespace or control characters, not http/https,
    no host, has username/password, or `urlsplit` raises ValueError.
  - `link_context(text, url, n) -> str`: the line holding that paste id, without URLs and without leading/trailing ` -–—:|*#>[]()`;
    if nothing is left, the nearest earlier non-empty line treated the same way (at most 3 lines back); if still nothing, `f"Build {n}"`. Cut at 120 characters.
  - "Other build links" for step 4: entries of `urls_in(doc.text)` on the step 5 hosts, in order, no duplicates, at most 5, `text` = site name.
- **Edge cases / unchanged:** `pob_import_routes.py` is not edited. `poe.ninja.evil.com` and `notmaxroll.gg` are not step 5 hosts.
  A code pasted together with a poe.ninja link keeps the link. `getattr(doc, "title", None)` may be None or missing.
- **Test:** `uv run pytest -q tests/test_goal_source.py` -> pass. Codes for tests: build like `PAGE_CODE` in `tests/test_planner_routes.py`.
- **Acceptance criteria:**
  - [x] T1.1 WHEN a pobb.in link or a code is given THE SYSTEM SHALL return its code (and link) - `test_pobb_link_and_code`
  - [x] T1.2 WHEN a video or forum thread has one pobb link THE SYSTEM SHALL return that build labelled with the title - `test_page_with_one_link`
  - [x] T1.3 WHEN a page has several THE SYSTEM SHALL raise GoalNeedsChoice with context texts - `test_page_with_several_links`
  - [x] T1.4 WHEN a page has none THE SYSTEM SHALL raise GoalNeedsPaste listing its other build links - `test_page_without_links`
  - [x] T1.5 WHEN a poe.ninja, Maxroll or Mobalytics link is given THE SYSTEM SHALL raise GoalNeedsPaste and never call the factory - `test_manual_sites_are_never_fetched`
  - [x] T1.6 IF the link is of another site, a lookalike host or unreadable THEN THE SYSTEM SHALL raise ImportProblem - `test_unsupported_and_failed_links`
  - [x] T1.7 WHEN a code comes with a link THE SYSTEM SHALL keep a valid link and drop an invalid one - `test_code_keeps_source_link`
  - [x] T1.8 WHEN the text is a sentence with exactly one link, or only `link` is filled, THE SYSTEM SHALL use that link; trailing punctuation is dropped - `test_link_in_text`

### T2 - `planner.clear_goal`
- **Files:** `src/poe2gp/planner.py` (after `update_plan`), `tests/test_planner.py`
- **Do:**
```python
def clear_goal(conn: sqlite3.Connection, plan_id: int, user: _User) -> Plan:
    """Detach the goal build; its snapshot stays stored with role 'goal'."""
    _require_owner(conn, plan_id, user)
    with db.transaction(conn):
        conn.execute("UPDATE planner_plans SET goal_snapshot_id = NULL WHERE id = ?", (plan_id,))
        _touch(conn, plan_id)
    return get_plan(conn, plan_id)
```
- **Unchanged:** `goal_text` stays.
- **Acceptance criteria:**
  - [x] T2.1 WHEN the owner clears the goal THE SYSTEM SHALL detach it and keep the goal text; a non-owner is refused like in `update_plan` - `test_clear_goal`

### T3 - Routes, goal panel, docs
- **Files:** `src/poe2gp/web/planner_routes.py`, `src/poe2gp/templates/planner.html`, `src/poe2gp/static/planner.css`,
  `tests/test_planner_routes.py`, `docs/build-planner.md`
- **Do (routes, right after `planner_import`, same dependencies except `start`):**
  - `POST /l/{slug}/planner/{plan_id}/goal`, `source: str = Form("", max_length=250_000)`, `link: str = Form("", max_length=2000)`, `label: str = Form("", max_length=200)`:
    `_owned_plan`; echo = `{"goal_open": True, "goal_source": source[:2000], "goal_link": link}`; `_rate_limited(... "plannerimport", IMPORT_LIMIT)` -> 429;
    `_engine_ok` -> 503; `resolve_goal(source, link, factory)`:
    - `ImportProblem` -> `_fail(..., form=echo)`
    - `GoalNeedsChoice` -> `_plan_page(..., form={"goal_open": True, "goal_title": exc.title, "goal_choices": exc.choices})`, status 200
    - `GoalNeedsPaste` -> `_plan_page(..., form={"goal_open": True, "goal_link": exc.link, "goal_help": exc.message, "goal_links": exc.links})`, status 200
    then the budget: `_charge(conn, user, "plannereval", EVAL_LIMIT, 1)`, on False `_fail(..., LIMIT_MESSAGE, 429, form=echo)` (`_over_budget` cannot echo and stays unchanged); `planner.import_snapshot(conn, engine, plan.id, user, role="goal", code=goal.code, pob_url=goal.url, label=goal.label or label.strip(), source="pobb" if pobb_page_url(goal.url or "") else "code")`
    with the same `except` as `planner_import` (form=echo); redirect with notice `goal_saved`.
  - `POST /l/{slug}/planner/{plan_id}/goal/clear`: `_owned_plan`, `planner.clear_goal`, redirect with notice `goal_cleared`.
  - `NOTICES`: `"goal_saved": "Goal build saved. The page now compares your build with it."`, `"goal_cleared": "Goal build removed."`
  - No finder start and no step recalculation: neither uses the goal.
- **Do (template):**
  - Header: show the goal block when `plan.goal_text or goal`. For `goal`: its label if set, `goal_info.ascendancy or goal_info.class`, level and main skill
    (same pattern as the current build's line), and if `goal.pob_url` a link "Open the goal's source" (`safe_href`, new tab, visually-hidden note as today).
  - New `<details class="panel pl-manage" id="goal">` before "Plan settings", inside `can_edit`, `open` when `form.goal_open` or there is no goal. Summary "Goal build"; content in `<div class="pl-manage-body">` like Plan settings; `<a href="#goal">Goal</a>` in the `pl-jump` nav when `can_edit`.
    Form to `{{ plan_url }}/goal#goal` with csrf, textarea `source` (class `pl-mono`, required, maxlength 250000, echo `form.goal_source`), label
    "pobb.in link, guide video, forum thread, player page or PoB code", hidden `link` when `form.goal_link` is set, button "Set goal".
  - With `form.goal_help`: above the textarea the message as `pl-alert pl-alert-warn` `role="status"`, a link to `form.goal_link` (safe_href, new tab), and `form.goal_links` as a list.
  - With `form.goal_choices`: "<title> has several builds. Which one is your goal?" and per choice a small form (csrf, hidden `source` = its url, hidden `label` = `form.goal_title`, button "Use this build") with its text and link.
  - With a goal: a form to `/goal/clear` with button "Remove goal build".
  - CSS only if needed, for the choice list; must work at 380 px width (orchestrator checks with a headless Firefox screenshot).
- **Do (docs):** `docs/build-planner.md`: short section on the goal panel and which sites are read or need a paste.
- **Unchanged:** the import form still echoes `form.source`; the goal panel never sets it.
- **Test:** `uv run pytest -q tests/test_planner_routes.py` -> pass. Extend `FakeFetcher`/`Doc` with an optional title instead of changing existing behavior.
- **Acceptance criteria:**
  - [x] T3.1 WHEN the owner posts a code or pobb link THE SYSTEM SHALL store it as goal and show the comparison - `test_goal_from_code_and_link`
  - [x] T3.2 WHEN a video has several builds THE SYSTEM SHALL list them, and choosing one stores it - `test_goal_choice`
  - [x] T3.3 WHEN a poe.ninja link is posted THE SYSTEM SHALL show the paste step without fetching, and the code pasted next keeps that link - `test_goal_player_link_paste_step`
  - [x] T3.4 WHEN the goal is removed THE SYSTEM SHALL drop the comparison and keep the goal text - `test_goal_clear`
  - [x] T3.5 IF a non-owner posts, or CSRF is missing, THEN THE SYSTEM SHALL answer 403 - add both URLs to the two existing 403 URL lists
  - [x] T3.6 IF the engine is missing, input is bad or limits are hit THEN THE SYSTEM SHALL answer 503/400/429, store nothing and echo the input in the goal panel only (over-long fields give FastAPI's 422, as in the import form) - `test_goal_errors`

## 6. Open questions / decisions
- [x] Approved by the user 2026-12-23: poe.ninja, Maxroll and Mobalytics links need a copy/paste (differs from what was proposed in chat on 2026-12-23).
- [x] Not reading poe.ninja characters is a policy choice, not a technical limit: T36 can render their pages. Not tested on purpose.
- [ ] Separate topic: existing research code reads Maxroll guides (`gear.py`) and poe.ninja build pages (T36) against the same rules.

## 7. Challenge log
**Self-challenge:** weakest assumption = pages contain pobb.in links: only 2 of 10 videos did, so the paste step is the common path and must be good.
Simpler alternative = option C; rejected, the link/paste guidance costs little more. Shared text around a link was not handled -> step 0 added.

**Qwen** (session e9811723-325a-406f-99a9-f77bdb5dd842), verdict NEEDS CHANGES:
| # | Objection | Severity | Conf. | Decision and why |
|---|---|---|---|---|
| 1 | Title may be None | major | 92% | accepted: fallback pinned |
| 2 | Budget 429 cannot echo | major | 90% | accepted: `_charge` + `_fail(form=echo)` |
| 3 | No URL extraction rule / imports | major | 85% | accepted: `urls_in`, imports named |
| 4 | Scheme-less link: which URL is stored | major | 85% | accepted: completed URL |
| 5 | Empty source with link | minor | 88% | accepted: step 0 |
| 6 | Chosen build loses the title | minor | 85% | accepted: hidden `label` |
| 7 | Import values, wrapper, nav open | minor | 80% | accepted: written out |
| 8 | Two fetches, not one | minor | 85% | accepted |
| 9 | poe.ninja is readable for us; test it | minor | 72% | rejected: policy (see 6), no test against their rules |
| 10 | 422 not mentioned | minor | 70% | accepted |

## 8. Review log
- baseline at BASE fe8e1ea: all green (hygiene, syntax, format, lint, test; no typecheck)


| Round | Slice | Verdict | Key findings | Resolution |
|---|---|---|---|---|
| 1 | S1 resolver + tests | CHANGES_REQUESTED | `/../` in a forum link got past robots.txt; 6 minor | all fixed, page URLs rebuilt from ids |
| 1 | S2 routes, panel, docs | APPROVE | 5 minor (vacuous tests, button names, "That page" as label) | all fixed |
| 2 | S1 delta | CHANGES_REQUESTED | quadratic regex added by the fix | plain string check + timing test |
| 3 | S1 delta | APPROVE | none; 200k inputs take at most 0.05 s | - |

## 9. Outcome
Goal build panel on the plan page as designed (option A). Live check 2026-12-23: 2 videos gave a goal, 2 videos listed their other
build links, a forum thread was read (no PoB link in it), a poe.ninja link asked for a paste without a fetch. Panel checked in headless
Firefox at 1100 px (all states) and 380 px (choice list, before the last layout change).
Uncertain: a forum thread that does contain a pobb.in link was only tested with fakes.

### Follow-ups
- Listed other build links show only the site name, not the video's wording next to them (max. 5).
- Advisor does not aim at the goal build. Loadout choice inside one PoB.
- Existing research reads Maxroll guides and poe.ninja build pages against those sites' rules: user to decide.
