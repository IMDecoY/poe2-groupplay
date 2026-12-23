-- Example characters read from poe.ninja (spec 2026-12-21-link-runs-youtube-searx section E):
-- one snapshot per build + character URL. Snapshot skills are evidence only: they are never
-- written to build_skills and never become the build's main skill (lesson 2026-12-14).
CREATE TABLE build_characters (
    build_id INTEGER NOT NULL REFERENCES builds(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    PRIMARY KEY (build_id, url)
);
CREATE INDEX idx_build_characters_build ON build_characters (build_id);
