from __future__ import annotations

from poe2gp.links import (
    item_trade_url,
    ninja_builds_url,
    ninja_league_url,
    pob_link,
    poe2db_url,
    trade_query,
    trade_url,
)


def test_trade_unique() -> None:
    assert (
        trade_url("Standard", name="Gravebind")
        == "https://www.pathofexile.com/trade2/search/poe2/Standard?q=%7B%22query%22%3A%7B%22status%22%3A%7B%22option%22%3A%22securable%22%7D%2C%22name%22%3A%22Gravebind%22%7D%2C%22sort%22%3A%7B%22price%22%3A%22asc%22%7D%7D"
    )


def test_trade_stats() -> None:
    q = trade_query(stats=[("stat1", 10.0, None)])
    assert q["query"]["stats"] == [
        {"type": "and", "filters": [{"id": "stat1", "value": {"min": 10.0}}]}
    ]


def test_trade_league_spaces() -> None:
    url = trade_url("Forbidden Rites")
    assert "search/poe2/Forbidden%20Rites?" in url


def test_item_trade_kinds() -> None:
    assert "name=Gravebind" not in trade_url("Standard", name="Gravebind").replace("%22", '"')
    # unique
    u = trade_url("Standard", name="Gravebind", type_="Belt")
    assert "%22name%22%3A%22Gravebind%22" in u and "%22type%22%3A%22Belt%22" in u
    # gem/currency/other
    g = item_trade_url("Standard", "Anger", kind="gem")
    assert "%22type%22%3A%22Anger%22" in g
    c = item_trade_url("Standard", "Orb of Transmutation", kind="currency")
    assert "Orb%20of%20Transmutation" in c
    # rare
    r = item_trade_url("Standard", "Life Steal Boots", kind="rare")
    assert "%22term%22%3A%22Life%20Steal%20Boots%22" in r
    # unique with base_type
    ub = item_trade_url("Standard", "Gravebind", base_type="Heavy Belt")
    assert "%22name%22%3A%22Gravebind%22" in ub and "Heavy%20Belt" in ub


def test_poe2db() -> None:
    assert poe2db_url("Adonia's Ego") == "https://poe2db.tw/us/Adonia%27s_Ego"
    assert poe2db_url("  Padded   Vest ") == "https://poe2db.tw/us/Padded_Vest"


def test_ninja_builds() -> None:
    full = ninja_builds_url(
        "Forbidden Rites",
        cls="Monk",
        skills=["Anger", "Freezing Arrow"],
        items=["Unique Belt"],
        timemachine="3",
    )
    assert full.startswith("https://poe.ninja/poe2/builds/Forbidden%20Rites?")
    assert "class=Monk" in full and "skills=Anger%2CFreezing+Arrow" in full
    assert "items=Unique+Belt" in full and "timemachine=3" in full
    # empty omitted
    assert ninja_builds_url("League", skills=[], items=[]) == ninja_league_url("League")
    assert "?" not in ninja_builds_url("League")
    assert ninja_builds_url("League", cls="Druid") == ninja_league_url("League") + "?class=Druid"
    assert (
        ninja_builds_url("League", skills=["A", "B"])
        == ninja_league_url("League") + "?skills=A%2CB"
    )


def test_pob_whitelist() -> None:
    assert pob_link("http://pobb.in/abc") is None
    assert pob_link("https://evil.example/pobb.in/x") is None
    assert pob_link("https://pobb.in/abc") == "https://pobb.in/abc"
    assert pob_link("https://www.poe.ninja/poe2/api/x") == "https://www.poe.ninja/poe2/api/x"
    assert pob_link("https://poe2db.tw/us/Adonia%27s_Ego") == "https://poe2db.tw/us/Adonia%27s_Ego"
