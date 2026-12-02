#!/usr/bin/env python3
"""
Build a human-parsable representation of the Islandora collection tree
from Fedora RELS-EXT RDF.

Sources
-------
- Collection PID inventory : audits/fedora_collection_pids.txt
- RELS-EXT RDF             : downloaded from S3 for each inventory PID
- Object counts            : figshare.db (objects.source_collection)

Outputs (under <run-dir>/collection_tree/)
-----------------------------------------
- collection_tree.txt          ASCII tree with direct and subtree counts
- collection_tree.md           Markdown nested-bullet version
- collection_edges.csv         child_pid, parent_pid for every edge
- collection_summary.csv       flat per-collection table
- collection_multi_parent.csv  collections with multiple distinct parents
- collection_orphans.csv       roots with no direct objects
- collection_unresolved.csv    inventory PIDs with no RELS-EXT located
- collection_cycles.csv        cycles detected during tree construction
                               (written only if cycles are found)
- collection_rels_ext_fanout.csv  per-PID RELS-EXT file-copy counts
"""

from __future__ import annotations

import argparse
import csv
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RDF_ABOUT     = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about"
RDF_RESOURCE  = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}resource"
FEDORA_PREFIX = "info:fedora/"
MEMBER_OF_TAG = (
    "{info:fedora/fedora-system:def/relations-external#}"
    "isMemberOfCollection"
)

PID_CHUNK = 200


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:

    parser = argparse.ArgumentParser(
        description=(
            "Build a human-parsable representation of the Islandora "
            "collection tree from RELS-EXT RDF."
        ),
    )

    parser.add_argument(
        "--run-dir",
        type=Path,
        required=True,
        help=(
            "Metadata run directory "
            "(e.g. /data/work/metadata_run_YYYYMMDDTHHMMSSZ)."
        ),
    )

    parser.add_argument(
        "--collection-pids",
        type=Path,
        default=None,
        help="Path to fedora_collection_pids.txt. "
             "Defaults to <run-dir>/audits/fedora_collection_pids.txt.",
    )

    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to figshare.db. Defaults to <run-dir>/figshare.db.",
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Output directory. Defaults to <run-dir>/collection_tree.",
    )

    parser.add_argument(
        "--bucket",
        default=os.environ.get("SRCBUCK", ""),
        help="S3 bucket (defaults to $SRCBUCK).",
    )

    parser.add_argument(
        "--prefix",
        default=os.environ.get("PREFIX", ""),
        help="S3 prefix within the bucket (defaults to $PREFIX).",
    )

    parser.add_argument(
        "--keep-rels-ext",
        action="store_true",
        help="Preserve the staged RELS-EXT directory for inspection.",
    )

    args = parser.parse_args()

    if args.collection_pids is None:
        args.collection_pids = args.run_dir / "audits" / "fedora_collection_pids.txt"

    if args.db is None:
        args.db = args.run_dir / "figshare.db"

    if args.output_dir is None:
        args.output_dir = args.run_dir / "collection_tree"

    if not args.bucket:
        parser.error(
            "--bucket or $SRCBUCK must be set"
        )

    return args


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load_collection_pids(path: Path) -> list[str]:
    """Return a sorted list of collection PIDs from the inventory file."""

    if not path.exists():
        raise FileNotFoundError(f"Collection PID inventory not found: {path}")

    pids: set[str] = set()

    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                pids.add(line)

    return sorted(pids)


# ---------------------------------------------------------------------------
# S3 download
# ---------------------------------------------------------------------------

