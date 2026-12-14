"""Consistent archive snapshots + Nextcloud backup upload.

One snapshot/upload path shared by the live ``ArchiveService`` (see
``archive.backup`` in config.json) and ``tools/archive_backup.py``.

The SQLite online-backup API is used so snapshots are consistent while the
ingestor keeps writing. Snapshots are named per UTC day; uploading again on the
same day replaces that day's snapshot. ``keep`` prunes both the local
``archive/backups`` directory and the remote ``<base_path>/backups`` directory.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .nextcloud import NextcloudStore

log = logging.getLogger("archive.backup")

SNAPSHOT_PREFIX = "archive-"
SNAPSHOT_SUFFIX = ".db.zst"
MANIFEST_PREFIX = "manifest-"
MANIFEST_SUFFIX = ".json"


def make_snapshot(db: Path, out_dir: Path, *, stamp: str | None = None) -> tuple[Path, dict]:
    """Snapshot ``db`` into ``out_dir`` (zstd-compressed) plus a manifest."""
    db = Path(db)
    if not db.exists():
        raise FileNotFoundError(f"archive database not found: {db}")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = stamp or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    raw = out_dir / f"{SNAPSHOT_PREFIX}{stamp}.db"
    if raw.exists():
        raw.unlink()

    # sqlite3.Connection.backup() gives a consistent copy while writers are live.
    src = sqlite3.connect(str(db), timeout=60)
    dst = sqlite3.connect(str(raw))
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()

    c = sqlite3.connect(f"file:{raw}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    try:
        stats = {
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "schema_version": (c.execute(
                "select value from meta where key='schema_version'").fetchone() or [None])[0],
            "messages": c.execute("select count(*) from messages").fetchone()[0],
            "attachments": c.execute("select count(*) from attachments").fetchone()[0],
            "blobs": c.execute("select count(*) from blobs").fetchone()[0],
            "remote_blobs": c.execute(
                "select count(*) from blobs where state='remote'").fetchone()[0],
            "blob_bytes": c.execute(
                "select coalesce(sum(size_bytes),0) from blobs").fetchone()[0],
            "oldest": c.execute("select min(created_at) from messages").fetchone()[0],
            "newest": c.execute("select max(created_at) from messages").fetchone()[0],
        }
    finally:
        c.close()
        # A read-only open of a WAL-mode copy may still leave -wal/-shm files.
        for suffix in ("-wal", "-shm"):
            raw.with_name(raw.name + suffix).unlink(missing_ok=True)

    compressed = out_dir / f"{SNAPSHOT_PREFIX}{stamp}{SNAPSHOT_SUFFIX}"
    if compressed.exists():
        compressed.unlink()
    subprocess.run(["zstd", "-T0", "-10", "-q", "-f",
                    str(raw), "-o", str(compressed)], check=True)
    raw.unlink(missing_ok=True)
    stats["snapshot"] = compressed.name
    manifest = out_dir / f"{MANIFEST_PREFIX}{stamp}{MANIFEST_SUFFIX}"
    manifest.write_text(json.dumps(stats, indent=2, ensure_ascii=False))
    return compressed, {"stats": stats, "manifest": manifest}


def prune_local(out_dir: Path, keep: int) -> int:
    """Delete all but the newest ``keep`` local snapshots/manifests."""
    if keep <= 0:
        return 0
    removed = 0
    for pattern in (f"{SNAPSHOT_PREFIX}*{SNAPSHOT_SUFFIX}",
                    f"{MANIFEST_PREFIX}*{MANIFEST_SUFFIX}"):
        files = sorted(out_dir.glob(pattern))
        for p in files[:-keep]:
            p.unlink(missing_ok=True)
            removed += 1
    return removed


async def upload_snapshot(compressed: Path, manifest: Path,
                          nc: NextcloudStore) -> None:
    """Upload one snapshot + manifest into ``<base_path>/backups``."""
    base = f"{nc.base_path}/backups"
    await nc.ensure_dir(base)
    for local, remote in [
        (compressed, f"{base}/{compressed.name}"),
        (manifest, f"{base}/{manifest.name}"),
    ]:
        await nc.upload_file(local, remote)
        log.info("archive backup uploaded %s", remote)


async def prune_remote(nc: NextcloudStore, keep: int) -> int:
    """Delete all but the newest ``keep`` remote snapshots/manifests."""
    if keep <= 0:
        return 0
    base = f"{nc.base_path}/backups"
    await nc.ensure_dir(base)
    entries = await nc.list_dir(base)
    names = [e["name"] for e in entries
             if not e.get("is_dir") and e.get("name")]
    removed = 0
    for prefix, suffix in ((SNAPSHOT_PREFIX, SNAPSHOT_SUFFIX),
                           (MANIFEST_PREFIX, MANIFEST_SUFFIX)):
        group = sorted(n for n in names
                       if n.startswith(prefix) and n.endswith(suffix))
        for name in group[:-keep]:
            try:
                if await nc.delete(f"{base}/{name}"):
                    removed += 1
            except Exception as e:
                log.warning("could not prune remote backup %s: %s", name, e)
    return removed


async def backup_now(db_path: Path, out_dir: Path, nc_cfg: dict, keep: int,
                     *, upload: bool = True) -> dict:
    """Snapshot, compress, prune local, upload to Nextcloud, prune remote.

    The blocking snapshot/compression runs in a worker thread so the asyncio
    event loop keeps serving Discord events and HTTP requests.
    """
    compressed, info = await asyncio.to_thread(make_snapshot, db_path, out_dir)
    pruned_local = prune_local(out_dir, keep)
    result = {
        "snapshot": compressed.name,
        "path": str(compressed),
        "size_bytes": compressed.stat().st_size,
        "stats": info["stats"],
        "uploaded": False,
        "pruned_local": pruned_local,
        "pruned_remote": 0,
    }
    if not upload:
        return result

    nc = NextcloudStore(nc_cfg)
    async with nc:
        await upload_snapshot(compressed, info["manifest"], nc)
        result["uploaded"] = True
        result["pruned_remote"] = await prune_remote(nc, keep)
    return result
