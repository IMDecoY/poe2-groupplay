"""Crafting rules registry: every crafting action as a :class:`Rule`.

WHY: the planner (K-B3) and the simulator (K-B2) must apply one table of rules —
effect kind + params + confidence label + the verbatim game text each was written
from — instead of hard-coded omen tables. When the game text in the data drifts
from ``game_text``, :func:`check_rules` marks the rule "game text changed" rather
than letting it apply silently; data items no rule covers are reported as
"not modelled".

Pure module: no I/O except :func:`check_rules` reading the
:class:`~poe2gp.craft_data.CraftData` passed in. Effect kinds and params follow
spec §4.1 (the shared contract with the simulator): upgrade, add, remove,
remove_add, essence, desecrate, fracture, reforge, upgrade_tier, reroll_values,
not_modelled.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType

from poe2gp.craft_data import (
    BONE_SUFFIXES,
    FORGEMARK_MATERIALS,
    FORGEMARK_PREFIXES,
    ORB_NAMES,
    OTHER_CRAFT_SUFFIXES,
    CraftData,
    strip_markup,
)

GAME = "GAME"
CONFIRMED = "CONFIRMED"
LIKELY = "LIKELY"
UNVERIFIED = "UNVERIFIED"
CONFLICT = "CONFLICT"
_LABEL_RANK = {GAME: 0, CONFIRMED: 1, LIKELY: 2, UNVERIFIED: 3, CONFLICT: 4}

# Status strings of :class:`RuleStatus` produced by check_rules.
OK = "ok"
CHANGED = "game text changed"
MISSING = "missing from data"
NOT_MODELLED = "not modelled"


@dataclass(frozen=True)
class Rule:
    """One crafting action: ``kind`` + ``params`` per spec §4.1, the confidence
    ``label``, and the verbatim game description (``game_text``) it was derived
    from. Omens carry ``modifies``: the currency rule names they change.
    ``data_pattern`` matches the data keys of a family that shares one rule and
    one description (essences); ``None`` means ``name`` is the data key.
    ``variants`` (omens) are the ``modifies`` entries the omen's text does not name -
    the Greater/Perfect orbs of "your next Chaos Orb": assumed, so combining with one
    caps the label at LIKELY."""

    name: str
    kind: str
    params: Mapping[str, object] = field(default_factory=dict)
    label: str = UNVERIFIED
    source: str = ""
    game_text: str = ""
    applies_to: tuple[str, ...] = ()
    modifies: tuple[str, ...] = ()
    data_pattern: str | None = None
    variants: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuleStatus:
    """check_rules verdict for one rule, or for a data item no rule models."""

    name: str
    status: str
    detail: str = ""


def normalize_text(text: str) -> str:
    """Markup reduced to its visible text, whitespace collapsed: the comparison
    form of a description, so a re-tagged link or a line break cannot flip a rule."""
    return " ".join(strip_markup(text).split())


def combine(currency_rule: Rule, *omen_rules: Rule) -> Rule:
    """The effective rule: the currency rule with every omen's params merged in.
    The label degrades to the least confident constituent so the methods table
    (K-4) can badge the result. Raises ``ValueError`` (never a silent no-op) when an omen

    - is ``not_modelled`` (its effect is unknown, e.g. Putrefaction, Sanctification);
    - does not modify this currency (``modifies``; with an empty ``modifies`` the omen's
      ``kind`` must equal the currency's and its ``applies_to`` must overlap);
    - has another ``kind`` than the currency rule;
    - sets a param another omen in the same use sets to a different value
      (Sinistral + Dextral)."""
    params: dict[str, object] = dict(currency_rule.params)
    omen_params: dict[str, tuple[str, object]] = {}
    labels = [currency_rule.label]
    source = currency_rule.source
    for omen in omen_rules:
        if omen.kind == "not_modelled":
            raise ValueError(f"{omen.name} is not modelled: its effect is unknown")
        if omen.modifies:
            if currency_rule.name not in omen.modifies:
                raise ValueError(f"{omen.name} modifies {omen.modifies}, not {currency_rule.name}")
        elif omen.applies_to and not set(omen.applies_to) & set(currency_rule.applies_to):
            raise ValueError(f"{omen.name} applies to {omen.applies_to}, not {currency_rule.name}")
        if omen.kind != currency_rule.kind:
            raise ValueError(
                f"{omen.name} is a {omen.kind} omen, {currency_rule.name} is {currency_rule.kind}"
            )
        for key, value in omen.params.items():
            seen = omen_params.get(key)
            if seen is not None and seen[1] != value:
                raise ValueError(
                    f"{omen.name} sets {key}={value!r} but {seen[0]} sets {key}={seen[1]!r}"
                )
            omen_params[key] = (omen.name, value)
        params.update(omen.params)
        labels.append(omen.label)
        source = f"{source}; {omen.name}: {omen.source}" if source else omen.source
        if currency_rule.name in omen.variants:
            labels.append(LIKELY)  # the omen text names the base orb, not this tier
            source += f"; {omen.name} on {currency_rule.name}: assumed to work like on the base orb"
    worst = max(labels, key=lambda label: _LABEL_RANK[label])
    return replace(
        currency_rule,
        name="+".join((currency_rule.name, *(omen.name for omen in omen_rules))),
        params=MappingProxyType(params),
        label=worst,
        source=source,
    )


# Omens that touch nothing a rare item's modifiers care about (waystones,
# gambling, map/hand effects): excluded from the "not modelled" listing.
NOT_CRAFTING = frozenset(
    {
        "Omen of Amelioration",
        "Omen of Answered Prayers",
        "Omen of Bartering",
        "Omen of Chance",
        "Omen of Chaotic Effectiveness",
        "Omen of Chaotic Monsters",
        "Omen of Chaotic Quantity",
        "Omen of Chaotic Rarity",
        "Omen of Corruption",
        "Omen of Gambling",
        "Omen of Refreshment",
        "Omen of Reinforcements",
        "Omen of Resurgence",
        "Omen of Secret Compartments",
        "Omen of the Ancients",
        "Omen of the Hunt",
    }
)

# "Bloodbound Essence" is an essence by name only (no "Essence of " prefix, no tier).
_CRAFTING_RE = re.compile(
    r"^(?:(?:Lesser|Greater|Perfect) )?Essence of |^Bloodbound Essence$| Alloy$"
)


def _is_crafting(name: str) -> bool:
    """True for the currencies/omens the planner models or must report on."""
    if name in NOT_CRAFTING:
        return False
    if name.startswith("Omen of"):
        return True
    return (
        bool(_CRAFTING_RE.match(name))
        or name in ORB_NAMES
        or (
            name.endswith(BONE_SUFFIXES)
            or name in FORGEMARK_MATERIALS
            or name.startswith(FORGEMARK_PREFIXES)
            or name.endswith(OTHER_CRAFT_SUFFIXES)
        )
    )


# --------------------------------------------------------------------------- rules table
# game_text strings are the base_items descriptions verbatim (markup kept), copied
# from the bundled seed after the 1.0.1.1.2 refresh.

_T_EXALT = "Augments a [ItemRarity|Rare] item with a new random modifier"
_T_CHAOS = (
    "Removes a random modifier and augments a [ItemRarity|Rare] item with a new random modifier"
)
_T_ESSENCE_UP = (
    "Upgrades a [ItemRarity|Magic] item to a [ItemRarity|Rare] item, adding a guaranteed modifier"
)
_T_ESSENCE_RA = (
    "Removes a random modifier and augments a [ItemRarity|Rare] item with a new guaranteed modifier"
)


def _add(*, from_: str, count: int = 1, min_level: int = 0) -> dict[str, object]:
    return {
        "from": from_,
        "count": count,
        "side": None,
        "min_level": min_level,
        "homogenise": False,
        "catalyst_bias": False,
    }


def _remove_add(*, min_level: int = 0) -> dict[str, object]:
    return {
        "remove_side": None,
        "add_side": None,
        "min_level": min_level,
        "lowest_level": False,
    }


def _desecrate(*, max_ilvl: int | None = None, min_level: int = 0) -> dict[str, object]:
    """Desecrate params: ``options`` 3 is the reveal choice the code has always
    assumed — UNVERIFIED, so every bone rule carries that caveat in its source."""
    return {
        "options": 3,
        "side": None,
        "pool_tags": (),
        "max_ilvl": max_ilvl,
        "min_level": min_level,
        "guaranteed_pool": None,
        "reroll_options": 0,  # only Omen of Abyssal Echoes sets 1
    }


_CURRENCY_RULES: tuple[Rule, ...] = (
    Rule(
        "Orb of Transmutation",
        "upgrade",
        {
            "from": "normal",
            "to": "magic",
            "add": 1,
            "side": None,
            "max_side": False,
            "min_level": 0,
        },
        GAME,
        "RePoE base_items description",
        "Upgrades a [ItemRarity|Normal] item to a [ItemRarity|Magic] item with 1 modifier",
        ("normal",),
    ),
    Rule(
        "Orb of Augmentation",
        "add",
        _add(from_="magic"),
        GAME,
        "RePoE base_items description",
        "Augments a [ItemRarity|Magic] item with a new random modifier",
        ("magic",),
    ),
    Rule(
        "Regal Orb",
        "upgrade",
        {"from": "magic", "to": "rare", "add": 1, "side": None, "max_side": False, "min_level": 0},
        GAME,
        "RePoE base_items description",
        "Upgrades a [ItemRarity|Magic] item to a [ItemRarity|Rare] item, adding 1 modifier",
        ("magic",),
    ),
    Rule(
        "Orb of Alchemy",
        "upgrade",
        {
            "from": ("normal", "magic"),  # the text: "a Normal or Magic item"
            "to": "rare",
            "add": 4,
            "side": None,
            "max_side": False,
            "min_level": 0,
        },
        GAME,
        "RePoE base_items description",
        "Upgrades a [ItemRarity|Normal] or [ItemRarity|Magic] item to a [ItemRarity|Rare]"
        " item with 4 random modifiers",
        ("normal", "magic"),
    ),
    Rule(
        "Exalted Orb",
        "add",
        _add(from_="rare"),
        GAME,
        "RePoE base_items description",
        _T_EXALT,
        ("rare",),
    ),
    Rule(
        "Greater Exalted Orb",
        "add",
        _add(from_="rare", min_level=35),
        LIKELY,
        "poe2db: Greater Exalted = min mod level 35",
        _T_EXALT,
        ("rare",),
    ),
    Rule(
        "Perfect Exalted Orb",
        "add",
        _add(from_="rare", min_level=50),
        LIKELY,
        "poe2db: Perfect Exalted = min mod level 50",
        _T_EXALT,
        ("rare",),
    ),
    Rule(
        "Chaos Orb",
        "remove_add",
        _remove_add(),
        GAME,
        "RePoE base_items description",
        _T_CHAOS,
        ("rare",),
    ),
    Rule(
        "Greater Chaos Orb",
        "remove_add",
        _remove_add(min_level=35),
        LIKELY,
        "poe2db: Greater Chaos = min mod level 35",
        _T_CHAOS,
        ("rare",),
    ),
    Rule(
        "Perfect Chaos Orb",
        "remove_add",
        _remove_add(min_level=50),
        LIKELY,
        "poe2db: Perfect Chaos = min mod level 50",
        _T_CHAOS,
        ("rare",),
    ),
    Rule(
        "Orb of Annulment",
        "remove",
        {"count": 1, "side": None, "only_desecrated": False, "lowest_level": False},
        GAME,
        "RePoE base_items description",
        "Removes a random modifier from an item",
        (),
    ),
    Rule(
        "Divine Orb",
        "reroll_values",
        {"implicits_only": False},
        GAME,
        "RePoE base_items description",
        "Randomises the numeric values of modifiers on an item",
        (),
    ),
    Rule(
        "Fracturing Orb",
        "fracture",
        {"min_mods": 4, "exclude_desecrated": True},
        CONFIRMED,
        "RePoE base_items description (4+ fracturable mods); desecrated mods excluded: 1.0"
        " patch notes (CONFIRMED); no second fracture on an item: LIKELY",
        "[Fracture|Fracture] a random modifier on a rare item with at least 4"
        " [Fracture|Fracturable] modifiers, \nlocking it in place.",
        ("rare",),
    ),
)

# Greater/Perfect Transmutation, Augmentation and Regal: the game text is the base orb's
# verbatim, so the minimum mod level is NOT in the data. 35/50 is the Greater/Perfect
# Exalted/Chaos floor (LIKELY, poe2db) assumed here by analogy: UNVERIFIED.
_TIER_FLOORS = {"Greater": 35, "Perfect": 50}
_TIERED_BASES = ("Orb of Transmutation", "Orb of Augmentation", "Regal Orb")
_TIER_RULES: tuple[Rule, ...] = tuple(
    replace(
        base,
        name=f"{tier} {base.name}",
        params=MappingProxyType({**base.params, "min_level": floor}),
        label=UNVERIFIED,
        source=f"min mod level {floor} assumed from {tier} Exalted/Chaos (poe2db); not documented"
        f" for this orb; text is the base orb's",
    )
    for base in _CURRENCY_RULES
    if base.name in _TIERED_BASES
    for tier, floor in _TIER_FLOORS.items()
)

_ESSENCE_RULES: tuple[Rule, ...] = (
    Rule(
        "Essence upgrade",
        "essence",
        {"mode": "upgrade", "remove_side": None, "guaranteed": {}},
        GAME,
        "RePoE base_items description; per-class outcomes LIKELY (poe2db)",
        _T_ESSENCE_UP,
        ("magic",),
        data_pattern=r"^(?:(?:Lesser|Greater) )?Essence of (?!Hysteria|Delirium|Horror"
        r"|Insanity|the Abyss|the Breach|the Sanguar)",  # the Sanguar removes, it does not upgrade
    ),
    Rule(
        "Perfect or Corrupted Essence",
        "essence",
        {"mode": "remove_add", "remove_side": None, "guaranteed": {}},
        GAME,
        "RePoE base_items description; per-class outcomes LIKELY (poe2db)",
        _T_ESSENCE_RA,
        ("rare",),
        data_pattern=r"^(?:Perfect Essence of |Essence of (?:Hysteria|Delirium|Horror"
        r"|Insanity|the Abyss))",
    ),
    Rule(
        "Essence of the Breach",
        "essence",
        {"mode": "remove_add", "remove_side": None, "guaranteed": {}, "fractured": True},
        GAME,
        "RePoE base_items description: adds a Fractured Crafted mod",
        "Removes a random modifier and augments a [ItemRarity|Rare] item with a"
        "\nnew guaranteed [Fracture|Fractured] [Crafted] modifier",
        ("rare",),
    ),
    # Not in the Crystallisation omens' ``modifies``: whether the Sanguar/Bloodbound essences
    # count as a "Corrupted Essence" is not confirmed.
    Rule(
        "Essence of the Sanguar",
        "essence",
        {"mode": "remove_add", "remove_side": None, "guaranteed": {}},
        GAME,
        "RePoE base_items description (1.0.1)",
        "Removes a random modifier and augments a [ItemRarity|Rare] Caster Weapon with a"
        "\nnew guaranteed modifier",
        ("rare",),
    ),
    Rule(
        "Bloodbound Essence",
        "essence",
        {"mode": "remove_add", "remove_side": None, "guaranteed": {}},
        GAME,
        "RePoE base_items description (1.0.1)",
        "Removes a random modifier and augments a [ItemRarity|Rare] "
        "[MartialWeapon|Martial Weapon] with a\nnew guaranteed modifier",
        ("rare",),
    ),
    Rule(
        "Alloy",
        "essence",
        {"mode": "remove_add", "remove_side": None, "guaranteed": {}},
        GAME,
        "RePoE base_items description; per-class outcomes LIKELY (poe2db)",
        _T_ESSENCE_RA,
        ("rare",),
        data_pattern=r".* Alloy$",  # re.match anchors at start: needs .* prefix
    ),
)

# Bones: one rule per (tier, bone) that exists in the data. EVERY bone rule is UNVERIFIED
# because every one assumes the 3-option reveal (spec §3: reveal choice count UNVERIFIED);
# the tier facts (item-level cap / min mod level) stay in ``source``.
_BONE_CLASSES: dict[str, tuple[str, ...]] = {
    "Jawbone": ("Weapon", "Quiver"),
    "Rib": ("Armour",),
    "Collarbone": ("Amulet", "Ring", "Belt"),
    "Cranium": ("Jewel",),
}
_BONE_TEXT: dict[str, str] = {
    "Jawbone": "[Abyssalify|Desecrates] a [ItemRarity|Rare] Weapon or [Quiver]",
    "Rib": "[Abyssalify|Desecrates] a [ItemRarity|Rare] [EquipArmour|Armour]",
    "Collarbone": "[Abyssalify|Desecrates] a [ItemRarity|Rare] Amulet, Ring or Belt",
    "Cranium": "[Abyssalify|Desecrates] a [ItemRarity|Rare] [Jewel]",
}
_BONE_ALT_TEXT = (
    "[Abyssalify|Desecrates] a [ItemRarity|Rare] Amulet, Ring or Belt with a"
    "\nchance for otherworldly modifiers"
)
# (max_ilvl, min_level, tier fact) per bone tier.
_BONE_TIERS: dict[str, tuple[int | None, int, str]] = {
    "Gnawed": (64, 0, "poe2db: caps item level at 64 (LIKELY)"),
    "Preserved": (None, 0, "no tier fact"),
    "Altered": (None, 0, "otherworldly chance not modelled"),
    "Ancient": (None, 40, "poe2db: min mod level 40 (LIKELY)"),
}
_BONE_ORDER: tuple[tuple[str, str], ...] = (
    ("Gnawed", "Jawbone"),
    ("Gnawed", "Rib"),
    ("Gnawed", "Collarbone"),
    ("Preserved", "Jawbone"),
    ("Preserved", "Rib"),
    ("Preserved", "Collarbone"),
    ("Preserved", "Cranium"),
    ("Altered", "Collarbone"),
    ("Ancient", "Jawbone"),
    ("Ancient", "Rib"),
    ("Ancient", "Collarbone"),
)


def _bone_rule(tier: str, bone: str) -> Rule:
    max_ilvl, min_level, fact = _BONE_TIERS[tier]
    text = _BONE_ALT_TEXT if (tier, bone) == ("Altered", "Collarbone") else _BONE_TEXT[bone]
    return Rule(
        f"{tier} {bone}",
        "desecrate",
        _desecrate(max_ilvl=max_ilvl, min_level=min_level),
        UNVERIFIED,
        f"{fact}; 3 reveal options UNVERIFIED (code assumption)",
        text,
        ("rare",) + _BONE_CLASSES[bone],
    )


BONE_RULES: tuple[Rule, ...] = tuple(_bone_rule(t, b) for t, b in _BONE_ORDER)
BONE_NAMES: tuple[str, ...] = tuple(rule.name for rule in BONE_RULES)

# Forgemarks: the marked mod becomes a new random fractured mod (CONFIRMED), but the
# basic one is LIKELY overall: same side and the tier floors are LIKELY (poe2db) and its
# item-level cap is a CONFLICT.
_FM_TIERS: dict[int, tuple[str, str]] = {
    0: (
        LIKELY,
        "GGG 1.0: the reforged mod is a new random fractured mod (CONFIRMED); same side"
        " LIKELY; item-level cap 64 CONFLICT (one snippet) vs no cap (poe2crafting)",
    ),
    35: (LIKELY, "poe2db: Greater Forgemark = mod level 35+; same side LIKELY"),
    50: (LIKELY, "poe2db: Perfect Forgemark = mod level 50+; same side LIKELY"),
}
_FORGEMARK_MATS: tuple[tuple[str, int, tuple[str, ...]], ...] = (
    ("Crimson Iron", 0, ("Weapon", "Quiver")),
    ("Scarlet Hide", 0, ("Armour", "Belt")),
    ("Vermilion Gold", 0, ("Amulet", "Ring")),
    ("Raw Bloodstone", 0, ("Jewel",)),
    ("Sanguine Iron", 35, ("Weapon", "Quiver")),
    ("Incurable Hide", 35, ("Armour", "Belt")),
    ("Auric Gold", 35, ("Amulet", "Ring")),
    ("Sovereign Iron", 50, ("Weapon", "Quiver")),
    ("Undying Hide", 50, ("Armour", "Belt")),
    ("Eternal Gold", 50, ("Amulet", "Ring")),
)
_FM_TEXT: dict[str, str] = {
    "Crimson Iron": "Applies a [Forgemark] in place of a modifier of your choice"
    "\non a Weapon or [Quiver]",
    "Scarlet Hide": "Applies a [Forgemark] in place of a modifier of your choice"
    "\non an [EquipArmour|Armour] or Belt",
    "Vermilion Gold": "Applies a [Forgemark] in place of a modifier of your choice"
    "\non an Amulet or Ring",
    "Raw Bloodstone": "Applies a [Forgemark] in place of a modifier of your choice\non a [Jewel]",
    "Sanguine Iron": "Applies a [Forgemark|Greater Forgemark] in place of a modifier"
    " of your choice\non a Weapon or [Quiver]",
    "Incurable Hide": "Applies a [Forgemark|Greater Forgemark] in place of a modifier"
    " of your choice\non an [EquipArmour|Armour] or Belt",
    "Auric Gold": "Applies a [Forgemark|Greater Forgemark] in place of a modifier"
    " of your choice\non an Amulet or Ring",
    "Sovereign Iron": "Applies a [Forgemark|Perfect Forgemark] in place of a modifier"
    " of your choice\non a Weapon or [Quiver]",
    "Undying Hide": "Applies a [Forgemark|Perfect Forgemark] in place of a modifier"
    " of your choice\non an [EquipArmour|Armour] or Belt",
    "Eternal Gold": "Applies a [Forgemark|Perfect Forgemark] in place of a modifier"
    " of your choice\non an Amulet or Ring",
}
# Upgrading Forgemark materials: same mod +1 tier, item level <= 35 (LIKELY).
_SANGUAR_TEXT: dict[str, str] = {
    "Sanguar Resin": "Apply an [UpgradingForgemark|Upgrading Forgemark] to a modifier"
    " of your choice on a Weapon or [Quiver], allowing you to upgrade the tier of"
    " the modifier at the Reforging Bench",
    "Sanguar Thread": "Apply an [UpgradingForgemark|Upgrading Forgemark] to a modifier"
    " of your choice on an [EquipArmour|Armour] or Belt, allowing you to upgrade the"
    " tier of the modifier at the Reforging Bench",
    "Sanguar Oil": "Apply an [UpgradingForgemark|Upgrading Forgemark] to a modifier"
    " of your choice on an Amulet or Ring, allowing you to upgrade the tier of the"
    " modifier at the Reforging Bench",
}
_SANGUAR_CLASSES: dict[str, tuple[str, ...]] = {
    "Sanguar Resin": ("Weapon", "Quiver"),
    "Sanguar Thread": ("Armour", "Belt"),
    "Sanguar Oil": ("Amulet", "Ring"),
}
# Bloodvials mark a suffix slot; the bloodmark effect itself is not modelled.
_BLOODVIAL_TEXT: dict[str, str] = {
    "Bloodvial of Komaki": "Applies a [Bloodmark] in place of a suffix modifier of"
    " your choice\non a Weapon",
    "Bloodvial of Eldra": "Applies a [Bloodmark] in place of a suffix modifier of"
    " your choice\non an [EquipArmour|Armour] Item",
    "Bloodvial of Rithva": "Applies a [Bloodmark] in place of a suffix modifier of"
    " your choice\non an Amulet or Ring",
    "Bloodvial of Sevira": "Applies a [Bloodmark] in place of a suffix modifier of"
    " your choice\non an Amulet or Belt",
}
_BLOODVIAL_CLASSES: dict[str, tuple[str, ...]] = {
    "Bloodvial of Komaki": ("Weapon",),
    "Bloodvial of Eldra": ("Armour",),
    "Bloodvial of Rithva": ("Amulet", "Ring"),
    "Bloodvial of Sevira": ("Amulet", "Belt"),
}


def _forgemark_rule(name: str, tier: int, classes: tuple[str, ...]) -> Rule:
    label, source = _FM_TIERS[tier]
    return Rule(
        name,
        "reforge",
        {"tier_min_level": tier, "same_side": True},
        label,
        source,
        _FM_TEXT[name],
        ("rare",) + classes,
    )


FORGEMARK_RULES: tuple[Rule, ...] = tuple(_forgemark_rule(*row) for row in _FORGEMARK_MATS)
UPGRADING_RULES: tuple[Rule, ...] = tuple(
    Rule(
        name,
        "upgrade_tier",
        {"max_ilvl": 35},
        LIKELY,
        "poe2db: same mod +1 tier, item level <= 35; fractured result UNVERIFIED",
        text,
        ("rare",) + _SANGUAR_CLASSES[name],
    )
    for name, text in _SANGUAR_TEXT.items()
)
BLOODVIAL_RULES: tuple[Rule, ...] = tuple(
    Rule(
        name,
        "not_modelled",
        {},
        LIKELY,
        "bloodmark in a suffix slot; effect not modelled",
        text,
        ("rare",) + _BLOODVIAL_CLASSES[name],
    )
    for name, text in _BLOODVIAL_TEXT.items()
)


def _tiers(base: str) -> tuple[str, ...]:
    """The Greater/Perfect variants of an orb name an omen's text does not mention."""
    return (f"Greater {base}", f"Perfect {base}")


def _omen(
    name: str,
    kind: str,
    params: Mapping[str, object],
    modifies: tuple[str, ...],
    text: str,
    *,
    variants: tuple[str, ...] = (),
    label: str = GAME,
    source: str = "RePoE base_items description",
) -> Rule:
    """An omen rule: ``modifies`` names the currency rules it changes. ``variants`` are
    extra ones the text does not name (Greater/Perfect orbs); they join ``modifies`` and
    cap the combined label at LIKELY (see :func:`combine`)."""
    return Rule(
        name,
        kind,
        params,
        label,
        source,
        text,
        modifies=modifies + variants,
        variants=variants,
    )


_HOMOGENISE_SOURCE = (
    "RePoE base_items description; 'same type' read as a shared mod tag (implicit_tags)"
)
_CHAOS_TIERS = _tiers("Chaos Orb")
_EXALT_TIERS = _tiers("Exalted Orb")
_REGAL_TIERS = _tiers("Regal Orb")
# Omen of the Sovereign/Liege/Blackblooded: "Weapon or Jewellery Desecration". The bones whose
# own game text targets a weapon (Jawbone: Weapon or Quiver) or jewellery (Collarbone:
# Amulet, Ring or Belt); Rib is armour and Cranium is a Jewel, which is not jewellery.
_WEAPON_JEWELLERY_BONES: tuple[str, ...] = tuple(
    rule.name for rule in BONE_RULES if rule.name.endswith(("Jawbone", "Collarbone"))
)


_OMEN_RULES: tuple[Rule, ...] = (
    _omen(
        "Omen of Whittling",
        "remove_add",
        {"lowest_level": True},
        ("Chaos Orb",),
        "While this item is active in your inventory your next"
        "\nChaos Orb will remove the lowest level modifier",
        variants=_CHAOS_TIERS,
    ),
    _omen(
        "Omen of Sinistral Erasure",
        "remove_add",
        {"remove_side": "prefix"},
        ("Chaos Orb",),
        "While this item is active in your inventory your next"
        "\nChaos Orb will remove only prefix modifiers",
        variants=_CHAOS_TIERS,
    ),
    _omen(
        "Omen of Dextral Erasure",
        "remove_add",
        {"remove_side": "suffix"},
        ("Chaos Orb",),
        "While this item is active in your inventory your next"
        "\nChaos Orb will remove only suffix modifiers",
        variants=_CHAOS_TIERS,
    ),
    _omen(
        "Omen of Sinistral Alchemy",
        "upgrade",
        {"side": "prefix", "max_side": True},
        ("Orb of Alchemy",),
        "While this item is active in your inventory your next"
        "\nOrb of Alchemy will result in the maximum number of prefix modifiers",
    ),
    _omen(
        "Omen of Dextral Alchemy",
        "upgrade",
        {"side": "suffix", "max_side": True},
        ("Orb of Alchemy",),
        "While this item is active in your inventory your next"
        "\nOrb of Alchemy will result in the maximum number of suffix modifiers",
    ),
    _omen(
        "Omen of Sinistral Coronation",
        "upgrade",
        {"side": "prefix"},
        ("Regal Orb",),
        "While this item is active in your inventory your next"
        "\nRegal Orb will add only prefix modifiers",
        variants=_REGAL_TIERS,
    ),
    _omen(
        "Omen of Dextral Coronation",
        "upgrade",
        {"side": "suffix"},
        ("Regal Orb",),
        "While this item is active in your inventory your next"
        "\nRegal Orb will add only suffix modifiers",
        variants=_REGAL_TIERS,
    ),
    _omen(
        "Omen of Sinistral Exaltation",
        "add",
        {"side": "prefix"},
        ("Exalted Orb",),
        "While this item is active in your inventory your next"
        "\nExalted Orb will add only prefix modifiers",
        variants=_EXALT_TIERS,
    ),
    _omen(
        "Omen of Dextral Exaltation",
        "add",
        {"side": "suffix"},
        ("Exalted Orb",),
        "While this item is active in your inventory your next"
        "\nExalted Orb will add only suffix modifiers",
        variants=_EXALT_TIERS,
    ),
    _omen(
        "Omen of Sinistral Annulment",
        "remove",
        {"side": "prefix"},
        ("Orb of Annulment",),
        "While this item is active in your inventory your next"
        "\nOrb of Annulment will remove only prefix modifiers",
    ),
    _omen(
        "Omen of Dextral Annulment",
        "remove",
        {"side": "suffix"},
        ("Orb of Annulment",),
        "While this item is active in your inventory your next"
        "\nOrb of Annulment will remove only suffix modifiers",
    ),
    _omen(
        "Omen of Sinistral Crystallisation",
        "essence",
        {"remove_side": "prefix"},
        # Game text: "Alloy, Perfect Essence or Corrupted Essence" — the corrupted
        # essences are the Hysteria/Delirium/Horror/Insanity/Abyss ones (covered by
        # the "Perfect or Corrupted Essence" rule) plus "Essence of the Breach".
        ("Perfect or Corrupted Essence", "Alloy", "Essence of the Breach"),
        "While this item is active in your inventory your next \nAlloy, Perfect or"
        " Corrupted Essence will remove only Prefix modifiers",
    ),
    _omen(
        "Omen of Dextral Crystallisation",
        "essence",
        {"remove_side": "suffix"},
        ("Perfect or Corrupted Essence", "Alloy", "Essence of the Breach"),
        "While this item is active in your inventory your next \nAlloy, Perfect or"
        " Corrupted Essence will remove only Suffix modifiers",
    ),
    _omen(
        "Omen of Sinistral Necromancy",
        "desecrate",
        {"side": "prefix"},
        BONE_NAMES,
        "While this item is active in your inventory your next"
        "\n[Abyssalify|Desecration] attempt will add only prefix modifiers",
    ),
    _omen(
        "Omen of Dextral Necromancy",
        "desecrate",
        {"side": "suffix"},
        BONE_NAMES,
        "While this item is active in your inventory your next"
        "\n[Abyssalify|Desecration] attempt will add only suffix modifiers",
    ),
    _omen(
        "Omen of Greater Exaltation",
        "add",
        {"count": 2},
        ("Exalted Orb",),
        "While this item is active in your inventory your next"
        "\nExalted Orb will add two random modifiers",
        variants=_EXALT_TIERS,
    ),
    _omen(
        "Omen of Greater Annulment",
        "remove",
        {"count": 2},
        ("Orb of Annulment",),
        "While this item is active in your inventory your next"
        "\nOrb of Annulment will remove two modifiers",
    ),
    _omen(
        "Omen of Homogenising Exaltation",
        "add",
        {"homogenise": True},
        ("Exalted Orb",),
        "While this item is active in your inventory your next"
        "\nExalted Orb will add a Modifier of the same"
        "\ntype as an existing Modifier on the Item",
        variants=_EXALT_TIERS,
        label=LIKELY,
        source=_HOMOGENISE_SOURCE,
    ),
    _omen(
        "Omen of Homogenising Coronation",
        "upgrade",
        {"homogenise": True},
        ("Regal Orb",),
        "While this item is active in your inventory your next"
        "\nRegal Orb will add a Modifier of the same"
        "\ntype as an existing Modifier on the Item",
        variants=_REGAL_TIERS,
        label=LIKELY,
        source=_HOMOGENISE_SOURCE,
    ),
    _omen(
        "Omen of Catalysing Exaltation",
        "add",
        {"catalyst_bias": True},
        ("Exalted Orb",),
        "While this item is active in your inventory your next"
        "\nExalted Orb will consume all [Catalyst] [Quality] to increase"
        "\nthe chance of the corresponding type of Modifier",
        variants=_EXALT_TIERS,
        label=UNVERIFIED,
        source="catalyst bias ignored: the quality-weighted chance is not simulated",
    ),
    _omen(
        "Omen of Abyssal Echoes",
        "desecrate",
        {"reroll_options": 1},
        BONE_NAMES,
        "While this item is active in your inventory the next time you"
        "\nreveal [Abyssalify|Desecrated] modifiers you can reroll the options once",
    ),
    _omen(
        "Omen of Light",
        "remove",
        {"only_desecrated": True},
        ("Orb of Annulment",),
        "While this item is active in your inventory your next"
        "\nOrb of Annulment will remove only [Abyssalify|Desecrated] modifiers",
    ),
    _omen(
        "Omen of the Sovereign",
        "desecrate",
        {"guaranteed_pool": "ulaman_mod"},
        _WEAPON_JEWELLERY_BONES,
        "While this item is active in your inventory your next"
        "\nWeapon or Jewellery [Abyssalify|Desecration] attempt will guarantee a"
        " random Ulaman modifier",
    ),
    _omen(
        "Omen of the Liege",
        "desecrate",
        {"guaranteed_pool": "amanamu_mod"},
        _WEAPON_JEWELLERY_BONES,
        "While this item is active in your inventory your next"
        "\nWeapon or Jewellery [Abyssalify|Desecration] attempt will guarantee a"
        " random Amanamu modifier",
    ),
    _omen(
        "Omen of the Blackblooded",
        "desecrate",
        {"guaranteed_pool": "kurgal_mod"},
        _WEAPON_JEWELLERY_BONES,
        "While this item is active in your inventory your next"
        "\nWeapon or Jewellery [Abyssalify|Desecration] attempt will guarantee a"
        " random Kurgal modifier",
    ),
    _omen(
        "Omen of the Blessed",
        "reroll_values",
        {"implicits_only": True},
        ("Divine Orb",),
        "While this item is active in your inventory your next"
        "\nDivine Orb will only reroll Implicit Modifiers",
    ),
    Rule(
        "Omen of Sanctification",
        "not_modelled",
        {},
        UNVERIFIED,
        "divine sanctifies a rare; effect not modelled",
        "While this item is active in your inventory your next"
        "\nDivine Orb used on a [ItemRarity|Rare] item will [Sanctified|Sanctify] it",
        modifies=("Divine Orb",),
    ),
    Rule(
        "Omen of Putrefaction",
        "not_modelled",
        {},
        UNVERIFIED,
        "replaces all mods with up to 6 unrevealed + corrupting; not modelled",
        "While this item is active in your inventory your next"
        "\n[Abyssalify|Desecration] attempt will replace all modifiers on the item"
        "\ncreating an item with up to 6 Unrevealed modifiers and"
        " [Corrupted|Corrupting] the item",
        modifies=BONE_NAMES,
    ),
    Rule(
        "Omen of Recombination",
        "not_modelled",
        {},
        UNVERIFIED,
        "no game text in RePoE (reported removed)",
        "",
    ),
)

RULES: tuple[Rule, ...] = (
    _CURRENCY_RULES
    + _TIER_RULES
    + _ESSENCE_RULES
    + BONE_RULES
    + FORGEMARK_RULES
    + UPGRADING_RULES
    + BLOODVIAL_RULES
    + _OMEN_RULES
)
RULE_BY_NAME: dict[str, Rule] = {rule.name: rule for rule in RULES}


def _rule_keys(rule: Rule, currencies: dict[str, str]) -> list[str]:
    """Data keys a rule was written for: its name, or every key its pattern hits."""
    if rule.data_pattern is None:
        return [rule.name] if rule.name in currencies else []
    pattern = re.compile(rule.data_pattern)
    return sorted(key for key in currencies if pattern.match(key))


def check_rules(data: CraftData) -> list[RuleStatus]:
    """Verdict per rule against the loaded data: ok / "game text changed" (a
    normalised description differs from ``game_text``) / "missing from data"; then
    every crafting-relevant data item no rule covers, as "not modelled"."""
    out: list[RuleStatus] = []
    covered: set[str] = set()
    for rule in RULES:
        keys = _rule_keys(rule, data.currencies)
        if not keys:
            out.append(RuleStatus(rule.name, MISSING))
            continue
        covered.update(keys)
        changed = [
            key
            for key in keys
            if normalize_text(data.currencies[key]) != normalize_text(rule.game_text)
        ]
        out.append(
            RuleStatus(
                rule.name,
                CHANGED if changed else OK,
                "" if not changed else ", ".join(changed),
            )
        )
    for name in sorted(data.currencies):
        if name in covered or name in NOT_CRAFTING or not _is_crafting(name):
            continue
        out.append(RuleStatus(name, NOT_MODELLED))
    return out
