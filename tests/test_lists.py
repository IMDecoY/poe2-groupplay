"""Methods and builds list pages: sorting, filters, htmx partials, empty states."""

from __future__ import annotations

import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

from poe2gp import db, kb
from poe2gp.config import Settings

NAME_RE = re.compile(r'class="name-cell">\s*<a href="[^"]+">([^<]+)</a>')


def _conn(settings: Settings) -> sqlite3.Connection:
    return db.connect(settings.db_path)


def _names(html: str) -> list[str]:
    return NAME_RE.findall(html)


@pytest.fixture
def league(settings: Settings) -> int:
    db.init_db(settings)
    conn = _conn(settings)
    try:
        cur = conn.execute(
            "INSERT INTO leagues (slug, name, status) VALUES ('lst', 'List', 'current')"
        )
        return int(cur.lastrowid)
    finally:
        conn.close()


@pytest.fixture
def methods(member_client: TestClient, league: int) -> None:
    conn = _conn(member_client.app.state.settings)
    try:
        rows = [
            ("Alpha", ["delirium"], 2, 4, 5.0, 0.9, "2026-01-01T00:00:00Z", "active"),
            ("Bravo", ["breach"], 3, 6, 1.0, 0.5, "2026-03-01T00:00:00Z", "active"),
            (
                "Charlie",
                ["delirium", "breach"],
                6,
                6,
                None,
                0.7,
                "2026-02-01T00:00:00Z",
                "carried-over",
            ),
            ("Delta", ["delirium"], 2, 6, 9.0, 0.99, "2026-04-01T00:00:00Z", "outdated"),
        ]
        for name, mech, lo, hi, div, conf, seen, status in rows:
            kb.create_method(
                conn,
                league,
                name=name,
                mechanics_json=mech,
                party_size_min=lo,
                party_size_max=hi,
                est_div_per_hour=div,
                confidence=conf,
                first_seen_at=seen,
                status=status,
            )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def builds(member_client: TestClient, league: int) -> None:
    conn = _conn(member_client.app.state.settings)
    try:
        rows = [
            ("Ann", "Witch", "Lich", "carry", "low", None, 3, 0.9, "active", "Ice Nova"),
            ("Bob", "Warrior", "Titan", "aurabot", "mid", 4, 1, 0.5, "active", "Blasphemy"),
            ("Cid", "Ranger", "Deadeye", "support", "high", 1, 7, 0.7, "carried-over", "Barrage"),
            ("Dan", "Witch", "Infernalist", "carry", "high", None, 0, 0.99, "outdated", None),
        ]
        for name, cls, asc, role, budget, pmin, pobs, conf, status, skill in rows:
            bid = kb.create_build(
                conn,
                league,
                name=name,
                class_name=cls,
                ascendancy=asc,
                role=role,
                budget_tier=budget,
                party_size_min=pmin,
                confidence=conf,
                status=status,
            )
            conn.execute("UPDATE builds SET pob_count = ? WHERE id = ?", (pobs, bid))
            if skill:
                kb.set_build_skills(conn, bid, [{"skill_name": skill}])
        conn.commit()
    finally:
        conn.close()


M = "/l/lst/methods"
B = "/l/lst/builds"


@pytest.mark.parametrize(
    ("sort", "direction", "expected"),
    [
        ("name", "asc", ["Alpha", "Bravo", "Charlie"]),
        ("name", "desc", ["Charlie", "Bravo", "Alpha"]),
        ("mechanics", "asc", ["Bravo", "Alpha", "Charlie"]),
        ("mechanics", "desc", ["Charlie", "Alpha", "Bravo"]),
        ("party", "asc", ["Alpha", "Bravo", "Charlie"]),
        ("party", "desc", ["Charlie", "Bravo", "Alpha"]),
        ("div", "desc", ["Alpha", "Bravo", "Charlie"]),  # missing value always last
        ("div", "asc", ["Bravo", "Alpha", "Charlie"]),
        ("confidence", "desc", ["Alpha", "Charlie", "Bravo"]),
        ("confidence", "asc", ["Bravo", "Charlie", "Alpha"]),
        ("first_seen", "desc", ["Bravo", "Charlie", "Alpha"]),
        ("first_seen", "asc", ["Alpha", "Charlie", "Bravo"]),
    ],
)
def test_methods_sort(
    member_client: TestClient, methods: None, sort: str, direction: str, expected: list[str]
) -> None:
    r = member_client.get(M, params={"sort": sort, "dir": direction})
    assert r.status_code == 200
    assert _names(r.text) == expected
    assert 'aria-sort="%s"' % ("ascending" if direction == "asc" else "descending") in r.text


