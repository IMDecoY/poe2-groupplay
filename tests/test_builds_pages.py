"""Tests for the builds listing and detail pages."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from poe2gp import db, kb
from poe2gp.config import Settings


def _conn(settings: Settings) -> sqlite3.Connection:
    return db.connect(settings.db_path)


@pytest.fixture
def seeded(settings: Settings) -> dict[str, int]:
    """Two leagues: current 'rites' (with trade_id + ninja_url) and legacy 'olds' (no ninja)."""
    db.init_db(settings)
    conn = _conn(settings)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?, ?, ?, ?, ?)",
            ("rites", "Forbidden Rites", "current", "rites-league", "RitesTrade"),
        )
        rites = int(cur.lastrowid)
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?, ?, ?, ?, ?)",
            ("oldlc", "Old League", "legacy", "old-league", "OldLeague"),
        )
        olds = int(cur.lastrowid)
    finally:
        conn.close()
    return {"rites": rites, "olds": olds}


def test_build_filters(member_client: TestClient, seeded: dict[str, int]) -> None:
    conn = _conn(member_client.app.state.settings)
    try:
        kb.create_build(
            conn,
            seeded["rites"],
            name="Carry Build",
            role="carry",
            class_name="Drider",
            confidence=0.9,
            group_score=0.8,
            trend_score=0.0,
            status="active",
        )
        kb.create_build(
            conn,
            seeded["rites"],
            name="Solo Culler",
            role="solo",
            class_name="Monk",
            confidence=0.9,
            group_score=0.1,
            trend_score=0.0,
            status="active",
        )
        conn.commit()
    finally:
        conn.close()
    base = "/l/rites/builds"
    page = member_client.get(base)
    assert page.status_code == 200
    assert "Carry Build" in page.text
    # the old group_only filter is gone: both builds show, stale params are ignored
    assert "Solo Culler" in page.text
    page = member_client.get(base, params={"group_only": "1"})
    assert "Solo Culler" in page.text
    page = member_client.get(base, params={"role": "carry"})
    assert "Carry Build" in page.text
    assert "Solo Culler" not in page.text
    page = member_client.get(base, params={"class_name": "Monk"})
    assert "Solo Culler" in page.text
    assert "Carry Build" not in page.text
    # the old status param is ignored (outdated builds have their own toggle)
    page = member_client.get(base, params={"status": "outdated"})
    assert "Carry Build" in page.text and "No builds match" not in page.text


def test_build_page_links(member_client: TestClient, seeded: dict[str, int]) -> None:
    conn = _conn(member_client.app.state.settings)
    try:
        build_id = kb.create_build(
            conn,
            seeded["rites"],
            name="Linky",
            class_name="Ranger",
            ascendancy="Deceiver",
            role="carry",
            confidence=0.5,
            group_score=0.5,
            trend_score=0.0,
            status="active",
        )
        kb.set_build_items(
            conn,
            build_id,
            [
                {
                    "slot": "weapon",
                    "item_name": "Worldcarver",
                    "base_type": "Greatsword",
                    "kind": "unique",
                    "priority": "core",
                },
                {
                    "slot": "amulet",
                    "item_name": "Staunch Body Amulet",
                    "kind": "rare",
                },
            ],
        )
        kb.set_build_skills(conn, build_id, [{"skill_name": "Lacerate"}])
        source_id = kb.upsert_source(
            conn,
            url="https://example.com/guide",
            kind="guide",
            title="Guide",
            published_at="2026-06-02",
        )
        kb.add_claim(
            conn,
            source_id=source_id,
            league_id=seeded["rites"],
            entity_type="build",
            entity_id=build_id,
            quote="strong party build",
            quote_verified=1.0,
            data={"party_evidence_verified": True},
        )
        conn.commit()
    finally:
        conn.close()
    page = member_client.get(f"/l/rites/builds/{build_id}")
    assert page.status_code == 200
    assert "Worldcarver" in page.text
    assert "Lacerate" in page.text
    assert "pathofexile.com/trade2/search/poe2/" in page.text
    assert "poe2db.tw/us/" in page.text
    assert "poe.ninja/poe2/builds/" in page.text
    assert "Find players on poe.ninja" in page.text
    ninja_line = next(line for line in page.text.splitlines() if "items=" in line)
    assert "Worldcarver" in ninja_line  # unique passes through to items=
    assert "Staunch" not in ninja_line  # rare is filtered out
    # sources block
    assert "example.com/guide" in page.text
    assert "strong party build" in page.text
    assert "badge-verified" in page.text
    assert "party evidence" in page.text


def test_legacy_time_machine_links(member_client: TestClient, seeded: dict[str, int]) -> None:
    conn = _conn(member_client.app.state.settings)
    try:
        build_id = kb.create_build(
            conn,
            seeded["olds"],
            name="Old Build",
            class_name="Druid",
            role="flex",
            confidence=0.5,
            group_score=0.5,
            status="active",
        )
        kb.set_build_skills(conn, build_id, [{"skill_name": "Flames"}])
        conn.commit()
    finally:
        conn.close()
    page = member_client.get(f"/l/oldlc/builds/{build_id}")
    assert page.status_code == 200
    assert "timemachine=week-1" in page.text
    assert "timemachine=week-4" in page.text
    # current league has no time-machine links
    conn = _conn(member_client.app.state.settings)
    try:
        cur_id = kb.create_build(
            conn,
            seeded["rites"],
            name="Cur Build",
            class_name="Druid",
            role="flex",
            confidence=0.5,
            group_score=0.5,
            status="active",
        )
        conn.commit()
    finally:
        conn.close()
    page = member_client.get(f"/l/rites/builds/{cur_id}")
    assert "timemachine" not in page.text


def test_pob_link_whitelisted(member_client: TestClient, seeded: dict[str, int]) -> None:
    conn = _conn(member_client.app.state.settings)
    try:
        evil = kb.create_build(
            conn,
            seeded["rites"],
            name="Evil Pob",
            role="carry",
            confidence=0.5,
            group_score=0.5,
            status="active",
            pob_url="https://evil.example/pob/abc",
        )
        good = kb.create_build(
            conn,
            seeded["rites"],
            name="Good Pob",
            role="carry",
            confidence=0.5,
            group_score=0.5,
            status="active",
            pob_url="https://pobb.in/xyz123",
        )
        conn.commit()
    finally:
        conn.close()
    page = member_client.get(f"/l/rites/builds/{evil}")
    assert "evil.example" not in page.text
    page = member_client.get(f"/l/rites/builds/{good}")
    assert "pobb.in/xyz123" in page.text


def test_build_cross_league_404(member_client: TestClient, seeded: dict[str, int]) -> None:
    conn = _conn(member_client.app.state.settings)
    try:
        build_id = kb.create_build(
            conn,
            seeded["rites"],
            name="Only Rites",
            role="carry",
            confidence=0.5,
            group_score=0.5,
            status="active",
        )
        conn.commit()
    finally:
        conn.close()
    assert member_client.get(f"/l/oldlc/builds/{build_id}").status_code == 404
    assert member_client.get(f"/l/rites/builds/{build_id}").status_code == 200
    assert member_client.get("/l/rites/builds/999999").status_code == 404


def test_build_escaping(member_client: TestClient, seeded: dict[str, int]) -> None:
    conn = _conn(member_client.app.state.settings)
    try:
        build_id = kb.create_build(
            conn,
            seeded["rites"],
            name='<script>alert("x")</script>',
            role="carry",
            class_name="Drider & Co",
            confidence=0.5,
            group_score=0.5,
            status="active",
            summary="<b>bold</b> & quoted",
        )
        kb.set_build_items(
            conn,
            build_id,
            [
                {"slot": "weapon", "item_name": "<Emblem>", "kind": "unique", "priority": "core"},
            ],
        )
        conn.commit()
    finally:
        conn.close()
    page = member_client.get(f"/l/rites/builds/{build_id}")
    assert page.status_code == 200
    assert "&lt;script&gt;" in page.text
    assert "<script>alert" not in page.text
    assert "Drider &amp; Co" in page.text
    assert "&lt;Emblem&gt;" in page.text
    listing = member_client.get("/l/rites/builds")
    assert "&lt;script&gt;" in listing.text
    assert "<script>alert" not in listing.text
