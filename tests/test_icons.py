"""T33 U2b: the /icons/ cache proxy, catalog icon paths and the gear_view icon key."""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from poe2gp import gear_view, icons
from poe2gp.research.catalog import Catalog, CatalogEntry

PATH = "Art/2DItems/Belts/Uniques/Headhunter.webp"
BASE_PATH = "Art/2DItems/Belts/Basetypes/Belt09.webp"
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 24


class FakeUpstream:
    """Records fetched urls; answers with a canned response."""

    def __init__(
        self, body: bytes = WEBP, content_type: str = "image/webp", status: int = 200
    ) -> None:
        self.body, self.content_type, self.status = body, content_type, status
        self.urls: list[str] = []

    def __call__(self, url: str) -> icons.Upstream:
        self.urls.append(url)
        return icons.Upstream(self.status, self.content_type, self.body)


@pytest.fixture
def upstream() -> FakeUpstream:
    return FakeUpstream()


@pytest.fixture
def icon_client(
    member_client: TestClient,
    upstream: FakeUpstream,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    monkeypatch.setattr(icons, "known_icon_paths", lambda: frozenset({PATH, BASE_PATH}))
    member_client.app.state.icon_cache = icons.IconCache(tmp_path / "icons", upstream)  # type: ignore[attr-defined]
    return member_client


def test_allowed_path_fetched_once_then_cached(
    icon_client: TestClient, upstream: FakeUpstream, tmp_path: Path
) -> None:
    first = icon_client.get(f"/icons/{PATH}")
    second = icon_client.get(f"/icons/{PATH}")
    assert first.status_code == second.status_code == 200
    assert first.content == second.content == WEBP
    assert upstream.urls == ["https://cdn.poe2db.tw/image/" + PATH]
    cached = tmp_path / "icons" / (hashlib.sha256(PATH.encode()).hexdigest() + ".webp")
    assert cached.read_bytes() == WEBP
    assert not list((tmp_path / "icons").glob(".tmp-*"))  # no temp files left behind


def test_cache_headers_and_content_type(icon_client: TestClient) -> None:
    resp = icon_client.get(f"/icons/{PATH}")
    assert resp.headers["content-type"] == "image/webp"
    assert resp.headers["cache-control"] == "public, max-age=2592000, immutable"
    assert "set-cookie" not in resp.headers


def test_percent_encoded_catalog_path(
    member_client: TestClient,
    upstream: FakeUpstream,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spaced = "Art/2DItems/BodyArmours/Uniques/The%20Auspex.webp"
    monkeypatch.setattr(icons, "known_icon_paths", lambda: frozenset({spaced}))
    member_client.app.state.icon_cache = icons.IconCache(tmp_path / "icons", upstream)  # type: ignore[attr-defined]
    assert member_client.get("/icons/" + spaced).status_code == 200
    assert upstream.urls == ["https://cdn.poe2db.tw/image/" + spaced]
    # a literal "%20" in the decoded path (double encoding) is not the catalog's spaced path
    known = frozenset({spaced})
    assert icons.is_allowed(
        icons.canonical("Art/2DItems/BodyArmours/Uniques/The Auspex.webp"), known
    )
    assert not icons.is_allowed(icons.canonical(spaced), known)


@pytest.mark.parametrize(
    "url",
    [
        "/icons/Art/2DItems/Belts/Uniques/Other.webp",  # not in the catalog
        "/icons/art/2ditems/belts/uniques/headhunter.webp",  # exact match only
        "/icons/../../etc/passwd",
        "/icons/Art/2DItems/../Belts/Uniques/Headhunter.webp",
        "/icons/%2e%2e/%2e%2e/etc/passwd",
        "/icons//etc/passwd",
        "/icons/Art//2DItems/Belts/Uniques/Headhunter.webp",
        f"/icons/{PATH}?x=1",  # a query string is never part of the icon
        "/icons/",
    ],
)
def test_unknown_and_traversal_paths_404(
    icon_client: TestClient, upstream: FakeUpstream, url: str
) -> None:
    assert icon_client.get(url).status_code == 404
    assert upstream.urls == []


def test_login_required(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(icons, "known_icon_paths", lambda: frozenset({PATH}))
    resp = client.get(f"/icons/{PATH}", follow_redirects=False)
    assert resp.status_code in (303, 401)


@pytest.mark.parametrize(
    ("body", "content_type", "status"),
    [
        (b"<html>nope</html>", "text/html", 200),  # not an image
        (b"<html>nope</html>", "image/webp", 200),  # lies about the type
        (WEBP, "application/octet-stream", 200),
        (WEBP, "image/webp", 404),
        (WEBP, "image/webp", 500),
    ],
)
def test_bad_upstream_rejected(
    icon_client: TestClient, upstream: FakeUpstream, body: bytes, content_type: str, status: int
) -> None:
    upstream.body, upstream.content_type, upstream.status = body, content_type, status
    assert icon_client.get(f"/icons/{PATH}").status_code == 404
    assert not list(icon_client.app.state.icon_cache.directory.glob("*.webp"))  # type: ignore[attr-defined]


def test_size_cap_rejects_oversized_body(icon_client: TestClient, upstream: FakeUpstream) -> None:
    upstream.body = WEBP + b"\x00" * icons.MAX_ICON_BYTES
    assert icon_client.get(f"/icons/{PATH}").status_code == 404


def test_default_fetcher_stops_streaming_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    sent = {"chunks": 0}

    def chunks():  # type: ignore[no-untyped-def]
        for _ in range(100):
            sent["chunks"] += 1
            yield b"x" * 65536

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/webp"}, content=chunks())

    real = httpx.Client
    monkeypatch.setattr(
        icons.httpx,
        "Client",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    with pytest.raises(icons.IconTooLarge):
        icons.default_fetcher("ua")("https://cdn.poe2db.tw/image/x.webp")
    assert sent["chunks"] <= icons.MAX_ICON_BYTES // 65536 + 2


def test_negative_cache_for_an_hour(tmp_path: Path) -> None:
    now = [1_000_000.0]
    up = FakeUpstream(status=404)
    cache = icons.IconCache(tmp_path, up, clock=lambda: now[0])
    marker = tmp_path / (hashlib.sha256(PATH.encode()).hexdigest() + ".miss")
    import os

    assert cache.get(PATH) is None
    os.utime(marker, (now[0], now[0]))
    assert len(up.urls) == 1
    now[0] += 1800
    assert cache.get(PATH) is None and len(up.urls) == 1  # still negative-cached
    now[0] += 1900  # > 1 h since the failure
    up.status = 200
    result = cache.get(PATH)
    assert result is not None and result.read_bytes() == WEBP and len(up.urls) == 2
    assert not marker.exists()  # a success clears the marker


def test_fetch_errors_are_cached_as_misses(tmp_path: Path) -> None:
    calls: list[str] = []

    def boom(url: str) -> icons.Upstream:
        calls.append(url)
        raise OSError("connection refused")

    cache = icons.IconCache(tmp_path, boom)
    assert cache.get(PATH) is None and cache.get(PATH) is None
    assert len(calls) == 1


def test_concurrent_requests_fetch_once(tmp_path: Path) -> None:
    gate = threading.Event()
    calls: list[str] = []

    def slow(url: str) -> icons.Upstream:
        calls.append(url)
        gate.wait(2)
        return icons.Upstream(200, "image/webp", WEBP)

    cache = icons.IconCache(tmp_path, slow)
    results: list[Path | None] = []
    threads = [threading.Thread(target=lambda: results.append(cache.get(PATH))) for _ in range(6)]
    for t in threads:
        t.start()
    gate.set()
    for t in threads:
        t.join(5)
    assert len(calls) == 1
    assert len(results) == 6 and len({str(r) for r in results}) == 1
    assert results[0] is not None and results[0].read_bytes() == WEBP


def test_default_fetcher_has_an_overall_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "image/webp"}, content=iter([b"x"] * 50)
        )

    real = httpx.Client
    monkeypatch.setattr(
        icons.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    monkeypatch.setattr(icons, "FETCH_DEADLINE", -1.0)  # already over when the first chunk lands
    with pytest.raises(icons.IconTimeout):
        icons.default_fetcher("ua")("https://cdn.poe2db.tw/image/x.webp")


def test_busy_fetch_slots_return_none_without_negative_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(icons, "SLOT_WAIT", 0.05)
    up = FakeUpstream()
    cache = icons.IconCache(tmp_path, up)
    held = [icons._fetch_slots.acquire() for _ in range(icons.MAX_CONCURRENT_FETCHES)]
    try:
        assert cache.get(PATH) is None
    finally:
        for _ in held:
            icons._fetch_slots.release()
    assert up.urls == [] and not list(tmp_path.glob("*.miss"))
    result = cache.get(PATH)  # slots free again: it is fetched normally
    assert result is not None and up.urls != []


def test_circuit_breaker_after_five_upstream_failures(tmp_path: Path) -> None:
    now = [1_000_000.0]
    up = FakeUpstream(status=503)
    cache = icons.IconCache(tmp_path, up, clock=lambda: now[0])
    paths = [f"Art/2DItems/Belts/Uniques/B{i}.webp" for i in range(8)]
    for p in paths[:5]:
        assert cache.get(p) is None
    assert len(up.urls) == 5
    assert cache.get(paths[5]) is None and len(up.urls) == 5  # open: not fetched
    assert len(list(tmp_path.glob("*.miss"))) == 5  # nothing recorded for the skipped one
    up.status = 200
    now[0] += icons.BREAKER_PAUSE + 1
    result = cache.get(paths[5])
    assert result is not None and len(up.urls) == 6
    assert cache.get(paths[6]) is not None  # a success keeps it closed


def test_missing_icon_404s_do_not_open_the_breaker(tmp_path: Path) -> None:
    up = FakeUpstream(status=404)
    cache = icons.IconCache(tmp_path, up)
    for i in range(8):
        assert cache.get(f"Art/X/{i}.webp") is None
    assert len(up.urls) == 8


def test_global_fetch_limit_is_four() -> None:
    assert icons.MAX_CONCURRENT_FETCHES == 4


# ------------------------------------------------------------------------ catalog + gear_view

CATALOG = Catalog(
    [
        CatalogEntry(kind="unique", name="Headhunter", base_type="Heavy Belt", icon=PATH),
        CatalogEntry(kind="unique", name="Pictureless", base_type="Heavy Belt"),
        CatalogEntry(kind="base", name="Heavy Belt", category="Belts", icon=BASE_PATH),
        CatalogEntry(kind="base", name="Vile Robe", category="Body Armours"),
        CatalogEntry(kind="tablet", name="Breach Tablet", icon="Art/T/Breach.webp"),
    ]
)
MODS = '{"implicits": [], "explicits": ["+1 to Life"]}'


def test_catalog_icon_paths_and_roundtrip() -> None:
    assert CATALOG.icon_paths() == {PATH, BASE_PATH, "Art/T/Breach.webp"}
    assert CATALOG.lookup("heavy belt", "base") is not None
    assert CATALOG.lookup("Heavy Belt") is not None  # kind-less lookup reaches bases too
    assert CATALOG.by_kind("base")[0].to_dict()["icon"] == BASE_PATH


def test_gear_view_card_icon_unique_base_and_none() -> None:
    unique = gear_view.item_card("Headhunter", kind="unique", mods=MODS, catalog=CATALOG)
    assert unique is not None and unique["icon"] == "/icons/" + PATH
    # a unique without its own picture falls back to its base type's icon
    plain = gear_view.item_card("Pictureless", kind="unique", mods=MODS, catalog=CATALOG)
    assert plain is not None and plain["icon"] == "/icons/" + BASE_PATH
    rare = gear_view.item_card(
        "Doom Loop", base_type="Heavy Belt", kind="rare", mods=MODS, catalog=CATALOG
    )
    assert rare is not None and rare["icon"] == "/icons/" + BASE_PATH
    no_icon = gear_view.item_card(
        "Doom Loop", base_type="Vile Robe", kind="rare", mods=MODS, catalog=CATALOG
    )
    assert no_icon is not None and no_icon["icon"] is None
    unknown = gear_view.item_card("Doom Loop", base_type="Nope", kind="rare", mods=MODS)
    assert unknown is not None and unknown["icon"] is None


def test_item_icon_helper_for_the_paperdoll() -> None:
    assert gear_view.item_icon("X", base_type="Heavy Belt", kind="rare", catalog=CATALOG) == (
        "/icons/" + BASE_PATH
    )
    assert gear_view.item_icon("Breach Tablet", kind="tablet", catalog=CATALOG) == (
        "/icons/Art/T/Breach.webp"
    )
    assert gear_view.item_icon("X", kind="rare", catalog=CATALOG) is None
    assert gear_view.item_icon("Headhunter", kind="unique", catalog=None) is None


def test_every_bundled_icon_path_is_allowed_by_the_proxy() -> None:
    from poe2gp.research.catalog import load_catalog

    known = load_catalog().icon_paths()
    assert len(known) > 1000
    assert all(icons.is_allowed(p, known) for p in known)
