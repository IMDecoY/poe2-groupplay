"""Headless Path of Building inside a lupa (LuaJIT) runtime.

Runs ONLY inside the engine's child process: building the runtime changes the working directory
(PoB loads its files relative to ``<pob_dir>/src``) and holds ~0.5 GB. Nothing user-supplied is
ever formatted into Lua source: the Lua helpers below are constants, the build XML is passed as
a function argument, and paths/names reach Lua through globals set from Python.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from pathlib import Path
from typing import Any

from . import xmlswap
from .types import EngineError, EngineInputError, EvalResult

logger = logging.getLogger(__name__)

SHIM_DIR = Path(__file__).parent / "shim"

# mainOutput keys copied into EvalResult.stats (see spec 4.1 "Verified PoB facts")
STAT_KEYS: tuple[str, ...] = (
    "TotalEHP",
    "PhysicalMaximumHitTaken",
    "FireMaximumHitTaken",
    "ColdMaximumHitTaken",
    "LightningMaximumHitTaken",
    "ChaosMaximumHitTaken",
    "Life",
    "EnergyShield",
    "Mana",
    "Ward",
    "Armour",
    "Evasion",
    "PhysicalDamageReduction",
    "BlockChance",
    "EffectiveBlockChance",
    "EffectiveSpellBlockChance",
    "FireResist",
    "ColdResist",
    "LightningResist",
    "ChaosResist",
    "FireResistOverCap",
    "ColdResistOverCap",
    "LightningResistOverCap",
    "ChaosResistOverCap",
    "Str",
    "Dex",
    "Int",
    "ReqStr",
    "ReqDex",
    "ReqInt",
    "Spirit",
    "SpiritReserved",
    "SpiritUnreserved",
    "MovementSpeedMod",
    # damage and support outputs (absent when PoB does not produce them for the main skill)
    "FullDPS",
    "FullDotDPS",
    "CombinedDPS",
    "TotalDPS",
    "CurseEffectMod",
    "AuraEffectMod",
    "EnemyCurseLimit",
    "PresenceRadius",
)
# max resistance is not an output key: max = <X>Resist + Missing<X>Resist
ELEMENTS: tuple[str, ...] = ("Fire", "Cold", "Lightning", "Chaos")
MAX_RES_KEYS: dict[str, str] = {f"{e}ResistMax": e for e in ELEMENTS}
# stats whose modifier sources are listed (modDB:Tabulate "BASE")
SOURCE_STATS: tuple[str, ...] = (
    "FireResist",
    "ColdResist",
    "LightningResist",
    "ChaosResist",
    "FireResistMax",
    "ColdResistMax",
    "LightningResistMax",
    "ChaosResistMax",
    "Str",
    "Dex",
    "Int",
    "Spirit",
)

# Lua is lupa-evaluated source that only ever contains constants.
_LUA_PREAMBLE = r"""
-- keep PoB quiet: nothing may reach the server's stdout
print = function() end
io.write = function() end
local _df = dofile
function dofile(path)
  local f = assert(io.open(path, "rb")); local src = f:read("*a"); f:close()
  if src:sub(1, 1) == "#" then src = "--" .. src end
  local fn = assert(loadstring(src, "@" .. path)); return fn()
end
local _ll = package.loaders or package.searchers
table.insert(_ll, 2, function(name)
  local p = package.searchpath and package.searchpath(name, package.path)
  if not p then
    for t in package.path:gmatch("[^;]+") do
      local c = t:gsub("%?", (name:gsub("%.", "/")))
      local f = io.open(c, "rb")
      if f then f:close(); p = c; break end
    end
  end
  if not p then return nil end
  local f = io.open(p, "rb"); local src = f:read("*a"); f:close()
  if src:sub(1, 1) == "#" then src = "--" .. src end
  return assert(loadstring(src, "@" .. p))
end)
"""

_LUA_HELPERS = r"""
local json = require("dkjson")

