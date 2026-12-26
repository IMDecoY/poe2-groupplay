from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from poe2gp.cli import main
from poe2gp.config import Settings
from poe2gp.research.catalog import (
    _CATEGORY_OF,
    BASE_CLASSES,
    BUNDLED_PATH,
    Catalog,
    CatalogEntry,
    fetch_catalog,
    load_catalog,
    parse_bases,
    parse_maps,
    parse_tablets,
    parse_uniques,
    save_catalog,
)

UNIQUE_HTML = (
    '<div class="col"><div class="d-flex border-top rounded"><div class="flex-shrink-0">'
    '<a class="UniqueItems UniqueItem" href="The_Wicked_Quill"><img loading="lazy" '
    'src="https://cdn.poe2db.tw/image/Art/2DItems/Weapons/Wands/Uniques/TheWickedQuill.webp" '
    'alt="x" class="w1"/></a></div>'
    '<div class="flex-grow-1 ms-2"><div><a class="UniqueItem" data-hover="?s=1" '
    'href="/us/The_Wicked_Quill"><span class="uniqueName">The Wicked Quill</span> '
    '<span class="uniqueTypeLine">Withered Wand</span></a></div><div>Wands</div>'
    '<div class="requirements">Requires:  <span class="colourDefault">Level 1</span>, '
    '<span class="colourDefault">20 <span class="KeywordPopups">Int</span></span></div>'
    '<div class="implicitMod"><img src="s.webp" class="grantsSkill"/> Grants Skill: '
    '<a class="gem_blue" href="/us/Chaos_Bolt">Chaos Bolt</a></div>'
    '<div class="separator"></div>'
    '<div class="explicitMod"><span class=\'mod-value\'>(60<span class="ndash">—</span>100)'
    '</span>% increased <span class="KeywordPopups">Spell</span> Damage</div>'
    '<div class="explicitMod"><span class=\'mod-value\'>+(7<span class="ndash">—</span>13)'
    '</span>% to <span class="KeywordPopups">Chaos Resistance</span></div>'
    '<div class="explicitMod"><span class="KeywordPopups">Spells</span> have a '
    "<span class='mod-value'>25</span>% chance to inflict "
    '<span class="KeywordPopups">Withered</span> for 4 seconds on '
    '<span class="KeywordPopups">Hit</span></div></div></div></div>'
    '<div class="col"><div class="d-flex border-top rounded"><div class="flex-grow-1 ms-2">'
    '<a class="UniqueItems UniqueItem" href="Greeds_Embrace">Greed&#39;s Embrace</a>'
    '<div class="mutatedMods"><div class="poe2 mutatedMod"><div>1% junk</div></div></div>'
    "</div></div></div>"
)

TABLET_HTML = (
    '<div class="col"><div class="d-flex border-top rounded"><div class="flex-grow-1 ms-2">'
    '<a class="whiteitem TowerAugmentation" href="Breach_Tablet">Breach Tablet</a>'
    '<div><div class="implicitMod">Adds an <span class="KeywordPopups">Otherworldy Breach'
    "</span> to a Map <br/><span class='mod-value'>10</span> uses remaining</div></div>"
    "</div></div></div>"
    '<div class="col"><div class="d-flex border-top rounded"><div class="flex-grow-1 ms-2">'
    '<div><a class="UniqueItem" href="/us/Wraeclast_Besieged"><span class="uniqueName">'
    'Wraeclast Besieged</span> <span class="uniqueTypeLine">Breach Tablet</span></a></div>'
    '<div>Tablet</div><div class="implicitMod">Adds a Breach</div>'
    '<div class="separator"></div><div class="explicitMod"><span class="KeywordPopups">'
    "Breach</span> Hives have <span class='mod-value'>(2<span class=\"ndash\">—</span>5)"
    "</span> additional waves</div></div></div></div>"
    "<table><thead><tr><th>Level</th><th>Pre/Suf</th><th>Description</th></tr></thead><tbody>"
    "<tr><td>1</td><td>Prefix</td><td><span class='mod-value'>(8<span class=\"ndash\">—"
    '</span>12)</span>% increased <span class="KeywordPopups">Rarity</span> in Map</td></tr>'
    "<tr><td>15</td><td>Suffix</td><td>Map contains <span class='mod-value'>1</span> "
    "additional Essence</td></tr></tbody></table>"
)

