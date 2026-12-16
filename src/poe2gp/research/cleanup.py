"""Evidence cleanup (D7) and stance backfill (D8): pure helpers over one connection.

`backup_database` writes a `.bak-evidence-<timestamp>` copy of the DB file; the CLI runs it
first. `classify_skill_origins` fills `build_skills.origin` (migration 015), `reset_research_pobs`
deletes the research-PoB artefacts of unlocked builds, and `stance_backfill` asks a classifier for
the stance of every existing build/method claim that has none yet.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from poe2gp import kb
from poe2gp.research.classes import normalize_class_fields
from poe2gp.research.schemas import STANCES, StanceName

__all__ = [
    "ClassifyResult",
    "NormalizeClassesResult",
    "StanceClassification",
    "apply_stances",
    "classify_stances",
    "mark_origins_done",
    "normalize_build_classes",
    "origins_done",
    "CleanupCounts",
    "OriginsResult",
    "ResetResult",
    "StanceClassifier",
    "StanceReply",
    "StanceReplyItem",
    "backup_database",
    "classify_skill_origins",
    "llm_stance_classifier",
    "reset_research_pobs",
    "stance_backfill",
]

logger = logging.getLogger(__name__)

BACKUP_SUFFIX = "bak-evidence"


class StanceClassifier(Protocol):
    """Batch classifier used by `stance_backfill`: [{id, entity, quote, notes}] -> {id: stance}."""

    def __call__(self, items: list[dict[str, Any]]) -> dict[int, str]: ...


@dataclass(frozen=True)
class CleanupCounts:
    """`evidence-cleanup` result: one count per step (regear/rescore are the CLI's)."""

    origin_text: int = 0
    origin_import: int = 0
    origin_pob: int = 0
    skills_classified: int = 0
    claims_deleted: int = 0
    items_deleted: int = 0
    skills_deleted: int = 0
    refs_cleared: int = 0
    builds_reset: int = 0

    def render(self) -> str:
        return (
            f"skill origins set: {self.origin_text} text, {self.origin_import} import, "
            f"{self.origin_pob} pob ({self.skills_classified} rows)\n"
            f"research PoB artefacts of unlocked builds: {self.claims_deleted} claim(s), "
            f"{self.items_deleted} item(s), {self.skills_deleted} skill(s) deleted, "
            f"{self.refs_cleared} research ref(s) cleared, {self.builds_reset} build(s) reset"
        )


# --- backup -------------------------------------------------------------------------


def backup_database(db_path: Path) -> Path:
    """sqlite3 backup API into `<db>.bak-evidence-<YYYYmmddTHHMMSSZ>`; never overwrite."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = db_path.with_name(f"{db_path.name}.{BACKUP_SUFFIX}-{stamp}")
    seq = 1
    while target.exists():
        target = db_path.with_name(f"{db_path.name}.{BACKUP_SUFFIX}-{stamp}-{seq}")
        seq += 1
    source = sqlite3.connect(db_path)
    try:
        dest = sqlite3.connect(target)
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()
    logger.info("database backup written to %s", target)
    return target


# --- skill origins (D7) ----------------------------------------------------------------


@dataclass(frozen=True)
class OriginsResult:
    """How many of the league's build_skills rows got which origin (after classification)."""

    text: int = 0
    import_: int = 0
    pob: int = 0
    classified: int = 0
    skipped: bool = False  # already classified once; pass reclassify=True to redo

    def render(self) -> str:
        if self.skipped:
            return "skill origins: already classified, skipped (use --reclassify to redo)"
        return (
            f"{self.classified} skill row(s) classified: "
            f"{self.text} text, {self.import_} import, {self.pob} pob"
        )


# A claim that only records a PoB: its source is a PoB page, or it carries gear's "pob" payload.
_POB_CLAIM_SQL = (
    "(s.kind = 'pob' OR c.kind = 'pob' OR json_extract(c.data_json, '$.pob') IS NOT NULL)"
)
ORIGINS_MARKER = "evidence_cleanup_v1"


def origins_marker_key(league_id: int) -> str:
    """settings key that records the one-time skill reclassification of a league."""
    return f"{ORIGINS_MARKER}:league:{league_id}"


def origins_done(conn: sqlite3.Connection, league_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM settings WHERE key = ?", (origins_marker_key(league_id),)
    ).fetchone()
    return row is not None


def mark_origins_done(conn: sqlite3.Connection, league_id: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (origins_marker_key(league_id), datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")),
    )


def _skill_names_by_origin(
    conn: sqlite3.Connection, build_ids: Sequence[int]
) -> dict[int, dict[str, set[str]]]:
    """build_id -> {'text': names of its non-PoB claims, 'import': gems of an imported ref}."""
    out: dict[int, dict[str, set[str]]] = {
        bid: {"text": set(), "import": set()} for bid in build_ids
    }
    for bid in build_ids:
        row = conn.execute("SELECT ref_pob_json FROM builds WHERE id = ?", (bid,)).fetchone()
        ref = kb._parse_ref_pob(row["ref_pob_json"]) if row is not None else None
        if ref is not None and ref.get("source") == "import":
            for group in ref.get("skill_groups") or []:
                for gem in group.get("gems") or []:
                    out[bid]["import"].add(kb.normalize_name(str(gem)))
    for r in conn.execute(
        "SELECT c.entity_id, c.data_json FROM claims c "
        "JOIN sources s ON s.id = c.source_id "
        f"WHERE c.entity_type = 'build' AND NOT {_POB_CLAIM_SQL} AND c.entity_id IN "
        f"({', '.join('?' * len(build_ids)) or 'NULL'})",
        list(build_ids),
    ):
        data = json.loads(r["data_json"])
        names: list[str] = []
        main = data.get("main_skill")
        if main:
            names.append(str(main))
        names.extend(str(k) for k in data.get("key_skills") or [])
        for name in names:
            out[int(r["entity_id"])]["text"].add(kb.normalize_name(name))
    return out


def classify_skill_origins(
    conn: sqlite3.Connection, league_id: int, *, reclassify: bool | None = None
) -> OriginsResult:
    """Set `build_skills.origin` of the skill rows of the league's builds (D7).

    Research and carry builds that are unlocked are classified: 'text' when the skill name
    appears as main_skill/key_skills of a non-PoB claim of the build (for a carry build also of
    its origin build); else 'import' when the build's reference PoB is an import and the name is
    a gem of it; else 'pob'. Seed, user-created and locked builds keep every row 'text'. Rows
    already 'import' are never touched. Names compare through `kb.normalize_name`.

    The text -> pob reclassification is a one-time step (it would downgrade rows an admin added
    to a research build later): once `mark_origins_done` ran for the league it is skipped unless
    `reclassify=True`. `reclassify=None` means "first run only".
    """
    if reclassify is None:
        reclassify = not origins_done(conn, league_id)
    if not reclassify:
        return OriginsResult(skipped=True)
    builds = {
        int(b["id"]): b
        for b in conn.execute(
            "SELECT id, created_by, locked, origin_id FROM builds WHERE league_id = ?",
            (league_id,),
        )
    }
    if not builds:
        return OriginsResult()
    lookup = set(builds)
    lookup.update(int(b["origin_id"]) for b in builds.values() if b["origin_id"] is not None)
    names = _skill_names_by_origin(conn, sorted(lookup))

    counts = {"text": 0, "import": 0, "pob": 0}
    for row in conn.execute(
        "SELECT bs.id, bs.build_id, bs.skill_name, bs.origin FROM build_skills bs "
        "JOIN builds b ON b.id = bs.build_id WHERE b.league_id = ? ORDER BY bs.id",
        (league_id,),
    ).fetchall():
        if row["origin"] == "import":  # an explicit user import is never downgraded
            counts["import"] += 1
            continue
        build_id = int(row["build_id"])
        build = builds[build_id]
        name = kb.normalize_name(str(row["skill_name"]))
        text_names = names[build_id]["text"]
        if build["created_by"] == "carry" and build["origin_id"] is not None:
            text_names = text_names | names[int(build["origin_id"])]["text"]
        if (
            build["created_by"] not in ("research", "carry")
            or build["locked"]
            or name in text_names
        ):
            origin = "text"
        elif name in names[build_id]["import"]:
            origin = "import"
        else:
            origin = "pob"
        conn.execute("UPDATE build_skills SET origin = ? WHERE id = ?", (origin, row["id"]))
        counts[origin] += 1
    classified = sum(counts.values())
    logger.info(
        "league %d: %d skill row(s) classified (%d text, %d import, %d pob)",
        league_id,
        classified,
        counts["text"],
        counts["import"],
        counts["pob"],
    )
    return OriginsResult(
        text=counts["text"],
        import_=counts["import"],
        pob=counts["pob"],
        classified=classified,
    )


# --- reset research PoBs (D7) ----------------------------------------------------------


@dataclass(frozen=True)
class ResetResult:
    """What `reset_research_pobs` deleted for the league's unlocked builds."""

    claims: int = 0
    items: int = 0
    skills: int = 0
    refs_cleared: int = 0
    builds: int = 0

    def render(self) -> str:
        return (
            f"unlocked builds reset: {self.claims} claim(s), {self.items} item(s), "
            f"{self.skills} skill(s) deleted, {self.refs_cleared} research ref(s) cleared"
        )


def reset_research_pobs(conn: sqlite3.Connection, league_id: int) -> ResetResult:
    """Delete the research-PoB artefacts of the league's unlocked builds (D7).

    Per unlocked build: claims whose source kind is 'pob', `build_items` with source='pob',
    `build_skills` with origin='pob'; `ref_pob_json` is set to NULL unless its "source" is
    "import"; `pob_count` 0 and `gear_checked_at` NULL. Locked builds keep everything.
    """
    builds = conn.execute(
        "SELECT id, ref_pob_json FROM builds WHERE league_id = ? AND locked = 0",
        (league_id,),
    ).fetchall()
    claims = items = skills = refs = 0
    for build in builds:
        build_id = int(build["id"])
        claims += conn.execute(
            "DELETE FROM claims WHERE entity_type = 'build' AND entity_id = ? "
            "AND (kind = 'pob' OR json_extract(data_json, '$.pob') IS NOT NULL "
            "OR source_id IN (SELECT id FROM sources WHERE kind = 'pob'))",
            (build_id,),
        ).rowcount
        items += conn.execute(
            "DELETE FROM build_items WHERE build_id = ? AND source = 'pob'", (build_id,)
        ).rowcount
        skills += conn.execute(
            "DELETE FROM build_skills WHERE build_id = ? AND origin = 'pob'", (build_id,)
        ).rowcount
        ref = kb._parse_ref_pob(build["ref_pob_json"])
        if ref is not None and ref.get("source") != "import":
            conn.execute("UPDATE builds SET ref_pob_json = NULL WHERE id = ?", (build_id,))
            refs += 1
        conn.execute(
            "UPDATE builds SET pob_count = 0, gear_checked_at = NULL WHERE id = ?", (build_id,)
        )
    result = ResetResult(
        claims=claims, items=items, skills=skills, refs_cleared=refs, builds=len(builds)
    )
    logger.info("league %d: %s", league_id, result.render())
    return result


# --- class/ascendancy normalisation (G2) ---------------------------------------------------


@dataclass(frozen=True)
class NormalizeClassesResult:
    """How many of the league's unlocked builds got cleaner class/ascendancy values."""

    builds: int = 0

    def render(self) -> str:
        return f"{self.builds} build(s) with class/ascendancy normalised"


def normalize_build_classes(conn: sqlite3.Connection, league_id: int) -> NormalizeClassesResult:
    """Apply `normalize_class_fields` to the class_name/ascendancy of unlocked builds (G2).

    Idempotent: running it on already-clean rows changes nothing and counts them as
    unchanged. Locked builds keep their values.
    """
    rows = conn.execute(
        "SELECT id, class_name, ascendancy FROM builds "
        "WHERE league_id = ? AND locked = 0 ORDER BY id",
        (league_id,),
    ).fetchall()
    changed = 0
    for row in rows:
        new_class, new_asc = normalize_class_fields(row["class_name"], row["ascendancy"])
        if new_class != row["class_name"] or new_asc != row["ascendancy"]:
            conn.execute(
                "UPDATE builds SET class_name = ?, ascendancy = ? WHERE id = ?",
                (new_class, new_asc, row["id"]),
            )
            changed += 1
    result = NormalizeClassesResult(builds=changed)
    logger.info("league %d: %s", league_id, result.render())
    return result


# --- stance backfill (D8) ----------------------------------------------------------------


class StanceReplyItem(BaseModel):
    """One classifier answer row."""

    id: int
    stance: StanceName


class StanceReply(BaseModel):
    """The pydantic response model `llm_stance_classifier` validates through."""

    items: list[StanceReplyItem]


@dataclass(frozen=True)
class ClassifyResult:
    """`stance_backfill` result: per-stance counts and how many claims were sent."""

    sent: int = 0
    stored: dict[str, int] = field(default_factory=dict)
    ignored_ids: int = 0
    skipped: int = 0  # claims the classifier did not answer (kept without stance)

    def render(self) -> str:
        stored = ", ".join(f"{k} {v}" for k, v in sorted(self.stored.items())) or "none"
        return f"{self.sent} claim(s) classified, stored: {stored}"


STANCE_SYSTEM_PROMPT = """\
You classify the stance of Path of Exile 2 (PoE2) group-play claims. Each claim has an entity
(build or farm method), a quote from its source and optional notes. Decide what the source
meant for the entity:

- recommends: the source recommends or uses the entity as it is now.
- nerfed: the source says it was nerfed, dead or gone.
- outdated: the quote itself says it is outdated, replaced or no longer applies. A guide
  written for an earlier patch without such a statement is judged by what it says.
- neutral: anything else (or the text is unclear).

Reply with ONE JSON object and nothing else:
{"items": [{"id": <claim id>, "stance": "<stance>"}, ...]} for every item given.
"""


def _claim_notes(data: dict[str, Any]) -> list[str]:
    notes: list[str] = []
    for key in ("party_notes", "key_facts"):
        value = data.get(key)
        if isinstance(value, str) and value:
            notes.append(value)
        elif isinstance(value, list):
            notes.extend(str(v) for v in value if v)
    return notes


@dataclass(frozen=True)
class StanceClassification:
    """Classifier output of `classify_stances`: nothing is written until `apply_stances`."""

    sent: int = 0
    answers: dict[int, str] = field(default_factory=dict)  # claim id -> normalised stance
    ignored_ids: int = 0  # reply ids outside the batch that was asked, and repeated ids


def _stancelike(answer: object) -> str:
    lowered = str(answer).strip().lower()
    return lowered if lowered in STANCES else "neutral"


def classify_stances(
    conn: sqlite3.Connection,
    league_id: int,
    classify: StanceClassifier,
    *,
    batch_size: int = 20,
) -> StanceClassification:
    """Ask `classify` for the stance of the league's stance-less build/method claims (D8).

    Read-only: run it outside any transaction (the classifier may take minutes); apply the
    result with `apply_stances`. PoB claims are never sent. Per batch only ids of that batch
    are accepted, each once; ids the classifier did not answer stay without a stance. Anything
    the stance schema does not know becomes 'neutral'.
    """
    rows = conn.execute(
        f"""
        SELECT c.id, c.data_json, c.quote, COALESCE(b.name, m.name, '') AS entity
        FROM claims c
        JOIN sources s ON s.id = c.source_id
        LEFT JOIN builds b ON b.id = c.entity_id AND c.entity_type = 'build'
        LEFT JOIN farm_methods m ON m.id = c.entity_id AND c.entity_type = 'method'
        WHERE c.league_id = ? AND c.entity_type IN ('build', 'method')
          AND NOT {_POB_CLAIM_SQL}
          AND json_extract(c.data_json, '$.stance') IS NULL
        ORDER BY c.id
        """,
        (league_id,),
    ).fetchall()
    payload = [
        {
            "id": int(row["id"]),
            "entity": str(row["entity"] or ""),
            "quote": row["quote"] or "",
            "notes": _claim_notes(json.loads(row["data_json"])),
        }
        for row in rows
    ]
    answers: dict[int, str] = {}
    ignored = 0
    for start in range(0, len(payload), batch_size):
        batch = payload[start : start + batch_size]
        asked = {int(item["id"]) for item in batch}
        for claim_id, answer in (classify(batch) or {}).items():
            if claim_id not in asked or claim_id in answers:
                ignored += 1
                continue
            answers[claim_id] = _stancelike(answer)
    return StanceClassification(sent=len(payload), answers=answers, ignored_ids=ignored)


def apply_stances(conn: sqlite3.Connection, answers: dict[int, str]) -> dict[str, int]:
    """Write `stance` into the data_json of claims that still have none; {stance: count}."""
    stored: dict[str, int] = {}
    for claim_id, stance in answers.items():
        row = conn.execute("SELECT data_json FROM claims WHERE id = ?", (claim_id,)).fetchone()
        if row is None:
            continue
        data = json.loads(row["data_json"])
        if data.get("stance") is not None:
            continue  # classified meanwhile (extraction, another run): never overwritten
        data["stance"] = stance
        conn.execute(
            "UPDATE claims SET data_json = ? WHERE id = ?",
            (json.dumps(data, ensure_ascii=False), claim_id),
        )
        stored[stance] = stored.get(stance, 0) + 1
    return stored


def result_of(classification: StanceClassification, stored: dict[str, int]) -> ClassifyResult:
    """ClassifyResult for a classification and the {stance: count} that was (or would be) stored."""
    return ClassifyResult(
        sent=classification.sent,
        stored=stored,
        ignored_ids=classification.ignored_ids,
        skipped=classification.sent - len(classification.answers),
    )


def stance_backfill(
    conn: sqlite3.Connection,
    league_id: int,
    classify: StanceClassifier,
    *,
    batch_size: int = 20,
    dry_run: bool = False,
) -> ClassifyResult:
    """Classify, then (unless dry_run) apply. The CLI calls the two steps separately so the
    classifier runs outside the write transaction; this wrapper is for tests and scripts."""
    classification = classify_stances(conn, league_id, classify, batch_size=batch_size)
    if dry_run:
        stored: dict[str, int] = {}
        for stance in classification.answers.values():
            stored[stance] = stored.get(stance, 0) + 1
    else:
        stored = apply_stances(conn, classification.answers)
    result = result_of(classification, stored)
    logger.info("league %d stance backfill: %s", league_id, result.render())
    return result


def llm_stance_classifier(llm: Any) -> StanceClassifier:
    """Build the stance classifier a CLI run uses: batches through `llm.chat_json` (D8).

    `llm` only needs `chat_json(system, user, model_cls) -> StanceReply` (QwenLlm or a fake).
    Unknown stances become 'neutral' through the schema; a failed batch logs and counts as
    unanswered (its claims keep no stance).
    """

    def classify(items: list[dict[str, Any]]) -> dict[int, str]:
        listing = "\n".join(
            f"- id {it['id']}: {it['entity']!r} | quote: {it['quote']!r} | notes: {it['notes']}"
            for it in items
        )
        try:
            reply = llm.chat_json(STANCE_SYSTEM_PROMPT, listing, StanceReply)
        except Exception:  # noqa: BLE001 - one bad batch must not kill the backfill
            logger.exception("stance classification batch failed")
            return {}
        return {item.id: item.stance for item in reply.items}

    return classify
