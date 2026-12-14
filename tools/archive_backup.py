#!/usr/bin/env python3
"""Create a consistent SQLite snapshot, compress it, and upload it to Nextcloud.

The running bot performs this automatically on startup and then every
``archive.backup.interval_hours`` (see app/archive/service.py). This CLI is for
manual/ad-hoc runs and accepts the same settings.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.archive.backup import backup_now  # noqa: E402
from app.config import CONFIG  # noqa: E402


def _nc_config() -> dict:
    nc = dict(CONFIG.archive.get("nextcloud") or {})
    if not nc.get("app_password"):
        secret = ROOT / ".secrets" / "nextcloud_app_password.json"
        if secret.exists():
            data = json.loads(secret.read_text())
            nc["username"] = nc.get("username") or data.get("loginName")
            nc["url"] = nc.get("url") or data.get("base")
            nc["app_password"] = data.get("appPassword")
    return nc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--keep", type=int, default=None)
    args = ap.parse_args()

    db = CONFIG.archive_dir / CONFIG.archive["database"]
    out_dir = CONFIG.archive_dir / "backups"
    keep = args.keep if args.keep is not None else int(CONFIG.archive.get("backup", {}).get("keep", 7))
    nc_cfg = _nc_config()
    do_upload = not args.no_upload
    if do_upload and not nc_cfg.get("app_password"):
        print("Nextcloud credentials missing; snapshot kept locally only")
        do_upload = False
    result = asyncio.run(backup_now(db, out_dir, nc_cfg, keep, upload=do_upload))
    print("snapshot:", result["path"], result["size_bytes"], "bytes")
    print(json.dumps(result["stats"], indent=2, ensure_ascii=False))
    if result["uploaded"]:
        print("uploaded to Nextcloud; pruned remote:", result["pruned_remote"])
    return 0 if (result["uploaded"] or not do_upload) else 1


if __name__ == "__main__":
    raise SystemExit(main())
