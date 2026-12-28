# Build planner

The planner answers one question: "if I swap this item (or tree node, or jewel), what happens to my
character?" It runs your Path of Building (PoE2) export through a headless copy of PoB, so the numbers
are PoB's numbers, and keeps a plan per character:

- **Current** snapshot: the build as it is now (imported from a pobb.in link or a PoB code).
- **Goal** snapshot and/or goal text: where the build should end up.
- **Targets**: with a goal build they come from it: an elemental resistance the goal keeps below -60
  (Doryani) must go at least that low instead of up to its cap. Targets set with `planner target`
  only count for a plan without a goal build; the page has no form for them.
- **Steps**: an ordered upgrade list. Each step can carry an item text and/or extra mod lines; the
  planner computes the **cumulative expected stats** after the step and all earlier open steps.
- **Candidates**: items you evaluated and kept (before/after, checks). "Bought" turns a candidate into
  the new current snapshot, the old one moves to history.
- **Checks**: resist caps and overcap, attribute and spirit requirements, target met/missed, gap to the
  goal, empty sockets after a swap, and tweak hints (which tree node or affix could free a res cap).
- **Upgrade advisor**: tries many small changes to the current build (rolls, quality, catalysts, runes,
  tree, market items), scores each in PoB on one value scale and ranks them by value per divine.
  See "Upgrade advisor" below.

The web UI (Planner link in the league navigation) shows the same data the CLI reads and writes.

## Claude workflow

The CLI runs on the server and acts as the plan owner with admin rights. From the host:

```
podman exec poe2gp-preview /app/.venv/bin/poe2gp planner <command> ...
```

Typical flow: `planner list` to find the plan, `planner show <id> --json` to read everything,
`planner eval` for each item idea (nothing is stored), `planner steps --from steps.json --replace`
to write the plan, `planner target` for targets. Files passed with `--from`, `--code-file`,
`--item-file` must exist inside the container (copy them in with `podman cp`).

Exit codes: `0` ok, `1` runtime problem (unknown plan/league/owner, engine or git failure),
`2` invalid input (bad JSON, schema error with its field path, bad target expression, bad PoB code).
The engine child process is stopped at the end of every command.

## Commands

### `poe2gp pob fetch [--ref COMMIT] [--dest DIR]`

Installs the PoB (PoE2) source the engine needs into `POE2GP_POB_DIR` (default `<data dir>/pob`, the
Docker image already ships `/opt/pob`). Does what the Dockerfile `pob` stage does: sparse clone of
`src` and `runtime/lua`, checkout of the pinned commit (`POB_REF_DEFAULT` in `cli.py`, the same
commit as `ARG POB_REF` in the Dockerfile), removes `.git`, images and all `TreeData` versions but the
newest two, writes `POB_REF`. It installs into a temporary directory next to the target and swaps it
in atomically; the old install is removed only after success. Needs `git` and network.

Without the source, every engine command prints
``PoB engine not installed: run `poe2gp pob fetch` `` and exits 1.

### `planner list [--league SLUG]`

One line per plan (all leagues without `--league`):

```
#1 myleague alice 'Cold Monk' char=MyChar EHP=60,830 steps=2/5 open
```

`steps=a/b`: open steps (planned/next/bought) out of all steps.

### `planner create --league SLUG --owner USERNAME --title T [--char NAME] (--pobb URL | --code-file F)`

Creates the plan and its current snapshot; prints `created plan <id>`. `--pobb` takes a
`https://pobb.in/<id>` link (fetched politely, robots.txt respected), `--code-file` a file with a PoB
export code. A failed import leaves no plan behind.

### `planner show <id> [--json]`

Human summary: stats (current vs goal), targets, checks, steps with expected TotalEHP, open
candidates, and the advisor section (latest run, Best value, Biggest upgrades, Fix gaps, patch
warnings, step audit). `--json` is the stable machine format, see below.

