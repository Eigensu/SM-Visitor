#!/usr/bin/env python3
"""
Copy every stored photo from Cloudinary into the Cloudflare R2 bucket.

Records hold a provider-independent storage key - `sm-visitor/photos/<id>` -
so moving host needs no database writes at all. Each photo is copied to R2
under exactly its key, and once every key is present PHOTO_PROVIDER=r2 makes
the API sign links into the bucket instead of building Cloudinary URLs.

Run from the pantry app directory, with the Cloudinary account that currently
holds the photos in CLOUDINARY_CLOUD_NAME and the R2_* credentials set.
PHOTO_PROVIDER does not matter here, so this can run before the switch:

    cd apps/pantry

    # Report what is in R2 already and what would be copied. Nothing is written.
    python scripts/migrate_to_r2.py

    # Copy the missing photos.
    python scripts/migrate_to_r2.py --apply

The bucket is its own checkpoint: it is listed at the start of every run and
anything already there is skipped, so an interrupted run is resumed by running
it again. A dry run after --apply doubles as the final check - it should report
nothing left to copy before PHOTO_PROVIDER is switched.

The bytes are copied as Cloudinary stores them. Uploads were already
downscaled and re-encoded on the way into Cloudinary, so they are not
processed again here.
"""

import argparse
import asyncio
import os
import sys
from collections import Counter
from urllib.parse import quote

# ── Bootstrap: add pantry root to path ───────────────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

load_dotenv()

import httpx
from motor.motor_asyncio import AsyncIOMotorClient

from config import CLOUDINARY_CLOUD_NAME, R2_BUCKET
from utils.photo_urls import (
    is_gridfs_id,
    is_local_buffer_path,
    is_storage_key,
    is_unreachable_photo_url,
)
from utils.r2_storage import r2_storage

MONGODB_URL = os.getenv("MONGODB_URI", "mongodb://localhost:27017")
DATABASE_NAME = os.getenv("DATABASE_NAME", "sm_visitor")

PHOTO_FIELDS = [
    ("visitors", ["photo_url", "id_card_photo_url", "id_photo_url"]),
    ("visits", ["photo_snapshot_url", "id_photo_url"]),
]

# Downloads come from Cloudinary's CDN and uploads go to R2, neither of which
# minds this. Kept modest so a home connection is not saturated.
CONCURRENCY = 8

MISSING_FILE = "r2_migration_missing.txt"


def classify(value) -> str:
    """Bucket a stored value for the report."""
    if not isinstance(value, str) or not value.strip():
        return "empty"
    if is_storage_key(value):
        return "storage key (copied to R2)"
    if is_unreachable_photo_url(value):
        return "URL from a retired account (needs re-capture, skipped)"
    if is_gridfs_id(value):
        return "legacy GridFS id (skipped)"
    if is_local_buffer_path(value):
        return "legacy local path (skipped)"
    return "other URL (skipped)"


async def collect_keys(db) -> tuple[set[str], Counter]:
    """
    Every distinct storage key referenced by a record.

    One photo is commonly referenced by a visitor and by every visit that
    person has ever made, so this collapses those to a single copy.
    """
    keys: set[str] = set()
    summary: Counter = Counter()

    for collection_name, fields in PHOTO_FIELDS:
        projection = {field: 1 for field in fields}
        async for doc in db[collection_name].find({}, projection):
            for field in fields:
                value = doc.get(field)
                bucket = classify(value)
                if bucket == "empty":
                    continue
                summary[bucket] += 1
                if is_storage_key(value):
                    keys.add(value.strip())

    return keys, summary


def list_bucket() -> set[str]:
    """Every key already in the R2 bucket."""
    present: set[str] = set()
    paginator = r2_storage.client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=R2_BUCKET):
        for obj in page.get("Contents", []):
            present.add(obj["Key"])
    return present


def cloudinary_source_url(cloud: str, key: str) -> str:
    # The extension is always given, because Cloudinary reads whatever follows
    # the last dot as the format - and some public ids contain dots, e.g.
    # "WhatsApp Image 2026-01-27 at 22.43.04". Uploads were stored as JPEG, so
    # asking for .jpg returns the stored bytes untouched.
    return f"https://res.cloudinary.com/{cloud}/image/upload/{quote(key, safe='/')}.jpg"


