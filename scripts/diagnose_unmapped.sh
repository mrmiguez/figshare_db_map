#!/usr/bin/env bash
set -euo pipefail

RUN_DIR="${RUN_DIR:-/data/work/metadata_run_20261201T204908Z}"
MAPPING="${MAPPING:-/data/figshare_db_map/assets/mappings/source_collection_mapping.csv}"
HIERARCHY="${HIERARCHY:-$RUN_DIR/audits/object_collection_hierarchy.csv}"
DB="${DB:-$RUN_DIR/figshare.db}"
TREE_SUMMARY="${TREE_SUMMARY:-$RUN_DIR/collection_tree/collection_summary.csv}"
OUT_DIR="${OUT_DIR:-$RUN_DIR/audits/unmapped}"

mkdir -p "$OUT_DIR"

SCRATCH="$(mktemp --tmpdir="${TMPDIR:-/data/tmp}" diagnose.XXXXXX.db)"
trap 'rm -f "$SCRATCH"' EXIT

echo "Scratch DB  : $SCRATCH"
echo "Hierarchy   : $HIERARCHY"
echo "Mapping     : $MAPPING"
echo "Migration DB: $DB"
echo "Output dir  : $OUT_DIR"
echo

sqlite3 "$SCRATCH" <<SQL
.mode csv
.headers on

.import --skip 1 "$HIERARCHY" hierarchy_raw
.import --skip 1 "$MAPPING"   mapping_raw

CREATE TABLE hierarchy AS
SELECT
    c0 AS pid,
    c1 AS direct_collection_pid,
    c2 AS constituent_of_pid,
    c3 AS collection_hierarchy,
    c4 AS hierarchy_depth,
    c5 AS rels_ext_copies,
    c6 AS status,
    c7 AS error
FROM hierarchy_raw;

CREATE TABLE mapping AS
SELECT
    c0  AS collection_hierarchy,
    c1  AS object_count,
    c2  AS leaf_collection_pid,
    c3  AS group_id,
    c4  AS group_label,
    c5  AS collection_id,
    c6  AS collection_label,
    c7  AS status,
    c8  AS confidence,
    c9  AS mapping_method,
    c10 AS matched_source_component,
    c11 AS notes
FROM mapping_raw;

ATTACH DATABASE '$DB' AS mig;

-- -------------------------------------------------------------------
-- A. Verify the headline: 95 unmapped objects
-- -------------------------------------------------------------------
.print
.print === A. Unmapped object count ===
SELECT COUNT(*) AS unmapped_objects
FROM hierarchy h
LEFT JOIN mapping m
  ON m.collection_hierarchy = h.collection_hierarchy
WHERE m.collection_hierarchy IS NULL;

-- -------------------------------------------------------------------
-- B. Distinct unmapped hierarchies with object counts
-- -------------------------------------------------------------------
.print
.print === B. Distinct unmapped hierarchies ===
SELECT
    h.collection_hierarchy,
    COUNT(*) AS objects
FROM hierarchy h
LEFT JOIN mapping m
  ON m.collection_hierarchy = h.collection_hierarchy
WHERE m.collection_hierarchy IS NULL
GROUP BY h.collection_hierarchy
ORDER BY objects DESC;

-- -------------------------------------------------------------------
-- C. Per-PID listing of unmapped objects (actionable, title-rich)
-- -------------------------------------------------------------------
.print
.print === C. Writing per-PID unmapped listing ===
.headers on
.mode csv
.once $OUT_DIR/unmapped_objects.csv
SELECT
    h.pid,
    o.item_type,
    o.title,
    h.collection_hierarchy,
    h.direct_collection_pid,
    h.constituent_of_pid,
    h.hierarchy_depth,
    h.status
FROM hierarchy h
LEFT JOIN mapping    m ON m.collection_hierarchy = h.collection_hierarchy
LEFT JOIN mig.objects o ON o.pid = h.pid
WHERE m.collection_hierarchy IS NULL
ORDER BY h.collection_hierarchy, h.pid;

