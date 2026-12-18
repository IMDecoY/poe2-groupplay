"""Header navigation, user menu and the league overview page."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient

from poe2gp import db, kb, tracker, trends
from poe2gp.config import Settings

HOME = "/l/ov/"


def _conn(client: TestClient) -> sqlite3.Connection:
    return db.connect(client.app.state.settings.db_path)  # type: ignore[attr-defined]


@pytest.fixture
def league(member_client: TestClient) -> int:
    conn = _conn(member_client)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES ('ov', 'Ovl', 'current')"
        )
        return int(cur.lastrowid)
    finally:
        conn.close()


def _seed(client: TestClient, league_id: int) -> None:
    conn = _conn(client)
    try:
        for i in range(7):
            kb.create_method(
                conn,
                league_id,
                name=f"Farm {i}",
                mechanics_json=["breach", "ritual"],
                party_size_min=2,
                party_size_max=6,
                est_div_per_hour=3.5 if i == 0 else None,
                confidence=0.9 - i * 0.1,
                status="outdated" if i == 6 else "active",
            )
        kb.create_method(conn, league_id, name="Gone", confidence=0.99, status="outdated")
        for role, names in {
            "carry": ["C1", "C2", "C3"],
            "aurabot": ["A1"],
            "support": ["S1"],
            "banner": ["B1"],
        }.items():
            for j, name in enumerate(names):
                bid = kb.create_build(
                    conn,
                    league_id,
                    name=name,
                    role=role,
                    ascendancy="Lich",
                    confidence=0.9 - j * 0.1,
                    status="active",
                )
                conn.execute("UPDATE builds SET pob_count = 4 WHERE id = ?", (bid,))
        conn.commit()
    finally:
        conn.close()


def _section(html: str, title: str) -> str:
    m = re.search(
        rf"<section[^>]*>\s*<header[^>]*>\s*<h2[^>]*>{re.escape(title)}</h2>.*?</section>",
        html,
        re.S,
    )
    assert m, f"section {title!r} missing"
    return m.group(0)


def test_more_menu_member_vs_admin(
    member_client: TestClient, admin_client: TestClient, league: int
) -> None:
    html = member_client.get(HOME).text
    pop = re.search(r'<div class="menu-pop" role="group" aria-label="More">(.*?)</div>', html, re.S)
    assert pop
    assert 'href="/l/ov/backtest"' in pop.group(1) and 'href="/l/ov/sources"' in pop.group(1)
    assert "Research" not in pop.group(1) and "Leagues" not in pop.group(1)
    assert "/admin/" not in html
    assert "Mechanics" not in html and 'href="/l/ov/mechanics"' not in html
    for label in ("Overview", "Methods", "Builds", "Emerging", "Group"):
        assert f">{label}</a>" in html
    admin = admin_client.get(HOME).text
    pop = re.search(
        r'<div class="menu-pop" role="group" aria-label="More">(.*?)</div>', admin, re.S
    )
    assert pop
    for target in ("/l/ov/research", "/admin/leagues", "/admin/users"):
        assert f'href="{target}"' in pop.group(1)


def test_more_highlighted_inside_its_section(member_client: TestClient, league: int) -> None:
    assert 'class="menu more-menu active"' in member_client.get("/l/ov/backtest").text
    assert 'class="menu more-menu"' in member_client.get("/l/ov/methods").text


def test_mechanics_route_still_works(member_client: TestClient, league: int) -> None:
    assert member_client.get("/l/ov/mechanics").status_code == 200


def test_user_menu_has_post_logout_with_csrf(
    member_client: TestClient, admin_client: TestClient, league: int
) -> None:
    html = member_client.get(HOME).text
    assert 'class="menu user-menu"' in html
    assert re.search(r'<span class="avatar"[^>]*>P</span>', html)
    form = re.search(r'<form method="post" action="/logout".*?</form>', html, re.S)
    assert form and 'name="csrf_token" value="' in form.group(0)
    assert 'value=""' not in form.group(0)
    assert 'href="/account"' in html
    user_pop = html.split('class="menu-pop menu-pop-right"')[1]
    assert "/admin/users" not in user_pop
    assert 'href="/admin/users"' in admin_client.get(HOME).text.split("menu-pop-right")[1]


def test_logged_out_shows_login_button(client: TestClient) -> None:
    html = client.get("/invite/doesnotexist").text
    assert 'class="btn-login" href="/login"' in html
    assert "user-menu" not in html
    assert 'class="btn-login"' not in client.get("/login").text


def test_overview_sections_with_data(member_client: TestClient, league: int) -> None:
    _seed(member_client, league)
    html = member_client.get(HOME).text
    farms = _section(html, "Best group farms right now")
    assert farms.count('class="rank-name"') == 5
    assert "Farm 0" in farms and "Farm 4" in farms and "Farm 5" not in farms
    assert "Farm 6" not in farms and "Gone" not in farms  # outdated hidden
    assert farms.index("Farm 0") < farms.index("Farm 1")
    assert "3.5 div/h" in farms and "1–6" not in farms and "2–6" in farms
    assert 'class="conf"' in farms
    assert "All methods" in farms and 'href="/l/ov/methods"' in farms
    builds = _section(html, "Top builds by role")
    assert "C1" in builds and "C2" in builds and "C3" not in builds  # top 2 per role
    for role in ("carry", "aurabot", "support", "banner"):
        assert f"role-{role}" in builds
    assert builds.index("role-carry") < builds.index("role-aurabot") < builds.index("role-support")
    assert "4 PoBs" in builds and "see all" in builds
    main = html.split("<main")[1]
    assert "Sources" not in main and "Research" not in main  # no sources/research blocks


def test_overview_farms_skip_solo_method(member_client: TestClient, league: int) -> None:
    """Spec D5: the overview's top methods only consider group-play methods, even
    when a solo method has higher confidence."""
    _seed(member_client, league)
    conn = _conn(member_client)
    try:
        kb.create_method(
            conn,
            league,
            name="Solo Farm",
            party_size_min=1,
            party_size_max=1,
            group_score=0.1,
            confidence=0.99,
            status="active",
        )
        conn.commit()
    finally:
        conn.close()
    farms = _section(member_client.get(HOME).text, "Best group farms right now")
    assert "Solo Farm" not in farms
    assert "Farm 0" in farms
    assert "All methods" in farms


def test_overview_empty_states(member_client: TestClient, league: int) -> None:
    html = member_client.get(HOME).text
    assert "No farming methods yet" in _section(html, "Best group farms right now")
    assert "No builds yet" in _section(html, "Top builds by role")
    assert "Nothing is trending" in _section(html, "Emerging &amp; watch")
    group = _section(html, "My group")
    assert "not in a group" in group and 'href="/l/ov/group"' in group
    assert "see all" in group


def test_overview_emerging_panel(
    member_client: TestClient, league: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(member_client, league)
    row: dict[str, Any] = {
        "entity_type": "method",
        "id": 1,
        "name": "Farm 0",
        "trend_score": 2.5,
        "sources_72h": 3,
    }
    monkeypatch.setattr(trends, "emerging_entities", lambda *a, **k: [row])
    monkeypatch.setattr(
        trends,
        "watch_entities",
        lambda *a, **k: [
            {"entity_type": "build", "id": 2, "name": "C2", "trend_score": 1.2, "sources_7d": 1}
        ],
    )
    hot = _section(member_client.get(HOME).text, "Emerging &amp; watch")
    assert 'href="/l/ov/methods/1"' in hot and 'href="/l/ov/builds/2"' in hot
    assert "emerging" in hot and "watch" in hot and "2.5" in hot


def test_overview_my_group(member_client: TestClient, league: int) -> None:
    _seed(member_client, league)
    conn = _conn(member_client)
    try:
        uid = conn.execute("SELECT id FROM users WHERE username = 'pal'").fetchone()[0]
        gid = tracker.create_group(conn, league, "Crew", uid)
        tracker.create_character(
            conn, uid, league, group_id=gid, name="Zed", class_name="Witch", level=90, role="carry"
        )
        mid = conn.execute("SELECT id FROM farm_methods WHERE name = 'Farm 0'").fetchone()[0]
        for day in (1, 2, 3, 4):
            conn.execute(
                "INSERT INTO farm_sessions (league_id, group_id, method_id, started_at,"
                " duration_min, total_value_div) VALUES (?, ?, ?, ?, 60, 2.5)",
                (league, gid, mid, f"2026-12-0{day}T10:00:00Z"),
            )
        conn.commit()
    finally:
        conn.close()
    group = _section(member_client.get(HOME).text, "My group")
    assert "Crew" in group and "Zed" in group and "lvl 90" in group
    assert group.count("Farm 0") == 3  # last three sessions only
    assert "2026-12-04" in group and "2026-12-01" not in group


def test_research_line_is_admin_only(
    member_client: TestClient, admin_client: TestClient, league: int
) -> None:
    conn = _conn(member_client)
    try:
        conn.execute(
            "INSERT INTO research_runs (league_id, backend, status) VALUES (?, 'local', 'done')",
            (league,),
        )
        conn.commit()
    finally:
        conn.close()
    assert "Last research run" not in member_client.get(HOME).text
    assert "Last research run" in admin_client.get(HOME).text


def test_overview_requires_login(client: TestClient, settings: Settings) -> None:
    resp = client.get("/l/anything/", follow_redirects=False)
    assert resp.status_code == 303