async def copy_one(
    http: httpx.AsyncClient, cloud: str, key: str
) -> tuple[str, str, str]:
    """Copy one photo. Returns (outcome, key, detail)."""
    try:
        response = await http.get(cloudinary_source_url(cloud, key))
    except httpx.HTTPError as e:
        return "failed", key, f"download: {e}"

    if response.status_code == 404:
        return "missing", key, "not on Cloudinary"
    if response.status_code != 200:
        return "failed", key, f"download: HTTP {response.status_code}"

    content_type = response.headers.get("content-type", "image/jpeg").split(";")[0]
    if not content_type.startswith("image/"):
        return "failed", key, f"download: unexpected content type {content_type}"

    try:
        await asyncio.to_thread(r2_storage.put_object, key, response.content, content_type)
    except Exception as e:  # noqa: BLE001
        return "failed", key, f"upload: {e}"

    return "copied", key, f"{len(response.content) // 1024} KB"


async def copy_all(cloud: str, keys: list[str]) -> Counter:
    outcomes: Counter = Counter()
    missing: list[str] = []
    semaphore = asyncio.Semaphore(CONCURRENCY)

    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as http:

        async def bounded(key: str):
            async with semaphore:
                return await copy_one(http, cloud, key)

        tasks = [asyncio.create_task(bounded(key)) for key in keys]
        for done, task in enumerate(asyncio.as_completed(tasks), start=1):
            outcome, key, detail = await task
            outcomes[outcome] += 1
            if outcome == "copied":
                if done % 100 == 0 or done == len(keys):
                    print(f"  [{done}/{len(keys)}] copied {outcomes['copied']} so far")
            else:
                print(f"  [{outcome.upper()}] {key}: {detail}")
                if outcome == "missing":
                    missing.append(key)

    if missing:
        with open(MISSING_FILE, "w") as f:
            f.write("\n".join(sorted(missing)) + "\n")

    return outcomes


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Copy every stored photo from Cloudinary into R2."
    )
    parser.add_argument(
        "--apply", action="store_true", help="Copy the photos. Without it, only report."
    )
    parser.add_argument(
        "--from-cloud",
        default=CLOUDINARY_CLOUD_NAME,
        help="Cloudinary cloud name to copy from (default: CLOUDINARY_CLOUD_NAME)",
    )
    args = parser.parse_args()

    configured, error = r2_storage._is_configured()
    if not configured:
        print(f"[ERROR] {error}. Set the R2_* variables in .env and re-run.")
        sys.exit(1)
    if not args.from_cloud:
        print("[ERROR] No Cloudinary cloud name. Set CLOUDINARY_CLOUD_NAME or pass --from-cloud.")
        sys.exit(1)

    print(f"From:        Cloudinary {args.from_cloud}")
    print(f"To:          R2 bucket {R2_BUCKET}")
    print(f"MongoDB:     {DATABASE_NAME}")

    client = AsyncIOMotorClient(MONGODB_URL)
    db = client[DATABASE_NAME]
    await client.admin.command("ping")

    keys, summary = await collect_keys(db)
    client.close()

    print("\n=== Stored photo references ===")
    for bucket, count in sorted(summary.items(), key=lambda kv: -kv[1]):
        print(f"  {count:>5}  {bucket}")

    present = await asyncio.to_thread(list_bucket)
    to_copy = sorted(keys - present)

    print("\n=== R2 bucket ===")
    print(f"  {len(keys):>5}  distinct photos referenced")
    print(f"  {len(keys) - len(to_copy):>5}  already in R2")
    print(f"  {len(to_copy):>5}  still to copy")

    if not to_copy:
        print("\nEvery referenced photo is in R2. It is safe to set PHOTO_PROVIDER=r2.")
        return

    if not args.apply:
        print("\nDry run. Nothing was copied. Re-run with --apply to copy.")
        return

    print(f"\n=== Copying {len(to_copy)} photo(s) ===")
    outcomes = await copy_all(args.from_cloud, to_copy)

    print(f"\n{'=' * 55}")
    print(f"Copied:  {outcomes['copied']}")
    if outcomes["missing"]:
        print(f"Missing: {outcomes['missing']}  (not on Cloudinary - listed in {MISSING_FILE})")
    if outcomes["failed"]:
        print(f"Failed:  {outcomes['failed']}  (re-run to retry)")
    print(f"{'=' * 55}")

    if outcomes["failed"]:
        sys.exit(1)

    print("\nRun again without --apply to confirm nothing is left to copy.")
    if outcomes["missing"]:
        print("Missing photos are not on Cloudinary either, so they were already")
        print("broken; the apps show them as unavailable either way.")


if __name__ == "__main__":
    asyncio.run(main())
