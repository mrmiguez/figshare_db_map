#!/usr/bin/env bash
set -euo pipefail

RUN_DIR="${RUN_DIR:-/data/work/metadata_run_20261201T204908Z}"
MAPPING="${MAPPING:-/data/figshare_db_map/assets/mappings/source_collection_mapping.csv}"
HIERARCHY="${HIERARCHY:-$RUN_DIR/audits/object_collection_hierarchy.csv}"
DB="${DB:-$RUN_DIR/figshare.db}"
TREE_SUMMARY="${TREE_SUMMARY:-$RUN_DIR/collection_tree/collection_summary.csv}"
OUT_DIR="${OUT_DIR:-$RUN_DIR/audits/unmapped}"

mkdir -p "$OUT_DIR"

echo "Hierarchy   : $HIERARCHY"
echo "Mapping     : $MAPPING"
echo "Migration DB: $DB"
echo "Output dir  : $OUT_DIR"
echo

# ---------------------------------------------------------------------------
# Verify inputs exist and inspect their headers.
# ---------------------------------------------------------------------------

if [[ ! -f "$HIERARCHY" ]]; then
    echo "ERROR: hierarchy CSV not found: $HIERARCHY" >&2
    exit 1
fi

if [[ ! -f "$MAPPING" ]]; then
    echo "ERROR: mapping CSV not found: $MAPPING" >&2
    exit 1
fi

if [[ ! -f "$DB" ]]; then
    echo "ERROR: migration DB not found: $DB" >&2
    exit 1
fi

echo "=== Header inspection ==="
echo "Hierarchy header:"
head -1 "$HIERARCHY"
echo
echo "Mapping header:"
head -1 "$MAPPING"
echo
echo "Hierarchy row count (incl. header):"
wc -l "$HIERARCHY"
echo "Mapping row count (incl. header):"
wc -l "$MAPPING"
echo

# ---------------------------------------------------------------------------
# Run the diagnosis through a Python helper so we control CSV parsing
# directly instead of relying on sqlite3's .import header heuristics.
# ---------------------------------------------------------------------------

python3 - "$HIERARCHY" "$MAPPING" "$DB" "$TREE_SUMMARY" "$OUT_DIR" <<'PY'
import csv
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

hierarchy_path  = Path(sys.argv[1])
mapping_path    = Path(sys.argv[2])
db_path         = Path(sys.argv[3])
tree_summary    = Path(sys.argv[4])
out_dir         = Path(sys.argv[5])

out_dir.mkdir(parents=True, exist_ok=True)


def read_csv_dicts(path: Path) -> tuple[list[str], list[dict]]:
    """Read a CSV and return (headers, rows).  Anonymous columns get
    synthetic names of the form ``col_N`` (1-indexed) so downstream code
    can refer to every field by name.

    Uses utf-8-sig so a leading BOM (produced by some editors, notably
    Excel on Windows) is stripped transparently.
    """
    with path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        raw_headers = next(reader)
        headers: list[str] = []
        seen: Counter[str] = Counter()
        for idx, name in enumerate(raw_headers, 1):
            clean = name.strip().lstrip("\ufeff")
            if not clean:
                clean = f"col_{idx}"
            seen[clean] += 1
            if seen[clean] > 1:
                clean = f"{clean}_{seen[clean]}"
            headers.append(clean)
        rows = [dict(zip(headers, row)) for row in reader]
    return headers, rows


# ---------------------------------------------------------------------------
# Load inputs.
# ---------------------------------------------------------------------------

hier_headers, hier_rows = read_csv_dicts(hierarchy_path)
map_headers, map_rows   = read_csv_dicts(mapping_path)

print(f"Hierarchy columns: {hier_headers}")
print(f"Mapping columns  : {map_headers}")
print(f"Hierarchy rows   : {len(hier_rows):,}")
print(f"Mapping rows     : {len(map_rows):,}")
print()

# Identify the join column in each file.
HIER_KEY = "collection_hierarchy"
MAP_KEY  = "collection_hierarchy"

