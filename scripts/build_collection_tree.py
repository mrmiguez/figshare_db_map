#!/usr/bin/env python3
"""
build_collection_tree.py

Reconstruct the Islandora collection hierarchy from Fedora RELS-EXT RDF
and emit human-parsable artifacts describing the tree.

Inputs:
    --run-dir     Path to a process_metadata.sh run directory.
                  Expected to contain:
                      audits/fedora_collection_pids.txt
                      figshare.db
    --output-dir  Where to write artifacts.
                  Default: <run-dir>/collection_tree

S3 inputs required via environment:
    SRCBUCK   Source bucket (e.g. migration-ir-1014030)
    PREFIX    Export prefix  (e.g. rrx-november)

Outputs (in <output-dir>):
    collection_tree.txt           ASCII box-drawing tree with counts
    collection_tree.md            Nested markdown bullets
    collection_edges.csv          child_pid, parent_pid
    collection_summary.csv        pid, depth, direct, subtree, child_count
    collection_multi_parent.csv   collections with >1 parent
    collection_orphans.csv        root collections with 0 direct objects
    collection_cycles.csv         (only if cycles detected)

Design notes:
    - RELS-EXT files are filtered after download so only files whose
      rdf:about subject is a known collection PID are parsed.
    - Tree walks are iterative to avoid Python recursion limits on
      deep or wide graphs.
    - Cycle detection runs before any subtree/depth computation.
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
from collections import defaultdict, deque
from pathlib import Path


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
FEDORA_RELS_NS = "info:fedora/fedora-system:def/relations-external#"

RDF_ABOUT = f"{{{RDF_NS}}}about"
RDF_RESOURCE = f"{{{RDF_NS}}}resource"
MEMBER_OF_TAG = f"{{{FEDORA_RELS_NS}}}isMemberOfCollection"

FEDORA_PREFIX = "info:fedora/"

CHUNK_SIZE = 200


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run-dir",
        required=True,
        type=Path,
        help="Path to the process_metadata.sh run directory.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Where to write artifacts. Default: <run-dir>/collection_tree",
    )
    parser.add_argument(
        "--collection-pids",
        type=Path,
        default=None,
        help="Override path to collection PID list. "
             "Default: <run-dir>/audits/fedora_collection_pids.txt",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Override path to figshare.db. Default: <run-dir>/figshare.db",
    )
    parser.add_argument(
        "--keep-rels-ext",
        action="store_true",
        help="Do not delete the staged RELS-EXT RDF after parsing.",
    )

    args = parser.parse_args()

    if args.output_dir is None:
        args.output_dir = args.run_dir / "collection_tree"
    if args.collection_pids is None:
        args.collection_pids = args.run_dir / "audits" / "fedora_collection_pids.txt"
    if args.db is None:
        args.db = args.run_dir / "figshare.db"

    return args


# ---------------------------------------------------------------------------
# Collection PID loading
# ---------------------------------------------------------------------------

def load_collection_pids(path: Path) -> list[str]:
    """Return a sorted list of collection PIDs from fedora_collection_pids.txt."""
    if not path.is_file():
        raise FileNotFoundError(f"Collection PID file not found: {path}")

    pids = set()
    with path.open("r", encoding="utf-8") as fh:
        for raw in fh:
            pid = raw.strip()
            if pid:
                pids.add(pid)

    return sorted(pids)


# ---------------------------------------------------------------------------
# RELS-EXT download (chunked S3 copy by include pattern)
# ---------------------------------------------------------------------------

def _pid_to_path_component(pid: str) -> str:
    """Convert fsu:foo to fsu_foo (Islandora path convention)."""
    return pid.replace(":", "_")


def download_rels_ext(
        collection_pids: list[str],
        staging: Path,
        srcbuck: str,
        prefix: str,
) -> None:
    """Stage RELS-EXT RDF for the given collection PIDs under `staging`.

    Uses chunked `aws s3 cp --recursive --exclude '*' --include <pattern>`
    to avoid command-line length limits.
    """
    staging.mkdir(parents=True, exist_ok=True)

    source = f"s3://{srcbuck}"
    if prefix:
        source = f"{source}/{prefix.strip('/')}"

    print(f"    Source: {source}")
    print(f"    Collections to resolve: {len(collection_pids):,}")
    print(f"    Staging: {staging}")

    total = len(collection_pids)
    num_chunks = (total + CHUNK_SIZE - 1) // CHUNK_SIZE

    for i in range(0, total, CHUNK_SIZE):
        chunk = collection_pids[i:i + CHUNK_SIZE]
        chunk_index = (i // CHUNK_SIZE) + 1
        print(f"    Chunk {chunk_index}/{num_chunks} ({len(chunk)} PIDs)...")

        cmd = [
            "aws", "s3", "cp",
            source,
            str(staging),
            "--recursive",
            "--exclude", "*",
            "--only-show-errors",
        ]
        for pid in chunk:
            component = _pid_to_path_component(pid)
            cmd.extend(["--include", f"*{component}*RELS-EXT*"])

        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            sys.stderr.write(result.stdout)
            sys.stderr.write(result.stderr)
            raise RuntimeError(
                f"aws s3 cp failed for chunk {chunk_index} (exit {result.returncode})"
            )


# ---------------------------------------------------------------------------
# RELS-EXT parsing — subject-filtered
# ---------------------------------------------------------------------------

def parse_rels_ext(
        staging: Path,
        collection_pids: set[str],
) -> tuple[dict[str, list[str]], dict[str, int], list[str]]:
    """Parse staged RELS-EXT RDF.

    Returns:
        parent_map       : pid -> list of parent pids (via isMemberOfCollection)
        files_per_pid    : pid -> count of RELS-EXT files seen for that pid
        unresolved_pids  : collection pids for which no RELS-EXT subject matched
    """
    parent_map: dict[str, list[str]] = defaultdict(list)
    files_per_pid: dict[str, int] = defaultdict(int)
    kept = 0
    rejected = 0
    parse_errors: list[tuple[Path, str]] = []

    for path in staging.rglob("*"):
        if not path.is_file():
            continue
        if "RELS-EXT" not in path.name:
            continue

        try:
            tree = ET.parse(path)
        except ET.ParseError as exc:
            parse_errors.append((path, str(exc)))
            continue

        root = tree.getroot()

        # Find the Description with an rdf:about that matches one of our
        # collection PIDs. Only then do we accept this file as describing a
        # collection.
        subject_pid = None
        for element in root.iter():
            about = element.attrib.get(RDF_ABOUT)
            if not about or not about.startswith(FEDORA_PREFIX):
                continue
            candidate = about[len(FEDORA_PREFIX):]
            if candidate in collection_pids:
                subject_pid = candidate
                break

        if subject_pid is None:
            rejected += 1
            continue

        kept += 1
        files_per_pid[subject_pid] += 1

        # Extract isMemberOfCollection targets within this document.
        parents_here: list[str] = []
        for element in root.iter(MEMBER_OF_TAG):
            resource = element.attrib.get(RDF_RESOURCE, "")
            if resource.startswith(FEDORA_PREFIX):
                parent_pid = resource[len(FEDORA_PREFIX):]
                parents_here.append(parent_pid)

        # Dedupe within this document while preserving order.
        seen: set[str] = set()
        for p in parents_here:
            if p not in seen:
                parent_map[subject_pid].append(p)
                seen.add(p)

    print(f"    RELS-EXT files kept (subject in inventory): {kept:,}")
    print(f"    RELS-EXT files rejected (subject not a collection): {rejected:,}")
    if parse_errors:
        print(f"    RELS-EXT parse errors: {len(parse_errors):,}")
        for path, err in parse_errors[:5]:
            print(f"        {path.name}: {err}")
        if len(parse_errors) > 5:
            print(f"        ... plus {len(parse_errors) - 5} more")

    # Ensure every collection PID has an entry (possibly empty).
    for pid in collection_pids:
        parent_map.setdefault(pid, [])

    unresolved = sorted(
        pid for pid in collection_pids if files_per_pid.get(pid, 0) == 0
    )

    return dict(parent_map), dict(files_per_pid), unresolved


# ---------------------------------------------------------------------------
# Tree construction
# ---------------------------------------------------------------------------

def build_children(
        collection_pids: set[str],
        parent_map: dict[str, list[str]],
) -> tuple[dict[str, list[str]], list[str]]:
    """Invert parent_map into children; identify roots.

    A root is a collection PID whose parent_map entry is empty, or whose
    only parents lie outside the collection inventory.
    """
    children: dict[str, list[str]] = defaultdict(list)
    for child, parents in parent_map.items():
        for parent in parents:
            if parent in collection_pids:
                children[parent].append(child)

    # Deterministic ordering for reproducible output.
    for pid in children:
        children[pid] = sorted(set(children[pid]))

    roots: list[str] = []
    for pid in collection_pids:
        parents = parent_map.get(pid, [])
        in_inventory = [p for p in parents if p in collection_pids]
        if not in_inventory:
            roots.append(pid)

    return dict(children), sorted(roots)


# ---------------------------------------------------------------------------
# Cycle detection (iterative)
# ---------------------------------------------------------------------------

def detect_cycles(
        collection_pids: set[str],
        children: dict[str, list[str]],
) -> list[list[str]]:
    """Iterative DFS cycle detection. Returns list of cycle paths."""
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {pid: WHITE for pid in collection_pids}
    cycles: list[list[str]] = []

    for start in sorted(collection_pids):
        if color[start] != WHITE:
            continue

        # Stack entries: (pid, child_iterator, path_index)
        stack: list[tuple[str, iter, int]] = []
        path: list[str] = []
        path_index: dict[str, int] = {}

        color[start] = GRAY
        path.append(start)
        path_index[start] = 0
        stack.append((start, iter(children.get(start, [])), 0))

        while stack:
            pid, it, _ = stack[-1]
            try:
                child = next(it)
            except StopIteration:
                color[pid] = BLACK
                stack.pop()
                path_index.pop(path.pop(), None)
                continue

            if color.get(child, WHITE) == GRAY:
                # Cycle found; record the loop starting from the first
                # occurrence of `child` in the current path.
                start_idx = path_index[child]
                cycles.append(path[start_idx:] + [child])
            elif color.get(child, WHITE) == WHITE:
                color[child] = GRAY
                path_index[child] = len(path)
                path.append(child)
                stack.append((child, iter(children.get(child, [])), 0))
            # BLACK children are already fully explored; ignore.

    return cycles


# ---------------------------------------------------------------------------
# Subtree counts and depth (both iterative)
# ---------------------------------------------------------------------------

def compute_subtree_counts(
        roots: list[str],
        children: dict[str, list[str]],
        direct_counts: dict[str, int],
) -> dict[str, int]:
    """Post-order iterative sum of direct counts into subtree totals."""
    subtree: dict[str, int] = {}

    for root in roots:
        # Iterative post-order via two-pass stack.
        order: list[str] = []
        stack: list[str] = [root]
        seen: set[str] = set()
        while stack:
            pid = stack.pop()
            if pid in seen:
                continue
            seen.add(pid)
            order.append(pid)
            for child in children.get(pid, []):
                if child not in seen:
                    stack.append(child)

        # Reverse order gives children-before-parents.
        for pid in reversed(order):
            total = direct_counts.get(pid, 0)
            for child in children.get(pid, []):
                total += subtree.get(child, 0)
            # Keep max in case of shared sub-DAGs (same child under two parents).
            prev = subtree.get(pid)
            if prev is None or total > prev:
                subtree[pid] = total

    return subtree


def compute_depths(
        roots: list[str],
        children: dict[str, list[str]],
) -> dict[str, int]:
    """BFS shortest-path depth from any root."""
    depth: dict[str, int] = {}
    queue: deque[tuple[str, int]] = deque()
    for root in roots:
        depth[root] = 0
        queue.append((root, 0))

    while queue:
        pid, d = queue.popleft()
        for child in children.get(pid, []):
            nd = d + 1
            if child not in depth or nd < depth[child]:
                depth[child] = nd
                queue.append((child, nd))

    return depth


# ---------------------------------------------------------------------------
# DB correlation
# ---------------------------------------------------------------------------

def load_direct_counts(
        db_path: Path,
        collection_pids: set[str],
) -> dict[str, int]:
    """Count objects per collection PID by matching the trailing component
    of objects.source_collection to pid-as-path (fsu:foo -> fsu_foo)."""
    if not db_path.is_file():
        print(f"    WARNING: DB not found at {db_path}; direct counts = 0")
        return {pid: 0 for pid in collection_pids}

    # Build pid-component -> pid map for O(1) lookup.
    component_to_pid = {_pid_to_path_component(pid): pid for pid in collection_pids}

    counts: dict[str, int] = defaultdict(int)
    con = sqlite3.connect(str(db_path))
    try:
        cur = con.cursor()
        cur.execute("SELECT source_collection FROM objects WHERE source_collection IS NOT NULL")
        for (sc,) in cur:
            if not sc:
                continue
            tail = sc.rstrip("/").rsplit("/", 1)[-1]
            pid = component_to_pid.get(tail)
            if pid is not None:
                counts[pid] += 1
    finally:
        con.close()

    return dict(counts)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def render_tree_text(
        roots: list[str],
        children: dict[str, list[str]],
        direct_counts: dict[str, int],
        subtree_counts: dict[str, int],
) -> str:
    """Render ASCII box-drawing tree with direct and subtree counts."""
    lines: list[str] = []

    def label(pid: str) -> str:
        direct = direct_counts.get(pid, 0)
        subtree = subtree_counts.get(pid, 0)
        return f"{pid}  [direct={direct:,}]  (subtree={subtree:,})"

    def emit(pid: str, prefix: str, is_last: bool, is_root: bool) -> None:
        if is_root:
            lines.append(label(pid))
            new_prefix = ""
        else:
            connector = "└── " if is_last else "├── "
            lines.append(f"{prefix}{connector}{label(pid)}")
            new_prefix = prefix + ("    " if is_last else "│   ")

        kids = children.get(pid, [])
        # Order children by subtree size desc, then by PID for stability.
        kids_sorted = sorted(
            kids,
            key=lambda c: (-subtree_counts.get(c, 0), c),
        )
        for i, child in enumerate(kids_sorted):
            emit(child, new_prefix, i == len(kids_sorted) - 1, False)

    # Order roots by subtree size desc for readability.
    roots_sorted = sorted(roots, key=lambda r: (-subtree_counts.get(r, 0), r))
    for i, root in enumerate(roots_sorted):
        if i > 0:
            lines.append("")
        emit(root, "", True, True)

    return "\n".join(lines) + "\n"


def render_tree_markdown(
        roots: list[str],
        children: dict[str, list[str]],
        direct_counts: dict[str, int],
        subtree_counts: dict[str, int],
) -> str:
    """Render nested-bullet Markdown version."""
    lines: list[str] = ["# Islandora Collection Tree", ""]

    def emit(pid: str, indent: int) -> None:
        direct = direct_counts.get(pid, 0)
        subtree = subtree_counts.get(pid, 0)
        lines.append(f"{'  ' * indent}- **{pid}** — direct: {direct:,}, subtree: {subtree:,}")
        kids = sorted(
            children.get(pid, []),
            key=lambda c: (-subtree_counts.get(c, 0), c),
        )
        for child in kids:
            emit(child, indent + 1)

    roots_sorted = sorted(roots, key=lambda r: (-subtree_counts.get(r, 0), r))
    for root in roots_sorted:
        emit(root, 0)
        lines.append("")

    return "\n".join(lines) + "\n"


def write_outputs(
        out_dir: Path,
        collection_pids: list[str],
        parent_map: dict[str, list[str]],
        children: dict[str, list[str]],
        roots: list[str],
        direct_counts: dict[str, int],
        subtree_counts: dict[str, int],
        depth_map: dict[str, int],
        unresolved: list[str],
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)

    # ASCII tree
    (out_dir / "collection_tree.txt").write_text(
        render_tree_text(roots, children, direct_counts, subtree_counts),
        encoding="utf-8",
    )

    # Markdown tree
    (out_dir / "collection_tree.md").write_text(
        render_tree_markdown(roots, children, direct_counts, subtree_counts),
        encoding="utf-8",
    )

    # Edges CSV
    with (out_dir / "collection_edges.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["child_pid", "parent_pid"])
        for child in sorted(parent_map):
            for parent in parent_map[child]:
                w.writerow([child, parent])

    # Summary CSV
    with (out_dir / "collection_summary.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["pid", "depth", "direct_count", "subtree_count", "child_count"])
        for pid in sorted(collection_pids):
            w.writerow([
                pid,
                depth_map.get(pid, ""),
                direct_counts.get(pid, 0),
                subtree_counts.get(pid, 0),
                len(children.get(pid, [])),
            ])

    # Multi-parent audit
    with (out_dir / "collection_multi_parent.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["pid", "parent_count", "parent_pids"])
        for pid in sorted(parent_map):
            parents = parent_map[pid]
            if len(parents) > 1:
                w.writerow([pid, len(parents), ";".join(parents)])

    # Orphan audit — root collections with no direct objects
    with (out_dir / "collection_orphans.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["pid", "direct_objects", "subtree_objects", "child_collections"])
        root_set = set(roots)
        for pid in sorted(root_set):
            if direct_counts.get(pid, 0) == 0:
                w.writerow([
                    pid,
                    0,
                    subtree_counts.get(pid, 0),
                    len(children.get(pid, [])),
                ])

    # Unresolved PIDs (no RELS-EXT located)
    if unresolved:
        with (out_dir / "collection_unresolved.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["pid"])
            for pid in unresolved:
                w.writerow([pid])

    print(f"    Wrote: {out_dir}/collection_tree.txt")
    print(f"    Wrote: {out_dir}/collection_tree.md")
    print(f"    Wrote: {out_dir}/collection_edges.csv")
    print(f"    Wrote: {out_dir}/collection_summary.csv")
    print(f"    Wrote: {out_dir}/collection_multi_parent.csv")
    print(f"    Wrote: {out_dir}/collection_orphans.csv")
    if unresolved:
        print(f"    Wrote: {out_dir}/collection_unresolved.csv")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    args = parse_args()

    srcbuck = os.environ.get("SRCBUCK", "").strip()
    prefix = os.environ.get("PREFIX", "").strip()
    if not srcbuck:
        print("ERROR: SRCBUCK must be set in the environment.", file=sys.stderr)
        return 2

    # 1. Load collection PIDs
    collection_pids = load_collection_pids(args.collection_pids)
    print(f"\n[1/5] Loaded {len(collection_pids):,} collection PIDs.")
    print("      Sample:")
    for pid in collection_pids[:10]:
        print(f"        {pid}")

    pid_set = set(collection_pids)

    # 2. Download RELS-EXT
    print(f"\n[2/5] Downloading RELS-EXT RDF for {len(collection_pids):,} collections...")
    staging = Path(tempfile.mkdtemp(
        prefix="rels_ext_tree_",
        dir=os.environ.get("TMPDIR", "/tmp"),
    ))

    try:
        download_rels_ext(collection_pids, staging, srcbuck, prefix)

        # 3. Parse, filtering to RELS-EXT whose subject is a collection PID
        print(f"\n[3/5] Parsing isMemberOfCollection relationships (subject-filtered)...")
        parent_map, files_per_pid, unresolved = parse_rels_ext(staging, pid_set)

        if unresolved:
            print(f"    WARNING: {len(unresolved)} collections had no matching RELS-EXT.")
            for pid in unresolved[:10]:
                print(f"        - {pid}")
            if len(unresolved) > 10:
                print(f"        ... plus {len(unresolved) - 10} more")

        # 4. Build tree, detect cycles, correlate with DB
        print(f"\n[4/5] Building tree and correlating with migration database...")
        children, roots = build_children(pid_set, parent_map)

        cycles = detect_cycles(pid_set, children)
        if cycles:
            args.output_dir.mkdir(parents=True, exist_ok=True)
            cycle_file = args.output_dir / "collection_cycles.csv"
            with cycle_file.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["cycle_path"])
                for cyc in cycles:
                    w.writerow([" -> ".join(cyc)])
            print(f"    ERROR: {len(cycles)} cycle(s) detected; see {cycle_file}")
            return 3

        direct_counts = load_direct_counts(args.db, pid_set)
        subtree_counts = compute_subtree_counts(roots, children, direct_counts)
        depth_map = compute_depths(roots, children)

        # Relationship summary
        with_parents = sum(1 for v in parent_map.values() if v)
        multi_parent = [pid for pid, v in parent_map.items() if len(v) > 1]

        print()
        print("    Relationship summary")
        print("    --------------------")
        print(f"    Collections with parents    : {with_parents:,}")
        print(f"    Collections without parents : {len(collection_pids) - with_parents:,}")
        print(f"    Multi-parent collections    : {len(multi_parent):,}")

        edge_count = sum(len(v) for v in children.values())
        max_depth = max(depth_map.values()) if depth_map else 0
        largest_pid = max(subtree_counts, key=subtree_counts.get) if subtree_counts else None

        print()
        print("    Tree statistics")
        print("    ---------------")
        print(f"    Roots                : {len(roots):,}")
        print(f"    Edges                : {edge_count:,}")
        print(f"    Maximum depth        : {max_depth}")
        print(f"    Total direct count   : {sum(direct_counts.values()):,}")
        print(f"    Root subtree totals  : {sum(subtree_counts.get(r, 0) for r in roots):,}")
        if largest_pid:
            print(f"    Largest subtree      : {largest_pid} ({subtree_counts[largest_pid]:,} objects)")

        print()
        print("    Top 25 collections by direct count")
        print("    ----------------------------------")
        for pid, count in sorted(direct_counts.items(), key=lambda x: -x[1])[:25]:
            print(f"    {count:>8,}  {pid}")

        # 5. Write artifacts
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
            unresolved,
        )

    finally:
        if args.keep_rels_ext:
            print(f"\n    RELS-EXT preserved at: {staging}")
        else:
            shutil.rmtree(staging, ignore_errors=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())

