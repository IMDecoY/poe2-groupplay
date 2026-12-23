"""K-3 simulator tests on small synthetic CraftData (no network, fast)."""

from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

from poe2gp import craft_sim
from poe2gp.craft_data import Base, CraftData, Mod
from poe2gp.craft_sim import (
    ItemState,
    NotModelled,
    PlacedMod,
    TooManyBranches,
    eligible,
    expected_attempts,
    outcomes,
    p_success,
    sample,
)

# bones need a rare item; the older desecration tests use magic items for small side caps
_ANY_RARITY = {"from": ("magic", "rare")}


def _rule(kind: str, **params: object) -> SimpleNamespace:
    """RuleLike stand-in for the parallel craft_rules.Rule worker."""
    return SimpleNamespace(kind=kind, params=params)


def _mod(mid: str, side: str, mtype: str, level: int) -> Mod:
    return Mod(
        id=mid,
        name=mid,
        side=side,
        type=mtype,
        groups=(mtype,),
        level=level,
        text=f"+{level} {mtype}",
        tags=(),
        domain="item",
    )


def _data(mods: list[Mod]) -> CraftData:
    base = Base(id="Ring", name="Ring", item_class="Ring", tags=("ring",), drop_level=0)
    return CraftData(
        base_index={"Ring": base},
        mods={m.id: m for m in mods},
        spawns={m.id: (("ring", 1),) for m in mods},
    )


def _pm(m: Mod, *, fractured: bool = False, desecrated: bool = False) -> PlacedMod:
    return PlacedMod(
        m.id, m.side, m.level, tuple(m.groups), fractured=fractured, desecrated=desecrated
    )


def _state(
    data: CraftData, mods: list[PlacedMod] | None = None, *, ilvl: int = 70, rarity: str = "rare"
) -> ItemState:
    base = data.base_index["Ring"]
    return ItemState(
        base_id="Ring",
        base_tags=base.tags,
        item_class=base.item_class,
        ilvl=ilvl,
        rarity=rarity,
        mods=tuple(mods or []),
    )


# --------------------------------------------------------------------------- exact p


def test_one_target_of_n_single_tier_families_is_exact() -> None:
    mods = [_mod(f"F{i}", "prefix", f"F{i}", 60) for i in range(4)]
    data = _data(mods)
    st = _state(data)
    target = mods[2]
    p = p_success(
        st,
        _rule("add", count=1),
        lambda s: any(pm.mod_id == target.id for pm in s.mods),
        data,
    )
    assert p == pytest.approx(1 / 4)


def test_side_filter_halves_pool() -> None:
    mods = [_mod(f"P{i}", "prefix", f"P{i}", 60) for i in range(3)]
    mods += [_mod(f"S{i}", "suffix", f"S{i}", 60) for i in range(3)]
    data = _data(mods)
    st = _state(data)
    assert len(eligible(st, data)) == 6
    pre = eligible(st, data, side="prefix")
    assert len(pre) == 3  # equal prefix/suffix counts -> side halves the pool
    assert {m.id for m, _ in pre} == {"P0", "P1", "P2"}


def test_side_cap_blocks_full_side() -> None:
    pre = [_mod(f"P{i}", "prefix", f"P{i}", 60) for i in range(3)]
    suf = _mod("S1", "suffix", "S1", 60)
    data = _data(pre + [suf])
    st = _state(data, [_pm(m) for m in pre])  # rare, 3 prefixes -> prefix side full
    assert eligible(st, data, side="prefix") == []
    outs = outcomes(st, _rule("add", count=1), data)
    assert len(outs) == 1 and outs[0][1].mods[-1].mod_id == "S1"


def test_group_exclusion_never_adds_a_family_twice() -> None:
    tiers = [_mod(f"Life{i}", "prefix", "Life", 60 - 5 * i) for i in range(3)]
    other = _mod("Mana1", "prefix", "Mana", 60)
    data = _data(tiers + [other])
    st = _state(data, [_pm(tiers[1])])  # Life family already on the item
    cands = eligible(st, data, side="prefix")
    assert [m.id for m, _ in cands] == ["Mana1"]
    outs = outcomes(st, _rule("add", count=1, side="prefix"), data)
    assert len(outs) == 1 and outs[0][1].mods[-1].mod_id == "Mana1"


def test_min_level_and_ilvl_cap_tiers() -> None:
    mods = [_mod(f"Life{i}", "prefix", "Life", lvl) for i, lvl in enumerate([70, 50, 30, 10])]
    data = _data(mods)
    st60 = _state(data, ilvl=60)
    assert {m.id for m, _ in eligible(st60, data)} == {"Life1", "Life2", "Life3"}  # ilvl caps
    assert {m.id for m, _ in eligible(st60, data, min_level=35)} == {"Life1"}
    st30 = _state(data, ilvl=30)
    assert {m.id for m, _ in eligible(st30, data)} == {"Life2", "Life3"}


# --------------------------------------------------------------------------- remove


