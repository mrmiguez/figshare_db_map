-- figshare_db_map/sql/020_normalize_languages.sql
--
-- Normalize MODS language values to the Figshare-supported vocabulary.
--
-- Decision Log rules:
--   Spanish; Castilian         → Spanish
--   Greek, Modern (1453-)      → Greek
--   French, Old (842-ca.1400)  → French
--   <multi-language record>    → empty
--
-- Implementation note:
--
-- The single-value rewrites below have zero matches against the current
-- November crawl, because the loader (or an earlier correction step) is
-- already normalizing single-value MODS <language> elements on ingest.
-- The rules are retained so that future crawls carrying the raw MODS
-- strings are covered without a code change.
--
-- The multi-language blanking rule is implemented as a semantic match
-- (any pipe-joined value) rather than a literal-string match.  The loader
-- encodes multi-valued MODS <language> elements by pipe-joining the raw
-- component strings, including values like "Spanish; Castilian" that
-- would be normalized to "Spanish" if they appeared as a singleton.
-- Blanking at the whole-record level sidesteps that mismatch.

-- Single-value normalizations (future-protection).

UPDATE objects SET language = 'Spanish' WHERE language = 'Spanish; Castilian';
UPDATE objects SET language = 'Greek'   WHERE language = 'Greek, Modern (1453-)';
UPDATE objects SET language = 'French'  WHERE language = 'French, Old (842-ca.1400)';

-- Multi-language blanking.  Current scope: 13 records in the November run.

UPDATE objects SET language = '' WHERE language LIKE '%|%';

-- Literal sentinel (currently zero matches, retained for future protection).

UPDATE objects SET language = '' WHERE language = 'Multiple languages';