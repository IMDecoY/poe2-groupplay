"""planner_checks: pure check functions (spec 2026-12-22-build-planner T2.1-T2.4b)."""

from __future__ import annotations

import json

import pytest

from poe2gp import planner_checks as pc

# --------------------------------------------------------------------------- fixtures


def _res_stats() -> dict[str, float | None]:
    """T2.1: fire/cold/lightning 75/76/75, max 75/77/75, overcap 0/33/10.

    Key set as the real engine emits it (``<X>ResistMax``, no ``Missing<X>Resist``).
    """
    return {
        "FireResist": 75.0,
        "FireResistMax": 75.0,
        "FireResistOverCap": 0.0,
        "ColdResist": 76.0,
        "ColdResistMax": 77.0,
        "ColdResistOverCap": 33.0,
        "LightningResist": 75.0,
        "LightningResistMax": 75.0,
        "LightningResistOverCap": 10.0,
        "ChaosResist": 30.0,
        "Life": 5000.0,
    }


# --------------------------------------------------------------------------- T2.1


def test_res_overcap() -> None:
    checks = pc.res_checks(_res_stats(), overcap_warn=10)
    by_stat = {c["stat"]: c for c in checks if c["kind"] == "res"}
    cold = by_stat["ColdResist"]
    assert cold["status"] == "warn"
    assert "33% over" in cold["message"]
    assert by_stat["FireResist"]["status"] == "ok"
    assert by_stat["LightningResist"]["status"] == "ok"
    # JSON-serialisable
    json.dumps(checks)


# --------------------------------------------------------------------------- T2.2


def test_target_overrides_cap() -> None:
    stats = {**_res_stats(), "LightningResist": -250.0, "LightningResistOverCap": 0.0}
    targets = [{"stat": "LightningResist", "op": "<=", "value": -200.0, "label": "Doryani"}]
    res = pc.res_checks(stats, targets, overcap_warn=10)
    # the cap rule for lightning is replaced by the target: no cap check at all
    assert all(c["stat"] != "LightningResist" for c in res)
    tgt = pc.target_checks(stats, targets)
    assert len(tgt) == 1
    assert tgt[0]["status"] == "ok"
    assert "met" in tgt[0]["message"]
    # unmet target says how much is needed
    stats2 = {**stats, "LightningResist": -150.0}
    tgt2 = pc.target_checks(stats2, targets)
    assert tgt2[0]["status"] == "missing"
    assert "50" in tgt2[0]["message"]


# --------------------------------------------------------------------------- T2.3


def test_attribute_deficit() -> None:
    stats = {
        "ReqStr": 249.0,
        "Str": 224.0,
        "ReqDex": 100.0,
        "Dex": 150.0,
        "ReqInt": 50.0,
        "Int": 80.0,
    }
    checks = pc.attribute_checks(stats)
    missing = [c for c in checks if c["status"] == "missing"]
    assert len(missing) == 1
    assert missing[0]["message"] == "Missing 25 Strength."
    assert missing[0]["stat"] == "Str"


# --------------------------------------------------------------------------- T2.4


def test_tweak_hint_overcap() -> None:
    stats = {
        "ColdResist": 94.0,
        "ColdResistMax": 94.0,
        "ColdResistOverCap": 19.0,
        "FireResist": 75.0,
        "FireResistMax": 75.0,
        "FireResistOverCap": 0.0,
        "LightningResist": 75.0,
        "LightningResistMax": 75.0,
        "LightningResistOverCap": 0.0,
    }
    sources = {
        "ColdResist": [
            ("Tree: Prism Guard", 15.0),
            ("Item: Large Cluster Jewel", 20.0),  # alone > overcap: not a respec candidate
        ]
    }
    hints = pc.tweak_hints(stats, sources, overcap_warn=10)
    assert len(hints) == 1
    assert "Prism Guard" in hints[0]["message"]
    assert "19%" in hints[0]["message"]
    assert hints[0]["kind"] == "hint"


def test_tweak_hint_wording_by_source() -> None:
    stats = {"ColdResist": 94.0, "ColdResistMax": 75.0, "ColdResistOverCap": 19.0}
    sources = {
        "ColdResist": [
            ("Tree: Prism Guard", 15.0),
            ("Item: Svalinn (Weapon 2)", 12.0),
            ("Jewel: Pale Sovereign's Demand", 10.0),
        ]
    }
    msgs = {h["source"]: h["message"] for h in pc.tweak_hints(stats, sources, overcap_warn=10)}
    assert msgs["Tree: Prism Guard"].endswith("could respec it.")
    assert msgs["Item: Svalinn (Weapon 2)"].endswith("an affix could be swapped or rerolled.")
    assert msgs["Jewel: Pale Sovereign's Demand"].endswith("the jewel could be swapped.")
    assert "respec" not in msgs["Item: Svalinn (Weapon 2)"]
    assert "respec" not in msgs["Jewel: Pale Sovereign's Demand"]


