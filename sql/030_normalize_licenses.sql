-- figshare_db_map/sql/030_normalize_licenses.sql
--
-- Normalize Creative Commons license versions to the Figshare-supported
-- vocabulary.  Version-level upgrades are deterministic value substitutions;
-- the per-PID special case (CC BY-NC-ND 2.5 Colombia → CC BY-NC-ND 4.0)
-- is handled by figshare_db_map/updates/license_updates.csv.

UPDATE objects
SET license = 'CC BY 4.0'
WHERE license = 'CC BY 3.0';

UPDATE objects
SET license = 'CC BY-NC 4.0'
WHERE license = 'CC BY-NC 3.0';

UPDATE objects
SET license = 'CC BY-NC-ND 4.0'
WHERE license = 'CC BY-NC-ND 3.0';