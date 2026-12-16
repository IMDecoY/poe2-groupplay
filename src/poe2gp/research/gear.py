"""Gear stage: public PoBs and build guides per build, decoded and matched, then aggregated.

For the best-scored builds of a league this finds pobb.in paste links (in sources already stored
for the build and through web search), fetches the allowed `https://pobb.in/<id>` HTML page,
decodes the embedded PoB code offline (`research.pob`) and keeps the PoBs that really are that
build (ascendancy, main skill, league patch). A matched PoB is an independent source: it gets a
`sources` row (kind 'pob') and a claim on the build. Uniques and rares of matched PoBs become
`build_items` (with the actual rolls), gem groups become `build_skills`. Maxroll guide pages found
by the same search go through the normal document handling (LLM extraction), and pobb.in links
inside them are followed.

Existing rows are only ever updated in place or added to: `character_gear` references
`build_items`, so nothing here deletes or recreates a row.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from poe2gp import db, kb
from poe2gp.research import plan as plan_mod
from poe2gp.research import pob as pob_mod
from poe2gp.research.extract import verify_quote
from poe2gp.research.pob import PobBuild, PobError, find_codes, pobb_links
from poe2gp.research.score import parse_ts, rescore_league, to_iso
from poe2gp.research.types import FetchedDoc, SearchResult
from poe2gp.research.urls import canonical_url

if TYPE_CHECKING:
    from poe2gp.config import Settings
    from poe2gp.research.pipeline import Deps, _Run

logger = logging.getLogger(__name__)

STAGE = "gear"
RECHECK_AFTER = timedelta(hours=24)
MATCH_TARGET = 3  # stop looking for more PoBs of a build once this many matched
POB_FETCHES_PER_BUILD = 5
POB_FETCHES_MAX = 10  # adaptive cap: keep fetching past POB_FETCHES_PER_BUILD only until a match
GUIDES_PER_BUILD = 1
SEARCH_LIMIT = 10
MAX_SKILLS_PER_BUILD = 12
# Targeted pobb.in queries "<ascendancy> <role>" (T34): search keyword per build role.
ROLE_KEYWORDS: dict[str, str] = {
    "aurabot": "aurabot",
    "banner": "banner",
    "culler": "culler",
    "curse": "curse bot",
    "carry": "carry",
    "support": "support",
}
ROLE_QUERIES_MAX = 12  # per pass; further capped by the pass's fetch budget
_VERSION = re.compile(r"(\d+)\.(\d+)")
_POBB_PAGE = re.compile(r"^https://pobb\.in/[A-Za-z0-9_-]{4,40}$")
_ITEM_RARITIES = ("unique", "rare")


@dataclass
class GearSummary:
    """What a gear pass did (also stored in the run's stats under 'gear')."""

    builds: int = 0
    fetched: int = 0
    pobs_seen: int = 0
    pobs_matched: int = 0
    guides: int = 0
    items: int = 0
    skills: int = 0
    queries: int = 0
    budget_exhausted: bool = False
    # builds whose reference PoB ("character view") was first set / replaced in this pass
    ref_new_ids: list[int] = field(default_factory=list)
    ref_updated_ids: list[int] = field(default_factory=list)
    stopped: str | None = None
    run_id: int | None = None
    status: str = "done"

    def as_stats(self) -> dict[str, Any]:
        return {
            k: getattr(self, k)
            for k in (
                "builds",
                "fetched",
                "pobs_seen",
                "pobs_matched",
                "guides",
                "items",
                "skills",
                "queries",
                "budget_exhausted",
                "ref_new_ids",
                "ref_updated_ids",
            )
        }


@dataclass
class _Pob:
    """One fetched pobb.in page."""

    url: str
    source_id: int | None
    title: str
    text: str
    build: PobBuild | None  # None: unreadable / undecodable


@dataclass
class _Matched:
    pob: _Pob
    version_unverified: bool


class _BudgetOver(Exception):
    """The pass's fetch budget is spent."""


# --- matching ----------------------------------------------------------------------------


def major_minor(value: str | None) -> tuple[int, int] | None:
    """(major, minor) of a patch/game-version string ("0.2", "0.2.1", "v0.3.0b"), else None.

    Chinese sources write patch 0.5.5 as "0.55" (流放之路降临0.55 = the global 0.5.5 Forbidden Rites
    patch, researched 2026-12-09), so a two-digit minor is read as minor + patch digit: "0.55" →
    (0, 5). GGG's own versions never have two-digit minors (0.1.0 … 0.5.5, 1.0.0). Matching stays
    at major.minor: 0.5.5 had no class balance changes, so 0.5.0 builds still apply to Forbidden
    Rites."""
    m = _VERSION.search(value or "")
    if not m:
        return None
    minor = m.group(2)
    return (int(m.group(1)), int(minor[0]) if len(minor) == 2 else int(minor))


def _norm(value: str | None) -> str:
    return kb.normalize_name(value or "")


def item_priority(n_seen: int, pob_count: int) -> str:
    """ "core" only with >= 2 matched PoBs and the item seen in at least half of them (T33 Q2).

    A single-PoB build must not have all items core, so with pob_count < 2 nothing is core.
    """
    if pob_count >= 2 and n_seen * 2 >= pob_count:
        return "core"
    return "optional"


def tidy_single_pob_priorities(conn: sqlite3.Connection) -> int:
    """Demote PoB-derived 'core' items of builds with fewer than 2 matched PoBs to 'optional'.

    A single-PoB build must not have all items core (T33 Q2); guide-derived items (source !=
    'pob') keep whatever priority they have. Idempotent. Returns the number of rows changed.
    """
    changed = conn.execute(
        "UPDATE build_items SET priority = 'optional' "
        "WHERE source = 'pob' AND priority = 'core' AND build_id IN ("
        "SELECT id FROM builds WHERE pob_count < 2 OR pob_count IS NULL)"
    ).rowcount
    if changed:
        logger.info("tidy_single_pob_priorities: %d item(s) demoted to optional", changed)
    return changed


AURA_GEMS = frozenset(
    {
        "alchemist's boon",
        "blasphemy",
        "discipline",
        "fulmination",
        "heart of ice",
        "impurity",
        "malice",
        "overwhelming presence",
        "purity of fire",
        "purity of ice",
        "purity of lightning",
        "transience",
        "warmth",
        "withering presence",
    }
)
CURSE_GEMS = frozenset(
    {
        "conductivity",
        "despair",
        "elemental weakness",
        "enfeeble",
        "flammability",
        "hypothermia",
        "temporal chains",
        "vulnerability",
        "blasphemy",
    }
)
BANNER_GEMS = frozenset({"defiance banner", "dread banner", "war banner", "ezomyte standard"})
GENERIC_SKILLS: dict[str, frozenset[str]] = {
    "banner": BANNER_GEMS,
    "banners": BANNER_GEMS,
    "banner skills": BANNER_GEMS,
}
GENERIC_SEARCH_TERMS: dict[str, tuple[str, ...]] = {
    "banner": ("War Banner", "Defiance Banner", "Dread Banner"),
    "banners": ("War Banner", "Defiance Banner", "Dread Banner"),
    "banner skills": ("War Banner", "Defiance Banner", "Dread Banner"),
}
CULL_GEM_PARTS = ("culling strike", "cull the weak")
CULL_ITEMS_MIN = 2
# Signal gems under their normalised names (usable_skill compares normalised)
_NORMED_SIGNAL_GEMS = frozenset({_norm(g) for g in AURA_GEMS | CURSE_GEMS | BANNER_GEMS})


def _role_signals(pob: PobBuild) -> dict[str, bool]:
    """Which support-role signals the PoB's enabled gems / items carry."""
    gems = {g.lower() for g in pob.gem_names()}
    rarity_items = sum(
        1 for it in pob.items if any("rarity of items" in m.lower() for m in it.explicits)
    )
    return {
        "aurabot": len(gems & (AURA_GEMS | BANNER_GEMS)) >= 2,
        "curse": bool(gems & CURSE_GEMS),
        "banner": bool(gems & BANNER_GEMS),
        "culler": any(part in g for g in gems for part in CULL_GEM_PARTS)
        or rarity_items >= CULL_ITEMS_MIN,
    }


SUPPORT_ROLES: frozenset[str] = frozenset({"aurabot", "curse", "banner", "culler", "support"})


def usable_skill(role: str | None, main: str | None) -> str | None:
    """Return `main` if it is usable for a support-role build, else None.

    For support roles (aurabot/curse/banner/culler/support): keep `main` only when
    _norm(main) is in AURA_GEMS|CURSE_GEMS|BANNER_GEMS, contains a CULL_GEM_PARTS part,
    or is a GENERIC_SKILLS key. For other roles: return main unchanged.
    """
    role = (role or "").strip().lower()
    if role not in SUPPORT_ROLES:
        return main
    if main is None:
        return None
    n = _norm(main)
    if n in _NORMED_SIGNAL_GEMS:
        return main
    if any(part in n for part in CULL_GEM_PARTS):
        return main
    if n in GENERIC_SKILLS:
        return main
    return None


# Blasphemy is a support-enabler, not a defining aura/curse: it never counts toward the
# strong aurabot (>= 3) or strong curse (>= 2) threshold.
_STRONG_AURAS = (AURA_GEMS | BANNER_GEMS) - {"blasphemy"}
_STRONG_CURSES = CURSE_GEMS - {"blasphemy"}


def _strong_role_signal(role: str | None, pob: PobBuild) -> bool:
    """True when the PoB carries a STRONG signal for the role (F1-D2).

    aurabot: >= 3 aura/banner gems (Blasphemy excluded); curse: >= 2 curse gems (Blasphemy
    excluded); banner: >= 2 banner gems; culler: cull gem AND >= 2 rarity items; support:
    any of the above.
    """
    role = (role or "").strip().lower()
    if role not in SUPPORT_ROLES:
        return True
    gems = {g.lower() for g in pob.gem_names()}
    rarity_items = sum(
        1 for it in pob.items if any("rarity of items" in m.lower() for m in it.explicits)
    )
    if role == "aurabot":
        return len(gems & _STRONG_AURAS) >= 3
    if role == "curse":
        return len(gems & _STRONG_CURSES) >= 2
    if role == "banner":
        return len(gems & BANNER_GEMS) >= 2
    if role == "culler":
        has_cull_gem = any(part in g for g in gems for part in CULL_GEM_PARTS)
        return has_cull_gem and rarity_items >= CULL_ITEMS_MIN
    # support: any of the above
    return (
        len(gems & _STRONG_AURAS) >= 3
        or len(gems & _STRONG_CURSES) >= 2
        or len(gems & BANNER_GEMS) >= 2
        or (
            any(part in g for g in gems for part in CULL_GEM_PARTS)
            and rarity_items >= CULL_ITEMS_MIN
        )
    )


def _role_mismatch(role: str | None, pob: PobBuild) -> str | None:
    """Reason text when a support role has no signal in the PoB; None when fine or no check."""
    role = (role or "").strip().lower()
    if role not in ("aurabot", "curse", "banner", "culler", "support"):
        return None
    signals = _role_signals(pob)
    if role == "support":
        if any(signals.values()):
            return None
        return "role 'support' but the PoB has no aura, curse, banner or cull signal"
    if signals[role]:
        return None
    return f"role {role!r} but the PoB has no matching {role} signal"


def match_pob(
    build: dict[str, Any], main_skill: str | None, pob: PobBuild, league_patch: str | None
) -> tuple[bool, str, bool]:
    """(matches, reason, version_unverified) of a decoded PoB for a build of a league.

    Same ascendancy (or, when the build has none, the same class); the build has a text-sourced
    main skill and it is in an enabled gem group; support roles need a role signal in the PoB
    (aurabot: 2+ auras, curse, banner, culler); the PoB's game version equals the league patch's
    major.minor. An unknown version on either side is accepted but flagged (third element).
    """
    if build.get("ascendancy"):
        if _norm(pob.ascendancy) != _norm(build["ascendancy"]):
            return False, f"ascendancy {pob.ascendancy!r} != {build['ascendancy']!r}", False
    elif build.get("class_name"):
        if _norm(pob.class_name) != _norm(build["class_name"]):
            return False, f"class {pob.class_name!r} != {build['class_name']!r}", False
    else:
        return False, "build has neither ascendancy nor class", False
    role = (build.get("role") or "").strip().lower()
    skill = usable_skill(role, main_skill)
    if skill is None and role in SUPPORT_ROLES:
        # Support role with no usable skill: skip the skill check but require strong role signal
        if not _strong_role_signal(role, pob):
            return False, f"role {role!r} but the PoB has no strong {role} signal", False
    elif skill is None:
        # Non-support role with no usable skill
        return False, "no text-sourced main skill", False
    else:
        pob_gems = {_norm(g) for g in pob.gem_names()}
        generic = GENERIC_SKILLS.get(_norm(skill))
        if generic is not None:
            if not (pob_gems & generic):
                return (
                    False,
                    f"main skill {skill!r} (any of: {', '.join(sorted(generic))}) "
                    "not in the PoB's gems",
                    False,
                )
        elif _norm(skill) not in pob_gems:
            return False, f"main skill {skill!r} not in the PoB's gems", False
        role_reason = _role_mismatch(build.get("role"), pob)
        if role_reason:
            return False, role_reason, False
    want, have = major_minor(league_patch), major_minor(pob.game_version)
    if want is not None and have is not None and want != have:
        return False, f"game version {pob.game_version} != league patch {league_patch}", False
    return True, "ok", want is None or have is None


def main_skill_of(conn: sqlite3.Connection, build_id: int) -> str | None:
    """The build's main skill: its first text/import skill (the merge puts the main skill first).

    Skills the gear pass copied from PoBs (origin 'pob') never count, or a wrong PoB would pull in
    more wrong PoBs.
    """
    row = conn.execute(
        "SELECT skill_name FROM build_skills WHERE build_id = ? AND origin IN ('text', 'import') "
        "ORDER BY id LIMIT 1",
        (build_id,),
    ).fetchone()
    return str(row["skill_name"]) if row else None


# --- the pass ----------------------------------------------------------------------------


def gear_pass(
    run: _Run, build_ids: Sequence[int] | None = None, *, force: bool = False
) -> GearSummary:
    """Gear stage of a research run (see module docstring). Never raises for budget reasons;
    a cancel request propagates as the pipeline's `_Stop("cancelled")`."""
    return _GearPass(run, build_ids, force=force).execute()


class _GearPass:
    def __init__(self, run: _Run, build_ids: Sequence[int] | None, *, force: bool) -> None:
        self.run = run
        self.conn = run.conn
        self.settings = run.settings
        self.league = run.league
        self.league_id = int(run.league["id"])
        self.build_ids = list(build_ids) if build_ids else None
        self.force = force or bool(self.build_ids)
        self.summary = GearSummary(run_id=run.run_id)
        self.budget = max(0, int(self.settings.research_gear_fetches))
        self._pobs: dict[str, _Pob] = {}
        self._role_links: dict[tuple[str, str], list[str]] = {}  # (ascendancy, role) -> pobb links
        self._guides: dict[str, FetchedDoc | None] = {}

    # -- entry --

    def execute(self) -> GearSummary:
        run = self.run
        limit = max(0, int(self.settings.research_gear_builds))
        if limit <= 0 or self.budget <= 0:
            run.event(STAGE, "gear stage off (no builds or fetch budget configured)")
            return self.summary
        builds = self._candidates(limit)
        if not builds:
            run.event(STAGE, "no builds due for a gear check")
            return self.summary
        run.event(
            STAGE,
            f"checking {len(builds)} builds (fetch budget {self.budget}, "
            f"patch {self.league['patch'] or 'unknown'})",
        )
        try:
            # builds without a text main skill are skipped by _build (except support roles,
            # which search by role keyword and need strong PoB signals to match)
            def _has_main_or_support(b: dict[str, Any]) -> bool:
                return bool(main_skill_of(self.conn, b["id"])) or (
                    (b.get("role") or "").strip().lower() in SUPPORT_ROLES
                )

            self._role_search([b for b in builds if _has_main_or_support(b)])
            for build in builds:
                run.check_cancel()
                run.heartbeat()
                try:
                    self._build(build)
                except _BudgetOver:
                    self.summary.budget_exhausted = True
                    break
        finally:
            run.stats["gear"] = self.summary.as_stats()
            run.save_stats()
        s = self.summary
        run.event(
            STAGE,
            f"{s.builds} builds checked: {s.pobs_seen} PoB pages ({s.pobs_matched} matched), "
            f"{s.guides} guides, {s.items} items and {s.skills} skills added/updated, "
            f"{s.fetched} fetches"
            + (" (fetch budget reached; remaining builds next pass)" if s.budget_exhausted else ""),
        )
        return self.summary

    # -- candidates --

    def _candidates(self, limit: int) -> list[dict[str, Any]]:
        conn = self.conn
        if self.build_ids is not None:
            marks = ",".join("?" * len(self.build_ids))
            rows = conn.execute(
                f"SELECT * FROM builds WHERE league_id = ? AND id IN ({marks}) "
                "AND status != 'rejected' ORDER BY confidence DESC, group_score DESC, id",
                (self.league_id, *self.build_ids),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM builds WHERE league_id = ? AND status IN ('active','carried-over') "
                "ORDER BY confidence DESC, group_score DESC, id",
                (self.league_id,),
            ).fetchall()
        due: list[dict[str, Any]] = []
        for r in rows:
            build = dict(r)
            if build["locked"]:
                logger.debug("gear: build %d is locked, skipped", build["id"])
                continue
            if not (build["ascendancy"] or build["class_name"]):
                continue
            if not self.force:
                checked = parse_ts(build["gear_checked_at"])
                if checked is not None and self.run.now - checked < RECHECK_AFTER:
                    continue
            due.append(build)
            if len(due) >= limit:
                break
        return due

    # -- one build --

    def _build(self, build: dict[str, Any]) -> None:
        run = self.run
        self.summary.builds += 1
        main = main_skill_of(self.conn, build["id"])
        role = (build.get("role") or "").strip().lower()
        skill = usable_skill(role, main)
        if skill is None and role not in SUPPORT_ROLES:
            # Non-support role with no text-sourced main skill: no PoB can match (spec D3)
            run.event(STAGE, f"{build['name']}: no text-sourced main skill, skipped")
            self._mark_checked(build["id"], False)
            return
        # For support roles with skill None we proceed (match_pob will check strong signals);
        # _search then queries by role keyword instead of the unusable damage skill
        main_for_match = skill
        links = self._stored_links(build)
        guide_urls: list[str] = []
        self._search(build, main_for_match, links, guide_urls)
        links.extend(self._role_links_for(build))
        interrupted = False
        matched: list[_Matched] = []
        try:
            for url in guide_urls[:GUIDES_PER_BUILD]:
                links.extend(self._guide(url))
            fetched = 0
            for link in dict.fromkeys(links):
                if len(matched) >= MATCH_TARGET or fetched >= POB_FETCHES_MAX:
                    break
                # adaptive cap: past POB_FETCHES_PER_BUILD only while nothing has matched yet
                if matched and fetched >= POB_FETCHES_PER_BUILD:
                    break
                known = link in self._pobs
                pob = self._pob(link)
                fetched += 0 if known else 1
                if pob is None or pob.build is None:
                    continue
                ok, reason, unverified = match_pob(
                    build, main_for_match, pob.build, self.league["patch"]
                )
                if not ok:
                    run.event(STAGE, f"{build['name']}: {link} skipped ({reason})")
                    continue
                if all(m.pob.url != pob.url for m in matched):
                    matched.append(_Matched(pob, unverified))
        except _BudgetOver:
            interrupted = True
            self.summary.budget_exhausted = True
        if matched:
            self._apply(build, matched)
        # a build cut short by the budget is retried by the next pass
        self._mark_checked(build["id"], interrupted)
        run.event(
            STAGE,
            f"{build['name']}: {len(matched)} matching PoBs of {len(set(links))} links"
            + (" (budget reached)" if interrupted else ""),
        )
        if interrupted:
            raise _BudgetOver

    def _stored_links(self, build: dict[str, Any]) -> list[str]:
        """pobb.in links of the build's own pob_url and of the stored texts of its sources."""
        links: list[str] = []
        if build["pob_url"]:
            links += pobb_links(build["pob_url"])
        rows = self.conn.execute(
            "SELECT s.text_excerpt FROM claims c JOIN sources s ON s.id = c.source_id "
            "WHERE c.entity_type = 'build' AND c.entity_id = ? AND s.kind != 'pob' "
            "AND s.text_excerpt IS NOT NULL ORDER BY c.id",
            (build["id"],),
        ).fetchall()
        for r in rows:
            links += pobb_links(r["text_excerpt"])
        return list(dict.fromkeys(links))

    def _search(
        self, build: dict[str, Any], main: str | None, links: list[str], guide_urls: list[str]
    ) -> None:
        source = self.run.deps.search.get(plan_mod.GENERAL)
        if source is None:
            return
        asc_or_class = build["ascendancy"] or build["class_name"] or ""
        role = (build.get("role") or "").strip().lower()
        if main is None and role in SUPPORT_ROLES:
            # Support build with no usable skill: search by role keyword (F1-D3); curse bots
            # get a second query naming their defining gems (Blasphemy + Whispers of Doom)
            pobb_queries = [f"site:pobb.in {asc_or_class} {ROLE_KEYWORDS.get(role, role)}"]
            if role == "curse":
                pobb_queries.append(f"site:pobb.in {asc_or_class} Blasphemy Whispers of Doom")
        else:
            parts = [p for p in (asc_or_class, main) if p]
            key = _norm(main) if main else ""
            if key in GENERIC_SEARCH_TERMS:
                pobb_queries = [
                    f"site:pobb.in {asc_or_class} {t}".replace("  ", " ")
                    for t in GENERIC_SEARCH_TERMS[key]
                ]
            else:
                pobb_queries = [f"site:pobb.in {' '.join(parts)}"]
        # maxroll query: use role keyword for support-role builds without a skill
        if main is None and role in SUPPORT_ROLES:
            maxroll_query = (
                f"site:maxroll.gg poe2 build guide {asc_or_class} {ROLE_KEYWORDS.get(role, role)}"
            )
        else:
            parts_for_maxroll = [p for p in (asc_or_class, main) if p]
            maxroll_query = (
                f"site:maxroll.gg poe2 build guide {' '.join(reversed(parts_for_maxroll))}"
            )
        queries = [
            *pobb_queries,
            maxroll_query,
        ]
        # Recent PoBs first: search engines rank old popular PoBs first, so each pobb.in query
        # also runs with a time range ("month" for a current league, else "year") and its links
        # are collected before the unfiltered ones. The maxroll query stays unfiltered.
        time_range = "month" if self.league["status"] == "current" else "year"
        for query in queries:
            self.run.check_cancel()
            ranges = [None] if not query.startswith("site:pobb.in") else [time_range, None]
            for tr in ranges:
                self.summary.queries += 1
                try:
                    hits: list[SearchResult] = source.search(
                        query, limit=SEARCH_LIMIT, time_range=tr
                    )
                except Exception as exc:  # noqa: BLE001 - one dead search must not end the stage
                    self.run.error(STAGE, f"search {query!r} failed: {type(exc).__name__}: {exc}")
                    continue
                for hit in hits:
                    found = pobb_links(hit.url) + pobb_links(hit.snippet or "")
                    links.extend(found)
                    if _is_maxroll_guide(hit.url):
                        guide_urls.append(canonical_url(hit.url))
        links[:] = list(dict.fromkeys(links))
        guide_urls[:] = list(dict.fromkeys(guide_urls))

    def _role_search(self, builds: Sequence[dict[str, Any]]) -> None:
        """ "site:pobb.in <ascendancy> <role> poe2" for the ascendancies of the builds due, so
        builds get PoBs more often. Only collects pobb.in links; matching (version, ascendancy,
        main skill) stays in `match_pob`. Capped by ROLE_QUERIES_MAX and the fetch budget."""
        source = self.run.deps.search.get(plan_mod.GENERAL)
        if source is None:
            return
        pairs: list[tuple[str, str]] = []
        # the roles the due builds actually play come first, then the other roles
        for build in builds:
            asc = build["ascendancy"]
            if asc and build["role"] in ROLE_KEYWORDS and (asc, build["role"]) not in pairs:
                pairs.append((asc, build["role"]))
        for build in builds:
            asc = build["ascendancy"]
            for role in ROLE_KEYWORDS:
                if asc and (asc, role) not in pairs:
                    pairs.append((asc, role))
        for asc, role in pairs[: min(ROLE_QUERIES_MAX, self.budget)]:
            self.run.check_cancel()
            query = f"site:pobb.in {asc} {ROLE_KEYWORDS[role]} poe2"
            self.summary.queries += 1
            try:
                hits: list[SearchResult] = source.search(query, limit=SEARCH_LIMIT)
            except Exception as exc:  # noqa: BLE001 - one dead search must not end the stage
                self.run.error(STAGE, f"search {query!r} failed: {type(exc).__name__}: {exc}")
                continue
            found: list[str] = []
            for hit in hits:
                found += pobb_links(hit.url) + pobb_links(hit.snippet or "")
            self._role_links[(asc, role)] = list(dict.fromkeys(found))

    def _role_links_for(self, build: dict[str, Any]) -> list[str]:
        asc = build["ascendancy"]
        if not asc:
            return []
        own = build["role"]
        order = [own, *(r for r in ROLE_KEYWORDS if r != own)]
        out: list[str] = []
        for role in order:
            out += self._role_links.get((asc, role), [])
        return list(dict.fromkeys(out))

    # -- fetching --

    def _take_budget(self) -> None:
        if self.summary.fetched >= self.budget:
            raise _BudgetOver
        self.summary.fetched += 1

    def _fetch(self, url: str) -> FetchedDoc | None:
        from poe2gp.research import pipeline

        self.run.check_cancel()
        self._take_budget()
        return pipeline._fetch(self.run, url, None)

    def _pob(self, link: str) -> _Pob | None:
        """Fetch (once per pass), record and decode one pobb.in page; None when not usable."""
        if link in self._pobs:
            return self._pobs[link]
        if not _POBB_PAGE.match(link):  # never /raw, /json, /xml, /api, /pob ...
            return None
        doc = self._fetch(link)
        if doc is None:
            return None
        self.summary.pobs_seen += 1
        if doc.status != "ok" or not doc.text.strip():
            from poe2gp.research import pipeline

            pipeline._note_fetch_problem(self.run, doc)  # blocked/robots: logged, never recorded
            return None
        title = " ".join((doc.title or "").split())
        build: PobBuild | None = None
        for code in find_codes(doc.text):
            try:
                build = pob_mod.decode(code)
                break
            except PobError as exc:
                logger.info("gear: %s: undecodable PoB code: %s", link, exc)
        source_id = kb.upsert_source(
            self.conn,
            url=doc.url or link,
            kind="pob",
            title=title or None,
            fetched_at=self.run.now_iso,
            content_hash=doc.content_hash if doc.status == "ok" else None,
            status=doc.status,
            text_excerpt=doc.text,
        )
        pob = _Pob(
            url=doc.url or link, source_id=source_id, title=title, text=doc.text, build=build
        )
        self._pobs[link] = pob
        if build is None:
            self.run.event(STAGE, f"{link}: no decodable PoB code")
        return pob

    def _guide(self, url: str) -> list[str]:
        """A Maxroll build guide through the normal document handling; returns its pobb links."""
        from poe2gp.research import pipeline

        if url in self._guides:
            doc = self._guides[url]
            return pobb_links(doc.text) if doc is not None else []
        doc = self._fetch(url)
        self._guides[url] = doc
        if doc is None:
            return []
        self.summary.guides += 1
        pipeline._note_fetch_problem(self.run, doc)
        if doc.status not in ("ok", "snippet") or not doc.text.strip():
            return []
        hit = SearchResult(
            url=url, title=doc.title or "", snippet="", published_at=None, kind="guide",
            engine="gear",
        )  # fmt: skip
        if self.run.deps.llm is not None and self.run.llm_allowed():
            try:
                pipeline._handle_document(self.run, doc, hit)
            except pipeline._Stop as stop:
                if stop.status == "cancelled":
                    raise
                self.run.event(STAGE, f"guide extraction stopped: {stop.status}")
        else:
            pipeline._record_source(self.run, doc, hit, None)
        return pobb_links(doc.text)

    # -- aggregation --

    def _mark_checked(self, build_id: int, interrupted: bool) -> None:
        if interrupted:
            return
        self.conn.execute(
            "UPDATE builds SET gear_checked_at = ? WHERE id = ?", (self.run.now_iso, build_id)
        )

    def _apply(self, build: dict[str, Any], matched: list[_Matched]) -> None:
        with db.transaction(self.conn):
            for m in matched:
                self._claim(build["id"], m)
            self._update_items(build["id"], matched)
            self._update_skills(build["id"], matched)
            self._update_ref_pob(build["id"], matched)
            self._update_build(build, matched)
        self.summary.pobs_matched += len(matched)

    def _claim(self, build_id: int, m: _Matched) -> None:
        pob = m.pob
        assert pob.build is not None and pob.source_id is not None
        full = f"{pob.title}\n{pob.text}"
        quote = pob.title
        verified = verify_quote(quote, full) if quote else 0.0
        if verified < 1.0:
            # a very short title is not a countable quote: extend it with the next line
            lines = [ln.strip() for ln in pob.text.splitlines()[1:] if ln.strip()]
            if lines:
                longer = f"{pob.title} {lines[0]}"
                if verify_quote(longer, full) > verified:
                    quote, verified = longer, 1.0
        dup = self.conn.execute(
            "SELECT 1 FROM claims WHERE source_id = ? AND entity_type = 'build' "
            "AND entity_id = ? AND json_extract(data_json, '$.pob') IS NOT NULL",
            (pob.source_id, build_id),
        ).fetchone()
        if dup is not None:
            return
        data = {
            "pob": {
                "url": pob.url,
                "game_version": pob.build.game_version,
                "league_patch": self.league["patch"],
                "version_unverified": m.version_unverified,
                "level": pob.build.level,
                "items": sorted(_item_keys(pob.build)),
            }
        }
        kb.add_claim(
            self.conn,
            source_id=pob.source_id,
            league_id=self.league_id,
            entity_type="build",
            entity_id=build_id,
            quote=quote or None,
            quote_verified=verified,
            data=data,
            run_id=self.run.run_id,
        )

    def _stored_pobs(self, build_id: int) -> dict[int, set[str]]:
        """source id -> normalized item names, for every PoB claim of the build."""
        out: dict[int, set[str]] = {}
        for r in self.conn.execute(
            "SELECT c.source_id, c.data_json FROM claims c JOIN sources s ON s.id = c.source_id "
            "WHERE c.entity_type = 'build' AND c.entity_id = ? AND s.kind = 'pob'",
            (build_id,),
        ):
            try:
                pob = json.loads(r["data_json"] or "{}").get("pob")
            except ValueError:
                continue
            if isinstance(pob, dict):
                out.setdefault(int(r["source_id"]), set()).update(pob.get("items") or [])
        return out

    def _update_items(self, build_id: int, matched: list[_Matched]) -> None:
        stored = self._stored_pobs(build_id)
        pob_count = len(stored)
        seen: dict[str, int] = {}
        for names in stored.values():
            for n in names:
                seen[n] = seen.get(n, 0) + 1
        existing = {
            _norm(r["item_name"]): r
            for r in self.conn.execute("SELECT * FROM build_items WHERE build_id = ?", (build_id,))
        }
        # first matched PoB that carries an item supplies its slot, base and rolls
        details: dict[str, Any] = {}
        for m in matched:
            assert m.pob.build is not None
            for item in m.pob.build.items:
                key = _item_key(item)
                if key and key not in details:
                    details[key] = item
        changed = 0
        for key, item in details.items():
            n_seen = seen.get(key, 0)
            priority = item_priority(n_seen, pob_count)
            mods = json.dumps(
                {"implicits": list(item.implicits), "explicits": list(item.explicits)}
            )
            row = existing.get(key)
            if row is None:
                self.conn.execute(
                    "INSERT INTO build_items (build_id, slot, item_name, base_type, kind, "
                    "priority, mods_json, source, seen_in) VALUES (?, ?, ?, ?, ?, ?, ?, 'pob', ?)",
                    (
                        build_id,
                        item.slot,
                        item.name,
                        item.base_type,
                        item.rarity,
                        priority,
                        mods,
                        n_seen,
                    ),
                )
                changed += 1
                continue
            sets: dict[str, Any] = {"seen_in": n_seen}
            if row["source"] == "pob":
                sets["priority"] = priority
                sets["mods_json"] = mods
            elif not row["mods_json"]:
                sets["mods_json"] = mods
            if not row["slot"] and item.slot:
                sets["slot"] = item.slot
            if not row["base_type"] and item.base_type:
                sets["base_type"] = item.base_type
            self._set_item(row, sets)
            changed += 1
        # items only older PoBs contained: refresh their counts and priorities
        for key, row in existing.items():
            if key in details or key not in seen:
                continue
            sets = {"seen_in": seen[key]}
            if row["source"] == "pob":
                sets["priority"] = item_priority(seen[key], pob_count)
            self._set_item(row, sets)
        self.summary.items += changed
        self.conn.execute("UPDATE builds SET pob_count = ? WHERE id = ?", (pob_count, build_id))

    def _update_ref_pob(self, build_id: int, matched: list[_Matched]) -> None:
        """Store the pass's best matched PoB as the build's reference PoB (T33).

        Best = highest level, ties -> most uniques, ties -> first. A stored reference is
        replaced only by a strictly better one (same key order, a missing level counts as 0);
        a reference the user imported (``"source": "import"``) and the reference of a locked
        build are never touched.
        """
        best: _Matched | None = None
        best_key: tuple[int, int] = (-1, -1)
        for m in matched:
            if m.pob.build is None:
                continue
            key = _ref_key(m.pob.build.level, len(m.pob.build.uniques()))
            if best is None or key > best_key:
                best, best_key = m, key
        if best is None or best.pob.build is None:
            return
        row = self.conn.execute(
            "SELECT ref_pob_json, locked FROM builds WHERE id = ?", (build_id,)
        ).fetchone()
        if row is None or row["locked"]:
            return
        stored = kb._parse_ref_pob(row["ref_pob_json"])
        if stored is not None:
            if stored.get("source") == "import":
                return
            items = stored.get("items")
            n_unique = (
                sum(1 for i in items if isinstance(i, dict) and i.get("rarity") == "unique")
                if isinstance(items, list)
                else 0
            )
            level = stored.get("level")
            stored_key = _ref_key(level if isinstance(level, int) else None, n_unique)
            if best_key <= stored_key:
                return
        ref = best.pob.build.to_ref(best.pob.url)
        ref["source"] = "research"
        if kb.set_build_ref_pob(self.conn, build_id, ref, replace=True):
            (
                self.summary.ref_updated_ids if stored is not None else self.summary.ref_new_ids
            ).append(build_id)

    def _set_item(self, row: sqlite3.Row, sets: dict[str, Any]) -> None:
        sets = {k: v for k, v in sets.items() if row[k] != v}
        if not sets:
            return
        clause = ", ".join(f"{k} = ?" for k in sets)
        self.conn.execute(
            f"UPDATE build_items SET {clause} WHERE id = ?", [*sets.values(), row["id"]]
        )

    def _update_skills(self, build_id: int, matched: list[_Matched]) -> None:
        have = {
            _norm(r["skill_name"])
            for r in self.conn.execute(
                "SELECT skill_name FROM build_skills WHERE build_id = ?", (build_id,)
            )
        }
        new: list[dict[str, Any]] = []
        for m in matched:
            pob = m.pob.build
            assert pob is not None
            groups = [g for g in pob.skill_groups if g.enabled and g.gems]
            main = _norm(pob.main_skill)
            groups.sort(key=lambda g: _norm(g.gems[0]) != main)  # main skill group first
            for g in groups:
                name = g.gems[0]
                if _norm(name) in have or len(new) + len(have) >= MAX_SKILLS_PER_BUILD:
                    continue
                have.add(_norm(name))
                new.append({"skill_name": name, "supports_json": json.dumps(list(g.gems[1:]))})
        if new:
            kb.add_build_skills(self.conn, build_id, new, origin="pob")
            self.summary.skills += len(new)

    def _update_build(self, build: dict[str, Any], matched: list[_Matched]) -> None:
        first = matched[0].pob
        assert first.build is not None
        updates: dict[str, Any] = {}
        if not build["class_name"] and first.build.class_name:
            updates["class_name"] = first.build.class_name
        if not build["ascendancy"] and first.build.ascendancy:
            updates["ascendancy"] = first.build.ascendancy
        if not build["pob_url"]:
            updates["pob_url"] = first.url
        if updates:
            kb.update_build(self.conn, build["id"], **updates)


# --- helpers -----------------------------------------------------------------------------


def _is_maxroll_guide(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (
        host in ("maxroll.gg", "www.maxroll.gg")
        and parts.path.lower().startswith("/poe2/build-guides/")
        and parts.path.rstrip("/").count("/") >= 3
    )


def _ref_key(level: int | None, n_unique: int) -> tuple[int, int]:
    """Ordering of reference-PoB candidates: level (missing = 0), then number of uniques."""
    return (level if level is not None else 0, n_unique)


def _item_key(item: Any) -> str:
    if item.rarity not in _ITEM_RARITIES:
        return ""
    return _norm(item.name)


def _item_keys(build: PobBuild) -> set[str]:
    return {k for k in (_item_key(i) for i in build.items) if k}


# --- CLI entry ---------------------------------------------------------------------------


def enrich_builds(
    conn: sqlite3.Connection,
    deps: Deps,
    settings: Settings,
    league_id: int,
    build_ids: Sequence[int] | None = None,
    *,
    now: datetime | None = None,
) -> GearSummary:
    """Run the gear stage on its own (CLI `poe2gp gear`): wraps it in a research run so the
    events, sources and claims have a run to belong to. Explicit `build_ids` ignore the 24 h
    recheck window. Raises LeagueNotFound / RunInProgress like `start_run`."""
    from poe2gp.research import pipeline

    league = conn.execute("SELECT * FROM leagues WHERE id = ?", (league_id,)).fetchone()
    if league is None:
        raise pipeline.LeagueNotFound(f"unknown league id {league_id}")
    run_id = pipeline.start_run(conn, league["slug"], backend="local", trigger="cli")
    run = pipeline._Run(conn, run_id, deps, settings, league, "normal", "local")
    if now is not None:
        run.now = now if now.tzinfo else now.replace(tzinfo=UTC)
        run.now_iso = to_iso(run.now)
    summary = GearSummary(run_id=run_id)
    status, error = "done", None
    try:
        summary = gear_pass(run, build_ids, force=bool(build_ids))
        summary.run_id = run_id
    except pipeline._Stop as stop:
        status, error = stop.status, stop.error
        run.event("run", f"stopped: {stop.status}")
    except Exception as exc:  # noqa: BLE001 - keep partial results, report the failure
        logger.exception("gear run %d crashed", run_id)
        status, error = "failed", f"{type(exc).__name__}: {exc}"
        run.error("run", error)
    try:
        rescore_league(conn, league_id, now=run.now)
    except Exception as exc:  # noqa: BLE001
        logger.exception("scoring failed after gear run %d", run_id)
        run.error("score", f"scoring failed: {type(exc).__name__}: {exc}")
    conn.execute(
        "UPDATE research_runs SET status = ?, finished_at = ?, error = ?, stats_json = ? "
        "WHERE id = ? AND status = 'running'",
        (status, kb.now_iso(), error, json.dumps(run.stats_payload()), run_id),
    )
    summary.status = status
    return summary


__all__ = ["GearSummary", "enrich_builds", "gear_pass", "major_minor", "match_pob"]