def test_methods_default_and_invalid_sort(member_client: TestClient, methods: None) -> None:
    default = _names(member_client.get(M).text)
    assert default == ["Alpha", "Charlie", "Bravo"]  # confidence desc
    bad = member_client.get(M, params={"sort": "nonsense; DROP", "dir": "sideways"})
    assert bad.status_code == 200
    assert _names(bad.text) == default
    assert "3 methods" in bad.text


def test_methods_sort_links_keep_filters(member_client: TestClient, methods: None) -> None:
    html = member_client.get(M, params={"mechanic": "delirium", "sort": "name"}).text
    assert re.search(r'href="/l/lst/methods\?[^"]*mechanic=delirium[^"]*sort=confidence', html)
    # the active column offers the opposite direction
    assert re.search(r'href="[^"]*sort=name&amp;dir=desc"|href="[^"]*sort=name&dir=desc"', html)


def test_methods_filters(member_client: TestClient, methods: None) -> None:
    assert sorted(_names(member_client.get(M, params={"mechanic": "breach"}).text)) == [
        "Bravo",
        "Charlie",
    ]
    assert _names(member_client.get(M, params={"party": "2"}).text) == ["Alpha"]
    assert sorted(_names(member_client.get(M, params={"party": "6"}).text)) == ["Bravo", "Charlie"]
    assert _names(member_client.get(M, params={"q": "brav"}).text) == ["Bravo"]
    junk = member_client.get(M, params={"party": "x", "old": "1", "group_only": "1"})
    assert junk.status_code == 200 and len(_names(junk.text)) == 3


def test_methods_search_matches_aliases(
    member_client: TestClient, league: int, methods: None
) -> None:
    conn = _conn(member_client.app.state.settings)
    try:
        mid = conn.execute("SELECT id FROM farm_methods WHERE name = 'Bravo'").fetchone()[0]
        conn.execute(
            "INSERT INTO entity_aliases (league_id, entity_type, entity_id, alias_norm)"
            " VALUES (?, 'method', ?, 'zebra rush')",
            (league, mid),
        )
        conn.commit()
    finally:
        conn.close()
    assert _names(member_client.get(M, params={"q": "zebra"}).text) == ["Bravo"]


def test_methods_outdated_toggle(member_client: TestClient, methods: None) -> None:
    assert "Delta" not in member_client.get(M).text
    with_outdated = member_client.get(M, params={"outdated": "1"}).text
    assert "Delta" in with_outdated and "4 methods" in with_outdated
    assert "checked" in with_outdated


def test_methods_columns_and_chips(member_client: TestClient, methods: None) -> None:
    html = member_client.get(M).text
    for head in ("Method", "Mechanics", "Party size", "Div/h", "Confidence", "First seen"):
        assert f">{head}<" in html
    assert not re.search(r"<th[^>]*>\s*<a[^>]*>Group<", html)
    assert "2–4" in html and "0.90" in html and "2026-01-01" in html
    assert 'class="chip"' in html
    assert 'class="table-wrap"' in html


def test_methods_htmx_partial_vs_full(member_client: TestClient, methods: None) -> None:
    full = member_client.get(M)
    assert "<html" in full.text and 'id="list-results"' in full.text
    partial = member_client.get(M, headers={"HX-Request": "true"})
    assert "<html" not in partial.text and "<table" in partial.text
    assert "3 methods" in partial.text
    restore = member_client.get(
        M, headers={"HX-Request": "true", "HX-History-Restore-Request": "true"}
    )
    assert "<html" in restore.text


def test_methods_empty_states(member_client: TestClient, league: int) -> None:
    assert "No farming methods yet" in member_client.get(M).text
    assert "0 methods" in member_client.get(M).text


def test_methods_empty_filter_state(member_client: TestClient, methods: None) -> None:
    html = member_client.get(M, params={"q": "nothing-like-this"}).text
    assert "No methods match these filters" in html and "0 methods" in html


