-- Build planner (spec 2026-12-22-build-planner §4.2): plans, PoB snapshots,
-- steps, evaluated candidates and stat targets. JSON columns are TEXT.
CREATE TABLE planner_plans (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 200),
    char_name TEXT NOT NULL DEFAULT '' CHECK(length(char_name) <= 200),
    goal_text TEXT NOT NULL DEFAULT '',
    overcap_warn INTEGER NOT NULL DEFAULT 10 CHECK(overcap_warn BETWEEN 0 AND 100),
    current_snapshot_id INTEGER REFERENCES planner_snapshots(id) ON DELETE SET NULL,
    goal_snapshot_id INTEGER REFERENCES planner_snapshots(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX planner_plans_league_user_idx ON planner_plans (league_id, user_id);

CREATE TABLE planner_snapshots (
    id INTEGER PRIMARY KEY,
    plan_id INTEGER NOT NULL REFERENCES planner_plans(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK(role IN ('current','goal','history')),
    source TEXT NOT NULL CHECK(source IN ('pobb','code','bought','cli')),
    label TEXT NOT NULL DEFAULT '',
    pob_url TEXT,
    pob_code TEXT NOT NULL,
    stats_json TEXT NOT NULL DEFAULT '{}',
    sources_json TEXT NOT NULL DEFAULT '{}',
    slots_json TEXT NOT NULL DEFAULT '{}',
    info_json TEXT NOT NULL DEFAULT '{}',
    created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

CREATE INDEX planner_snapshots_plan_idx ON planner_snapshots (plan_id, id);

CREATE TABLE planner_steps (
    id INTEGER PRIMARY KEY,
    plan_id INTEGER NOT NULL REFERENCES planner_plans(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK(position >= 0),
    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 200),
    kind TEXT NOT NULL CHECK(kind IN ('gear','jewel','tree','gem','other')),
    slot TEXT,
    detail TEXT NOT NULL DEFAULT '',
    item_text TEXT,
    custom_mods TEXT,
    trade_url TEXT,
    est_cost TEXT,
    status TEXT NOT NULL DEFAULT 'planned'
        CHECK(status IN ('planned','next','bought','done','skipped')),
    expected_json TEXT,
    base_snapshot_id INTEGER REFERENCES planner_snapshots(id) ON DELETE SET NULL,
    stale_reason TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX planner_steps_plan_idx ON planner_steps (plan_id, position);

CREATE TABLE planner_candidates (
    id INTEGER PRIMARY KEY,
    plan_id INTEGER NOT NULL REFERENCES planner_plans(id) ON DELETE CASCADE,
    step_id INTEGER REFERENCES planner_steps(id) ON DELETE SET NULL,
    slot TEXT NOT NULL,
    item_text TEXT NOT NULL,
    item_name TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL,
    checks_json TEXT NOT NULL DEFAULT '[]',
    base_snapshot_id INTEGER NOT NULL REFERENCES planner_snapshots(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','bought','discarded')),
    keep_runes INTEGER NOT NULL DEFAULT 0 CHECK(keep_runes IN (0, 1)),
    custom_mods TEXT,
    created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

CREATE INDEX planner_candidates_plan_idx ON planner_candidates (plan_id);

CREATE TABLE planner_targets (
    id INTEGER PRIMARY KEY,
    plan_id INTEGER NOT NULL REFERENCES planner_plans(id) ON DELETE CASCADE,
    stat TEXT NOT NULL CHECK(length(stat) BETWEEN 1 AND 64),
    op TEXT NOT NULL CHECK(op IN ('>=','<=')),
    value REAL NOT NULL,
    label TEXT NOT NULL DEFAULT ''
);

CREATE INDEX planner_targets_plan_idx ON planner_targets (plan_id);