"""v0.14.0 — built-in sign-in (setup code, password, sessions, CSRF, OIDC, encrypted secrets) and the console API
(brain D-0064, T-0040)."""
import base64
import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from brain import auth as authmod
from brain.records import Records
from brain.viewer import build_viewer


class Idx:
    private = {"health"}
    _manifest_private = set()

    def projects(self):
        return ["homelab", "health"]

    def files(self, kind=None, project=None):
        return []

    def stats(self):
        return {"files": 0}


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_VIEWER_AUTH", "builtin")
    monkeypatch.setenv("BRAIN_SECRET_KEY", "k" * 40)
    data = tmp_path / "data"
    recs = Records(tmp_path / "r.db", owner="Alex")
    c = TestClient(build_viewer(data, "Alex", recs, Idx(), None), follow_redirects=False)
    return SimpleNamespace(c=c, data=data, recs=recs)


def setup_owner(a, pw="correct horse battery"):
    code = (a.data / "setup-code.txt").read_text().strip()
    r = a.c.post("/setup", data={"code": code, "username": "alex", "password": pw, "password2": pw})
    assert r.status_code == 303 and authmod.COOKIE in r.cookies
    return a.c.get("/api/me").json()["csrf"]


def test_first_time_setup_needs_the_code(app):
    assert app.c.get("/").headers["location"] == "/setup"
    assert app.c.get("/api/records").status_code == 401
    r = app.c.post("/setup", data={"code": "wrong", "username": "alex", "password": "correct horse battery",
                                   "password2": "correct horse battery"})
    assert "wrong setup code" in r.text
    import os
    assert oct(os.stat(app.data / "setup-code.txt").st_mode)[-3:] == "600"
    setup_owner(app)
    assert not (app.data / "setup-code.txt").exists()
    assert app.c.get("/").status_code == 200 and app.c.get("/setup").headers["location"] == "/login"
    con = sqlite3.connect(app.data / "console.db")
    assert con.execute("SELECT pw_hash FROM users").fetchone()[0].startswith("scrypt$")    # hashed, never plain


def test_login_throttle_and_logout(app):
    setup_owner(app)
    app.c.get("/logout")
    assert app.c.get("/api/me").status_code == 401
    for _ in range(5):
        assert "wrong username or password" in app.c.post("/login", data={"username": "alex", "password": "nope"}).text
    assert "too many failed attempts" in app.c.post("/login", data={"username": "alex", "password": "correct horse battery"}).text


def test_writes_need_csrf_and_console_acts_as_owner(app):
    csrf = setup_owner(app)
    body = {"type": "preference", "project": "global", "title": "Lead with the answer", "body": "then the why"}
    assert app.c.post("/api/records", json=body).status_code == 403                       # no CSRF token
    p = app.c.post("/api/records", json=body, headers={"X-CSRF-Token": csrf}).json()
    assert p["status"] == "active" and "in the console" in p["owner_quote"]               # the owner's own act
    a = app.c.post(f"/api/records/{p['id']}/amend", json={"body": "then the why, briefly", "reason": "tighter"},
                   headers={"X-CSRF-Token": csrf}).json()
    assert a["version"] == 2 and app.recs.get(p["id"])["history"][-1]["actor"] == "console:alex"
    prop = app.recs.record("decision", "homelab", "weekly EDGEGW reboot", because="memory drift")
    prop = app.recs.record("decision", "homelab", "x", because="y", claims_owner_approval=True)
    ok = app.c.post(f"/api/records/{prop['id']}/resolve", json={"outcome": "approve"}, headers={"X-CSRF-Token": csrf}).json()
    assert ok["status"] == "accepted" and "approve" in ok["owner_quote"]
    lst = app.c.get("/api/records?type=preference").json()
    assert lst["total"] == 1 and lst["records"][0]["id"] == p["id"]
    app.recs.set_project("health", visibility="private")
    opened = app.c.post("/api/settings/projects/health", json={"visibility": "open"}, headers={"X-CSRF-Token": csrf}).json()
    assert opened["visibility"] == "open"                                                 # loosening = the owner's act here


