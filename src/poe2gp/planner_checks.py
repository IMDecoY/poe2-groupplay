"""Pure check functions over PoB results (no DB, no engine).

Every function takes plain data -- an ``EvalResult`` or an EvalResult-like dict with
``stats`` / ``sources`` / ``slots`` / ``sockets`` keys -- and returns a list of
JSON-serialisable check dicts::

    {"kind": str, "stat": str | None, "status": "ok"|"warn"|"missing"|"info",
     "message": str, "value": float | None, ...extra keys}

Messages are short English sentences a player understands.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

Check = dict[str, Any]
Stats = Mapping[str, float | None]
Sources = Mapping[str, Sequence[tuple[str, float]]]
# A target as a dict {"stat": str, "op": ">="|"<=", "value": float, "label": str}
# or as a ``planner.Target`` dataclass; both are accepted.
Target = Any

# Stats the goal-gap and delta tables cover (spec 4.1 whitelist, planner subset).
WHITELIST: tuple[str, ...] = (
    "TotalEHP",
    "Life",
    "EnergyShield",
    "Mana",
    "Ward",
    "Armour",
    "Evasion",
    "PhysicalDamageReduction",
    "EffectiveBlockChance",
    "FireResist",
    "ColdResist",
    "LightningResist",
    "ChaosResist",
    "Str",
    "Dex",
    "Int",
    "Spirit",
    "MovementSpeedMod",
)

_RES_KEYS: tuple[tuple[str, str], ...] = (
    ("FireResist", "Fire"),
    ("ColdResist", "Cold"),
    ("LightningResist", "Lightning"),
    ("ChaosResist", "Chaos"),
)

_ATTRIBUTES: tuple[tuple[str, str, str], ...] = (
    ("ReqStr", "Str", "Strength"),
    ("ReqDex", "Dex", "Dexterity"),
    ("ReqInt", "Int", "Intelligence"),
)

_MAX_RES_KEYS: dict[str, str] = {
    "FireResist": "MissingFireResist",
    "ColdResist": "MissingColdResist",
    "LightningResist": "MissingLightningResist",
    "ChaosResist": "MissingChaosResist",
}


# Player-facing names for stat keys (messages, and exported for the web/CLI).
STAT_NAMES: dict[str, str] = {
    "TotalEHP": "Effective HP",
    "PhysicalMaximumHitTaken": "Biggest physical hit",
    "FireMaximumHitTaken": "Biggest fire hit",
    "ColdMaximumHitTaken": "Biggest cold hit",
    "LightningMaximumHitTaken": "Biggest lightning hit",
    "ChaosMaximumHitTaken": "Biggest chaos hit",
    "Life": "Life",
    "EnergyShield": "Energy shield",
    "Mana": "Mana",
    "Ward": "Ward",
    "Armour": "Armour",
    "Evasion": "Evasion",
    "PhysicalDamageReduction": "Physical damage reduction",
    "EffectiveBlockChance": "Block chance",
    "EffectiveSpellBlockChance": "Spell block chance",
    "FireResist": "Fire resistance",
    "ColdResist": "Cold resistance",
    "LightningResist": "Lightning resistance",
    "ChaosResist": "Chaos resistance",
    "FireResistMax": "Max fire resistance",
    "ColdResistMax": "Max cold resistance",
    "LightningResistMax": "Max lightning resistance",
    "ChaosResistMax": "Max chaos resistance",
    "FireResistOverCap": "Fire resistance over cap",
    "ColdResistOverCap": "Cold resistance over cap",
    "LightningResistOverCap": "Lightning resistance over cap",
    "ChaosResistOverCap": "Chaos resistance over cap",
    "Str": "Strength",
    "Dex": "Dexterity",
    "Int": "Intelligence",
    "ReqStr": "Required Strength",
    "ReqDex": "Required Dexterity",
    "ReqInt": "Required Intelligence",
    "Spirit": "Spirit",
    "SpiritReserved": "Spirit reserved",
    "SpiritUnreserved": "Spirit available",
    "MovementSpeedMod": "Movement speed",
}


def stat_name(stat: str) -> str:
    """Player name of a stat key (the key itself when unknown)."""
    return STAT_NAMES.get(stat, stat)


def _fmt(x: float | None) -> str:
    """Number for messages: thousands separators from 1,000, no scientific notation."""
    if x is None:
        return "infinite"
    if x != x:
        return "unknown"
    if x in (float("inf"), float("-inf")):
        return "infinite" if x > 0 else "\u2212infinite"
    if abs(x) >= 1000:
        text = f"{x:,.0f}"
    elif abs(x - round(x)) < 0.005:
        text = f"{round(x):d}"
    else:
        text = f"{x:.2f}".rstrip("0").rstrip(".")
    return text.replace("-", "\u2212")


def _fmt_signed(x: float) -> str:
    return ("+" if x > 0 else "") + _fmt(x)


def _field(obj: Any, name: str) -> Any:
    """Attribute of an EvalResult or key of a plain dict."""
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _is_ci(stats: Stats) -> bool:
    """Chaos Inoculation: Life == 1 and infinite (None) chaos max hit."""
    life = stats.get("Life")
    chaos = stats.get("ChaosMaximumHitTaken", 0.0)
    return life == 1 and "ChaosMaximumHitTaken" in stats and chaos is None


def _max_res(stats: Stats, res_key: str) -> float | None:
    """The resistance cap.

    The real engine emits ``<X>ResistMax`` directly (pob_engine/_lua.py); older
    data only has ``<X>Resist`` + ``Missing<X>Resist`` (spec 4.1: 54 + 21 = 75),
    which is the fallback. ``None``: the cap is unknown.
    """
    direct = stats.get(res_key + "Max")
    if direct is not None:
        return float(direct)
    val = stats.get(res_key)
    missing = stats.get(_MAX_RES_KEYS[res_key])
    if val is None or missing is None:
        return None
    return val + missing


def max_res(stats: Stats, res_key: str) -> float | None:
    """Public name of the resistance cap lookup (see ``_max_res``)."""
    return _max_res(stats, res_key)


def _tget(t: Target, key: str, default: Any = None) -> Any:
    """Target as dict or dataclass with .stat/.op/.value/.label."""
    if isinstance(t, Mapping):
        return t.get(key, default)
    return getattr(t, key, default)


def _norm_targets(targets: Sequence[Target] | None) -> list[dict[str, Any]]:
    """Targets as validated dicts; ``ValueError`` for an unknown op or a missing value."""
    out: list[dict[str, Any]] = []
    for t in targets or ():
        op = _tget(t, "op")
        if op not in ("<=", ">="):
            raise ValueError(f"target op must be '<=' or '>=', got {op!r}")
        value = _tget(t, "value")
        if value is None or isinstance(value, bool):
            raise ValueError("target value must be a number")
        try:
            want = float(value)
        except (TypeError, ValueError):
            raise ValueError("target value must be a number") from None
        stat = str(_tget(t, "stat", ""))
        out.append(
            {"stat": stat, "op": op, "value": want, "label": str(_tget(t, "label", "") or "")}
        )
    return out


def _target_for(targets: Sequence[Target] | None, stat: str) -> Target | None:
    for t in targets or ():
        if _tget(t, "stat") == stat:
            return t
    return None


def _check(
    kind: str,
    status: str,
    message: str,
    *,
    stat: str | None = None,
    value: Any = None,
    **extra: Any,
) -> Check:
    out: Check = {"kind": kind, "stat": stat, "status": status, "message": message, "value": value}
    out.update(extra)
    return out


def res_checks(
    stats: Stats, targets: Sequence[Target] | None = None, overcap_warn: int = 10
) -> list[Check]:
    """Cap/overcap/missing per element resistance.

    - A target on the res (e.g. ``LightningResist <= -200``) replaces the cap rule.
    - Chaos is informational; hidden entirely on a Chaos Inoculation build.
    - Overcap above ``overcap_warn`` is a ``warn``; under the cap is ``missing``
      (like attributes and spirit); no cap data at all is ``info`` ("cap unknown").
    - A key that is absent is skipped; a key that is present but ``None`` is infinite
      (immune).
    """
    targets = _norm_targets(targets)
    checks: list[Check] = []
    ci = _is_ci(stats)
    for key, name in _RES_KEYS:
        if _target_for(targets, key) is not None:
            continue  # target_checks judges it (spec 4.2: target replaces the cap rule)
        if key not in stats:
            continue
        val = stats[key]
        label = stat_name(key)
        if key == "ChaosResist":
            if ci:
                continue  # CI build: chaos res is hidden
            if val is None:
                checks.append(
                    _check("res", "info", f"{label} is infinite (immune).", stat=key, value=None)
                )
            elif val < 0:
                checks.append(
                    _check(
                        "res",
                        "info",
                        f"{label} {_fmt(val)}% — fine on most builds.",
                        stat=key,
                        value=val,
                    )
                )
            else:
                checks.append(_check("res", "ok", f"{label} {_fmt(val)}%.", stat=key, value=val))
            continue
        if val is None:
            checks.append(
                _check("res", "info", f"{label} is infinite (immune).", stat=key, value=None)
            )
            continue
        maxed = _max_res(stats, key)
        overcap = stats.get(key + "OverCap")
        if overcap is not None and overcap > overcap_warn:
            checks.append(
                _check(
                    "res",
                    "warn",
                    f"{name} resistance {_fmt(overcap)}% over cap — a res affix or node could go.",
                    stat=key,
                    value=val,
                    overcap=overcap,
                )
            )
        elif maxed is None:
            checks.append(
                _check(
                    "res",
                    "info",
                    f"{label} {_fmt(val)}% (cap unknown).",
                    stat=key,
                    value=val,
                )
            )
        elif val < maxed - 1e-9:
            deficit = maxed - val
            checks.append(
                _check(
                    "res",
                    "missing",
                    f"Missing {_fmt(deficit)}% {name} resistance.",
                    stat=key,
                    value=val,
                    deficit=deficit,
                )
            )
        else:
            checks.append(
                _check("res", "ok", f"{label} at cap ({_fmt(val)}%).", stat=key, value=val)
            )
    return checks


def attribute_checks(stats: Stats) -> list[Check]:
    """Required attribute above have -> 'Missing N Strength.'"""
    checks: list[Check] = []
    for req_key, have_key, name in _ATTRIBUTES:
        req = stats.get(req_key)
        have = stats.get(have_key)
        if req is None or have is None:
            continue
        if req > have + 1e-9:
            deficit = req - have
            checks.append(
                _check(
                    "attribute",
                    "missing",
                    f"Missing {_fmt(deficit)} {name}.",
                    stat=have_key,
                    value=have,
                    required=req,
                    deficit=deficit,
                )
            )
        else:
            checks.append(
                _check(
                    "attribute",
                    "ok",
                    f"{name} requirement met ({_fmt(have)}/{_fmt(req)}).",
                    stat=have_key,
                    value=have,
                )
            )
    return checks


def spirit_needed(stats: Stats) -> float | None:
    """Spirit all active skills want. PoB caps ``SpiritReserved`` at the total, so an overspent
    build only shows as a negative ``SpiritUnreserved``."""
    spirit, reserved = stats.get("Spirit"), stats.get("SpiritReserved")
    free = stats.get("SpiritUnreserved")
    if spirit is not None and free is not None and free < 0:
        return spirit - free
    return reserved


def spirit_check(stats: Stats) -> list[Check]:
    """Reserved > available -> missing spirit."""
    spirit = stats.get("Spirit")
    reserved = spirit_needed(stats)
    if spirit is None or reserved is None:
        return []
    if reserved > spirit + 1e-9:
        deficit = reserved - spirit
        return [
            _check(
                "spirit",
                "missing",
                f"Missing {_fmt(deficit)} Spirit.",
                stat="Spirit",
                value=spirit,
                reserved=reserved,
                deficit=deficit,
            )
        ]
    return [
        _check(
            "spirit",
            "ok",
            f"Spirit {_fmt(spirit)} covers {_fmt(reserved)} reserved.",
            stat="Spirit",
            value=spirit,
        )
    ]


def target_checks(stats: Stats, targets: Sequence[Target] | None = None) -> list[Check]:
    """Each target met / unmet, with the distance, in player wording.

    ``<=``: "Lightning resistance 50 too high (have −150, want ≤ −200)."
    ``>=``: "Effective HP 5,000 short (have 85,000, want ≥ 90,000)."
    A key missing from ``stats`` is "not available"; a key that is ``None`` is
    infinite: a ``>=`` target is met, a ``<=`` target is missed.
    """
    checks: list[Check] = []
    for t in _norm_targets(targets):
        stat, op, want = t["stat"], t["op"], t["value"]
        name = stat_name(stat)
        goal = f"want {'≤' if op == '<=' else '≥'} {_fmt(want)}"
        base = {"stat": stat, "op": op, "target": want, "label": t["label"]}
        if stat not in stats:
            checks.append(
                _check(
                    "target",
                    "info",
                    f"{name}: not available from PoB ({goal}).",
                    value=None,
                    **base,
                )
            )
            continue
        have = stats[stat]
        if have is None:  # infinite
            met = op == ">="
            if met:
                msg = f"{name} target met (infinite, {goal})."
            else:
                msg = f"{name} is infinite, above the target ({goal})."
            checks.append(
                _check(
                    "target",
                    "ok" if met else "missing",
                    msg,
                    value=None,
                    distance=None,  # infinite is null everywhere (never Infinity in JSON)
                    **base,
                )
            )
            continue
        met = have >= want - 1e-9 if op == ">=" else have <= want + 1e-9
        distance = have - want
        if met:
            msg = f"{name} target met (have {_fmt(have)}, {goal})."
            status = "ok"
        else:
            need = _fmt(abs(distance))
            how = "short" if op == ">=" else "too high"
            msg = f"{name} {need} {how} (have {_fmt(have)}, {goal})."
            status = "missing"
        checks.append(_check("target", status, msg, value=have, distance=distance, **base))
    return checks


def goal_gap(current: Any, goal: Any) -> list[Check]:
    """Per whitelisted stat: goal − current, with direction (positive = goal is higher)."""
    cs = _field(current, "stats") or {}
    gs = _field(goal, "stats") or {}
    checks: list[Check] = []
    for stat in WHITELIST:
        if stat not in cs or stat not in gs:
            continue
        c, g = cs.get(stat), gs.get(stat)
        if c is None or g is None:
            continue  # infinite/immune somewhere: no meaningful gap
        diff = g - c
        direction = "higher" if diff > 0 else ("lower" if diff < 0 else "same")
        checks.append(
            _check(
                "gap",
                "info",
                f"{stat_name(stat)}: goal {_fmt(g)}, current {_fmt(c)} "
                f"({_fmt_signed(diff)}, goal wants {direction}).",
                stat=stat,
                value=diff,
                current=c,
                goal=g,
            )
        )
    return checks


def slot_diff(current: Any, goal: Any) -> list[Check]:
    """Per-slot item name diff between current and goal snapshots."""
    cs = _field(current, "slots") or {}
    gs = _field(goal, "slots") or {}
    checks: list[Check] = []
    for slot in sorted(set(cs) | set(gs)):
        a, b = cs.get(slot), gs.get(slot)
        if a == b:
            continue
        checks.append(
            _check(
                "slot",
                "info",
                f"{slot}: {a or 'nothing'} -> goal {b or 'nothing'}.",
                stat=slot,
                value=None,
                current=a,
                goal=b,
            )
        )
    return checks


# Only these source labels name something a player can change. "Skill: …", "Base" and
# "Config/Custom" rows never produce a hint.
_HINT_PREFIXES = ("Tree:", "Item:", "Jewel:")


# The engine tags "+X% to all Elemental Resistances" rows merged into an element's
# sources with this suffix (pob_engine/_lua.py ELEMENTAL_SUFFIX; a test keeps them equal).
_ALL_ELEMENTAL = " (all elemental)"
_ELEMENTS = ("FireResist", "ColdResist", "LightningResist")


def _hintable(label: str) -> bool:
    return label.startswith(_HINT_PREFIXES)


def _flexible(label: str) -> bool:
    """Jewel/tree contributions are the flexible ones (respec-able)."""
    return _hintable(label) and not label.startswith("Item:")


def _hint_action(label: str) -> str:
    """Wording of what could change, by source kind (tree / item / jewel)."""
    if label.startswith("Item:"):
        return "an affix could be swapped or rerolled."
    if label.startswith("Jewel:"):
        return "the jewel could be swapped."
    return "could respec it."


def tweak_hints(
    stats: Stats,
    sources: Sources,
    targets: Sequence[Target] | None = None,
    overcap_warn: int = 10,
    goal_sources: Sources | None = None,
) -> list[Check]:
    """Rule-based wording hints from ``sources`` — never auto-applied.

    - Overcap: list tree/item/jewel contributors that alone are <= the overcap; the
      wording depends on the source (tree: "could respec it", item: "an affix could be
      swapped or rerolled", jewel: "the jewel could be swapped").
    - Undercap: the deficit plus the biggest flexible (jewel/tree) contributors the
      goal build has and the current build does not; no contributors, no hint.
    """
    targets = _norm_targets(targets)
    checks: list[Check] = []
    for key, name in _RES_KEYS:
        if key == "ChaosResist" or _target_for(targets, key) is not None:
            continue
        overcap = stats.get(key + "OverCap")
        if overcap is not None and overcap > overcap_warn:
            for label, value in sources.get(key, ()):
                if label.endswith(_ALL_ELEMENTAL):
                    continue  # one all-elemental row serves three elements: handled below
                if _hintable(label) and 0 < value <= overcap:
                    checks.append(
                        _check(
                            "hint",
                            "info",
                            f"{label} +{_fmt(value)}% {name} res, the overcap is "
                            f"{_fmt(overcap)}% — {_hint_action(label)}",
                            stat=key,
                            value=value,
                            source=label,
                            overcap=overcap,
                        )
                    )
            continue
        val = stats.get(key)
        maxed = _max_res(stats, key)
        if val is None or maxed is None or not goal_sources:
            continue
        missing = maxed - val
        if missing <= 0:
            continue
        have = {lab for lab, _v in sources.get(key, ())}
        flex = [
            (lab, v)
            for lab, v in goal_sources.get(key, ())
            if _flexible(lab) and v > 0 and lab not in have
        ]
        if not flex:
            continue
        flex.sort(key=lambda row: row[1], reverse=True)
        top = "; ".join(f"{lab} +{_fmt(v)}%" for lab, v in flex[:3])
        checks.append(
            _check(
                "hint",
                "info",
                f"Missing {_fmt(missing)}% {name} resistance — "
                f"the goal build gets this res from {top}.",
                stat=key,
                value=missing,
                deficit=missing,
            )
        )
    checks.extend(_all_elemental_hints(stats, sources, targets, overcap_warn))
    return checks


def _all_elemental_hints(
    stats: Stats, sources: Sources, targets: Sequence[Target], overcap_warn: int
) -> list[Check]:
    """One hint per "+X% to all Elemental Resistances" row, only when dropping it is safe.

    It counts towards fire, cold and lightning alike, so it may be hinted only if its value
    fits into the smallest overcap of the three (an element without overcap: no hint).
    """
    if any(_target_for(targets, key) is not None for key in _ELEMENTS):
        return []
    overcaps = [stats.get(key + "OverCap") for key in _ELEMENTS]
    if any(o is None for o in overcaps):
        return []
    values = [float(o) for o in overcaps if o is not None]
    # trigger like the per-element warning (some element is over the warn level);
    # safety comes from `value <= lowest` below: no hint can ever uncap an element
    if not any(v > overcap_warn for v in values):
        return []
    lowest = min(values)
    seen: set[tuple[str, float]] = set()
    checks: list[Check] = []
    for key in _ELEMENTS:
        for label, value in sources.get(key, ()):
            if not label.endswith(_ALL_ELEMENTAL) or (label, value) in seen:
                continue
            base = label[: -len(_ALL_ELEMENTAL)]
            if _hintable(base) and 0 < value <= lowest:
                seen.add((label, value))
                checks.append(
                    _check(
                        "hint",
                        "info",
                        f"{base} +{_fmt(value)}% all elemental res, the lowest overcap is "
                        f"{_fmt(lowest)}% \u2014 {_hint_action(base)}",
                        stat="ElementalResist",
                        value=value,
                        source=label,
                        overcap=lowest,
                    )
                )
    return checks


def empty_socket_warnings(before: Any, after: Any, slot: str) -> list[Check]:
    """Warn when the swapped-in item has empty sockets the replaced item had runes for."""
    b = (_field(before, "sockets") or {}).get(slot) or {}
    a = (_field(after, "sockets") or {}).get(slot) or {}
    old_runes = [str(r) for r in b.get("runes", ())]
    new_count = int(a.get("count", 0))
    new_runes = [str(r) for r in a.get("runes", ())]
    empty = new_count - len(new_runes)
    if empty > 0 and old_runes:
        listing = ", ".join(old_runes)
        return [
            _check(
                "socket",
                "warn",
                f"{empty} empty socket(s) on {slot}; the replaced item had: {listing}.",
                stat=slot,
                value=empty,
                empty=empty,
                old_runes=old_runes,
            )
        ]
    return []


def _lower_is_better(stat: str) -> bool:
    """Stats where a smaller number is the improvement (requirements, reserved, overcap)."""
    return stat.startswith("Req") or stat == "SpiritReserved" or stat.endswith("OverCap")


def delta(before: Any, after: Any, targets: Sequence[Target] | None = None) -> list[Check]:
    """Per-stat before/after with direction; ``None`` (infinite) values never crash.

    Higher is better, except ``<=`` targets, requirements (``Req*``), ``SpiritReserved``
    and ``*OverCap``.
    """
    bs = _field(before, "stats") or {}
    as_ = _field(after, "stats") or {}
    checks: list[Check] = []
    lower_is_better = {t["stat"] for t in _norm_targets(targets) if t["op"] == "<="}
    stats = sorted(set(bs) | set(as_))
    for stat in stats:
        b, a = bs.get(stat), as_.get(stat)
        name = stat_name(stat)
        if b is None and a is None:
            continue
        if b is None or a is None:
            val = a if b is None else b
            text_b = "immune" if b is None else _fmt(b)
            text_a = "immune" if a is None else _fmt(a)
            checks.append(
                _check("delta", "info", f"{name}: {text_b} -> {text_a}.", stat=stat, value=val)
            )
            continue
        diff = a - b
        if abs(diff) < 1e-9:
            continue
        low = stat in lower_is_better or _lower_is_better(stat)
        better = (diff < 0) if low else (diff > 0)
        status = "ok" if better else "warn"
        checks.append(
            _check(
                "delta",
                status,
                f"{name}: {_fmt(b)} -> {_fmt(a)} ({_fmt_signed(diff)}).",
                stat=stat,
                value=diff,
                before=b,
                after=a,
            )
        )
    return checks


def all_checks(
    current: Any,
    goal: Any | None = None,
    targets: Sequence[Target] | None = None,
    overcap_warn: int = 10,
    before: Any | None = None,
    after: Any | None = None,
    slot: str | None = None,
) -> list[Check]:
    """Bundle the checks into one JSON-serialisable list (order is stable)."""
    stats = _field(current, "stats") or {}
    sources = _field(current, "sources") or {}
    goal_sources = (_field(goal, "sources") or None) if goal is not None else None
    targets = _norm_targets(targets)
    checks: list[Check] = []
    checks.extend(res_checks(stats, targets, overcap_warn))
    checks.extend(attribute_checks(stats))
    checks.extend(spirit_check(stats))
    checks.extend(target_checks(stats, targets))
    if goal is not None:
        checks.extend(goal_gap(current, goal))
        checks.extend(slot_diff(current, goal))
    checks.extend(tweak_hints(stats, sources, targets, overcap_warn, goal_sources))
    if before is not None and after is not None and slot is not None:
        checks.extend(empty_socket_warnings(before, after, slot))
        checks.extend(delta(before, after, targets))
    return checks
