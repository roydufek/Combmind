"""v0.28.0 (D-0416): the brain runs itself — picked answers count as the owner's words, quotes too short to prove anything
are refused, a tag name the owner accepted follows to its other uses, and the curator's tidy pass closes what is already
settled and recommends an answer for the rest."""
import json

from brain import archive, quotes, queue, tidy
from brain.ai import AISettings
from brain.curator import Curator
from brain.proposals import Proposals
from brain.records import Records

OWNER = {"username": "alex"}
PICKED = ('User has answered your questions: "Database choice for the app — SQLite single-file or Postgres?"="SQLite '
          '(Recommended)", "First screen?"="The lab timeline". You can now continue with the user\'s answers in mind.')


def _session(tmp_path):
    f = tmp_path / "s.jsonl"
    rows = [{"type": "user", "uuid": "u1", "sessionId": "s1", "cwd": "/home/alex/projects/labapp", "timestamp": "2026-12-19T10:00:00Z",
             "message": {"content": "pick a database for me"}},
            {"type": "assistant", "uuid": "a1", "timestamp": "2026-12-19T10:00:05Z",
             "message": {"content": [{"type": "tool_use", "name": "AskUserQuestion", "input": {}}]}},
            {"type": "user", "uuid": "u2", "timestamp": "2026-12-19T10:01:00Z",
             "message": {"content": [{"type": "tool_result", "content": PICKED}]}}]
    f.write_text("\n".join(json.dumps(r) for r in rows))
    return archive.parse_claude(f, "ai")


def test_picked_answers_are_kept_whole_and_count_as_the_owners_words(tmp_path):
    th = _session(tmp_path)
    picked = [m for m in th["messages"] if m["kind"] == "choice"]
    assert len(picked) == 1 and picked[0]["role"] == "user" and "The lab timeline" in picked[0]["text"]
    con = archive.db(tmp_path)
    con.execute("BEGIN"); archive.store(con, th, "claude:/s", 1, 1.0); con.commit()
    ok = quotes.check(con, "SQLite (Recommended)")
    assert ok["verified"] and ok.get("picked")
    assert quotes.check(con, "The lab timeline")["verified"]
    assert not quotes.check(con, "SQLite single-file or Postgres")["verified"]          # the agent's question isn't theirs
    assert quotes.answers(PICKED).split("\n") == ["SQLite (Recommended)", "The lab timeline"]


def test_quotes_too_short_to_prove_anything():
    assert quotes.too_short("Agreed.") and quotes.too_short("yes") and quotes.too_short("ok do")
    assert not quotes.too_short("Sure, that's fine.") and not quotes.too_short("") and not quotes.too_short("go with SQLite")


def test_record_refuses_a_short_quote_and_says_what_to_do(index, tmp_path):
    from starlette.testclient import TestClient
    from brain.connections import Connections
    from brain.server import build
    from test_connections_v017 import INIT, RPC, URL, paired
    data = index.db_path.parent
    recs = Records(data / "records.db", data / "dump", "Alex")
    conns = Connections(data)
    key = paired(conns, "agent")
    with TestClient(build(index, "", URL, recs, "Alex", conns=conns), base_url=URL) as c:
        h = dict(RPC, Authorization="Bearer " + key)
        h["mcp-protocol-version"] = c.post("/mcp", headers=h, json=INIT).json()["result"]["protocolVersion"]
        r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "record", "arguments": {"type": "decision", "project": "homelab", "title": "Use SQLite", "because": "simple",
                                            "owner_quote": "Agreed-", "claims_owner_approval": True}}}).json()["result"]
        out = json.loads(r["content"][0]["text"])
    assert "too short" in out["error"] and "PROPOSED" in out["error"] and recs.list(project="homelab") == []


def test_accepting_a_tag_follows_to_its_other_uses_in_that_project(tmp_path):
    recs = Records(tmp_path / "records.db")
    a = recs.record("lesson", "webshop", "the hub was slow during the sale")
    b = recs.record("fact", "webshop", "orders sync through the hub at night")
    c = recs.record("fact", "blog", "the hub hosts the blog drafts")
    pr = Proposals(tmp_path)
    pa = pr.add("tag", "webshop", [a["id"]], {"add": ["hub"]}, "Tag a", "", "")
    pr.add("tag", "webshop", [b["id"]], {"add": ["hub"]}, "Tag b", "", "")
    pc = pr.add("tag", "blog", [c["id"]], {"add": ["hub"]}, "Tag c", "", "")                     # another project: still asked
    out = queue.act(recs, {"kind": "fix", "id": pa["id"], "action": "accept"}, OWNER, "Alex", proposals=pr)
    assert recs.get(b["id"])["entity"] == "hub" and len(out["also_tagged"]) == 1
    assert [p["id"] for p in pr.open()] == [pc["id"]]


def test_moot_fixes_close_themselves(tmp_path):
    recs = Records(tmp_path / "records.db")
    a = recs.record("fact", "homelab", "orbit has 32 GB RAM")
    b = recs.record("fact", "homelab", "orbit has 32 GB of memory")
    t = recs.record("lesson", "homelab", "the hub froze", entity="hub")
    pr = Proposals(tmp_path)
    d = pr.add("duplicate", "homelab", [a["id"], b["id"]], {"keep": a["id"], "drop": b["id"]}, "dup", "", "")
    g = pr.add("tag", "homelab", [t["id"]], {"add": ["hub"]}, "tag", "", "")
    recs.resolve(b["id"], "supersede", superseded_by=a["id"])
    assert sorted(tidy.moot(recs, pr)) == sorted([d["id"], g["id"]]) and pr.open() == []