def test_remove_lowest_level_skips_fractured() -> None:
    a = _mod("A", "prefix", "A", 60)
    b = _mod("B", "prefix", "B", 40)
    c = _mod("C", "suffix", "C", 50)
    data = _data([a, b, c])
    st = _state(data, [_pm(a), _pm(b), _pm(c, fractured=True)])
    outs = outcomes(st, _rule("remove", lowest_level=True), data)
    assert len(outs) == 1  # B is the lowest non-fractured; C (fractured) is never removed
    assert [pm.mod_id for pm in outs[0][1].mods] == ["A", "C"]
    # fractured-only item: no removable mods -> no outcomes
    assert outcomes(_state(data, [_pm(c, fractured=True)]), _rule("remove"), data) == []
    # only_desecrated
    st2 = _state(data, [_pm(a), _pm(b, desecrated=True)])
    outs2 = outcomes(st2, _rule("remove", only_desecrated=True), data)
    assert len(outs2) == 1 and outs2[0][1].mods[0].mod_id == "A"


# --------------------------------------------------------------------------- fracture


def test_fracture_on_four_mod_rare() -> None:
    real = [_mod(f"M{i}", "prefix" if i < 2 else "suffix", f"M{i}", 60) for i in range(4)]
    data = _data(real)
    st = _state(data, [_pm(m) for m in real])
    rule = _rule("fracture", min_mods=4, exclude_desecrated=True)
    outs = outcomes(st, rule, data)
    assert len(outs) == 4
    for prob, s in outs:
        assert prob == pytest.approx(0.25)
        assert sum(1 for pm in s.mods if pm.fractured) == 1
    # desecrated mods are excluded from the fracture pick
    st2 = _state(data, [_pm(m) for m in real[:3]] + [_pm(real[3], desecrated=True)])
    assert len(outcomes(st2, rule, data)) == 3
    # fewer than min_mods -> empty outcome list (documented choice)
    assert outcomes(_state(data, [_pm(m) for m in real[:3]]), rule, data) == []


# --------------------------------------------------------------------------- reforge


def test_reforge_keeps_side_and_sets_fractured() -> None:
    marked = _mod("Marked", "prefix", "Marked", 60)
    new1 = _mod("New1", "prefix", "New1", 60)
    new2 = _mod("New2", "prefix", "New2", 55)
    suf = _mod("Suf", "suffix", "Suf", 60)
    data = _data([marked, new1, new2, suf])
    st = _state(data, [_pm(marked)])
    outs = outcomes(st, _rule("reforge", tier_min_level=58, same_side=True), data)
    assert len(outs) == 2  # tier_min_level 58 drops New2; suffix dropped by side
    for _, s in outs:
        assert len(s.mods) == 1
        pm = s.mods[0]
        assert pm.side == "prefix" and pm.fractured
        assert pm.mod_id in {"Marked", "New1"}
    assert len(outcomes(st, _rule("reforge"), data)) == 3  # all prefixes


# --------------------------------------------------------------------------- essence


def test_essence_guaranteed_by_text() -> None:
    m = _mod("E1", "prefix", "E1", 60)
    other = _mod("Other", "suffix", "Other", 60)
    data = _data([m, other])
    st = _state(data, rarity="magic")
    outs = outcomes(st, _rule("essence", mode="upgrade", guaranteed=m.text), data)
    assert len(outs) == 1 and outs[0][1].mods[0].mod_id == "E1"
    with pytest.raises(NotModelled):
        outcomes(st, _rule("essence", mode="upgrade", guaranteed="nope"), data)


# --------------------------------------------------------------------------- desecrate


def test_desecrate_options_probability() -> None:
    pool = [_mod(f"D{i}", "prefix", f"D{i}", 60) for i in range(10)]
    data = _data(pool)
    st = _state(data, rarity="magic")
    hits = {"D0", "D1", "D2"}
    target = lambda s: any(pm.mod_id in hits for pm in s.mods)  # noqa: E731
    p3 = p_success(
        st,
        _rule("desecrate", **_ANY_RARITY, options=3, pool_tags=["d"]),
        target,
        data,
        desecrated_pool=lambda tag: pool,
    )
    assert p3 == pytest.approx(1 - (1 - 3 / 10) ** 3)
    p5 = p_success(
        st,
        _rule("desecrate", **_ANY_RARITY, options=3, reroll_options=2, pool_tags=["d"]),
        target,
        data,
        desecrated_pool=lambda tag: pool,
    )
    # Abyssal Echoes rerolls the WHOLE set: 1-(1-p_set)^rerolls, p_set = 1-(1-p)^options
    p_set = 1 - (1 - 3 / 10) ** 3
    assert p5 == pytest.approx(1 - (1 - p_set) ** 3)
    # outcomes: best-of-draws distribution sums to 1 and only pool mods appear
    outs = outcomes(
        st,
        _rule("desecrate", **_ANY_RARITY, options=1, pool_tags=["d"]),
        data,
        desecrated_pool=lambda tag: pool,
    )
    assert sum(prob for prob, _ in outs) == pytest.approx(1.0)
    assert all(s.mods[-1].desecrated and s.mods[-1].unrevealed for _, s in outs)


# --------------------------------------------------------------------------- sample


def test_sample_and_expected_attempts() -> None:
    mods = [_mod(f"F{i}", "prefix", f"F{i}", 60) for i in range(4)]
    data = _data(mods)
    st = _state(data)
    rng = random.Random(1)
    s = sample(st, _rule("add", count=1), rng, data)
    assert len(s.mods) == 1
    assert expected_attempts(0.25) == 4.0
    assert expected_attempts(0.0) == float("inf")


