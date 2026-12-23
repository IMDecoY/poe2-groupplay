-- Tablet setups (spec 2026-12-19-farm-archetypes-tablets D5): how many of an item to use and
-- its modifiers (JSON list of strings). Both nullable, old rows keep NULL (= unknown).
ALTER TABLE method_items ADD COLUMN count INTEGER;
ALTER TABLE method_items ADD COLUMN mods_json TEXT;
