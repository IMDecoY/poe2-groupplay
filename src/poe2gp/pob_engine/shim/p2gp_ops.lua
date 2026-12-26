-- poe2gp: Lua helpers for the headless PoB child process (constants only: no user text is ever
-- spliced into this file; build XML and JSON arrive as function arguments).
--
-- Every helper returns a JSON string (or nil / plain string where noted). Errors caused by bad
-- input are returned as {"input_error": "..."} so the Python side can raise EngineInputError.
local json = require("dkjson")
local t_insert = table.insert

local function inputError(msg)
  return json.encode({ input_error = msg })
end

local function finite(v)
  return type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge
end

-- recalculate the loaded build after we changed it (same as PoB's main loop would)
local function recalc()
  launch.promptMsg = nil
  build.buildFlag = true
  local ok, err = pcall(runCallback, "OnFrame")
  if not ok then return tostring(err) end
  if launch.promptMsg then return tostring(launch.promptMsg) end
  if not (build.calcsTab and build.calcsTab.mainOutput) then
    return "PoB produced no calculation output"
  end
  return nil
end

local function sortedKeys(set)
  local keys = {}
  for k in pairs(set) do keys[#keys + 1] = k end
  table.sort(keys)
  return keys
end

local function nodeBlocked(node)
  return node.ascendancyName ~= nil or node.type == "ClassStart" or node.type == "AscendClassStart"
end

-- Apply {alloc = {ids}, dealloc = {ids}} to the loaded build and recalculate.
-- Returns a JSON string: {added, removed, points_delta} | {input_error} | {error}.
function __p2gp_apply_tree(treeJson)
  local tree = json.decode(treeJson) or {}
  local spec = build.spec
  local nodes = spec.nodes
  local before = {}
  for id in pairs(spec.allocNodes) do before[id] = true end
  local usedBefore = spec:CountAllocNodes()

  local dealloc, deallocSet = tree.dealloc or {}, {}
  for _, id in ipairs(dealloc) do deallocSet[id] = true end
  -- validate everything first, so a refusal changes nothing
  for _, id in ipairs(dealloc) do
    local node = nodes[id]
    if not node then return inputError("unknown passive node " .. tostring(id)) end
    if nodeBlocked(node) then
      return inputError("passive node " .. tostring(id) .. " (ascendancy / class start) cannot be removed")
    end
    if not node.alloc then return inputError("passive node " .. tostring(id) .. " is not allocated") end
    for _, dep in ipairs(node.depends) do
      if not deallocSet[dep.id] then
        return inputError("removing node " .. tostring(id) .. " would also remove node "
          .. tostring(dep.id) .. " (" .. tostring(dep.dn) .. ")")
      end
    end
  end
  local alloc = tree.alloc or {}
  for _, id in ipairs(alloc) do
    local node = nodes[id]
    if not node then return inputError("unknown passive node " .. tostring(id)) end
    if nodeBlocked(node) then
      return inputError("passive node " .. tostring(id) .. " (ascendancy / class start) cannot be allocated")
    end
  end
  for _, id in ipairs(dealloc) do
    local node = nodes[id]
    if node.alloc then spec:DeallocNode(node) end
  end
  -- the per-node check above uses pre-removal dependencies; two nodes on opposite arcs of a loop
  -- can still orphan a third one together: verify what was actually removed
  for id in pairs(before) do
    if not spec.allocNodes[id] and not deallocSet[id] then
      local gone = nodes[id]
      return inputError("removing these nodes would also remove node " .. tostring(id)
        .. " (" .. tostring(gone and gone.dn) .. ")")
    end
  end
  for _, id in ipairs(alloc) do
    local node = nodes[id]
    if not node.alloc then
      if not node.path then
        return inputError("passive node " .. tostring(id) .. " cannot be reached from the allocated tree")
      end
      spec:AllocNode(node)
    end
  end
  local err = recalc()
  if err then return json.encode({ error = err }) end
  local added, removed = {}, {}
  for id in pairs(spec.allocNodes) do
    if not before[id] then added[#added + 1] = id end
  end
  for id in pairs(before) do
    if not spec.allocNodes[id] then removed[#removed + 1] = id end
  end
  table.sort(added)
  table.sort(removed)
  local usedAfter = spec:CountAllocNodes()
  return json.encode({
    added = added, removed = removed, points_delta = usedAfter - usedBefore,
  })
end

local function nodeInfo(node)
  return {
    id = node.id, name = node.dn, type = node.type, stats = node.sd or {},
    ascendancy = node.ascendancyName,
    -- quest rewards (Act 4 tattoos, Clan Relics, Karui Lesson...): free, unconnected, choice
    -- nodes; removing one frees no passive point
    free = (node.isFreeAllocate or node.isQuestReward) and true or nil,
  }
end

-- Passive points spent, and how many a character of this level has. PoB's own header shows the
-- level 100 maximum, which made every lower character look as if it had unspent points. In 1.0 a
-- fully spent character has level + 24 of them (levels 89, 94 and 95 checked); before the quests
-- are done it has the quest points PoB lists for its level. A weapon set point is spent once per
-- set but costs only one.
local function passivePoints()
  local used, asc, _, _, ws1, ws2, ws3 = build.spec:CountAllocNodes()
  local shared = ws1 + ws2 + ws3 - math.max(ws1, ws2, ws3)
  local level, quest = build.characterLevel or 1, 0
  for _, act in ipairs(build.acts or {}) do
    if level >= act.level then quest = act.questPoints end
  end
  return used - shared, level + quest + (build.calcsTab.mainOutput.ExtraPoints or 0), asc
end

-- Passive tree facts: points, allocated nodes, reachable notables/keystones/sockets.
function __p2gp_tree_info(maxPoints)
  local spec = build.spec
  local used, budget, asc = passivePoints()
  local res = {
    points_used = used,
    points_budget = budget,
    ascendancy_used = asc,
    ascendancy_budget = 8,
    allocated = {},
    candidates = {},
  }
  for _, node in pairs(spec.allocNodes) do
    if node.type ~= "ClassStart" and node.type ~= "AscendClassStart" then
      local info = nodeInfo(node)
      info.depends = #node.depends
      t_insert(res.allocated, info)
    end
  end
  for _, node in pairs(spec.nodes) do
    if not node.alloc and node.path and not node.ascendancyName and not node.isOnlyWeaponSet
        and (node.type == "Notable" or node.type == "Keystone" or node.type == "Socket")
        and #node.path <= maxPoints then
      local info = nodeInfo(node)
      info.path = {}
      for _, p in ipairs(node.path) do t_insert(info.path, p.id) end
      info.path_length = #node.path
      t_insert(res.candidates, info)
    end
  end
  return json.encode(res)
end

-- Runes, soul cores and idols that fit the item in a slot.
function __p2gp_rune_catalog(slotName)
  local slot = build.itemsTab.slots[slotName]
  if not slot then return inputError("unknown slot " .. tostring(slotName)) end
  local item = build.itemsTab.items[slot.selItemId]
  if not item or not item.base then return inputError("slot " .. slotName .. " has no item") end
  local baseType, specificType = item:GetSocketedAugmentTypes()
  local out = {}
  for runeName, runeMods in pairs(data.itemMods.Runes) do
    local row
    local function take(slotMod)
      row = row or { name = runeName, type = slotMod.type, level_req = slotMod.levelReq or 0,
                     stats = {}, bonded = {} }
      row.limit = row.limit or slotMod.limit
      row.can_socket_in_unique = slotMod.canSocketInUniqueItems
      row.can_socket_in_corrupted = slotMod.canSocketInCorruptedSanctified
      for _, line in ipairs(slotMod) do t_insert(row.stats, line) end
      for _, line in ipairs(slotMod.bonded or {}) do t_insert(row.bonded, line) end
    end
    for slotType, slotMod in pairs(runeMods) do
      if slotType == baseType or slotType == specificType
          or (slotMod.type == "SoulCore" and item.socketedSoulCoreTypes[slotType]) then
        take(slotMod)
      end
    end
    if row then t_insert(out, row) end
  end
  table.sort(out, function(a, b) return a.name < b.name end)
  return json.encode({ item_type = item.type, base_type = baseType, specific_type = specificType,
                       runes = out })
end

-- Every rune / soul core / idol name PoB knows (Item.lua rebuilds rune lines only for these).
function __p2gp_rune_names()
  local names = {}
  for runeName in pairs(data.itemMods.Runes) do names[#names + 1] = runeName end
  table.sort(names)
  return json.encode({ names = names })
end

local function escapeXml(text)
  return (tostring(text):gsub("[&<>\"]", { ["&"] = "&amp;", ["<"] = "&lt;", [">"] = "&gt;",
                                           ['"'] = "&quot;" }))
end

-- Buffs this build exports to a party member (Aura, Curse, ..., PartyMemberStats), as the XML
-- PoB's Party tab imports.
function __p2gp_export_buffs()
  build.partyTab.enableExportBuffs = true
  local err = recalc()
  if err then return json.encode({ error = err }) end
  local node = { elem = "Party" }
  build.partyTab:Save(node)
  local parts = { "<PathOfBuilding2><Party>" }
  for _, child in ipairs(node) do
    if child.elem == "ExportedBuffs" and child[1] and child[1] ~= "" then
      parts[#parts + 1] = '<ExportedBuffs name="' .. escapeXml(child.attrib.name) .. '">'
        .. escapeXml(child[1]) .. "</ExportedBuffs>"
    end
  end
  parts[#parts + 1] = "</Party></PathOfBuilding2>"
  return json.encode({ xml = table.concat(parts) })
end

-- Weighted trade query for one slot, driven by PoB's own TradeQueryGenerator (no HTTP: the
-- generator only reads Data/QueryMods.lua and Data/TradeSiteStats.lua).
function __p2gp_trade_weights(slotName, weightsJson)
  local slot = build.itemsTab.slots[slotName]
  if not slot then return inputError("unknown slot " .. tostring(slotName)) end
  local weights = json.decode(weightsJson) or {}
  local base = build.calcsTab.mainOutput
  local statWeights = {}
  for _, w in ipairs(weights) do
    local stat = w.stat
    if stat == "DamageDPS" then
      stat = (base.FullDPS or 0) > 0 and "FullDPS" or "CombinedDPS"
    end
    t_insert(statWeights, { stat = stat, label = stat, weightMult = w.weight })
  end
  local gen = new("TradeQueryGenerator"):TradeQueryGenerator({ itemsTab = build.itemsTab })
  gen.tradeTypeIndex = 1 -- "securable": instant buyout only
  local result
  gen.requesterCallback = function(_, queryTable, err) result = { query = queryTable, err = err } end
  gen.requesterContext = {}
  local options = {
    statWeights = statWeights, includeCorrupted = false, includeMirrored = false,
    includeRunes = false, jewelType = "Base",
  }
  if slotName:find("Jewel") then
    gen.lastJewelType = 1
  end
  gen:StartQuery(slot, options)
  if not gen.calcContext or not gen.calcContext.co then
    return inputError("slot " .. slotName .. " is not supported for weighted trade queries")
  end
  -- PoB's OnFrame swallows errors raised inside the coroutine; run it ourselves
  while gen.calcContext.co do
    local ok, err = coroutine.resume(gen.calcContext.co, gen)
    if not ok then
      main:ClosePopup()
      return json.encode({ error = "trade weight generation failed: " .. tostring(err) })
    end
    if coroutine.status(gen.calcContext.co) == "dead" then
      gen.calcContext.co = nil
      gen:FinishQuery()
    end
  end
  if not result or result.err then
    return json.encode({ error = tostring(result and result.err or "no query generated") })
  end
  local weightsOut = {}
  for _, m in ipairs(gen.modWeights) do
    t_insert(weightsOut, { id = m.tradeModId, weight = m.weight, mean_stat_diff = m.meanStatDiff,
                           invert = m.invert or false })
  end
  local q = result.query
  return json.encode({ query_stats = q.stats, weights = weightsOut, base_filters = q.filters,
                       status = q.status and q.status.option, stats_used = statWeights })
end

-- PoB's own trade listing -> item text conversion (TradeQueryRequests:FetchResultBlock), fed
-- with the listing JSON instead of an HTTP response.
function __p2gp_item_texts_from_trade(fetchJson)
  local requests = new("TradeQueryRequests"):TradeQueryRequests({})
  local items, errMsg
  requests:FetchResultBlock("http://invalid.invalid/", function(result, err)
    items, errMsg = result, err
  end)
  local queued = table.remove(requests.requestQueue["fetch"], 1)
  local ok, err = pcall(queued.callback, fetchJson)
  -- an error inside PoB's conversion means the listing is malformed: not an engine failure
  if not ok then return inputError("PoB could not convert the trade listing: " .. tostring(err)) end
  if errMsg or not items then return inputError(tostring(errMsg or "no items")) end
  local out = {}
  for _, it in ipairs(items) do
    t_insert(out, { text = it.item_string, id = it.id, amount = it.amount, currency = it.currency })
  end
  return json.encode({ items = out })
end

-- Curse slots for a carry that receives a support's exported curses (see ``xmlswap`` docs).
-- In the game every player applies his own curses up to his own limit, so the carry must apply
-- exactly the curses it applies alone plus every imported non-mark curse whose name it does not
-- already apply. PoB gives allies priority 0 and the carry's own limit, and keeps one of several
-- ally curses in hash order (differs per process). Fix: raise the limit by the number of imported
-- curses that would not fit, and disable the carry's own surplus curse gems (they would
-- otherwise take the new slots). Returns JSON.
function __p2gp_curse_shim()
  local env = build.calcsTab.mainEnv
  local limit = build.calcsTab.mainOutput.EnemyCurseLimit or 0
  local report = { own_limit = limit, added = 0, imported = {}, applied = {}, disabled = {},
                   unmanaged = {}, dropped = {} }
  local party = env.partyMembers and env.partyMembers["Curse"]
  local source = party and party["Curse"] or {}
  local imported = {}
  for name, curse in pairs(source) do
    if not curse.isMark then imported[#imported + 1] = name end
  end
  table.sort(imported)
  report.imported = imported
  local applied, slotted = {}, 0
  for _, curse in ipairs(env.curseSlots or {}) do
    if (curse.priority or 0) > 0 then
      applied[curse.name] = true
      report.applied[#report.applied + 1] = curse.name
      if not curse.isMark and not curse.ignoreCurseLimit then slotted = slotted + 1 end
    end
  end
  table.sort(report.applied)
  local need = 0
  for _, name in ipairs(imported) do
    if not applied[name] then need = need + 1 end
  end
  local extra = math.min(math.max(0, need - (limit - slotted)), 10)
  if extra == 0 then return json.encode(report) end
  -- the carry's own curses that do not fit its limit alone must stay off
  local selfAuras = env.player.modDB:Flag(nil, "SelfAurasOnlyAffectYou")
  local spares, seen = {}, {}
  for _, skill in ipairs(env.player.activeSkillList or {}) do
    for _, buff in ipairs(skill.buffList or {}) do
      if (buff.type == "Curse" or buff.type == "CurseBuff") and not applied[buff.name]
         and not skill.skillTypes[SkillType.Mark]
         and not (selfAuras and skill.skillTypes[SkillType.Aura]) then
        local group = skill.socketGroup
        local inst = skill.activeEffect and skill.activeEffect.srcInstance
        -- the main skill's gem (and item / tree granted skills) cannot be switched off without
        -- also removing its other effects
        if inst and group and not group.source and skill ~= env.player.mainSkill then
          if not seen[inst] then seen[inst] = true; spares[#spares + 1] = { inst = inst, name = buff.name } end
        else
          report.unmanaged[#report.unmanaged + 1] = buff.name
        end
      end
    end
  end
  if #report.unmanaged > 0 then
    -- A surplus curse that cannot be switched off keeps the limit as it is (a bigger one would
    -- let it in). The imported curses then compete for the free slots in PoB's hash order, which
    -- differs between processes: keep only as many as fit, the first ones by name.
    local free = math.max(limit - slotted, 0)
    local actor = build.partyTab.actor["Curse"] and build.partyTab.actor["Curse"]["Curse"]
    if actor then
      local kept = 0
      for _, name in ipairs(imported) do
        if not applied[name] then
          kept = kept + 1
          if kept > free then
            actor[name] = nil
            report.dropped[#report.dropped + 1] = name
          end
        end
      end
    end
    if #report.dropped > 0 then
      local err = recalc()
      if err then return json.encode({ error = err }) end
    end
    return json.encode(report)
  end
  for _, spare in ipairs(spares) do
    spare.inst.enabled = false
    report.disabled[#report.disabled + 1] = spare.name
  end
  table.sort(report.disabled)
  local cfg = build.configTab
  local set = cfg.configSets[cfg.activeConfigSetId]
  set.customModsList[#set.customModsList + 1] = {
    title = "poe2gp curse slots", enabled = true,
    text = string.rep("You can apply an additional curse\n", extra),
  }
  cfg:BuildModList()
  local err = recalc()
  if err then return json.encode({ error = err }) end
  report.added = extra
  return json.encode(report)
end

-- ---------------------------------------------------------------------------------------------
-- Conditions: which item lines only work under a condition, and which config option sets it.
-- (docs/research-2026-12-23-tags-conditions.md)
-- ---------------------------------------------------------------------------------------------

local configCache -- {options = {...}, byCondition = {Name = var, ["enemy:Name"] = var}}

-- Every Configuration-tab option with the conditions its check box sets. A check box is applied
-- to scratch mod lists, so the answer comes from PoB's own `apply` functions.
local function configCatalog()
  if configCache then return configCache end
  local varList = require("Modules.ConfigOptions")
  local options, byCondition = {}, {}
  for _, varData in ipairs(varList) do
    if varData.var then
      local row = {
        var = varData.var, type = varData.type, label = varData.label and tostring(varData.label) or varData.var,
        default = varData.defaultState and true or false, conditions = {},
      }
      if varData.type == "check" and varData.apply then
        local modList = new("ModList"):ModList()
        local enemyList = new("ModList"):ModList()
        if pcall(varData.apply, true, modList, enemyList, build) then
          for _, entry in ipairs({ { modList, "" }, { enemyList, "enemy:" } }) do
            for _, mod in ipairs(entry[1]) do
              local name = type(mod.name) == "string" and mod.name:match("^Condition:(.+)$")
              if name and mod.type == "FLAG" then
                local key = entry[2] .. name
                t_insert(row.conditions, key)
                byCondition[key] = byCondition[key] or varData.var
              end
            end
          end
        end
      end
      t_insert(options, row)
    end
  end
  configCache = { options = options, byCondition = byCondition }
  return configCache
end

function __p2gp_config_options()
  return json.encode({ options = configCatalog().options })
end

-- Condition rows of one mod (its own tags, and those of the mod an ExtraAura / MinionModifier
-- wraps: the outer tags carry the "while ..." of the line).
local function collectTags(mod, rows, seen, depth)
  for _, tag in ipairs(mod) do
    if tag.type == "Condition" or tag.type == "ActorCondition" then
      local vars = tag.varList or { tag.var }
      for _, var in ipairs(vars) do
        local key = table.concat({ tag.type, tostring(tag.actor), tostring(var), tostring(tag.neg),
                                   tag.varList and "any" or "" }, "|")
        if not seen[key] then
          seen[key] = true
          t_insert(rows, { type = tag.type, var = var, actor = tag.actor, neg = tag.neg or nil,
                           any = tag.varList and true or nil })
        end
      end
    end
  end
  if depth < 3 and type(mod.value) == "table" and type(mod.value.mod) == "table" then
    collectTags(mod.value.mod, rows, seen, depth + 1)
  end
end

local LINE_LISTS = { "enchantModLines", "runeModLines", "implicitModLines", "explicitModLines" }

-- Item lines that carry a Condition / ActorCondition tag: [{line, kind, range, conditions,
-- config_var}]. Disabled variant lines and unparsed lines (`extra`: the condition is unknown) are
-- skipped.
function __p2gp_item_conditions(item)
  local byCondition = configCatalog().byCondition
  local out = {}
  for _, listName in ipairs(LINE_LISTS) do
    for _, modLine in ipairs(item[listName] or {}) do
      local ok, active = pcall(function()
        return modLine.line and not modLine.disabled and not modLine.extra
          and item:CheckModLineVariant(modLine)
      end)
      if ok and active then
        local rows, seen = {}, {}
        for _, mod in ipairs(modLine.modList or {}) do collectTags(mod, rows, seen, 0) end
        if #rows > 0 then
          local configVar
          for _, row in ipairs(rows) do
            local key = (row.actor == "enemy" and "enemy:" or "") .. tostring(row.var)
            row.config_var = byCondition[key]
            if not configVar and row.config_var and not row.neg and not row.any then
              configVar = row.config_var
            end
          end
          t_insert(out, { line = tostring(modLine.line), kind = listName, range = modLine.range,
                          conditions = rows, config_var = configVar })
        end
      end
    end
  end
  return out
end

-- Conditional lines of the items in the given slots: {slots = {slotName = [rows]}}.
function __p2gp_conditional_lines(slotsJson)
  local out = {}
  for _, slotName in ipairs(json.decode(slotsJson) or {}) do
    local slot = build.itemsTab.slots[slotName]
    local item = slot and build.itemsTab.items[slot.selItemId]
    if item then out[slotName] = __p2gp_item_conditions(item) end
  end
  return json.encode({ slots = out })
end

-- Skills the build runs that create a companion (the source of Condition:CompanionInPresence):
-- {companionInPresence = [{skill, item, slot}]}. `item` is the unique that grants the skill.
function __p2gp_condition_sources()
  local out = { companionInPresence = {} }
  local ok, list = pcall(function() return build.calcsTab.mainEnv.player.activeSkillList end)
  local seen = {}
  for _, skill in ipairs(ok and list or {}) do
    if skill.skillTypes and skill.skillTypes[SkillType.CreatesCompanion]
        and skill.activeEffect and skill.activeEffect.grantedEffect then
      local name = skill.activeEffect.grantedEffect.name
      local group = skill.socketGroup or {}
      local itemName
      if group.sourceItem then
        itemName = group.sourceItem.name
      elseif group.source and group.slot then
        local slot = build.itemsTab.slots[group.slot]
        local item = slot and build.itemsTab.items[slot.selItemId]
        itemName = item and item.name
      end
      local key = tostring(name) .. "|" .. tostring(group.slot)
      if not seen[key] then
        seen[key] = true
        t_insert(out.companionInPresence, { skill = name, item = itemName, slot = group.slot })
      end
    end
  end
  return json.encode(out)
end
