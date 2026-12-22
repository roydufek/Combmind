"""Connections (v0.17.0, brain D-0066/D-0067): every harness, collector and agent that talks to the brain has its OWN key.

- A key is shown to nobody: a machine gets it by PAIRING. It asks (`brain-connect <url> --name <machine>`), gets a short code,
  the owner sees "<machine> wants to connect as a collector — code K7QF-M2XD" in the console and approves (choosing scopes);
  the machine's next poll receives the key and writes it straight to a mode-600 file. The brain stores only its SHA-256.
- Scopes: read (brief/search/get/entity), write (record/amend/state/send/resolve/project), collect (push conversations and
  project files for ITS OWN machine name), jobs (v0.26.0, "Run jobs": start/stop the brain's jobs — a curator run spends the
  brain's AI budget, so it also needs the owner's quoted words), admin (the admin tool: health, jobs, connections; includes
  jobs). Only the owner grants scopes, only in the console — an agent can never widen its own access.
- Revoke = that key stops working at once. Rotate = the machine swaps its key for a new one (old one dies), no human needed.
- The old shared BRAIN_TOKEN still works (read + write) until every harness has its own key; the console lists it.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SCOPES = ("read", "write", "collect", "jobs", "admin")
KINDS = ("harness", "collector", "agent", "cli")
DEFAULT_SCOPES = {"harness": ["read", "write"], "agent": ["read", "write"], "collector": ["collect"], "cli": ["read"]}
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"          # no 0/O, 1/I
PAIR_MINUTES = 15
MAX_PENDING = 10
PER_IP = (5, 600)                                              # at most 5 pairing requests per address per 10 minutes
TOUCH_EVERY = 60
LEGACY_ID = "shared-key"


class ConnError(ValueError):
    pass


def _now() -> int:
    return int(time.time())


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _code() -> str:
    c = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{c[:4]}-{c[4:]}"


def has(scopes, scope: str) -> bool:
    """v0.26.0: admin includes jobs."""
    scopes = set(scopes or [])
    return scope in scopes or (scope == "jobs" and "admin" in scopes)


def clean_scopes(scopes, allowed=SCOPES) -> list[str]:
    if isinstance(scopes, str):
        scopes = [s.strip() for s in scopes.split(",")]
    out = [s for s in SCOPES if s in set(scopes or []) and s in allowed]
    return out


class Connections:
    def __init__(self, data: Path, legacy_token: str = ""):
        self.db_path = Path(data) / "console.db"
        self.legacy = legacy_token or ""
        self._lock = threading.Lock()
        self._touched: dict[str, int] = {}
        self._ip_hits: dict[str, list[float]] = {}
        with self._con() as con:
            con.executescript("""
              CREATE TABLE IF NOT EXISTS connections(id TEXT PRIMARY KEY, name TEXT UNIQUE, kind TEXT, scopes TEXT,
                  token_hash TEXT UNIQUE, hint TEXT, created INTEGER, created_by TEXT, last_used INTEGER, last_ip TEXT,
                  note TEXT DEFAULT '');
              CREATE TABLE IF NOT EXISTS pairings(code TEXT PRIMARY KEY, device_hash TEXT UNIQUE, name TEXT, kind TEXT,
                  scopes TEXT, ip TEXT, agent TEXT, created INTEGER, expires INTEGER, status TEXT, granted TEXT,
                  decided_by TEXT, connection TEXT);
              CREATE TABLE IF NOT EXISTS conn_audit(ts INTEGER, who TEXT, action TEXT, detail TEXT);
            """)
            con.commit()

    @contextmanager
    def _con(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL")
            yield con
        finally:
            con.close()

    def _audit(self, con, who: str, action: str, detail: str = ""):
        con.execute("INSERT INTO conn_audit VALUES(?,?,?,?)", (_now(), who, action, detail[:500]))

    def note(self, who: str, action: str, detail: str = ""):
        """v0.26.0: log something a connection did with its access (a job it started, with the owner's words)."""
        with self._con() as con:
            self._audit(con, who, action, detail)
            con.commit()

    # ── verifying a key (every request) ─────────────────────────────────────────────────────────────────
    def verify(self, token: str, ip: str = "") -> dict | None:
        """The connection a key belongs to, or None. Never raises."""
        if not token:
            return None
        if self.legacy and hmac.compare_digest(token.encode(), self.legacy.encode()):
            return {"id": LEGACY_ID, "name": LEGACY_ID, "kind": "harness", "scopes": ["read", "write"], "legacy": True}
        if not token.startswith("brn_"):
            return None
        with self._con() as con:
            r = con.execute("SELECT * FROM connections WHERE token_hash=?", (_hash(token),)).fetchone()
            if not r:
                return None
            now = _now()
            if ip and now - self._touched.get(r["id"], 0) >= TOUCH_EVERY:      # calls without an address don't count
                self._touched[r["id"]] = now
                con.execute("UPDATE connections SET last_used=?, last_ip=? WHERE id=?", (now, ip[:64], r["id"]))
                con.commit()
            return self._row(r)

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        d.pop("token_hash", None)
        d["scopes"] = [s for s in (d.get("scopes") or "").split(",") if s]
        return d

    # ── the console / admin view ────────────────────────────────────────────────────────────────────────
    def list(self) -> list[dict]:
        with self._con() as con:
            rows = [self._row(r) for r in con.execute("SELECT * FROM connections ORDER BY created")]
        if self.legacy:
            rows.insert(0, {"id": LEGACY_ID, "name": "Shared key (BRAIN_TOKEN)", "kind": "harness", "scopes": ["read", "write"],
                            "legacy": True, "hint": "from the environment", "created": None, "last_used": None,
                            "note": "The old single key every local agent shares. Remove BRAIN_TOKEN from the compose once each "
                                    "harness has its own connection."})
        return rows

    def revoke(self, conn_id: str, who: str) -> bool:
        if conn_id == LEGACY_ID:
            raise ConnError("the shared key comes from BRAIN_TOKEN in the compose file — remove it there")
        with self._con() as con:
            r = con.execute("SELECT name FROM connections WHERE id=?", (conn_id,)).fetchone()
            if not r:
                return False
            con.execute("DELETE FROM connections WHERE id=?", (conn_id,))
            self._audit(con, who, "revoke", r["name"])
            con.commit()
        return True

    def set_scopes(self, conn_id: str, scopes, who: str) -> dict:
        """v0.26.0: the owner changes what an existing connection may do (console only) — e.g. grants "Run jobs"."""
        if conn_id == LEGACY_ID:
            raise ConnError("the shared key's access is fixed (read + write) — pair the harness to get its own key")
        granted = clean_scopes(scopes)
        if not granted:
            raise ConnError("choose at least one scope (or revoke the connection)")
        with self._con() as con:
            r = con.execute("SELECT * FROM connections WHERE id=?", (conn_id,)).fetchone()
            if not r:
                raise ConnError("no such connection")
            if r["scopes"] != ",".join(granted):
                con.execute("UPDATE connections SET scopes=? WHERE id=?", (",".join(granted), conn_id))
                self._audit(con, who, "access", f"{r['name']}: {r['scopes']} → {','.join(granted)}")
                con.commit()
            return self._row(con.execute("SELECT * FROM connections WHERE id=?", (conn_id,)).fetchone())

    def rename(self, conn_id: str, name: str, who: str) -> dict:
        name = name.strip().lower()
        if not NAME.match(name):
            raise ConnError("names are lowercase letters, digits and dashes (max 40)")
        with self._con() as con:
            try:
                con.execute("UPDATE connections SET name=? WHERE id=?", (name, conn_id))
            except sqlite3.IntegrityError:
                raise ConnError(f"a connection named {name!r} already exists") from None
            self._audit(con, who, "rename", f"{conn_id} → {name}")
            con.commit()
            return self._row(con.execute("SELECT * FROM connections WHERE id=?", (conn_id,)).fetchone())

    def rotate(self, token: str) -> str:
        """A machine swaps its own key: the old one stops working, the new one is returned (to that machine only)."""
        conn = self.verify(token)
        if not conn or conn.get("legacy"):
            raise ConnError("unknown key")
        new = "brn_" + secrets.token_urlsafe(32)
        with self._con() as con:
            con.execute("UPDATE connections SET token_hash=?, hint=? WHERE id=?", (_hash(new), new[-4:], conn["id"]))
            self._audit(con, conn["name"], "rotate", "")
            con.commit()
        return new

    # ── pairing ─────────────────────────────────────────────────────────────────────────────────────────
    def start_pairing(self, name: str, kind: str, scopes, ip: str = "", agent: str = "") -> dict:
        name, kind = (name or "").strip().lower(), (kind or "").strip().lower()
        if not NAME.match(name):
            raise ConnError("name: lowercase letters, digits and dashes, max 40 (e.g. the machine's name: alex-laptop)")
        if kind not in KINDS:
            raise ConnError(f"kind: one of {', '.join(KINDS)}")
        asked = clean_scopes(scopes) or DEFAULT_SCOPES[kind]
        now = time.time()
        with self._lock:
            hits = [t for t in self._ip_hits.get(ip, []) if now - t < PER_IP[1]]
            if len(hits) >= PER_IP[0]:
                raise ConnError("too many pairing requests from this address — wait a few minutes")
            self._ip_hits[ip] = hits + [now]
        device = secrets.token_urlsafe(32)
        with self._con() as con:
            con.execute("DELETE FROM pairings WHERE expires < ?", (_now(),))
            if con.execute("SELECT count(*) FROM pairings WHERE status='pending'").fetchone()[0] >= MAX_PENDING:
                raise ConnError("too many pairing requests are waiting — approve or deny them in the console first")
            code = _code()
            con.execute("INSERT INTO pairings(code, device_hash, name, kind, scopes, ip, agent, created, expires, status) "
                        "VALUES(?,?,?,?,?,?,?,?,?,'pending')",
                        (code, _hash(device), name, kind, ",".join(asked), ip[:64], agent[:200], _now(),
                         _now() + PAIR_MINUTES * 60))
            con.commit()
        return {"code": code, "device_code": device, "expires_in": PAIR_MINUTES * 60, "interval": 3, "scopes": asked}

    def pending(self) -> list[dict]:
        with self._con() as con:
            con.execute("DELETE FROM pairings WHERE expires < ?", (_now(),))
            con.commit()
            rows = con.execute("SELECT code, name, kind, scopes, ip, agent, created, expires FROM pairings "
                               "WHERE status='pending' ORDER BY created").fetchall()
        names = {c["name"] for c in self.list()}
        return [{**dict(r), "scopes": r["scopes"].split(","), "replaces": r["name"] in names} for r in rows]

    def awaiting(self) -> list[dict]:
        """Approved, but the machine hasn't collected its key yet (it polls every few seconds; if it never does, the request
        simply expires and nothing is created)."""
        with self._con() as con:
            rows = con.execute("SELECT name, kind, granted, expires FROM pairings WHERE status='approved' AND expires >= ? "
                               "ORDER BY created", (_now(),)).fetchall()
        return [{**dict(r), "granted": (r["granted"] or "").split(",")} for r in rows]

    def decide(self, code: str, approve: bool, who: str, scopes=None) -> dict:
        """The owner's answer (console only). Approving with a name that exists REPLACES that connection's key."""
        code = (code or "").strip().upper()
        with self._con() as con:
            r = con.execute("SELECT * FROM pairings WHERE code=? AND status='pending' AND expires >= ?", (code, _now())).fetchone()
            if not r:
                raise ConnError("no waiting request with that code (it may have expired — ask the machine to start again)")
            if not approve:
                con.execute("UPDATE pairings SET status='denied', decided_by=? WHERE code=?", (who, code))
                self._audit(con, who, "deny", f"{r['name']} ({r['kind']})")
                con.commit()
                return {"denied": r["name"]}
            granted = clean_scopes(scopes if scopes is not None else r["scopes"])
            if not granted:
                raise ConnError("choose at least one scope")
            con.execute("UPDATE pairings SET status='approved', granted=?, decided_by=? WHERE code=?",
                        (",".join(granted), who, code))
            self._audit(con, who, "approve", f"{r['name']} ({r['kind']}): {','.join(granted)}")
            con.commit()
            return {"approved": r["name"], "scopes": granted}

    def poll(self, device_code: str) -> dict:
        """The machine asks: still waiting / denied / expired / approved (+ its key, ONCE)."""
        with self._con() as con:
            r = con.execute("SELECT * FROM pairings WHERE device_hash=?", (_hash(device_code or ""),)).fetchone()
            if not r:
                return {"status": "unknown"}
            if r["status"] == "pending":
                return {"status": "expired"} if r["expires"] < _now() else {"status": "pending"}
            if r["status"] == "denied":
                con.execute("DELETE FROM pairings WHERE code=?", (r["code"],))
                con.commit()
                return {"status": "denied"}
            token = "brn_" + secrets.token_urlsafe(32)
            old = con.execute("SELECT id FROM connections WHERE name=?", (r["name"],)).fetchone()
            cid = old["id"] if old else "c_" + secrets.token_hex(4)
            con.execute("INSERT INTO connections(id, name, kind, scopes, token_hash, hint, created, created_by) "
                        "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, scopes=excluded.scopes, "
                        "token_hash=excluded.token_hash, hint=excluded.hint, created=excluded.created, "
                        "created_by=excluded.created_by",
                        (cid, r["name"], r["kind"], r["granted"], _hash(token), token[-4:], _now(), r["decided_by"]))
            con.execute("DELETE FROM pairings WHERE code=?", (r["code"],))
            self._audit(con, r["decided_by"] or "", "paired", f"{r['name']} ({r['kind']}): {r['granted']}")
            con.commit()
            return {"status": "approved", "token": token, "name": r["name"], "kind": r["kind"],
                    "scopes": r["granted"].split(",")}

    def audit_log(self, limit: int = 50) -> list[dict]:
        with self._con() as con:
            return [dict(r) for r in con.execute("SELECT * FROM conn_audit ORDER BY ts DESC, rowid DESC LIMIT ?", (limit,))]