def test_oidc_secret_is_encrypted_and_password_login_cant_lock_out(app):
    csrf = setup_owner(app)
    h = {"X-CSRF-Token": csrf}
    s = app.c.post("/api/settings/security", json={"oidc_issuer": "https://id.example", "oidc_client_id": "brain",
                                                  "oidc_client_secret": "s3cret-value-xyz", "password_login": "off"},
                   headers=h).json()
    assert s["oidc_client_secret_set"] is True and "oidc_client_secret" not in s
    assert s["password_login"] == "on"                                                    # SSO not on → can't switch off
    raw = (app.data / "console.db").read_bytes() + b"".join(p.read_bytes() for p in app.data.glob("console.db-wal"))
    assert b"s3cret-value-xyz" not in raw
    assert app.c.get("/api/settings/security").json()["redirect_uri"].endswith("/auth/oidc/callback")


class FakeIdP:
    """A minimal OIDC provider: token endpoint returns an ID token for whatever nonce the test hands it."""

    def __init__(self):
        outer = self
        self.claims, self.forms = {}, []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                outer.forms.append(parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()))
                payload = base64.urlsafe_b64encode(json.dumps(outer.claims).encode()).decode().rstrip("=")
                out = json.dumps({"id_token": f"e30.{payload}.sig", "access_token": "at"}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(out)

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"


def test_oidc_sign_in_end_to_end(app, monkeypatch):
    csrf = setup_owner(app)
    idp = FakeIdP()
    disc = {"issuer": "https://id.example", "authorization_endpoint": "https://id.example/authorize",
            "token_endpoint": idp.url + "/token"}
    monkeypatch.setattr(authmod.Auth, "discovery", lambda self, issuer, fresh=False: disc)
    app.c.post("/api/settings/security", json={"oidc_enabled": "on", "oidc_issuer": "https://id.example",
                                              "oidc_client_id": "brain", "oidc_client_secret": "shh",
                                              "oidc_allowed_groups": "brain-admins"}, headers={"X-CSRF-Token": csrf})
    app.c.get("/logout")
    assert "single sign-on" in app.c.get("/login").text.lower()

    def start():
        loc = app.c.get("/auth/oidc/start?next=/console").headers["location"]
        q = {k: v[0] for k, v in parse_qs(urlparse(loc).query).items()}
        assert q["code_challenge_method"] == "S256" and q["client_id"] == "brain"
        return q

    q = start()
    idp.claims = {"iss": "https://id.example", "aud": "brain", "exp": int(time.time()) + 300, "nonce": q["nonce"],
                  "preferred_username": "alex-sso", "email": "alex@example.com", "groups": ["brain-admins"]}
    r = app.c.get(f"/auth/oidc/callback?state={q['state']}&code=abc")
    assert r.status_code == 303 and r.headers["location"] == "/console"
    assert app.c.get("/api/me").json()["username"] == "alex-sso"
    assert idp.forms[-1]["client_secret"] == ["shh"] and "code_verifier" in idp.forms[-1]   # decrypted for the exchange
    app.c.get("/logout")
    q = start()                                                                            # wrong group → refused
    idp.claims = {**idp.claims, "nonce": q["nonce"], "groups": ["others"]}
    r = app.c.get(f"/auth/oidc/callback?state={q['state']}&code=abc")
    assert "isn" in r.headers["location"] and app.c.get("/api/me").status_code == 401
    q = start()                                                                            # bad nonce → refused
    idp.claims = {**idp.claims, "nonce": "forged", "groups": ["brain-admins"]}
    assert "nonce" in app.c.get(f"/auth/oidc/callback?state={q['state']}&code=abc").headers["location"]
    assert "expired" in app.c.get("/auth/oidc/callback?state=replayed&code=abc").headers["location"]


def test_proxy_mode_refuses_cross_site_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_VIEWER_AUTH", "proxy")
    recs = Records(tmp_path / "r.db", owner="Alex")
    c = TestClient(build_viewer(tmp_path / "data", "Alex", recs, Idx(), None))
    body = {"type": "fact", "project": "p", "title": "t"}
    assert c.post("/api/records", json=body, headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.post("/api/records", json=body, headers={"Origin": "http://testserver"}).json()["id"] == "F-0001"