@pytest.mark.parametrize(
    ("sort", "direction", "expected"),
    [
        ("name", "asc", ["Ann", "Bob", "Cid"]),
        ("name", "desc", ["Cid", "Bob", "Ann"]),
        ("class", "asc", ["Cid", "Bob", "Ann"]),
        ("class", "desc", ["Ann", "Bob", "Cid"]),
        ("role", "asc", ["Bob", "Ann", "Cid"]),
        ("role", "desc", ["Cid", "Ann", "Bob"]),
        ("skill", "asc", ["Cid", "Bob", "Ann"]),
        ("skill", "desc", ["Ann", "Bob", "Cid"]),
        ("budget", "asc", ["Ann", "Bob", "Cid"]),
        ("budget", "desc", ["Cid", "Bob", "Ann"]),
        ("pob", "desc", ["Cid", "Ann", "Bob"]),
        ("pob", "asc", ["Bob", "Ann", "Cid"]),
        ("confidence", "desc", ["Ann", "Cid", "Bob"]),
        ("confidence", "asc", ["Bob", "Cid", "Ann"]),
    ],
)
def test_builds_sort(
    member_client: TestClient, builds: None, sort: str, direction: str, expected: list[str]
) -> None:
    r = member_client.get(B, params={"sort": sort, "dir": direction})
    assert r.status_code == 200
    assert _names(r.text) == expected


def test_builds_default_and_invalid_sort(member_client: TestClient, builds: None) -> None:
    default = _names(member_client.get(B).text)
    assert default == ["Ann", "Cid", "Bob"]
    bad = member_client.get(B, params={"sort": "zzz", "dir": "up"})
    assert _names(bad.text) == default
    assert "3 builds" in bad.text


def test_builds_filters(member_client: TestClient, builds: None) -> None:
    assert _names(member_client.get(B, params={"role": "carry"}).text) == ["Ann"]
    assert _names(member_client.get(B, params={"ascendancy": "Titan"}).text) == ["Bob"]
    assert _names(member_client.get(B, params={"budget": "high"}).text) == ["Cid"]
    assert _names(member_client.get(B, params={"budget": "bogus"}).text) == ["Ann", "Cid", "Bob"]
    # carry/solo role or party_size_min = 1
    assert sorted(_names(member_client.get(B, params={"solo": "1"}).text)) == ["Ann", "Cid"]
    assert _names(member_client.get(B, params={"q": "bo"}).text) == ["Bob"]
    assert _names(member_client.get(B, params={"class_name": "Ranger"}).text) == ["Cid"]


def test_builds_outdated_toggle(member_client: TestClient, builds: None) -> None:
    assert "Dan" not in member_client.get(B).text
    html = member_client.get(B, params={"outdated": "1"}).text
    assert "Dan" in html and "4 builds" in html


def test_builds_columns_and_values(member_client: TestClient, builds: None) -> None:
    html = member_client.get(B).text
    for head in (
        "Build",
        "Class / Ascendancy",
        "Role",
        "Main skill",
        "Budget",
        "PoBs",
        "Confidence",
    ):
        assert head in html
    assert "Group play only" not in html
    assert "Ice Nova" in html and "Lich" in html
    assert 'aria-sort="descending"' in html


def test_builds_partial_and_empty(member_client: TestClient, builds: None, league: int) -> None:
    partial = member_client.get(B, headers={"HX-Request": "true"})
    assert "<html" not in partial.text and "<table" in partial.text
    assert "No builds match these filters" in member_client.get(B, params={"q": "zzz"}).text


def test_builds_empty_league(member_client: TestClient, league: int) -> None:
    html = member_client.get(B).text
    assert "No builds yet" in html and "0 builds" in html


def test_partial_syncs_form_sort_state(member_client: TestClient, methods: None) -> None:
    partial = member_client.get(
        M, params={"sort": "name", "dir": "asc"}, headers={"HX-Request": "true"}
    ).text
    assert 'id="f-sort"' in partial and 'value="name"' in partial and "hx-swap-oob" in partial
    assert "hx-swap-oob" not in member_client.get(M).text


@pytest.mark.parametrize("path", [M, B])
def test_lists_vary_on_htmx(
    member_client: TestClient, methods: None, builds: None, path: str
) -> None:
    for headers in ({}, {"HX-Request": "true"}):
        r = member_client.get(path, headers=headers)
        assert "HX-Request" in r.headers["vary"]
        assert r.headers["cache-control"] == "no-cache"


def test_status_param_ignored_and_junk_party_not_filtered(
    member_client: TestClient, methods: None
) -> None:
    assert _names(member_client.get(M, params={"status": "rejected"}).text) == [
        "Alpha",
        "Charlie",
        "Bravo",
    ]
    html = member_client.get(M, params={"party": "abc"}).text
    assert "reset filters" not in html
    assert "reset filters" in member_client.get(M, params={"party": "3"}).text