BASE_HTML = (
    '<div class="col"><div class="d-flex border-top rounded"><div class="flex-shrink-0">'
    '<a class="whiteitem Belt" href="Heavy_Belt"><img loading="lazy" decoding="async" '
    'src="https://cdn.poe2db.tw/image/Art/2DItems/Belts/Basetypes/Belt09.webp" alt="Belt09" '
    'class="w2" /></a></div><div class="flex-grow-1 ms-2"><a class="whiteitem Belt" '
    'href="Heavy_Belt">Heavy Belt</a><div><div class="requirements">Requires:  '
    '<span class="colourDefault">Level 45</span></div></div></div></div></div>'
    # the same base again (rune-mastered variants repeat it) and a unique card: both skipped
    '<div class="col"><div class="d-flex border-top rounded"><div class="flex-grow-1 ms-2">'
    '<a class="whiteitem Belt" href="Heavy_Belt">Heavy Belt</a></div></div></div>'
    '<div class="col"><div class="d-flex border-top rounded"><div class="flex-grow-1 ms-2">'
    '<div><a class="UniqueItem" href="/us/Headhunter"><span class="uniqueName">Headhunter'
    '</span> <span class="uniqueTypeLine">Heavy Belt</span></a></div></div></div></div>'
    '<div class="col"><div class="d-flex border-top rounded"><div class="flex-shrink-0">'
    '<a class="whiteitem Belt" href="Odd"><img src="https://evil.example/x.webp"/></a></div>'
    '<div class="flex-grow-1 ms-2"><a class="whiteitem Belt" href="Odd">Odd Belt</a>'
    "</div></div></div>"
)

MAP_HTML = """
<h2><span class="mw-headline" id="Maps">Maps</span></h2>
<table class="wikitable sortable"><tbody>
<tr><th>Map</th><th>Biome</th><th>Base tileset</th><th>Boss</th><th>Notes
</th></tr>
<tr>
<td><a href="/wiki/Alpine_Ridge" title="Alpine Ridge">Alpine Ridge</a></td>
<td>Mountain</td>
<td></td>
<td><a href="/wiki/Gelida" title="Gelida">Gelida, the Frost-Tongue</a><br />
<a href="/wiki/Ignatia" title="Ignatia">Ignatia, the Flame-Sworn</a></td>
<td>Tower<br /><span class="hoverbox"><a href="/wiki/X">Item X</a>
<span class="hoverbox__display"><span class="item-box">TOOLTIP JUNK</span></span></span>
</td></tr>
</tbody></table>
<h3><span class="mw-headline" id="Unique_maps">Unique maps</span></h3>
<table class="wikitable sortable"><tbody>
<tr><th>Map</th><th>Biome</th><th>Boss</th><th>Notes
</th></tr>
<tr><td><a href="/wiki/The_Vault" title="The Vault">The Vault</a></td><td>Ruins</td>
<td></td><td>
</td></tr>
</tbody></table>
"""


def test_parse_uniques_flattens_nested_spans() -> None:
    entries = parse_uniques(UNIQUE_HTML)
    assert [e.name for e in entries] == ["The Wicked Quill"]  # the mutated-only card is skipped
    e = entries[0]
    assert e.kind == "unique"
    assert e.base_type == "Withered Wand"
    assert e.category == "Wands"
    assert e.requirements == "Level 1, 20 Int"
    assert e.url == "https://poe2db.tw/us/The_Wicked_Quill"
    assert e.implicits == ("Grants Skill: Chaos Bolt",)
    assert e.explicits == (
        "(60—100)% increased Spell Damage",
        "+(7—13)% to Chaos Resistance",
        "Spells have a 25% chance to inflict Withered for 4 seconds on Hit",
    )


def test_parse_tablets_base_unique_and_mods() -> None:
    entries = parse_tablets(TABLET_HTML)
    base, unique, mod1, mod2 = entries
    assert (base.kind, base.name, base.base_type) == ("tablet", "Breach Tablet", None)
    assert base.implicits == ("Adds an Otherworldy Breach to a Map 10 uses remaining",)
    assert (unique.kind, unique.name, unique.base_type) == (
        "tablet",
        "Wraeclast Besieged",
        "Breach Tablet",
    )
    assert unique.explicits == ("Breach Hives have (2—5) additional waves",)
    assert (mod1.kind, mod1.name, mod1.category) == (
        "tablet_mod",
        "(8—12)% increased Rarity in Map",
        "Prefix",
    )
    assert mod1.notes == ("Level 1",)
    assert (mod2.name, mod2.category) == ("Map contains 1 additional Essence", "Suffix")
    assert len(entries) == 4  # no junk rows (table header, separators)


