"""Canonical entity clusters: one entity per method archetype / build key per league.

DB side of `taxonomy.py`: lookup/creation of the canonical entity, variant listing (names come
from claim data, so no extra table is needed), entity merging and the league-wide `recluster`.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import BaseModel

from poe2gp import kb
from poe2gp.db import transaction
from poe2gp.research import mechanics as mech_vocab
from poe2gp.research import taxonomy
from poe2gp.research.errors import LlmError
from poe2gp.research.score import rescore_league

logger = logging.getLogger(__name__)

TABLES = {"method": "farm_methods", "build": "builds"}
DEFAULT_MAX_LLM_CALLS = 150
_MAX_LLM_FAILURES = 3
_PROTECTED_CREATORS = ("seed", "user", "carry")


class ArchetypeAnswer(BaseModel):
    archetype: str = "other"


class _ChatJson(Protocol):
    def chat_json(self, system: str, user: str, model_cls: type[Any], **kwargs: Any) -> Any: ...


# --- cluster registry -----------------------------------------------------------------------


def cluster_entity(
    conn: sqlite3.Connection, league_id: int, entity_type: str, key: str
) -> int | None:
    """Canonical entity id of a cluster key (None when unset or the entity is gone)."""
    row = conn.execute(
        "SELECT entity_id FROM entity_clusters WHERE league_id = ? AND entity_type = ? "
        "AND cluster_key = ?",
        (league_id, entity_type, key),
    ).fetchone()
    if row is None:
        return None
    exists = conn.execute(
        f"SELECT 1 FROM {TABLES[entity_type]} WHERE id = ?", (row["entity_id"],)
    ).fetchone()
    return int(row["entity_id"]) if exists is not None else None


def set_cluster(
    conn: sqlite3.Connection, league_id: int, entity_type: str, key: str, entity_id: int
) -> None:
    conn.execute(
        "INSERT INTO entity_clusters (league_id, entity_type, cluster_key, entity_id) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(league_id, entity_type, cluster_key) "
        "DO UPDATE SET entity_id = excluded.entity_id",
        (league_id, entity_type, key, entity_id),
    )


def cluster_key_of(conn: sqlite3.Connection, entity_type: str, entity_id: int) -> str | None:
    row = conn.execute(
        "SELECT cluster_key FROM entity_clusters WHERE entity_type = ? AND entity_id = ?",
        (entity_type, entity_id),
    ).fetchone()
    return str(row["cluster_key"]) if row is not None else None


def _is_protected(row: sqlite3.Row | dict[str, Any]) -> bool:
    return bool(row["locked"]) or row["created_by"] in _PROTECTED_CREATORS


def _resolve_canonical(
    conn: sqlite3.Connection,
    league_id: int,
    entity_type: str,
    key: str,
    names: Sequence[str],
) -> int | None:
    """Existing canonical entity for a cluster key, adopting an exact-name alias hit.

    An item named exactly like an existing (seed/user/locked) entity must land on that entity
    instead of creating a research duplicate. A key already mapped to a non-protected entity is
    re-pointed to such a protected entity (the leftover merges at the next recluster).
    """
    table = TABLES[entity_type]
    mapped = cluster_entity(conn, league_id, entity_type, key)
    for name in names:
        hit = kb.find_by_alias(conn, league_id, entity_type, name)
        if hit is None or hit == mapped:
            continue
        other = cluster_key_of(conn, entity_type, hit)
        if other is not None and other != key:
            continue
        row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (hit,)).fetchone()
        if row is None or row["status"] == "rejected":
            continue
        if mapped is None:
            set_cluster(conn, league_id, entity_type, key, hit)
            return hit
        current = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (mapped,)).fetchone()
        if _is_protected(row) and current is not None and not _is_protected(current):
            set_cluster(conn, league_id, entity_type, key, hit)
            return hit
    return mapped


def canonical_method(
    conn: sqlite3.Connection,
    league_id: int,
    archetype_id: str,
    *,
    first_seen: str,
    names: Sequence[str] = (),
) -> tuple[int, bool]:
    """(method id, created) of the league's canonical entity for an archetype."""
    arch = taxonomy.load_taxonomy().get(archetype_id)
    if arch is None:
        raise ValueError(f"unknown archetype {archetype_id!r}")
    key = f"archetype|{arch.id}"
    existing = _resolve_canonical(conn, league_id, "method", key, [*names, arch.name])
    if existing is not None:
        return existing, False
    mid = kb.create_method(
        conn,
        league_id,
        name=arch.name,
        mechanics_json=[],
        summary=arch.description,
        status="active",
        created_by="research",
        first_seen_at=first_seen,
        last_seen_at=first_seen,
    )
    kb.add_alias(conn, league_id, "method", mid, arch.name)
    set_cluster(conn, league_id, "method", key, mid)
    return mid, True


