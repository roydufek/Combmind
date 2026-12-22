"""v0.7.0 — owner refactor (owner_quote, BRAIN_OWNER_NAME), the cutover marker + records-only brief, the viewer icon
(brain D-0052, Alex 2026-12-12)."""
import json
import sqlite3

import pytest
from starlette.testclient import TestClient

from brain import tools
from brain.records import RecordError, Records
from brain.server import build, instructions
from brain.viewer import build_viewer


def test_owner_name_in_messages(tmp_path):
    recs = Records(tmp_path / "r.db", owner="Sam")
    a = recs.record("decision", "p", "x", because="b", claims_owner_approval=True)
    assert a["status"] == "proposed" and "Sam" in a["note"]
    with pytest.raises(RecordError, match="Sam"):
        recs.resolve(a["id"], "approve")
    assert "Sam" in instructions("Sam") and "{owner}" not in instructions("Sam") and "Alex" not in instructions("Sam")


def test_cutover_marker_and_records_only_brief(index, tmp_path):
    recs = Records(tmp_path / "r.db", owner="Alex")
    recs.record("rule", "homelab", "exact paths only", body="rm / sed: exact paths, never globs. " + "x" * 300)
    recs.record("rule", "global", "plan before code", body="g" * 390, owner_quote="yes")
    recs.record("loose_end", "homelab", "move repl to :30", body="long body " * 50)
    recs.state("homelab", "where we are: cut over")
    before = tools.brief(index, "homelab", recs)
    assert "where_we_are" in before and before["mode"].startswith("not cut over")
    with pytest.raises(RecordError):
        recs.record("cutover", "homelab", "sneaky")                             # only the cutover command sets it
    c = recs.mark_cutover("homelab", "2026-12-08", note="first project cut over")
    assert c["id"] == "C-0001" and recs.mark_cutover("homelab", "2026-12-09")["id"] == "C-0001"   # idempotent
    b = tools.brief(index, "homelab", recs)
    assert b["mode"].startswith("cut over to the brain on 2026-12-08")
    for gone in ("where_we_are", "loose_ends", "recent_decisions", "recent_lessons", "status_date"):
        assert gone not in b                                                      # frozen files are not repeated
    assert b["thread_state"]["text"] == "where we are: cut over"
    assert set(b["open_loose_ends"][0]) == {"id", "type", "status", "title", "date"}  # titles only
    rules = b["rules"]                                                            # v0.26.2: {project: ["ID: title — text"]}
    assert rules["global"][0].endswith(" — " + "g" * 390) and rules["homelab"][0].endswith("x" * 300)   # every rule in FULL
    assert len(json.dumps(b)) < len(json.dumps(before))


def test_mcp_instructions_and_tools(index, tmp_path):
    """The agent instructions name the owner; owner_quote is the only quote field (v0.26.0: the guard against the v0.7.0
    names is gone — T-0030)."""
    token, url = "t" * 40, "http://127.0.0.1:8790"
    h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", "Authorization": "Bearer " + token}
    recs = Records(tmp_path / "r.db", owner="Alex")
    with TestClient(build(index, token, url, recs, "Alex"), base_url=url) as c:
        init = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).json()
        assert "Alex's team" in init["result"]["instructions"] and "owner_quote" in init["result"]["instructions"]
        assert "PRIVATE project" in init["result"]["instructions"]
        h["mcp-protocol-version"] = init["result"]["protocolVersion"]

        def call(name, args, i, headers=h):
            return c.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                                          "params": {"name": name, "arguments": args}})
        call("record", {"type": "decision", "project": "p", "title": "new name", "because": "b", "owner_quote": "ok, use the new name",
                        "claims_owner_approval": True}, 3)
        assert recs.get("D-0001")["owner_quote"] == "ok, use the new name" and recs.get("D-0001")["status"] == "accepted"
        tools_list = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"}).json()
        assert "project" in {t["name"] for t in tools_list["result"]["tools"]}
        bad = dict(h, Authorization="Bearer " + "x" * 40)
        assert call("record", {"type": "fact", "project": "p", "title": "t"}, 5, bad).status_code == 401

def test_viewer_owner_and_icon(tmp_path):
    (tmp_path / "data").mkdir()
    c = TestClient(build_viewer(tmp_path / "data", "Alex"))
    page = c.get("/").text
    assert "<title>Combmind — Alex&#x27;s conversations</title>" in page and 'const OWNER = "Alex";' in page
    assert '/favicon.svg' in page and "{{" not in page
    ico, svg = c.get("/favicon.ico"), c.get("/favicon.svg")
    assert ico.status_code == 200 and ico.headers["content-type"] == "image/x-icon" and ico.content[:4] == b"\0\0\1\0"
    assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml")
    evil = TestClient(build_viewer(tmp_path / "data", "</script><b>x")).get("/").text
    assert "</script><b>" not in evil                                             # a name can't break out of the page
    assert "Combmind — conversations" in TestClient(build_viewer(tmp_path / "data")).get("/").text
