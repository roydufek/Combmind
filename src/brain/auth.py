"""Sign-in for the console / chat viewer (v0.14.0, brain D-0064, T-0040) — built for a public install.

- First-time setup: until an owner account exists, every page goes to /setup, which needs a one-time SETUP CODE written to
  `<data>/setup-code.txt` (mode 600) — so nobody else on the network can claim a fresh brain. The code is deleted once used.
- Passwords: scrypt (salted, memory-hard). Login failures are throttled per user + address.
- Sessions: a random token in an HttpOnly, SameSite=Lax cookie (Secure when BRAIN_VIEWER_URL is https); only its SHA-256 is
  stored. Every state-changing request carries the session's CSRF token (header X-CSRF-Token).
- OIDC (authorization code + PKCE), configured in the settings page: issuer, client id, client secret, allowed groups/emails.
  The ID token comes straight from the issuer's token endpoint over TLS, so per OpenID Connect Core §3.1.3.7 the TLS check
  stands in for the signature check; iss, aud, exp, nonce (and the allow-list) are verified.
- Secrets at rest (the OIDC client secret): AES-GCM with a key from BRAIN_SECRET_KEY, else `<data>/.secret_key` (600) —
  put BRAIN_SECRET_KEY in the environment so a copy of the data folder alone can't decrypt them.

    python -m brain.auth reset-password <username>     (inside the container: prints nothing secret, asks on stdin)
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger("brain.auth")

COOKIE = "brain_session"
SESSION_DAYS = 14
MIN_PASSWORD = 12
SCRYPT = (2 ** 15, 8, 1)          # n, r, p — ~32 MB, ~100 ms
OIDC_KEYS = ("oidc_enabled", "oidc_label", "oidc_issuer", "oidc_client_id", "oidc_client_secret", "oidc_scopes",
             "oidc_allowed_groups", "oidc_allowed_emails", "password_login")
SECRET_KEYS = {"oidc_client_secret"}


class AuthError(ValueError):
    pass


def _now() -> int:
    return int(time.time())


# ── passwords ──────────────────────────────────────────────────────────────────────────────────────────
def hash_password(pw: str) -> str:
    n, r, p = SCRYPT
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             maxmem=64 * 1024 * 1024, dklen=32)
        return hmac.compare_digest(got, base64.b64decode(dk))
    except Exception:
        return False


def password_problem(pw: str) -> str | None:
    if len(pw) < MIN_PASSWORD:
        return f"at least {MIN_PASSWORD} characters"
    if len(set(pw)) < 5:
        return "too repetitive"
    return None


# ── secrets at rest ────────────────────────────────────────────────────────────────────────────────────
def _master_key(data: Path) -> bytes:
    env = os.environ.get("BRAIN_SECRET_KEY", "").strip()
    if env:
        if len(env) < 32:
            raise SystemExit("BRAIN_SECRET_KEY must be at least 32 characters")
        return hashlib.sha256(b"brain-secret-key\0" + env.encode()).digest()
    f = data / ".secret_key"
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as h:
            h.write(secrets.token_bytes(32))
        log.warning("generated %s — set BRAIN_SECRET_KEY instead so a copy of the data folder can't decrypt secrets", f)
    return hashlib.sha256(b"brain-secret-key\0" + f.read_bytes()).digest()


def encrypt(key: bytes, plain: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    return "v1:" + base64.b64encode(nonce + AESGCM(key).encrypt(nonce, plain.encode(), b"brain-settings")).decode()


def decrypt(key: bytes, blob: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not blob.startswith("v1:"):
        raise AuthError("unknown secret format")
    raw = base64.b64decode(blob[3:])
    return AESGCM(key).decrypt(raw[:12], raw[12:], b"brain-settings").decode()


# ── the store ──────────────────────────────────────────────────────────────────────────────────────────
class Auth:
    def __init__(self, data: Path):
        self.data = Path(data)
        self.db_path = self.data / "console.db"
        self.key = _master_key(self.data)
        self._lock = threading.Lock()
        self._fails: dict[str, tuple[int, float]] = {}
        self._discovery: dict[str, tuple[float, dict]] = {}
        with self._con() as con:
            con.executescript("""
              CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE, pw_hash TEXT, email TEXT,
                  source TEXT, role TEXT, created INTEGER, last_login INTEGER);
              CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id INTEGER, csrf TEXT, created INTEGER,
                  expires INTEGER, last_seen INTEGER, ip TEXT, agent TEXT, via TEXT);
              CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT, encrypted INTEGER DEFAULT 0, updated INTEGER);
              CREATE TABLE IF NOT EXISTS pending(state TEXT PRIMARY KEY, verifier TEXT, nonce TEXT, created INTEGER, next TEXT);
              CREATE TABLE IF NOT EXISTS audit(ts INTEGER, username TEXT, action TEXT, detail TEXT);
            """)
            con.commit()
        os.chmod(self.db_path, 0o600)
        if self.needs_setup():
            self._write_setup_code()

    @contextmanager
    def _con(self):
        self.data.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL")
            yield con
        finally:
            con.close()

    def audit(self, username: str, action: str, detail: str = ""):
        with self._con() as con:
            con.execute("INSERT INTO audit VALUES(?,?,?,?)", (_now(), username, action, detail[:500]))
            con.commit()

    # setup ──────────────────────────────────────────────────────────────────────────────────────────
    def needs_setup(self) -> bool:
        with self._con() as con:
            return con.execute("SELECT count(*) FROM users").fetchone()[0] == 0

    @property
    def setup_file(self) -> Path:
        return self.data / "setup-code.txt"

    def _write_setup_code(self):
        if self.setup_file.exists():
            return
        code = "-".join(secrets.token_hex(3) for _ in range(3))
        fd = os.open(self.setup_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as h:
            h.write(code + "\n")
        log.warning("FIRST-TIME SETUP: open the console's /setup page and enter the code in %s "
                    "(docker exec <container> cat %s)", self.setup_file, self.setup_file)

    def setup(self, code: str, username: str, password: str) -> dict:
        if not self.needs_setup():
            raise AuthError("setup is already done")
        try:
            want = self.setup_file.read_text().strip()
        except OSError:
            raise AuthError("no setup code on file — restart the brain to make a new one")
        if not hmac.compare_digest(code.strip().lower(), want.lower()):
            self._fail("setup")
            raise AuthError("wrong setup code")
        user = self.create_user(username, password, role="owner")
        self.setup_file.unlink(missing_ok=True)
        self.audit(username, "setup", "owner account created")
        return user

    # users ──────────────────────────────────────────────────────────────────────────────────────────
    def create_user(self, username: str, password: str | None, role: str = "owner", email: str = "",
                    source: str = "local") -> dict:
        username = username.strip()
        if not username or len(username) > 64 or any(c.isspace() for c in username):
            raise AuthError("username: 1–64 characters, no spaces")
        if source == "local":
            problem = password_problem(password or "")
            if problem:
                raise AuthError(f"password: {problem}")
        with self._lock, self._con() as con:
            if con.execute("SELECT 1 FROM users WHERE lower(username)=lower(?)", (username,)).fetchone():
                raise AuthError("that username exists")
            con.execute("INSERT INTO users(username, pw_hash, email, source, role, created) VALUES(?,?,?,?,?,?)",
                        (username, hash_password(password) if password else "", email, source, role, _now()))
            con.commit()
        return self.user(username)

    def user(self, username: str) -> dict | None:
        with self._con() as con:
            r = con.execute("SELECT id, username, email, source, role, created, last_login FROM users "
                            "WHERE lower(username)=lower(?)", (username,)).fetchone()
        return dict(r) if r else None

    def set_password(self, username: str, password: str, current: str | None = None):
        with self._con() as con:
            r = con.execute("SELECT pw_hash FROM users WHERE lower(username)=lower(?)", (username,)).fetchone()
        if not r:
            raise AuthError("no such user")
        if current is not None and not check_password(current, r["pw_hash"] or ""):
            raise AuthError("current password is wrong")
        problem = password_problem(password)
        if problem:
            raise AuthError(f"password: {problem}")
        with self._lock, self._con() as con:
            con.execute("UPDATE users SET pw_hash=? WHERE lower(username)=lower(?)", (hash_password(password), username))
            con.commit()
        self.audit(username, "password changed")

    # login throttling ───────────────────────────────────────────────────────────────────────────────
    def _fail(self, key: str):
        n, _ = self._fails.get(key, (0, 0))
        self._fails[key] = (n + 1, time.time())

    def _locked(self, key: str) -> int:
        n, t = self._fails.get(key, (0, 0))
        if n < 5:
            return 0
        wait = min(60 * 2 ** (n - 5), 900) - (time.time() - t)
        return int(wait) if wait > 0 else 0

    def login(self, username: str, password: str, ip: str) -> dict:
        key = f"{username.lower()}|{ip}"
        wait = self._locked(key)
        if wait:
            raise AuthError(f"too many failed attempts — wait {wait} s")
        if self.setting("password_login", "on") == "off":
            raise AuthError("password sign-in is switched off — use single sign-on")
        with self._con() as con:
            r = con.execute("SELECT username, pw_hash FROM users WHERE lower(username)=lower(?)", (username,)).fetchone()
        if not r or not r["pw_hash"] or not check_password(password, r["pw_hash"]):
            self._fail(key)
            raise AuthError("wrong username or password")
        self._fails.pop(key, None)
        return self.user(r["username"])

    # sessions ───────────────────────────────────────────────────────────────────────────────────────
    def new_session(self, user: dict, ip: str, agent: str, via: str) -> str:
        token = secrets.token_urlsafe(32)
        days = int(self.setting("session_days", str(SESSION_DAYS)) or SESSION_DAYS)
        with self._lock, self._con() as con:
            con.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?)",
                        (hashlib.sha256(token.encode()).hexdigest(), user["id"], secrets.token_urlsafe(24), _now(),
                         _now() + days * 86400, _now(), ip[:64], agent[:200], via))
            con.execute("UPDATE users SET last_login=? WHERE id=?", (_now(), user["id"]))
            con.execute("DELETE FROM sessions WHERE expires < ?", (_now(),))
            con.commit()
        self.audit(user["username"], "sign-in", via)
        return token

    def session(self, token: str | None) -> dict | None:
        if not token:
            return None
        h = hashlib.sha256(token.encode()).hexdigest()
        with self._con() as con:
            r = con.execute("""SELECT s.token_hash, s.csrf, s.expires, s.created, s.ip, s.agent, s.via, u.id, u.username,
                               u.role, u.email FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash=?""",
                            (h,)).fetchone()
            if not r or r["expires"] < _now():
                return None
            con.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (_now(), h))
            con.commit()
        return dict(r)

    def end_session(self, token: str | None):
        if token:
            with self._con() as con:
                con.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))
                con.commit()

    def sessions(self, user_id: int) -> list[dict]:
        with self._con() as con:
            return [dict(r) for r in con.execute(
                "SELECT substr(token_hash,1,12) AS id, created, last_seen, expires, ip, agent, via FROM sessions "
                "WHERE user_id=? AND expires>=? ORDER BY last_seen DESC", (user_id, _now()))]

    def revoke(self, user_id: int, short_id: str) -> int:
        with self._con() as con:
            n = con.execute("DELETE FROM sessions WHERE user_id=? AND substr(token_hash,1,12)=?", (user_id, short_id)).rowcount
            con.commit()
        return n

    # settings ───────────────────────────────────────────────────────────────────────────────────────
    def setting(self, key: str, default: str = "") -> str:
        with self._con() as con:
            r = con.execute("SELECT value, encrypted FROM settings WHERE key=?", (key,)).fetchone()
        if not r:
            return default
        return decrypt(self.key, r["value"]) if r["encrypted"] else r["value"]

    def set_setting(self, key: str, value: str, who: str = ""):
        enc = key in SECRET_KEYS
        with self._lock, self._con() as con:
            con.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?,?)",
                        (key, encrypt(self.key, value) if enc else value, int(enc), _now()))
            con.commit()
        self.audit(who, "setting", f"{key} = {'(secret)' if enc else value[:120]}")

    def oidc_settings(self, public: bool = True) -> dict:
        out = {k: self.setting(k) for k in OIDC_KEYS if k != "oidc_client_secret"}
        out["oidc_client_secret_set"] = bool(self.setting("oidc_client_secret"))
        out["password_login"] = out["password_login"] or "on"
        if not public:
            out["oidc_client_secret"] = self.setting("oidc_client_secret")
        return out

    # OIDC ───────────────────────────────────────────────────────────────────────────────────────────
    def discovery(self, issuer: str, fresh: bool = False) -> dict:
        issuer = issuer.rstrip("/")
        hit = self._discovery.get(issuer)
        if hit and not fresh and time.time() - hit[0] < 3600:
            return hit[1]
        if not issuer.startswith("https://"):
            raise AuthError("the issuer must be an https:// URL")
        with urllib.request.urlopen(f"{issuer}/.well-known/openid-configuration", timeout=10) as r:
            d = json.load(r)
        for k in ("authorization_endpoint", "token_endpoint", "issuer"):
            if not d.get(k):
                raise AuthError(f"the provider's discovery document has no {k}")
        self._discovery[issuer] = (time.time(), d)
        return d

    def oidc_start(self, redirect_uri: str, next_path: str = "/") -> str:
        s = self.oidc_settings(public=False)
        if s["oidc_enabled"] != "on":
            raise AuthError("single sign-on is not set up")
        d = self.discovery(s["oidc_issuer"])
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        with self._con() as con:
            con.execute("DELETE FROM pending WHERE created < ?", (_now() - 600,))
            con.execute("INSERT INTO pending VALUES(?,?,?,?,?)", (state, verifier, nonce, _now(), next_path))
            con.commit()
        q = {"response_type": "code", "client_id": s["oidc_client_id"], "redirect_uri": redirect_uri,
             "scope": s["oidc_scopes"] or "openid email profile groups", "state": state, "nonce": nonce,
             "code_challenge": challenge, "code_challenge_method": "S256"}
        return d["authorization_endpoint"] + ("&" if "?" in d["authorization_endpoint"] else "?") + urllib.parse.urlencode(q)

    def oidc_finish(self, state: str, code: str, redirect_uri: str) -> tuple[dict, str]:
        with self._con() as con:
            p = con.execute("SELECT * FROM pending WHERE state=?", (state,)).fetchone()
            con.execute("DELETE FROM pending WHERE state=?", (state,))
            con.commit()
        if not p or p["created"] < _now() - 600:
            raise AuthError("sign-in expired or was not started here — try again")
        s = self.oidc_settings(public=False)
        d = self.discovery(s["oidc_issuer"])
        body = urllib.parse.urlencode({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                                       "client_id": s["oidc_client_id"], "client_secret": s["oidc_client_secret"],
                                       "code_verifier": p["verifier"]}).encode()
        req = urllib.request.Request(d["token_endpoint"], body, {"Content-Type": "application/x-www-form-urlencoded",
                                                                 "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                tok = json.load(r)
        except urllib.error.HTTPError as e:
            raise AuthError(f"the provider refused the sign-in ({e.code})")
        claims = _jwt_claims(tok.get("id_token", ""))
        now = _now()
        aud = claims.get("aud")
        if claims.get("iss", "").rstrip("/") != d["issuer"].rstrip("/"):
            raise AuthError("ID token from the wrong issuer")
        if s["oidc_client_id"] not in (aud if isinstance(aud, list) else [aud]):
            raise AuthError("ID token for another client")
        if int(claims.get("exp", 0)) < now - 60:
            raise AuthError("ID token expired")
        if not hmac.compare_digest(str(claims.get("nonce", "")), p["nonce"]):
            raise AuthError("ID token nonce mismatch")
        if (not claims.get("groups") or not claims.get("email")) and tok.get("access_token") and d.get("userinfo_endpoint"):
            ui = urllib.request.Request(d["userinfo_endpoint"], headers={"Authorization": f"Bearer {tok['access_token']}"})
            with urllib.request.urlopen(ui, timeout=10) as r:
                claims = {**json.load(r), **claims}
        email = str(claims.get("email") or "").lower()
        groups = claims.get("groups") or []
        groups = [groups] if isinstance(groups, str) else list(groups)
        allowed_g = {g.strip() for g in s["oidc_allowed_groups"].split(",") if g.strip()}
        allowed_e = {e.strip().lower() for e in s["oidc_allowed_emails"].split(",") if e.strip()}
        if not allowed_g and not allowed_e:
            raise AuthError("single sign-on has no allowed groups or emails configured — nobody may sign in with it yet")
        if not ((allowed_g and allowed_g & set(groups)) or (allowed_e and email in allowed_e)):
            self.audit(email or str(claims.get("sub")), "sso refused", f"groups={groups}")
            raise AuthError("your account isn't allowed into this brain")
        username = str(claims.get("preferred_username") or email or claims.get("sub"))
        user = self.user(username) or self.create_user(username, None, role="owner", email=email, source="oidc")
        return user, p["next"] or "/"


def _jwt_claims(token: str) -> dict:
    """The payload of a JWT that came directly from the issuer's token endpoint over TLS (OIDC Core §3.1.3.7)."""
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except Exception:
        raise AuthError("the provider sent no usable ID token")


def main():
    if len(sys.argv) != 3 or sys.argv[1] != "reset-password":
        raise SystemExit("usage: python -m brain.auth reset-password <username>")
    a = Auth(Path(os.environ.get("BRAIN_DATA", "/data")))
    pw = getpass.getpass("new password: ")
    if pw != getpass.getpass("again: "):
        raise SystemExit("passwords differ")
    a.set_password(sys.argv[2], pw)
    print("password changed; existing sessions stay valid until they expire (revoke them in Settings → Security)")


if __name__ == "__main__":
    main()
