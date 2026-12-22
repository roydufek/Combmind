"""v0.17.0 — connections: pairing, scopes, revoke/rotate, collectors over HTTP, the console page, one address."""
import gzip
import io
import json
import tarfile
import time

import pytest
from starlette.testclient import TestClient

from brain import archive
from brain.connections import ConnError, Connections
from brain.server import agent_manual, build, one_address
from brain.viewer import build_viewer

from test_archive import claude_session

TOKEN = "t" * 40
URL = "http://127.0.0.1:8790"
RPC = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


def paired(conns, name="laptop", kind="harness", scopes=None, grant=None):
    s = conns.start_pairing(name, kind, scopes, ip="10.0.0.9")
    conns.decide(s["code"], True, "alex", grant)
    out = conns.poll(s["device_code"])
    assert out["status"] == "approved"
    return out["token"]


# ── the store ────────────────────────────────────────────────────────────────────────────────────────
def test_pairing_flow_gives_key_once_and_stores_only_a_hash(tmp_path):
    c = Connections(tmp_path)
    s = c.start_pairing("jordan-mbp", "collector", None, ip="1.2.3.4", agent="brain-connect/1")
    assert s["scopes"] == ["collect"] and len(s["code"]) == 9
    assert c.poll(s["device_code"]) == {"status": "pending"}
    assert [p["name"] for p in c.pending()] == ["jordan-mbp"]
    c.decide(s["code"], True, "alex")
    got = c.poll(s["device_code"])
    assert got["status"] == "approved" and got["token"].startswith("brn_")
    assert c.poll(s["device_code"]) == {"status": "unknown"}               # handed over ONCE
    raw = (tmp_path / "console.db").read_bytes()
    assert got["token"].encode() not in raw                                   # only its hash is stored
    v = c.verify(got["token"], "1.2.3.4")
    assert v["name"] == "jordan-mbp" and v["scopes"] == ["collect"]
    assert c.list()[0]["last_ip"] == "1.2.3.4" and "token_hash" not in c.list()[0]


def test_deny_names_scopes_and_limits(tmp_path):
    c = Connections(tmp_path)
    s = c.start_pairing("x", "agent", None)
    c.decide(s["code"], False, "alex")
    assert c.poll(s["device_code"])["status"] == "denied"
    with pytest.raises(ConnError):
        c.start_pairing("Bad Name!", "agent", None)
    with pytest.raises(ConnError):
        c.start_pairing("ok", "robot", None)
    s = c.start_pairing("y", "harness", "read,admin,bogus")
    assert s["scopes"] == ["read", "admin"]                                   # unknown scopes dropped
    with pytest.raises(ConnError):
        c.decide(s["code"], True, "alex", [])                                  # must grant something
    for i in range(3):
        c.start_pairing(f"z{i}", "cli", None, ip="9.9.9.9")
    c.start_pairing("z3", "cli", None, ip="9.9.9.9")
    c.start_pairing("z4", "cli", None, ip="9.9.9.9")
    with pytest.raises(ConnError, match="too many"):
        c.start_pairing("z5", "cli", None, ip="9.9.9.9")


def test_expired_request_cannot_be_approved(tmp_path, monkeypatch):
    c = Connections(tmp_path)
    s = c.start_pairing("late", "cli", None)
    import brain.connections as cm
    monkeypatch.setattr(cm, "_now", lambda: int(time.time()) + 3600)
    with pytest.raises(ConnError, match="expired"):
        c.decide(s["code"], True, "alex")


def test_revoke_rotate_rename_and_legacy(tmp_path):
    c = Connections(tmp_path, legacy_token=TOKEN)
    tok = paired(c)
    cid = next(x["id"] for x in c.list() if x["name"] == "laptop")
    new = c.rotate(tok)
    assert c.verify(tok) is None and c.verify(new)["name"] == "laptop"
    c.rename(cid, "roys-laptop", "alex")
    assert c.verify(new)["name"] == "roys-laptop"
    assert c.revoke(cid, "alex") and c.verify(new) is None
    assert c.verify(TOKEN)["scopes"] == ["read", "write"] and c.list()[0]["legacy"]
    with pytest.raises(ConnError):
        c.revoke("shared-key", "alex")
    re_tok = paired(c, "laptop")
    assert paired(c, "laptop") != re_tok and c.verify(re_tok) is None          # re-pairing a name replaces its key
    assert [a["action"] for a in c.audit_log()][:2] == ["paired", "approve"]


# ── MCP: scopes per tool ─────────────────────────────────────────────────────────────────────────────
def _session(client, token):
    h = {**RPC, "Authorization": "Bearer " + token}
    r = client.post("/mcp", json=INIT, headers=h)
    assert r.status_code == 200, r.text
    h["mcp-protocol-version"] = r.json()["result"]["protocolVersion"]
    return h