def test_tweak_hint_undercap_uses_goal_sources() -> None:
    stats = {"ColdResist": 50.0, "ColdResistMax": 75.0, "ColdResistOverCap": 0.0}
    goal_sources = {"ColdResist": [("Tree: Cold Conversion", 30.0), ("Jewel: Small Jewel", 5.0)]}
    hints = pc.tweak_hints(stats, {}, overcap_warn=10, goal_sources=goal_sources)
    assert len(hints) == 1
    assert "Missing 25% Cold" in hints[0]["message"]
    assert "Tree: Cold Conversion" in hints[0]["message"]


# --------------------------------------------------------------------------- T2.4b


def test_empty_socket_warning() -> None:
    before = {
        "sockets": {"Weapon 2": {"count": 2, "runes": ["Ox Idol of Resolution", "Rune of Thawing"]}}
    }
    after = {"sockets": {"Weapon 2": {"count": 2, "runes": []}}}
    checks = pc.empty_socket_warnings(before, after, "Weapon 2")
    assert len(checks) == 1
    assert checks[0]["status"] == "warn"
    assert "2 empty socket(s)" in checks[0]["message"]
    assert "Ox Idol of Resolution" in checks[0]["message"]
    assert "Rune of Thawing" in checks[0]["message"]
    # no warning when the base had no runes either
    assert pc.empty_socket_warnings({"sockets": {}}, after, "Weapon 2") == []
    # no warning when every socket is filled
    filled = {"sockets": {"Weapon 2": {"count": 2, "runes": ["Rune A", "Rune B"]}}}
    assert pc.empty_socket_warnings(before, filled, "Weapon 2") == []


# --------------------------------------------------------------------------- extra


def test_ci_build_hides_chaos_res() -> None:
    stats = {
        "Life": 1.0,
        "ChaosMaximumHitTaken": None,
        "ChaosResist": 0.0,
        "FireResist": 75.0,
        "FireResistMax": 75.0,
        "FireResistOverCap": 0.0,
        "ColdResist": 75.0,
        "ColdResistMax": 75.0,
        "ColdResistOverCap": 0.0,
        "LightningResist": 75.0,
        "LightningResistMax": 75.0,
        "LightningResistOverCap": 0.0,
    }
    checks = pc.res_checks(stats, overcap_warn=10)
    assert all(c["stat"] != "ChaosResist" for c in checks)
    # non-CI build does get the chaos info
    stats2 = {**stats, "Life": 5000.0, "ChaosMaximumHitTaken": 900.0}
    assert any(c["stat"] == "ChaosResist" for c in pc.res_checks(stats2, overcap_warn=10))


def test_real_shape_resistmax_cap() -> None:
    """Real engine key set: ``<X>ResistMax`` is the cap; no ``Missing<X>Resist`` keys."""
    stats = {
        "ColdResist": 54.0,
        "ColdResistMax": 75.0,
        "ColdResistOverCap": 0.0,
        "FireResist": 75.0,
        "FireResistMax": 75.0,
        "FireResistOverCap": 0.0,
        "LightningResist": -170.0,
        "LightningResistMax": 75.0,
        "LightningResistOverCap": 0.0,
    }
    checks = pc.res_checks(stats, overcap_warn=10)
    cold = next(c for c in checks if c["stat"] == "ColdResist")
    assert cold["status"] == "missing"  # undercap is not the amber of a harmless overcap
    assert cold["message"] == "Missing 21% Cold resistance."
    # Doryani: lightning is judged by its target, not by the cap
    targets = [{"stat": "LightningResist", "op": "<=", "value": -200.0}]
    checks2 = pc.res_checks(stats, targets, overcap_warn=10)
    assert all(c["stat"] != "LightningResist" for c in checks2)
    tgt = pc.target_checks(stats, targets)
    assert tgt[0]["status"] == "missing"
    assert tgt[0]["message"] == (
        "Lightning resistance 30 too high (have \u2212170, want \u2264 \u2212200)."
    )


