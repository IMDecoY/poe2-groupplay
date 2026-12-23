from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from poe2gp.trade_stats import CACHE_NAME, load_stats, stat_id_for

FIXTURES = Path(__file__).parent / "fixtures" / "trade"


def test_stat_id_for() -> None:
    index = load_stats(FIXTURES / "stats.json")
    assert index.stat_id_for("+75% to Cold Resistance") == "explicit.stat_4220027924"
    # ranges and decimals normalise to "#"; the leading "+" is stripped
    assert index.stat_id_for("70-75% to Cold Resistance") == "explicit.stat_4220027924"
    assert index.stat_id_for("+1.5% to Cold Resistance") == "explicit.stat_4220027924"
    # negative lines match the same entry (the sign is the caller's business)
    assert index.stat_id_for("-10% to Cold Resistance") == "explicit.stat_4220027924"
    # case-sensitive
    assert index.stat_id_for("+75% to cold resistance") is None
    # two explicit entries say "# to Spirit" -> ambiguous
    assert index.stat_id_for("+5 to Spirit") is None
    # wrong group / unknown text
    assert index.stat_id_for("+75% to Cold Resistance", group="pseudo") is None
    assert index.stat_id_for("+75% to Attack Speed", group="nope") is None
    # the module-level default was set by load_stats
    assert stat_id_for("+75% to Cold Resistance") == "explicit.stat_4220027924"


def test_load_stats_client_cache(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        assert request.url.path == "/api/trade2/data/stats"
        return httpx.Response(
            200, json=json.loads((FIXTURES / "stats.json").read_text(encoding="utf-8"))
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    index = load_stats(client, data_dir=tmp_path)
    assert calls["n"] == 1
    assert (tmp_path / CACHE_NAME).is_file()
    assert index.stat_id_for("+75% to Cold Resistance") == "explicit.stat_4220027924"
    # cached for 24 h: no second HTTP call
    load_stats(client, data_dir=tmp_path)
    assert calls["n"] == 1
    # stale cache -> refetch
    load_stats(client, data_dir=tmp_path, ttl_s=-1.0)
    assert calls["n"] == 2


def test_load_stats_validates_before_caching(tmp_path: Path) -> None:
    from poe2gp.trade_api import TradeError

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": "nope"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(TradeError):
        load_stats(client, data_dir=tmp_path)
    assert not (tmp_path / CACHE_NAME).exists()  # the bad payload was not cached


def test_load_stats_data_dir_from_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            200, json=json.loads((FIXTURES / "stats.json").read_text(encoding="utf-8"))
        )

    monkeypatch.setenv("POE2GP_SECRET_KEY", "test-secret")
    monkeypatch.setenv("POE2GP_DATA_DIR", str(tmp_path))
    index = load_stats(httpx.Client(transport=httpx.MockTransport(handler)))
    assert calls["n"] == 1
    assert (tmp_path / CACHE_NAME).is_file()
    assert index.stat_id_for("+75% to Cold Resistance") == "explicit.stat_4220027924"


def test_load_stats_missing_index_raises() -> None:
    import poe2gp.trade_stats as ts

    ts._set_index(None)
    with pytest.raises(RuntimeError, match="load_stats"):
        ts.stat_id_for("+75% to Cold Resistance")
    load_stats(FIXTURES / "stats.json")
    assert ts.stat_id_for("+75% to Cold Resistance") == "explicit.stat_4220027924"


def test_stats_429_records_the_penalty_before_raising() -> None:
    from poe2gp import trade_api, trade_stats

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={
                "Retry-After": "7",
                "x-rate-limit-ip": "1:10:60",
                "x-rate-limit-ip-state": "2:10:60",
            },
        )

    limiter = trade_api.RateLimiter()
    original = trade_stats.LIMITER
    trade_stats.LIMITER = limiter
    try:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(trade_api.TradeError):
            trade_stats._throttled_get(client)
        assert limiter.wait_time(trade_stats.STATS_POLICY) >= 59.0  # the server's penalty
    finally:
        trade_stats.LIMITER = original
