"""Play-style label tests for research/playstyle.py (spec D4a)."""

from __future__ import annotations

import sqlite3

from poe2gp.research.playstyle import (
    GROUP_MIN,
    SOLO_MAX,
    is_group,
    method_archetypes,
    play_label,
)

from .helpers import LEGACY, league_id


def test_group_score_above_minimum_is_group() -> None:
    assert play_label({"group_score": 0.6}, None) == "group"
    assert play_label({"group_score": GROUP_MIN}, None) == "group"


def test_party_size_min_two_is_group() -> None:
    assert play_label({"party_size_min": 2, "group_score": 0.0}, None) == "group"
    assert play_label({"party_size_min": 3}, None) == "group"


def test_party_archetype_is_group() -> None:
    # a party archetype overrides a mediocre group score (D4a)
    assert play_label({"group_score": 0.3}, "duo-mapping") == "group"


def test_size_max_one_is_solo() -> None:
    assert play_label({"party_size_max": 1, "group_score": 0.3}, None) == "solo"


def test_low_group_score_is_solo() -> None:
    assert play_label({"group_score": 0.1}, None) == "solo"
    assert play_label({}, None) == "solo"  # missing score counts as 0.0
    assert play_label({"group_score": SOLO_MAX - 0.01}, None) == "solo"


def test_middling_score_without_size_is_unknown() -> None:
    assert play_label({"group_score": 0.3}, None) == "unknown"
    assert play_label({"group_score": 0.45}, None) == "unknown"


def test_services_irrelevant_to_label() -> None:
    # the participation field never changes the play label
    assert play_label({"group_score": 0.8, "participation": "service"}, None) == "group"
    assert play_label({"group_score": 0.1, "participation": "party"}, None) == "solo"


def test_is_group_follows_play_label() -> None:
    assert is_group({"group_score": 0.9}, None) is True
    assert is_group({"group_score": 0.1}, None) is False
    assert is_group({"group_score": 0.3}, None) is False


def test_method_archetypes_reads_keys(conn: sqlite3.Connection) -> None:
    lid = league_id(conn)
    conn.execute(
        "INSERT INTO entity_clusters (league_id, entity_type, cluster_key, entity_id) "
        "VALUES (?, 'method', 'archetype|duo-mapping', 101)",
        (lid,),
    )
    conn.execute(
        "INSERT INTO entity_clusters (league_id, entity_type, cluster_key, entity_id) "
        "VALUES (?, 'method', 'fuzzy|spark-pair', 102)",
        (lid,),
    )
    conn.execute(
        "INSERT INTO entity_clusters (league_id, entity_type, cluster_key, entity_id) "
        "VALUES (?, 'method', 'archetype|leech-train', 103)",
        (lid,),
    )
    conn.execute(
        "INSERT INTO entity_clusters (league_id, entity_type, cluster_key, entity_id) "
        "VALUES (?, 'build', 'archetype|aurabot', 201)",
        (lid,),
    )
    other = league_id(conn, LEGACY)
    conn.execute(
        "INSERT INTO entity_clusters (league_id, entity_type, cluster_key, entity_id) "
        "VALUES (?, 'method', 'archetype|duo-mapping', 999)",
        (other,),
    )  # other league

    archetypes = method_archetypes(conn, lid)
    assert archetypes == {101: "duo-mapping", 103: "leech-train"}
