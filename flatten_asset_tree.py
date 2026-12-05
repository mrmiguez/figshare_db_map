#!/usr/bin/env python3

import os
import re
import argparse
from pathlib import PurePosixPath

import boto3

SRCBUCK = os.environ["SRCBUCK"]
TGTBUCK = os.environ.get("TGTBUCK")

PID_RE = re.compile(
    r"(fsu_\d+)_(?:PDF|OBJ|MF0|MF1|DSMAP)",
    re.IGNORECASE
)

MODEL_ASSET_RE = re.compile(
    r"(fsu_\d+)_(MF0|MF1|DSMAP)",
    re.IGNORECASE
)

PARENT_PID_RE = re.compile(
    r"^fsu_\d+$",
    re.IGNORECASE
)


def parse_args():

    parser = argparse.ArgumentParser(
        description="Reorganize Islandora assets for Figshare ingest."
    )

    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually perform copy/download"
    )

    parser.add_argument(
        "--limit",
        type=int,
        help="Process at most N matching files"
    )

    parser.add_argument(
        "--local-root",
        help="Write flattened assets to local filesystem"
    )

    parser.add_argument(
        "--prefix",
        default=os.environ.get("PREFIX", ""),
        help=(
            "Restrict processing to an S3 prefix "
            "(default: PREFIX environment variable)"
        )
    )

    return parser.parse_args()


def iter_objects(bucket, prefix):

    if prefix:
        print(f"Scanning prefix: s3://{SRCBUCK}/{prefix}/")
        yield from bucket.objects.filter(Prefix=prefix)
    else:
        print(f"Scanning full bucket: s3://{SRCBUCK}/")
        yield from bucket.objects.all()


def main():

    args = parse_args()

    s3 = boto3.resource("s3")
    src_bucket = s3.Bucket(SRCBUCK)

    local_mode = bool(args.local_root)

    source_display = f"s3://{SRCBUCK}"
    if args.prefix:
        source_display += f"/{args.prefix}"

    if local_mode:

        print(f"SOURCE: {source_display}")
        print(f"TARGET: {args.local_root}")

    else:

        if not TGTBUCK:
            raise RuntimeError(
                "TGTBUCK must be defined for S3->S3 mode"
            )

        tgt_bucket = s3.Bucket(TGTBUCK)

        print(f"SOURCE: {source_display}")
        print(f"TARGET: s3://{TGTBUCK}")

    if not args.execute:
        print("\n*** DRY RUN ***\n")

    count = 0

    standard_asset_count = 0
    model_asset_count = 0
    matched_objects = 0

    for obj in iter_objects(src_bucket, args.prefix):

        key = obj.key
        filename = os.path.basename(key)

        match = PID_RE.search(filename)

        if not match:
            continue

        matched_objects += 1

        child_pid = match.group(1)

        is_model_asset = bool(
            MODEL_ASSET_RE.search(filename)
        )

        if is_model_asset:
            model_asset_count += 1
        else:
            standard_asset_count += 1

        parent_name = PurePosixPath(key).parent.name

        if PARENT_PID_RE.fullmatch(parent_name):
            destination_dir = parent_name
        else:
            destination_dir = child_pid

        extension = os.path.splitext(filename)[1]

        #
        # Preserve model-family filenames.
        #
        # Example:
        #
        # fsu_1026283_MF0.bin
        # fsu_1026283_MF1.jpg
        # fsu_1026283_DSMAP.json
        #

        if is_model_asset:

            destination_filename = filename

        else:

            #
            # Existing behavior:
            #
            # fsu_123456_OBJ.pdf
            # ->
            # fsu_123456.pdf
            #
            # fsu_123456_OBJ.mov
            # ->
            # fsu_123456.mov
            #

            destination_filename = (
                f"{child_pid}{extension}"
            )

        if local_mode:

            destination_path = os.path.join(
                args.local_root,
                destination_dir,
                destination_filename
            )

            print(
                f"s3://{SRCBUCK}/{key}\n"
                f" -> {destination_path}\n"
            )

            if args.execute:

                os.makedirs(
                    os.path.dirname(destination_path),
                    exist_ok=True
                )

                src_bucket.download_file(
                    key,
                    destination_path
                )

        else:

            destination_key = (
                f"{destination_dir}/"
                f"{destination_filename}"
            )

            print(
                f"s3://{SRCBUCK}/{key}\n"
                f" -> "
                f"s3://{TGTBUCK}/"
                f"{destination_key}\n"
            )

            if args.execute:

                tgt_bucket.copy(
                    {
                        "Bucket": SRCBUCK,
                        "Key": key,
                    },
                    destination_key
                )

        count += 1

        if count % 1000 == 0:

            print(
                f"Processed {count:,} files..."
            )

        if args.limit and count >= args.limit:

            print(
                f"\nReached limit of {args.limit:,} files."
            )

            break

    print()
    print("TRANSFER SUMMARY")
    print("----------------")
    print(f"Matched assets: {matched_objects:,}")
    print(f"Standard assets: {standard_asset_count:,}")
    print(f"MF0/MF1/DSMAP: {model_asset_count:,}")
    print(f"Total assets: {count:,}")

    if not args.execute:

        print(
            "\nNo assets copied (dry run mode)."
        )


if __name__ == "__main__":
    main()