def test_resistmax_falls_back_to_missing_keys() -> None:
    """Older snapshots without ResistMax: cap = Resist + MissingResist."""
    stats = {"ColdResist": 54.0, "MissingColdResist": 21.0, "ColdResistOverCap": 0.0}
    cold = next(c for c in pc.res_checks(stats) if c["stat"] == "ColdResist")
    assert cold["status"] == "missing"
    assert cold["message"] == "Missing 21% Cold resistance."


def test_spirit_check() -> None:
    ok = pc.spirit_check({"Spirit": 100.0, "SpiritReserved": 80.0})
    assert ok[0]["status"] == "ok"
    capped = pc.spirit_check({"Spirit": 197.0, "SpiritReserved": 197.0, "SpiritUnreserved": -31.0})
    assert capped[0]["status"] == "missing" and "Missing 31 Spirit." in capped[0]["message"]
    bad = pc.spirit_check({"Spirit": 100.0, "SpiritReserved": 120.0})
    assert bad[0]["status"] == "missing"
    assert "Missing 20 Spirit." in bad[0]["message"]
    assert pc.spirit_check({}) == []


def test_goal_gap_and_slot_diff() -> None:
    current = {"stats": {"TotalEHP": 60000.0, "Life": 5000.0}, "slots": {"Weapon 2": "Svalinn"}}
    goal = {"stats": {"TotalEHP": 72000.0, "Life": 5000.0}, "slots": {"Weapon 2": "Nightfall"}}
    gaps = pc.goal_gap(current, goal)
    ehp = next(c for c in gaps if c["stat"] == "TotalEHP")
    assert ehp["value"] == 12000.0
    assert "higher" in ehp["message"]
    diffs = pc.slot_diff(current, goal)
    assert len(diffs) == 1
    assert "Nightfall" in diffs[0]["message"]


def test_delta_handles_infinite_values() -> None:
    before = {"stats": {"ChaosMaximumHitTaken": None, "Life": 1.0}}
    after = {"stats": {"ChaosMaximumHitTaken": 5000.0, "Life": 5000.0}}
    checks = pc.delta(before, after)
    chaos = next(c for c in checks if c["stat"] == "ChaosMaximumHitTaken")
    assert chaos["status"] == "info"  # immune -> finite: no crash, no sign maths
    life = next(c for c in checks if c["stat"] == "Life")
    assert life["status"] == "ok"
    # lower-is-better target flips the sign rule
    targets = [{"stat": "MovementSpeedMod", "op": "<=", "value": 0.0}]
    checks2 = pc.delta(
        {"stats": {"MovementSpeedMod": -30.0}}, {"stats": {"MovementSpeedMod": -10.0}}, targets
    )
    assert checks2[0]["status"] == "warn"  # slower is worse here


def test_all_checks_goal_contributor_hint() -> None:
    current = {
        "stats": {"ColdResist": 50.0, "ColdResistMax": 75.0, "ColdResistOverCap": 0.0},
        "sources": {},
    }
    goal = {"stats": {}, "sources": {"ColdResist": [("Jewel: X", 15.0)]}}
    hints = [c for c in pc.all_checks(current, goal) if c["kind"] == "hint"]
    assert len(hints) == 1
    assert "Missing 25% Cold" in hints[0]["message"]
    assert "Jewel: X +15%" in hints[0]["message"]
    # without a goal there is no goal-contributor hint
    assert not [c for c in pc.all_checks(current) if c["kind"] == "hint"]


# --------------------------------------------------------------------------- final review


def test_c1_only_tree_item_jewel_give_hints() -> None:
    stats = {"ColdResist": 90.0, "ColdResistMax": 75.0, "ColdResistOverCap": 15.0}
    sources = {
        "ColdResist": [
            ("Skill: PurityOfIcePlayer", 10.0),
            ("Config/Custom", 5.0),
            ("Base", 12.0),
            ("Tree: Prism Guard", 15.0),
        ]
    }
    hints = pc.tweak_hints(stats, sources, overcap_warn=10)
    assert [h["source"] for h in hints] == ["Tree: Prism Guard"]
    assert not pc._hintable("Skill: X") and not pc._hintable("Base")
    assert pc._hintable("Item: A (Ring 1)") and not pc._flexible("Item: A (Ring 1)")
    assert pc._flexible("Jewel: J") and pc._flexible("Tree: T")


def test_c3_cap_unknown_is_info() -> None:
    stats = {"ColdResist": 54.0, "ColdResistOverCap": 0.0}  # neither ResistMax nor Missing
    cold = next(c for c in pc.res_checks(stats) if c["stat"] == "ColdResist")
    assert cold["status"] == "info"
    assert "cap unknown" in cold["message"] and "at cap" not in cold["message"]


