-- Goal route advisor (spec 2026-12-25-goal-route-advisor §4.4, §4.6): suggestions gain the
-- levers 'goal' (gem/attribute edits measured on the current build) and 'combo'
-- (combinations of both), finder runs store the route as one cumulative variant, and steps
-- carry gem/attribute/tree edits as JSON (NULL = none) and the keep_runes flag.
-- SQLite cannot ALTER a CHECK, so rebuild planner_suggestions (023's table): every column,
-- type, default and FK is copied, only the lever CHECK widens. The marker below makes
-- db.migrate run this with foreign_keys=OFF and run PRAGMA foreign_key_check before commit;
-- the suggestions FKs point at planner_finder_runs / planner_plans / planner_steps, so the
-- rebuild must not fire those cascades.
-- poe2gp:rebuild-table

CREATE TABLE planner_suggestions_new (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES planner_finder_runs(id) ON DELETE CASCADE,
    plan_id INTEGER NOT NULL REFERENCES planner_plans(id) ON DELETE CASCADE,
    lever TEXT NOT NULL CHECK(lever IN ('rolls','quality','catalyst','runes','tree','replace','goal','combo')),
    slot TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    variant_json TEXT NOT NULL DEFAULT '{}',
    stats_json TEXT NOT NULL DEFAULT '{}',
    delta_json TEXT NOT NULL DEFAULT '{}',
    value_u REAL NOT NULL,
    cost_div REAL,
    net_cost_div REAL,
    cost_kind TEXT NOT NULL DEFAULT '',
    cost_note TEXT NOT NULL DEFAULT '',
    temporary_step_id INTEGER REFERENCES planner_steps(id) ON DELETE SET NULL,
    patch_warning TEXT NOT NULL DEFAULT '',
    patch_json TEXT NOT NULL DEFAULT '{}',
    gaps_json TEXT NOT NULL DEFAULT '[]',
    trade_url TEXT
);

INSERT INTO planner_suggestions_new (id, run_id, plan_id, lever, slot, title, detail,
                                     variant_json, stats_json, delta_json, value_u, cost_div,
                                     net_cost_div, cost_kind, cost_note, temporary_step_id,
                                     patch_warning, patch_json, gaps_json, trade_url)
SELECT id, run_id, plan_id, lever, slot, title, detail,
       variant_json, stats_json, delta_json, value_u, cost_div,
       net_cost_div, cost_kind, cost_note, temporary_step_id,
       patch_warning, patch_json, gaps_json, trade_url
FROM planner_suggestions;
DROP TABLE planner_suggestions;
ALTER TABLE planner_suggestions_new RENAME TO planner_suggestions;

CREATE INDEX planner_suggestions_run_idx ON planner_suggestions (run_id);
CREATE INDEX planner_suggestions_plan_idx ON planner_suggestions (plan_id);

-- the route of a finished run (NULL = no route); per step parts, cost, cumulative
-- cost, EHP/armour/res/carry damage and share of the goal
ALTER TABLE planner_finder_runs ADD COLUMN route_json TEXT;
-- gem/attribute/tree edits of a step (NULL = none)
ALTER TABLE planner_steps ADD COLUMN edits_json TEXT;
-- a step's item takes the worn item's runes (market options do; a pasted item does not)
ALTER TABLE planner_steps ADD COLUMN keep_runes INTEGER NOT NULL DEFAULT 0;