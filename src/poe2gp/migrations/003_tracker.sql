CREATE TABLE groups (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(league_id, name)
);

CREATE TABLE group_members (
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role_in_group TEXT NOT NULL DEFAULT 'member' CHECK(role_in_group IN ('owner','member')),
    PRIMARY KEY(group_id, user_id)
);

CREATE TABLE characters (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    group_id INTEGER REFERENCES groups(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    class_name TEXT,
    ascendancy TEXT,
    level INTEGER,
    role TEXT NOT NULL DEFAULT 'flex' CHECK(role IN ('carry','aurabot','culler','curse','banner','support','flex','solo')),
    build_id INTEGER REFERENCES builds(id) ON DELETE SET NULL,
    source TEXT NOT NULL DEFAULT 'manual' CHECK(source IN ('manual','ggg')),
    imported_at TEXT,
    data_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(league_id, name)
);

CREATE INDEX characters_user_id_idx ON characters(user_id);

CREATE TABLE character_gear (
    character_id INTEGER NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    build_item_id INTEGER NOT NULL REFERENCES build_items(id) ON DELETE CASCADE,
    have INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    PRIMARY KEY(character_id, build_item_id)
);

CREATE TABLE farm_sessions (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    method_id INTEGER REFERENCES farm_methods(id) ON DELETE SET NULL,
    started_at TEXT NOT NULL,
    duration_min INTEGER NOT NULL CHECK(duration_min > 0),
    maps_run INTEGER,
    party_size INTEGER,
    total_value_div REAL,
    notes TEXT,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE INDEX farm_sessions_league_group_started_idx ON farm_sessions(league_id, group_id, started_at);

CREATE TABLE farm_session_loot (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES farm_sessions(id) ON DELETE CASCADE,
    item TEXT NOT NULL,
    qty REAL NOT NULL DEFAULT 1,
    unit_value_div REAL,
    manual INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE price_cache (
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    name TEXT NOT NULL,
    value_div REAL NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY(league_id, item_id)
);

CREATE INDEX price_cache_league_name_idx ON price_cache(league_id, name);

CREATE TABLE checklist_templates (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL DEFAULT 'player' CHECK(scope IN ('player','group')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE checklist_items (
    id INTEGER PRIMARY KEY,
    template_id INTEGER NOT NULL REFERENCES checklist_templates(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL DEFAULT 0,
    label TEXT NOT NULL,
    category TEXT
);

CREATE TABLE checklist_ticks (
    item_id INTEGER NOT NULL REFERENCES checklist_items(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    done_at TEXT NOT NULL,
    PRIMARY KEY(item_id, user_id, group_id)
);