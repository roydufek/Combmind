"""Upgrades (v0.26.4, T-0081 #9): a backup is taken automatically BEFORE a new version touches the data.

On start-up the brain compares its version with the one recorded in /data/version.json. When they differ (an upgrade or a
downgrade), it copies the databases that migrations may change into /data/backups/before-<new version>-<time>/ — the
records, the console data and the conversation archive — before anything opens them, then records the new version. The
last KEEP copies are kept. The first start of a fresh install has nothing to back up.

To roll back: stop the brain, copy the files from that folder over the ones in /data, start the previous image.
What to do before and after each release is in docs/UPGRADING.md.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import shutil
from pathlib import Path

log = logging.getLogger("brain.upgrade")
KEEP = 3
FILES = ("records.db", "console.db", "archive/archive.db")


def prepare(data: Path, version: str) -> dict:
    """Run before any database is opened. Returns what happened (also logged)."""
    from .jobs import _sqlite_copy
    data = Path(data)
    vfile = data / "version.json"
    try:
        prev = json.loads(vfile.read_text(encoding="utf-8")).get("version", "")
    except (OSError, ValueError):
        prev = ""
    have = [f for f in FILES if (data / f).is_file()]
    out: dict = {"from": prev or None, "to": version}
    if prev != version and have:
        root = data / "backups"
        dest = root / f"before-{version}-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}"
        dest.mkdir(parents=True, exist_ok=True)
        for f in have:
            _sqlite_copy(data / f, dest / Path(f).name)
        (dest / "FROM.txt").write_text(f"copied before {prev or 'an unrecorded version'} → {version}\n", encoding="utf-8")
        out["backup"] = str(dest)
        old = sorted((p for p in root.iterdir() if p.is_dir() and p.name.startswith("before-")),
                     key=lambda p: p.stat().st_mtime, reverse=True)
        for p in old[KEEP:]:
            shutil.rmtree(p, ignore_errors=True)
        log.info("upgrade %s → %s: databases copied to %s first", prev or "?", version, dest)
    if prev != version:
        data.mkdir(parents=True, exist_ok=True)
        tmp = vfile.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": version, "previous": prev or None,
                                   "at": dt.datetime.now().astimezone().isoformat(timespec="seconds")}), encoding="utf-8")
        tmp.replace(vfile)
    return out
