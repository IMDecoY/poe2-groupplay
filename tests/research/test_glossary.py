from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from poe2gp.research.glossary import (
    fetch_all_glossaries,
    fetch_glossary,
    load_glossary,
    parse_poe2db_links,
    save_glossary,
    terms_in,
    to_english,
)

SNIPPET = """
<a href="/cn/Ritualist">仪祭师</a>
<a href="Earthbreaker">裂地之灵</a>
<a href="/cn/Acolyte_of_Chayula">夏乌拉追随者</a>
<a href="/cn/Items">物品</a>
<a href="/cn/Lich">Lich</a>
"""


def test_parse_poe2db_links() -> None:
    g = parse_poe2db_links(SNIPPET)
    assert g == {
        "仪祭师": "Ritualist",
        "裂地之灵": "Earthbreaker",
        "夏乌拉追随者": "Acolyte of Chayula",
    }


def _client(pages: dict[str, httpx.Response]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.path.rsplit("/", 1)[-1]
        return pages.get(page, httpx.Response(404, text="nope"))

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_glossary_merges_and_skips(monkeypatch) -> None:
    pages = {
        "Ascendancy_class": httpx.Response(200, text=SNIPPET),
        "Skill_Gems": httpx.Response(200, text='<a href="/cn/Walking_Calamity">灾厄步者</a>'),
        "Support_Gems": httpx.Response(404, text="nope"),
    }
    sleeps: list[float] = []
    g = fetch_glossary(_client(pages), sleep=sleeps.append)
    assert g["仪祭师"] == "Ritualist"
    assert g["裂地之灵"] == "Earthbreaker"
    assert g["灾厄步者"] == "Walking Calamity"
    assert "物品" not in g
    # 5 pages -> 4 sleeps of 2.0
    assert sleeps == [2.0, 2.0, 2.0, 2.0]


def test_terms_in_longest_first() -> None:
    glossary = {"仪祭": "Ritual", "仪祭师": "Ritualist", "灵": "Spirit"}
    hits = terms_in("仪祭师与灵", glossary)
    # "仪祭" is a substring of "仪祭师", so all three occur; longest first
    assert hits == [("仪祭师", "Ritualist"), ("仪祭", "Ritual"), ("灵", "Spirit")]


def test_to_english() -> None:
    g = {"仪祭师": "Ritualist"}
    assert to_english("仪祭师 稀有度 MF", g) == "Ritualist 稀有度 MF"
    assert to_english("Ritualist", g) == "Ritualist"


def test_save_load_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "cn_glossary.json"
    mapping = {"裂地之灵": "Earthbreaker", "仪祭师": "Ritualist"}
    save_glossary(mapping, path)
    assert load_glossary(path) == mapping
    # cached per file version: a refreshed file is picked up (see test_load_glossary_reloads...)
    assert load_glossary(path) == mapping


def test_parse_href_after_other_attributes() -> None:
    page = (
        '<a class="Huntress" data-hover="?s=abc%2B" href="/cn/Ritualist">仪祭师</a>'
        '<a class="x" href="Earthbreaker">裂地之灵</a>'
    )
    assert parse_poe2db_links(page) == {"仪祭师": "Ritualist", "裂地之灵": "Earthbreaker"}


def test_fetch_drops_stray_labels_for_same_english_name() -> None:
    page = (
        '<a href="/cn/Sorceress">魔巫</a><a href="/cn/Sorceress">魔巫</a>'
        '<a href="/cn/Sorceress">元素</a><a href="/cn/Ritualist">仪祭师</a>'
    )
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page)))
    g = fetch_glossary(client, sleep=lambda _s: None)
    assert g == {"魔巫": "Sorceress", "仪祭师": "Ritualist"}


GL = {
    "行者": "Monk",
    "闪电": "Lightning",
    "冻结": "Freeze",
    "女巫": "Witch",
    "冰霜新星": "Ice Nova",
    "仪祭师": "Ritualist",
    "魔巫": "Sorceress",
}


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("仪式行者光环辅助", "仪式行者光环辅助"),  # a term inside an unknown word stays untouched
        ("闪电箭", "闪电箭"),
        ("冻结流女巫", "冻结流女巫"),
        ("冰霜新星法师", "冰霜新星法师"),
        ("仪祭师", "Ritualist"),
        ("仪祭师 MF", "Ritualist MF"),
        ("冻结女巫", "Freeze Witch"),  # fully covered by terms
        ("510 仪祭师 carry", "510 Ritualist carry"),
        ("Ritualist", "Ritualist"),
    ],
)
def test_to_english_only_maps_fully_covered_runs(name: str, expected: str) -> None:
    assert to_english(name, GL) == expected


def test_parse_drops_language_links_and_non_english_slugs() -> None:
    page = (
        '<a href="/cn/Unique_item">CN 简体中文</a>'
        '<a href="/cn/%E5%86%B0%E7%82%8E">冰炎</a>'
        '<a href="/cn/Bad%0Aname">坏名字</a>'
        '<a href="/cn/Ingenuity">巧思 皮革腰带</a>'
    )
    assert parse_poe2db_links(page) == {"巧思 皮革腰带": "Ingenuity", "巧思": "Ingenuity"}


def test_parse_tw_prefixed_links() -> None:
    page = '<a href="/tw/Tactician">智勇軍師</a>'
    assert parse_poe2db_links(page) == {"智勇軍師": "Tactician"}


def test_fetch_all_glossaries_merges_bases() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/cn/"):
            return httpx.Response(200, text='<a href="/cn/Ritualist">仪祭师</a>')
        return httpx.Response(
            200,
            text='<a href="/tw/Tactician">智勇軍師</a><a href="/tw/Ritualist">仪祭师</a>',
        )

    sleeps: list[float] = []
    g = fetch_all_glossaries(
        httpx.Client(transport=httpx.MockTransport(handler)), sleep=sleeps.append
    )
    assert g["智勇軍師"] == "Tactician"
    assert g["仪祭师"] == "Ritualist"  # shared key: earlier (cn) base wins
    assert sleeps == [2.0] * 9  # 4 inter-page sleeps x2 bases + 1 inter-base sleep


def test_load_glossary_reloads_after_refresh(tmp_path: Path) -> None:
    import os

    p = tmp_path / "g.json"
    save_glossary({"仪祭师": "Ritualist"}, p)
    first = load_glossary(p)
    first["x"] = "mutated"  # callers get their own copy
    save_glossary({"魔巫": "Sorceress"}, p)
    os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns + 10_000_000))
    assert load_glossary(p) == {"魔巫": "Sorceress"}