def canonical_build(
    conn: sqlite3.Connection,
    league_id: int,
    key: str,
    name: str,
    *,
    fields: dict[str, Any],
    first_seen: str,
    names: Sequence[str] = (),
) -> tuple[int, bool]:
    """(build id, created) of the league's canonical entity for a build key."""
    existing = _resolve_canonical(conn, league_id, "build", key, [*names, name])
    if existing is not None:
        return existing, False
    bid = kb.create_build(
        conn,
        league_id,
        name=name,
        status="active",
        created_by="research",
        first_seen_at=first_seen,
        last_seen_at=first_seen,
        **fields,
    )
    kb.add_alias(conn, league_id, "build", bid, name)
    set_cluster(conn, league_id, "build", key, bid)
    return bid, True


def variants(
    conn: sqlite3.Connection, entity_type: str, entity_id: int, limit: int | None = None
) -> list[tuple[str, int]]:
    """(variant name, claim count) of an entity, most claims first (names live in claim data)."""
    rows = conn.execute(
        "SELECT json_extract(data_json, '$.name') AS vname, COUNT(*) AS n FROM claims "
        "WHERE entity_type = ? AND entity_id = ? AND json_extract(data_json, '$.name') IS NOT NULL "
        "GROUP BY lower(json_extract(data_json, '$.name')) ORDER BY n DESC, vname",
        (entity_type, entity_id),
    ).fetchall()
    out = [(str(r["vname"]), int(r["n"])) for r in rows]
    return out[:limit] if limit else out


# --- merging two entities -------------------------------------------------------------------


def _norm_set(values: list[str]) -> set[str]:
    return {kb.normalize_name(v) for v in values}


def _method_archetype(conn: sqlite3.Connection, method_id: int) -> str | None:
    """Archetype id of a method's cluster key ("archetype|<id>"), else None."""
    key = cluster_key_of(conn, "method", method_id)
    return key[len("archetype|") :] if key and key.startswith("archetype|") else None