### `planner import <id> (--pobb URL | --code-file F)`

New current snapshot (the previous one becomes history). The steps are recalculated against the new
snapshot right away, one line per step, then `N step(s) recalculated`; open candidates based on the
old snapshot stay marked stale. The advisor is not started by the CLI: run `planner find`.

### `planner goal <id> (--pobb URL | --code-file F | --text "...")`

`--pobb`/`--code-file` import a goal snapshot; `--text` only sets the free-text goal.

### `planner steps <id> [--from steps.json [--replace]] [--cost-div POS=DIV ...]`

Appends the steps (or replaces all with `--replace`) and recalculates the expected stats. Prints one
line per step:

```
 1. [planned] gear Weapon 2: Nightfall [18 div] ~18 div -> TotalEHP 72,144
```

`--cost-div POS=DIV` sets the price of the step at position `POS` in divines (`POS=none` clears it);
repeat it for several steps. It is applied after `--from` and can be used alone. The price (`cost_div`,
also a field of steps.json) is what the advisor's patch check and step audit use; `est_cost` is just
a free text label. A bad position or number is exit 2.

If PoB fails while recalculating, the steps are still saved: the command exits 0 and the line
ends with `(stale: <reason>)` and shows `expected n/a`. `show` prints the same reason.

Invalid file: exit 2, the offending field path is printed (`steps[2].kind must be one of ...`),
nothing is changed. Schema below.

### `planner target <id> (--set "STAT<=VALUE" ... [--label TEXT ...] | --clear)`

`--set` replaces all targets with the given ones; repeat it for several. Give one `--label` per `--set`
or none. A goal build overrides them (the command says so). Without `--set`/`--clear` the current targets are listed. Syntax: `Stat`, then `>=` or `<=`,
then a number: `"LightningResist<=-200"`, `"TotalEHP>=90000"`. A target on a resistance replaces the
normal cap rule for it. For `<=` targets a lower value counts as better in the delta table.

### `planner carry <id> (--pobb URL | --code-file F) [--label L]` / `planner carry <id> --unlink`

Links the carry build of a support plan (see "Carry link"). The carry must show damage in PoB,
otherwise exit 2 with `the carry build shows no damage in PoB; set its main skill / Full DPS list` and
the previous link stays. `--unlink` removes it. The carry code itself is never printed.

### `planner budget <id> <DIV|none>`

Sets the plan budget in divines (`none` removes it). It filters the market sweep and the "Biggest
upgrades" list. Negative or non-numeric values are exit 2.

### `planner find <id> [--json]`

Runs the upgrade advisor now, in this process (it can take minutes: up to 1900 PoB evaluations or 30
minutes, and up to 20 trade searches, 28 with a goal build), then prints the advisor section as `planner show` does. `--json` prints
only the `advisor` object (schema below). Exit 1 if PoB is not installed, the run failed (a fixed error
text is printed) or another run of the plan is active. The web UI starts the same run in the
background after an import, a purchase or a carry link.

### `planner eval <id> --slot SLOT --item-file F [--mods-file F] [--keep-runes] [--save-candidate]`

Puts the item (game Ctrl+C text or PoB item text) into the slot of the current build and prints the
before/after table of every changed stat plus the checks of the resulting build:

```
Weapon 2: Svalinn
stat                            before       after      diff
TotalEHP                        60,830      54,190    -6,640
```

`--mods-file`: extra mod lines, one per line (hypothetical tree/config mods). `--keep-runes` copies
the replaced item's rune lines into free sockets of the new item. Nothing is stored unless
`--save-candidate`. Slot names are PoB's: the slot names of the build's active item set, e.g. `Weapon 1`, `Weapon 2`, `Helmet`,
`Body Armour`, `Gloves`, `Boots`, `Amulet`, `Ring 1`, `Ring 2`, `Belt`, `Charm 1`, plus `Jewel <nodeId>`.

## `planner show --json` schema

