"""Receive a mirror tar on stdin and swap it in atomically (runs INSIDE the brain container: `docker exec -i brain
python -m brain.receive`). Bad or incomplete tar → nothing changes. The server's refresher picks the new manifest up."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tarfile
from pathlib import Path



def receive(stream, data: Path, host: str = "") -> int:
    # Each host gets its own root `sources-<host>`. A push without a host lands in the original root `sources`, and so do
    # the pushes of BRAIN_LEGACY_MIRROR_HOST — an install from before v0.5 whose first machine still feeds that root.
    host, legacy = (host or "").strip().lower(), os.environ.get("BRAIN_LEGACY_MIRROR_HOST", "").strip().lower()
    name = "sources" if not host or host == legacy else f"sources-{host}"
    if not name.replace("-", "").isalnum():
        raise SystemExit(f"bad host name {host!r}")
    new, cur, old = data / f"{name}.new", data / name, data / f"{name}.old"
    for d in (new, old):
        shutil.rmtree(d, ignore_errors=True)
    new.mkdir(parents=True)
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        tar.extractall(new, filter="data")              # rejects absolute paths, '..', links outside, devices
    man_path = new / "manifest.json"
    if not man_path.is_file():
        shutil.rmtree(new, ignore_errors=True)
        raise SystemExit("incomplete mirror (no manifest.json) — kept the current one")
    man = json.loads(man_path.read_text(encoding="utf-8"))
    missing = [f["src"] for f in man.get("files", []) if not (new / f["src"]).is_file()]
    if missing:
        shutil.rmtree(new, ignore_errors=True)
        raise SystemExit(f"mirror missing {len(missing)} files (e.g. {missing[0]}) — kept the current one")
    if cur.exists():
        os.rename(cur, old)
    os.rename(new, cur)
    shutil.rmtree(old, ignore_errors=True)
    return len(man["files"])


def main():
    host = sys.argv[sys.argv.index("--host") + 1] if "--host" in sys.argv else ""
    n = receive(sys.stdin.buffer, Path(os.environ.get("BRAIN_DATA", "/data")), host)
    print(f"mirror swapped in ({host}): {n} files")


if __name__ == "__main__":
    main()
