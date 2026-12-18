from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from poe2gp.app import create_app
from poe2gp.config import Settings, load_settings


@pytest.fixture(autouse=True)
def _no_keyword_archetypes(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Legacy tests use method names like "Aurabot Duo" as plain data: keep them unclustered.

    Archetype keyword clustering is covered (un-patched) by tests/research/test_cluster.py.
    """
    if request.module.__name__.endswith("test_cluster"):
        return
    from poe2gp.research import taxonomy

    monkeypatch.setattr(taxonomy, "classify_text", lambda texts: taxonomy.OTHER)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return load_settings(
        {
            "POE2GP_SECRET_KEY": "test-secret-key",
            "POE2GP_DATA_DIR": str(tmp_path),
            # no background poe.ninja price job in tests (tests that need it enable it explicitly)
            "POE2GP_PRICE_REFRESH": "false",
        }
    )


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as c:
        yield c


def _logged_in_client(settings: Settings, username: str, *, is_admin: bool) -> Iterator[TestClient]:
    from poe2gp import auth, db

    with TestClient(create_app(settings)) as c:
        conn = db.connect(settings.db_path)
        try:
            uid = auth.create_user(conn, username, "correct-horse-battery", is_admin=is_admin)
            token = auth.create_session(conn, uid)
            csrf = conn.execute(
                "SELECT csrf_token FROM sessions WHERE user_id = ?", (uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        c.cookies.set(auth.SESSION_COOKIE, token)
        c.csrf_token = csrf  # type: ignore[attr-defined]
        yield c


@pytest.fixture
def admin_client(settings: Settings) -> Iterator[TestClient]:
    """TestClient logged in as an admin; ``.csrf_token`` holds the session CSRF token."""
    yield from _logged_in_client(settings, "boss", is_admin=True)


@pytest.fixture
def member_client(settings: Settings) -> Iterator[TestClient]:
    """TestClient logged in as a member; ``.csrf_token`` holds the session CSRF token."""
    yield from _logged_in_client(settings, "pal", is_admin=False)


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real DNS in tests: every public-looking name resolves to a global address."""
    from poe2gp.research import netguard

    monkeypatch.setattr(netguard, "resolve_host", lambda host: ["93.184.216.34"])