def _call(client, h, name, args):
    r = client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                                              "params": {"name": name, "arguments": args}})
    return r.json()["result"]


def test_tools_check_scopes(index):
    data = index.db_path.parent
    conns = Connections(data, TOKEN)
    reader = paired(conns, "reader", "cli")
    collector = paired(conns, "col", "collector")
    boss = paired(conns, "boss", "agent", grant=["read", "admin"])
    with TestClient(build(index, TOKEN, URL, conns=conns), base_url=URL) as c:
        h = _session(c, reader)
        assert "nasbox" in json.dumps(_call(c, h, "search", {"query": "what runs on nasbox"}))
        res = _call(c, h, "state", {"project": "homelab", "text": "x"})
        assert res.get("isError") and "no `write` access" in json.dumps(res)
        h = _session(c, collector)
        assert _call(c, h, "brief", {"project": "homelab"}).get("isError")
        h = _session(c, TOKEN)                                                 # legacy key: read + write, no admin
        assert not _call(c, h, "state", {"project": "homelab", "text": "x"}).get("isError")
        assert _call(c, h, "admin", {"action": "connections"}).get("isError")
        h = _session(c, boss)
        out = json.dumps(_call(c, h, "admin", {"action": "connections"}))
        assert "reader" in out and "token_hash" not in out and reader not in out
        out = json.dumps(_call(c, h, "admin", {"action": "revoke", "id": "shared-key"}))
        assert "BRAIN_TOKEN" in out


# ── HTTP: pairing + collectors ───────────────────────────────────────────────────────────────────────
def test_pairing_and_collecting_over_http(index, tmp_path):
    data = index.db_path.parent
    conns = Connections(data, TOKEN)
    with TestClient(build(index, TOKEN, URL, conns=conns), base_url=URL) as c:
        s = c.post("/pair/start", json={"name": "oldpc", "kind": "collector"}).json()
        assert s["code"] and "/console#/connections" in s["approve_at"]
        assert c.post("/pair/poll", json={"device_code": s["device_code"]}).json() == {"status": "pending"}
        conns.decide(s["code"], True, "alex")
        tok = c.post("/pair/poll", json={"device_code": s["device_code"]}).json()["token"]
        auth = {"Authorization": "Bearer " + tok}
        assert c.get("/collect/known").status_code == 401
        assert c.get("/collect/known", headers={"Authorization": "Bearer " + TOKEN}).status_code == 403
        assert c.get("/collect/settings", headers=auth).json()["host"] == "oldpc"
        # conversations: gzip JSON lines, filed under THIS key's machine name whatever the upload says
        claude_session(tmp_path / "cl" / "proj")
        th = archive.parse_claude(next((tmp_path / "cl").rglob("*.jsonl")), "spoofed-host")
        body = gzip.compress((json.dumps({"thread": th, "file": "claude:/x.jsonl", "size": 1, "mtime": 1.0}) + "\n").encode())
        r = c.post("/collect/threads", content=body, headers={**auth, "Content-Encoding": "gzip"}).json()
        assert r["stored"] == 1 and r["refused"] == 0
        assert c.get("/collect/known", headers=auth).json()["known"] == {"claude:/x.jsonl": [1, 1.0]}
        con = archive.db(data)
        assert con.execute("SELECT host FROM threads WHERE id=?", (th["id"],)).fetchone()[0] == "oldpc"
        con.close()
        # another machine can't overwrite oldpc's thread
        other = paired(conns, "laptop", "collector")
        r = c.post("/collect/threads", content=json.dumps({"thread": th, "file": "f", "size": 1, "mtime": 1}),
                   headers={"Authorization": "Bearer " + other}).json()
        assert r["refused"] == 1 and r["stored"] == 0
        # mirror: a tar with a manifest → swapped in; without one → refused, nothing changes
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            doc = b"# hello\n"
            ti = tarfile.TarInfo("f/abc/AGENTS.md"); ti.size = len(doc); t.addfile(ti, io.BytesIO(doc))
            man = json.dumps({"version": 1, "private": [], "files": [{"src": "f/abc/AGENTS.md", "project": "demo",
                              "kind": "agents", "rel": "AGENTS.md", "mtime": 1, "size": len(doc)}]}).encode()
            ti = tarfile.TarInfo("manifest.json"); ti.size = len(man); t.addfile(ti, io.BytesIO(man))
        r = c.post("/collect/mirror", content=buf.getvalue(), headers=auth)
        assert r.status_code == 200 and r.json()["files"] == 1
        assert (data / "sources" / "manifest.json").is_file()                 # "oldpc" = the original root
        bad = io.BytesIO()
        with tarfile.open(fileobj=bad, mode="w"):
            pass
        assert c.post("/collect/mirror", content=bad.getvalue(), headers=auth).status_code == 400
        assert (data / "sources" / "manifest.json").is_file()
        # rotate over HTTP
        new = c.post("/pair/rotate", headers=auth).json()["token"]
        assert c.get("/collect/settings", headers=auth).status_code == 401
        assert c.get("/collect/settings", headers={"Authorization": "Bearer " + new}).status_code == 200