-- -------------------------------------------------------------------
-- D. Per-hierarchy summary with item types and sample titles
-- -------------------------------------------------------------------
.print
.print === D. Writing per-hierarchy summary ===
.once $OUT_DIR/unmapped_hierarchies.csv
SELECT
    h.collection_hierarchy,
    COUNT(*)                                       AS objects,
    MIN(h.hierarchy_depth)                         AS min_depth,
    MAX(h.hierarchy_depth)                         AS max_depth,
    GROUP_CONCAT(DISTINCT h.direct_collection_pid) AS direct_collection_pids,
    GROUP_CONCAT(DISTINCT o.item_type)             AS item_types
FROM hierarchy h
LEFT JOIN mapping    m ON m.collection_hierarchy = h.collection_hierarchy
LEFT JOIN mig.objects o ON o.pid = h.pid
WHERE m.collection_hierarchy IS NULL
GROUP BY h.collection_hierarchy
ORDER BY objects DESC;

-- -------------------------------------------------------------------
-- E. Normalization safety check — are there "near matches"?
--     If the audit and mapping use different trailing-slash or casing
--     conventions, we'd see many near-matches here.  Expected: zero.
-- -------------------------------------------------------------------
.print
.print === E. Near-matches (trailing-slash or case drift) ===
SELECT
    h.collection_hierarchy AS audit_value,
    m.collection_hierarchy AS mapping_value
FROM hierarchy h
JOIN mapping m
  ON LOWER(TRIM(h.collection_hierarchy, '/')) =
     LOWER(TRIM(m.collection_hierarchy, '/'))
 AND h.collection_hierarchy <> m.collection_hierarchy
GROUP BY h.collection_hierarchy, m.collection_hierarchy
LIMIT 20;

-- -------------------------------------------------------------------
-- F. Reverse view — mapping entries matching no audit rows
-- -------------------------------------------------------------------
.print
.print === F. Writing mapping entries with no matching objects ===
.once $OUT_DIR/stale_mapping_entries.csv
SELECT
    m.collection_hierarchy,
    m.group_id,
    m.group_label,
    m.collection_id,
    m.status,
    m.confidence,
    m.mapping_method
FROM mapping m
LEFT JOIN hierarchy h ON h.collection_hierarchy = m.collection_hierarchy
WHERE h.collection_hierarchy IS NULL
ORDER BY m.collection_hierarchy;

-- -------------------------------------------------------------------
-- G. Cross-reference each unmapped hierarchy with the tree summary
--     so we know where in the Fedora structure each lives.
-- -------------------------------------------------------------------
.print
.print === G. Writing hierarchy-to-tree correlation ===
.import --skip 1 "$TREE_SUMMARY" tree_summary_raw

CREATE TABLE tree_summary AS
SELECT
    c0 AS pid,
    c1 AS depth,
    c2 AS direct_objects,
    c3 AS subtree_objects,
    c4 AS child_collections,
    c5 AS parent_count,
    c6 AS rels_ext_files
FROM tree_summary_raw;

.once $OUT_DIR/unmapped_leaf_collections.csv
SELECT
    h.direct_collection_pid                    AS leaf_pid,
    COUNT(DISTINCT h.collection_hierarchy)     AS distinct_hierarchies,
    COUNT(*)                                   AS objects,
    MAX(t.depth)                               AS tree_depth,
    MAX(t.subtree_objects)                     AS tree_subtree_objects,
    MAX(t.child_collections)                   AS child_collections
FROM hierarchy h
LEFT JOIN mapping m    ON m.collection_hierarchy = h.collection_hierarchy
LEFT JOIN tree_summary t ON t.pid = h.direct_collection_pid
WHERE m.collection_hierarchy IS NULL
GROUP BY h.direct_collection_pid
ORDER BY objects DESC;

.print
.print === Output files ===
.print   $OUT_DIR/unmapped_objects.csv
.print   $OUT_DIR/unmapped_hierarchies.csv
.print   $OUT_DIR/unmapped_leaf_collections.csv
.print   $OUT_DIR/stale_mapping_entries.csv
.shell wc -l $OUT_DIR/unmapped_objects.csv $OUT_DIR/unmapped_hierarchies.csv $OUT_DIR/unmapped_leaf_collections.csv $OUT_DIR/stale_mapping_entries.csv
SQL

echo
echo "Done. Deliverables in: $OUT_DIR"