def _merge_method_fields(
    conn: sqlite3.Connection, keep: dict[str, Any], drop: dict[str, Any]
) -> None:
    updates: dict[str, Any] = {}
    for col in ("atlas_setup", "profit_claim", "est_div_per_hour", "summary"):
        if drop[col] and not keep[col]:
            updates[col] = drop[col]
    sizes_lo = [v for v in (keep["party_size_min"], drop["party_size_min"]) if v]
    sizes_hi = [v for v in (keep["party_size_max"], drop["party_size_max"]) if v]
    if sizes_lo and min(sizes_lo) != keep["party_size_min"]:
        updates["party_size_min"] = min(sizes_lo)
    if sizes_hi and max(sizes_hi) != keep["party_size_max"]:
        updates["party_size_max"] = max(sizes_hi)
    have = _norm_set(json.loads(keep["mechanics_json"]))
    extra = [m for m in json.loads(drop["mechanics_json"]) if kb.normalize_name(m) not in have]
    if extra:
        updates["mechanics_json"] = [*json.loads(keep["mechanics_json"]), *extra]
    keep_facts = json.loads(keep["facts_json"] or "[]")
    all_facts = mech_vocab.merge_facts(keep_facts, json.loads(drop["facts_json"] or "[]"))
    if all_facts != keep_facts:
        updates["facts_json"] = all_facts
    if drop["first_seen_at"] and (
        not keep["first_seen_at"] or drop["first_seen_at"] < keep["first_seen_at"]
    ):
        updates["first_seen_at"] = drop["first_seen_at"]
    if (
        drop["participation"] == "service"
        and keep["participation"] != "service"
        and not keep["locked"]
        and _method_archetype(conn, int(keep["id"])) not in taxonomy.PARTY_ARCHETYPES
    ):  # a 'service' drop must not lose its classification (C7)
        updates["participation"] = "service"
    if updates:
        kb.update_method(conn, int(keep["id"]), **updates)
    roles = {
        (r["role"], kb.normalize_name(r["build_hint"] or ""))
        for r in conn.execute(
            "SELECT role, build_hint FROM method_roles WHERE method_id = ?", (keep["id"],)
        )
    }
    for r in conn.execute(
        "SELECT id, role, build_hint FROM method_roles WHERE method_id = ?", (drop["id"],)
    ).fetchall():
        sig = (r["role"], kb.normalize_name(r["build_hint"] or ""))
        if sig not in roles:
            roles.add(sig)
            conn.execute(
                "UPDATE method_roles SET method_id = ? WHERE id = ?", (keep["id"], r["id"])
            )
    if not keep["locked"]:  # add-only; duplicates (same kind+name) stay behind and cascade away
        kb.merge_method_item_details(conn, int(keep["id"]), int(drop["id"]))
        conn.execute(
            "UPDATE OR IGNORE method_items SET method_id = ? WHERE method_id = ?",
            (keep["id"], drop["id"]),
        )


def _merge_build_fields(
    conn: sqlite3.Connection, keep: dict[str, Any], drop: dict[str, Any]
) -> None:
    updates: dict[str, Any] = {}
    for col in ("class_name", "ascendancy", "summary", "playstyle", "pob_url", "budget_tier"):
        if drop[col] and not keep[col]:
            updates[col] = drop[col]
    for col in ("party_size_min", "party_size_max"):
        if drop[col] and not keep[col]:
            updates[col] = drop[col]
    if keep["role"] == "flex" and drop["role"] != "flex":
        updates["role"] = drop["role"]
    if drop["first_seen_at"] and (
        not keep["first_seen_at"] or drop["first_seen_at"] < keep["first_seen_at"]
    ):
        updates["first_seen_at"] = drop["first_seen_at"]
    if updates:
        kb.update_build(conn, int(keep["id"]), **updates)
    if (drop["pob_count"] or 0) > (keep["pob_count"] or 0):
        conn.execute(
            "UPDATE builds SET pob_count = ? WHERE id = ?", (drop["pob_count"], keep["id"])
        )


