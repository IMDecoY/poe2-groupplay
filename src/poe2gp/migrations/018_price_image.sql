-- poe.ninja item image URL per cached price, used for currency icons
-- (spec 2026-12-18-craft-list 4.1); nullable, old rows keep NULL.
ALTER TABLE price_cache ADD COLUMN image TEXT;
