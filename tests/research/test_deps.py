from __future__ import annotations

import httpx

from poe2gp.config import Settings, load_settings
from poe2gp.research.deps import build_deps


def _client() -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})))


def _settings(**env: str) -> Settings:
    return load_settings(
        {"POE2GP_SECRET_KEY": "[REDACTED]", "POE2GP_DATA_DIR": "/tmp/poe2gp", **env}
    )


def test_build_deps_includes_chinese_by_default() -> None:
    deps = build_deps(_settings(), "local", _client(), _client())
    assert "chinese" in deps.search


def test_build_deps_chinese_toggle_off() -> None:
    deps = build_deps(_settings(POE2GP_RESEARCH_CHINESE="false"), "local", _client(), _client())
    assert "chinese" not in deps.search