Top-level keys, in this order: `plan`, `current`, `goal`, `steps`, `candidates`, `targets`, `checks`,
`advisor`.
Missing stats (infinite/immune) are `null`.

```
plan:       {id, league_id, user_id, title, char_name, goal_text, overcap_warn,
             current_snapshot_id, goal_snapshot_id, created_at, updated_at,
             budget_div (number|null), carry_label (str|null), carry_imported_at (str|null),
             league (slug), owner (username)}      (the carry's PoB code is never included)
current:    snapshot object or null          (no PoB code is included)
goal:       snapshot object or null
steps:      [{id, plan_id, position, title, kind, slot, detail, item_text, custom_mods [str],
              trade_url, est_cost, cost_div (divines|null), status, expected {stat: number|null} | null,
              base_snapshot_id, updated_at, stale (bool), stale_reason (str|null)}]
candidates: [{id, plan_id, step_id, slot, item_text, item_name,
              result {stats, sources, slots, sockets, info, warnings},
              checks [check], base_snapshot_id, status "open"|"bought"|"discarded",
              created_by, created_at, keep_runes, custom_mods [str], stale (bool)}]
targets:    [{id, plan_id, stat, op ">="|"<=", value, label}]
checks:     [check]  checks of the current build against goal and targets (plan.overcap_warn)
```

Snapshot object:

```
{id, role "current"|"goal"|"history", source "pobb"|"code"|"bought"|"cli", label, pob_url, created_at,
 stats   {stat: number|null},
 sources {stat: [[label, value], ...]},      e.g. "ColdResist": [["Tree: Prism Guard", 15.0]]
 slots   {slot: item name},
 sockets {slot: {count, runes [str]}},
 info    {class, ascendancy, level, main_skill, tree_version}   (any may be missing)}
```

`advisor` (read-only, stored results; `planner find` refreshes them):

```
advisor: {
  run:     null | {id, plan_id, snapshot_id, trigger "import|bought|carry|manual|cli",
                   status "queued|running|done|failed|interrupted", phase, evals, max_evals,
                   searches, market_done, market_total, budget_note (`;`-joined run notes, see Run notes, or `""`),
                   error (fixed text|null), base {ehp, hit, dps, dps_without_buffs, buff_gain,
                   carry_label, has_damage, gaps}, created_at, started_at, finished_at,
                   stale (bool), active (bool), partial (bool), waiting (bool), queue_position (int|null), rerun (bool: a trigger arrived
                   during the run, a follow-up starts), carry_hash, heartbeat_at}
                                                                  # the newest run, any status
  fresh:   bool            # a finished run matches the current snapshot and carry; only then are
                           # the lists below filled
  budget_div: number|null,  carry: null | {label, imported_at},
  best:    [suggestion]    # "Best value", top 10
  biggest: [suggestion]    # "Biggest upgrades" within the budget, top 10
  gaps:    [{key, label, options [suggestion]}]   # "Fix gaps": per failing check, cheapest first
  patch_warnings: [{suggestion_id, title, temporary_step_id, warning}]
  audit:   [{step_id, position, title, status, cost_div, u, value_per_div, gap_keys,
             temporary_until, patch_warning, alternative_ids, alternative_partly [ids that only
             help partly, subset of alternative_ids], cheaper_alternative}]
}
suggestion: {id, lever "rolls|quality|catalyst|runes|tree|replace", slot, title, detail,
             value_u, value_per_div (number|null: null = price unknown, never guessed),
             cost_div (number|null = price unknown), net_cost_div,
             cost_kind "trade|estimate|ninja|assumed|respec|free|unknown", cost_note,
             real_listing (bool: priced by a real, PoB-checked instant-buyout listing),
             trade_url, temporary_step_id,
             fulfils_step_id (int|null: the option is the item of that later step),
             patch_warning, patch,
             gaps [{key, label, closed}],
             delta {u, ehp, hit, dps, target_progress, targets [[label, progress]]}}
```

