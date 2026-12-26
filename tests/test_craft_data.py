from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

from poe2gp.cli import main
from poe2gp.config import Settings
from poe2gp.craft_data import (
    BUNDLED_PATH,
    ESSENCE_RE,
    Base,
    CraftData,
    EssenceEffect,
    Mod,
    _essence_tier,
    build_craft_data,
    fetch_craft_data,
    load_craft_data,
    save_craft_data,
    strip_markup,
)

FX = Path(__file__).parent / "fixtures" / "craft"
PAGE_NAMES = ("Essence_of_Command", "Mystic_Alloy", "Perfect_Essence_of_Command", "Swift_Alloy")


def _repoe() -> tuple[dict, dict]:
    mods = json.loads((FX / "repoe" / "mods_subset.json").read_text(encoding="utf-8"))
    bases = json.loads((FX / "repoe" / "base_items_subset.json").read_text(encoding="utf-8"))
    return mods, bases


def _pages() -> dict[str, str]:
    return {
        name.replace("_", " "): (FX / "poe2db" / f"{name}.html").read_text(encoding="utf-8")
        for name in PAGE_NAMES
    }


def _built(tmp_path: Path, name: str = "cd.json") -> CraftData:
    mods, bases = _repoe()
    data = build_craft_data(mods, bases, _pages())
    p = tmp_path / name
    save_craft_data(p, data)
    return load_craft_data(p)


def _sceptre(cd: CraftData) -> Base:
    base = cd.base_by_name("Clasped Sceptre")
    assert base is not None
    return base


# --------------------------------------------------------------------------- T1.1


def test_build_from_fixtures(tmp_path: Path) -> None:
    mods, bases = _repoe()
    data = build_craft_data(mods, bases, _pages())
    assert data["classes"] == ["Amulet", "Sceptre"]  # only in-scope classes present
    sceptre = data["bases"]["Clasped Sceptre"]
    assert sceptre["id"] == "Metadata/Items/Weapons/OneHandWeapons/Sceptres/FourSceptre8"
    assert sceptre["item_class"] == "Sceptre"
    assert "sceptre" in sceptre["tags"] and sceptre["drop_level"] == 36
    assert "Chaos Orb" not in data["bases"]  # currency is not equipment
    mana = data["mods"]["IncreasedMana1"]
    assert mana["side"] == "prefix" and mana["level"] == 1 and not mana["essence"]
    assert mana["text"] == "+(10-14) to maximum Mana"
    assert mana["spawn"]  # ordered [tag, weight] pairs kept verbatim
    assert data["mods"]["EssenceAuraEffect1"]["essence"] is True
    assert "CorruptionAlliesInPresenceAllDamage1" not in data["mods"]  # corrupted gen
    assert "UniqueNearbyAlliesAllDamage1" not in data["mods"]  # unique gen
    perfect = data["essences"]["Perfect Essence of Command"]
    assert perfect["tier"] == "perfect" and perfect["applies_to"] == "rare"
    assert perfect["removes_random"] is True
    assert {"item_class", "text", "side", "req_level"} <= set(perfect["effects"][0])
    command = data["essences"]["Essence of Command"]
    assert command["tier"] == "normal" and command["applies_to"] == "magic"
    assert data["essences"]["Lesser Essence of Command"]["tier"] == "lesser"
    assert data["essences"]["Greater Essence of Command"]["tier"] == "greater"
    swift = data["alloys"]["Swift Alloy"]
    assert swift["tier"] == "other" and swift["applies_to"] == "rare"
    assert swift["removes_random"] is True and swift["effects"]
    assert "Removes a random modifier" in data["currencies"]["Chaos Orb"]
    assert "Omen of Whittling" in data["currencies"]  # omens are item_class "Omen"
    assert "Gnawed Jawbone" in data["currencies"]
    p = tmp_path / "cd.json"
    save_craft_data(p, data)
    assert p.stat().st_size < 3_000_000
    cd = load_craft_data(p)
    assert not cd.empty and cd.version == ""  # no version in a pure build
    assert cd.base_by_name("Clasped Sceptre") is not None