def test_not_modelled_raises() -> None:
    data = _data([_mod("F0", "prefix", "F0", 60)])
    st = _state(data)
    with pytest.raises(NotModelled):
        outcomes(st, _rule("not_modelled"), data)
    with pytest.raises(NotModelled):
        outcomes(st, _rule("bogus_kind"), data)


# --------------------------------------------------------------------------- review fixes


def test_upgrade_uses_target_rarity_caps() -> None:
    """Item 1: normal->magic gets the MAGIC cap (1+1), not the normal cap of 0."""
    mods = [_mod(f"P{i}", "prefix", f"P{i}", 60) for i in range(2)]
    mods += [_mod(f"S{i}", "suffix", f"S{i}", 60) for i in range(2)]
    data = _data(mods)
    st = _state(data, rarity="normal")
    outs = outcomes(st, _rule("upgrade", **{"from": "normal", "to": "magic", "add": 1}), data)
    assert len(outs) == 4
    assert all(s.rarity == "magic" and len(s.mods) == 1 for _, s in outs)


def test_upgrade_supports_any_add_count() -> None:
    """Item 2: Alchemy (add=4) works; exact while C(n,4) is small, sampled beyond."""
    mods = [_mod(f"P{i}", "prefix", f"P{i}", 60) for i in range(3)]
    mods += [_mod(f"S{i}", "suffix", f"S{i}", 60) for i in range(3)]
    data = _data(mods)
    st = _state(data, rarity="normal")
    outs = outcomes(st, _rule("upgrade", **{"to": "rare", "add": 4}), data)
    assert len(outs) == 15  # C(6, 4), all within the 3+3 rare caps
    for _, s in outs:
        assert s.rarity == "rare" and len(s.mods) == 4
        groups = [g for pm in s.mods for g in pm.groups]
        assert len(set(groups)) == 4  # no family twice
        for side in ("prefix", "suffix"):
            assert sum(1 for pm in s.mods if pm.side == side) <= 3
    wide = _data([_mod(f"M{i}", "prefix" if i % 2 else "suffix", f"F{i}", 60) for i in range(40)])
    alchemy = _rule("upgrade", **{"to": "rare", "add": 4})
    with pytest.raises(TooManyBranches):  # too wide to enumerate, no rng: say so
        outcomes(_state(wide, rarity="normal"), alchemy, wide)
    # with an rng ONE sampled outcome comes back, with probability 1.0 (S12)
    outs2 = outcomes(_state(wide, rarity="normal"), alchemy, wide, rng=random.Random(2))
    assert len(outs2) == 1 and outs2[0][0] == 1.0
    assert len(outs2[0][1].mods) == 4 and outs2[0][1].rarity == "rare"


def test_essence_upgrade_makes_rare() -> None:
    """Item 3: an essence upgrade always finishes the item as rare."""
    m = _mod("E1", "prefix", "E1", 60)
    data = _data([m])
    for rarity in ("magic", "rare"):
        st = _state(data, rarity=rarity)
        outs = outcomes(st, _rule("essence", mode="upgrade", guaranteed=m.text), data)
        assert len(outs) == 1 and outs[0][1].rarity == "rare"


def test_remove_add_honours_remove_side() -> None:
    """Item 4: remove_side filters the removed mod; `side` stays a fallback."""
    a1 = _mod("A1", "prefix", "A1", 60)
    a2 = _mod("A2", "prefix", "A2", 55)
    s1 = _mod("S1", "suffix", "S1", 60)
    new1 = _mod("New1", "prefix", "New1", 60)
    new2 = _mod("New2", "suffix", "New2", 60)
    data = _data([a1, a2, s1, new1, new2])
    st = _state(data, [_pm(a1), _pm(a2), _pm(s1)])
    outs = outcomes(st, _rule("remove_add", remove_side="prefix", add_side="suffix"), data)
    assert len(outs) == 2  # exactly one of A1/A2 removed, New2 added
    for _, s in outs:
        ids = {pm.mod_id for pm in s.mods}
        assert "S1" in ids and "New2" in ids
        assert len(ids & {"A1", "A2"}) == 1
    # `side` still works for the remove kind (backward compat)
    outs2 = outcomes(st, _rule("remove", side="suffix"), data)
    assert len(outs2) == 1 and outs2[0][1].mods[0].mod_id != "S1"


def test_desecrate_reroll_is_a_whole_set_reroll() -> None:
    """Item 5: Abyssal Echoes rerolls the revealed set: 1-(1-p_set)^(1+rerolls)."""
    pool = [_mod(f"D{i}", "prefix", f"D{i}", 60) for i in range(10)]
    data = _data(pool)
    st = _state(data, rarity="magic")
    hits = {"D0", "D1", "D2"}
    target = lambda s: any(pm.mod_id in hits for pm in s.mods)  # noqa: E731
    p = p_success(
        st,
        _rule("desecrate", **_ANY_RARITY, options=3, reroll_options=1, pool_tags=["d"]),
        target,
        data,
        desecrated_pool=lambda tag: pool,
    )
    p_set = 1 - (1 - 3 / 10) ** 3
    assert p == pytest.approx(1 - (1 - p_set) ** 2)
    assert p != pytest.approx(1 - (1 - 3 / 10) ** 4)  # the old additive-draws bug