def _merge_build_children(
    conn: sqlite3.Connection, keep_id: int, drop_id: int, *, keep_locked: bool
) -> None:
    """Move skills/items of `drop` to `keep` (dedupe by name), preserving character_gear.

    Gear of a duplicate item is re-pointed to keep's matching item. A locked keep gets no new
    rows, except items that characters already track (so their gear checklist survives).
    """
    have_s = {
        kb.normalize_name(r["skill_name"]): str(r["origin"])
        for r in conn.execute(
            "SELECT skill_name, origin FROM build_skills WHERE build_id = ?", (keep_id,)
        )
    }
    for r in conn.execute("SELECT * FROM build_skills WHERE build_id = ?", (drop_id,)).fetchall():
        n = kb.normalize_name(r["skill_name"])
        if keep_locked:
            continue
        if n not in have_s:
            have_s[n] = str(r["origin"])
            conn.execute("UPDATE build_skills SET build_id = ? WHERE id = ?", (keep_id, r["id"]))
        elif have_s[n] == "pob" and r["origin"] != "pob":
            # a text/import skill outranks keep's PoB-copied row of the same name (fresh row,
            # so id order stays text order)
            conn.execute("DELETE FROM build_skills WHERE id = ?", (r["id"],))
            row = {k: r[k] for k in ("skill_name", "supports_json", "note") if r[k] is not None}
            kb.add_build_skills(conn, keep_id, [row], origin=str(r["origin"]))
            have_s[n] = str(r["origin"])
    have_i = {
        kb.normalize_name(r["item_name"]): int(r["id"])
        for r in conn.execute(
            "SELECT id, item_name FROM build_items WHERE build_id = ?", (keep_id,)
        )
    }
    for r in conn.execute(
        "SELECT id, item_name, seen_in FROM build_items WHERE build_id = ?", (drop_id,)
    ).fetchall():
        n = kb.normalize_name(r["item_name"])
        if n in have_i:
            conn.execute(
                "UPDATE build_items SET seen_in = MAX(seen_in, ?) WHERE id = ?",
                (r["seen_in"] or 0, have_i[n]),
            )
            conn.execute(
                "INSERT OR IGNORE INTO character_gear (character_id, build_item_id, have, note) "
                "SELECT character_id, ?, have, note FROM character_gear WHERE build_item_id = ?",
                (have_i[n], r["id"]),
            )
            conn.execute("DELETE FROM build_items WHERE id = ?", (r["id"],))
            continue
        tracked = conn.execute(
            "SELECT 1 FROM character_gear WHERE build_item_id = ? LIMIT 1", (r["id"],)
        ).fetchone()
        if not keep_locked or tracked is not None:
            have_i[n] = int(r["id"])
            conn.execute("UPDATE build_items SET build_id = ? WHERE id = ?", (keep_id, r["id"]))


def merge_entities(conn: sqlite3.Connection, entity_type: str, keep_id: int, drop_id: int) -> None:
    """Move claims, aliases, roles/items of `drop` into `keep` and delete `drop`.

    Caller guarantees `drop` is not locked. A locked `keep` only receives claims and aliases.
    """
    if keep_id == drop_id:
        return
    table = TABLES[entity_type]
    keep = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (keep_id,)).fetchone()
    drop = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (drop_id,)).fetchone()
    if keep is None or drop is None:
        raise ValueError(f"{entity_type} {keep_id}/{drop_id} not found")
    conn.execute(
        "DELETE FROM claims WHERE entity_type = ? AND entity_id = ? AND EXISTS ("
        "SELECT 1 FROM claims k WHERE k.entity_type = claims.entity_type AND k.entity_id = ? "
        "AND k.source_id = claims.source_id AND k.quote IS claims.quote)",
        (entity_type, drop_id, keep_id),
    )
    conn.execute(
        "UPDATE claims SET entity_id = ? WHERE entity_type = ? AND entity_id = ?",
        (keep_id, entity_type, drop_id),
    )
    conn.execute(
        "UPDATE entity_aliases SET entity_id = ? WHERE entity_type = ? AND entity_id = ?",
        (keep_id, entity_type, drop_id),
    )
    conn.execute(
        "DELETE FROM entity_clusters WHERE entity_type = ? AND entity_id = ?",
        (entity_type, drop_id),
    )
    if not keep["locked"]:
        if entity_type == "method":
            _merge_method_fields(conn, dict(keep), dict(drop))
        else:
            _merge_build_fields(conn, dict(keep), dict(drop))
    if entity_type == "build":
        _merge_build_children(conn, keep_id, drop_id, keep_locked=bool(keep["locked"]))
    if entity_type == "method":
        conn.execute(
            "UPDATE farm_sessions SET method_id = ? WHERE method_id = ?", (keep_id, drop_id)
        )
    else:
        conn.execute("UPDATE characters SET build_id = ? WHERE build_id = ?", (keep_id, drop_id))
        conn.execute("UPDATE method_roles SET build_id = ? WHERE build_id = ?", (keep_id, drop_id))
    conn.execute(f"UPDATE {table} SET origin_id = ? WHERE origin_id = ?", (keep_id, drop_id))
    conn.execute(f"DELETE FROM {table} WHERE id = ?", (drop_id,))
    logger.info("merged %s %d into %d", entity_type, drop_id, keep_id)


