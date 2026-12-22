"""v0.27.0 (D-0413, design review F-0514): private projects don't leak, quotes carry their status, project search isn't
crowded out, the cap counts replies, admin can't run jobs, the brief lists live decisions by when they were made."""
import json
import sqlite3
from types import SimpleNamespace

from starlette.testclient import TestClient

from brain import tools
from brain.records import Records
from brain.server import build

from test_connections_v017 import INIT, RPC, URL, paired


def _idx(private=()):
    return SimpleNamespace(projects=lambda: ["homelab", "health"], files=lambda **k: [], file_row=lambda *a: None,
                           private=set(private), search=lambda *a, **k: [], read=lambda *a: "", manifest=lambda: {"files": []},
                           db_path=None)


def test_private_records_stay_out_of_other_projects(tmp_path):
    recs = Records(tmp_path / "records.db", owner="Alex")
    recs.record("decision", "health", "Start the new medication", because="doctor said so", claims_owner_approval=True)  # PROPOSED
    recs.record("decision", "homelab", "Replace the switch", because="old", claims_owner_approval=True)
    secret = recs.record("fact", "health", "Blood pressure log lives in the app", entity="nasbox")
    recs.record("fact", "homelab", "The nasbox has 4 disks", entity="nasbox")
    idx = _idx(private={"health"})
    b = tools.brief(idx, "homelab", recs)
    shown = json.dumps(b.get("awaiting_owner", {}))
    assert "Replace the switch" in shown and "medication" not in shown              # another project's private item: hidden
    assert "medication" in json.dumps(tools.brief(idx, "health", recs).get("awaiting_owner", {}))   # its own: shown
    assert "error" in tools.get(idx, secret["id"], recs) and "PRIVATE" in tools.get(idx, secret["id"], recs)["error"]
    assert tools.get(idx, secret["id"], recs, include_private=True)["id"] == secret["id"]
    from brain.entities import Entities
    ents = Entities({"nasbox": {"kind": "vm"}})
    card = tools.preflight(ents, recs, "nasbox", tools._hidden(idx, "homelab"))
    assert "Blood pressure" not in json.dumps(card) and "4 disks" in json.dumps(card)


def test_project_search_is_not_crowded_out(tmp_path):
    recs = Records(tmp_path / "records.db")
    for i in range(80):
        recs.record("fact", "bigproject", f"backup schedule number {i} for the backup server")
    small = recs.record("fact", "small", "the backup goes to the attic disk")
    hits = recs.search("backup", 5, projects=["small"])
    assert [h["id"] for h in hits] == [small["id"]]


def test_quote_status_is_shown_on_every_hit(tmp_path):
    recs = Records(tmp_path / "records.db")
    d = recs.record("decision", "homelab", "Use ZFS", because="safety", owner_quote="use zfs on the nas")
    assert tools.record_hit(recs.get(d["id"]))["quote"] == "not checked yet"
    recs.set_quote_status(d["id"], "verified")
    r = recs.get(d["id"])
    assert tools.record_hit(r)["quote"] == "verified" and len(r["history"]) == 1          # derived: no new version
    recs.amend(d["id"], "typo", body="ZFS mirror")
    assert recs.get(d["id"])["quote_status"] == "verified"                               # kept across versions
    assert "quote" not in tools.record_hit(recs.record("fact", "homelab", "no quote here"))


def test_brief_lists_live_decisions_by_when_they_were_made(tmp_path):
    recs = Records(tmp_path / "records.db")
    old = recs.record("decision", "homelab", "Use ext4 everywhere", because="simple")
    new = recs.record("decision", "homelab", "Use ZFS on the nas", because="safety")
    recs.resolve(old["id"], "supersede", superseded_by=new["id"])
    b = tools.brief(_idx(), "homelab", recs)
    assert [x["id"] for x in b["decision_records"]] == [new["id"]]


def test_cap_counts_replies_too(tmp_path):
    from brain.ai import AISettings
    from brain.curator import Curator
    from test_curator_v019 import FakeModel, _setup
    recs, s = _setup(tmp_path)
    c = Curator(tmp_path, recs, s, owner="Alex")
    r = c.run(model=FakeModel([]))
    assert c.spent_today() == r["usage"]["input_tokens"] + r["usage"]["output_tokens"] > r["usage"]["input_tokens"]
    assert "sent and received" in c.cap_info()["plain"]


def test_quote_recheck_reads_new_conversations_and_admin_cannot_run_jobs(index, tmp_path):
    from brain import archive
    from brain.connections import Connections
    data = index.db_path.parent
    recs = Records(data / "records.db", data / "dump", "Alex")
    conns = Connections(data)
    archive.db(data).close()

    class FakeJobs:
        def __init__(self):
            self.ran = []

        def enabled(self):
            return {"collect": True}

        def run(self, name):                         # the "new conversation" arrives only when collect runs
            self.ran.append(name)
            con = archive.db(data)
            th = {"id": "fresh", "source": "claude", "host": "ai", "project": "homelab", "title": "t", "started": "t",
                  "ended": "t", "kind": "main", "parent": None,
                  "messages": [{"role": "user", "kind": "text", "text": "yes, go with the mirrored disks please",
                                "ts": "2099-01-01T00:00:00Z"}]}
            con.execute("BEGIN"); archive.store(con, th, "claude:/fresh", 1, 1.0); con.commit(); con.close()
            return {}

        def status(self):
            return {}
    jobs = FakeJobs()
    admin = paired(conns, "adm")
    conns.set_scopes(next(c["id"] for c in conns.list() if c["name"] == "adm"), ["read", "write", "admin"], "alex")
    app = build(index, "", URL, recs, "Alex", conns=conns, jobs=jobs)
    with TestClient(app, base_url=URL) as c:
        def call(name, args):
            h = dict(RPC, Authorization="Bearer " + admin)
            init = c.post("/mcp", headers=h, json=INIT).json()
            h["mcp-protocol-version"] = init["result"]["protocolVersion"]
            r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                "params": {"name": name, "arguments": args}}).json()["result"]
            return json.loads(r["content"][0]["text"])
        out = call("record", {"type": "decision", "project": "homelab", "title": "Mirror the disks", "because": "safety",
                              "owner_quote": "go with the mirrored disks", "claims_owner_approval": True})
        assert jobs.ran == ["collect"] and out["owner_quote_check"]["status"] == "verified"
        assert recs.get(out["id"])["quote_status"] == "verified"
        assert "error" in call("admin", {"action": "run_job", "name": "collect"})
