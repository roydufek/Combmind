"""Push the brain markdown to the brain server's mirror (runs where the markdown lives — another machine than the brain's).

    python -m brain.mirror --docs ~/projects --claude-projects ~/.claude/projects --ssh brain-host
    python -m brain.mirror ... --out mirror.tar          (write the tar instead of sending it — tests / dry run)

Builds `manifest.json` (every file's project/kind/rel/mtime/size + the private-project list) and a tar of the files, then
streams it over `ssh <target> docker exec -i brain python -m brain.receive`. Settings (private list, exclusions) come from the
hub's brain.settings.json — unreadable settings = nothing is sent (fail closed).
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

from .corpus import CorpusConfig, discover


def build_tar(cfg: CorpusConfig, fileobj) -> dict:
    found = discover(cfg)
    files = []
    with tarfile.open(fileobj=fileobj, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        for path, (project, kind, rel) in sorted(found.items()):
            try:
                st = os.stat(path)
                data = Path(path).read_bytes()
            except OSError:
                continue
            # Stable, collision-free name inside the mirror (projects and memory slugs never share a prefix).
            src = f"f/{hashlib.sha1(f'{project}|{kind}|{rel}'.encode()).hexdigest()[:16]}/{Path(rel).name}"
            ti = tarfile.TarInfo(src)
            ti.size, ti.mtime, ti.mode = len(data), int(st.st_mtime), 0o640
            tar.addfile(ti, io.BytesIO(data))
            files.append({"src": src, "project": project, "kind": kind, "rel": rel,
                          "mtime": int(st.st_mtime), "size": len(data)})
        manifest = {"version": 1, "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "private": sorted(cfg.private),
                    "files": files}
        blob = json.dumps(manifest, indent=1).encode()
        ti = tarfile.TarInfo("manifest.json")
        ti.size, ti.mtime, ti.mode = len(blob), int(time.time()), 0o640
        tar.addfile(ti, io.BytesIO(blob))          # LAST: the receiver treats a tar without it as incomplete
    return manifest


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--docs", default=str(Path.home() / "Documents"))
    ap.add_argument("--claude-projects", default=str(Path.home() / ".claude" / "projects"))
    ap.add_argument("--hub", default=os.environ.get("BRAIN_HUB_PROJECT", ""))
    ap.add_argument("--ssh", help="ssh target (e.g. brain-host); the container `brain` there receives it")
    ap.add_argument("--out", help="write the tar to this file instead of sending it")
    ap.add_argument("--emit", action="store_true", help="write the tar to STDOUT (pipe it into `receive --host <this machine>`)")
    ap.add_argument("--private", help="comma list of private projects — used instead of the hub's brain.settings.json "
                                      "(a host without the hub: --private health)")
    ap.add_argument("--slug-root", default="", help="the real docs path when mounted elsewhere (memory slug mapping)")
    a = ap.parse_args()
    if a.private is not None:
        cfg = CorpusConfig(Path(a.docs), Path(a.claude_projects), a.hub,
                           {p.strip() for p in a.private.split(",") if p.strip()}, slug_root=a.slug_root)
    else:
        cfg = CorpusConfig.from_hub_settings(Path(a.docs), Path(a.claude_projects), a.hub)
        cfg.slug_root = a.slug_root
    if a.emit:
        m = build_tar(cfg, sys.stdout.buffer)
        print(f"emitted {len(m['files'])} files", file=sys.stderr)
        return
    if a.out:
        with open(a.out, "wb") as f:
            m = build_tar(cfg, f)
        print(f"wrote {a.out}: {len(m['files'])} files")
        return
    if not a.ssh:
        ap.error("--ssh or --out required")
    # No console window for ssh on Windows (the scheduled task runs under pythonw — no black flash every 15 min).
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(["ssh", "-o", "BatchMode=yes", a.ssh, "docker exec -i brain python -m brain.receive"],
                            stdin=subprocess.PIPE, stdout=sys.stdout, stderr=sys.stderr, creationflags=flags)
    m = build_tar(cfg, proc.stdin)
    proc.stdin.close()
    rc = proc.wait()
    print(f"sent {len(m['files'])} files → {a.ssh} (rc {rc})", file=sys.stderr)
    sys.exit(rc)


if __name__ == "__main__":
    main()