# --------------------------------------------------------------------------- T1.2


def test_sceptre_pool(tmp_path: Path) -> None:
    cd = _built(tmp_path)
    base = _sceptre(cd)
    families = cd.families_by_side(base, 76)
    assert len(families["prefix"]) == 9
    assert len(families["suffix"]) == 13
    by_type = {f.type: f for f in families["prefix"]}
    mana = by_type["IncreasedMana"]
    assert mana.tiers[0].mod.level == 70 and mana.tiers[0].tier == 1
    assert mana.tiers[0].available is True
    assert "150-164" in mana.label
    assert [t.tier for t in mana.tiers] == list(range(1, len(mana.tiers) + 1))
    levels = [t.mod.level for t in mana.tiers]
    assert levels == sorted(levels, reverse=True)  # T1 = highest level
    all_damage = by_type["AlliesInPresenceAllDamage"]
    top = all_damage.tiers[0]
    assert top.mod.level == 82 and top.available is False  # ilvl 76 locks T1
    spirit = by_type["LocalIncreasedSpiritAndMana"]
    assert len(spirit.tiers) == 7
    assert spirit.tiers[6].tier == 7 and spirit.tiers[6].mod.level == 2


# --------------------------------------------------------------------------- T1.3


def test_first_matching_tag(tmp_path: Path) -> None:
    cd = _built(tmp_path)
    base = _sceptre(cd)  # tags: sceptre, onehand, cold_implicit_skill, default
    synthetic = Mod(
        id="Synthetic1",
        name="of Testing",
        side="suffix",
        type="Synthetic",
        groups=("Synthetic",),
        level=50,
        text="+1 to test",
        tags=(),
        domain="item",
    )
    zero_first = CraftData(
        mods={synthetic.id: synthetic},
        spawns={synthetic.id: (("sceptre", 0), ("default", 1))},
    )
    assert zero_first.spawns_on(synthetic, base) is False  # "sceptre" decides, weight 0
    weight_first = CraftData(
        mods={synthetic.id: synthetic},
        spawns={synthetic.id: (("sceptre", 1), ("default", 1))},
    )
    assert weight_first.spawns_on(synthetic, base) is True
    late_tag = CraftData(
        mods={synthetic.id: synthetic},
        spawns={synthetic.id: (("ring", 1), ("sceptre", 1))},
    )
    assert late_tag.spawns_on(synthetic, base) is True  # "ring" absent, "sceptre" decides
    absent = CraftData(mods={synthetic.id: synthetic}, spawns={synthetic.id: (("ring", 1),)})
    assert absent.spawns_on(synthetic, base) is False


# --------------------------------------------------------------------------- T1.4


def test_text_markup(tmp_path: Path) -> None:
    assert strip_markup("[A|B] shows B") == "B shows B"
    assert strip_markup("[C] shows C") == "C shows C"
    assert strip_markup("[Aura] Skills have (15-20)% increased [BuffMagnitude|Magnitudes]") == (
        "Aura Skills have (15-20)% increased Magnitudes"
    )
    cd = _built(tmp_path)
    assert cd.mods["NearbyAlliesAllDamage8"].text == (
        "Allies in your Presence deal (105-119)% increased Damage"
    )
    hybrid = cd.mods["LocalIncreasedSpiritAndMana1"].text
    assert "\n" in hybrid and "[Spirit|Spirit]" not in hybrid  # newlines kept, markup gone


# --------------------------------------------------------------------------- T1.5