def test_c4_missing_key_vs_infinite() -> None:
    # absent key: no res check and "not available" for a target
    assert pc.res_checks({"Life": 100.0}) == []
    tgt = pc.target_checks({}, [{"stat": "TotalEHP", "op": ">=", "value": 10}])
    assert tgt[0]["status"] == "info" and "not available" in tgt[0]["message"]
    # present + None = infinite
    stats = {"ChaosMaximumHitTaken": None, "Life": 100.0}
    ge = pc.target_checks(stats, [{"stat": "ChaosMaximumHitTaken", "op": ">=", "value": 5000}])
    assert ge[0]["status"] == "ok"
    le = pc.target_checks(stats, [{"stat": "ChaosMaximumHitTaken", "op": "<=", "value": 5000}])
    assert le[0]["status"] == "missing"
    # a non-CI res that is really None reads immune; chaos with a present infinite hit and
    # Life 1 is CI (hidden); a missing ChaosMaximumHitTaken is not CI
    imm = pc.res_checks({"FireResist": None})
    assert imm[0]["status"] == "info" and "immune" in imm[0]["message"]
    assert pc.res_checks({"Life": 1.0, "ChaosResist": 0.0}) != []


def test_c5_requirements_and_overcap_lower_is_better() -> None:
    def status(stat: str, b: float, a: float) -> str:
        checks = pc.delta({"stats": {stat: b}}, {"stats": {stat: a}})
        return checks[0]["status"]

    assert status("ReqStr", 100.0, 200.0) == "warn"
    assert status("ReqStr", 200.0, 100.0) == "ok"
    assert status("SpiritReserved", 50.0, 80.0) == "warn"
    assert status("ColdResistOverCap", 0.0, 20.0) == "warn"
    assert status("TotalEHP", 1000.0, 2000.0) == "ok"


def test_c6_number_formatting() -> None:
    assert pc._fmt(85_000.0) == "85,000"
    assert pc._fmt(1_250_000.0) == "1,250,000"
    assert pc._fmt(54.0) == "54"
    assert pc._fmt(12.5) == "12.5"
    assert pc._fmt(-150.0) == "\u2212150"
    assert pc._fmt(0.00001) == "0"
    for text in (pc._fmt(x) for x in (1e9, 1e-9, 123456.7, 99.999)):
        assert "e" not in text.lower()
    checks = pc.delta({"stats": {"TotalEHP": 60_000.0}}, {"stats": {"TotalEHP": 72_144.0}})
    assert checks[0]["message"] == "Effective HP: 60,000 -> 72,144 (+12,144)."


def test_c7_goal_hint_needs_contributors_and_is_new() -> None:
    stats = {"ColdResist": 50.0, "ColdResistMax": 75.0, "ColdResistOverCap": 0.0}
    goal = {"ColdResist": [("Jewel: X", 15.0), ("Item: Ring", 20.0), ("Tree: Have", 8.0)]}
    cur_sources = {"ColdResist": [("Tree: Have", 8.0)]}
    hints = pc.tweak_hints(stats, cur_sources, goal_sources=goal)
    assert len(hints) == 1
    msg = hints[0]["message"]
    assert msg.endswith("Jewel: X +15%.")  # only unowned flexible sources, full stop
    assert "Tree: Have" not in msg and "Item: Ring" not in msg
    assert "the goal build gets this res from" in msg
    # nothing the goal offers that the build lacks -> no hint
    assert (
        pc.tweak_hints(stats, cur_sources, goal_sources={"ColdResist": [("Tree: Have", 8.0)]}) == []
    )
    assert pc.tweak_hints(stats, {}, goal_sources={"ColdResist": [("Skill: S", 9.0)]}) == []


