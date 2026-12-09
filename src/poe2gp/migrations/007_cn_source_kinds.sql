-- Widen sources.kind CHECK with Chinese source kinds 'bilibili' and 'tieba'.
-- SQLite cannot ALTER a CHECK, so rebuild the table (SQLite's 12-step procedure).
-- The marker below makes db.migrate run this with foreign_keys=OFF and run
-- PRAGMA foreign_key_check before commit: with keys ON, DROP TABLE sources would
-- cascade-delete every claim (claims.source_id ... ON DELETE CASCADE).
-- poe2gp:rebuild-table

CREATE TABLE sources_new (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'other' CHECK(kind IN ('reddit','youtube','forum','guide','wiki','ninja','bilibili','tieba','other')),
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