`delta.ehp`, `hit` and `dps` are relative changes (0.10 = +10%); `dps` is null when the plan has no
damage term. `audit` also works without a fresh run (patch check only, no alternatives).

Check object: `{kind, stat, status, message, value, ...extras}` with `status` one of
`ok | warn | missing | info`. `kind` is one of `res`, `attribute`, `spirit`, `target`, `gap`, `slot`,
`hint`, `socket`, `delta`. Extra keys by kind:
`gap` has `current`, `goal` (numbers; `value` is goal minus current, immune stats are skipped);
`slot` has `current`, `goal` (item names or null);
`socket` has `empty`, `old_runes`;
`delta` has `before`, `after` only when neither side is immune (an immune side gives just `message`).
Other kinds may carry further kind-specific keys; rely on `kind`, `stat`, `status`, `message`, `value`.
The `message` is a short English sentence meant to be read as is.

`stats` keys (PoB names, a key is missing when PoB has no number for it): TotalEHP,
Physical/Fire/Cold/Lightning/ChaosMaximumHitTaken, Life, EnergyShield, Mana, Ward, Armour, Evasion,
PhysicalDamageReduction, BlockChance, EffectiveBlockChance, EffectiveSpellBlockChance,
Fire/Cold/Lightning/ChaosResist, the same with `ResistMax` (maximum) and `ResistOverCap`,
Str, Dex, Int, ReqStr, ReqDex, ReqInt, Spirit, SpiritReserved, SpiritUnreserved, MovementSpeedMod.
`sources` only exists for the four resistances and their `ResistMax`, Str, Dex, Int and Spirit.

## steps.json schema

A JSON list of at most 30 objects. All limits are enforced by the planner; errors name the path
(`steps[1].custom_mods[0] must be 1..200 characters`).

| field        | type            | notes |
|--------------|-----------------|-------|
| `title`      | string, 1..200  | required |
| `kind`       | string          | required: `gear`, `jewel`, `tree`, `gem`, `other` |
| `slot`       | string or null  | PoB slot, needed together with `item_text` to change stats |
| `detail`     | string          | markdown note, default `""` |
| `item_text`  | string or null  | item text (<= 6000 chars); swapped into `slot` for the expectation |
| `custom_mods`| list of strings | extra mod lines, 1..200 chars each, e.g. `"+10% to Cold Resistance"` |
| `trade_url`  | string or null  | link to the trade search |
| `est_cost`   | string or null  | free text, e.g. `"18 div"` |
| `cost_div`   | number or null  | price in divines, 0..100000; used by the advisor's patch check and audit |
| `status`     | string          | `planned` (default), `next`, `bought`, `done`, `skipped` |
| `position`   | integer >= 0    | optional, default: order in the file |

The expectation of step *n* = current build + the swaps and custom mods of all steps up to *n* whose
status is `planned`, `next` or `bought` (`done` and `skipped` stop counting).

```json
[
  {"title": "Nightfall", "kind": "gear", "slot": "Weapon 2",
   "item_text": "Rarity: Unique\nNightfall\n...", "est_cost": "18 div", "status": "next"},
  {"title": "Cold res jewel", "kind": "jewel", "custom_mods": ["+10% to Cold Resistance"]},
  {"title": "Respec Flame Core", "kind": "tree", "detail": "Frees 10% fire res."}
]
```

## Goal panel

