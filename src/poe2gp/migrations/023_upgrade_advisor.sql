CREATE TABLE trade_price_cache (
    query_hash TEXT NOT NULL,
    league_id INTEGER NOT NULL,
    div REAL,  -- NULL = cached "no instant-buyout listing" result
    amount REAL NOT NULL,
    currency TEXT NOT NULL,
    listings_total INTEGER NOT NULL,
    trade_url TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY(query_hash, league_id)
);

-- Upgrade advisor (spec 2026-12-22-upgrade-advisor §4.4, §4.5, §4.7).
ALTER TABLE planner_plans ADD COLUMN budget_div REAL CHECK(budget_div IS NULL OR budget_div >= 0);
ALTER TABLE planner_plans ADD COLUMN carry_snapshot TEXT;  -- PoB code of the linked carry
ALTER TABLE planner_plans ADD COLUMN carry_label TEXT;
ALTER TABLE planner_plans ADD COLUMN carry_imported_at TEXT;

-- owner-set cost of a plan step in divines (NULL = unknown; est_cost stays the free note)
ALTER TABLE planner_steps ADD COLUMN cost_div REAL CHECK(cost_div IS NULL OR cost_div >= 0);

CREATE TABLE planner_finder_runs (
    id INTEGER PRIMARY KEY,
    plan_id INTEGER NOT NULL REFERENCES planner_plans(id) ON DELETE CASCADE,
    snapshot_id INTEGER REFERENCES planner_snapshots(id) ON DELETE SET NULL,
    carry_hash TEXT NOT NULL DEFAULT '',
    trigger TEXT NOT NULL CHECK(trigger IN ('import','bought','carry','manual','cli')),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued','running','done','failed','interrupted')),
    phase TEXT NOT NULL DEFAULT '',
    evals INTEGER NOT NULL DEFAULT 0,
    max_evals INTEGER NOT NULL DEFAULT 0,
    searches INTEGER NOT NULL DEFAULT 0,
    market_done INTEGER NOT NULL DEFAULT 0,
    market_total INTEGER NOT NULL DEFAULT 0,
    budget_note TEXT NOT NULL DEFAULT '',
    error TEXT,
    base_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    heartbeat_at TEXT,
    -- a trigger arrived while this run was active: queue one follow-up when it ends
    rerun INTEGER NOT NULL DEFAULT 0,
    rerun_trigger TEXT
);

CREATE INDEX planner_finder_runs_plan_idx ON planner_finder_runs (plan_id, id);
-- one active run per plan: the row is the lock
CREATE UNIQUE INDEX planner_finder_runs_active_idx ON planner_finder_runs (plan_id)
    WHERE status IN ('queued','running');

CREATE TABLE planner_suggestions (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES planner_finder_runs(id) ON DELETE CASCADE,
    plan_id INTEGER NOT NULL REFERENCES planner_plans(id) ON DELETE CASCADE,
    lever TEXT NOT NULL CHECK(lever IN ('rolls','quality','catalyst','runes','tree','replace')),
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

CREATE INDEX planner_suggestions_run_idx ON planner_suggestions (run_id);
CREATE INDEX planner_suggestions_plan_idx ON planner_suggestions (plan_id);