# --- recluster ------------------------------------------------------------------------------


@dataclass
class Member:
    id: int
    name: str
    locked: bool
    created_by: str
    claims: int


@dataclass
class Group:
    entity_type: str
    key: str
    name: str  # canonical name
    keep: Member
    drop: list[Member] = field(default_factory=list)  # merged away
    kept_apart: list[Member] = field(default_factory=list)  # protected, never merged away
    rename: bool = False
    via_llm: int = 0


@dataclass
class ReclusterPlan:
    league_id: int
    groups: list[Group] = field(default_factory=list)
    unclustered: dict[str, int] = field(default_factory=dict)
    skipped_locked: list[Member] = field(default_factory=list)  # locked: never touched
    llm_calls: int = 0

    @property
    def merged_away(self) -> int:
        return sum(len(g.drop) for g in self.groups)

    def render(self) -> str:
        lines = [
            f"{len(self.groups)} clusters, {self.merged_away} entities merged away, "
            f"{self.llm_calls} LLM calls, unclustered {self.unclustered}, "
            f"{len(self.skipped_locked)} locked left alone"
        ]
        for g in sorted(self.groups, key=lambda g: (-len(g.drop), g.key)):
            lines.append(
                f"- [{g.entity_type}] {g.name} <- keep #{g.keep.id} {g.keep.name!r}"
                + (" (rename)" if g.rename else "")
            )
            for m in g.drop:
                lines.append(f"    merge #{m.id} {m.name!r} ({m.claims} claims)")
            for m in g.kept_apart:
                lines.append(f"    kept apart (seed/user/locked) #{m.id} {m.name!r}")
        return "\n".join(lines)


_CLASSIFY_SYSTEM = (
    "You assign a Path of Exile 2 farm method to ONE canonical strategy archetype. "
    "Choose the archetype whose strategy the method clearly is; if none clearly fits answer "
    "'other'. Pick a '-party' archetype only when the method is played as a party; a solo or "
    "unspecified farm of that mechanic belongs to the general (non-party) archetype. "
    "Archetypes:\n{archetypes}\nReply with ONE JSON object: "
    '{{"archetype": "<id or other>"}}.'
)


class _Classifier:
    def __init__(self, llm: _ChatJson | None, budget: int) -> None:
        self.llm = llm
        self.budget = budget
        self.calls = 0
        self._failures = 0

    def classify(self, name: str, aliases: list[str], mechanics: list[str], summary: str) -> str:
        if self.llm is None or self.calls >= self.budget or self._failures >= _MAX_LLM_FAILURES:
            return taxonomy.OTHER
        self.calls += 1
        user = (
            f"Method: {name}\nAlso called: {', '.join(aliases[:6]) or '-'}\n"
            f"Mechanics: {', '.join(mechanics[:8]) or '-'}\nEvidence: {summary[:300]}"
        )
        try:
            answer = self.llm.chat_json(
                _CLASSIFY_SYSTEM.format(archetypes=taxonomy.prompt_list()),
                user,
                ArchetypeAnswer,
                max_tokens=800,  # Qwen4 rejects reasoning "off"; "low" still thinks briefly
                reasoning="low",
            )
        except LlmError as exc:
            self._failures += 1
            logger.warning("archetype classification failed for %r: %s", name, exc)
            return taxonomy.OTHER
        self._failures = 0
        return taxonomy.valid_archetype(answer.archetype)