class Scripted:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def ask(self, instructions, text):
        self.calls.append((instructions, text))
        return json.dumps({"items": self.reply}), {"input_tokens": 2000, "output_tokens": 100}


def _thread(con, tid, msgs):
    th = {"id": tid, "source": "claude", "host": "ai", "project": "homelab", "title": "t", "started": "t", "ended": "t",
          "kind": "main", "parent": None,
          "messages": [{"role": r, "kind": "text", "text": t, "ts": f"2026-12-19T10:00:{i:02d}Z"} for i, (r, t) in enumerate(msgs)]}
    con.execute("BEGIN"); archive.store(con, th, f"claude:/{tid}", 1, 1.0); con.commit()


def test_tidy_closes_settled_questions_and_recommends_the_rest(tmp_path):
    con = archive.db(tmp_path)
    _thread(con, "t1", [("user", "maybe we move backups to the attic disk"), ("assistant", "ok"),
                        ("user", "actually no, forget the attic disk, keep backups on the nas")])
    con.close()
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    q1 = recs.send("homelab", "Curator question (from archive:t1#1): Is this right, and worth keeping? \"Backups move to the "
                              "attic disk\"", from_project="curator", actor="curator")
    q2 = recs.send("homelab", "Curator question (from archive:t1#1): Is this right, and worth keeping? \"The attic is cold\"",
                   from_project="curator", actor="curator")
    q3 = recs.send("homelab", "Curator question (from archive:t1#1): Is this right, and worth keeping? \"Something odd\"",
                   from_project="curator", actor="curator")
    prop = recs.record("decision", "homelab", "Use ZFS on the nas", because="safety", claims_owner_approval=True)
    s = AISettings(tmp_path)
    s.set("provider", "address"); s.set("model", "m"); s.set("url", "http://x"); s.set("budget_tokens", "900000")
    pr = Proposals(tmp_path)
    cur = Curator(tmp_path, recs, s, owner="Alex", proposals=pr)
    m = Scripted([{"n": 0, "recommend": "approve", "why": "matches how the nas is set up now"},       # sorted: approve first
                  {"n": 1, "close": True, "answer": "dropped — backups stay on the nas", "evidence": "[3]", "recommend": "dismiss"},
                  {"n": 2, "close": True, "answer": "made up", "evidence": "[1]"},                    # its own line: no proof
                  {"n": 3, "recommend": "answer", "answer": "", "why": "x"}])                         # an answer needs text
    summary = {"usage": {"input_tokens": 0, "output_tokens": 0}, "note": ""}
    tidy.run(cur, m, summary)
    assert summary["tidy"]["closed"] == [q1["id"]] and recs.get(q1["id"])["status"] == "resolved"
    assert "[3]" in recs.get(q1["id"])["history"][-1]["note"] or "[3]" in json.dumps(recs.get(q1["id"]))
    assert recs.get(q2["id"])["status"] == "open" and recs.get(q3["id"])["status"] == "open"
    assert summary["usage"]["input_tokens"] == 2000 and len(m.calls) == 1
    assert "forget the attic disk" in m.calls[0][1] and "Alex:" in m.calls[0][1]
    its = {i["id"]: i for i in queue.items(recs, tmp_path, proposals=pr)}
    assert its[prop["id"]]["recommend"] == {"action": "approve", "why": "matches how the nas is set up now"}
    assert "recommend" not in its[q3["id"]] and its[q3["id"]]["answers"]["dismiss"]
    m2 = Scripted([])
    tidy.run(cur, m2, {"usage": {"input_tokens": 0, "output_tokens": 0}, "note": ""})
    assert m2.calls == []                                                     # nothing changed: not asked again
    out = queue.apply_recommended(recs, tmp_path, OWNER, "Alex", proposals=pr)
    assert out["applied"] == [{"id": prop["id"], "action": "approve"}] and recs.get(prop["id"])["status"] == "accepted"


def test_tidy_skips_without_budget(tmp_path):
    recs = Records(tmp_path / "records.db")
    s = AISettings(tmp_path)
    s.set("provider", "address"); s.set("model", "m"); s.set("url", "http://x"); s.set("budget_tokens", "10000")
    cur = Curator(tmp_path, recs, s, owner="Alex", proposals=Proposals(tmp_path))
    summary = {"usage": {"input_tokens": 0, "output_tokens": 0}, "note": ""}
    m = Scripted([])
    tidy.run(cur, m, summary)
    assert m.calls == [] and summary["tidy"]["note"].startswith("skipped")


def test_thorough_owners_get_the_upkeep_note_and_hooks_stay_quiet(tmp_path):
    from brain import check
    recs = Records(tmp_path / "records.db")

    class S:
        def get(self, k):
            return {"attention": "thorough", "provider": "off"}.get(k, "")
    out = check.check(tmp_path, recs, "homelab", S())
    assert "upkeep_note" in out and check.as_text(out, "homelab") == ""
