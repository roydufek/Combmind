import json

import pytest
from starlette.testclient import TestClient

from brain import tools
from brain.records import RecordError, Records
from brain.server import build


@pytest.fixture
def recs(tmp_path):
    return Records(tmp_path / "data" / "records.db", tmp_path / "data" / "dump")


def test_ids_versions_and_required_fields(recs):
    d = recs.record("decision", "homelab", "new box gets 8 GB", because="start small, HA", owner_quote="start with 8 gigs")
    assert d["id"] == "D-0001" and d["status"] == "accepted"
    assert recs.record("lesson", "homelab", "gate reboots on success")["id"] == "L-0001"
    with pytest.raises(RecordError):
        recs.record("decision", "homelab", "no why given")                     # a decision needs `because`
    with pytest.raises(RecordError):
        recs.record("nonsense", "homelab", "x")


def test_approval_rule(recs):
    a = recs.record("decision", "homelab", "move repl to :30", because="grid", claims_owner_approval=True)
    assert a["status"] == "proposed" and "PROPOSED" in a["note"]                  # claimed approval, no quote
    b = recs.record("decision", "homelab", "move repl to :30", because="grid", claims_owner_approval=True,
                    owner_quote="yeah move AI to :30")
    assert b["status"] == "accepted"
    g = recs.record("rule", "global", "always use the brain")
    assert g["status"] == "proposed"                                             # global rule without Alex's words
    assert recs.record("rule", "homelab", "local rule")["status"] == "active"
    with pytest.raises(RecordError):
        recs.resolve(a["id"], "approve")                                         # approving needs his words
    ok = recs.resolve(a["id"], "approve", owner_quote="yes")
    assert ok["status"] == "accepted" and ok["version"] == 2


def test_resolve_paths_and_history(recs):
    t = recs.record("loose_end", "homelab", "delete the key file")
    r = recs.resolve(t["id"], "Alex deleted it")
    assert r["status"] == "resolved" and "Alex deleted it" in r["body"]
    d = recs.record("decision", "homelab", "swap partition", because="installer default")
    d2 = recs.record("decision", "homelab", "swap FILE", because="uniform boxes")
    s = recs.resolve(d["id"], "supersede", superseded_by=d2["id"])
    assert s["status"] == "superseded" and d2["id"] in s["body"]
    assert [h["version"] for h in recs.get(d["id"])["history"]] == [1, 2]
    with pytest.raises(RecordError):
        recs.resolve("D-9999", "approve")


def test_state_is_one_record_per_project(recs):
    recs.state("homelab", "building v2.1")
    s = recs.state("homelab", "v2.1 shipped; next: importers")
    assert s["id"] == "S-homelab" and s["version"] == 2
    assert recs.get("S-homelab")["body"].startswith("v2.1 shipped")


def test_send_creates_open_message(recs):
    m = recs.send("webshop", "please rotate the API key", from_project="homelab")
    assert m["id"].startswith("M-") and m["status"] == "open" and m["project"] == "webshop"


def test_dump_and_restore_drill(recs, tmp_path):
    recs.record("decision", "homelab", "new box gets 8 GB", because="start small", owner_quote="start with 8 gigs")
    t = recs.record("loose_end", "homelab", "x")
    recs.resolve(t["id"], "done")
    dump = tmp_path / "data" / "dump"
    assert sorted(p.name for p in dump.glob("*.json")) == ["D-0001.json", "T-0001.json"]   # written on every change
    restored = Records.restore_from_dump(dump, tmp_path / "restored.db")
    assert restored.get("T-0001")["status"] == "resolved" and len(restored.get("T-0001")["history"]) == 2
    assert restored.record("decision", "x", "next", because="b")["id"] == "D-0002"           # counters continue
    with pytest.raises(RecordError):
        Records.restore_from_dump(dump, tmp_path / "restored.db")                             # never over an existing db


def test_search_merges_records_above_docs(index, recs):
    recs.record("fact", "homelab", "nasbox runs Traefik, CrowdSec and Technitium", entity="nasbox")
    hits = tools.search(index, recs, "what runs on nasbox", n=5)
    assert hits[0]["tier"] == "record" and hits[0]["id"] == "F-0001"
    assert any(h["id"] == "homelab:infra/nasbox.md#L2" for h in hits)
    assert all(h["tier"] == "doc" for h in tools.search(index, recs, "what runs on nasbox", kinds=["infra"]))
    e = tools.entity(index, "nasbox", recs=recs)
    assert e["records"][0]["id"] == "F-0001"


def test_brief_includes_records(index, recs):
    recs.record("rule", "global", "always use the brain")                         # proposed
    recs.record("loose_end", "homelab", "move repl to :30 after oldpc is gone")
    recs.send("homelab", "hello from brain", from_project="brain")
    recs.state("homelab", "gate 2 passed")
    b = tools.brief(index, "homelab", recs)
    assert b["awaiting_owner"]["items"][0]["id"] == "R-0001"
    assert b["open_loose_ends"][0]["title"].startswith("move repl")
    assert b["messages_for_you"][0]["id"].startswith("M-")
    assert b["thread_state"]["text"] == "gate 2 passed"
    assert "Brain v1 is being built" in b["where_we_are"]                         # markdown still there


def test_mcp_write_then_read(index, tmp_path):
    token, url = "t" * 40, "http://127.0.0.1:8790"
    h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", "Authorization": "Bearer " + token}
    with TestClient(build(index, token, url), base_url=url) as c:
        init = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).json()
        h["mcp-protocol-version"] = init["result"]["protocolVersion"]

        def call(name, args, i):
            return json.dumps(c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                                               "params": {"name": name, "arguments": args}}).json())
        out = call("record", {"type": "decision", "project": "homelab", "title": "brain v2.1 shipped",
                              "because": "records core done"}, 2)
        assert "D-0001" in out
        assert "brain v2.1 shipped" in call("get", {"id": "D-0001"}, 3)
        assert "D-0001" in call("search", {"query": "brain v2.1 shipped"}, 4)
        assert "error" in call("record", {"type": "decision", "project": "x", "title": "no because"}, 5)