def _claim_counts(conn: sqlite3.Connection, league_id: int, entity_type: str) -> dict[int, int]:
    return {
        int(r["entity_id"]): int(r["n"])
        for r in conn.execute(
            "SELECT entity_id, COUNT(*) AS n FROM claims WHERE league_id = ? AND entity_type = ? "
            "GROUP BY entity_id",
            (league_id, entity_type),
        )
    }


def _protected(m: Member) -> bool:
    return m.locked or m.created_by in _PROTECTED_CREATORS


def _pick_keep(
    conn: sqlite3.Connection, entity_type: str, key: str, league_id: int, members: list[Member]
) -> Member:
    """Locked, then seed/user/carry entities win over research ones (the key is re-pointed)."""
    mapped = cluster_entity(conn, league_id, entity_type, key)
    return sorted(
        members,
        key=lambda m: (not m.locked, not _protected(m), m.id != mapped, -m.claims, m.id),
    )[0]


def _make_groups(
    conn: sqlite3.Connection,
    league_id: int,
    entity_type: str,
    buckets: dict[str, list[Member]],
    names: dict[str, str],
    llm_hits: dict[int, bool],
) -> list[Group]:
    groups: list[Group] = []
    for key, members in buckets.items():
        keep = _pick_keep(conn, entity_type, key, league_id, members)
        rest = [m for m in members if m.id != keep.id]
        groups.append(
            Group(
                entity_type=entity_type,
                key=key,
                name=names[key],
                keep=keep,
                drop=[m for m in rest if not _protected(m)],
                kept_apart=[m for m in rest if _protected(m)],
                rename=not keep.locked
                and keep.created_by == "research"
                and keep.name != names[key],
                via_llm=sum(1 for m in members if llm_hits.get(m.id)),
            )
        )
    return groups