-- Load a build; returns an error text or nil. Never raises.
function __p2gp_load(xml)
  launch.promptMsg = nil
  local ok, err = pcall(loadBuildFromXML, xml, "poe2gp")
  if not ok then return tostring(err) end
  if launch.promptMsg then return tostring(launch.promptMsg) end
  if not (build and build.calcsTab and build.calcsTab.mainOutput) then
    return "PoB produced no calculation output"
  end
  return nil
end

local function finite(v)
  return type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge
end

-- "+X% to all Elemental Resistances" is its own stat; it counts towards each element's total
-- (and "all maximum Elemental Resistances" towards each maximum, kept apart from the totals).
local alsoCounts = {
  FireResist = "ElementalResist", ColdResist = "ElementalResist",
  LightningResist = "ElementalResist",
  FireResistMax = "ElementalResistMax", ColdResistMax = "ElementalResistMax",
  LightningResistMax = "ElementalResistMax",
}

-- JSON text: { sources = {stat = {{src, value, name}}}, info = {...}, warnings = {...} }
function __p2gp_collect(statList, itemIds)
  local res = { sources = {}, info = {}, warnings = {}, runes = {}, conditions = {},
                condition_errors = {} }
  local modDB = build.calcsTab.mainEnv and build.calcsTab.mainEnv.player
    and build.calcsTab.mainEnv.player.modDB
  if modDB then
    for _, stat in ipairs(statList) do
      local rows = {}
      local tabs = {}
      for _, name in ipairs({ stat, alsoCounts[stat] }) do
        local ok, tab = pcall(modDB.Tabulate, modDB, "BASE", nil, name)
        if ok and tab then tabs[#tabs + 1] = { tab = tab, elemental = (name ~= stat) } end
      end
      for _, entry in ipairs(tabs) do
        for _, row in ipairs(entry.tab) do
          local v = tonumber(row.value)
          if finite(v) then
            local src = row.mod and row.mod.source and tostring(row.mod.source) or ""
            local nm
            local nid = src:match("^Tree:(%d+)")
            if nid and build.spec and build.spec.nodes[tonumber(nid)] then
              nm = build.spec.nodes[tonumber(nid)].dn
            end
            -- elemental: the row comes from the all-elemental stat, not this element alone
            rows[#rows + 1] = {
              src = src, value = v, name = nm, elemental = entry.elemental or nil,
            }
          end
        end
      end
      res.sources[stat] = rows
    end
  end
  -- strength and area of the build's own curses (the weakest one counts); no PoB output has them
  local curseMin = {}
  for _, skill in ipairs(modDB and build.calcsTab.mainEnv.player.activeSkillList or {}) do
    for _, buff in ipairs(skill.buffList or {}) do
      if buff.type == "Curse" and skill.skillModList then
        local list, cfg = skill.skillModList, skill.skillCfg
        local function total(name)
          return (1 + list:Sum("INC", cfg, name) / 100) * list:More(cfg, name)
        end
        for key, v in pairs({ CurseMagnitudeMod = total("CurseEffect") * total("Magnitude"),
                              CurseAreaMod = total("AreaOfEffect") }) do
          if finite(v) and (not curseMin[key] or v < curseMin[key]) then curseMin[key] = v end
        end
      end
    end
  end
  res.curses = curseMin
  local info = res.info
  info.class = build.spec and build.spec.curClassName
  info.ascendancy = build.spec and build.spec.curAscendClassName
  info.level = build.characterLevel
  info.tree_version = build.spec and build.spec.treeVersion
  local okSkill, skill = pcall(function()
    return build.calcsTab.mainEnv.player.mainSkill.activeEffect.grantedEffect.name
  end)
  if okSkill then info.main_skill = skill end
  for _, id in ipairs(itemIds) do
    local item = build.itemsTab.items[id]
    if not item then
      res.warnings[#res.warnings + 1] = "item " .. tostring(id) .. " was not loaded by PoB"
    else
      -- rune lines as PoB built them (an item given as "Rune: <name>" has none in its text)
      local runes = {}
      for _, modLine in ipairs(item.runeModLines or {}) do
        if modLine.line and not modLine.disabled then runes[#runes + 1] = tostring(modLine.line) end
      end
      res.runes[tostring(id)] = runes
      -- lines that only work under a condition (see __p2gp_item_conditions in p2gp_ops.lua)
      -- a failure here must never fail the calculation: no conditions, and the error is logged
      local okCond, rows = pcall(__p2gp_item_conditions, item)
      res.conditions[tostring(id)] = okCond and rows or {}
      if not okCond then res.condition_errors[tostring(id)] = tostring(rows) end
      for _, listName in ipairs({"enchantModLines", "runeModLines", "implicitModLines",
                                 "explicitModLines"}) do
        for _, modLine in ipairs(item[listName] or {}) do
          -- "Bonded:" rune lines are display text PoB itself cannot parse
          local bonded = modLine.rune and tostring(modLine.line):match("^Bonded")
          if modLine.extra and not modLine.disabled and not bonded then
            res.warnings[#res.warnings + 1] = tostring(item.name) .. ": PoB did not understand '"
              .. tostring(modLine.extra) .. "'"
          end
        end
      end
    end
  end
  return json.encode(res)
end
"""


def _num(value: Any) -> float | None:
    """A PoB number as float; None for inf/nan and anything that is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _as_dict(value: Any) -> dict:
    """dkjson writes an empty Lua table as [] -- accept that as an empty dict."""
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _condition_rows(rows: Any) -> list[dict]:
    """Conditional item lines as plain data: {line, kind, range, config_var, conditions: [{type,
    var, actor?, neg?, any?, config_var?}]}."""
    out: list[dict] = []
    for row in _as_list(rows):
        if not isinstance(row, dict) or not row.get("line"):
            continue
        conditions = [
            {k: (_clean(v) if isinstance(v, str) else v) for k, v in c.items()}
            for c in _as_list(row.get("conditions"))
            if isinstance(c, dict)
        ]
        item: dict[str, Any] = {
            "line": _clean(str(row["line"])),
            "kind": str(row.get("kind") or ""),
            "range": _num(row.get("range")),
            "conditions": conditions,
        }
        if row.get("config_var"):
            item["config_var"] = str(row["config_var"])
        out.append(item)
    return out


# op name (as sent over the pipe) -> PobRuntime method
OPS: dict[str, str] = {
    "evaluate": "op_evaluate",
    "tree_info": "op_tree_info",
    "rune_catalog": "op_rune_catalog",
    "rune_names": "op_rune_names",
    "export_buffs": "op_export_buffs",
    "trade_weights": "op_trade_weights",
    "item_texts_from_trade": "op_item_texts_from_trade",
    "config_options": "op_config_options",
    "conditional_lines": "op_conditional_lines",
    "condition_sources": "op_condition_sources",
}


def _clean(text: str) -> str:
    """Drop PoB colour codes (^7, ^xRRGGBB)."""
    return re.sub(r"\^(x[0-9A-Fa-f]{6}|\d)", "", text)


class PobRuntime:
    """A warm PoB. One per process; not thread-safe; construct only in the child process."""

    def __init__(self, pob_dir: Path, shim_dir: Path = SHIM_DIR) -> None:
        from lupa import luajit21 as lupa  # imported here: only the child needs it

        # absolute: package.path is built from it and the process then chdir()s into src/
        pob_dir = Path(pob_dir).resolve()
        src = pob_dir / "src"
        runtime = pob_dir / "runtime" / "lua"
        shim_dir = Path(shim_dir).resolve()
        if not (src / "HeadlessWrapper.lua").is_file():
            raise EngineError(f"no PoB source in {pob_dir}")
        self._lua = lupa.LuaRuntime(unpack_returned_tuples=True)
        lua = self._lua
        g = lua.globals()
        g["__p2gp_path"] = ";".join(
            (
                f"{src}/?.lua",
                f"{runtime}/?.lua",
                f"{runtime}/?/init.lua",
                f"{shim_dir}/?.lua",
            )
        )
        os.chdir(src)  # PoB opens its files relative to src/ (child process only)
        lua.execute("package.path = __p2gp_path .. ';' .. package.path; arg = {}")
        lua.execute(_LUA_PREAMBLE)
        try:
            lua.execute('dofile("HeadlessWrapper.lua")')
            if g["build"] is None:
                prompt = g["launch"]["promptMsg"] if g["launch"] is not None else None
                raise EngineError(f"PoB failed to start: {_clean(str(prompt or 'no build mode'))}")
            lua.execute(_LUA_HELPERS)
            lua.execute((shim_dir / "p2gp_ops.lua").read_text(encoding="utf-8"))
        except lupa.LuaError as exc:
            raise EngineError(f"PoB failed to start: {_clean(str(exc))[:300]}") from exc
        self._lupa = lupa
        logger.debug("PoB runtime ready (%s)", pob_dir)

    # -- generic op plumbing --------------------------------------------------------------

    def call(self, op: str, **kwargs: Any) -> Any:
        """Run one named op (see ``OPS``); the result is plain picklable data."""
        if op not in OPS:
            raise EngineError(f"unknown PoB op {op!r}")
        try:
            return getattr(self, OPS[op])(**kwargs)
        except self._lupa.LuaError as exc:
            raise EngineError(f"PoB error: {_clean(str(exc))[:300]}") from exc
        finally:
            # PoB keeps lots of garbage per loaded build; without this the child grows ~10 MB
            # per evaluation. (Constant Lua source.)
            self._lua.execute('collectgarbage("collect")')

    def _load(self, xml: str) -> None:
        err = self._lua.globals()["__p2gp_load"](xml)
        if err:
            raise EngineError(f"PoB could not calculate the build: {_clean(str(err))[:300]}")

    def _json(self, fn: str, *args: Any) -> dict:
        """Call a ``__p2gp_*`` helper that returns JSON; turns its error forms into exceptions."""
        try:
            raw = self._lua.globals()[fn](*args)
        except UnicodeDecodeError as exc:
            # e.g. a lone surrogate escape in user JSON decodes to invalid UTF-8 inside PoB
            raise EngineInputError("the input contains text that is not valid UTF-8") from exc
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict):
            data = {}
        if "input_error" in data:
            raise EngineInputError(_clean(str(data["input_error"]))[:300])
        if "error" in data:
            raise EngineError(_clean(str(data["error"]))[:300])
        return data

    # -- ops ---------------------------------------------------------------------------------

    def op_tree_info(self, xml: str, max_points: int = 6) -> dict:
        self._load(xml)
        return self._json("__p2gp_tree_info", int(max_points))

    def op_rune_catalog(self, xml: str, slot: str) -> dict:
        self._load(xml)
        return self._json("__p2gp_rune_catalog", slot)

    def op_rune_names(self) -> list[str]:
        return [str(n) for n in _as_list(self._json("__p2gp_rune_names").get("names"))]

    def op_config_options(self) -> list[dict]:
        """Every Configuration-tab option: var, type, label, default (bool), conditions (the
        ``Condition:`` flags its check box sets; ``enemy:`` prefix for enemy ones)."""
        rows = _as_list(self._json("__p2gp_config_options").get("options"))
        return [
            {
                "var": str(r["var"]),
                "type": str(r.get("type") or ""),
                "label": _clean(str(r.get("label") or r["var"])),
                "default": bool(r.get("default")),
                "conditions": [str(c) for c in _as_list(r.get("conditions"))],
            }
            for r in rows
            if isinstance(r, dict) and r.get("var")
        ]

    def op_conditional_lines(self, xml: str, slots: list[str]) -> dict[str, list[dict]]:
        self._load(xml)
        data = self._json("__p2gp_conditional_lines", json.dumps(list(slots)))
        return {
            str(slot): _condition_rows(rows) for slot, rows in _as_dict(data.get("slots")).items()
        }

    def op_condition_sources(self, xml: str) -> dict[str, list[dict]]:
        self._load(xml)
        data = self._json("__p2gp_condition_sources")
        return {
            str(var): [
                {k: _clean(str(v)) for k, v in row.items() if v is not None}
                for row in _as_list(rows)
                if isinstance(row, dict)
            ]
            for var, rows in data.items()
        }

    def op_export_buffs(self, xml: str, tree: dict | None = None) -> str:
        self._load(xml)
        if tree:
            self._json("__p2gp_apply_tree", json.dumps(tree))
        return str(self._json("__p2gp_export_buffs")["xml"])

    def op_trade_weights(self, xml: str, slot: str, stat_weights: list[dict]) -> dict:
        self._load(xml)
        return self._json("__p2gp_trade_weights", slot, json.dumps(stat_weights))

    def op_item_texts_from_trade(self, fetch_json: str) -> list[dict]:
        data = self._json("__p2gp_item_texts_from_trade", fetch_json)
        return [dict(i) for i in _as_list(data.get("items"))]

    def op_evaluate(
        self,
        xml: str,
        new_item_ids: list[int] | None = None,
        tree: dict | None = None,
        curse_shim: bool = False,
    ) -> EvalResult:
        return self.evaluate(xml, new_item_ids, tree, curse_shim)

    def evaluate(
        self,
        xml: str,
        new_item_ids: list[int] | None = None,
        tree: dict | None = None,
        curse_shim: bool = False,
    ) -> EvalResult:
        """Calculate a (swapped) build XML. ``new_item_ids``: items to check for parse warnings.

        ``tree`` = {"alloc": [node ids], "dealloc": [node ids]} edits the passive tree after the
        load (the XML itself is untouched); the result's ``info["tree_delta"]`` says what changed.

        ``curse_shim`` (the build plays a carry with imported party buffs): the carry applies the
        curses it applies alone plus every imported non-mark curse of a different name, as in the
        game (``__p2gp_curse_shim``). ``stats["EnemyCurseLimit"]`` stays the carry's own limit and
        ``info["curse_shim"]`` reports {own_limit, added, imported, applied, disabled, unmanaged,
        dropped}. With ``unmanaged`` curses (surplus own curses that cannot be switched off) the
        limit stays, only as many imported curses as there are free slots are kept (first by
        name), and ``warnings`` says so.
        """
        g = self._lua.globals()
        tree_delta: dict | None = None
        shim: dict | None = None
        try:
            err = g["__p2gp_load"](xml)
            if err:
                raise EngineError(f"PoB could not calculate the build: {_clean(str(err))[:300]}")
            if tree:
                delta = self._json("__p2gp_apply_tree", json.dumps(tree))
                tree_delta = {
                    "added": [int(i) for i in _as_list(delta.get("added"))],
                    "removed": [int(i) for i in _as_list(delta.get("removed"))],
                    "points_delta": int(delta.get("points_delta", 0)),
                }
            if curse_shim:
                shim = self._json("__p2gp_curse_shim")
            out = g.build.calcsTab.mainOutput
            stats: dict[str, float | None] = {}
            for key in STAT_KEYS:
                value = out[key]
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    stats[key] = _num(value)
            if shim is not None:
                stats["EnemyCurseLimit"] = float(shim.get("own_limit", 0))  # not the inflated one
            dps = _num(stats.get("FullDPS")) or _num(stats.get("CombinedDPS"))
            if dps is not None:
                stats["DamageDPS"] = dps  # PoB leaves FullDPS at 0 when no skill is in the list
            for key, element in MAX_RES_KEYS.items():
                resist, missing = out[f"{element}Resist"], out[f"Missing{element}Resist"]
                if _num(resist) is not None and _num(missing) is not None:
                    stats[key] = float(resist) + float(missing)
            ids = self._lua.table_from([int(i) for i in (new_item_ids or [])])
            wanted = self._lua.table_from(list(SOURCE_STATS))
            extra = json.loads(g["__p2gp_collect"](wanted, ids))
            if not isinstance(extra, dict):
                extra = {}
            for key, value in _as_dict(extra.get("curses")).items():
                if (number := _num(value)) is not None:
                    stats[str(key)] = number
        except self._lupa.LuaError as exc:
            raise EngineError(f"PoB error: {_clean(str(exc))[:300]}") from exc
        slot_of, names, sockets = xmlswap.summarize(xml)  # one parse of the XML
        conditions: list[dict] = []
        for item_id, err in _as_dict(extra.get("condition_errors")).items():
            logger.warning(
                "could not list conditional lines of item %s: %s", item_id, _clean(str(err))
            )
        for item_id, rows in _as_dict(extra.get("conditions")).items():
            for row in _condition_rows(rows):
                conditions.append({"slot": slot_of.get(item_id, ""), **row})
        for item_id, lines in _as_dict(extra.get("runes")).items():
            slot = slot_of.get(item_id)
            if slot in sockets and _as_list(lines) and not sockets[slot]["runes"]:
                sockets[slot]["runes"] = [_clean(str(ln)) for ln in lines]
        info: dict[str, Any] = {
            k: str(v) for k, v in _as_dict(extra.get("info")).items() if v is not None
        }
        if tree_delta is not None:
            info["tree_delta"] = tree_delta
        if shim is not None:
            info["curse_shim"] = {
                "own_limit": int(shim.get("own_limit", 0)),
                "added": int(shim.get("added", 0)),
                **{
                    k: sorted(str(n) for n in _as_list(shim.get(k)))
                    for k in ("imported", "applied", "disabled", "unmanaged", "dropped")
                },
            }
        warnings = [_clean(str(w)) for w in _as_list(extra.get("warnings"))]
        if shim is not None and _as_list(shim.get("unmanaged")):
            warnings.append(CURSE_SHIM_WARNING)
        return EvalResult(
            stats=stats,
            sources=_labelled(_as_dict(extra.get("sources")), slot_of),
            slots=names,
            sockets=sockets,
            info=info,
            warnings=warnings,
            conditions=conditions,
        )


CURSE_SHIM_WARNING = (
    "carry has item- or tree-granted curses beyond its curse limit; "
    "damage with buffs may vary between runs"
)
ELEMENTAL_SUFFIX = " (all elemental)"


def source_label(
    src: str, name: str | None, slot_of: dict[str, str], elemental: bool = False
) -> str:
    """Human label of a PoB mod source string ("Item:3:Name", "Tree:61559", "Base", ...).

    ``elemental``: the row is "+X% to all Elemental Resistances" merged into one element's
    list; it gets the suffix `` (all elemental)`` after the usual label.
    """
    label = _source_label(src, name, slot_of)
    return label + ELEMENTAL_SUFFIX if elemental else label


def _source_label(src: str, name: str | None, slot_of: dict[str, str]) -> str:
    kind, _, rest = src.partition(":")
    if kind == "Item":
        item_id, _, item_name = rest.partition(":")
        short = _clean(item_name).split(",")[0].strip() or f"item {item_id}"
        slot = slot_of.get(item_id)
        if slot and slot.startswith("Jewel "):
            return f"Jewel: {short}"
        return f"Item: {short} ({slot})" if slot else f"Item: {short}"
    if kind == "Tree":
        return f"Tree: {_clean(name) if name else rest}"
    if kind == "Skill":
        return f"Skill: {rest}"
    if kind == "Base":
        return "Base"
    if kind in ("Custom", "Config"):
        return "Config/Custom"
    return _clean(src) or "Other"


def _labelled(raw: dict, slot_of: dict[str, str]) -> dict[str, list[tuple[str, float]]]:
    out: dict[str, list[tuple[str, float]]] = {}
    for stat, rows in raw.items():
        labelled = [
            (
                source_label(
                    str(r.get("src", "")), r.get("name"), slot_of, bool(r.get("elemental"))
                ),
                float(r["value"]),
            )
            for r in _as_list(rows)
            if isinstance(r, dict) and _num(r.get("value")) is not None
        ]
        if labelled:
            out[stat] = labelled
    return out
