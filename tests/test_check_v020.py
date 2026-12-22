"""v0.20.0 — the session-start check: silent when all is well; broken things, curator questions, aging loose ends."""
import json
import time

from starlette.testclient import TestClient

from brain import check
from brain.ai import AISettings
from brain.connections import Connections
from brain.records import Records
from brain.server import build

from test_connections_v017 import TOKEN, URL, paired


class FakeJobs:
    def __init__(self, st):
        self.st = st

    def status(self):
        return self.st


def _recs(tmp_path):
    return Records(tmp_path / "records.db", tmp_path / "dump", "Alex")


def test_silent_when_all_is_well(tmp_path):
    recs = _recs(tmp_path)
    s = AISettings(tmp_path)
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    jobs = FakeJobs({"collect": {"enabled": True, "ok": True, "last_run": now, "last_ok": now}})
    assert check.check(tmp_path, recs, "homelab", s, jobs) == {}
    assert check.as_text({}, "homelab") == ""


def test_questions_follow_attention(tmp_path):
    recs = _recs(tmp_path)
    s = AISettings(tmp_path)
    for i in range(4):
        recs.send("homelab", f"Curator question (from archive:t#{i}): is {i} right?", "curator", actor="curator")
    recs.send("homelab", "an ordinary message", "brain")
    r = check.check(tmp_path, recs, "homelab", s)
    assert len(r["questions"]) == 2 and "2 more wait" in r["questions_note"]
    s.update({"attention": "quiet"})
    assert check.check(tmp_path, recs, "homelab", s) == {}
    s.update({"attention": "thorough"})
    assert len(check.check(tmp_path, recs, "homelab", s)["questions"]) == 4


def test_broken_things(tmp_path):
    recs = _recs(tmp_path)
    s = AISettings(tmp_path)
    s.set("provider", "chatgpt")                                         # set but not connected
    old = "2020-01-01T00:00:00-08:00"
    jobs = FakeJobs({"collect": {"enabled": True, "ok": True, "last_run": old, "last_ok": old},
                     "mirror": {"enabled": True, "ok": False, "last_run": old, "result": "disk gone"}})
    conns = Connections(tmp_path)
    paired(conns, "laptop", "collector")
    import sqlite3
    con = sqlite3.connect(tmp_path / "console.db")
    con.execute("UPDATE connections SET last_used=?", (int(time.time()) - 3 * 86400,)); con.commit(); con.close()
    (tmp_path / "curator.json").write_text(json.dumps({"runs": [{"at": old, "note": "stopped: usage limit"}]}))
    r = check.check(tmp_path, recs, "homelab", s, jobs, conns)
    text = " | ".join(r["broken"])
    for bit in ("`mirror` failed", "haven't been collected", "isn't connected", "days ago", "stopped: usage limit",
                "`laptop` has been silent"):
        assert bit in text, bit
    assert "⚠" in check.as_text(r, "homelab")


def test_aging_once_a_month(tmp_path):
    recs = _recs(tmp_path)
    s = AISettings(tmp_path)
    t = recs.record("loose_end", "homelab", "rotate the old key")
    import sqlite3
    con = sqlite3.connect(tmp_path / "records.db")
    con.execute("UPDATE records SET updated='2025-01-01T00:00:00-08:00' WHERE id=?", (t["id"],)); con.commit(); con.close()
    assert check.check(tmp_path, recs, "homelab", s)["aging"][0]["id"] == t["id"]
    assert check.check(tmp_path, recs, "homelab", s) == {}                    # not again this month
    s.update({"attention": "thorough"})
    assert check.check(tmp_path, recs, "homelab", s)["aging"]                 # thorough: every session


def test_check_endpoint_and_brief(index, tmp_path):
    data = index.db_path.parent
    conns = Connections(data, TOKEN)
    tok = paired(conns, "hook", "cli")
    recs = Records(data / "records.db", data / "dump", "Alex")
    recs.send("homelab", "Curator question (from archive:t#1): keep this?", "curator", actor="curator")
    with TestClient(build(index, TOKEN, URL, recs, "Alex", conns=conns, ai_settings=AISettings(data)), base_url=URL) as c:
        assert c.get("/check?project=homelab").status_code == 401
        r = c.get("/check?project=homelab&format=text", headers={"Authorization": "Bearer " + tok})
        assert r.status_code == 200 and "Curator question" in r.text


def test_budget_hit_is_mentioned(tmp_path):
    import datetime as dt
    recs = _recs(tmp_path)
    s = AISettings(tmp_path)
    s.set("provider", "address")
    now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    (tmp_path / "curator.json").write_text(json.dumps({"runs": [{"at": now, "usage": {"input_tokens": 150321},
                                                                 "note": "nightly budget reached — the rest waits"}]}))
    r = check.check(tmp_path, recs, "homelab", s)
    assert "150,321 tokens" in r["broken"][0]