def test_icons_parsed_for_uniques_tablets_and_bases() -> None:
    (quill,) = parse_uniques(UNIQUE_HTML)
    assert quill.icon == "Art/2DItems/Weapons/Wands/Uniques/TheWickedQuill.webp"
    assert quill.to_dict()["icon"] == quill.icon
    assert parse_tablets(TABLET_HTML)[0].icon is None  # that fixture card has no picture
    heavy, odd = parse_bases(BASE_HTML, "Belts")
    assert (heavy.kind, heavy.name, heavy.category) == ("base", "Heavy Belt", "Belts")
    assert heavy.icon == "Art/2DItems/Belts/Basetypes/Belt09.webp"
    assert heavy.requirements == "Level 45" and heavy.url == "https://poe2db.tw/us/Heavy_Belt"
    assert odd.icon is None  # only poe2db CDN pictures count
    assert [e.name for e in parse_bases(BASE_HTML)] == ["Heavy Belt", "Odd Belt"]  # no category ok


def test_base_lookup_and_dict_roundtrip(tmp_path: Path) -> None:
    p = tmp_path / "c.json"
    heavy, _ = parse_bases(BASE_HTML, "Belts")
    save_catalog(p, {"base": [heavy.to_dict()], "unique": []})
    cat = load_catalog(p)
    found = cat.lookup("heavy belt", kind="base")
    assert found == heavy and cat.lookup("Heavy Belt") == heavy
    assert cat.icon_paths() == {"Art/2DItems/Belts/Basetypes/Belt09.webp"}


def test_parse_maps_bosses_notes_and_second_table() -> None:
    alpine, vault = parse_maps(MAP_HTML)
    assert alpine.category == "Mountain"
    assert alpine.notes == (
        "Biome: Mountain",
        "Boss: Gelida, the Frost-Tongue; Ignatia, the Flame-Sworn",
        "Tower",
        "Item X",
    )
    assert alpine.url == "https://www.poe2wiki.net/wiki/Alpine_Ridge"
    assert "TOOLTIP" not in " ".join(alpine.notes)
    assert vault.notes == ("Biome: Ruins", "Unique map")


def test_lookup_normalisation_and_kinds() -> None:
    cat = Catalog(
        [
            CatalogEntry("unique", "Headhunter", base_type="Heavy Belt"),
            CatalogEntry("unique", "Doryani's Catalyst"),
            CatalogEntry("map", "Headhunter"),
        ]
    )
    for q in ("headhunter", " Headhunter ", "HEADHUNTER"):
        hit = cat.lookup(q)
        assert hit is not None and hit.kind == "unique"
    assert cat.lookup("Headhunter", kind="map").kind == "map"  # type: ignore[union-attr]
    assert cat.lookup("Headhunter", kind="tablet") is None
    assert cat.lookup("Doryanis Catalyst") is cat.lookup("Doryani's Catalyst")
    assert cat.lookup("nothing") is None
    assert len(cat) == 3
    assert [e.name for e in cat.by_kind("unique")] == ["Headhunter", "Doryani's Catalyst"]


def test_to_dict_omits_empty_fields() -> None:
    assert CatalogEntry("map", "X").to_dict() == {"kind": "map", "name": "X"}


def _data(**counts: int) -> dict[str, list[dict[str, object]]]:
    return {
        kind: [{"kind": kind, "name": f"{kind} {i}"} for i in range(counts.get(kind, 0))]
        for kind in ("unique", "tablet", "tablet_mod", "map")
    }


def test_load_catalog_missing_and_reload(tmp_path: Path) -> None:
    assert len(load_catalog(tmp_path / "none.json")) == 0
    p = tmp_path / "c.json"
    save_catalog(p, _data(unique=2))
    assert len(load_catalog(p)) == 2
    save_catalog(p, _data(unique=3, map=1))
    os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns + 10_000_000))
    assert len(load_catalog(p)) == 4


def test_save_catalog_sorted_and_unescaped(tmp_path: Path) -> None:
    p = tmp_path / "c.json"
    save_catalog(
        p,
        {
            "unique": [{"name": "b —", "kind": "unique"}, {"name": "A", "kind": "unique"}],
            "map": [],
        },
    )
    text = p.read_text(encoding="utf-8")
    assert "—" in text
    loaded = json.loads(text)
    assert list(loaded) == ["map", "unique"]
    assert [e["name"] for e in loaded["unique"]] == ["A", "b —"]


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """fetch_catalog waits 2 s between pages (36 pages now): never really in tests."""
    monkeypatch.setattr("poe2gp.research.catalog.time.sleep", lambda _s: None)