def plan_recluster(
    conn: sqlite3.Connection,
    league_id: int,
    llm: _ChatJson | None = None,
    *,
    max_llm_calls: int = DEFAULT_MAX_LLM_CALLS,
) -> ReclusterPlan:
    """Decide which entities of a league belong to which canonical cluster (no writes)."""
    tax = taxonomy.load_taxonomy()
    plan = ReclusterPlan(league_id)
    classifier = _Classifier(llm, max_llm_calls)

    # methods -> archetypes
    counts = _claim_counts(conn, league_id, "method")
    buckets: dict[str, list[Member]] = defaultdict(list)
    llm_hits: dict[int, bool] = {}
    unclustered = 0
    adoptable = {
        hit: a.id
        for a in tax.archetypes
        if (hit := kb.find_by_alias(conn, league_id, "method", a.name)) is not None
    }
    for eid, name, aliases in kb.entity_names(conn, league_id, "method"):
        row = conn.execute("SELECT * FROM farm_methods WHERE id = ?", (eid,)).fetchone()
        member = Member(eid, name, bool(row["locked"]), row["created_by"], counts.get(eid, 0))
        mapped = cluster_key_of(conn, "method", eid)
        if member.locked and mapped is None and eid in adoptable:
            mapped = f"archetype|{adoptable[eid]}"  # a locked entity named like the archetype
        if member.locked and mapped is None:
            plan.skipped_locked.append(member)
            continue
        if mapped is not None and mapped.startswith("archetype|") and tax.get(mapped[10:]):
            arch = mapped[10:]
        else:
            arch = taxonomy.classify_text([name, *aliases])
            if arch == taxonomy.OTHER:
                arch = classifier.classify(
                    name,
                    aliases,
                    json.loads(row["mechanics_json"]),
                    row["summary"] or "",
                )
                llm_hits[eid] = arch != taxonomy.OTHER
        if arch == taxonomy.OTHER or tax.get(arch) is None:
            unclustered += 1
            continue
        buckets[f"archetype|{arch}"].append(member)
    names = {f"archetype|{a.id}": a.name for a in tax.archetypes}
    plan.groups += _make_groups(conn, league_id, "method", buckets, names, llm_hits)
    plan.unclustered["method"] = unclustered
    plan.llm_calls = classifier.calls

    # builds -> keys
    counts = _claim_counts(conn, league_id, "build")
    bbuckets: dict[str, list[Member]] = defaultdict(list)
    bnames: dict[str, str] = {}
    unclustered = 0
    for b in conn.execute(
        "SELECT * FROM builds WHERE league_id = ? AND status != 'rejected' ORDER BY id",
        (league_id,),
    ).fetchall():
        skill = conn.execute(
            "SELECT skill_name FROM build_skills WHERE build_id = ? "
            "AND origin IN ('text', 'import') ORDER BY id LIMIT 1",
            (b["id"],),
        ).fetchone()
        # build_items has no `origin`: only research/seed text items define the key; PoB
        # imports ('pob') and hand edits ('user') must not move a build to a new key.
        items = [
            r["item_name"]
            for r in conn.execute(
                "SELECT item_name FROM build_items WHERE build_id = ? "
                "AND source IN ('research', 'seed') "
                "ORDER BY id",
                (b["id"],),
            ).fetchall()
        ]
        keyed = taxonomy.build_key(
            b["role"],
            b["ascendancy"],
            b["class_name"],
            skill[0] if skill else None,
            b["name"],
            key_items=items,
        )
        if keyed is None:
            unclustered += 1
            continue
        key, cname = keyed
        bnames[key] = cname
        bbuckets[key].append(
            Member(
                int(b["id"]), b["name"], bool(b["locked"]), b["created_by"], counts.get(b["id"], 0)
            )
        )
    plan.groups += _make_groups(conn, league_id, "build", bbuckets, bnames, {})
    plan.unclustered["build"] = unclustered
    return plan


def apply_plan(conn: sqlite3.Connection, plan: ReclusterPlan) -> int:
    """Execute a plan in one transaction and rescore the league. Returns entities merged away."""
    merged = 0
    ids = taxonomy.archetype_ids()
    with transaction(conn):
        for row in conn.execute(
            "SELECT id, cluster_key FROM entity_clusters WHERE league_id = ? "
            "AND entity_type = 'method' AND cluster_key LIKE 'archetype|%'",
            (plan.league_id,),
        ).fetchall():
            if row["cluster_key"].split("|", 1)[1] not in ids:  # archetype left the taxonomy
                conn.execute("DELETE FROM entity_clusters WHERE id = ?", (row["id"],))
        for g in plan.groups:
            # key the keep first, so field merges see its archetype (party-by-definition guard)
            set_cluster(conn, plan.league_id, g.entity_type, g.key, g.keep.id)
            for m in g.drop:
                merge_entities(conn, g.entity_type, g.keep.id, m.id)
                merged += 1
            if g.rename:
                if g.entity_type == "method":
                    kb.update_method(conn, g.keep.id, name=g.name)
                else:
                    kb.update_build(conn, g.keep.id, name=g.name)
                kb.add_alias(conn, plan.league_id, g.entity_type, g.keep.id, g.name)
            set_cluster(conn, plan.league_id, g.entity_type, g.key, g.keep.id)
    rescore_league(conn, plan.league_id)
    return merged


def recluster_league(
    conn: sqlite3.Connection,
    league_id: int,
    llm: _ChatJson | None = None,
    *,
    dry_run: bool = False,
    max_llm_calls: int = DEFAULT_MAX_LLM_CALLS,
) -> ReclusterPlan:
    plan = plan_recluster(conn, league_id, llm, max_llm_calls=max_llm_calls)
    if not dry_run:
        apply_plan(conn, plan)
    return plan
