-- Is a farm method real group play ('party') or a carry service ('service': one active player
-- with everyone else AFK/leeching/paying)? NULL = not yet classified, treated as party.
ALTER TABLE farm_methods ADD COLUMN participation TEXT
    CHECK(participation IN ('party', 'service'));