def _client(pages: dict[str, str]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        text = pages.get(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(404 if text is None else 200, text=text or "nope")

    return httpx.Client(transport=httpx.MockTransport(handler))


PAGES = {
    "Unique_item": UNIQUE_HTML,
    "Tablet": TABLET_HTML,
    "List_of_maps": MAP_HTML,
    "Belts": BASE_HTML,
}
ALL_PAGES = {**PAGES, **{name: BASE_HTML for name in BASE_CLASSES}}  # every base class answers


def test_fetch_catalog_sleeps_and_skips_failed_pages() -> None:
    sleeps: list[float] = []
    data = fetch_catalog(_client({"Unique_item": UNIQUE_HTML}), sleep=sleeps.append)
    assert [e["name"] for e in data["unique"]] == ["The Wicked Quill"]
    assert data["tablet"] == data["tablet_mod"] == data["map"] == data["base"] == []
    assert sleeps == [2.0] * (2 + len(BASE_CLASSES))  # one pause between any two pages
    full = fetch_catalog(_client(PAGES), sleep=lambda _s: None)
    assert {k: len(v) for k, v in full.items()} == {
        "unique": 1,
        "tablet": 2,
        "tablet_mod": 2,
        "map": 2,
        "base": 2,
    }
    assert [(e["name"], e["category"]) for e in full["base"]] == [
        ("Heavy Belt", "Belts"),
        ("Odd Belt", "Belts"),
    ]


def test_fetch_catalog_reports_failed_pages() -> None:
    failed: list[str] = []
    fetch_catalog(_client(PAGES), sleep=lambda _s: None, failed=failed)
    assert len(failed) == len(BASE_CLASSES) - 1  # only Belts answered
    assert "https://poe2db.tw/us/Body_Armours" in failed
    healthy: list[str] = []
    fetch_catalog(_client(ALL_PAGES), sleep=lambda _s: None, failed=healthy)
    assert healthy == []


@pytest.fixture
def cfg(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path)


def test_cli_catalog_refresh_refuses_shrink_then_force(
    cfg: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "cat.json"
    save_catalog(out, _data(unique=10, tablet=4, tablet_mod=4, map=4))

    def factory(_cfg: Settings) -> httpx.Client:
        return _client(ALL_PAGES)

    args = ["catalog", "refresh", "--out", str(out)]
    assert main(args, settings=cfg, client_factory=factory) == 1
    assert "refusing to save" in capsys.readouterr().out
    assert len(load_catalog(out).by_kind("unique")) == 10  # untouched

    assert main([*args, "--force"], settings=cfg, client_factory=factory) == 0
    assert len(load_catalog(out).by_kind("unique")) == 1


def test_cli_catalog_refresh_refuses_empty_kind(cfg: Settings, tmp_path: Path) -> None:
    out = tmp_path / "cat.json"  # no existing file: an empty kind is still refused
    code = main(
        ["catalog", "refresh", "--out", str(out)],
        settings=cfg,
        client_factory=lambda _c: _client({"Unique_item": UNIQUE_HTML}),
    )
    assert code == 1
    assert not out.exists()


def test_cli_catalog_refresh_saves_when_healthy(cfg: Settings, tmp_path: Path) -> None:
    out = tmp_path / "cat.json"
    code = main(
        ["catalog", "refresh", "--out", str(out)],
        settings=cfg,
        client_factory=lambda _c: _client(ALL_PAGES),
    )
    assert code == 0
    assert load_catalog(out).lookup("Breach Tablet", kind="tablet") is not None


def test_bundled_seed() -> None:
    cat = load_catalog(BUNDLED_PATH)
    assert len(cat.by_kind("unique")) >= 400
    assert len(cat.by_kind("map")) >= 80
    assert cat.by_kind("tablet") and cat.by_kind("tablet_mod")
    assert len(cat.by_kind("base")) >= 1000
    for base, icon in (
        ("Heavy Belt", "Art/2DItems/Belts/Basetypes/Belt09.webp"),
        ("Vile Robe", None),
        ("Ancestral Tiara", None),
    ):
        entry = cat.lookup(base, kind="base")
        assert entry is not None and entry.icon, base
        assert icon is None or entry.icon == icon
    assert all(e.icon and e.icon.endswith(".webp") for e in cat.by_kind("base"))
    assert sum(1 for e in cat.by_kind("unique") if e.icon) >= 400
    assert all(e.icon for e in cat.by_kind("tablet"))
    hh = cat.lookup("headhunter", kind="unique")
    assert hh is not None
    assert hh.base_type == "Heavy Belt"
    assert hh.requirements and "Level 50" in hh.requirements
    assert any("maximum Life" in line for line in hh.explicits)
    augury = cat.lookup("Augury", kind="map")
    assert augury is not None
    assert any(n.startswith("Boss: ") for n in augury.notes)
    arid = cat.lookup("Arid Plains", kind="map")
    assert arid is not None
    assert "Boss: Akthi, the Final Sting; Anundr, the Sandworm" in arid.notes
    for e in cat.by_kind("unique"):  # no fragment lines left from nested spans
        assert all(len(line) > 3 and "<" not in line for line in e.explicits), e.name


def test_cli_catalog_refresh_refuses_when_one_base_page_failed(
    cfg: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "cat.json"
    pages = {k: v for k, v in ALL_PAGES.items() if k != "Body_Armours"}  # e.g. a 403 / 404
    args = ["catalog", "refresh", "--out", str(out)]
    assert main(args, settings=cfg, client_factory=lambda _c: _client(pages)) == 1
    assert "Body_Armours" in capsys.readouterr().out and not out.exists()
    assert main([*args, "--force"], settings=cfg, client_factory=lambda _c: _client(pages)) == 0
    assert out.exists()


DNT_HTML = BASE_HTML.replace(">Heavy Belt<", ">[DNT-UNUSED] Heavy Belt<")
EMPTY_PAGE = '<div class="col"><div class="d-flex border-top rounded">nothing here</div></div>'


def test_shield_pages_carry_the_shields_category() -> None:
    """poe2db split "Shields" into three pages (its "Shields" page lists no base items);
    every other consumer keys off the category "Shields"."""
    assert {"Tower_Shields", "Crest_Shields", "Targes"} <= set(BASE_CLASSES)
    assert "Shields" not in BASE_CLASSES
    assert _CATEGORY_OF == {
        "Tower_Shields": "Shields",
        "Crest_Shields": "Shields",
        "Targes": "Shields",
    }
    for name in ("Tower_Shields", "Crest_Shields", "Targes"):
        assert _CATEGORY_OF.get(name, name.replace("_", " ")) == "Shields"
    assert _CATEGORY_OF.get("Body_Armours", "Body_Armours".replace("_", " ")) == "Body Armours"
    pages = {name: BASE_HTML for name in BASE_CLASSES}
    pages.update({"Unique_item": UNIQUE_HTML, "Tablet": TABLET_HTML, "List_of_maps": MAP_HTML})
    data = fetch_catalog(_client(pages), sleep=lambda _s: None)
    # every page keeps its own category; the three shield pages report "Shields" (the base
    # dedupe in fetch_catalog then keeps only the first of the three, so assert per page).
    cats = {e["category"] for e in data["base"]}
    assert cats == {"Claws"}  # the shield bases are the same BASE_HTML, deduped into "Claws"
    assert fetch_catalog(_client(pages), sleep=lambda _s: None)["base"][0]["category"] == "Claws"
    shield_pages = {"Tower_Shields", "Crest_Shields", "Targes"}
    assert not cats & shield_pages
    # parse the shield pages alone: three distinct cards, all categorised "Shields"
    shield_html = (
        BASE_HTML
        + BASE_HTML.replace("Heavy Belt", "Tower Shield")
        + BASE_HTML.replace("Heavy Belt", "Herald Shield")
    )
    assert [(e.name, e.category) for e in parse_bases(shield_html, "Shields")] == [
        ("Heavy Belt", "Shields"),
        ("Odd Belt", "Shields"),
        ("Tower Shield", "Shields"),
        ("Herald Shield", "Shields"),
    ]


def test_base_page_without_cards_counts_as_failed() -> None:
    """146 shields vanished silently when "Shields" answered 200 with no base cards: an
    empty page must land in ``failed`` like a non-200 one."""
    failed: list[str] = []
    pages = {**ALL_PAGES, "Targes": EMPTY_PAGE}
    data = fetch_catalog(_client(pages), sleep=lambda _s: None, failed=failed)
    assert failed == ["https://poe2db.tw/us/Targes"]
    assert not any(e["category"] == "Shields" and e["name"] == "Targe" for e in data["base"])
    assert {"Heavy Belt", "Odd Belt"} == {e["name"] for e in data["base"]}  # other pages parsed


def test_developer_placeholder_cards_are_skipped() -> None:
    assert [e.name for e in parse_bases(DNT_HTML, "Belts")] == ["Odd Belt"]
    failed: list[str] = []
    pages = {**ALL_PAGES, "Targes": DNT_HTML.replace("Odd Belt", "[DNT-UNUSED] Odd Belt")}
    data = fetch_catalog(_client(pages), sleep=lambda _s: None, failed=failed)
    assert not any(n.startswith("[DNT") for n in (e["name"] for e in data["base"]))
