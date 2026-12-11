from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from poe2gp.config import ConfigError, load_settings


def test_healthz(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_big_static_json_is_gzipped_when_requested(client: TestClient) -> None:
    resp = client.get("/static/tree/0_5.json", headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in resp.headers["vary"]
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.headers["cache-control"] == "public, max-age=86400"
    assert isinstance(resp.json(), dict)  # httpx transparently decodes it
    # the compressed body is much smaller than the plain file and really is gzip
    raw = client.get("/static/tree/0_5.json", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in raw.headers
    assert raw.json() == resp.json()
    assert int(resp.headers.get("content-length", "0")) < len(raw.content) // 2


@pytest.mark.parametrize("path", ["/healthz", "/login", "/static/tree/0_5.json", "/nope"])
def test_nosniff_on_every_response(client: TestClient, path: str) -> None:
    resp = client.get(path)
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers.get_list("x-content-type-options") == ["nosniff"]


def test_small_responses_are_not_gzipped(client: TestClient) -> None:
    resp = client.get("/healthz", headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert "content-encoding" not in resp.headers


def test_login_page_is_gzipped_and_still_decodes(client: TestClient) -> None:
    resp = client.get("/login", headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"
    assert "<form" in resp.text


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