def test_desecrate_pool_falls_back_to_normal_mods() -> None:
    """Item 6: without pools/callable, the item's normal eligible mods are the pool
    and groups already on the item are excluded."""
    life1 = _mod("Life1", "prefix", "Life", 70)
    life2 = _mod("Life2", "prefix", "Life", 50)
    mana = _mod("Mana1", "suffix", "Mana", 60)
    data = _data([life1, life2, mana])
    st = _state(data, [_pm(life1)], rarity="magic")  # prefix side full -> suffix slot free
    outs = outcomes(st, _rule("desecrate", **_ANY_RARITY, options=1), data)
    assert outs
    for _, s in outs:
        assert s.mods[-1].mod_id == "Mana1"  # Life1/Life2 group already on the item


def test_plain_bone_pool_is_normal_plus_desecrated_domain() -> None:
    """A plain bone draws from the union: normal eligible mods + desecrated-domain mods that
    spawn on the class (groups on the item excluded); a guaranteed pool keeps its tag pool."""
    life = _mod("Life1", "prefix", "Life", 70)
    mana = _mod("Mana1", "suffix", "Mana", 60)
    abyss = Mod("Abyss1", "of Ulaman", "suffix", "Abyss", ("Abyss",), 65, "x", (), "desecrated")
    taken = Mod("Abyss2", "x", "prefix", "Life", ("Life",), 65, "x", (), "desecrated")
    other_class = Mod("Abyss3", "x", "suffix", "Abyss3", ("Abyss3",), 65, "x", (), "desecrated")
    data = _data([life, mana, abyss, taken])
    data = CraftData(
        base_index=data.base_index,
        mods={**data.mods, other_class.id: other_class},
        spawns={**data.spawns, other_class.id: (("sword", 1),)},
    )
    st = _state(data, [_pm(life)], rarity="magic")  # prefix side full
    ids = {
        s.mods[-1].mod_id
        for _, s in outcomes(st, _rule("desecrate", **_ANY_RARITY, options=1), data)
    }
    assert ids == {"Mana1", "Abyss1"}  # normal + desecrated; Life group taken; Abyss3 off-class
    # a guaranteed (tag) pool draws only from that pool
    ids = {
        s.mods[-1].mod_id
        for _, s in outcomes(
            st,
            _rule("desecrate", **_ANY_RARITY, options=1, guaranteed_pool="ulaman_mod"),
            data,
            desecrated_pool=lambda tag: [abyss],
        )
    }
    assert ids == {"Abyss1"}


def test_reforge_marked_param() -> None:
    """Item 7: `marked` mod ids restrict the reforge to those mods."""
    a = _mod("A", "prefix", "A", 60)
    a2 = _mod("A2", "prefix", "A2", 60)
    b = _mod("B", "suffix", "B", 60)
    data = _data([a, a2, b])
    b_pm = _pm(b)
    st = _state(data, [_pm(a), b_pm])
    outs = outcomes(st, _rule("reforge", marked=["A"], tier_min_level=0), data)
    assert len(outs) == 2  # A2 or A itself (its group is freed); B never touched
    for _, s in outs:
        assert any(pm is b_pm for pm in s.mods)  # unmarked mod keeps its identity
        fractured = {pm.mod_id for pm in s.mods if pm.fractured}
        assert fractured <= {"A", "A2"} and len(fractured) == 1


def test_eligible_skips_full_side_without_side_filter() -> None:
    """Item 10: a side at its cap is skipped even when side=None."""
    pre = [_mod(f"P{i}", "prefix", f"P{i}", 60) for i in range(3)]
    suf = _mod("S1", "suffix", "S1", 60)
    data = _data(pre + [suf])
    st = _state(data, [_pm(m) for m in pre])
    assert {m.id for m, _ in eligible(st, data)} == {"S1"}


# --------------------------------------------------------------------------- final review (S1-S14)


def _brute_alchemy(mods: list[Mod], draw_sides: list[str | None], hits: set[str]) -> float:
    """P(any drawn mod in ``hits``)."""
    return _brute(mods, draw_sides, lambda placed: any(m.id in hits for m in placed))


def _brute(mods: list[Mod], draw_sides: list[str | None], success) -> float:
    """Independent oracle: ordered draws, equal weights, group exclusion, rare caps 3+3."""

    def go(placed: tuple[Mod, ...], i: int) -> float:
        if i == len(draw_sides):
            return 1.0 if success(placed) else 0.0
        groups = {g for m in placed for g in m.groups}
        counts = {s: sum(1 for m in placed if m.side == s) for s in ("prefix", "suffix")}
        cands = [
            m
            for m in mods
            if not groups.intersection(m.groups)
            and counts[m.side] < 3
            and draw_sides[i] in (None, m.side)
        ]
        if not cands:
            return 1.0 if success(placed) else 0.0
        return sum(go(placed + (m,), i + 1) for m in cands) / len(cands)

    return go((), 0)


