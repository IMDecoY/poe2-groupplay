-- Craft list: statuses become planned|crafting|done|abandoned (old 'open' maps to
-- 'crafting' when the craft has logged steps, else 'planned'); crafts gain
-- source/build_item_id/build_id/build_slot (build_item_id goes NULL when research
-- re-imports build_items, so build_id + build_slot re-identify the item) so items converted from PoB build items can be saved;
-- craft_steps gain attempts and step_index for path-step logging.
-- SQLite cannot ALTER a CHECK, so rebuild the table (SQLite's 12-step procedure).
-- The marker below makes db.migrate run this with foreign_keys=OFF and run
-- PRAGMA foreign_key_check before commit; craft_steps.craft_id ... REFERENCES
-- crafts(id) ON DELETE CASCADE means the rebuild must not fire that cascade.
-- poe2gp:rebuild-table

CREATE TABLE crafts_new (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 120),
    base_name TEXT NOT NULL,
    item_class TEXT NOT NULL,
    ilvl INTEGER NOT NULL CHECK(ilvl BETWEEN 1 AND 100),
    targets_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'planned' CHECK(status IN ('planned','crafting','done','abandoned')),
    source TEXT NOT NULL DEFAULT 'user' CHECK(source IN ('user','build')),
    build_item_id INTEGER REFERENCES build_items(id) ON DELETE SET NULL,
    build_id INTEGER REFERENCES builds(id) ON DELETE SET NULL,
    build_slot TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

INSERT INTO crafts_new (id, league_id, user_id, title, base_name, item_class, ilvl,
                        targets_json, status, source, build_item_id, created_at, updated_at)
SELECT id, league_id, user_id, title, base_name, item_class, ilvl, targets_json,
       CASE
           WHEN status = 'open'
                AND EXISTS (SELECT 1 FROM craft_steps s WHERE s.craft_id = crafts.id)
               THEN 'crafting'
           WHEN status = 'open' THEN 'planned'
           ELSE status
       END,
       'user', NULL, created_at, updated_at
FROM crafts;
DROP TABLE crafts;
ALTER TABLE crafts_new RENAME TO crafts;

CREATE INDEX crafts_league_updated_idx ON crafts(league_id, updated_at DESC);

ALTER TABLE craft_steps ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1;
ALTER TABLE craft_steps ADD COLUMN step_index INTEGER;