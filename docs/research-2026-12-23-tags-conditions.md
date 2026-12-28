# PoE2 tags, scopes and conditions in PoB (research 2026-12-23)

Why: the advisor recommended an Idol of Ralakesh on the sceptre for +16% EHP from "40% increased
Armour, Evasion and Energy Shield while your Companion is in your Presence". A Companion is a
specific PoE2 minion type (e.g. Werewolf Pack wolves, tamed beasts), not the party carry.
Paths are under `.cache/pob/src/` (PoB-PoE2 pinned 4ca8cb2). POB = PoB behaviour, GAME = game text.

## Root cause (POB)
- `Modules/ConfigOptions.lua:1002-1004` `companionInPresence`: `defaultState = true`; when on,
  it sets the condition the mod line checks (`Condition:CompanionInPresence`).
- `ifSkillType = CreatesCompanion` only decides whether the checkbox is shown
  (`Classes/ConfigTab.lua:677`). `BuildModList` applies every checked option whatever skills
  the build has (`ConfigTab.lua:1239-1241`), and new config sets seed inputs from
  `defaultState` (`:731`).
- So PoB counts "while your Companion is in your Presence" for every build unless the user
  unticks it. PoB's real signal `Condition:HaveCompanion` (`CalcPerform.lua:1636`, an active
  CreatesCompanion skill) is a different flag.
- The user's build does have Werewolf Pack (granted by Alpha's Howl, `Data/Uniques/helmet.lua:107`,
  "Activate to summon a Pack of Werewolf Companions"). So the bonus is real only while those
  wolves are summoned and nearby, and it disappears if the helmet is replaced.

## Config options with default ON (can inflate a recommendation)
`Modules/ConfigOptions.lua`:
- :1002 companionInPresence
- :228 targetBrandedEnemy
- :292 inDemonForm
- :260 / :334 / :652 cooldown bypasses (Consecrated Path, Flicker Strike, Vigilant Strike)
- :476 / :479 spectre buffs and curses
- :576 / :579 companion buffs and curses (summonBeast)
- :583 / :586 / :589 Elemental Relic auras
- :1409 enemy ChampionIntimidate

Config-only conditions that default OFF (no inflation unless ticked): LowLife (:72),
HaveEnergyShield (:90), Leeching (:944-951).

Computed by PoB, not config: FullLife, Shapeshifted, HaveTotem, OnConsecratedGround,
UsingFlask, AffectedByAura, Combat, HaveCompanion.

## Scopes (POB, `Modules/ModParser.lua`)
- **"Allies in your Presence"** (:1459) → ExtraAura onlyAllies (:7189). It reaches your own
  minions and companions (`CalcPerform.lua:3461`) and party members via the Party tab export
  (`CalcPerform.lua:3452`, `Classes/PartyTab.lua:583-608`).
- **"Companions"** (:1319) → minion mods on CreatesCompanion skills only. Not the party.
- **"Minions"** (:1273) → your minions only.
- **"Totems"** (:1390) → your totems.
- **"Remnants"** → yours, unless `RemnantsAffectAllies`.
- **"while Shapeshifted"** (:1203) → computed.
- **Curse magnitude** (:518), **Marks** (:520).
- **Party export** carries Aura, Curse, Warcry, Link and enemy conditions/mods
  (`PartyTab.lua:583-608`).

## Detecting conditional lines per item (for the advisor)
- An item's mod lines live in `explicitModLines` / `implicitModLines` / `enchantModLines` /
  `runeModLines` (`Classes/Item.lua:600-611`), each with a `modList`.
- Mods carry positional tags such as `{type="Condition", var=...}` and
  `{type="ActorCondition", actor="enemy", var=...}` (`Modules/ModTools.lua:57-94`).
- For ExtraAura mods, read the outer tags.
- Skip disabled variant lines (`Item.lua:313`). A line with `extra` set is unparsed text, so
  its condition is unknown.

## Companions
- Skills with CreatesCompanion: `Data/Skills/other.lua:43390` (Werewolf Pack) and about 14
  others. Tame Beast has Companion but not CreatesCompanion.
- About 224 mod lines mention Companion(s). Examples:
  - Idol of Ralakesh sceptre line (`ModRunes.lua:9974`)
  - "Companions deal 30% increased Damage" (:6944)
  - "50% increased Spell Damage while your Companion is in your Presence" (:7256)
