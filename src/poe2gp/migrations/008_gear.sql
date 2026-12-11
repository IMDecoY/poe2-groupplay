-- T32: gear sheets and method setups.
-- build_items gets the actual PoB rolls, a provenance and how many PoBs contain the item;
-- builds count their PoBs; method_items lists tablets / maps / waystone mods per method;
-- sources.kind learns 'pob'.
-- sources.kind CHECK cannot be ALTERed, so the table is rebuilt (SQLite's 12-step procedure).
-- The marker below makes db.migrate run this with foreign_keys=OFF and run
-- PRAGMA foreign_key_check before commit: with keys ON, DROP TABLE sources would
-- cascade-delete every claim (claims.source_id ... ON DELETE CASCADE).
-- poe2gp:rebuild-table

ALTER TABLE build_items ADD COLUMN mods_json TEXT;
ALTER TABLE build_items ADD COLUMN source TEXT NOT NULL DEFAULT 'research' CHECK(source IN ('research','pob','user','seed'));
ALTER TABLE build_items ADD COLUMN seen_in INTEGER NOT NULL DEFAULT 0;

ALTER TABLE builds ADD COLUMN pob_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE builds ADD COLUMN gear_checked_at TEXT;

CREATE TABLE method_items (
    id INTEGER PRIMARY KEY,
    method_id INTEGER NOT NULL REFERENCES farm_methods(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('tablet','map','waystone_mod','fragment','currency','other')),
    name TEXT NOT NULL,
    note TEXT,
    priority TEXT NOT NULL DEFAULT 'core' CHECK(priority IN ('core','optional')),
    source TEXT NOT NULL DEFAULT 'research' CHECK(source IN ('research','user','seed')),
    UNIQUE(method_id, kind, name)
);
CREATE INDEX idx_method_items_method ON method_items(method_id);

CREATE TABLE sources_new (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'other' CHECK(kind IN ('reddit','youtube','forum','guide','wiki','ninja','bilibili','tieba','pob','other')),
    title TEXT,
    author TEXT,
    published_at TEXT,
    fetched_at TEXT,
    content_hash TEXT,
    status TEXT NOT NULL DEFAULT 'ok' CHECK(status IN ('ok','blocked','error','snippet')),
    text_excerpt TEXT
);

INSERT INTO sources_new (id, url, kind, title, author, published_at, fetched_at, content_hash, status, text_excerpt)
SELECT id, url, kind, title, author, published_at, fetched_at, content_hash, status, text_excerpt FROM sources;
DROP TABLE sources;
ALTER TABLE sources_new RENAME TO sources;

-- The only index referencing sources is idx_claims_source ON claims(source_id),
-- which lives on claims and survives the rebuild untouched.