def test_agents_manual_and_one_address(index, tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_VIEWER_AUTH", "proxy")
    monkeypatch.setenv("BRAIN_VIEWER_URL", "https://brain.example")
    data = index.db_path.parent
    conns = Connections(data, TOKEN)
    mcp_app = build(index, TOKEN, URL, conns=conns)
    app = one_address(build_viewer(data, "Alex", None, index, None, conns=conns), mcp_app)
    with TestClient(mcp_app, base_url=URL):                                    # runs the MCP lifespan (as main() does)
        with TestClient(app, base_url="https://brain.example") as c:
            md = c.get("/agents.md").text
            assert "https://brain.example/pair/start" in md and "Never print a key" in md
            assert c.post("/pair/start", json={"name": "phone", "kind": "cli"}).status_code == 200
            h = {"Remote-User": "alex", "Origin": "https://brain.example"}
            d = c.get("/api/connections", headers=h).json()
            assert [p["name"] for p in d["pending"]] == ["phone"] and d["connections"][0]["legacy"]
            code = d["pending"][0]["code"]
            assert c.post(f"/api/connections/pair/{code}", json={"approve": True, "scopes": ["read"]}, headers=h).json()["approved"] == "phone"
            r = c.post("/mcp", json=INIT, headers={**RPC, "Authorization": "Bearer " + TOKEN})
            assert r.status_code == 200                                         # MCP through the one address
    assert "{owner}" not in agent_manual("http://x", "Alex")


def test_last_used_records_the_callers_address(index):
    """v0.17.1: uploads and MCP calls both record where a key was last used (a check without an address never blanks it)."""
    data = index.db_path.parent
    conns = Connections(data, TOKEN)
    tok = paired(conns, "harn", "harness")
    col = paired(conns, "col2", "collector")
    with TestClient(build(index, TOKEN, URL, conns=conns), base_url=URL) as c:
        _session(c, tok)
        c.get("/collect/settings", headers={"Authorization": "Bearer " + col, "X-Forwarded-For": "100.64.1.2"})
    rows = {x["name"]: x for x in conns.list()}
    assert rows["harn"]["last_used"] and rows["harn"]["last_ip"] == "testclient"
    assert rows["col2"]["last_ip"] == "100.64.1.2"


def test_approved_but_not_collected_is_shown(tmp_path):
    c = Connections(tmp_path)
    s = c.start_pairing("slowbox", "collector", None)
    c.decide(s["code"], True, "alex")
    assert [a["name"] for a in c.awaiting()] == ["slowbox"] and c.pending() == []
    c.poll(s["device_code"])
    assert c.awaiting() == [] and c.list()[0]["name"] == "slowbox"


def test_connection_keys_never_reach_the_archive():
    """v0.17.2: a brn_ key is 47 chars — under the 48-char blob catch-all — so it needs its own pattern."""
    import secrets
    from brain.scrub import scrub
    key = "brn_" + secrets.token_urlsafe(32)
    out = scrub(f"the key is {key} and in a url ?k={key}")
    assert key not in out and out.count("[token]") == 2


def test_pairing_poller_rides_out_a_brain_restart(tmp_path, monkeypatch):
    """v0.17.4: a poll that can't reach the brain (restart, blip) keeps waiting instead of giving up (found pairing T3)."""
    from brain import connect
    answers = iter([{"code": "ABCD-EFGH", "device_code": "d", "expires_in": 60, "interval": 0, "scopes": ["read"],
                     "approve_at": "x"},
                    {"error": "can't reach the brain", "transient": True},
                    {"status": "pending"},
                    {"status": "approved", "token": "brn_" + "k" * 43, "name": "box", "kind": "cli", "scopes": ["read"]}])
    monkeypatch.setattr(connect, "post", lambda *a, **k: next(answers))
    monkeypatch.setattr(connect.time, "sleep", lambda s: None)
    out = tmp_path / "box.json"
    assert connect.pair("http://b", "box", "cli", "", out) == 0
    assert json.loads(out.read_text())["token"].startswith("brn_")


def test_no_shared_key_means_only_paired_connections(index):
    """v0.17.5: BRAIN_TOKEN is optional; unset → nothing but paired keys gets in, and the console lists no shared key."""
    conns = Connections(index.db_path.parent, "")
    assert conns.verify("") is None and all(not c.get("legacy") for c in conns.list())
    tok = paired(conns, "only", "harness")
    with TestClient(build(index, "", URL, conns=conns), base_url=URL) as c:
        assert c.post("/mcp", json=INIT, headers={**RPC, "Authorization": "Bearer "}).status_code == 401
        _session(c, tok)