def test_c8_target_wording_and_stat_names() -> None:
    le = pc.target_checks(
        {"LightningResist": -150.0}, [{"stat": "LightningResist", "op": "<=", "value": -200}]
    )
    assert le[0]["message"] == (
        "Lightning resistance 50 too high (have \u2212150, want \u2264 \u2212200)."
    )
    ge = pc.target_checks(
        {"TotalEHP": 85_000.0}, [{"stat": "TotalEHP", "op": ">=", "value": 90_000}]
    )
    assert ge[0]["message"] == "Effective HP 5,000 short (have 85,000, want \u2265 90,000)."
    ok = pc.target_checks(
        {"TotalEHP": 95_000.0}, [{"stat": "TotalEHP", "op": ">=", "value": 90_000}]
    )
    assert ok[0]["status"] == "ok" and "Effective HP" in ok[0]["message"]
    # exported map, with a fallback for unknown keys
    assert pc.STAT_NAMES["FireResist"] == "Fire resistance"
    assert pc.STAT_NAMES["PhysicalMaximumHitTaken"] == "Biggest physical hit"
    assert pc.stat_name("Nope") == "Nope"
    gap = pc.goal_gap({"stats": {"TotalEHP": 1000.0}}, {"stats": {"TotalEHP": 2000.0}})
    assert gap[0]["message"].startswith("Effective HP: goal 2,000, current 1,000 (+1,000")


def test_c9_bad_targets_raise() -> None:
    stats = {"TotalEHP": 1.0}
    for bad in (
        {"stat": "TotalEHP", "op": ">", "value": 1},
        {"stat": "TotalEHP", "op": None, "value": 1},
        {"stat": "TotalEHP", "op": ">=", "value": None},
        {"stat": "TotalEHP", "op": ">=", "value": "x"},
    ):
        with pytest.raises(ValueError):
            pc.target_checks(stats, [bad])
        with pytest.raises(ValueError):
            pc.all_checks({"stats": stats}, targets=[bad])


def _elem_stats(fire: float, cold: float, light: float) -> dict[str, float]:
    out: dict[str, float] = {}
    for key, over in (("Fire", fire), ("Cold", cold), ("Lightning", light)):
        out.update({f"{key}Resist": 75.0 + over, f"{key}ResistMax": 75.0})
        out[f"{key}ResistOverCap"] = over
    return out


def test_n1_all_elemental_rows_are_hinted_once_and_only_if_safe() -> None:
    ring = ("Item: Ring (Ring 1) (all elemental)", 10.0)
    sources = {k: [ring] for k in ("FireResist", "ColdResist", "LightningResist")}
    # the reproduction: fire overcap 20, cold 0 -> dropping the ring leaves cold 10% short
    assert pc.tweak_hints(_elem_stats(20, 0, 0), sources, overcap_warn=10) == []
    assert pc.tweak_hints(_elem_stats(20, 20, 5), sources, overcap_warn=10) == []
    # all three overcapped by >= 10 (and above the warn level): exactly one hint
    hints = pc.tweak_hints(_elem_stats(20, 15, 12), sources, overcap_warn=10)
    assert len(hints) == 1
    msg = hints[0]["message"]
    assert "+10% all elemental res" in msg and "Ring (Ring 1)" in msg
    assert msg.endswith("an affix could be swapped or rerolled.")
    # one element over the warn level is enough to trigger; the row must fit the lowest overcap
    small = {k: [("Item: Ring (Ring 1) (all elemental)", 5.0)] for k in sources}
    assert len(pc.tweak_hints(_elem_stats(40, 40, 8), small, overcap_warn=10)) == 1
    assert pc.tweak_hints(_elem_stats(8, 8, 8), small, overcap_warn=10) == []
    # value larger than the smallest overcap: no hint
    big = {k: [("Item: Ring (Ring 1) (all elemental)", 14.0)] for k in sources}
    assert pc.tweak_hints(_elem_stats(20, 15, 12), big, overcap_warn=10) == []
    # a plain per-element row still hints on its own element
    own = {"FireResist": [("Item: Ring (Ring 1)", 10.0)]}
    assert len(pc.tweak_hints(_elem_stats(20, 0, 0), own, overcap_warn=10)) == 1
    # the suffix constant matches the engine's
    from poe2gp.pob_engine._lua import ELEMENTAL_SUFFIX

    assert pc._ALL_ELEMENTAL == ELEMENTAL_SUFFIX


def test_n2_infinite_distance_is_null_valid_json() -> None:
    stats = {"ChaosMaximumHitTaken": None}
    checks = pc.target_checks(stats, [{"stat": "ChaosMaximumHitTaken", "op": "<=", "value": 5000}])
    assert checks[0]["status"] == "missing" and checks[0]["distance"] is None
    json.dumps(checks, allow_nan=False)  # strict JSON: no Infinity


def test_n3_fmt_nan_and_infinities() -> None:
    assert pc._fmt(float("nan")) == "unknown"
    assert pc._fmt(float("inf")) == "infinite"
    assert pc._fmt(float("-inf")) == "\u2212infinite"
    assert pc._fmt(None) == "infinite"
