"""Participation backfill: classify unclassified farm methods as 'party' or 'service' (spec §2)."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, field_validator

logger = logging.getLogger(__name__)

PARTICIPATIONS = ("party", "service")
UNCLEAR_REASON = "unclear → party"

__all__ = [
    "Decision",
    "ParticipationReply",
    "PARTICIPATION_SYSTEM_PROMPT",
    "backfill_participation",
]

PARTICIPATION_SYSTEM_PROMPT = """\
You classify Path of Exile 2 farm methods as 'party' or 'service'. The deciding number is
how many players actively play (kill, buff, curse, cull, ...); passive members (AFK,
leeching, following, paying) don't count.
- 'service': exactly ONE active player, everyone else passive (one carry dragging AFK
  leechers; a solo trial/ascendancy/boss/campaign carry; one carry takes all the loot).
- 'party': TWO OR MORE active players, whatever the rest do (carry + culler, carry +
  aurabot, duo/trio/6-man mapping, co-op campaign). Extra slots filled by leechers stay 'party'.
"Carry" alone does not make a service. Leechers alone do not make a service.
Selling or buying carries (WTS, "purchase a carry", "N-man <trial/boss> carry" where the
others are carried) → 'service'.
A strategy that never mentions carried players (atlas pathing, map/castle mechanics, solo or
group play alike) is NOT a service → 'party'.
Unclear number of active players → 'party'.

Reply with ONE JSON object and nothing else:
{"participation": "party" | "service", "reason": "<at most 20 words>"}
"""


class ParticipationReply(BaseModel):
    """The LLM answer; anything unparseable becomes 'party' with `UNCLEAR_REASON`."""

    participation: str = "party"
    reason: str = ""

    @field_validator("participation", mode="before")
    @classmethod
    def _clean(cls, value: object) -> str:
        return str(value or "").strip().lower()


@dataclass(frozen=True)
class Decision:
    """One backfill decision: what was decided for a method and why."""

    method_id: int
    name: str
    participation: str
    reason: str


def _method_quotes(conn: sqlite3.Connection, method_id: int, limit: int = 3) -> list[str]:
    """Up to `limit` claim quotes for a method (claims link via entity_type='method')."""
    rows = conn.execute(
        "SELECT quote FROM claims WHERE entity_type = 'method' AND entity_id = ? "
        "AND quote IS NOT NULL AND quote != '' ORDER BY id LIMIT ?",
        (method_id, limit),
    ).fetchall()
    return [str(row["quote"]) for row in rows]


def _ask(llm: Any, name: str, summary: str | None, quotes: list[str]) -> ParticipationReply:
    lines = [f"Farm method: {name}"]
    if summary:
        lines.append(f"Summary: {summary}")
    if quotes:
        lines.append("Claim quotes:")
        lines.extend(f"- {q}" for q in quotes)
    user = "\n".join(lines)
    try:
        reply = llm.chat_json(PARTICIPATION_SYSTEM_PROMPT, user, ParticipationReply)
    except Exception:  # noqa: BLE001 - a failed method must not kill the backfill
        logger.exception("participation classification failed for method %r", name)
        return ParticipationReply(participation="party", reason=UNCLEAR_REASON)
    if not isinstance(reply, ParticipationReply):
        reply = ParticipationReply.model_validate(reply)
    if reply.participation not in PARTICIPATIONS:
        logger.warning("invalid participation %r for method %r", reply.participation, name)
        return ParticipationReply(participation="party", reason=UNCLEAR_REASON)
    return reply


def backfill_participation(
    conn: sqlite3.Connection,
    llm: Any,
    league_id: int | None,
    *,
    dry_run: bool = False,
) -> list[Decision]:
    """Classify NULL-participation, unlocked methods via `llm` (spec §2 rule).

    `league_id` None means every league. `llm` only needs `chat_json(system, user,
    model_cls)` (QwenLlm or a fake). Invalid/failed answers become 'party' with
    'unclear → party'. Writes the column unless `dry_run`.
    """
    sql = "SELECT id, name, summary FROM farm_methods WHERE participation IS NULL AND locked = 0"
    params: list[Any] = []
    if league_id is not None:
        sql += " AND league_id = ?"
        params.append(league_id)
    sql += " ORDER BY id"
    rows = conn.execute(sql, params).fetchall()

    decisions: list[Decision] = []
    for row in rows:
        reply = _ask(llm, str(row["name"]), row["summary"], _method_quotes(conn, int(row["id"])))
        decision = Decision(
            method_id=int(row["id"]),
            name=str(row["name"]),
            participation=reply.participation,
            reason=reply.reason,
        )
        decisions.append(decision)
        if not dry_run:
            conn.execute(
                "UPDATE farm_methods SET participation = ? WHERE id = ?",
                (decision.participation, decision.method_id),
            )
    logger.info(
        "participation backfill (league %s%s): %d method(s) classified%s",
        league_id,
        "" if league_id is not None else " (all leagues)",
        len(decisions),
        " [dry run]" if dry_run else "",
    )
    return decisions
