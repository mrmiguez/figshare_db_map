#!/usr/bin/env python3
"""
build_collection_tree.py

Reconstruct the Islandora collection tree from Fedora RELS-EXT RDF and
emit human-parsable artifacts summarizing the hierarchy.

The authoritative collection inventory is the set of PIDs whose RELS-EXT
declares islandora:collectionCModel.  That inventory is produced by
process_metadata.sh step [9] and persisted to:

    <RUN_DIR>/audits/fedora_collection_pids.txt

Parent-child relationships between collections are resolved by parsing
each collection's RELS-EXT and following:

    fedora:isMemberOfCollection

Collection-to-leaf object correlation is done against the migration DB:

    objects.source_collection  (path string ending in fsu_<leaf>)
        ↔
    collection PID  (fsu:<leaf>)

Outputs (written to <RUN_DIR>/collection_tree/):

    collection_tree.txt       ASCII tree with direct/subtree counts
    collection_tree.md        Markdown nested-bullet tree
    collection_edges.csv      child_pid,parent_pid
    collection_summary.csv    pid,label,depth,direct,subtree,children

Usage:

    python3 build_collection_tree.py --run-dir /data/work/metadata_run_YYYYMMDDTHHMMSSZ

Optional overrides:

    --bucket         S3 bucket (default: $SRCBUCK)
    --prefix         S3 prefix (default: $PREFIX)
    --db             SQLite path (default: <RUN_DIR>/figshare.db)
    --collection-pids  Collection PID file (default: <RUN_DIR>/audits/fedora_collection_pids.txt)
    --output-dir     Output directory (default: <RUN_DIR>/collection_tree)
    --keep-rels-ext  Preserve the downloaded RELS-EXT RDF (default: remove on exit)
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


RDF_ABOUT     = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about"
RDF_RESOURCE  = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}resource"
FEDORA_PREFIX = "info:fedora/"
MEMBER_OF_TAG = "{info:fedora/fedora-system:def/relations-external#}isMemberOfCollection"


#----------------------------------------------------------------------------
# Cycle detection
#----------------------------------------------------------------------------

def detect_cycles(
    collection_pids: set[str],
    children: dict[str, list[str]],
) -> list[list[str]]:

    cycles: list[list[str]] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(pid: str, path: list[str]) -> None:

        if pid in visiting:
            try:
                start = path.index(pid)
                cycles.append(path[start:] + [pid])
            except ValueError:
                cycles.append(path + [pid])
            return

        if pid in visited:
            return

        visiting.add(pid)

        for child in children.get(pid, []):
            visit(child, path + [child])

        visiting.remove(pid)
        visited.add(pid)

    for pid in sorted(collection_pids):
        visit(pid, [pid])

    return cycles

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)

    parser.add_argument("--run-dir", required=True, type=Path,
                        help="Metadata run directory (parent of audits/, figshare.db).")

    parser.add_argument("--bucket", default=os.environ.get("SRCBUCK", ""),
                        help="S3 bucket (default: $SRCBUCK).")

    parser.add_argument("--prefix", default=os.environ.get("PREFIX", ""),
                        help="S3 prefix (default: $PREFIX).")

    parser.add_argument("--db", type=Path, default=None,
                        help="Migration database (default: <RUN_DIR>/figshare.db).")

    parser.add_argument("--collection-pids", type=Path, default=None,
                        help="Collection PID file "
                             "(default: <RUN_DIR>/audits/fedora_collection_pids.txt).")

    parser.add_argument("--output-dir", type=Path, default=None,
                        help="Output directory (default: <RUN_DIR>/collection_tree).")

    parser.add_argument("--keep-rels-ext", action="store_true",
                        help="Preserve downloaded RELS-EXT RDF for inspection.")

    args = parser.parse_args()

    if not args.run_dir.is_dir():
        parser.error(f"Run directory not found: {args.run_dir}")

    if not args.bucket:
        parser.error("S3 bucket not provided and $SRCBUCK is not set.")

    args.db              = args.db              or args.run_dir / "figshare.db"
    args.collection_pids = args.collection_pids or args.run_dir / "audits" / "fedora_collection_pids.txt"
    args.output_dir      = args.output_dir      or args.run_dir / "collection_tree"

    for required in (args.db, args.collection_pids):
        if not required.is_file():
            parser.error(f"Required file not found: {required}")

    return args


# ---------------------------------------------------------------------------
# RELS-EXT acquisition
# ---------------------------------------------------------------------------

def pid_to_s3_object_path(pid: str) -> str:
    """
    Islandora exports follow the convention: object PID fsu:foo is stored as
    .../fsu_foo/fsu_foo_RELS-EXT.rdf within some parent collection directory.

    Because we do not know the parent directory ahead of time, we rely on
    `aws s3 ls --recursive` with a filename filter to locate each file.
    This is the cheapest correct option: one targeted listing per PID would
    be slow, so instead we do one bulk recursive listing and then filter.
    """
    return pid.replace(":", "_")


def download_collection_rels_ext(
    bucket: str,
    prefix: str,
    collection_pids: list[str],
    staging_dir: Path,
) -> dict[str, Path]:
    """
    Download RELS-EXT RDF for each collection PID.

    Strategy: perform one bulk aws s3 sync restricted by --include patterns
    that match the collection PIDs we care about.  AWS CLI supports multiple
    --include flags; we chunk to stay below argv length limits.
    """
    s3_uri = f"s3://{bucket}"
    if prefix:
        s3_uri = f"{s3_uri}/{prefix.strip('/')}"

    print(f"    Source: {s3_uri}")
    print(f"    Collections to resolve: {len(collection_pids):,}")
    print(f"    Staging: {staging_dir}")

    # Chunk PIDs into groups so argv doesn't balloon.
    CHUNK = 200
    chunks = [collection_pids[i:i + CHUNK]
              for i in range(0, len(collection_pids), CHUNK)]

    staging_dir.mkdir(parents=True, exist_ok=True)

    for idx, chunk in enumerate(chunks, 1):
        includes = []
        for pid in chunk:
            stem = pid_to_s3_object_path(pid)
            includes.extend(["--include", f"*/{stem}/*RELS-EXT*"])

        cmd = [
            "aws", "s3", "cp", s3_uri, str(staging_dir),
            "--recursive", "--exclude", "*",
            *includes,
            "--only-show-errors",
        ]

        print(f"    Chunk {idx}/{len(chunks)} ({len(chunk)} PIDs)...")
        subprocess.run(cmd, check=True)

    # Build a map of pid -> RELS-EXT file path (first match wins)
    pid_to_rels: dict[str, Path] = {}
    for path in staging_dir.rglob("*RELS-EXT*"):
        if not path.is_file():
            continue
        # Stem convention: parent directory name is fsu_<leaf>
        parent = path.parent.name
        if parent.startswith("fsu_"):
            pid = "fsu:" + parent[len("fsu_"):]
            pid_to_rels.setdefault(pid, path)

    found = len(pid_to_rels)
    missing = [p for p in collection_pids if p not in pid_to_rels]

    print(f"    RELS-EXT located for {found:,} of {len(collection_pids):,} collections.")
    if missing:
        print(f"    WARNING: {len(missing)} collections had no RELS-EXT located.")
        for pid in missing[:10]:
            print(f"      - {pid}")
        if len(missing) > 10:
            print(f"      ... plus {len(missing) - 10} more")

    return pid_to_rels


# ---------------------------------------------------------------------------
# RELS-EXT parsing
# ---------------------------------------------------------------------------

def parse_parents(rels_ext_path: Path) -> list[str]:
    """
    Return the list of parent collection PIDs declared by
    fedora:isMemberOfCollection in a RELS-EXT file.
    """
    try:
        tree = ET.parse(rels_ext_path)
    except ET.ParseError as exc:
        print(f"    PARSE ERROR: {rels_ext_path}: {exc}", file=sys.stderr)
        return []

    parents: list[str] = []

    for element in tree.getroot().iter():
        if element.tag != MEMBER_OF_TAG:
            continue
        resource = element.attrib.get(RDF_RESOURCE, "")
        if resource.startswith(FEDORA_PREFIX):
            parents.append(resource[len(FEDORA_PREFIX):])

    return parents


# ---------------------------------------------------------------------------
# DB correlation
# ---------------------------------------------------------------------------

def pid_to_leaf_token(pid: str) -> str:
    """fsu:foo -> fsu_foo"""
    return pid.replace(":", "_")


def load_direct_counts(db_path: Path, collection_pids: set[str]) -> dict[str, int]:
    """
    For each collection PID, count objects in the DB whose source_collection
    path ends with the corresponding fsu_<leaf> token.

    This is correlation by convention, not by foreign key.  Collections that
    use a non-standard naming convention will show direct=0 and their
    descendants' subtree counts will still be correct via the hierarchy.
    """
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    counts: dict[str, int] = {pid: 0 for pid in collection_pids}

    # Fetch source_collection values once, correlate in Python.
    cursor.execute(
        "SELECT source_collection, COUNT(*) "
        "FROM objects "
        "WHERE source_collection IS NOT NULL "
        "GROUP BY source_collection"
    )

    # Build a token -> pid index for fast lookup
    token_to_pid = {pid_to_leaf_token(pid): pid for pid in collection_pids}

    for source_collection, n in cursor.fetchall():
        leaf = source_collection.rstrip("/").split("/")[-1]
        pid = token_to_pid.get(leaf)
        if pid:
            counts[pid] = counts.get(pid, 0) + n

    conn.close()
    return counts


# ---------------------------------------------------------------------------
# Tree construction
# ---------------------------------------------------------------------------

def build_tree(
    collection_pids: set[str],
    parent_map: dict[str, list[str]],
) -> tuple[dict[str, list[str]], list[str]]:
    """
    Return (children_map, roots).

    children_map[pid] = sorted list of child PIDs
    roots            = PIDs with no parent in the collection inventory
    """
    children: dict[str, list[str]] = defaultdict(list)
    has_parent: set[str] = set()

    for pid, parents in parent_map.items():
        for parent in parents:
            if parent in collection_pids:
                children[parent].append(pid)
                has_parent.add(pid)

    for pid, kids in children.items():
        kids.sort()

    roots = sorted(pid for pid in collection_pids if pid not in has_parent)
    return dict(children), roots


def compute_subtree_counts(
    roots: list[str],
    children: dict[str, list[str]],
    direct_counts: dict[str, int],
) -> dict[str, int]:
    """Recursively sum direct counts across each subtree."""
    subtree: dict[str, int] = {}
    visiting: set[str] = set()

    def visit(pid: str) -> int:

        if pid in visiting:
            raise RuntimeError(
                    f"Cycle detected while computing subtree counts: {pid}"
            )

        if pid in subtree:
            return subtree[pid]

        visiting.add(pid)

        total = direct_counts.get(pid, 0)
        for child in children.get(pid, []):
            total += visit(child)
        subtree[pid] = total
        
        visiting.remove(pid)

        return total

    for root in roots:
        visit(root)

    # Also cover any orphaned branches (parent not in inventory but non-root)
    for pid in direct_counts:
        if pid not in subtree:
            visit(pid)

    return subtree


def compute_depths(
    roots: list[str],
    children: dict[str, list[str]],
) -> dict[str, int]:
    depth: dict[str, int] = {}
    visiting: set[str] = set()

    def visit(pid: str, d: int) -> None:
      
        if pid in visiting:
            raise RuntimeError(
                    f"Cycle detected while computing depth: {pid}"
            )

        existing = depth.get(pid)

        if existing is not None:
            depth[pid] = min(existing, d)
        else:
            depth[pid] = d

        visiting.add(pid)

        for child in children.get(pid, []):
            visit(child, d + 1)

        visiting.remove(pid)

    for root in roots:
        visit(root, 0)

    return depth


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def render_ascii(
    roots: list[str],
    children: dict[str, list[str]],
    direct_counts: dict[str, int],
    subtree_counts: dict[str, int],
) -> str:
    lines: list[str] = []

    def label(pid: str) -> str:
        return (f"{pid}  "
                f"[direct={direct_counts.get(pid, 0):,}]  "
                f"(subtree={subtree_counts.get(pid, 0):,})")

    def walk(pid: str, prefix: str, is_last: bool, at_root: bool) -> None:
        if at_root:
            lines.append(label(pid))
            child_prefix = ""
        else:
            connector = "└── " if is_last else "├── "
            lines.append(f"{prefix}{connector}{label(pid)}")
            child_prefix = prefix + ("    " if is_last else "│   ")

        kids = children.get(pid, [])
        for i, child in enumerate(kids):
            walk(child, child_prefix, i == len(kids) - 1, at_root=False)

    for i, root in enumerate(roots):
        walk(root, "", i == len(roots) - 1, at_root=True)
        if i < len(roots) - 1:
            lines.append("")

    return "\n".join(lines) + "\n"


def render_markdown(
    roots: list[str],
    children: dict[str, list[str]],
    direct_counts: dict[str, int],
    subtree_counts: dict[str, int],
) -> str:
    lines: list[str] = ["# Islandora Collection Tree", ""]

    def walk(pid: str, depth: int) -> None:
        indent = "  " * depth
        lines.append(
            f"{indent}- **{pid}** — direct: {direct_counts.get(pid, 0):,}, "
            f"subtree: {subtree_counts.get(pid, 0):,}"
        )
        for child in children.get(pid, []):
            walk(child, depth + 1)

    for root in roots:
        walk(root, 0)

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Output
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
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. ASCII tree
    (out_dir / "collection_tree.txt").write_text(
        render_ascii(roots, children, direct_counts, subtree_counts),
        encoding="utf-8",
    )

    # 2. Markdown tree
    (out_dir / "collection_tree.md").write_text(
        render_markdown(roots, children, direct_counts, subtree_counts),
        encoding="utf-8",
    )

    # 3. Edges CSV
    with (out_dir / "collection_edges.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["child_pid", "parent_pid"])
        for pid in sorted(parent_map):
            for parent in parent_map[pid]:
                writer.writerow([pid, parent])

    # 4. Summary CSV
    with (out_dir / "collection_summary.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["pid", "depth", "direct_objects", "subtree_objects",
                         "child_collections", "parent_pids"])
        for pid in sorted(collection_pids):
            writer.writerow([
                pid,
                depth_map.get(pid, ""),
                direct_counts.get(pid, 0),
                subtree_counts.get(pid, 0),
                len(children.get(pid, [])),
                ";".join(parent_map.get(pid, [])),
            ])

    print(f"    Wrote: {out_dir}/collection_tree.txt")
    print(f"    Wrote: {out_dir}/collection_tree.md")
    print(f"    Wrote: {out_dir}/collection_edges.csv")
    print(f"    Wrote: {out_dir}/collection_summary.csv")

    #
    # Multi-parent audit
    #

    with (
        out_dir / "collection_multi_parent.csv"
    ).open("w", newline="", encoding="utf-8") as fh:

        writer = csv.writer(fh)

        writer.writerow(
            [
                "pid",
                "parent_count",
                "parent_pids",
            ]
        )

        for pid in sorted(parent_map):

            parents = parent_map.get(pid, [])

            if len(parents) > 1:

                writer.writerow(
                    [
                        pid,
                        len(parents),
                        ";".join(parents),
                    ]
                )

    #
    # Orphan audit
    #

    with (
        out_dir / "collection_orphans.csv"
    ).open("w", newline="", encoding="utf-8") as fh:

        writer = csv.writer(fh)

        writer.writerow(
            [
                "pid",
                "direct_objects",
                "subtree_objects",
                "child_collections",
            ]
        )

        for pid in sorted(collection_pids):

            is_root = not parent_map.get(pid)

            if (
                is_root
                and direct_counts.get(pid, 0) == 0
            ):

                writer.writerow(
                    [
                        pid,
                        direct_counts.get(pid, 0),
                        subtree_counts.get(pid, 0),
                        len(children.get(pid, [])),
                    ]
                )

    print(
        f"Wrote: {out_dir}/collection_multi_parent.csv"
    )

    print(
        f"Wrote: {out_dir}/collection_orphans.csv"
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    args = parse_args()

    print("=" * 60)
    print("COLLECTION TREE BUILDER")
    print("=" * 60)
    print(f"Run dir     : {args.run_dir}")
    print(f"DB          : {args.db}")
    print(f"PID file    : {args.collection_pids}")
    print(f"Bucket      : {args.bucket}")
    print(f"Prefix      : {args.prefix or '<none>'}")
    print(f"Output dir  : {args.output_dir}")
    print("=" * 60)

    # 1. Load collection PID inventory
    collection_pids = sorted(
        pid.strip() for pid in args.collection_pids.read_text(encoding="utf-8").splitlines()
        if pid.strip()
    )
    print(f"\n[1/5] Loaded {len(collection_pids):,} collection PIDs.")

    print(f"\\n Collection sample:")

    for pid in collection_pids[:10]:
        print(f"    {pid}")
    
    # 2. Download RELS-EXT RDF for each collection
    staging = Path(tempfile.mkdtemp(prefix="rels_ext_tree_", dir=os.environ.get("TMPDIR", "/tmp")))

    try:
        print(f"\n[2/5] Downloading RELS-EXT RDF for {len(collection_pids):,} collections...")
        pid_to_rels = download_collection_rels_ext(
            args.bucket, args.prefix, collection_pids, staging,
        )

        # 3. Parse parent relationships
        print(f"\n[3/5] Parsing isMemberOfCollection relationships...")
        parent_map: dict[str, list[str]] = {}
        for pid, path in pid_to_rels.items():
            parents = parse_parents(path)
            parent_map[pid] = parents

        for pid in collection_pids:
            parent_map.setdefault(pid, [])

        collections_with_parents = sum(
            1 for v in parent_map.values() if v
        )   

        collections_without_parents = (
            len(collection_pids) -
            collections_with_parents
        )

        multi_parent = [
            pid
            for pid, parents in parent_map.items()
            if len(parents) > 1
        ]

        if multi_parent:

            print()
            print(" Sample multi-parent collections:")

            for pid in multi_parent[:10]:
                print(
                    f"   {pid}: "
                    f"{'; '.join(parent_map[pid])}"
                )

        print()
        print(" Relationship Summary")
        print(" --------------------")
        print(
            f" Collections with parents: "
            f"{collections_with_parents:,}"
        )
        print(
            f" Collections without parents: "
            f"{collections_without_parents:,}"
        )
        print(
            f" Multi-parent collections: "
            f"{len(multi_parent):,}"
        )

        # 4. Correlate with DB
        print(f"\n[4/5] Correlating with migration database...")
        direct_counts = load_direct_counts(args.db, set(collection_pids))

        children, roots = build_tree(set(collection_pids), parent_map)

        cycles = detect_cycles(
                set(collection_pids),
                children,
        )

        if cycles:

            cycle_file = (
                args.output_dir /
                "collection_cycles.csv"
            )

            args.output_dir.mkdir(
                parents=True,
                exist_ok=True,
            )

            with cycle_file.open(
                "w",
                newline="",
                encoding="utf-8",
            ) as fh:

                writer = csv.writer(fh)

                writer.writerow(
                    [
                        "cycle_path",
                    ]
                )

                for cycle in cycles:
                    writer.writerow(
                        [
                            " -> ".join(cycle)
                        ]
                    )

            raise RuntimeError(
                f"Detected {len(cycles)} collection hierarchy cycle(s). "
                f"See {cycle_file}"
            )

        subtree_counts  = compute_subtree_counts(roots, children, direct_counts)
        depth_map       = compute_depths(roots, children)

        edge_count = sum(
            len(v)
            for v in children.values()
        )

        largest_pid = max(
            subtree_counts,
            key=subtree_counts.get,
        )

        print()
        print(" Tree Statistics")
        print(" ---------------")
        print(
            f" Collections: {len(collection_pids):,}"
        )
        print(
            f" Roots: {len(roots):,}"
        )
        print(
            f" Edges: {edge_count:,}"
        )
        print(
            f" Maximum depth: "
            f"{max(depth_map.values()) if depth_map else 0}"
        )
        print()
        print(
            f" Largest subtree:"
        )
        print(
            f"   {largest_pid}"
        )
        print(
            f"   {subtree_counts[largest_pid]:,} objects"
        )

        print(f"    Roots:                {len(roots):,}")
        print(f"    Max depth:            {max(depth_map.values()) if depth_map else 0}")
        print(f"    Total direct count:   {sum(direct_counts.values()):,}")
        print(f"    Root subtree totals:  {sum(subtree_counts.get(r, 0) for r in roots):,}")

        print()
        print(" Top Collections by Direct Count")
        print(" ------------------------------")

        for pid, count in sorted(
            direct_counts.items(),
            key=lambda x: x[1],
            reverse=True,
        )[:25]:

            print(
                f" {count:>8,}  {pid}"
            )

        # 5. Render artifacts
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
        )

    finally:
        if args.keep_rels_ext:
            print(f"\n    Preserving RELS-EXT staging dir: {staging}")
        else:
            shutil.rmtree(staging, ignore_errors=True)

    print("\n" + "=" * 60)
    print("DONE")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())

