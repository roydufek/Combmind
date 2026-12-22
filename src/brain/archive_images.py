"""Screenshots from past conversations → files + searchable descriptions (brain v2.3 groundwork, 2026-12-08).

    elsewhere: python -m brain.archive_images extract --ssh brain-host    (finds every base64 image in Claude Code session
                                                                           JSONL, dedupes by sha256, streams new ones + refs)
    in brain: python -m brain.archive_images receive                       (stdin tar → /data/archive/img + archive.db)
              python -m brain.archive_images describe [--limit N]           (Ollama vision; pasted screenshots first)

Descriptions are scrubbed for secrets; the model is told never to transcribe credentials. Idempotent: re-runs only add new
images / describe what's missing.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

from .scrub import scrub

EXT = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg", "image/gif": "gif", "image/webp": "webp"}
PROMPT = ("Describe this screenshot for a search index in 2-4 sentences: which app or screen it is, the key visible text "
          "(headings, error messages, names, settings), and what it shows or what is wrong. Plain prose, no lists. "
          "Never transcribe passwords, tokens, keys or other secrets — write [secret] instead.")


# ── extract (runs where the session files are) ─────────────────────────────────────────────────────────
def iter_images(root: Path, files=None):
    """Yield (sha, media_type, bytes, ref) for every base64 image in Claude Code JSONL under root (v0.17.3: or only in
    `files`, the sessions that changed — what the collectors pass)."""
    for f in sorted(files if files is not None else root.rglob("*.jsonl")):
        f = Path(f)
        rel = f.relative_to(root).as_posix()
        try:
            fh = open(f, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for n, ln in enumerate(fh, 1):
                if '"image"' not in ln:
                    continue
                try:
                    d = json.loads(ln)
                except ValueError:
                    continue
                msg = d.get("message") or {}
                content = msg.get("content")
                if not isinstance(content, list):
                    continue
                for it in content:
                    found = []
                    if isinstance(it, dict) and it.get("type") == "image":
                        found.append(("pasted", it))
                    elif isinstance(it, dict) and it.get("type") == "tool_result" and isinstance(it.get("content"), list):
                        found += [("tool", x) for x in it["content"] if isinstance(x, dict) and x.get("type") == "image"]
                    for kind, img in found:
                        src = img.get("source") or {}
                        if src.get("type") != "base64" or not src.get("data"):
                            continue
                        try:
                            raw = base64.b64decode(src["data"])
                        except ValueError:
                            continue
                        sha = hashlib.sha256(raw).hexdigest()
                        yield sha, src.get("media_type", "image/png"), raw, {
                            "sha": sha, "kind": kind, "file": rel, "line": n, "uuid": d.get("uuid"),
                            "session": d.get("sessionId"), "ts": d.get("timestamp"), "cwd": d.get("cwd"),
                            "entry_type": d.get("type")}


def build_tar(root: Path, known: set[str], fileobj, files=None) -> tuple[int, int]:
    refs, sent = [], set()
    with tarfile.open(fileobj=fileobj, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        for sha, media, raw, ref in iter_images(root, files):
            refs.append(ref)
            if sha in known or sha in sent:
                continue
            ti = tarfile.TarInfo(f"img/{sha}.{EXT.get(media, 'png')}")
            ti.size, ti.mtime, ti.mode = len(raw), int(time.time()), 0o640
            tar.addfile(ti, io.BytesIO(raw))
            sent.add(sha)
        blob = "\n".join(json.dumps(r) for r in refs).encode()
        ti = tarfile.TarInfo("refs.jsonl")
        ti.size, ti.mtime, ti.mode = len(blob), int(time.time()), 0o640
        tar.addfile(ti, io.BytesIO(blob))
    return len(sent), len(refs)


# ── archive db (in the brain container) ───────────────────────────────────────────────────────────────
def db(data: Path) -> sqlite3.Connection:
    (data / "archive" / "img").mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data / "archive" / "archive.db", timeout=10)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript("""
      CREATE TABLE IF NOT EXISTS images(sha TEXT PRIMARY KEY, ext TEXT, bytes INTEGER, first_seen TEXT);
      CREATE TABLE IF NOT EXISTS image_refs(sha TEXT, kind TEXT, file TEXT, line INTEGER, uuid TEXT, session TEXT, ts TEXT,
                                            cwd TEXT, entry_type TEXT, PRIMARY KEY(sha, file, line));
      CREATE TABLE IF NOT EXISTS image_descriptions(sha TEXT PRIMARY KEY, text TEXT, model TEXT, seconds REAL, created TEXT);
    """)
    return con


def known_shas(data: Path) -> set[str]:
    con = db(data)
    try:
        return {r[0] for r in con.execute("SELECT sha FROM images")}
    finally:
        con.close()


def receive(stream, data: Path) -> str:
    con = db(data)
    imgdir = data / "archive" / "img"
    new = refs = 0
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for m in tar:
            if not m.isfile():
                continue
            f = tar.extractfile(m)
            if m.name.startswith("img/") and "/" not in m.name[4:] and ".." not in m.name:
                name = m.name[4:]
                sha, _, ext = name.partition(".")
                if not (len(sha) == 64 and all(c in "0123456789abcdef" for c in sha) and ext in EXT.values()):
                    continue                                      # only <sha256>.<known ext> is ever written
                target = imgdir / sha[:2] / name
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(f.read())
                con.execute("INSERT OR IGNORE INTO images VALUES(?,?,?,?)", (sha, ext, m.size, time.strftime("%F %T")))
                new += 1
            elif m.name == "refs.jsonl":
                for ln in f.read().decode().splitlines():
                    r = json.loads(ln)
                    con.execute("INSERT OR REPLACE INTO image_refs VALUES(?,?,?,?,?,?,?,?,?)",
                                (r["sha"], r["kind"], r["file"], r["line"], r["uuid"], r["session"], r["ts"], r["cwd"],
                                 r["entry_type"]))
                    refs += 1
    con.commit()
    total = con.execute("SELECT count(*) FROM images").fetchone()[0]
    return f"received {new} new images, {refs} refs; archive holds {total} images"


# ── describe ──────────────────────────────────────────────────────────────────────────────────────────
def ollama_describe(url: str, model: str, raw: bytes, timeout=300) -> str:
    body = {"model": model, "stream": False, "think": False, "keep_alive": "30m",
            "options": {"temperature": 0.2, "num_predict": 350},
            "messages": [{"role": "user", "content": PROMPT, "images": [base64.b64encode(raw).decode()]}]}
    req = urllib.request.Request(url.rstrip("/") + "/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))["message"]["content"].strip()


def describe(data: Path, url: str, model: str, limit: int | None = None, log=print) -> int:
    con = db(data)
    todo = con.execute("""
        SELECT i.sha, i.ext, MIN(CASE r.kind WHEN 'pasted' THEN 0 ELSE 1 END) AS pri
        FROM images i LEFT JOIN image_refs r ON r.sha = i.sha
        WHERE i.sha NOT IN (SELECT sha FROM image_descriptions)
        GROUP BY i.sha ORDER BY pri, i.sha""").fetchall()
    if limit:
        todo = todo[:limit]
    log(f"{len(todo)} images to describe with {model} at {url}")
    done = fails = 0
    t_start = time.time()
    for sha, ext, pri in todo:
        raw = (data / "archive" / "img" / sha[:2] / f"{sha}.{ext}").read_bytes()
        t = time.time()
        try:
            text = scrub(ollama_describe(url, model, raw))
        except Exception as e:                                # Ollama down / timeout: back off, give up after 10 in a row
            fails += 1
            log(f"describe failed for {sha[:12]} ({e}); consecutive failures {fails}")
            if fails >= 10:
                log("too many consecutive failures — stopping (re-run later; done items are kept)")
                break
            time.sleep(min(60, 5 * fails))
            continue
        fails = 0
        con.execute("INSERT OR REPLACE INTO image_descriptions VALUES(?,?,?,?,?)",
                    (sha, text, model, round(time.time() - t, 1), time.strftime("%F %T")))
        con.commit()
        done += 1
        if done % 25 == 0:
            rate = (time.time() - t_start) / done
            log(f"{done}/{len(todo)} described ({'pasted' if pri == 0 else 'tool'} now), ~{rate:.1f}s each, "
                f"~{(len(todo) - done) * rate / 60:.0f} min left")
    log(f"finished: {done} described this run")
    return done


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("extract"); e.add_argument("--root", default=str(Path.home() / ".claude" / "projects"))
    e.add_argument("--ssh", required=True)
    sub.add_parser("receive")
    d = sub.add_parser("describe"); d.add_argument("--limit", type=int)
    d.add_argument("--ollama", default=os.environ.get("BRAIN_OLLAMA_URL", "http://localhost:11434"))
    d.add_argument("--model", default=os.environ.get("BRAIN_VISION_MODEL", "qwen2.5vl:7b"))
    sub.add_parser("known")
    a = ap.parse_args()
    data = Path(os.environ.get("BRAIN_DATA", "/data"))
    if a.cmd == "known":                                       # shas already on the server (so extract sends only new ones)
        print("\n".join(r[0] for r in db(data).execute("SELECT sha FROM images")))
    elif a.cmd == "receive":
        print(receive(sys.stdin.buffer, data))
    elif a.cmd == "describe":
        describe(data, a.ollama, a.model, a.limit, log=lambda s: print(time.strftime("%F %T"), s, flush=True))
    elif a.cmd == "extract":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        known = set(subprocess.run(["ssh", "-o", "BatchMode=yes", a.ssh, "docker exec brain python -m brain.archive_images known"],
                                   capture_output=True, text=True, check=True, creationflags=flags).stdout.split())
        proc = subprocess.Popen(["ssh", "-o", "BatchMode=yes", a.ssh, "docker exec -i brain python -m brain.archive_images receive"],
                                stdin=subprocess.PIPE, creationflags=flags)
        sent, refs = build_tar(Path(a.root), known, proc.stdin)
        proc.stdin.close()
        rc = proc.wait()
        print(f"sent {sent} new images ({refs} refs, {len(known)} already there) → {a.ssh} rc {rc}")
        sys.exit(rc)


if __name__ == "__main__":
    main()