def download_rels_ext(
    bucket: str,
    prefix: str,
    collection_pids: list[str],
    staging: Path,
) -> None:
    """Download RELS-EXT RDF for each collection PID via chunked S3 copies.

    The include glob catches RELS-EXT for every object whose PID starts with
    a collection PID string — subject-level filtering happens later.
    """

    source = f"s3://{bucket}"
    if prefix:
        source = f"{source}/{prefix.rstrip('/')}"

    print(f"    Source: {source}")
    print(f"    Collections to resolve: {len(collection_pids):,}")
    print(f"    Staging: {staging}")

    total_chunks = (len(collection_pids) + PID_CHUNK - 1) // PID_CHUNK

    for chunk_num in range(total_chunks):

        chunk = collection_pids[
            chunk_num * PID_CHUNK:(chunk_num + 1) * PID_CHUNK
        ]

        print(
            f"    Chunk {chunk_num + 1}/{total_chunks} "
            f"({len(chunk)} PIDs)..."
        )

        cmd = [
            "aws", "s3", "cp",
            source, str(staging),
            "--recursive",
            "--exclude", "*",
        ]

        for pid in chunk:
            # fsu:foo → fsu_foo (Islandora S3 path convention)
            slug = pid.replace(":", "_")
            cmd.extend(["--include", f"*{slug}*RELS-EXT*"])

        subprocess.run(
            cmd,
            check=True,
            stdout=subprocess.DEVNULL,
        )


# ---------------------------------------------------------------------------
# RELS-EXT parsing (subject-filtered, globally deduplicated)
# ---------------------------------------------------------------------------

def parse_rels_ext(
    staging: Path,
    collection_pids: set[str],
) -> tuple[dict[str, list[str]], dict[str, int], list[str], int]:
    """Parse RELS-EXT files staged under ``staging``.

    Returns
    -------
    parent_map : dict mapping subject PID → sorted list of unique parent PIDs.
                 Deduplication is global across all RELS-EXT files for the
                 same subject, not just within a single file.
    files_per_pid : dict mapping subject PID → count of RELS-EXT files kept
                    for that PID. Useful to audit S3-glob fan-out.
    unresolved : sorted list of collection PIDs with no RELS-EXT located.
    rejected : total RELS-EXT files encountered whose subject is not in
               the collection inventory (i.e., object-level RELS-EXT that
               the S3 include glob pulled in incidentally).
    """

    parent_sets: dict[str, set[str]] = defaultdict(set)
    files_per_pid: dict[str, int] = defaultdict(int)

    kept = 0
    rejected = 0

    for path in staging.rglob("*"):

        if not path.is_file():
            continue

        if "RELS-EXT" not in path.name:
            continue

        try:
            tree = ET.parse(path)
        except ET.ParseError:
            rejected += 1
            continue

        root = tree.getroot()
        subject_pid: str | None = None

        for element in root.iter():
            about = element.attrib.get(RDF_ABOUT, "")
            if about.startswith(FEDORA_PREFIX):
                subject_pid = about[len(FEDORA_PREFIX):]
                break

        if subject_pid is None:
            rejected += 1
            continue

        # Subject-level filter: only keep RELS-EXT whose subject is a
        # collection in the authoritative inventory.
        if subject_pid not in collection_pids:
            rejected += 1
            continue

        kept += 1
        files_per_pid[subject_pid] += 1

        # Add every declared parent to the set.  Within-file duplicates
        # and across-file duplicates are both absorbed by set semantics.
        for element in root.iter(MEMBER_OF_TAG):
            resource = element.attrib.get(RDF_RESOURCE, "")
            if resource.startswith(FEDORA_PREFIX):
                parent_pid = resource[len(FEDORA_PREFIX):]
                parent_sets[subject_pid].add(parent_pid)

        # Ensure the subject appears in parent_sets even with no parents,
        # so downstream iteration finds it.
        parent_sets.setdefault(subject_pid, set())

    unresolved = sorted(
        pid for pid in collection_pids
        if pid not in files_per_pid
    )

    print(f"    RELS-EXT files kept (subject in inventory): {kept:,}")
    print(f"    RELS-EXT files rejected (subject not a collection): {rejected:,}")

    # Convert to deterministic sorted lists for downstream code.
    parent_map = {
        pid: sorted(parents)
        for pid, parents in parent_sets.items()
    }

    return parent_map, dict(files_per_pid), unresolved, kept


# ---------------------------------------------------------------------------
# Tree construction
# ---------------------------------------------------------------------------

