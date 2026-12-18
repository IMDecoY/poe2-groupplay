from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from poe2gp import db, notify, trends
from poe2gp.config import Settings, load_settings

FIXTURE = Path(__file__).parent / "fixtures" / "ninja_build_index_state.json"
NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)


def _fixture_payload() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _make_db(tmp_path: Path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "trends.db")
    db.migrate(conn)
    conn.execute(
        "INSERT INTO leagues (id, slug, name, status) VALUES (1, 'poeasy', 'PoEasy', 'current')"
    )
    return conn


def _make_settings(tmp_path: Path, **extra: str) -> Settings:
    env = {"POE2GP_SECRET_KEY": "x", "POE2GP_DATA_DIR": str(tmp_path), **extra}
    return load_settings(env)


@pytest.fixture
def league() -> dict:
    return {"id": 1, "slug": "poeasy", "name": "PoEasy", "ninja_url": "pl88735"}


def _client_with(payload: dict | None = None, status: int = 200) -> tuple[httpx.Client, list]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if status >= 400:
            return httpx.Response(status)
        return httpx.Response(200, json=payload if payload is not None else _fixture_payload())

    return httpx.Client(transport=httpx.MockTransport(handler)), requests


def test_snapshot(league: dict, tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    client, requests = _client_with()
    assert trends.snapshot_ninja_classes(conn, client, league, NOW) == 11
    assert requests[0].url == trends.BUILD_INDEX_URL
    assert requests[0].headers["user-agent"] == "poe2-groupplay/0.1"
    kinds = conn.execute(
        "SELECT kind, key, value FROM metric_snapshots WHERE league_id = 1"
    ).fetchall()
    totals = [r for r in kinds if r["kind"] == "ninja_total"]
    assert len(totals) == 1 and totals[0]["key"] == "total"
    assert len(kinds) - 1 == 10  # one row per class stat
    # Second call on the same UTC day is skipped.
    assert trends.snapshot_ninja_classes(conn, client, league, NOW + timedelta(hours=1)) == 0
    assert len(requests) == 1


def test_snapshot_http_error(league: dict, tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    client, _ = _client_with(status=503)
    assert trends.snapshot_ninja_classes(conn, client, league, NOW) == 0
    assert conn.execute("SELECT COUNT(*) FROM metric_snapshots").fetchone()[0] == 0


def _insert_snapshot(conn: sqlite3.Connection, taken_at: str, key: str, value: float) -> None:
    conn.execute(
        "INSERT INTO metric_snapshots (league_id, taken_at, kind, key, value)"
        " VALUES (1, ?, 'ninja_class_share', ?, ?)",
        (taken_at, key, value),
    )


def test_class_risers(league: dict, tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    old = (NOW - timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for key, value in (("Warrior", 10.0), ("Ranger", 20.0), ("Witch", 30.0), ("Druid", 5.0)):
        _insert_snapshot(conn, old, key, value)
    for key, value in (("Warrior", 13.0), ("Ranger", 20.5), ("Witch", 29.0), ("Druid", 10.0)):
        _insert_snapshot(conn, trends._iso_z(NOW), key, value)
    risers = trends.class_risers(conn, 1, NOW, days=3, min_delta=1.0)
    assert [r["class"] for r in risers] == ["Druid", "Warrior"]
    assert risers[0] == {"class": "Druid", "before": 5.0, "after": 10.0, "delta": 5.0}
    assert risers[1]["delta"] == pytest.approx(3.0)


def test_emerging_requires_two_verified_recent_sources(league: dict, tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    conn.execute(
        "INSERT INTO builds (id, league_id, slug, name, trend_score)"
        " VALUES (7, 1, 'hot-build', 'Hot Build', 5.0)"
    )
    recent = trends._iso_z(NOW - timedelta(hours=10))
    stale = trends._iso_z(NOW - timedelta(days=5))
    for source_id, url, verified, published in (
        (1, "http://a", 1.0, recent),  # verified, recent
        (2, "http://b", 0.5, recent),  # recent but not verified
        (3, "http://c", 1.0, stale),  # verified but old
    ):
        conn.execute("INSERT INTO sources (id, url, kind) VALUES (?, ?, 'other')", (source_id, url))
        conn.execute(
            "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
            " quote_verified, published_at) VALUES (?, 1, 'build', 7, ?, ?)",
            (source_id, verified, published),
        )
    assert trends.emerging_entities(conn, 1, NOW) == []
    conn.execute("INSERT INTO sources (id, url, kind) VALUES (4, 'http://d', 'other')")
    conn.execute(
        "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
        " quote_verified, published_at) VALUES (4, 1, 'build', 7, 1.0, ?)",
        (recent,),
    )
    emerging = trends.emerging_entities(conn, 1, NOW)
    assert emerging == [
        {
            "entity_type": "build",
            "id": 7,
            "name": "Hot Build",
            "trend_score": 5.0,
            "sources_72h": 2,
        }
    ]


def test_watch_single_source_not_emerging(tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    conn.execute(
        "INSERT INTO builds (id, league_id, slug, name, trend_score)"
        " VALUES (7, 1, 'early-build', 'Early Build', 1.5)"
    )
    conn.execute("INSERT INTO sources (id, url, kind) VALUES (1, 'http://a', 'other')")
    conn.execute(
        "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
        " quote_verified, published_at) VALUES (1, 1, 'build', 7, 1.0, ?)",
        (trends._iso_z(NOW - timedelta(days=2)),),
    )
    emerging = trends.emerging_entities(conn, 1, NOW, threshold=1.5)
    assert emerging == []
    watch = trends.watch_entities(conn, 1, NOW, min_trend=1.5)
    assert watch == [
        {
            "entity_type": "build",
            "id": 7,
            "name": "Early Build",
            "trend_score": 1.5,
            "sources_7d": 1,
        }
    ]


def test_watch_seven_day_window(tmp_path: Path) -> None:
    """A claim 5 days old is on watch (not emerging); one 8 days old is in neither."""
    conn = _make_db(tmp_path)
    conn.execute(
        "INSERT INTO builds (id, league_id, slug, name, trend_score)"
        " VALUES (7, 1, 'old-build', 'Old Build', 1.5)"
    )
    conn.execute("INSERT INTO sources (id, url, kind) VALUES (1, 'http://a', 'other')")
    conn.execute(
        "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
        " quote_verified, published_at) VALUES (1, 1, 'build', 7, 1.0, ?)",
        (trends._iso_z(NOW - timedelta(days=5)),),
    )
    assert trends.emerging_entities(conn, 1, NOW, threshold=1.5) == []
    watch = trends.watch_entities(conn, 1, NOW, min_trend=1.5)
    assert [e["name"] for e in watch] == ["Old Build"]
    assert watch[0]["sources_7d"] == 1
    assert trends.watch_entities(conn, 1, NOW, min_trend=1.5, emerging_ids={("build", 7)}) == []
    conn.execute(
        "UPDATE claims SET published_at = ? WHERE entity_id = 7",
        (trends._iso_z(NOW - timedelta(days=8)),),
    )
    assert trends.emerging_entities(conn, 1, NOW, threshold=1.5) == []
    assert trends.watch_entities(conn, 1, NOW, min_trend=1.5) == []


def test_watch_excludes_emerging(tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    conn.execute(
        "INSERT INTO builds (id, league_id, slug, name, trend_score)"
        " VALUES (7, 1, 'hot-build', 'Hot Build', 5.0)"
    )
    recent = trends._iso_z(NOW - timedelta(hours=6))
    for source_id in (1, 2):
        conn.execute(
            "INSERT INTO sources (id, url, kind) VALUES (?, ?, 'other')",
            (source_id, f"http://s{source_id}"),
        )
        conn.execute(
            "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
            " quote_verified, published_at) VALUES (?, 1, 'build', 7, 1.0, ?)",
            (source_id, recent),
        )
    emerging = trends.emerging_entities(conn, 1, NOW, threshold=2.0)
    assert [e["name"] for e in emerging] == ["Hot Build"]
    assert trends.watch_entities(conn, 1, NOW, min_trend=2.0) == []


def test_watch_ignores_undated_claims(tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    conn.execute(
        "INSERT INTO builds (id, league_id, slug, name, trend_score)"
        " VALUES (7, 1, 'undated-build', 'Undated Build', 1.5)"
    )
    conn.execute("INSERT INTO sources (id, url, kind) VALUES (1, 'http://a', 'other')")
    conn.execute(
        "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
        " quote_verified) VALUES (1, 1, 'build', 7, 1.0)"
    )
    assert trends.watch_entities(conn, 1, NOW, min_trend=1.5) == []


def test_solo_method_does_not_trend(tmp_path: Path) -> None:
    """Only group-play methods trend (spec D5): solo methods are ignored by emerging
    and watch even with the same trend, verified sources and recency."""
    conn = _make_db(tmp_path)
    conn.execute(
        "INSERT INTO farm_methods (id, league_id, slug, name, trend_score,"
        " group_score, party_size_min, party_size_max)"
        " VALUES (10, 1, 'solo-farm', 'Solo Farm', 4.0, 0.1, 1, 1),"
        " (11, 1, 'party-farm', 'Party Farm', 4.0, 0.8, 2, 6),"
        " (12, 1, 'solo-watch', 'Solo Watch', 4.0, 0.1, 1, 1),"
        " (13, 1, 'party-watch', 'Party Watch', 4.0, 0.8, 2, 6)"
    )
    recent = trends._iso_z(NOW - timedelta(hours=10))
    old = trends._iso_z(NOW - timedelta(days=4))
    conn.execute("INSERT INTO sources (id, url, kind) VALUES (1, 'http://a', 'other')")
    conn.execute("INSERT INTO sources (id, url, kind) VALUES (2, 'http://b', 'other')")
    for entity_id, published in ((10, recent), (11, recent), (12, old), (13, old)):
        for source_id in (1, 2):
            conn.execute(
                "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
                " quote_verified, published_at) VALUES (?, 1, 'method', ?, 1.0, ?)",
                (source_id, entity_id, published),
            )
    assert [e["name"] for e in trends.emerging_entities(conn, 1, NOW)] == ["Party Farm"]
    assert [e["name"] for e in trends.watch_entities(conn, 1, NOW, min_trend=4.0)] == [
        "Party Watch"
    ]


def _seed_emerging(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO farm_methods (id, league_id, slug, name, trend_score, group_score)"
        " VALUES (3, 1, 'delirium', 'Delirium Farms', 4.0, 0.8)"
    )
    recent = trends._iso_z(NOW - timedelta(hours=10))
    for source_id in (1, 2):
        conn.execute(
            "INSERT INTO sources (id, url, kind) VALUES (?, ?, 'other')",
            (source_id, f"http://s{source_id}"),
        )
        conn.execute(
            "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
            " quote_verified, published_at) VALUES (?, 1, 'method', 3, 1.0, ?)",
            (source_id, recent),
        )


def test_alert_once(tmp_path: Path, league: dict) -> None:
    conn = _make_db(tmp_path)
    _seed_emerging(conn)
    settings = _make_settings(tmp_path, POE2GP_NTFY_URL="http://ntfy.local/topic")
    client, requests = _client_with()
    assert notify.alert_emerging(conn, settings, client, league, NOW, base_url="http://site") == 1
    assert len(requests) == 1
    assert str(requests[0].url) == "http://ntfy.local/"
    body = json.loads(requests[0].content)
    assert body["topic"] == "topic"
    assert body["title"] == "Emerging in PoEasy: Delirium Farms"
    assert body["tags"] == ["crossed_swords"]
    assert body["click"] == "http://site/l/poeasy/methods/3"
    assert notify.alert_emerging(conn, settings, client, league, NOW, base_url="http://site") == 0
    assert len(requests) == 1


def test_alert_discord_payload_truncated(tmp_path: Path, league: dict) -> None:
    conn = _make_db(tmp_path)
    _seed_emerging(conn)
    conn.execute("UPDATE farm_methods SET name = ? WHERE id = 3", ("X" * 5000,))
    settings = _make_settings(tmp_path, POE2GP_DISCORD_WEBHOOK="http://discord.local/hook")
    captured: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.content)
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert notify.alert_emerging(conn, settings, client, league, NOW, base_url="http://site") == 1
    payload = json.loads(captured[0])
    assert len(payload["content"]) <= 1900
    assert payload["content"].startswith("**Emerging in PoEasy:")


def test_alert_no_channels_does_not_mark(tmp_path: Path, league: dict) -> None:
    conn = _make_db(tmp_path)
    _seed_emerging(conn)
    settings = _make_settings(tmp_path)
    client, requests = _client_with()
    assert notify.alert_emerging(conn, settings, client, league, NOW, base_url="http://site") == 0
    assert requests == []
    assert conn.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'alert.%'").fetchone()[0] == 0


def test_alert_non_ascii_title(tmp_path: Path, league: dict) -> None:
    """An em dash in the title used to raise UnicodeEncodeError (ntfy Title header)."""
    conn = _make_db(tmp_path)
    _seed_emerging(conn)
    conn.execute("UPDATE farm_methods SET name = ? WHERE id = 3", ("Delirium \u2014 Farms",))
    settings = _make_settings(
        tmp_path,
        POE2GP_NTFY_URL="http://ntfy.local/topic",
        POE2GP_DISCORD_WEBHOOK="http://discord.local/hook",
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert notify.alert_emerging(conn, settings, client, league, NOW, base_url="http://site") == 1
    assert len(seen) == 2
    assert "\u2014" in json.loads(seen[0].content)["title"]
    assert json.loads(seen[1].content)["allowed_mentions"] == {"parse": []}


def test_alert_failure_does_not_leak_secrets(
    tmp_path: Path, league: dict, caplog: pytest.LogCaptureFixture
) -> None:
    conn = _make_db(tmp_path)
    _seed_emerging(conn)
    settings = _make_settings(
        tmp_path,
        POE2GP_NTFY_URL="http://ntfy.local/secret-topic",
        POE2GP_DISCORD_WEBHOOK="http://discord.local/api/webhooks/1/SECRET-TOKEN",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "discord" in request.url.host:
            return httpx.Response(500)
        raise httpx.ConnectError("boom", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with caplog.at_level("DEBUG"):
        assert (
            notify.alert_emerging(conn, settings, client, league, NOW, base_url="http://site") == 0
        )
    assert "SECRET-TOKEN" not in caplog.text
    assert "secret-topic" not in caplog.text
    assert "HTTP 500" in caplog.text
    # nothing was delivered, so the entity is retried next time
    assert conn.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'alert.%'").fetchone()[0] == 0


def test_snapshot_skips_malformed_rows(league: dict, tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    payload = {
        "leagueBuilds": [
            "junk",
            {
                "leagueUrl": "pl88735",
                "total": 100,
                "statistics": [
                    {"class": "Witch", "percentage": 12.5},
                    {"class": "Monk"},
                    {"class": "Ranger", "percentage": "lots"},
                    {"percentage": 3},
                    "bad",
                ],
            },
        ]
    }
    client, _ = _client_with(payload)
    assert trends.snapshot_ninja_classes(conn, client, league, NOW) == 2
    keys = {r["key"] for r in conn.execute("SELECT key FROM metric_snapshots")}
    assert keys == {"total", "Witch"}
    for bad in ([], {"leagueBuilds": "x"}, {"leagueBuilds": None}):
        client, _ = _client_with(bad)  # type: ignore[arg-type]
        assert trends.snapshot_ninja_classes(conn, client, league, NOW + timedelta(days=1)) == 0


def test_emerging_parses_mixed_timestamp_formats(tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    conn.execute(
        "INSERT INTO builds (id, league_id, slug, name, trend_score) VALUES (7, 1, 'b', 'B', 5.0)"
    )
    inside = NOW - timedelta(hours=5)
    # offset form, date-only form and Z form: string comparison would get these wrong
    stamps = [
        inside.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        inside.strftime("%Y-%m-%dT%H:%M:%S.123456+00:00"),
        (NOW - timedelta(days=30)).strftime("%Y-%m-%d"),
        "garbage",
    ]
    for i, ts in enumerate(stamps):
        conn.execute("INSERT INTO sources (id, url, kind) VALUES (?, ?, 'other')", (i + 1, f"u{i}"))
        conn.execute(
            "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
            " quote_verified, published_at) VALUES (?, 1, 'build', 7, 1.0, ?)",
            (i + 1, ts),
        )
    result = trends.emerging_entities(conn, 1, NOW)
    assert [e["sources_72h"] for e in result] == [2]


def test_emerging_ignores_created_at_fallback(tmp_path: Path) -> None:
    conn = _make_db(tmp_path)
    conn.execute(
        "INSERT INTO builds (id, league_id, slug, name, trend_score) VALUES (7, 1, 'b', 'B', 1.0)"
    )
    recent = trends._iso_z(NOW - timedelta(hours=10))
    # Two sources whose only published_at is on the claim... but wait: claims with no date
    # at all (source undated, claim undated) must not count via created_at.
    for source_id in (1, 2):
        conn.execute(
            "INSERT INTO sources (id, url, kind) VALUES (?, ?, 'other')",
            (source_id, f"u{source_id}"),
        )
        conn.execute(
            "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
            " quote_verified, published_at) VALUES (?, 1, 'build', 7, 1.0, NULL)",
            (source_id,),
        )
    assert trends.emerging_entities(conn, 1, NOW) == []
    # A recent source-level date makes it count even when the claim has none.
    conn.execute("UPDATE sources SET published_at = ? WHERE id = 1", (recent,))
    assert [e["sources_72h"] for e in trends.emerging_entities(conn, 1, NOW, threshold=0.0)] == [1]


def test_nerfed_source_does_not_corroborate(tmp_path: Path) -> None:
    """One good verified source plus one verified nerfed/outdated source is not emerging."""
    conn = _make_db(tmp_path)
    conn.execute(
        "INSERT INTO builds (id, league_id, slug, name, trend_score)"
        " VALUES (7, 1, 'hot-build', 'Hot Build', 5.0)"
    )
    recent = trends._iso_z(NOW - timedelta(hours=5))
    for sid, stance in ((1, None), (2, " Nerfed "), (3, "outdated")):
        conn.execute(
            f"INSERT INTO sources (id, url, kind) VALUES ({sid}, 'http://s{sid}', 'other')"
        )
        data = json.dumps({"stance": stance} if stance else {})
        conn.execute(
            "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
            " quote_verified, published_at, data_json) VALUES (?, 1, 'build', 7, 1.0, ?, ?)",
            (sid, recent, data),
        )
    assert trends.emerging_entities(conn, 1, NOW) == []
    watch = trends.watch_entities(conn, 1, NOW, min_trend=1.5)
    assert [(e["name"], e["sources_7d"]) for e in watch] == [("Hot Build", 1)]
    # a second neutral source makes it emerging again
    conn.execute("INSERT INTO sources (id, url, kind) VALUES (4, 'http://s4', 'other')")
    conn.execute(
        "INSERT INTO claims (source_id, league_id, entity_type, entity_id,"
        " quote_verified, published_at, data_json) VALUES (4, 1, 'build', 7, 1.0, ?, '{}')",
        (recent,),
    )
    assert [e["sources_72h"] for e in trends.emerging_entities(conn, 1, NOW)] == [2]
