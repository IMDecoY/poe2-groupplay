-- Link runs (spec 2026-12-21-link-runs-youtube-searx): URLs handed to a research run (JSON list,
-- NULL = normal search run) and poe.ninja example characters seen next to a build in a source.
ALTER TABLE research_runs ADD COLUMN seed_urls_json TEXT;
ALTER TABLE builds ADD COLUMN character_urls_json TEXT;