def test_essence_mapping(tmp_path: Path) -> None:
    cd = _built(tmp_path)
    sceptre_effects = cd.essences_for("Sceptres")  # poe2db label, mapped to "Sceptre"
    perfect = next(e for e in sceptre_effects if e.currency == "Perfect Essence of Command")
    assert perfect.item_class == "Sceptre" and perfect.side == "suffix"
    assert "Aura Skills have" in perfect.text and "Magnitudes" in perfect.text
    assert perfect.tier == "perfect" and perfect.applies_to == "rare"
    assert perfect.removes_random is True and perfect.req_level == 57
    command = next(e for e in cd.essences_for("Sceptre") if e.currency == "Essence of Command")
    assert command.side == "prefix" and command.applies_to == "magic"
    assert command.removes_random is False
    assert "allies" in command.text.lower() and "damage" in command.text.lower()
    assert all(e.item_class == "Sceptre" for e in sceptre_effects)


def test_essence_only_detection() -> None:
    """RePoE ``is_essence_only`` decides when set; null (RePoE's spelling of "absent")
    falls back to the id prefix — the fixture's EssenceAuraEffect1 leaves the field
    null, so it keeps its prefix-based essence flag."""
    mods, bases = _repoe()
    aura = mods["EssenceAuraEffect1"]
    assert aura.get("is_essence_only") is None
    built = build_craft_data(mods, bases, _pages())
    assert built["mods"]["EssenceAuraEffect1"]["essence"] is True
    # an explicit field value wins over the prefix, in both directions
    mods["EssenceAuraEffect1"] = {**aura, "is_essence_only": False}
    mods["IncreasedMana1"] = {**mods["IncreasedMana1"], "is_essence_only": True}
    built = build_craft_data(mods, bases, _pages())
    assert built["mods"]["IncreasedMana1"]["essence"] is True
    assert "EssenceAuraEffect1" not in built["mods"]  # not essence-only, spawn weight 0


def test_essences_for_dedupes_multi_class_label() -> None:
    """A poe2db label mapping to several RePoE classes ("Shields") must not return the
    same effect more than once."""
    eff = EssenceEffect(
        currency="Essence of Testing",
        tier="normal",
        applies_to="magic",
        removes_random=False,
        item_class="TowerShield",
        text="+X to block",
        side="suffix",
        req_level=30,
    )
    cd = CraftData(essences=(eff, eff))  # same effect twice in the seed
    assert cd.essences_for("Shields") == [eff]
    assert cd.essences_for("TowerShield") == [eff]


# --------------------------------------------------------------------------- T1.6


def test_missing_seed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    missing = load_craft_data(tmp_path / "nope.json")
    assert missing.empty and missing.version == ""
    assert any(r.levelname == "WARNING" for r in caplog.records)
    caplog.clear()
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    broken = load_craft_data(corrupt)
    assert broken.empty
    assert any(r.levelname == "WARNING" for r in caplog.records)


# --------------------------------------------------------------------------- T1.7

ROBOTS_ALLOW = "User-agent: *\n"
ROBOTS_DISALLOW = "User-agent: *\nDisallow: /us/\n"
INDEX_HTML = "<html><head><title>RePoE - PoE2 version 1.0.0.2.8</title></head></html>"


def _craft_client(
    robots: str, fetched: list[str], *, mods_ok: bool = True, robots_status: int = 200
) -> httpx.Client:
    mods, bases = _repoe()
    pages = _pages()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(robots_status, text=robots)
        if path == "/poe2/mods.json":
            return httpx.Response(200 if mods_ok else 404, text=json.dumps(mods) if mods_ok else "")
        if path == "/poe2/base_items.json":
            return httpx.Response(200, text=json.dumps(bases))
        if path == "/poe2/":
            return httpx.Response(200, text=INDEX_HTML)
        fetched.append(path)
        name = unquote(path[len("/us/") :]).replace("_", " ")
        # the fixture subset saved only 2 of the 4 essence pages: answer Lesser/
        # Greater "Essence of Command" with the normal one so they are not 404s
        text = pages.get(name) or (
            pages["Essence of Command"] if name.endswith("Essence of Command") else None
        )
        return httpx.Response(200 if text else 404, text=text or "nope")

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_robots_respected() -> None:
    disallowed: list[str] = []
    data, failures, skipped = fetch_craft_data(
        _craft_client(ROBOTS_DISALLOW, disallowed), sleep=lambda _s: None
    )
    assert disallowed == []  # every poe2db page lives under /us/
    assert failures == []
    assert len(skipped) == 6  # reported so the CLI can print the count
    assert data["version"] == "1.0.0.2.8"
    assert data["essences"]["Perfect Essence of Command"]["effects"] == []
    allowed: list[str] = []
    data2, failures2, skipped2 = fetch_craft_data(
        _craft_client(ROBOTS_ALLOW, allowed), sleep=lambda _s: None
    )
    assert len(allowed) == 6  # 4 essences + 2 alloys, one page each
    assert failures2 == [] and skipped2 == []
    effects = data2["essences"]["Perfect Essence of Command"]["effects"]
    assert any(e["item_class"] == "Sceptre" for e in effects)