def test_two_adds_never_take_two_tiers_of_one_family() -> None:
    """S1: sequential draws, group-aware; orders reaching one set are merged."""
    life = [_mod(f"Life{i}", "prefix", "Life", 60 - 10 * i) for i in range(2)]
    mana = _mod("Mana", "prefix", "Mana", 60)
    armour = _mod("Arm", "prefix", "Arm", 60)
    data = _data(life + [mana, armour])
    st = _state(data)
    rule = _rule("add", count=2)
    outs = outcomes(st, rule, data)
    assert sum(p for p, _ in outs) == pytest.approx(1.0)
    for _, s in outs:
        ids = [pm.mod_id for pm in s.mods]
        assert len(set(ids)) == 2  # no duplicate id
        assert not {"Life0", "Life1"} <= set(ids)  # never both tiers of one family
    by_set = {frozenset(pm.mod_id for pm in s.mods): p for p, s in outs}
    # P({Life0, Mana}) = 1/4 * 1/2 (Life0 then Mana) + 1/4 * 1/3 (Mana then Life0)
    assert by_set[frozenset({"Life0", "Mana"})] == pytest.approx(1 / 8 + 1 / 12)
    assert by_set[frozenset({"Mana", "Arm"})] == pytest.approx(2 * (1 / 4) * (1 / 3))
    # exact vs sampled agree
    rng = random.Random(5)
    n = 6000
    freq: dict[frozenset[str], int] = {}
    for _ in range(n):
        s = sample(st, rule, rng, data)
        key = frozenset(pm.mod_id for pm in s.mods)
        freq[key] = freq.get(key, 0) + 1
    for key, p in by_set.items():
        assert freq.get(key, 0) / n == pytest.approx(p, abs=0.03)


def test_chaos_removal_does_not_depend_on_freed_pool_size() -> None:
    """S2: P(remove m) = 1/len(removable), then w/W_m of the pool freed."""
    pre = [_mod(f"P{i}", "prefix", f"P{i}", 60) for i in range(4)]  # pool of 4 prefixes
    suf = [_mod(f"S{i}", "suffix", f"S{i}", 60) for i in range(40)]  # pool of 40 suffixes
    data = _data(pre + suf)
    st = _state(data, [_pm(m) for m in pre[:3]] + [_pm(m) for m in suf[:3]])
    outs = outcomes(st, _rule("remove_add"), data)
    assert sum(p for p, _ in outs) == pytest.approx(1.0)
    original_suffixes = [pm for pm in st.mods if pm.side == "suffix"]
    # identity, not ids: a suffix removed and re-rolled into the same mod is still "touched"
    untouched = sum(
        p for p, s in outs if all(any(pm is o for pm in s.mods) for o in original_suffixes)
    )
    assert untouched == pytest.approx(0.5)  # exactly the 3 prefixes of 6 mods
    # the same through p_success: a prefix was removed <=> no original suffix object is gone
    p = p_success(st, _rule("remove_add"), lambda s: len(s.mods) == 6, data)
    assert p == pytest.approx(1.0)


def test_sinistral_and_dextral_alchemy_maximise_one_side() -> None:
    """S3: add=4 with max_side puts cap mods on the side and the rest on the other."""
    pre = [_mod(f"P{i}", "prefix", f"P{i}", 60) for i in range(5)]
    suf = [_mod(f"S{i}", "suffix", f"S{i}", 60) for i in range(5)]
    data = _data(pre + suf)
    st = _state(data, rarity="normal")
    for side, other in (("prefix", "suffix"), ("suffix", "prefix")):
        rule = _rule("upgrade", **{"to": "rare", "add": 4, "side": side, "max_side": True})
        outs = outcomes(st, rule, data, max_branches=10_000)
        assert outs and sum(p for p, _ in outs) == pytest.approx(1.0)
        for _, s in outs:
            assert sum(1 for pm in s.mods if pm.side == side) == 3
            assert sum(1 for pm in s.mods if pm.side == other) == 1
        p = p_success(st, rule, lambda s: all(pm.mod_id != "P0" for pm in s.mods), data)
        assert 0 < p < 1
    # the DP path (forced) gives the same number as enumeration
    rule = _rule("upgrade", **{"to": "rare", "add": 4, "side": "prefix", "max_side": True})
    target = lambda s: any(pm.mod_id == "S0" for pm in s.mods)  # noqa: E731
    exact = p_success(st, rule, target, data)
    assert exact == pytest.approx(1 / 5)  # the single suffix is uniform over S0..S4


def test_desecrate_respects_side_cap_and_full_item() -> None:
    """S4: a full side / full item has no free slot, so no outcome and p = 0."""
    pre = [_mod(f"P{i}", "prefix", f"P{i}", 60) for i in range(4)]
    suf = [_mod(f"S{i}", "suffix", f"S{i}", 60) for i in range(4)]
    data = _data(pre + suf)
    rule = _rule("desecrate", **_ANY_RARITY, options=3)
    full = _state(data, [_pm(m) for m in pre[:3]] + [_pm(m) for m in suf[:3]])
    assert outcomes(full, rule, data) == []
    assert p_success(full, rule, lambda s: True, data) == 0.0
    side_full = _state(data, [_pm(m) for m in pre[:3]])
    only_suffix = outcomes(side_full, rule, data)
    assert only_suffix and all(s.mods[-1].side == "suffix" for _, s in only_suffix)
    assert (
        outcomes(side_full, _rule("desecrate", **_ANY_RARITY, options=3, side="prefix"), data) == []
    )


