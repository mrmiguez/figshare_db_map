#!/usr/bin/env python3
"""
Extract records whose notes field exceeds a length threshold.

For each such record:
  1. Write the notes content to <out-dir>/<pid-safe>/notes.txt
  2. Replace objects.notes with a placeholder pointing readers to notes.txt
  3. Record the operation in an audit CSV

Exit code 0 on success; non-zero if extraction and replacement don't balance.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import sqlite3
import sys
from pathlib import Path


DEFAULT_THRESHOLD = 10_000
DEFAULT_PLACEHOLDER = (
    "Long-form notes extracted to notes.txt alongside the object's assets. "
    "See migration README."
)


def pid_to_dirname(pid: str) -> str:
    """Convert fsu:123 → fsu_123 for filesystem safety."""
    return pid.replace(":", "_")


def main() -> int:

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path,
                        help="Directory to write per-PID notes subdirectories into.")
    parser.add_argument("--audit", required=True, type=Path,
                        help="Audit CSV listing every extracted record.")
    parser.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD)
    parser.add_argument("--placeholder", default=DEFAULT_PLACEHOLDER)
    parser.add_argument("--dry-run", action="store_true",
                        help="Report what would change without modifying the DB or writing files.")
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    args.audit.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(args.db))
    conn.row_factory = sqlite3.Row

    rows = conn.execute(
        "SELECT pid, notes FROM objects WHERE LENGTH(notes) > ? ORDER BY LENGTH(notes) DESC",
        (args.threshold,),
    ).fetchall()

    print(f"Records with notes > {args.threshold:,} chars: {len(rows)}")

    if not rows:
        conn.close()
        return 0

    with args.audit.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["pid", "note_length", "note_sha256",
                         "notes_txt_path", "action"])

        extracted = 0
        updated = 0

        for row in rows:
            pid = row["pid"]
            notes = row["notes"] or ""

            if not notes:
                continue

            dir_name = pid_to_dirname(pid)
            pid_dir = args.out_dir / dir_name
            notes_txt = pid_dir / "notes.txt"

            if args.dry_run:
                writer.writerow([pid, len(notes),
                                 hashlib.sha256(notes.encode("utf-8")).hexdigest(),
                                 str(notes_txt), "DRY_RUN"])
                continue

            pid_dir.mkdir(parents=True, exist_ok=True)
            notes_txt.write_text(notes, encoding="utf-8")

            # Verify round-trip
            readback = notes_txt.read_text(encoding="utf-8")
            if readback != notes:
                print(f"ERROR: round-trip mismatch for {pid}", file=sys.stderr)
                conn.close()
                return 2

            sha = hashlib.sha256(notes.encode("utf-8")).hexdigest()
            extracted += 1

            cur = conn.execute(
                "UPDATE objects SET notes = ? WHERE pid = ?",
                (args.placeholder, pid),
            )
            updated += cur.rowcount

            writer.writerow([pid, len(notes), sha, str(notes_txt), "EXTRACTED"])

        if not args.dry_run:
            if extracted != updated:
                print(f"ERROR: extracted {extracted} but updated {updated}",
                      file=sys.stderr)
                conn.rollback()
                conn.close()
                return 3
            conn.commit()

    conn.close()

    print(f"Extracted:  {extracted}")
    print(f"Updated:    {updated}")
    print(f"Audit:      {args.audit}")
    print(f"Output:     {args.out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())