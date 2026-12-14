-- Where a build skill came from: 'text' (research text, seed, manual edit), 'pob' (written by the
-- gear pass from a researched PoB) or 'import' (user PoB import). Only text/import skills may be
-- a build's main skill; existing rows default to 'text' until evidence-cleanup reclassifies them.
ALTER TABLE build_skills ADD COLUMN origin TEXT NOT NULL DEFAULT 'text'
    CHECK(origin IN ('text','pob','import'));