The goal panel (on the plan page, for the plan's owner) sets the build your character is heading
towards. Paste a pobb.in link, a raw PoB code, a guide video (YouTube), a pathofexile.com forum
thread, a player page, or text mixing these. The planner reads the page, finds the PoB code and
stores it as the **goal** snapshot; the slot list and checks then compare your build with it.

Which sites are read and which need a paste:

- **Read automatically:** pobb.in links, YouTube watch pages and pathofexile.com forum threads.
  A guide page with several builds lists them; you pick one.
- **Need a paste:** poe.ninja, Maxroll and Mobalytics do not let other sites read their pages.
  The panel shows the link and asks you to copy the PoB code (or pobb.in link) from it and paste
  it below; the pasted code keeps that page as the goal's source link.

Setting a goal costs one evaluation and one import from the same limits as the import form.
"Remove goal build" (in "Edit plan") drops the comparison; the text "What the plan is for" is untouched. No step
recalculation or upgrade check is started: neither uses the goal.

## Upgrade advisor

The advisor takes the current build and tries one change at a time, each evaluated in PoB:
roll a line to its maximum (or minimum, for lines that should be low), quality to 20%, catalysts, runes,
tree nodes (remove a node that only feeds an overcapped resistance, add a nearby notable, or both),
and swapping in items from the trade site (`replace`, instant buyout only). It never writes steps or
candidates; the owner decides (web: "Keep as candidate", "Add as step").

### The page: details, edit mode, goal build

The plan's details, "Update current build" and the goal are at the top. Title, character name, the
text and the overcap warning can only be changed after "Edit plan"; only the plan's owner (and an
admin) gets that button, and the server refuses changes by anyone else. Section "Goal build" shows the whole
goal: gear with pictures and modifiers (marked: you wear it / other mods / you don't wear it), skills
with their supports (missing ones marked), and your tree with the way to the goal's tree (green to take,
red to remove, amber to switch).

### Route to goal, combinations, "You decide"

When the check finds a way to your goal build, the first tab is "Route to goal". It shows how far
the route gets you (Effective HP, armour, energy shield: today and after the route), then the steps
in order. Each step works on top of the ones before. A step lists its parts with their prices,
what it does to your build, and two buttons: "Show details" (the items next to the ones you wear,
the passive tree with the changes, and a before and after table) and "Add to my plan" (for a later
step: "Add steps 1-n to my plan", so the order stays right). Only the owner can add steps.
"Not reached" lists what did not fit, with the reason. A resistance that goes above its cap, and
lightning resistance, are shown without good or bad colours.

A combination (several changes that only work together) lists its parts; "Add as n steps" adds
them in order. Options the calculation cannot judge fairly are not ranked: they sit in the
"You decide" box under every tab, each with the reason. On the passive tree, an attribute node
that is switched to another attribute gets an amber dotted ring and an arrow symbol.

### Support builds: the job first

A plan with a linked carry is a support build. For it the advisor never recommends a change that

- makes the curses weaker or smaller, or leaves more Spirit missing;
- costs the carry more than 1% damage;
- gives up a line of the replaced item that works for the group and that no total shows (allies or
  enemies in your Presence, granted skills, companions, slows, cooldown recovery, exposure, charm slots).

However much EHP it adds. Such a change can only appear under "You decide", with its reason. In the value
scale a support build also gets `0.50 * ln(curse strength'/curse strength) + 0.25 * ln(curse area'/curse area)`.

For every plan, each gear suggestion lists under "You give up" the lines the new item lacks or has lower,
with what each line does for this build (measured by removing it in PoB). Every tree suggestion names the
passives to remove: an export does not say reliably how many points are unspent, so none are assumed.

### Value scale

Every option is compared with the current build by *relative* change, so doubling EHP counts the
same as doubling damage:

```
U = 0.30 * ln(EHP'/EHP) + 0.20 * ln(hit'/hit) + 0.50 * ln(DPS'/DPS) + 0.05 * sum(target progress)
```

`hit` is the weakest of the five maximum hits (so a resistance hole shows up there). `DPS` is the
carry's damage with the support's buffs for a support plan, otherwise the build's own damage; a
support plan without a carry has no damage term. Changes under 0.5% count as 0. If an
option costs damage below that, or makes your curses weaker or smaller, its "loses" list says so
("loses: 0.4% of the carry's damage", "loses: 1.8% curse area"). Curses, also through Blasphemy,
scale with area of effect, not with the Presence radius. Examples that the
tests pin: 2x EHP (about 0.21 plus its max-hit gain) beats a resistance fix worth +10% EHP (about
0.03); 3x carry damage (0.55) beats +10% EHP; and at equal U a free option (tree, already owned)
ranks before a paid one. An option is dropped if it breaks an attribute or spirit requirement that
passes today, a resistance cap that is met today, a met target, or leaves the build with no damage at all
(the build, or for a support plan its carry, deals damage today and the variant would deal none).