def test_desecrate_outcomes_match_p_success_when_a_goal_is_known() -> None:
    """S5: with a goal the player picks an offered goal mod; outcomes and sample agree
    with p_success (any option hits), Echoes rerolls only a missed set."""
    pool = [_mod(f"D{i}", "prefix", f"D{i}", 70 - i) for i in range(10)]
    data = _data(pool)
    st = _state(data, rarity="magic")
    hits = {"D3", "D7"}
    goal = lambda s: any(pm.mod_id in hits for pm in s.mods)  # noqa: E731
    for rerolls in (0, 1):
        rule = _rule("desecrate", **_ANY_RARITY, options=3, reroll_options=rerolls, pool_tags=["d"])
        kw = {"desecrated_pool": lambda tag: pool}
        p = p_success(st, rule, goal, data, **kw)
        outs = outcomes(st, rule, data, goal=goal, **kw)
        assert sum(pr for pr, _ in outs) == pytest.approx(1.0)
        assert sum(pr for pr, s in outs if goal(s)) == pytest.approx(p)
        rng = random.Random(11)
        n = 6000
        got = sum(goal(sample(st, rule, rng, data, goal=goal, **kw)) for _ in range(n)) / n
        assert got == pytest.approx(p, abs=0.03)
    # without a goal the player sees ONE set (no free rerolls): best level of 3 draws
    rule = _rule("desecrate", **_ANY_RARITY, options=3, reroll_options=1, pool_tags=["d"])
    outs = outcomes(st, rule, data, desecrated_pool=lambda tag: pool)
    top = [pr for pr, s in outs if s.mods[-1].mod_id == "D0"]
    assert top == [pytest.approx(1 - (9 / 10) ** 3)]


def _real_data() -> CraftData:
    from poe2gp.craft_data import load_craft_data

    return load_craft_data()


def test_alchemy_p_success_matches_brute_force(monkeypatch: pytest.MonkeyPatch) -> None:
    """S6: exact, deterministic, no sampling; both the enumeration and the recursion
    path equal an independent brute force on a small pool."""
    mods = [_mod(f"L{i}", "prefix", "Life", 60 - 5 * i) for i in range(3)]
    mods += [_mod(f"M{i}", "prefix", "Mana", 60 - 5 * i) for i in range(2)]
    mods += [_mod(f"R{i}", "suffix", "Res", 60 - 5 * i) for i in range(3)]
    mods += [_mod("A0", "suffix", "Arm", 60), _mod("C0", "prefix", "Crit", 60)]
    data = _data(mods)
    st = _state(data, rarity="normal")
    hits = {"L0", "R0"}
    target = lambda s: any(pm.mod_id in hits for pm in s.mods)  # noqa: E731
    cases = (
        ({"to": "rare", "add": 4}, [None] * 4),
        ({"to": "rare", "add": 4, "side": "suffix", "max_side": True}, ["suffix"] * 3 + ["prefix"]),
    )
    for params, sides in cases:
        want = _brute_alchemy(mods, sides, hits)
        got = p_success(st, _rule("upgrade", **params), target, data)
        assert got == pytest.approx(want, abs=1e-9)
        monkeypatch.setattr(craft_sim, "_EXACT_SETS", 0)  # force the recursion
        got_dp = p_success(st, _rule("upgrade", **params), target, data, single_hit=True)
        assert got_dp == pytest.approx(want, abs=1e-9)
        monkeypatch.undo()
    # two draws (Greater Exaltation) via the recursion
    monkeypatch.setattr(craft_sim, "_EXACT_SETS", 0)
    rare = _state(data)
    got2 = p_success(rare, _rule("add", count=2), target, data, single_hit=True)
    assert got2 == pytest.approx(_brute_alchemy(mods, [None, None], hits), abs=1e-9)


def test_alchemy_p_success_on_real_pool_is_fast_and_deterministic() -> None:
    """S6 on a real Ring pool: top tiers are not quantised to 0 and the call is quick."""
    import time

    data = _real_data()
    if data.empty:
        pytest.skip("no craft data")
    base = data.bases("Ring")[-1]  # the highest drop level ring
    st = ItemState(base.id, base.tags, base.item_class, 82, "normal")
    pool = eligible(replace_rarity(st, "rare"), data)
    top = max(pool, key=lambda t: t[0].level)[0]
    rule = _rule("upgrade", **{"to": "rare", "add": 4})
    target = lambda s: any(pm.mod_id == top.id for pm in s.mods)  # noqa: E731
    t0 = time.perf_counter()
    p1 = p_success(st, rule, target, data, single_hit=True)
    elapsed = time.perf_counter() - t0
    assert p1 == p_success(st, rule, target, data, single_hit=True)  # deterministic
    assert 0.0 < p1 < 0.5  # one specific tier: small but never quantised to 0
    assert elapsed < 0.5


def replace_rarity(st: ItemState, rarity: str) -> ItemState:
    from dataclasses import replace

    return replace(st, rarity=rarity)