def build_tree(
    collection_pids: set[str],
    parent_map: dict[str, list[str]],
) -> tuple[dict[str, list[str]], list[str]]:
    """Build child→parent edges and identify roots.

    Edges are deduplicated by set semantics.

    Roots are collection PIDs that either declare no parents at all or
    declare only parents that are not themselves in the collection
    inventory (i.e., references outside the collection tree).
    """

    child_sets: dict[str, set[str]] = defaultdict(set)

    for child, parents in parent_map.items():
        for parent in parents:
            if parent in collection_pids:
                child_sets[parent].add(child)

    children = {
        parent: sorted(kids)
        for parent, kids in child_sets.items()
    }

    roots: list[str] = []

    for pid in sorted(collection_pids):
        parents = parent_map.get(pid, [])
        in_inventory = [p for p in parents if p in collection_pids]
        if not in_inventory:
            roots.append(pid)

    return children, roots


# ---------------------------------------------------------------------------
# Cycle detection (iterative DFS)
# ---------------------------------------------------------------------------

def detect_cycles(
    collection_pids: list[str],
    children: dict[str, list[str]],
) -> list[list[str]]:
    """Return a list of cycle paths detected in the child graph.

    Uses the classic three-color DFS, implemented iteratively so that
    deep or pathological graphs do not exhaust the recursion limit.
    """

    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = defaultdict(lambda: WHITE)
    parent: dict[str, str | None] = {}
    cycles: list[list[str]] = []

    for start in collection_pids:

        if color[start] != WHITE:
            continue

        stack: list[tuple[str, int]] = [(start, 0)]
        parent[start] = None
        color[start] = GRAY

        while stack:

            node, idx = stack[-1]
            kids = children.get(node, [])

            if idx >= len(kids):
                color[node] = BLACK
                stack.pop()
                continue

            # Advance this frame's iterator.
            stack[-1] = (node, idx + 1)
            kid = kids[idx]

            if color[kid] == WHITE:
                parent[kid] = node
                color[kid] = GRAY
                stack.append((kid, 0))

            elif color[kid] == GRAY:
                # Reconstruct the cycle: walk parents from `node` back to `kid`.
                cycle: list[str] = [kid, node]
                step = node
                while parent.get(step) is not None and parent[step] != kid:
                    step = parent[step]
                    cycle.append(step)
                cycle.append(kid)
                cycles.append(list(reversed(cycle)))
            # BLACK → cross/forward edge in DAG; not a cycle.

    return cycles


# ---------------------------------------------------------------------------
# Subtree counts (iterative post-order DFS)
# ---------------------------------------------------------------------------

def compute_subtree_counts(
    roots: list[str],
    children: dict[str, list[str]],
    direct_counts: dict[str, int],
) -> dict[str, int]:

    subtree: dict[str, int] = {}

    for root in roots:

        if root in subtree:
            continue

        stack: list[tuple[str, int]] = [(root, 0)]

        while stack:

            node, idx = stack[-1]
            kids = children.get(node, [])

            if idx < len(kids):
                stack[-1] = (node, idx + 1)
                kid = kids[idx]
                if kid not in subtree:
                    stack.append((kid, 0))
                continue

            total = direct_counts.get(node, 0)
            for kid in kids:
                total += subtree.get(kid, 0)
            subtree[node] = total
            stack.pop()

    return subtree


# ---------------------------------------------------------------------------
# Depth map (iterative BFS)
# ---------------------------------------------------------------------------

def compute_depths(
    roots: list[str],
    children: dict[str, list[str]],
) -> dict[str, int]:
    """Return each PID's shortest-path depth from any root."""

    depth: dict[str, int] = {}
    queue: list[tuple[str, int]] = [(r, 0) for r in roots]
    head = 0

    for r in roots:
        depth[r] = 0

    while head < len(queue):

        node, d = queue[head]
        head += 1

        for kid in children.get(node, []):
            nd = d + 1
            existing = depth.get(kid)
            if existing is None or nd < existing:
                depth[kid] = nd
                queue.append((kid, nd))

    return depth


# ---------------------------------------------------------------------------
# Direct-count correlation with figshare.db
# ---------------------------------------------------------------------------