- **Best value**: options with U >= 0.005, free ones first, then by U per divine (cost floor 0.02 div),
  then options with an unknown price.
- **Biggest upgrades**: options within the plan budget (any price without a budget), by U.
- **Fix gaps**: per failing check (a missing resistance, a missed target), every stored option that
  helps, cheapest first.

Prices are in divines. A roll on a **unique** is priced by a **real listing**: the cheapest
instant-buyout copy of that unique that is at least as good, fetched and evaluated in PoB like any
other item (so the option is that listing's own measurement, and the text says "real listing").
Rolls on rares, and uniques that cannot be searched, are a Divine Orb *estimate* (expected divines =
1 / chance to roll that high). Market items use the listing's own buyout price. An option whose price
could not be found is **never guessed**: it shows "price unknown", has no value per divine
(`value_per_div: null`) and is listed after all priced options. **Quality and catalyst per-use amounts, and the resale
share below, are assumed values** and the cost note says so; they are not measured from the game.

### Patch check

An option (or an existing plan step) is **temporary** when a later plan step changes the same slot or
jewel socket. Its net cost is `cost * (1 - 0.6)` (RESALE = 0.6, assumed), value per divine uses that
net cost, and the row says "temporary until step N". It gets a **patch warning** when its cost is at
least 25% of the replacing step's cost, listing cheaper options from the same run that close the same
gap. An alternative that closes only part of the gap is marked "partly" (`alternative_partly`). An
option that is the item of the later step itself is not temporary: it shows "fulfils step N".
Example: an 18-div jewel in the same socket as a later 58-div Greater Aegis step. 18 is more
than 25% of 58, and a 5-chaos roll on the helmet closes the same cold gap, so the plan says: save the
18 div. The step audit shows per step its own value per divine and "cheaper alternative found".
Run notes you may see: "partial: budget reached", "partial: <lever> capped" (that lever hit its
evaluation cap) and "partial: trade rate limit reached". A run that a newer one replaced ends as
`interrupted`. A run that is `queued` and not yet taken by a worker is `waiting` (the server runs at most 2
advisor runs at the same time); `planner show` prints "waiting for a free slot (position N)". The run
object has `waiting` (bool) and `queue_position` (1-based number or null). A queued run a worker has
taken shows the normal running line.

Give steps a `cost_div` (steps.json or `planner steps --cost-div`) so the check has prices.

### Carry link

A support build makes no damage itself, so the advisor can score damage only through a carry. With
`planner carry` the carry's PoB build is linked to the plan. For each variant of the support the engine
exports its buffs and curses (PoB's Party tab, "export buffs"), imports them into the carry and
evaluates the carry's full DPS (CombinedDPS when the Full DPS list is empty). Variants that change only defences reuse the base carry damage. On the
fixture carry this turns 374k into 871k damage (the plan header shows "your buffs add +132.8%"). The
carry is evaluated each run; re-link it after changing the carry build. `planner carry --unlink` goes
back to "no damage term".

### Budget

`planner budget <id> 20` limits "Biggest upgrades" and the market sweep to options priced at 20 div or
less. `planner budget <id> none` removes the limit.

## Licence note

The calculation engine is Path of Building Community (PoE2), MIT licence,
<https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2>. Only the `src` and `runtime/lua`
parts are installed (no images), pinned to the commit in `POB_REF`. Copyright remains with the
PathOfBuildingCommunity contributors; their licence text travels with the source in the pob directory.
