CREATE TABLE entity_clusters (
    id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL REFERENCES leagues(id) ON DELETE CASCADE,
    entity_type TEXT NOT NULL CHECK(entity_type IN ('method','build')),
    cluster_key TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    UNIQUE(league_id, entity_type, cluster_key)
);
CREATE INDEX idx_entity_clusters_entity ON entity_clusters(entity_type, entity_id);
