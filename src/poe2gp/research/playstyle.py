"""Play-style labels for farm methods: group vs solo vs unknown (spec D4 / D4a).

One helper used by the methods page, the league overview and alerts, so every
surface classifies a method the same way.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Mapping
from typing import Any, Literal

from poe2gp.research import taxonomy

logger = logging.getLogger(__name__)

#: group_score at/above which a method counts as group play (spec D4a).
GROUP_MIN = 0.5
#: group_score below which a method counts as solo play (spec D4a).
SOLO_MAX = 0.2

#: Cluster-key prefix marking a method as an archetype member.
_ARCHETYPE_PREFIX = "archetype|"

PlayLabel = Literal["group", "solo", "unknown"]


def method_archetypes(conn: sqlite3.Connection, league_id: int) -> dict[int, str]:
    """Archetype id per method id for a league (one query on entity_clusters).

    Only ``entity_type='method'`` rows whose ``cluster_key`` starts with
    ``"archetype|"`` are mapped; every other key is ignored.
    """
    out: dict[int, str] = {}
    rows = conn.execute(
        "SELECT entity_id, cluster_key FROM entity_clusters "
        "WHERE league_id = ? AND entity_type = 'method'",
        (league_id,),
    ).fetchall()
    for row in rows:
        key = str(row["cluster_key"] or "")
        if key.startswith(_ARCHETYPE_PREFIX):
            out[int(row["entity_id"])] = key[len(_ARCHETYPE_PREFIX) :]
    return out


def play_label(method: Mapping[str, Any], archetype: str | None) -> PlayLabel:
    """Group / solo / unknown label for one method (spec D4a).

    "group" if ``group_score >= GROUP_MIN``, or ``party_size_min >= 2``, or the
    method's archetype is a party archetype (``taxonomy.PARTY_ARCHETYPES``);
    else "solo" if ``party_size_max == 1`` or ``group_score < SOLO_MAX``;
    else "unknown".

    ``method`` must be dict-like with ``.get``: callers holding a ``sqlite3.Row``
    must convert it with ``dict(row)`` first.
    """
    score = float(method.get("group_score") or 0.0)
    size_min = int(method.get("party_size_min") or 0)
    size_max = method.get("party_size_max")
    party_arch = archetype is not None and archetype in taxonomy.PARTY_ARCHETYPES
    if score >= GROUP_MIN or size_min >= 2 or party_arch:
        return "group"
    if size_max == 1 or score < SOLO_MAX:
        return "solo"
    return "unknown"


def is_group(method: Mapping[str, Any], archetype: str | None) -> bool:
    """True when ``play_label`` classifies the method as group play (spec D4a)."""
    return play_label(method, archetype) == "group"