if HIER_KEY not in hier_headers:
    print(f"ERROR: '{HIER_KEY}' not in hierarchy headers: {hier_headers}",
          file=sys.stderr)
    sys.exit(2)

if MAP_KEY not in map_headers:
    print(f"ERROR: '{MAP_KEY}' not in mapping headers: {map_headers}",
          file=sys.stderr)
    sys.exit(2)

mapping_keys = {row[MAP_KEY] for row in map_rows if row[MAP_KEY]}
mapping_by_key = {row[MAP_KEY]: row for row in map_rows if row[MAP_KEY]}

# ---------------------------------------------------------------------------
# Enrich hierarchy rows with object metadata from the DB.
# ---------------------------------------------------------------------------

conn = sqlite3.connect(str(db_path))
conn.row_factory = sqlite3.Row
obj_cur = conn.execute("SELECT pid, title, item_type FROM objects")
obj_by_pid = {row["pid"]: (row["title"], row["item_type"]) for row in obj_cur}
conn.close()


# ---------------------------------------------------------------------------
# A. Headline count
# ---------------------------------------------------------------------------

unmapped_rows = [
    r for r in hier_rows
    if r.get(HIER_KEY) and r[HIER_KEY] not in mapping_keys
]

print(f"=== A. Unmapped object count ===")
print(f"{len(unmapped_rows)} objects without a matching mapping entry")
print()


# ---------------------------------------------------------------------------
# B. Distinct unmapped hierarchies
# ---------------------------------------------------------------------------

by_hierarchy: dict[str, list[dict]] = defaultdict(list)
for r in unmapped_rows:
    by_hierarchy[r[HIER_KEY]].append(r)

print("=== B. Distinct unmapped hierarchies ===")
print(f"{'objects':>8}  collection_hierarchy")
print("-" * 80)
for hier, rows in sorted(
    by_hierarchy.items(), key=lambda x: (-len(x[1]), x[0])
):
    print(f"{len(rows):>8,}  {hier}")
print()


# ---------------------------------------------------------------------------
# C. Per-PID listing
# ---------------------------------------------------------------------------

per_pid_path = out_dir / "unmapped_objects.csv"
with per_pid_path.open("w", newline="", encoding="utf-8") as fh:
    writer = csv.writer(fh)
    writer.writerow([
        "pid", "item_type", "title", "collection_hierarchy",
        "direct_collection_pid", "constituent_of_pid",
        "hierarchy_depth", "status",
    ])
    for r in sorted(unmapped_rows,
                    key=lambda x: (x[HIER_KEY], x.get("pid", ""))):
        title, item_type = obj_by_pid.get(r.get("pid", ""), ("", ""))
        writer.writerow([
            r.get("pid", ""),
            item_type,
            title,
            r.get("collection_hierarchy", ""),
            r.get("direct_collection_pid", ""),
            r.get("constituent_of_pid", ""),
            r.get("hierarchy_depth", ""),
            r.get("status", ""),
        ])


# ---------------------------------------------------------------------------
# D. Per-hierarchy summary
# ---------------------------------------------------------------------------

per_hier_path = out_dir / "unmapped_hierarchies.csv"
with per_hier_path.open("w", newline="", encoding="utf-8") as fh:
    writer = csv.writer(fh)
    writer.writerow([
        "collection_hierarchy", "objects", "min_depth", "max_depth",
        "direct_collection_pids", "item_types", "sample_titles",
    ])
    for hier, rows in sorted(
        by_hierarchy.items(), key=lambda x: (-len(x[1]), x[0])
    ):
        depths = [
            int(r["hierarchy_depth"])
            for r in rows
            if r.get("hierarchy_depth", "").isdigit()
        ]
        direct_pids = sorted({
            r.get("direct_collection_pid", "") for r in rows
            if r.get("direct_collection_pid")
        })
        item_types = sorted({
            obj_by_pid.get(r.get("pid", ""), ("", ""))[1]
            for r in rows
            if obj_by_pid.get(r.get("pid", ""))
        })
        sample_titles = [
            obj_by_pid.get(r.get("pid", ""), ("", ""))[0]
            for r in rows[:3]
        ]
        writer.writerow([
            hier,
            len(rows),
            min(depths) if depths else "",
            max(depths) if depths else "",
            ";".join(direct_pids),
            ";".join(item_types),
            " | ".join(t for t in sample_titles if t),
        ])