def load_direct_counts(
    db_path: Path,
    collection_pids: set[str],
) -> dict[str, int]:
    """Count objects per leaf collection PID.

    Uses the convention ``fsu:foo`` ↔ path component ``fsu_foo``.  Objects
    whose source_collection leaf does not match any PID in the inventory
    are counted into no collection (this is observable as the shortfall
    between the root subtree total and the migratable population).
    """

    counts: dict[str, int] = defaultdict(int)

    slug_to_pid = {
        pid.replace(":", "_"): pid for pid in collection_pids
    }

    if not db_path.exists():
        print(
            f"    WARNING: migration DB not found: {db_path} "
            f"(direct counts will be zero)"
        )
        return dict(counts)

    conn = sqlite3.connect(str(db_path))
    try:
        cursor = conn.execute(
            "SELECT source_collection FROM objects "
            "WHERE source_collection IS NOT NULL"
        )
        for (hierarchy,) in cursor:
            leaf = hierarchy.rstrip("/").rsplit("/", 1)[-1]
            pid = slug_to_pid.get(leaf)
            if pid is not None:
                counts[pid] += 1
    finally:
        conn.close()

    return dict(counts)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def render_ascii_tree(
    roots: list[str],
    children: dict[str, list[str]],
    direct_counts: dict[str, int],
    subtree_counts: dict[str, int],
) -> str:
    """Render a box-drawing ASCII tree.  Shared subtrees are shown wherever
    their parents place them; repeat occurrences are marked with a dagger."""

    lines: list[str] = []
    seen: set[str] = set()

    def walk(pid: str, prefix: str, is_last: bool, is_root: bool) -> None:
        connector = "" if is_root else ("└── " if is_last else "├── ")
        direct = direct_counts.get(pid, 0)
        subtotal = subtree_counts.get(pid, 0)
        marker = " †" if pid in seen else ""
        lines.append(
            f"{prefix}{connector}{pid}  "
            f"[direct={direct:,}]  (subtree={subtotal:,}){marker}"
        )
        seen.add(pid)

        kids = children.get(pid, [])
        if not kids:
            return

        new_prefix = (
            prefix
            if is_root
            else prefix + ("    " if is_last else "│   ")
        )
        for i, kid in enumerate(kids):
            walk(kid, new_prefix, i == len(kids) - 1, is_root=False)

    for i, root in enumerate(roots):
        walk(root, "", i == len(roots) - 1, is_root=True)

    if any(" †" in line for line in lines):
        lines.append("")
        lines.append("† = collection also appears under another parent; "
                     "shown once per occurrence.")

    return "\n".join(lines)


def render_markdown_tree(
    roots: list[str],
    children: dict[str, list[str]],
    direct_counts: dict[str, int],
    subtree_counts: dict[str, int],
) -> str:

    lines: list[str] = ["# Islandora Collection Tree", ""]

    def walk(pid: str, depth: int) -> None:
        direct = direct_counts.get(pid, 0)
        subtotal = subtree_counts.get(pid, 0)
        indent = "  " * depth
        lines.append(
            f"{indent}- `{pid}` — direct={direct:,}, subtree={subtotal:,}"
        )
        for kid in children.get(pid, []):
            walk(kid, depth + 1)

    for root in roots:
        walk(root, 0)

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Output writers
# ---------------------------------------------------------------------------

