"""Methods page group-play filter and badges (spec D4/D4a, criteria A6-A8)."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from poe2gp import db, kb

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

SLUG = "grp-league"


def _open(client: TestClient) -> sqlite3.Connection:
    return db.connect(client.app.state.settings.db_path)


def _league(conn: sqlite3.Connection, slug: str = SLUG) -> int:
    conn.execute(
        "INSERT INTO leagues (slug, name, status, ninja_url, trade_id) VALUES (?, ?, ?, ?, ?)",
        (slug, slug.replace("-", " ").title(), "current", slug, f"{slug}-trade"),
    )
    row = conn.execute("SELECT id FROM leagues WHERE slug = ?", (slug,)).fetchone()
    assert row is not None
    return int(row[0])


def _seed(conn: sqlite3.Connection, league_id: int) -> None:
    kb.create_method(
        conn,
        league_id,
        name="Group Delirium Farms",
        mechanics_json=["delirium"],
        summary="Run delirium maps with a group.",
        party_size_min=3,
        party_size_max=6,
        confidence=0.9,
        group_score=0.8,
        trend_score=0.0,
        first_seen_at="2026-01-15T00:00:00Z",
    )
    kb.create_method(
        conn,
        league_id,
        name="Solo Mapping",
        mechanics_json=["mapping"],
        summary="Solo clear.",
        confidence=0.95,
        group_score=0.1,
        trend_score=0.0,
        first_seen_at="2026-01-20T00:00:00Z",
    )
    kb.create_method(
        conn,
        league_id,
        name="Mystery Strategy",
        mechanics_json=["mapping"],
        summary="Nobody says how big the party is.",
        confidence=0.5,
        group_score=0.3,
        trend_score=0.0,
        first_seen_at="2026-01-25T00:00:00Z",
    )
    kb.create_method(
        conn,
        league_id,
        name="Group Breach Farms",
        mechanics_json=["breach"],
        summary="Breach runs with a party.",
        party_size_min=2,
        party_size_max=4,
        confidence=0.6,
        group_score=0.7,
        trend_score=0.0,
        first_seen_at="2026-01-18T00:00:00Z",
    )
    kb.create_method(
        conn,
        league_id,
        name="Pinnacle Carry Service",
        mechanics_json=["uber"],
        summary="Carried pinnacle bosses.",
        participation="service",
        confidence=0.7,
        group_score=0.9,
        trend_score=0.0,
        first_seen_at="2026-01-10T00:00:00Z",
    )
    kb.create_method(
        conn,
        league_id,
        name="Solo Boost Service",
        mechanics_json=["uber"],
        summary="Boosted solo characters.",
        participation="service",
        confidence=0.4,
        group_score=0.1,
        trend_score=0.0,
        first_seen_at="2026-01-12T00:00:00Z",
    )


def test_methods_page_lists_solo_and_group(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed(conn, lid)
    conn.close()

    page = member_client.get(f"/l/{SLUG}/methods")
    assert page.status_code == 200
    # A6: solo and group methods both listed (services hidden)
    assert "Group Delirium Farms" in page.text
    assert "Solo Mapping" in page.text
    assert "Pinnacle Carry Service" not in page.text
    # (a) default sort is confidence desc: the 0.95 solo method comes first
    assert page.text.index("Solo Mapping") < page.text.index("Group Delirium Farms")


def test_group_filter_keeps_only_group(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed(conn, lid)
    conn.close()

    page = member_client.get(f"/l/{SLUG}/methods", params={"group": "1"})
    assert page.status_code == 200
    # A7: only the group method is listed
    assert "Group Delirium Farms" in page.text
    assert "Solo Mapping" not in page.text
    assert "Mystery Strategy" not in page.text


def test_group_filter_survives_sort(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed(conn, lid)
    conn.close()

    page = member_client.get(f"/l/{SLUG}/methods", params={"group": "1", "sort": "name"})
    assert page.status_code == 200
    # A7: the filter is kept while sorting by name
    assert "Group Delirium Farms" in page.text
    assert "Solo Mapping" not in page.text
    assert 'name="group" value="1"' in page.text  # the form keeps the checkbox checked


def test_play_badges_render(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed(conn, lid)
    conn.close()

    page = member_client.get(f"/l/{SLUG}/methods")
    assert page.status_code == 200
    # A8: Group / Solo / ? badges per row
    assert 'class="badge play-group"' in page.text
    assert ">Group<" in page.text
    assert 'class="badge play-solo"' in page.text
    assert ">Solo<" in page.text
    assert 'class="badge play-unknown" title="Group size unclear"' in page.text


def test_group_filter_empty_message(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    kb.create_method(
        conn,
        lid,
        name="Solo Mapping",
        mechanics_json=["mapping"],
        summary="Solo clear.",
        confidence=0.9,
        group_score=0.1,
        trend_score=0.0,
        first_seen_at="2026-01-15T00:00:00Z",
    )
    conn.close()

    page = member_client.get(f"/l/{SLUG}/methods", params={"group": "1"})
    assert "No group-play methods yet." in page.text


def test_group_filter_sorts_by_name(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed(conn, lid)
    conn.close()

    page = member_client.get(
        f"/l/{SLUG}/methods", params={"group": "1", "sort": "name", "dir": "asc"}
    )
    assert page.status_code == 200
    # (b) the two group methods list alphabetically, the solo one is hidden
    assert "Group Breach Farms" in page.text
    assert "Group Delirium Farms" in page.text
    assert "Solo Mapping" not in page.text
    assert page.text.index("Group Breach Farms") < page.text.index("Group Delirium Farms")


def test_sort_link_keeps_group_filter(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed(conn, lid)
    conn.close()

    page = member_client.get(f"/l/{SLUG}/methods", params={"group": "1"})
    assert page.status_code == 200
    # (c) a column header href contains both sort= and group=1
    assert 'href="/l/' in page.text
    header_hrefs = [h for h in page.text.split('href="') if "sort=" in h.split('"')[0]]
    assert header_hrefs and all("group=1" in h for h in header_hrefs)


def test_htmx_partial_respects_group_filter(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed(conn, lid)
    conn.close()

    page = member_client.get(
        f"/l/{SLUG}/methods", params={"group": "1"}, headers={"HX-Request": "true"}
    )
    assert page.status_code == 200
    # (d) the partial keeps the group filter
    assert "<html" not in page.text
    assert "Group Delirium Farms" in page.text
    assert "Solo Mapping" not in page.text


def test_group_plus_query_empty_state(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed(conn, lid)
    conn.close()

    page = member_client.get(f"/l/{SLUG}/methods", params={"group": "1", "q": "heist"})
    assert page.status_code == 200
    # (e) another active filter means the normal filtered empty state
    assert "No methods match these filters." in page.text
    assert "No group-play methods yet." not in page.text


def test_hidden_services_count_with_group_filter(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed(conn, lid)  # 1 group service + 1 solo service
    conn.close()

    plain = member_client.get(f"/l/{SLUG}/methods")
    assert "2 carry services hidden" in plain.text
    # (f) with group=1 only the group-labelled service counts
    grouped = member_client.get(f"/l/{SLUG}/methods", params={"group": "1"})
    assert "1 carry service hidden" in grouped.text
    assert "2 carry services hidden" not in grouped.text


def test_services_toggle_keeps_group_filter(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    _seed(conn, lid)
    conn.close()

    page = member_client.get(f"/l/{SLUG}/methods", params={"group": "1"})
    assert page.status_code == 200
    # the "show carry services" link keeps group=1 (and other params)
    assert "group=1" in page.text
    assert "services=1" in page.text
    with_services = member_client.get(f"/l/{SLUG}/methods", params={"group": "1", "services": "1"})
    assert "Pinnacle Carry Service" in with_services.text
    assert "Solo Mapping" not in with_services.text  # still group-only
