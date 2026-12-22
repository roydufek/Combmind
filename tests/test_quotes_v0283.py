"""v0.28.3 (D-0471): parts of a quote from ONE owner message count in any order; parts from different messages never do,
and the reply tells the agent where each part is so it can split the record."""
import json

from starlette.testclient import TestClient

from brain import archive, quotes
from brain.records import Records
from brain.server import build

from test_connections_v017 import INIT, RPC, URL, paired


def _thread(con, tid, msgs):
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M")
    th = {"id": tid, "source": "claude", "host": "ai", "project": "homelab", "title": "t", "started": "t", "ended": "t",
          "kind": "main", "parent": None,
          "messages": [{"role": "user", "kind": "text", "text": t, "ts": f"{now}:{i:02d}Z"} for i, t in enumerate(msgs)]}
    con.execute("BEGIN"); archive.store(con, th, f"claude:/{tid}", 1, 1.0); con.commit()


def test_any_order_within_one_message_never_across(tmp_path):
    con = archive.db(tmp_path)
    _thread(con, "t1", ["Please change it to frontdesk any way. Also rename this to sparebox so it follows our naming.",
                        "And shopapp too while you are at it."])
    assert quotes.check(con, "rename this to sparebox so it follows our naming ... Please change it to frontdesk any way")["verified"]
    assert not quotes.check(con, "rename this to sparebox ... And shopapp too while you are at it")["verified"]
    parts = quotes.locate(con, "rename this to sparebox ... And shopapp too while you are at it ... never said this here")
    assert [p["where"] for p in parts] == ["archive:t1#1", "archive:t1#2", "not found"]


def test_record_reply_says_split_it(index, tmp_path):
    from brain.connections import Connections
    data = index.db_path.parent
    con = archive.db(data)
    _thread(con, "t2", ["yes build the new box on node1 tonight", "and move the backups to pbs after that"])
    con.close()
    recs = Records(data / "records.db", data / "dump", "Alex")
    conns = Connections(data)
    key = paired(conns, "agent")
    with TestClient(build(index, "", URL, recs, "Alex", conns=conns), base_url=URL) as c:
        h = dict(RPC, Authorization="Bearer " + key)
        h["mcp-protocol-version"] = c.post("/mcp", headers=h, json=INIT).json()["result"]["protocolVersion"]
        r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "record", "arguments": {"type": "decision", "project": "homelab", "title": "New box + backups", "because": "b",
                                            "owner_quote": "build the new box on node1 tonight ... move the backups to pbs",
                                            "claims_owner_approval": True}}}).json()["result"]
        out = json.loads(r["content"][0]["text"])["owner_quote_check"]
    assert out["status"] == "not found" and "different messages" in out["fix"] and len(out["parts"]) == 2


def test_console_approvals_are_never_flagged(tmp_path):
    """v0.28.4: approving in the console stores a signed stand-in quote — never searched for, never back in Needs you."""
    from brain import console
    con = archive.db(tmp_path)
    _thread(con, "t9", ["something unrelated said today"])
    con.close()
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    d = recs.record("decision", "homelab", "Keep both registries", because="b", claims_owner_approval=True)
    console.resolve(recs, d["id"], {"outcome": "approve"}, {"username": "alex"}, "Alex")
    q = recs.get(d["id"])["owner_quote"]
    assert quotes.console_signed(q) and not quotes.console_signed("approve it — by Alex")
    from brain import garden
    rep = garden.run(tmp_path, recs)
    assert recs.get(d["id"])["quote_status"] == "signed in the console"
    assert d["id"] not in [x["id"] for x in rep["unverified_quotes"]]