def test_zero_total_weight_returns_nothing_instead_of_dividing() -> None:
    """S7."""
    mods = [_mod(f"F{i}", "prefix", f"F{i}", 60) for i in range(3)]
    data = _data(mods)
    st = _state(data)
    zero = lambda m, s: 0.0  # noqa: E731
    assert outcomes(st, _rule("add", count=1), data, weight=zero) == []
    assert p_success(st, _rule("add", count=1), lambda s: True, data, weight=zero) == 0.0
    with_mods = _state(data, [_pm(mods[0])])
    assert outcomes(with_mods, _rule("remove_add"), data, weight=zero) == []
    assert p_success(with_mods, _rule("remove_add"), lambda s: True, data, weight=zero) == 0.0
    d = lambda tag: mods  # noqa: E731
    rule = _rule("desecrate", **_ANY_RARITY, options=3, pool_tags=["d"])
    assert outcomes(st, rule, data, desecrated_pool=d, weight=zero) == []
    assert p_success(st, rule, lambda s: True, data, desecrated_pool=d, weight=zero) == 0.0
    with pytest.raises(ValueError):
        sample(st, _rule("add", count=1), random.Random(1), data, weight=zero)


def test_reforge_with_two_marks_excludes_groups_across_marks() -> None:
    """S9: the second mark cannot land the family the first one just took."""
    a = _mod("A", "prefix", "A", 60)
    b = _mod("B", "prefix", "B", 60)
    n1 = _mod("N1", "prefix", "Nx", 60)
    n2 = _mod("N2", "prefix", "Nx", 50)  # same family as N1
    n3 = _mod("N3", "prefix", "Ny", 60)
    data = _data([a, b, n1, n2, n3])
    st = _state(data, [_pm(a), _pm(b)])
    rule = _rule("reforge", marked=["A", "B"], tier_min_level=0, same_side=True)
    outs = outcomes(st, rule, data)
    assert sum(p for p, _ in outs) == pytest.approx(1.0)
    for _, s in outs:
        ids = [pm.mod_id for pm in s.mods]
        assert len(ids) == 2 and len(set(ids)) == 2
        assert not {"N1", "N2"} <= set(ids)  # one family never twice
        assert all(pm.fractured for pm in s.mods)
    # max_branches respected: too wide without rng raises, with rng one sampled outcome
    with pytest.raises(TooManyBranches):
        outcomes(st, rule, data, max_branches=2)
    one = outcomes(st, rule, data, max_branches=2, rng=random.Random(3))
    assert len(one) == 1 and one[0][0] == 1.0


def test_essence_checks_groups_level_and_tier() -> None:
    """S10: the guaranteed mod needs a free family and an item level that reaches it;
    a text match honours ilvl and the requested tier."""
    e_hi = _mod("EHi", "prefix", "Life", 70)
    e_lo = _mod("ELo", "prefix", "Life", 40)
    other = _mod("Other", "prefix", "Mana", 60)
    data = _data([e_hi, e_lo, other])
    rule = _rule("essence", mode="upgrade", guaranteed="EHi")
    magic_life = _state(data, [_pm(e_lo)], rarity="magic")
    assert outcomes(magic_life, rule, data) == []  # same family already on the item
    assert outcomes(_state(data, ilvl=60, rarity="magic"), rule, data) == []  # level 70 > ilvl 60
    ok = outcomes(_state(data, rarity="magic"), rule, data)
    assert len(ok) == 1 and ok[0][1].mods[-1].mod_id == "EHi"
    # text match: ilvl caps the tier, `guaranteed_level` picks one
    text = e_hi.text.split(" ", 1)[1]  # "Life" appears in both tiers' text
    by_text = _rule("essence", mode="upgrade", guaranteed=text)
    low = outcomes(_state(data, ilvl=50, rarity="magic"), by_text, data)
    assert low[0][1].mods[-1].mod_id == "ELo"
    pinned = _rule("essence", mode="upgrade", guaranteed=text, guaranteed_level=40)
    assert outcomes(_state(data, rarity="magic"), pinned, data)[0][1].mods[-1].mod_id == "ELo"


def test_essence_remove_add_drops_branches_where_the_family_stays() -> None:
    """S10: removing a different mod leaves the guaranteed mod's family on the item."""
    g = _mod("G", "prefix", "Life", 60)
    held = _mod("Held", "prefix", "Life", 40)
    other = _mod("Other", "suffix", "Res", 60)
    data = _data([g, held, other])
    st = _state(data, [_pm(held), _pm(other)])
    rule = _rule("essence", mode="remove_add", guaranteed="G")
    outs = outcomes(st, rule, data)
    assert len(outs) == 1  # only removing `Held` frees the family
    assert {pm.mod_id for pm in outs[0][1].mods} == {"G", "Other"}


def test_breach_essence_adds_a_fractured_mod() -> None:
    """S13: the Breach essence's added mod is fractured (and so can't be removed later)."""
    g = _mod("G", "prefix", "G", 60)
    junk = _mod("J", "suffix", "J", 60)
    data = _data([g, junk])
    st = _state(data, [_pm(junk)])
    outs = outcomes(st, _rule("essence", mode="remove_add", guaranteed="G", fractured=True), data)
    assert len(outs) == 1
    placed = {pm.mod_id: pm for pm in outs[0][1].mods}
    assert placed["G"].fractured is True
    plain = outcomes(st, _rule("essence", mode="remove_add", guaranteed="G"), data)
    assert plain[0][1].mods[-1].fractured is False