def write_outputs(
    out_dir: Path,
    collection_pids: list[str],
    parent_map: dict[str, list[str]],
    children: dict[str, list[str]],
    roots: list[str],
    direct_counts: dict[str, int],
    subtree_counts: dict[str, int],
    depth_map: dict[str, int],
    files_per_pid: dict[str, int],
    unresolved: list[str],
) -> None:

    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. ASCII tree
    (out_dir / "collection_tree.txt").write_text(
        render_ascii_tree(roots, children, direct_counts, subtree_counts)
        + "\n",
        encoding="utf-8",
    )

    # 2. Markdown tree
    (out_dir / "collection_tree.md").write_text(
        render_markdown_tree(
            roots, children, direct_counts, subtree_counts,
        ),
        encoding="utf-8",
    )

    # 3. Edges
    with (out_dir / "collection_edges.csv").open(
        "w", newline="", encoding="utf-8",
    ) as fh:
        writer = csv.writer(fh)
        writer.writerow(["child_pid", "parent_pid"])
        for child in sorted(parent_map):
            for parent in parent_map[child]:
                if parent in set(collection_pids):
                    writer.writerow([child, parent])

    # 4. Flat summary
    with (out_dir / "collection_summary.csv").open(
        "w", newline="", encoding="utf-8",
    ) as fh:
        writer = csv.writer(fh)
        writer.writerow([
            "pid",
            "depth",
            "direct_objects",
            "subtree_objects",
            "child_collections",
            "parent_count",
            "rels_ext_files",
        ])
        for pid in sorted(collection_pids):
            writer.writerow([
                pid,
                depth_map.get(pid, ""),
                direct_counts.get(pid, 0),
                subtree_counts.get(pid, 0),
                len(children.get(pid, [])),
                len(parent_map.get(pid, [])),
                files_per_pid.get(pid, 0),
            ])

    # 5. Multi-parent audit (post-deduplication)
    with (out_dir / "collection_multi_parent.csv").open(
        "w", newline="", encoding="utf-8",
    ) as fh:
        writer = csv.writer(fh)
        writer.writerow(["pid", "parent_count", "parent_pids"])
        for pid in sorted(parent_map):
            parents = parent_map[pid]
            if len(parents) > 1:
                writer.writerow([
                    pid,
                    len(parents),
                    ";".join(parents),
                ])

    # 6. Orphan audit (roots with no direct objects)
    with (out_dir / "collection_orphans.csv").open(
        "w", newline="", encoding="utf-8",
    ) as fh:
        writer = csv.writer(fh)
        writer.writerow([
            "pid",
            "direct_objects",
            "subtree_objects",
            "child_collections",
        ])
        for pid in sorted(roots):
            if direct_counts.get(pid, 0) == 0:
                writer.writerow([
                    pid,
                    0,
                    subtree_counts.get(pid, 0),
                    len(children.get(pid, [])),
                ])

    # 7. Unresolved inventory
    with (out_dir / "collection_unresolved.csv").open(
        "w", newline="", encoding="utf-8",
    ) as fh:
        writer = csv.writer(fh)
        writer.writerow(["pid"])
        for pid in unresolved:
            writer.writerow([pid])

    # 8. RELS-EXT fan-out
    with (out_dir / "collection_rels_ext_fanout.csv").open(
        "w", newline="", encoding="utf-8",
    ) as fh:
        writer = csv.writer(fh)
        writer.writerow(["pid", "rels_ext_files"])
        for pid, n in sorted(
            files_per_pid.items(), key=lambda x: (-x[1], x[0]),
        ):
            writer.writerow([pid, n])

    for name in (
        "collection_tree.txt",
        "collection_tree.md",
        "collection_edges.csv",
        "collection_summary.csv",
        "collection_multi_parent.csv",
        "collection_orphans.csv",
        "collection_unresolved.csv",
        "collection_rels_ext_fanout.csv",
    ):
        print(f"    Wrote: {out_dir / name}")