# ---------------------------------------------------------------------------
# E. Normalization safety check
# ---------------------------------------------------------------------------

print("=== E. Near-matches (trailing-slash or case drift) ===")
normalized_map = {k.lower().rstrip("/"): k for k in mapping_keys}
near = []
for r in unmapped_rows:
    k = r[HIER_KEY]
    nk = k.lower().rstrip("/")
    if nk in normalized_map and normalized_map[nk] != k:
        near.append((k, normalized_map[nk]))

seen_pairs: set[tuple[str, str]] = set()
for audit_v, map_v in near:
    pair = (audit_v, map_v)
    if pair not in seen_pairs:
        print(f"    AUDIT  : {audit_v}")
        print(f"    MAPPING: {map_v}")
        print()
        seen_pairs.add(pair)
if not near:
    print("    (none — audit and mapping agree on formatting)")
print()


# ---------------------------------------------------------------------------
# F. Stale mapping entries (mappings with no matching audit rows)
# ---------------------------------------------------------------------------

hier_keys = {r[HIER_KEY] for r in hier_rows if r.get(HIER_KEY)}
stale = [m for m in map_rows if m.get(MAP_KEY) and m[MAP_KEY] not in hier_keys]

stale_path = out_dir / "stale_mapping_entries.csv"
with stale_path.open("w", newline="", encoding="utf-8") as fh:
    writer = csv.writer(fh)
    writer.writerow(map_headers)
    for m in sorted(stale, key=lambda x: x.get(MAP_KEY, "")):
        writer.writerow([m.get(h, "") for h in map_headers])

print(f"=== F. Stale mapping entries ===")
print(f"{len(stale)} mapping entries match no objects in this run")
if stale:
    print("    (first 10 shown)")
    for m in stale[:10]:
        print(f"    - {m.get(MAP_KEY, '')}  "
              f"(group_id={m.get('group_id', '')})")
print()


# ---------------------------------------------------------------------------
# G. Correlate unmapped hierarchies with tree summary (optional)
# ---------------------------------------------------------------------------

print("=== G. Hierarchy-to-tree correlation ===")
if not tree_summary.exists():
    print(f"    (skipped: tree summary not found at {tree_summary})")
else:
    _, tree_rows = read_csv_dicts(tree_summary)
    tree_by_pid = {t["pid"]: t for t in tree_rows}

    leaf_path = out_dir / "unmapped_leaf_collections.csv"
    with leaf_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow([
            "leaf_pid", "distinct_hierarchies", "objects",
            "tree_depth", "tree_subtree_objects", "child_collections",
        ])
        by_leaf: dict[str, list[dict]] = defaultdict(list)
        for r in unmapped_rows:
            by_leaf[r.get("direct_collection_pid", "")].append(r)
        for leaf, rows in sorted(
            by_leaf.items(), key=lambda x: (-len(x[1]), x[0])
        ):
            t = tree_by_pid.get(leaf, {})
            hierarchies = {r[HIER_KEY] for r in rows}
            writer.writerow([
                leaf,
                len(hierarchies),
                len(rows),
                t.get("depth", ""),
                t.get("subtree_objects", ""),
                t.get("child_collections", ""),
            ])
    print(f"    Wrote: {leaf_path}")

print()
print("=== Output files ===")
for p in (per_pid_path, per_hier_path, stale_path):
    print(f"    {p}")
PY

echo
echo "Line counts:"
wc -l "$OUT_DIR"/*.csv 2>/dev/null | tail -20

echo
echo "Done. Deliverables in: $OUT_DIR"