def test_robots_unreadable_disallows_all() -> None:
    for code in (401, 403, 500):
        fetched: list[str] = []
        data, failures, skipped = fetch_craft_data(
            _craft_client(ROBOTS_ALLOW, fetched, robots_status=code), sleep=lambda _s: None
        )
        assert fetched == []  # 403 -> zero poe2db pages fetched (conservative)
        assert failures == [] and len(skipped) == 6
        assert all(r["effects"] == [] for r in data["essences"].values())
    # 404: no robots.txt -> allow everything
    allowed: list[str] = []
    fetch_craft_data(_craft_client(ROBOTS_ALLOW, allowed, robots_status=404), sleep=lambda _s: None)
    assert len(allowed) == 6
    # network error on robots.txt -> disallow everything
    mods, bases = _repoe()

    def flaky(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/robots.txt":
            raise httpx.ConnectError("no route to host", request=request)
        if path == "/poe2/mods.json":
            return httpx.Response(200, text=json.dumps(mods))
        if path == "/poe2/base_items.json":
            return httpx.Response(200, text=json.dumps(bases))
        if path == "/poe2/":
            return httpx.Response(200, text=INDEX_HTML)
        raise AssertionError(f"unexpected fetch {path}")  # robots disallowed everything

    data3, failures3, skipped3 = fetch_craft_data(
        httpx.Client(transport=httpx.MockTransport(flaky)), sleep=lambda _s: None
    )
    assert failures3 == [] and len(skipped3) == 6
    assert data3["essences"]["Perfect Essence of Command"]["effects"] == []


# --------------------------------------------------------------------------- T1.8


def test_seed_size_and_tiers(tmp_path: Path) -> None:
    if BUNDLED_PATH.exists():
        assert BUNDLED_PATH.stat().st_size < 3_000_000
        real = load_craft_data(BUNDLED_PATH)
        assert not real.empty
    mods, bases = _repoe()
    data = build_craft_data(mods, bases, _pages())
    mana = data["mods"]["NearbyAlliesAllDamage1"]
    for mid, side, domain, essence, level in (
        ("EssenceAllDamageX", "prefix", "item", True, 90),
        ("CorruptionAllDamageX", "corrupted", "item", False, 95),
        ("UniqueAllDamageX", "unique", "item", False, 99),
        ("DesecratedAllDamageX", "prefix", "desecrated", False, 97),
    ):
        data["mods"][mid] = {
            **mana,
            "side": side,
            "domain": domain,
            "essence": essence,
            "level": level,
            "text": "injected",
        }
    p = tmp_path / "injected.json"
    save_craft_data(p, data)
    cd = load_craft_data(p)
    base = _sceptre(cd)
    normal = {f.type: f for f in cd.pool(base, 76) if f.side == "prefix"}
    all_damage = normal["AlliesInPresenceAllDamage"]
    assert [t.mod.level for t in all_damage.tiers] == [82, 70, 60, 46, 33, 16, 8, 1]
    assert all_damage.tiers[0].mod.id == "NearbyAlliesAllDamage8"
    desecrated = {f.type: f for f in cd.pool(base, 76, source="desecration") if f.side == "prefix"}
    assert desecrated["AlliesInPresenceAllDamage"].tiers[0].mod.level == 97


# --------------------------------------------------------------------------- K-1 (1.0.0.5.3)


def test_desecrated_pools_built() -> None:
    """Desecrated prefix/suffix mods grouped by league spawn tag, item-class
    eligibility read from the weight-1 spawn tags (the group tag itself excluded)."""
    mods, bases = _repoe()
    data = build_craft_data(mods, bases, _pages())
    pools = data["desecrated"]
    assert set(pools) == {"ulaman_mod", "amanamu_mod", "kurgal_mod", "breach_desecration"}
    amanamu = {row["id"]: row for row in pools["amanamu_mod"]}
    assert amanamu["AbyssModAmuletAmanamuSuffixAuraMagnitude"]["classes"] == ["amulet"]
    assert pools["kurgal_mod"] == []  # no fixture mod with that tag
    ulaman = {row["id"]: row for row in pools["ulaman_mod"]}
    row = ulaman["DesecratedIncreasedManaUlaman"]
    assert row["side"] == "prefix"
    assert row["classes"] == ["ring", "sceptre"]  # weight-1 tags, group tag excluded
    breach = {row["id"]: row for row in pools["breach_desecration"]}
    assert breach["DesecratedBreachSuffix"]["side"] == "suffix"
    assert breach["DesecratedBreachSuffix"]["classes"] == ["sceptre"]


def test_desecrated_mods_kept_in_mods(tmp_path: Path) -> None:
    """League desecrated mods stay resolvable by id even when no in-scope base tag
    matches their spawn list (breach_desecration only)."""
    mods, bases = _repoe()
    data = build_craft_data(mods, bases, _pages())
    assert data["mods"]["DesecratedBreachSuffix"]["domain"] == "desecrated"
    assert data["mods"]["DesecratedIncreasedManaUlaman"]["domain"] == "desecrated"
    p = tmp_path / "cd_desec.json"
    save_craft_data(p, data)
    cd = load_craft_data(p)
    assert {m.id for m in cd.desecrated["ulaman_mod"]} == {"DesecratedIncreasedManaUlaman"}
    assert cd.desecrated["breach_desecration"][0].id == "DesecratedBreachSuffix"
    assert all(m.domain == "desecrated" for m in cd.desecrated["ulaman_mod"])


def test_forgemark_bone_descriptions_kept() -> None:
    """Forgemark materials, Upgrading Forgemark, Bloodvials and Cranium bones keep
    their base_items description (markup kept) alongside every currency/omen."""
    mods, bases = _repoe()
    data = build_craft_data(mods, bases, _pages())
    cur = data["currencies"]
    assert "[Forgemark]" in cur["Crimson Iron"]
    assert "UpgradingForgemark" in cur["Sanguar Resin"]
    assert "[Bloodmark]" in cur["Bloodvial of Komaki"]
    assert cur["Preserved Cranium"] == "[Abyssalify|Desecrates] a [ItemRarity|Rare] [Jewel]"
    assert "Omen of Whittling" in cur and "Gnawed Jawbone" in cur


def test_version_stored(tmp_path: Path) -> None:
    """The fetch stores the RePoE index version; a pure build has none."""
    mods, bases = _repoe()
    assert "version" not in build_craft_data(mods, bases, _pages())  # fetch adds it
    data, failures, skipped = fetch_craft_data(
        _craft_client(ROBOTS_ALLOW, []), sleep=lambda _s: None
    )
    assert failures == [] and skipped == []
    assert data["version"] == "1.0.0.2.8"  # the fixture index page version
    p = tmp_path / "cd.json"
    save_craft_data(p, data)
    assert load_craft_data(p).version == "1.0.0.2.8"


# --------------------------------------------------------------------------- CLI


def test_cli_craft_data_refresh(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "cd.json"
    cfg = Settings(data_dir=tmp_path)
    factory = lambda _c: _craft_client(ROBOTS_ALLOW, [])  # noqa: E731
    args = ["craft-data", "refresh", "--out", str(out)]
    assert main(args, settings=cfg, client_factory=factory) == 0
    assert "craft data saved" in capsys.readouterr().out
    assert load_craft_data(out).base_by_name("Clasped Sceptre") is not None
    broken = lambda _c: _craft_client(ROBOTS_ALLOW, [], mods_ok=False)  # noqa: E731
    assert main(args, settings=cfg, client_factory=broken) == 1
    assert "refusing to save" in capsys.readouterr().out
    assert main([*args, "--force"], settings=cfg, client_factory=broken) == 0


def test_cli_refresh_over_existing_seed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "cd.json"
    cfg = Settings(data_dir=tmp_path)
    args = ["craft-data", "refresh", "--out", str(out)]
    ok = lambda _c: _craft_client(ROBOTS_ALLOW, [])  # noqa: E731
    assert main(args, settings=cfg, client_factory=ok) == 0
    capsys.readouterr()
    # identical data over an existing identical seed: effects compare with effects
    # on both sides -> saved, not refused
    assert main(args, settings=cfg, client_factory=ok) == 0
    out2 = capsys.readouterr().out
    assert "craft data saved" in out2 and "0 pages skipped by robots.txt" in out2
    assert "refusing" not in out2
    # every essence page yields no effects -> refused over the saved seed
    mods, bases = _repoe()

    def bare(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS_ALLOW)
        if path == "/poe2/mods.json":
            return httpx.Response(200, text=json.dumps(mods))
        if path == "/poe2/base_items.json":
            return httpx.Response(200, text=json.dumps(bases))
        if path == "/poe2/":
            return httpx.Response(200, text=INDEX_HTML)
        return httpx.Response(200, text="<html><body><p>no tables here</p></body></html>")

    empty = lambda _c: httpx.Client(transport=httpx.MockTransport(bare))  # noqa: E731
    assert main(args, settings=cfg, client_factory=empty) == 1
    out3 = capsys.readouterr().out
    assert "refusing to save 0 effects" in out3
    assert load_craft_data(out).base_by_name("Clasped Sceptre") is not None  # seed intact


def test_currency_whitelist_keeps_tiers_and_unmodelled_crafting_items() -> None:
    """R3/R9: Greater/Perfect Transmutation and Regal, catalysts, fluxes and Orbs of
    Sacrifice are kept (rules or the 'not modelled' list need them); the plain "Gold"
    currency (a suffix match for the Forgemark materials) and unrelated currency are not."""
    mods, bases = _repoe()
    cur = build_craft_data(mods, bases, _pages())["currencies"]
    for name in (
        "Greater Orb of Transmutation",
        "Perfect Orb of Transmutation",
        "Greater Regal Orb",
        "Perfect Regal Orb",
        "Flesh Catalyst",
        "Blazing Flux",
        "Yaomac's Orb of Sacrifice",
    ):
        assert name in cur, name
    assert "Gold" not in cur  # exact Forgemark names only, no suffix match
    assert "Blacksmith's Whetstone" not in cur
    assert "Thaumaturgic Flux (Level 1)" not in cur  # upgrades gems, not items
    assert "Crimson Iron" in cur  # a real Forgemark material still matches


def test_bundled_seed_holds_the_tiers_and_not_gold() -> None:
    cur = load_craft_data().currencies
    for name in (
        "Greater Orb of Transmutation",
        "Perfect Orb of Augmentation",
        "Perfect Regal Orb",
    ):
        assert name in cur, name
    assert "Gold" not in cur and "Flesh Catalyst" in cur


def test_bloodbound_essence_is_an_essence() -> None:
    """1.0.1: "Bloodbound Essence" is an essence without the "Essence of " prefix; only the
    exact name counts, and it has no tier."""
    assert ESSENCE_RE.match("Bloodbound Essence")
    assert not ESSENCE_RE.match("Bloodbound Essence X")
    assert _essence_tier("Bloodbound Essence") == "normal"
    assert _essence_tier("Lesser Essence of Ice") == "lesser"