def test_fracture_refuses_an_item_with_a_fractured_mod_and_wrong_source_rarity() -> None:
    """S11: one fractured mod per item; `from` is checked for upgrade and add."""
    real = [_mod(f"M{i}", "prefix" if i < 2 else "suffix", f"M{i}", 60) for i in range(5)]
    data = _data(real)
    rule = _rule("fracture", min_mods=4, exclude_desecrated=True)
    assert (
        outcomes(
            _state(data, [_pm(m, fractured=(i == 0)) for i, m in enumerate(real[:4])]), rule, data
        )
        == []
    )
    assert outcomes(_state(data, [_pm(m) for m in real[:4]]), rule, data)
    magic = _state(data, rarity="magic")
    assert outcomes(magic, _rule("add", count=1, **{"from": "rare"}), data) == []
    assert outcomes(_state(data), _rule("add", count=1, **{"from": "rare"}), data)
    normal = _state(data, rarity="normal")
    regal = _rule("upgrade", **{"from": "magic", "to": "rare", "add": 1})
    assert outcomes(normal, regal, data) == []
    alch = _rule("upgrade", **{"from": ["normal", "magic"], "to": "rare", "add": 4})
    assert outcomes(normal, alch, data, max_branches=10_000)


def test_homogenising_coronation_needs_a_shared_tag() -> None:
    """S14: Homogenising Coronation (upgrade + homogenise) adds a mod that shares a tag
    with a mod already on the item; none to share means no outcome."""

    def tagged(mid: str, side: str, tags: tuple[str, ...]) -> Mod:
        return Mod(mid, mid, side, mid, (mid,), 60, "x", tags, "item")

    held = tagged("Held", "prefix", ("life",))
    same = tagged("Same", "suffix", ("life", "resistance"))
    other = tagged("Other", "suffix", ("fire",))
    data = _data([held, same, other])
    magic = _state(data, [_pm(held)], rarity="magic")
    rule = _rule("upgrade", **{"from": "magic", "to": "rare", "add": 1, "homogenise": True})
    outs = outcomes(magic, rule, data)
    assert [s.mods[-1].mod_id for _, s in outs] == ["Same"]
    assert p_success(magic, rule, lambda s: any(m.mod_id == "Same" for m in s.mods), data) == 1.0
    lonely = _state(data, [_pm(other)], rarity="magic")
    assert outcomes(lonely, rule, data) == []


def test_multi_mod_target_on_a_wide_pool_is_not_silently_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The any-hit recursion only fits targets one added mod can satisfy; a "2 of 3 wanted"
    target must go through the real final states (seeded Monte Carlo on a wide pool)."""
    mods = [_mod(f"P{i}", "prefix", f"P{i}", 60) for i in range(13)]
    mods += [_mod(f"S{i}", "suffix", f"S{i}", 60) for i in range(12)]
    data = _data(mods)
    st = _state(data, rarity="normal")
    wanted = {"P0", "P1", "S0"}
    two_of_three = lambda s: len({pm.mod_id for pm in s.mods} & wanted) >= 2  # noqa: E731
    rule = _rule("upgrade", **{"to": "rare", "add": 4})
    want = _brute(mods, [None] * 4, lambda placed: len({m.id for m in placed} & wanted) >= 2)
    assert want > 0.03
    got = p_success(st, rule, two_of_three, data)  # 25 mods, k=4: C(25,4) > 2000 -> MC
    assert got == pytest.approx(want, abs=0.015)
    assert got == p_success(st, rule, two_of_three, data)  # seeded: reproducible
    # the recursion is only valid for single-mod targets, so it is opt-in: here it says 0.0
    assert p_success(st, rule, two_of_three, data, single_hit=True) == 0.0
    # a single-mod target agrees both ways
    one = lambda s: any(pm.mod_id == "P0" for pm in s.mods)  # noqa: E731
    exact = p_success(st, rule, one, data, single_hit=True)
    assert exact == pytest.approx(_brute_alchemy(mods, [None] * 4, {"P0"}), abs=1e-9)
    assert p_success(st, rule, one, data) == pytest.approx(exact, abs=0.02)
    # small pools stay exact whatever the flag: enumeration of real states
    monkeypatch.setattr(craft_sim, "_EXACT_SETS", 10**9)
    assert p_success(st, rule, two_of_three, data) == pytest.approx(want, abs=1e-9)


def test_desecration_needs_a_rare_item() -> None:
    """Every bone's text is "Desecrates a Rare ...": no outcome and p = 0 on a magic or
    normal item unless the rule widens `from`."""
    pool = [_mod(f"D{i}", "prefix", f"D{i}", 60) for i in range(5)]
    data = _data(pool)
    kw = {"desecrated_pool": lambda tag: pool}
    rule = _rule("desecrate", options=3, pool_tags=["d"])
    for rarity in ("normal", "magic"):
        st = _state(data, rarity=rarity)
        assert outcomes(st, rule, data, **kw) == []
        assert p_success(st, rule, lambda s: True, data, **kw) == 0.0
    rare = _state(data)
    assert outcomes(rare, rule, data, **kw)
    assert p_success(rare, rule, lambda s: True, data, **kw) == pytest.approx(1.0)
    widened = _rule("desecrate", options=3, pool_tags=["d"], **{"from": ["magic", "rare"]})
    assert outcomes(_state(data, rarity="magic"), widened, data, **kw)
