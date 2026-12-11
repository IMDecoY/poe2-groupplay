-- Confidence of every build / method at the start ('before') and end ('after') of a research run,
-- so the run summary can show the top movers (T34).
CREATE TABLE run_scores (
    run_id INTEGER NOT NULL REFERENCES research_runs(id) ON DELETE CASCADE,
    entity_type TEXT NOT NULL CHECK(entity_type IN ('build','method')),
    entity_id INTEGER NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('before','after')),
    confidence REAL NOT NULL,
    PRIMARY KEY (run_id, entity_type, entity_id, phase)
);
