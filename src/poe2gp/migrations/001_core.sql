CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    expires_at TEXT NOT NULL
);

CREATE TABLE invites (
    code_hash TEXT PRIMARY KEY,
    created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    expires_at TEXT NOT NULL,
    used_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    used_at TEXT
);

CREATE TABLE login_attempts (
    id INTEGER PRIMARY KEY,
    username TEXT,
    ip TEXT,
    success INTEGER NOT NULL,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX idx_login_attempts_user ON login_attempts(username, ts);
CREATE INDEX idx_login_attempts_ip ON login_attempts(ip, ts);

CREATE TABLE leagues (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    ninja_url TEXT,
    trade_id TEXT,
    patch TEXT,
    start_at TEXT,
    end_at TEXT,
    status TEXT NOT NULL CHECK(status IN ('current','upcoming','legacy')),
    hardcore INTEGER NOT NULL DEFAULT 0,
    is_private INTEGER NOT NULL DEFAULT 0,
    admin_edited INTEGER NOT NULL DEFAULT 0,
    sort INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE builds (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    slug TEXT NOT NULL,
    name TEXT NOT NULL,
    class_name TEXT,
    ascendancy TEXT,
    role TEXT NOT NULL DEFAULT 'flex' CHECK(role IN ('carry','aurabot','culler','curse','banner','support','flex','solo')),
    summary TEXT,
    playstyle TEXT,
    budget_tier TEXT CHECK(budget_tier IN ('low','mid','high') OR budget_tier IS NULL),
    party_size_min INTEGER,
    party_size_max INTEGER,
    pob_url TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','outdated','carried-over','rejected')),
    confidence REAL NOT NULL DEFAULT 0,
    evidence_score REAL NOT NULL DEFAULT 0,
    trend_score REAL NOT NULL DEFAULT 0,
    first_seen_at TEXT,
    last_seen_at TEXT,
    created_by TEXT NOT NULL DEFAULT 'research' CHECK(created_by IN ('research','user','seed','carry')),
    origin_id INTEGER REFERENCES builds(id) ON DELETE SET NULL,
    locked INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(league_id, slug)
);

CREATE TABLE build_items (
    id INTEGER PRIMARY KEY,
    build_id INTEGER NOT NULL REFERENCES builds(id) ON DELETE CASCADE,
    slot TEXT,
    item_name TEXT NOT NULL,
    base_type TEXT,
    kind TEXT NOT NULL DEFAULT 'unique' CHECK(kind IN ('unique','rare','gem','currency','other')),
    priority TEXT NOT NULL DEFAULT 'core' CHECK(priority IN ('core','upgrade','optional')),
    note TEXT,
    stat_filters_json TEXT
);

CREATE TABLE build_skills (
    id INTEGER PRIMARY KEY,
    build_id INTEGER NOT NULL REFERENCES builds(id) ON DELETE CASCADE,
    skill_name TEXT NOT NULL,
    supports_json TEXT,
    note TEXT
);

CREATE TABLE farm_methods (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    slug TEXT NOT NULL,
    name TEXT NOT NULL,
    mechanics_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT,
    atlas_setup TEXT,
    party_size_min INTEGER,
    party_size_max INTEGER,
    profit_claim TEXT,
    est_div_per_hour REAL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','outdated','carried-over','rejected')),
    confidence REAL NOT NULL DEFAULT 0,
    evidence_score REAL NOT NULL DEFAULT 0,
    trend_score REAL NOT NULL DEFAULT 0,
    first_seen_at TEXT,
    last_seen_at TEXT,
    created_by TEXT NOT NULL DEFAULT 'research' CHECK(created_by IN ('research','user','seed','carry')),
    origin_id INTEGER REFERENCES farm_methods(id) ON DELETE SET NULL,
    locked INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(league_id, slug)
);

CREATE TABLE method_roles (
    id INTEGER PRIMARY KEY,
    method_id INTEGER NOT NULL REFERENCES farm_methods(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK(role IN ('carry','aurabot','culler','curse','banner','support','flex','solo')),
    count INTEGER NOT NULL DEFAULT 1,
    build_hint TEXT,
    build_id INTEGER REFERENCES builds(id) ON DELETE SET NULL,
    note TEXT
);

CREATE TABLE mechanics_facts (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    topic TEXT NOT NULL,
    statement TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'unverified' CHECK(status IN ('verified','unverified','contradicted')),
    patch TEXT,
    confidence REAL NOT NULL DEFAULT 0,
    locked INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT 'research' CHECK(created_by IN ('research','user','seed','carry')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE research_runs (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    mode TEXT NOT NULL DEFAULT 'normal' CHECK(mode IN ('normal','backtest')),
    backend TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT 'manual' CHECK(trigger IN ('manual','schedule','cli','worker')),
    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','done','failed','cancelled','budget_exhausted')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    started_at TEXT,
    finished_at TEXT,
    stats_json TEXT NOT NULL DEFAULT '{}',
    report_md TEXT,
    error TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    claimed_by TEXT,
    heartbeat_at TEXT
);
CREATE UNIQUE INDEX one_running_run ON research_runs(status) WHERE status = 'running';

CREATE TABLE research_run_events (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES research_runs(id) ON DELETE CASCADE,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    stage TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL
);
CREATE INDEX idx_re_events_run ON research_run_events(run_id, id);

CREATE TABLE sources (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'other' CHECK(kind IN ('reddit','youtube','forum','guide','wiki','ninja','other')),
    title TEXT,
    author TEXT,
    published_at TEXT,
    fetched_at TEXT,
    content_hash TEXT,
    status TEXT NOT NULL DEFAULT 'ok' CHECK(status IN ('ok','blocked','error','snippet')),
    text_excerpt TEXT
);

CREATE TABLE claims (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    run_id INTEGER REFERENCES research_runs(id) ON DELETE SET NULL,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    entity_type TEXT NOT NULL CHECK(entity_type IN ('build','method','mechanic')),
    entity_id INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'mention',
    quote TEXT,
    quote_verified REAL NOT NULL DEFAULT 0,
    data_json TEXT NOT NULL DEFAULT '{}',
    published_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX idx_claims_entity ON claims(entity_type, entity_id);
CREATE INDEX idx_claims_league_created ON claims(league_id, created_at);
CREATE INDEX idx_claims_source ON claims(source_id);

CREATE TABLE entity_aliases (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    alias_norm TEXT NOT NULL,
    UNIQUE(league_id, entity_type, alias_norm)
);

CREATE TABLE metric_snapshots (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    taken_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    value REAL NOT NULL
);
CREATE INDEX idx_metrics_lookup ON metric_snapshots(league_id, kind, key, taken_at);

CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);