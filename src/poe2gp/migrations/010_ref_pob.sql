-- Reference PoB per build (T33): JSON snapshot of the best matched PoB (level, tree version +
-- allocated node ids, equipped items, skill groups) used by the build page's tree and paperdoll.
ALTER TABLE builds ADD COLUMN ref_pob_json TEXT;
