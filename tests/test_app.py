from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from poe2gp.config import ConfigError, load_settings


def test_healthz(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_config_requires_secret() -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_settings({})
    assert "POE2GP_SECRET_KEY" in str(excinfo.value)


def test_config_bad_backend() -> None:
    with pytest.raises(ConfigError):
        load_settings(
            {
                "POE2GP_SECRET_KEY": "x",
                "POE2GP_RESEARCH_BACKEND": "nope",
            }
        )


def test_config_bad_int() -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_settings(
            {
                "POE2GP_SECRET_KEY": "x",
                "POE2GP_RESEARCH_MAX_QUERIES": "abc",
            }
        )
    assert "POE2GP_RESEARCH_MAX_QUERIES" in str(excinfo.value)


def test_404_page(client: TestClient) -> None:
    resp = client.get("/nope")
    assert resp.status_code == 404
    assert "Page not found" in resp.text


def test_startup_creates_db(tmp_path: Path) -> None:
    from poe2gp.app import create_app

    s = load_settings({"POE2GP_SECRET_KEY": "x", "POE2GP_DATA_DIR": str(tmp_path)})
    with TestClient(create_app(s)):
        pass
    db = tmp_path / "poe2gp.db"
    assert db.exists()
    assert db.stat().st_size > 0
