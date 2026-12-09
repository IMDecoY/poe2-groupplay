"""Admin edit/unlock page tests (T6.4)."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

import pytest

from poe2gp import db, kb

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

    from poe2gp.config import Settings


@pytest.fixture
def seeded(settings: Settings) -> dict[str, int]:
    """Two leagues plus entities in each."""
    conn = db.connect(settings.db_path)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?, ?, ?, ?, ?)",
            ("rites", "Forbidden Rites", "current", "https://poe2db.example", "Rites"),
        )
        league_a = int(cur.lastrowid)
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?, ?, ?, ?, ?)",
            ("oldsc", "Old Softcore", "legacy", "https://poe2db.example", "Old"),
        )
        league_b = int(cur.lastrowid)
        return {
            "a": league_a,
            "b": league_b,
            "build_a": kb.create_build(conn, league_a, name="Lich", role="carry", status="active"),
            "method_a": kb.create_method(conn, league_a, name="Breach", status="active"),
            "fact_a": kb.create_fact(
                conn, league_a, topic="Breachstones", statement="Drops from breaches."
            ),
            "build_b": kb.create_build(conn, league_b, name="Other", status="active"),
        }
    finally:
        conn.close()


def _row(settings: Settings, sql: str, *vals: object) -> sqlite3.Row | None:
    conn = db.connect(settings.db_path)
    try:
        return conn.execute(sql, vals).fetchone()
    finally:
        conn.close()


def _post(client: TestClient, url: str, data: dict[str, str]) -> object:
    payload = {"csrf_token": client.csrf_token, **data}  # type: ignore[attr-defined]
    return client.post(url, data=payload, follow_redirects=False)


def test_edit_locks(admin_client: TestClient, settings: Settings, seeded: dict[str, int]) -> None:
    url = f"/l/rites/builds/{seeded['build_a']}/edit"
    resp = admin_client.get(url)
    assert resp.status_code == 200
    assert "Locked" not in resp.text

    resp = _post(
        admin_client,
        url,
        {
            "name": "Lich",
            "role": "carry",
            "class_name": "Death Knight",
            "ascendancy": "",
            "summary": "Updated summary",
            "playstyle": "",
            "pob_url": "",
            "status": "active",
        },
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/l/rites/builds/{seeded['build_a']}"

    row = _row(settings, "SELECT summary, locked FROM builds WHERE id = ?", seeded["build_a"])
    assert row is not None
    assert row["summary"] == "Updated summary"
    assert row["locked"] == 1

    resp = admin_client.get(url)
    assert (
        "Locked: research will only attach new sources, never overwrite these fields" in resp.text
    )


def test_edit_member_403(member_client: TestClient, seeded: dict[str, int]) -> None:
    url = f"/l/rites/builds/{seeded['build_a']}/edit"
    assert member_client.get(url).status_code == 403
    resp = _post(member_client, url, {"name": "Lich", "role": "carry", "status": "active"})
    assert resp.status_code == 403


def test_edit_csrf_required(admin_client: TestClient, seeded: dict[str, int]) -> None:
    url = f"/l/rites/builds/{seeded['build_a']}/edit"
    resp = admin_client.post(
        url, data={"name": "Lich", "role": "carry", "status": "active"}, follow_redirects=False
    )
    assert resp.status_code == 403


def test_edit_bad_enum_400(
    admin_client: TestClient, settings: Settings, seeded: dict[str, int]
) -> None:
    url = f"/l/rites/builds/{seeded['build_a']}/edit"
    resp = _post(admin_client, url, {"name": "Lich", "role": "wizard", "status": "active"})
    assert resp.status_code == 400
    assert "Role must be one of" in resp.text
    row = _row(settings, "SELECT role FROM builds WHERE id = ?", seeded["build_a"])
    assert row is not None and row["role"] == "carry"


def test_unlock(admin_client: TestClient, settings: Settings, seeded: dict[str, int]) -> None:
    url = f"/l/rites/methods/{seeded['method_a']}/edit"
    _post(
        admin_client,
        url,
        {
            "name": "Breach",
            "summary": "",
            "atlas_setup": "",
            "profit_claim": "",
            "party_size_min": "",
            "party_size_max": "",
            "status": "active",
        },
    )
    row = _row(settings, "SELECT locked FROM farm_methods WHERE id = ?", seeded["method_a"])
    assert row is not None and row["locked"] == 1

    resp = _post(admin_client, f"/l/rites/methods/{seeded['method_a']}/unlock", {})
    assert resp.status_code == 303
    assert resp.headers["location"] == url

    row = _row(settings, "SELECT locked FROM farm_methods WHERE id = ?", seeded["method_a"])
    assert row is not None and row["locked"] == 0


def test_edit_cross_league_404(admin_client: TestClient, seeded: dict[str, int]) -> None:
    assert admin_client.get(f"/l/rites/builds/{seeded['build_b']}/edit").status_code == 404
    resp = _post(
        admin_client,
        f"/l/rites/builds/{seeded['build_b']}/edit",
        {"name": "X", "role": "carry", "status": "active"},
    )
    assert resp.status_code == 404
    assert admin_client.get("/l/rites/builds/9999/edit").status_code == 404


def test_edit_mechanic_status(
    admin_client: TestClient, settings: Settings, seeded: dict[str, int]
) -> None:
    fid = seeded["fact_a"]
    resp = _post(
        admin_client,
        f"/l/rites/mechanics/{fid}/edit",
        {"topic": "Breachstones", "statement": "Drops from breaches.", "status": "verified"},
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/l/rites/mechanics"
    row = _row(settings, "SELECT status, locked FROM mechanics_facts WHERE id = ?", fid)
    assert row is not None
    assert row["status"] == "verified"
    assert row["locked"] == 1

    resp = _post(
        admin_client,
        f"/l/rites/mechanics/{fid}/edit",
        {"topic": "Breachstones", "statement": "Drops from breaches.", "status": "nope"},
    )
    assert resp.status_code == 400


def test_edit_unknown_kind_404(admin_client: TestClient, seeded: dict[str, int]) -> None:
    assert admin_client.get(f"/l/rites/items/{seeded['build_a']}/edit").status_code == 404
