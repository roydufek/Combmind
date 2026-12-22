"""Send this machine's conversations and projects to a brain — v0.17.0 (brain D-0066/D-0067). Run it every ~10 minutes
with the OS scheduler (launchd / Task Scheduler / systemd timer); it sends only what changed.

    brain-collect --credentials ~/.config/brain/alex-laptop.json --projects ~/code
    brain-collect ... --codex none          (skip a source)        --dry-run   (count what would be sent, send nothing)

What goes: Claude Code sessions (~/.claude/projects) and Codex sessions (~/.codex/sessions) — secret-scrubbed HERE before they
leave — plus each project's instruction files and docs and Claude's memories (a mirror, swapped in whole on the brain).
The brain files everything under this key's machine name; it can't touch another machine's history.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from . import archive_images
from .archive import changed_threads
from .corpus import CorpusConfig
from .mirror import build_tar

UA = "brain-collect/1"
BATCH_BYTES = 32 << 20                       # one upload ≤ ~32 MB of JSON before gzip (a first run sends many)


class Brain:
    def __init__(self, cred: dict):
        self.url, self.token, self.name = cred["url"].rstrip("/"), cred["token"], cred["name"]

    def _req(self, method: str, path: str, data=None, headers=None, timeout=600):
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Authorization": f"Bearer {self.token}", "User-Agent": UA, **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                msg = json.load(e).get("error", "")
            except ValueError:
                msg = ""
            raise SystemExit(f"brain refused {path}: HTTP {e.code} {msg}") from None

    def get(self, path):
        return self._req("GET", path)

    def upload(self, path, fileobj, size: int, gz=False):
        h = {"Content-Type": "application/octet-stream", "Content-Length": str(size)}
        if gz:
            h["Content-Encoding"] = "gzip"
        return self._req("POST", path, data=fileobj, headers=h)


def send_threads(brain: Brain, roots: dict, dry: bool, changed_claude: list | None = None) -> str:
    known = {k: tuple(v) for k, v in brain.get("/collect/known")["known"].items()}
    sent = msgs = refused = 0
    buf, n_buf = tempfile.TemporaryFile(), 0
    gz = gzip.GzipFile(fileobj=buf, mode="wb")

    def flush(last=False):
        nonlocal buf, gz, n_buf, refused
        gz.close()                                     # gzip first (it writes its trailer into buf), then the file
        size = buf.tell()
        buf.seek(0)
        if n_buf and not dry:
            refused += brain.upload("/collect/threads", buf, size, gz=True).get("refused", 0)
        buf.close()
        if not last:
            buf, n_buf = tempfile.TemporaryFile(), 0
            gz = gzip.GzipFile(fileobj=buf, mode="wb")

    raw = 0
    for th, f, size, mtime in changed_threads(roots, brain.name, known):
        if changed_claude is not None and f.startswith("claude:"):
            changed_claude.append(Path(f[len("claude:"):]))
        line = (json.dumps({"thread": th, "file": f, "size": size, "mtime": mtime}) + "\n").encode()
        gz.write(line)
        raw += len(line)
        n_buf += 1
        sent += 1
        msgs += len(th["messages"])
        if raw >= BATCH_BYTES:
            flush()
            raw = 0
    flush(last=True)
    verb = "would send" if dry else "sent"
    return f"{verb} {sent} changed conversations ({msgs} messages)" + (f", {refused} refused" if refused else "")


def send_images(brain: Brain, claude_root: Path, files: list, dry: bool) -> str:
    """Screenshots in the sessions that changed (pasted or tool screenshots), deduped by SHA-256 against the brain."""
    if not files:
        return "no new screenshots"
    known = set(brain.get("/collect/images/known")["shas"])
    with tempfile.TemporaryFile() as f:
        sent, refs = archive_images.build_tar(claude_root, known, f, files)
        size = f.tell()
        f.seek(0)
        if dry or not refs:
            return f"{'would send' if dry else 'sent'} {sent} new screenshots ({refs} refs)"
        brain.upload("/collect/images", f, size)
    return f"sent {sent} new screenshots ({refs} refs)"


def send_mirror(brain: Brain, projects: Path, claude: Path, slug_root: str, dry: bool) -> str:
    s = brain.get("/collect/settings")
    cfg = CorpusConfig(projects, claude, s.get("hub", ""), set(s.get("private", [])), slug_root=slug_root)
    with tempfile.TemporaryFile() as f:
        man = build_tar(cfg, f)
        size = f.tell()
        f.seek(0)
        if dry:
            return f"would send {len(man['files'])} project files ({size // 1024} KB)"
        r = brain.upload("/collect/mirror", f, size)
    return f"sent {r.get('files', 0)} project files"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--credentials", type=Path, required=True, help="the file brain-connect wrote")
    ap.add_argument("--claude", default=str(Path.home() / ".claude" / "projects"), help="Claude Code sessions ('none' = skip)")
    ap.add_argument("--codex", default=str(Path.home() / ".codex" / "sessions"), help="Codex sessions ('none' = skip)")
    ap.add_argument("--projects", default="", help="the folder holding your projects ('' = don't send projects)")
    ap.add_argument("--slug-root", default="", help="the projects folder's real path if it's mounted elsewhere")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    cred = json.loads(a.credentials.read_text(encoding="utf-8"))
    brain = Brain(cred)
    changed: list = []
    out = [send_threads(brain, {"claude": Path(a.claude) if a.claude != "none" else "none",
                                "codex": Path(a.codex) if a.codex != "none" else "none"}, a.dry_run, changed)]
    if a.claude != "none":
        out.append(send_images(brain, Path(a.claude), changed, a.dry_run))
    if a.projects:
        out.append(send_mirror(brain, Path(a.projects).expanduser(), Path(a.claude), a.slug_root, a.dry_run))
    print(f"{brain.name}: " + "; ".join(out))


if __name__ == "__main__":
    main()
