-- Widen method_items.kind CHECK with 'waystone_tier' (farm methods list waystone
-- tiers like "Tier 16" as map-type setup rows, not real maps).
-- SQLite cannot ALTER a CHECK, so rebuild the table (SQLite's 12-step procedure).
-- The marker below makes db.migrate run this with foreign_keys=OFF and run
-- PRAGMA foreign_key_check before commit; nothing references method_items by FK,
-- but method_items.method_id ... REFERENCES farm_methods(id) ON DELETE CASCADE
-- means the rebuild must not fire that cascade against farm_methods.
-- poe2gp:rebuild-table

CREATE TABLE method_items_new (
    id INTEGER PRIMARY KEY,
    method_id INTEGER NOT NULL REFERENCES farm_methods(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('tablet','map','waystone_tier','waystone_mod','fragment','currency','other')),
    name TEXT NOT NULL,
    note TEXT,
    priority TEXT NOT NULL DEFAULT 'core' CHECK(priority IN ('core','optional')),
    source TEXT NOT NULL DEFAULT 'research' CHECK(source IN ('research','user','seed')),
    UNIQUE(method_id, kind, name)
);

INSERT INTO method_items_new (id, method_id, kind, name, note, priority, source)
SELECT id, method_id, kind, name, note, priority, source FROM method_items;
DROP TABLE method_items;
ALTER TABLE method_items_new RENAME TO method_items;

CREATE INDEX idx_method_items_method ON method_items(method_id);
