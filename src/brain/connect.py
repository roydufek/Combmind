"""Pair this machine (or a harness on it) with a brain — v0.17.0, brain D-0067. Standard library only.

    brain-connect https://brain.example --name alex-laptop --kind collector     → shows a code; the owner approves it in the
                                                                                  console; the key goes straight into a file
    brain-connect --rotate --credentials ~/.config/brain/alex-laptop.json        → swap this machine's key for a new one

The key is NEVER printed. It is written to ~/.config/brain/<name>.json (mode 600) unless --credentials says otherwise.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

UA = "brain-connect/1"


def post(url: str, body: dict | None = None, token: str = "") -> dict:
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": UA,
                                          **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except ValueError:
            return {"error": f"HTTP {e.code}", "transient": e.code >= 500}
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError, ValueError) as e:
        return {"error": f"can't reach the brain ({e})", "transient": True}   # e.g. it is restarting — keep waiting


def default_path(name: str) -> Path:
    base = Path(os.environ.get("APPDATA") or Path.home() / ".config") / "brain"
    return base / f"{name}.json"


def write_private(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass                                                   # Windows: the file sits in the user's own profile


def pair(url: str, name: str, kind: str, scopes: str, path: Path | None, wait: int = 900) -> int:
    url = url.rstrip("/")
    start = post(f"{url}/pair/start", {"name": name, "kind": kind, **({"scopes": scopes} if scopes else {})})
    if "error" in start:
        print(f"Couldn't start pairing: {start['error']}", file=sys.stderr)
        return 2
    print(f"Ask the brain's owner to approve `{name}` in the console:\n  {start['approve_at']}\n"
          f"Code: {start['code']}   (it must match there; asked for: {', '.join(start['scopes'])})", flush=True)
    t0 = time.time()
    while time.time() - t0 < min(wait, start.get("expires_in", 900)):
        time.sleep(start.get("interval", 3))
        r = post(f"{url}/pair/poll", {"device_code": start["device_code"]})
        if r.get("transient"):
            continue                                           # brain restarting / network blip: the request is still there
        st = r.get("status")
        if st == "approved":
            path = path or default_path(r["name"])
            write_private(path, {"url": url, "name": r["name"], "kind": r["kind"], "scopes": r["scopes"], "token": r["token"]})
            print(f"Paired as `{r['name']}` ({', '.join(r['scopes'])}). Key saved to {path} — not shown.")
            return 0
        if st in ("denied", "expired", "unknown"):
            print(f"Pairing {st}.", file=sys.stderr)
            return 1
    print("Timed out waiting for approval.", file=sys.stderr)
    return 1


def rotate(path: Path) -> int:
    cred = json.loads(path.read_text(encoding="utf-8"))
    r = post(f"{cred['url']}/pair/rotate", token=cred["token"])
    if "token" not in r:
        print(f"Rotate failed: {r.get('error', 'unknown error')}", file=sys.stderr)
        return 1
    write_private(path, {**cred, "token": r["token"]})
    print(f"New key for `{cred['name']}` saved to {path} — the old one no longer works.")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("url", nargs="?", help="the brain's address, e.g. https://brain.example or http://100.64.0.5:8791")
    ap.add_argument("--name", help="this machine/harness, lowercase-dashes (e.g. alex-laptop, alex-laptop-claude)")
    ap.add_argument("--kind", default="collector", choices=["harness", "collector", "agent", "cli"])
    ap.add_argument("--scopes", default="", help="comma list to ask for (the owner decides): read,write,collect,admin")
    ap.add_argument("--credentials", type=Path, help="where to keep the key (default ~/.config/brain/<name>.json)")
    ap.add_argument("--rotate", action="store_true", help="swap the key in --credentials for a new one")
    a = ap.parse_args()
    if a.rotate:
        if not a.credentials:
            ap.error("--rotate needs --credentials")
        sys.exit(rotate(a.credentials))
    if not a.url or not a.name:
        ap.error("url and --name are required")
    sys.exit(pair(a.url, a.name, a.kind, a.scopes, a.credentials))


if __name__ == "__main__":
    main()
