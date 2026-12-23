"""Page tests for the methods list and detail routes (K1)."""

from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from poe2gp import db, kb
from poe2gp.config import Settings

SLUG = "test-league"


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


def _group_method(conn: sqlite3.Connection, league_id: int) -> int:
    return kb.create_method(
        conn,
        league_id,
        name="Group Delirium Farms",
        mechanics_json=["delirium"],
        summary="Run delirium maps with a group.",
        atlas_setup="Delirium + maps.",
        party_size_min=3,
        party_size_max=6,
        profit_claim="high div/h",
        est_div_per_hour=12.0,
        confidence=0.9,
        group_score=0.8,
        trend_score=0.0,
        first_seen_at="2026-01-15T00:00:00Z",
    )


def test_methods_list_sorted_and_filtered(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    group_id = _group_method(conn, lid)
    kb.create_method(
        conn,
        lid,
        name="Solo Mapping",
        mechanics_json=["mapping"],
        summary="Solo clear.",
        confidence=0.95,
        group_score=0.1,
        trend_score=0.0,
        first_seen_at="2026-01-20T00:00:00Z",
    )
    kb.set_method_roles(
        conn,
        group_id,
        [
            {"role": "carry", "count": 1, "build_hint": "any carry"},
            {"role": "aurabot", "count": 2},
        ],
    )
    conn.close()

    default = member_client.get(f"/l/{SLUG}/methods")
    assert default.status_code == 200
    assert "Group Delirium Farms" in default.text
    assert "Solo Mapping" in default.text  # the group-only filter is gone
    assert "carry×1, aurabot×2" in default.text
    assert "3–6" in default.text
    assert "2026-01-15" in default.text

    all_methods = member_client.get(f"/l/{SLUG}/methods", params={"group_only": "1"})
    assert "Group Delirium Farms" in all_methods.text
    assert "Solo Mapping" in all_methods.text
    # default sort is confidence desc: the 0.95 solo method comes first
    assert all_methods.text.index("Solo Mapping") < all_methods.text.index("Group Delirium Farms")

    filtered = member_client.get(f"/l/{SLUG}/methods", params={"mechanic": "delirium"})
    assert "Group Delirium Farms" in filtered.text
    assert "Solo Mapping" not in filtered.text
    empty = member_client.get(f"/l/{SLUG}/methods", params={"mechanic": "heist"})
    assert "No methods match these filters" in empty.text
    # mechanic filter is case-insensitive
    insensitive = member_client.get(f"/l/{SLUG}/methods", params={"mechanic": "DELIRIUM"})
    assert "Group Delirium Farms" in insensitive.text
    assert "Solo Mapping" not in insensitive.text


def test_method_page(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    mid = _group_method(conn, lid)
    build_id = kb.create_build(
        conn, lid, name="Group Carry", class_name="Mercenary", ascendancy="Warrior"
    )
    kb.set_build_skills(conn, build_id, [{"skill_name": "Lacerate"}])
    kb.set_build_items(
        conn,
        build_id,
        [
            {
                "slot": "weapon",
                "item_name": "Worldcarver",
                "base_type": "Greatsword",
                "kind": "unique",
                "priority": "core",
            },
            {
                "slot": "amulet",
                "item_name": "Staunch Body Amulet",
                "kind": "rare",
            },
        ],
    )
    kb.set_method_roles(
        conn,
        mid,
        [
            {"role": "carry", "count": 1, "build_hint": "any carry", "build_id": build_id},
            {"role": "aurabot", "count": 2, "build_hint": "aura stacker"},
        ],
    )
    source_id = kb.upsert_source(
        conn,
        url="https://example.com/deli-guide",
        kind="forum",
        title="Delirium guide",
        published_at="2026-02-01T00:00:00Z",
    )
    kb.add_claim(
        conn,
        source_id=source_id,
        league_id=lid,
        entity_type="method",
        entity_id=mid,
        kind="mention",
        quote="a carry plus two aurabots clears delirium",
        quote_verified=1.0,
        data={"party_evidence_verified": True},
    )
    conn.close()

    r = member_client.get(f"/l/{SLUG}/methods/{mid}")
    assert r.status_code == 200
    assert "Group Delirium Farms" in r.text
    assert "<blockquote>a carry plus two aurabots clears delirium</blockquote>" in r.text
    assert 'href="https://example.com/deli-guide"' in r.text
    assert "Delirium guide" in r.text
    assert 'badge-verified">verified' in r.text
    assert "party evidence" in r.text
    # linked build
    assert f"/l/{SLUG}/builds/{build_id}" in r.text
    assert "Group Carry" in r.text
    # per-role ninja links: carry -> ascendancy-classed builds page, aurabot -> league page
    ninja_line = next(line for line in r.text.splitlines() if "class=Warrior" in line)
    assert "skills=" in ninja_line
    assert "Worldcarver" in ninja_line  # unique items pass through
    assert "Staunch" not in ninja_line  # rare filtered out
    assert r.text.count("find players on poe.ninja") == 2
    # mechanics tag links to the filtered list
    assert f"/l/{SLUG}/methods?mechanic=delirium" in r.text
    # summary, atlas, economics
    assert "Run delirium maps with a group." in r.text
    assert "Delirium + maps." in r.text
    assert "12.0" in r.text


def test_method_cross_league_404(member_client: TestClient) -> None:
    conn = _open(member_client)
    _league(conn, "alpha")
    beta_id = _league(conn, "beta")
    mid = _group_method(conn, beta_id)
    conn.close()

    assert member_client.get(f"/l/alpha/methods/{mid}").status_code == 404
    assert member_client.get(f"/l/beta/methods/{mid}").status_code == 200
    assert member_client.get("/l/beta/methods/999999").status_code == 404


def test_methods_requires_login(client: TestClient, settings: Settings) -> None:
    conn = db.connect(settings.db_path)
    _league(conn)
    conn.close()
    r = client.get(f"/l/{SLUG}/methods", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/login")


def test_method_escaping(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    mid = kb.create_method(
        conn,
        lid,
        name="Scripted",
        summary="<script>x</script>",
        confidence=0.5,
        group_score=0.5,
    )
    conn.close()
    r = member_client.get(f"/l/{SLUG}/methods/{mid}")
    assert r.status_code == 200
    assert "&lt;script&gt;x&lt;/script&gt;" in r.text
    assert "<script>x</script>" not in r.text


def test_empty_status_filter_lists_all(member_client: TestClient) -> None:
    conn = _open(member_client)
    league_id = _league(conn)
    _group_method(conn, league_id)
    conn.close()
    r = member_client.get(f"/l/{SLUG}/methods", params={"status": "", "group_only": "1"})
    assert r.status_code == 200
    assert "No methods yet" not in r.text


def test_list_hides_rejected_and_mechanic_filter_is_canonical(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    kb.create_method(conn, lid, name="Real Ritual", mechanics_json=["Ritual"], confidence=0.5)
    kb.create_method(
        conn, lid, name="Joke Party", mechanics_json=["Breach"], status="rejected", confidence=0.9
    )
    conn.close()
    r = member_client.get(f"/l/{SLUG}/methods")
    assert "Real Ritual" in r.text and "Joke Party" not in r.text
    assert "Joke Party" not in member_client.get(f"/l/{SLUG}/methods?status=rejected").text
    assert '<option value="Ritual"' in r.text and '<option value="Breach"' not in r.text


def test_method_page_sections(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    mid = kb.create_method(
        conn,
        lid,
        name="Ritual duo",
        mechanics_json=["Ritual", "Breach"],
        facts_json=["Each player earns their own Tribute", "464% item rarity"],
        party_size_min=2,
        party_size_max=3,
        profit_claim="about 5 div per hour",
        confidence=0.6,
    )
    carry = kb.create_build(conn, lid, name="Totem Carry", role="carry")
    other = kb.create_build(conn, lid, name="Other Carry", role="carry")
    kb.create_build(conn, lid, name="Old Carry", role="carry", status="rejected")
    kb.set_method_roles(
        conn, mid, [{"role": "carry", "count": 2, "build_hint": "totems", "build_id": carry}]
    )
    conn.close()
    text = member_client.get(f"/l/{SLUG}/methods/{mid}").text
    assert 'class="chip" href="/l/test-league/methods?mechanic=Ritual"' in text
    assert "Party composition" in text and "role-carry" in text and "&times;2" in text
    assert f"/l/{SLUG}/builds/{carry}" in text and f"/l/{SLUG}/builds/{other}" in text
    assert "Old Carry" not in text  # rejected builds are not suggested
    assert "<h2>Key facts</h2>" in text
    assert "Each player earns their own Tribute" in text and "464% item rarity" in text
    assert "about 5 div per hour" in text and "2–3" in text
    # sources are collapsed, with a count
    assert '<details class="panel method-panel method-sources"' in text
    assert "Sources <span" in text and "(0)" in text
    assert "<h2>Setup</h2>" in text
    assert "/static/method.css" in text
    assert "/edit" not in text  # member, not admin


def _tablet_section(text: str, label: str) -> str:
    start = text.index(f"<h3>{label}</h3>")
    return text[start : text.index("</table>", start)]


def test_method_tablet_count_and_mods_columns(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    mid = kb.create_method(conn, lid, name="Tablet Setup", confidence=0.5)
    kb.add_method_items(
        conn,
        mid,
        [
            {
                "kind": "map",
                "name": "Leyline",
                "priority": "core",
            },
            {
                "kind": "tablet",
                "name": "Breach Tablet",
                "count": 4,
                "mods": [
                    "15% increased Expedition Explosive Placement Range in Map",
                    "Map contains 2 additional Rare Chests",
                ],
            },
            {"kind": "tablet", "name": "Expedition Tablet"},
            {
                "kind": "tablet",
                "name": "Ritual Tablet",
                "mods": ["Map has 2 additional Breaches", "<script>x</script>"],
            },
        ],
    )
    conn.close()
    text = member_client.get(f"/l/{SLUG}/methods/{mid}").text

    tablets = _tablet_section(text, "Tablets")
    assert "<th>Count</th><th>Mods</th>" in tablets
    assert "<td>4</td>" in tablets
    assert 'class="tablet-mods"' in tablets
    assert "15% increased Expedition Explosive Placement Range in Map" in tablets
    assert "Map contains 2 additional Rare Chests" in tablets
    assert "(Suffix)" in tablets  # catalog match for the expedition mod
    assert "(Prefix)" in tablets  # catalog match for the rare-chests mod
    assert "Map has 2 additional Breaches" in tablets  # unmatched mod stays plain text
    rows = tablets.split("<tr>")[2:]  # [0] before the table, [1] the header row
    expedition_row = next(r for r in rows if 'id="tip-tablet2"' in r)
    assert expedition_row.count("<td>—</td>") == 2  # no count and no mods
    assert tablets.count("<td>—</td>") == 3  # + Ritual Tablet's unknown count
    assert "mod-cat" not in tablets.split("Map has 2 additional Breaches")[1].split("</li>")[0]

    assert "<script>x</script>" not in text  # mods come from web pages: always escaped
    assert "&lt;script&gt;x&lt;/script&gt;" in tablets

    maps = _tablet_section(text, "Map types")
    assert "<th>Count</th>" not in maps and "<th>Mods</th>" not in maps
    assert "Leyline" in maps


def test_method_stance_warning_badge_and_escape(member_client: TestClient) -> None:
    conn = _open(member_client)
    lid = _league(conn)
    mid = _group_method(conn, lid)
    sid = kb.upsert_source(conn, url="https://ex.com/nerf", kind="youtube", title="Nerf vid")

    def claim(stance: str, quote: str, verified: float = 1.0) -> None:
        kb.add_claim(
            conn,
            source_id=sid,
            league_id=lid,
            entity_type="method",
            entity_id=mid,
            quote=quote,
            quote_verified=verified,
            data={"stance": stance},
        )

    claim("neutral", "just a mention")
    conn.commit()
    plain = member_client.get(f"/l/{SLUG}/methods/{mid}").text
    assert "Sources say this method" not in plain and "badge-stance" not in plain
    claim("nerfed", "Gone. <script>x</script>")
    claim("recommends", "great now")
    conn.commit()
    conn.close()
    page = member_client.get(f"/l/{SLUG}/methods/{mid}").text
    assert "Sources say this method was nerfed" in page
    assert "do not count toward confidence" in page
    assert 'badge-stance badge-stance-nerfed">nerfed<' in page
    assert 'badge-stance-recommends">recommends<' in page
    assert "<script>x</script>" not in page and "&lt;script&gt;x&lt;/script&gt;" in page
