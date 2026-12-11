-- The run summary counts a run's claims (sources by kind) on every overview load.
CREATE INDEX IF NOT EXISTS idx_claims_run ON claims(run_id);
