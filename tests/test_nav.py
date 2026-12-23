"""Nav links in the base layout."""

from __future__ import annotations

from fastapi.testclient import TestClient

from poe2gp import db


def _league(client: TestClient) -> None:
    conn = db.connect(client.app.state.settings.db_path)  # type: ignore[attr-defined]
    try:
        conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES ('navleague', 'Nav League', 'current')"
        )
    finally:
        conn.close()


def test_nav_links_member_and_admin(member_client: TestClient, admin_client: TestClient) -> None:
    _league(member_client)
    html = member_client.get("/l/navleague/emerging").text
    for section in ("methods", "builds", "emerging", "backtest", "sources", "group"):
        assert f'href="/l/navleague/{section}"' in html
    assert 'href="/l/navleague/emerging" class="active"' in html
    assert "/l/navleague/research" not in html
    assert "/admin/users" not in html

    admin_html = admin_client.get("/l/navleague/emerging").text
    assert 'href="/l/navleague/research"' in admin_html
    assert 'href="/admin/users"' in admin_html


def test_nav_shows_planner(member_client: TestClient) -> None:
    _league(member_client)
    html = member_client.get("/l/navleague/emerging").text
    assert 'href="/l/navleague/planner"' in html and ">Planner</a>" in html
    # it sits right after Craft
    assert html.index('href="/l/navleague/craft"') < html.index('href="/l/navleague/planner"')
    planner = member_client.get("/l/navleague/planner").text
    assert 'href="/l/navleague/planner" class="active"' in planner
