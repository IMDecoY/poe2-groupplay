-- Planner conditions (spec 2026-12-23-planner-visuals V-9 / V-10): the PoB config options
-- (e.g. "companionInPresence") the plan owner confirmed hold for the build. JSON list of
-- config variable names; the advisor assumes every other default-ON PoB option is OFF.
ALTER TABLE planner_plans ADD COLUMN confirmed_conditions TEXT NOT NULL DEFAULT '[]';
