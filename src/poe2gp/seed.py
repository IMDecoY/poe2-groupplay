"""Seed the knowledge base for the 'Forbidden Rites' league from bundled JSON data."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from poe2gp import kb

logger = logging.getLogger(__name__)

DEFAULT_SEED_PATH = Path(__file__).parent / "seed" / "forbidden_rites.json"

_LEAGUE_NAME = "Forbidden Rites"

_GROUP_ROLES = frozenset({"aurabot", "culler", "curse", "banner", "support"})


def _league_id(conn: sqlite3.Connection, slug: str) -> int:
    """Existing league id for the slug, or insert a minimal legacy league row."""
    row = conn.execute("SELECT id FROM leagues WHERE slug = ?", (slug,)).fetchone()
    if row is not None:
        return int(row["id"])
    cur = conn.execute(
        """
        INSERT INTO leagues (slug, name, status, ninja_url, trade_id)
        VALUES (?, ?, 'legacy', ?, ?)
        """,
        (slug, _LEAGUE_NAME, slug, _LEAGUE_NAME),
    )
    assert cur.lastrowid is not None
    logger.info("created seed league %s (id %d)", slug, cur.lastrowid)
    return int(cur.lastrowid)


def load_seed(conn: sqlite3.Connection, path: Path | None = None) -> dict[str, int]:
    """Load the seed JSON into the KB; returns {'facts','builds','methods','skipped'} counts.

    Idempotent: entities whose normalized name already has an alias in the league
    are skipped (counted under 'skipped').
    """
    data: dict[str, Any] = json.loads(Path(path or DEFAULT_SEED_PATH).read_text(encoding="utf-8"))
    counts = {"facts": 0, "builds": 0, "methods": 0, "skipped": 0}
    league_id = _league_id(conn, str(data["league_slug"]))
    source_ids = {
        str(src["url"]): kb.upsert_source(
            conn,
            url=str(src["url"]),
            kind=str(src.get("kind", "other")),
            title=src.get("title"),
            status="ok",
        )
        for src in data.get("sources", [])
    }

    def add_claims(entity_type: str, entity_id: int, urls: list[str]) -> None:
        for url in urls:
            kb.add_claim(
                conn,
                source_id=source_ids[url],
                league_id=league_id,
                entity_type=entity_type,
                entity_id=entity_id,
                kind="mention",
                quote=None,
                quote_verified=0.0,
                data={"seed": True},
            )

    for fact in data.get("facts", []):
        topic = str(fact["topic"])
        if kb.find_by_alias(conn, league_id, "mechanic", topic) is not None:
            counts["skipped"] += 1
            continue
        fact_id = kb.create_fact(
            conn,
            league_id,
            topic=topic,
            statement=str(fact["statement"]),
            status=str(fact.get("status", "unverified")),
            confidence=float(fact.get("confidence", 0.0)),
            created_by="seed",
        )
        kb.add_alias(conn, league_id, "mechanic", fact_id, topic)
        add_claims("mechanic", fact_id, [str(u) for u in fact.get("source_urls", [])])
        counts["facts"] += 1

    for build in data.get("builds", []):
        name = str(build["name"])
        if kb.find_by_alias(conn, league_id, "build", name) is not None:
            counts["skipped"] += 1
            continue
        fields: dict[str, Any] = {"status": "active", "created_by": "seed"}
        for key in ("class_name", "ascendancy", "role", "summary", "confidence"):
            if build.get(key) is not None:
                fields[key] = build[key]
        fields["group_score"] = 0.8 if str(build.get("role", "")).lower() in _GROUP_ROLES else 0.3
        build_id = kb.create_build(conn, league_id, name=name, **fields)
        kb.add_alias(conn, league_id, "build", build_id, name)
        items = build.get("items") or []
        if items:
            kb.set_build_items(conn, build_id, [{"source": "seed", **dict(item)} for item in items])
        add_claims("build", build_id, [str(u) for u in build.get("source_urls", [])])
        counts["builds"] += 1

    for method in data.get("methods", []):
        name = str(method["name"])
        if kb.find_by_alias(conn, league_id, "method", name) is not None:
            counts["skipped"] += 1
            continue
        party_size_min = method.get("party_size_min")
        method_roles = method.get("roles") or []
        group_score = (
            0.8
            if (isinstance(party_size_min, int) and party_size_min >= 2) or method_roles
            else 0.3
        )
        method_id = kb.create_method(
            conn,
            league_id,
            name=name,
            group_score=group_score,
            mechanics_json=list(method.get("mechanics", [])),
            summary=method.get("summary"),
            party_size_min=method.get("party_size_min"),
            party_size_max=method.get("party_size_max"),
            confidence=float(method.get("confidence", 0.0)),
            status="active",
            created_by="seed",
        )
        kb.add_alias(conn, league_id, "method", method_id, name)
        roles: list[dict[str, Any]] = []
        for role in method.get("roles", []):
            entry: dict[str, Any] = {"role": str(role["role"]), "count": int(role.get("count", 1))}
            hint = role.get("build_hint")
            if hint:
                entry["build_hint"] = str(hint)
                entry["build_id"] = kb.find_by_alias(conn, league_id, "build", str(hint))
            roles.append(entry)
        kb.set_method_roles(conn, method_id, roles)
        setup_items = [{"source": "seed", **dict(i)} for i in method.get("items") or []]
        if setup_items:
            kb.add_method_items(conn, method_id, setup_items)
        add_claims("method", method_id, [str(u) for u in method.get("source_urls", [])])
        counts["methods"] += 1

    logger.info("seed loaded for league %s: %s", data["league_slug"], counts)
    return counts
