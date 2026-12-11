-- Key facts per farm method (U6): sentence-like "mechanics" strings from extraction that are
-- not canonical PoE2 mechanic names are kept here instead of polluting mechanics_json.
ALTER TABLE farm_methods ADD COLUMN facts_json TEXT NOT NULL DEFAULT '[]';