def write_cycle_file(out_dir: Path, cycles: list[list[str]]) -> Path:

    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "collection_cycles.csv"

    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["cycle_path"])
        for cycle in cycles:
            writer.writerow([" -> ".join(cycle)])

    return path


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:

    args = parse_args()

    collection_pids = load_collection_pids(args.collection_pids)
    pid_set = set(collection_pids)

    print(f"\n[1/5] Loaded {len(collection_pids):,} collection PIDs.")
    if collection_pids:
        print(f"      Sample:")
        for pid in collection_pids[:10]:
            print(f"        {pid}")

    staging = Path(tempfile.mkdtemp(
        prefix="rels_ext_tree_",
        dir=os.environ.get("TMPDIR", "/tmp"),
    ))

    try:
        print(
            f"\n[2/5] Downloading RELS-EXT RDF for "
            f"{len(collection_pids):,} collections..."
        )
        download_rels_ext(args.bucket, args.prefix, collection_pids, staging)

        print(
            f"\n[3/5] Parsing isMemberOfCollection relationships "
            f"(subject-filtered, globally deduplicated)..."
        )
        parent_map, files_per_pid, unresolved, kept = parse_rels_ext(
            staging, pid_set,
        )

        if files_per_pid:
            counts_sorted = sorted(files_per_pid.values(), reverse=True)
            multi_file = sum(1 for n in counts_sorted if n > 1)
            median = counts_sorted[len(counts_sorted) // 2]
            print(
                f"    Files per collection: "
                f"max={counts_sorted[0]}, "
                f"median={median}, "
                f"min={counts_sorted[-1]}"
            )
            print(
                f"    Collections with multiple RELS-EXT copies: "
                f"{multi_file:,}"
            )

        if unresolved:
            print(
                f"    WARNING: {len(unresolved)} collections had no "
                f"RELS-EXT located."
            )
            for pid in unresolved[:10]:
                print(f"      - {pid}")
            if len(unresolved) > 10:
                print(f"      ... plus {len(unresolved) - 10} more")

        print(f"\n[4/5] Building tree and correlating with migration database...")

        children, roots = build_tree(pid_set, parent_map)

        cycles = detect_cycles(collection_pids, children)
        if cycles:
            cycle_file = write_cycle_file(args.output_dir, cycles)
            print(
                f"\nERROR: Detected {len(cycles)} collection hierarchy "
                f"cycle(s). See {cycle_file}",
                file=sys.stderr,
            )
            return 3

        direct_counts = load_direct_counts(args.db, pid_set)
        subtree_counts = compute_subtree_counts(roots, children, direct_counts)
        depth_map = compute_depths(roots, children)

        # Relationship summary
        declares_parent = sum(1 for p in parent_map.values() if p)
        resolves_in_inv = len(pid_set) - len(roots)
        multi_parent = sum(1 for p in parent_map.values() if len(p) > 1)
        edge_count = sum(len(v) for v in children.values())

        print()
        print("    Relationship summary")
        print("    --------------------")
        print(
            f"    Declares any parent in RELS-EXT : {declares_parent:,}"
        )
        print(
            f"    No parent declared              : "
            f"{len(pid_set) - declares_parent:,}"
        )
        print(
            f"    Resolves to in-inventory parent : {resolves_in_inv:,}"
        )
        print(
            f"    Roots (no in-inventory parent)  : {len(roots):,}"
        )
        print(
            f"    Multi-parent collections        : {multi_parent:,}"
        )

        print()
        print("    Tree statistics")
        print("    ---------------")
        print(f"    Collections     : {len(collection_pids):,}")
        print(f"    Edges           : {edge_count:,}")
        print(
            f"    Max depth       : "
            f"{max(depth_map.values()) if depth_map else 0}"
        )
        total_direct = sum(direct_counts.values())
        root_subtotals = sum(subtree_counts.get(r, 0) for r in roots)
        print(f"    Total direct    : {total_direct:,}")
        print(f"    Root subtotals  : {root_subtotals:,}")

        if subtree_counts:
            largest_pid = max(subtree_counts, key=subtree_counts.get)
            print(
                f"    Largest subtree : {largest_pid} "
                f"({subtree_counts[largest_pid]:,} objects)"
            )

        print()
        print("    Top 25 collections by direct count")
        print("    ----------------------------------")
        for pid, count in sorted(
            direct_counts.items(), key=lambda x: (-x[1], x[0]),
        )[:25]:
            print(f"      {count:>8,}  {pid}")

        print(f"\n[5/5] Writing outputs to {args.output_dir}...")
        write_outputs(
            args.output_dir,
            collection_pids,
            parent_map,
            children,
            roots,
            direct_counts,
            subtree_counts,
            depth_map,
            files_per_pid,
            unresolved,
        )

    finally:
        if args.keep_rels_ext:
            print(f"\n(Retaining staging at: {staging})")
        else:
            shutil.rmtree(staging, ignore_errors=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())