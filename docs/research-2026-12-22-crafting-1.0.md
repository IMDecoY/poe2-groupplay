# PoE2 1.0 crafting facts (research 2026-12-22, for the craft planner rebuild = part 2)

Labels: GAME = the item's own description text in RePoE base_items.json (game files); CONFIRMED = official GGG text or 2+ independent sources; LIKELY = 1 good source; CONFLICT; UNVERIFIED.
The site must show the label of every rule it applies. Anything not GAME/CONFIRMED gets an "unverified" badge.

## Data sources
- RePoE fork: https://repoe-fork.github.io/poe2/ (index says game 1.0.0.5.3 on 2026-12-22). `base_items.json` → `properties.description` holds the effect text of currencies, omens, catalysts, Forgemark materials. The bundled `seed/craft_data.json` is 1.0.0.2.8 (2026-12-14) and still shows the pre-1.0.0c names (Crimson Copper) → refresh.
- poe2db.tw: /us/Omen (50 omens incl. 5 Sagas), item pages (gold cost, drop level, min modifier level). robots.txt allows these pages. No version is shown on the pages.
- Official 1.0.0 notes (2026-12-07), mirrored at https://raw.githubusercontent.com/jackietieu/path-of-exile-2-1.0-patch-notes-en/main/README.md
- PoB-PoE2 has no omen text (only `Data/CurrencyNames.lua`, `Data/Essence.lua` mod keys).

## Forgemarks (league mechanic, Forgemaster's Workbench, formerly Reforging Bench)
- GAME: Crimson/Sanguine/Sovereign Iron (weapon/quiver), Scarlet/Incurable/Undying Hide (armour/belt), Vermilion/Auric/Eternal Gold (amulet/ring), Raw Bloodstone (jewel): "Applies a Forgemark / Greater / Perfect Forgemark in place of a modifier of your choice".
- GAME: the Upgrading Forgemark (Crimson Copper/Leather/Silver, renamed Sanguar Resin/Thread/Oil in 1.0.0c, CONFIRMED) "allows you to upgrade the tier of the modifier at the Reforging Bench".
- GAME: Bloodvial of Komaki (weapon), Eldra (armour), Rithva (amulet/ring), Sevira (amulet/belt): "Applies a Bloodmark in place of a suffix modifier of your choice".
- GAME (mods.json): placeholder mods `ReforgedPrefix1-7` / `ReforgedSuffix1-7` keep the side and a reference to the replaced mod.
- CONFIRMED: the reforged result is a random Fractured mod, locked through later crafting (Chaos/Annul can't touch it).
- CONFIRMED: you can mark several mods before one reforge, and every mark becomes a new fractured mod. One reforge per item; a fractured item can't be Forgemarked again.
- LIKELY: the result stays on the same side and comes from the item's normal mod pool. Greater = mod level 35+, Perfect = 50+ (if no tier qualifies, the highest tier can roll).
- CONFLICT: item-level cap of 64 on basic Forgemarks (one snippet) vs no cap (poe2crafting).
- LIKELY: Upgrading = same mod +1 tier, item level ≤ 35, Acts 1-2 materials. UNVERIFIED whether it becomes fractured.
- LIKELY: Bloodforged mods are level 65, one per item, the same group can't roll; examples: boots "Immune to Chill" / "Cannot be Frozen" / "Grants Skill: Decompose" (1 in 3 each), amulets 9 options.
- LIKELY: material gold costs Crimson Iron 180, Sanguine 540, Sovereign 1500; Bloodvial 1500.
- UNVERIFIED: can the same mod roll again; number of options; bench gold cost; poe.ninja category.

## Fracturing
- GAME: "Fracture a random modifier on a rare item with at least 4 Fracturable modifiers, locking it in place."
- CONFIRMED: Desecrated mods can't be fractured.
- LIKELY: the orb can't be used on items that already have a fractured mod.
- So it's random 1/n over the fracturable mods (n ≥ 4). Deterministic locking = a Forgemark, but that gives a *new random* mod, not the marked one.

## Quality
- GAME: Scrap = armour, Whetstone = martial weapon, Etcher = wand/staff/sceptre. Catalysts = rings/amulets, Refined catalysts = jewels, "Replaces other quality types". Tainted Scrap/Whetstone randomise the quality of corrupted items.
- LIKELY: default max 20% (Breach Ring and some uniques higher).
- UNVERIFIED: quality per use by rarity, and catalyst quality per use. Do not use PoE1 values (5/2/1%). Can uniques take quality currency: unverified.

## Exalt / Chaos / Divine
- LIKELY (poe2db): Greater Exalted / Greater Chaos = min mod level 35; Perfect = 50.
- LIKELY: Divine "Randomises the numeric values of modifiers"; does not reroll fractured values. Desecrated: unverified.
- LIKELY: Omen of the Blessed = Divine only rerolls implicits; Omen of Sanctification = Divine sanctifies a rare. No prefix/suffix-only Divine omen.

## Omens
- GAME text for 45 omens is in base_items.json (Recombination has none; reported removed, UNVERIFIED). poe2db lists 50 including 5 Sagas.

## Desecrated pool sizes (RePoE 1.0.0.5.3)
- The bundled pools hold 93 / 74 / 74 / 36 mods (ulaman / amanamu / kurgal / breach_desecration); the 97 / 80 / 76 / 36 in the rebuild spec count every mod that merely lists the tag in `spawn_weights`. The difference (4 / 6 / 2 / 0 mods) is entries with weight 0, which cannot spawn, so the seed keeps only weight > 0. All of them have domain `desecrated` and are prefixes/suffixes; the other 93 `desecrated`-domain mods are `unique` generation and are skipped.
