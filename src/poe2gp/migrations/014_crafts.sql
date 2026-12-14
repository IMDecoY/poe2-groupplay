CREATE TABLE crafts (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 120),
    base_name TEXT NOT NULL,
    item_class TEXT NOT NULL,
    ilvl INTEGER NOT NULL CHECK(ilvl BETWEEN 1 AND 100),
    targets_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','done','abandoned')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX crafts_league_updated_idx ON crafts(league_id, updated_at DESC);

CREATE TABLE craft_steps (
    id INTEGER PRIMARY KEY,
    craft_id INTEGER NOT NULL REFERENCES crafts(id) ON DELETE CASCADE,
    action TEXT NOT NULL CHECK(length(action) BETWEEN 1 AND 200),
    currencies_json TEXT NOT NULL DEFAULT '[]',
    cost_div REAL,
    item_text TEXT CHECK(item_text IS NULL OR length(item_text) <= 8192),
    created_at TEXT NOT NULL
);

CREATE INDEX craft_steps_craft_idx ON craft_steps(craft_id, id);