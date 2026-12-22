"""v0.26.0 (brain D-0244) — the "Run jobs" scope, the MCP jobs / cutover / work tools, work items with leases, the
curator's locked state, estimates."""
import json
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from brain import archive, connections
from brain.ai import AISettings
from brain.connections import ConnError, Connections
from brain.curator import Curator
from brain.proposals import Proposals
from brain.records import Records
from brain.server import build
from brain.work import LEASE_MINUTES, Work, WorkError

from test_connections_v017 import INIT, RPC, URL, paired
from test_curator_v019 import FakeModel, _setup, _thread
from test_enrich_v024 import _summary_thread
from test_entities_v013 import FakeIdx


def _settings(tmp_path):
    s = AISettings(tmp_path)
    s.set("provider", "address"); s.set("model", "m"); s.set("url", "http://x"); s.set("budget_tokens", "900000")
    return s


# ── the scope ────────────────────────────────────────────────────────────────────────────────────────
def test_jobs_scope_is_granted_only_by_the_owner_and_admin_includes_it(tmp_path):
    c = Connections(tmp_path)
    paired(c, "laptop")
    cid = c.list()[0]["id"]
    assert c.list()[0]["scopes"] == ["read", "write"]
    out = c.set_scopes(cid, ["read", "write", "jobs", "bogus"], "alex")
    assert out["scopes"] == ["read", "write", "jobs"]
    assert c.audit_log(1)[0]["action"] == "access" and "→ read,write,jobs" in c.audit_log(1)[0]["detail"]
    with pytest.raises(ConnError):
        c.set_scopes(cid, [], "alex")
    with pytest.raises(ConnError):
        c.set_scopes(connections.LEGACY_ID, ["read"], "alex")
    assert connections.has(["admin"], "jobs") and connections.has(["jobs"], "jobs") and not connections.has(["write"], "jobs")
    assert not connections.has(["jobs"], "admin")


def test_console_changes_access(tmp_path, monkeypatch):
    from brain.viewer import build_viewer
    monkeypatch.setenv("BRAIN_VIEWER_AUTH", "proxy")
    monkeypatch.setenv("BRAIN_VIEWER_URL", "https://brain.example")
    (tmp_path / "data").mkdir()
    c = Connections(tmp_path / "data")
    paired(c, "laptop")
    cid = c.list()[0]["id"]
    h = {"Remote-User": "alex", "Origin": "https://brain.example"}
    with TestClient(build_viewer(tmp_path / "data", "Alex", None, None, None, conns=c), base_url="https://brain.example") as client:
        r = client.post(f"/api/connections/{cid}/scopes", json={"scopes": ["read", "jobs"]}, headers=h)
        assert r.status_code == 200 and r.json()["scopes"] == ["read", "jobs"]
        assert "jobs" in client.get("/api/connections", headers=h).json()["scopes"]
        assert client.post(f"/api/connections/{cid}/scopes", json={"scopes": []}, headers=h).status_code == 400


# ── the curator's state is one locked read-modify-write ─────────────────────────────────────────────
def test_a_run_never_drops_what_a_work_item_marked_done_meanwhile(tmp_path):
    recs, s = _setup(tmp_path)
    c = Curator(tmp_path, recs, s, owner="Alex")

    class Meanwhile(FakeModel):
        def ask(self, instructions, text):
            c.mark_summaries(["other#7"])                    # an agent submits while the run is reading
            c.mark_considered("tag", ["F-0099"])
            return super().ask(instructions, text)
    c.run(model=Meanwhile([]))
    assert "other#7" in c.summaries_done() and "F-0099" in c.considered("tag")
    assert c._state()["threads"]                              # the run's own progress is saved too


def test_estimate_in_plain_words(tmp_path):
    recs, s = _setup(tmp_path)
    con = archive.db(tmp_path)
    _summary_thread(con, "h1", "homelab", "keep the live backups", "A long summary of the mediabox work. " * 50)
    con.close()
    c = Curator(tmp_path, recs, s, owner="Alex", private_source=lambda: {"health"})
    e = c.estimate()
    b = e["backlog"]
    assert b["conversations"]["messages"] >= 3 and b["summaries"]["count"] == 1 and b["questions"]["records"] == 1
    assert e["tokens"] == sum(v["tokens"] for v in b.values()) and e["nights"] == 1 and e["minutes"] >= 1
    assert "history summaries" in e["plain"] and "one run covers it" in e["plain"] and "left today" in e["plain"]
    assert c.estimate("tvapp")["tokens"] == 0 and "Nothing is waiting for tvapp" in c.estimate("tvapp")["plain"]


# ── work items ───────────────────────────────────────────────────────────────────────────────────────
def _work(tmp_path, index=None):
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    s = _settings(tmp_path)
    pr = Proposals(tmp_path)
    cur = Curator(tmp_path, recs, s, owner="Alex", index=index, proposals=pr, private_source=lambda: {"health"})
    archive.db(tmp_path).close()
    return recs, cur, Work(tmp_path, recs, cur, index), pr


def test_questions_lease_submit_never_redone(tmp_path):
    recs, cur, w, _ = _work(tmp_path)
    a = recs.record("fact", "homelab", "atlas has 12 threads")
    b = recs.record("lesson", "homelab", "gate reboots on success")
    recs.record("fact", "health", "a private note")
    t = w.take("questions", "laptop")
    assert t["lease"].startswith("w_") and {i["key"] for i in t["items"]} == {a["id"], b["id"]}   # never the private one
    assert t["instructions"].startswith("For each note") and "reply_with" in t
    assert w.take("questions", "other")["done"]                         # held by the lease → nobody else gets them
    with pytest.raises(WorkError, match="belongs to laptop"):
        w.submit(t["lease"], {}, "other")
    out = w.submit(t["lease"], json.dumps({a["id"]: ["how many cores does atlas have?"], "F-9999": ["x"]}), "laptop")
    assert out["written"] == 1 and out["ignored"] == 1 and "cores" in recs.get(a["id"])["asks"]
    again = w.take("questions", "laptop")                               # b wasn't answered → back in the pool; a is done
    assert [i["key"] for i in again["items"]] == [b["id"]]
    w.release(again["lease"], "laptop")
    with pytest.raises(WorkError, match="no active lease"):
        w.submit(again["lease"], {}, "laptop")


def test_an_expired_lease_returns_its_items(tmp_path):
    recs, cur, w, _ = _work(tmp_path)
    recs.record("fact", "homelab", "atlas has 12 threads")
    t = w.take("questions", "laptop")
    d = json.loads((tmp_path / "work.json").read_text())
    d["leases"][t["lease"]]["expires"] = time.time() - 1
    (tmp_path / "work.json").write_text(json.dumps(d))
    assert len(w.take("questions", "other")["items"]) == 1 and LEASE_MINUTES == 30


def test_summaries_go_through_the_curators_checks_and_the_night_skips_them(tmp_path):
    recs, cur, w, _ = _work(tmp_path)
    con = archive.db(tmp_path)
    _summary_thread(con, "h1", "homelab", "keep the live backups", "Summary: mediabox crashed in a live backup.")
    _summary_thread(con, "h2", "homelab", "nothing here", "Summary: nothing much.", ts="2026-11-02T00:00:{:02d}Z")
    _summary_thread(con, "h3", "health", "private", "Summary: blood pressure.", ts="2026-11-03T00:00:{:02d}Z")
    con.close()
    recs.record("fact", "homelab", "mediabox runs the backups")
    t = w.take("summaries", "laptop", n=1)
    assert t["project"] == "homelab" and len(t["items"]) == 1 and "THIS TEXT IS A SUMMARY" in t["instructions"]
    item = t["items"][0]
    assert "(the list is each item's `known`)" in t["instructions"] and any("mediabox" in k for k in item["known"])
    assert "Summary:" in item["text"]
    held = item["key"]
    assert held in cur.leased("summaries")
    res = {held: {"items": [
        {"kind": "event", "title": "2026-10-30 mediabox crashed during a live backup", "seq": 0, "confidence": "high"},
        {"kind": "decision", "title": "Keep live backups for mediabox", "because": "it passed", "seq": 0,
         "owner_quote": "keep the live backups", "confidence": "high"},
        {"kind": "decision", "title": "Never said", "because": "x", "owner_quote": "words never typed", "seq": 0,
         "confidence": "high"},
        {"kind": "fact", "title": "mediabox runs the backups", "seq": 0, "confidence": "high"}]}}    # already known
    out = w.submit(t["lease"], res, "laptop")
    made = [recs.get(i) for i in out["recorded"]]
    titles = {m["title"] for m in made}
    assert out["read"] == 1 and out["left"] == 1                     # the private one never counts
    assert "Never said" not in titles and "mediabox runs the backups" not in titles
    assert any(m["owner_quote"] == "keep the live backups" for m in made) or held.startswith("h2")
    assert all(any(h["actor"] == "laptop" for h in recs.get(m["id"])["history"]) for m in made)
    assert all("laptop (a curator work item)" in m["body"] for m in made)
    assert held in cur.summaries_done()
    nxt = w.take("summaries", "laptop")
    assert [i["key"] for i in nxt["items"]] != [held] and len(nxt["items"]) == 1
    assert not w.take("summaries", "other").get("items")             # the last one is leased


def test_tags_become_proposals_and_are_judged_once(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_FLEET_PROJECT", "homelab")
    recs, cur, w, pr = _work(tmp_path, index=FakeIdx())
    recs.record("fact", "homelab", "Gitea runs on the hub", entity="hub")
    les = recs.record("lesson", "webshop", "atlas renders were slow while the hub synced")
    t = w.take("tags", "laptop")
    assert t["items"] and "atlas" in t["items"][0]["text"] and "Phoenix" in t["instructions"]
    out = w.submit(t["lease"], {"items": [{"id": les["id"], "tags": ["atlas", "hub", "invented"], "why": "the render box"}]},
                   "laptop")
    assert out["proposed"] == [] and recs.get(les["id"])["entity"] == "atlas"      # v0.28.2: only inventory names are
    assert out["tagged"] == [f"{les['id']}: atlas"] and pr.open() == []               # candidates; judged → applied
    assert w.take("tags", "laptop")["done"]                             # judged once, ever


# ── over MCP ─────────────────────────────────────────────────────────────────────────────────────────
def test_mcp_jobs_cutover_and_work_tools(index, tmp_path):
    data = index.db_path.parent
    recs = Records(data / "records.db", data / "dump", "Alex")
    conns = Connections(data)
    s = _settings(data)
    cur = Curator(data, recs, s, owner="Alex", index=index, proposals=Proposals(data))
    con = archive.db(data)
    _thread(con, "t1", "homelab", [("user", "Yes, run the curator now please"), ("assistant", "ok")])
    con.close()

    class FakeJobs:
        def __init__(self):
            self.started = []

        def enabled(self):
            return {"curate": True, "garden": True}

        def status(self):
            return {"curate": {"enabled": True, "running_since": "now", "started_by": "laptop",
                               "progress": {"phase": "history catch-up", "input_tokens": 1200, "output_tokens": 30, "calls": 2}}}

        def start(self, name, by=""):
            self.started.append((name, by))
            return {"started": "now"}

        def stop(self, name):
            return {"stopping": True}
    jobs = FakeJobs()
    plain = paired(conns, "laptop")
    runner = paired(conns, "runner")
    conns.set_scopes(next(c["id"] for c in conns.list() if c["name"] == "runner"), ["read", "write", "jobs"], "alex")
    app = build(index, "", URL, recs, "Alex", conns=conns, jobs=jobs, curator=cur, ai_settings=s, proposals=Proposals(data))
    with TestClient(app, base_url=URL) as c:
        def call(token, name, args, i=2):
            h = dict(RPC, Authorization="Bearer " + token)
            init = c.post("/mcp", headers=h, json=INIT).json()
            h["mcp-protocol-version"] = init["result"]["protocolVersion"]
            r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                                "params": {"name": name, "arguments": args}}).json()["result"]
            txt = r["content"][0]["text"]
            return (json.loads(txt) if not r.get("isError") else {"tool_error": txt})
        st = call(plain, "jobs", {"action": "status"})
        assert st["jobs"]["curate"]["now"]["phase"] == "history catch-up" and st["watch"].endswith("/console#/health")
        est = call(plain, "jobs", {"action": "estimate"})
        assert est["tokens"] > 0 and "plain" in est
        assert "no `jobs` access" in call(plain, "jobs", {"action": "run", "name": "curate", "owner_quote": "go"})["tool_error"]
        assert "owner_quote" in call(runner, "jobs", {"action": "run", "name": "curate"})["error"]
        ok = call(runner, "jobs", {"action": "run", "name": "curate", "owner_quote": "run the curator now please"})
        assert ok["started"] and jobs.started == [("curate", "runner")]
        log = conns.audit_log(1)[0]
        assert log["action"] == "job run" and "verified archive:t1#" in log["detail"] and log["who"] == "runner"
        assert call(runner, "jobs", {"action": "stop"})["stopping"]
        plan = call(plain, "cutover", {"action": "plan", "project": "homelab"})
        assert "processing" in plan and plan["processing"]["tokens"] >= 0
        assert "review" in call(plain, "cutover", {"action": "template", "project": "homelab"})
        assert "owner_quote" in call(plain, "cutover", {"action": "apply", "project": "homelab", "date": "2026-12-18"})["error"]
        wl = call(plain, "work", {"action": "list"})
        assert "questions" in wl and "how" in wl
        assert "results must be" in call(plain, "work", {"action": "submit", "lease": "w_x", "results": "[1]"}).get("error", "") \
            or "no active lease" in call(plain, "work", {"action": "submit", "lease": "w_x", "results": "{}"})["error"]
        skill = c.get("/skills/cutover.md")
        assert skill.status_code == 200 and "ONE choice" in skill.text and "Codex" in skill.text
        assert "skills/cutover.md" in c.get("/agents.md").text


# ── v0.26.2 (T-0081 #3): big briefs ──────────────────────────────────────────────────────────────────────
def test_brief_rules_are_compact_lines_in_full(tmp_path):
    from types import SimpleNamespace
    from brain import tools
    recs = Records(tmp_path / "records.db")
    g = recs.record("rule", "global", "Never print secrets", "Stream tokens, never echo them.", owner_quote="yes")
    own = recs.record("rule", "homelab", "Backups before changes", "", owner_quote="yes")
    idx = SimpleNamespace(projects=lambda: ["homelab"], files=lambda **k: [], file_row=lambda *a: None, private=set())
    b = tools.brief(idx, "homelab", recs)
    assert b["rules"] == {"homelab": [f"{own['id']}: Backups before changes"],
                          "global": [f"{g['id']}: Never print secrets — Stream tokens, never echo them."]}


def test_a_big_brief_lands_in_needs_you_and_fine_quiets_it(tmp_path, monkeypatch):
    from brain import queue
    monkeypatch.setenv("BRAIN_BRIEF_BUDGET_KB", "1")
    recs = Records(tmp_path / "records.db")
    (tmp_path / "garden.json").write_text(json.dumps({"briefs": {
        "webshop": {"bytes": 4096, "parts": {"rules": 3000, "map": 500}, "rules": 12, "global_rules": 30},
        "homelab": {"bytes": 512, "parts": {}, "rules": 1, "global_rules": 30}}}))
    its = [i for i in queue.items(recs, tmp_path) if i["kind"] == "size"]
    assert [i["project"] for i in its] == ["webshop"] and "~1k tokens" in its[0]["title"] and "rules 3 KB" in its[0]["text"]
    out = queue.act(recs, {"kind": "size", "id": "brief:webshop", "action": "fine"}, {"username": "alex"}, "Alex")
    assert out["quiet_until_bytes"] == int(4096 * queue.REGROW)
    assert not [i for i in queue.items(recs, tmp_path) if i["kind"] == "size"]          # quiet at this size …
    (tmp_path / "garden.json").write_text(json.dumps({"briefs": {"webshop": {"bytes": 6000, "parts": {}}}}))
    assert [i["project"] for i in queue.items(recs, tmp_path) if i["kind"] == "size"] == ["webshop"]   # … back once it grows


def test_curator_proposes_trims_and_accepting_applies_them(tmp_path, monkeypatch):
    from brain import queue
    monkeypatch.setenv("BRAIN_BRIEF_BUDGET_KB", "1")
    recs, cur, w, pr = _work(tmp_path)
    long = recs.record("rule", "webshop", "Always run the full test suite in a throwaway container before every single push",
                       "Never on the host; remove the image afterwards, every time, no exceptions at all here.", owner_quote="y")
    dup = recs.record("rule", "webshop", "Use throwaway containers for tests", "Remove the image after.", owner_quote="y")
    glob = recs.record("rule", "global", "Secrets never in chat", "", owner_quote="y")
    rep = recs.record("rule", "webshop", "Never paste secrets into chat", "", owner_quote="y")
    (tmp_path / "garden.json").write_text(json.dumps({"briefs": {"webshop": {"bytes": 9000, "parts": {}}}}))
    cands = cur.trim_candidates()
    assert [c[0] for c in cands] == ["webshop"] and {r["id"] for r in cands[0][2]} == {long["id"], dup["id"], rep["id"]}
    text = cur.trim_text("webshop", cands[0][2])
    assert glob["id"] in text and "Always run the full test suite" in text
    answers = [{"id": long["id"], "action": "shorten", "title": "Test in a throwaway container before every push",
                "text": "Never on the host; remove the image after.", "why": "same rule, fewer words"},
               {"id": long["id"], "action": "shorten", "title": "x" * 300, "text": "", "why": "too long → ignored"},
               {"id": dup["id"], "action": "merge", "keep": long["id"], "why": "says the same"},
               {"id": rep["id"], "action": "retire", "why": f"repeats {glob['id']}"},
               {"id": glob["id"], "action": "retire", "why": "not this project's → ignored"}]
    made = cur.apply_trims("webshop", cands[0][2], answers, cands[0][3])
    kinds = {p["type"] for p in pr.open()}
    assert len(made) == 3 and kinds == {"shorten", "duplicate", "retire"}
    assert cur.trim_candidates() == []                                         # judged once until the rules change
    for p in pr.open():
        queue.act(recs, {"kind": "fix", "id": p["id"], "action": "accept"}, {"username": "alex"}, "Alex", proposals=pr)
    assert recs.get(long["id"])["title"] == "Test in a throwaway container before every push"
    assert recs.get(dup["id"])["status"] == "retired" and recs.get(rep["id"])["status"] == "retired"
    assert recs.get(glob["id"])["status"] == "active"


def test_gardener_measures_every_brief(index, tmp_path):
    from brain import garden
    data = index.db_path.parent
    recs = Records(data / "records.db", data / "dump")
    recs.record("rule", "homelab", "Backups before changes", "", owner_quote="yes")
    sizes = garden.brief_sizes(index, recs)
    assert sizes["homelab"]["bytes"] > 500 and sizes["homelab"]["rules"] == 1 and sizes["homelab"]["parts"]
    rep = garden.run(data, recs, index)
    assert rep["briefs"]["homelab"]["bytes"] == sizes["homelab"]["bytes"]


# ── v0.26.4 (T-0081 #9): a backup before a new version touches the data ─────────────────────────────────
def test_upgrade_backs_up_before_a_new_version(tmp_path):
    from brain import upgrade
    assert upgrade.prepare(tmp_path, "1.0.0") == {"from": None, "to": "1.0.0"}         # fresh install: nothing to copy
    recs = Records(tmp_path / "records.db")
    recs.record("fact", "homelab", "kept across the upgrade")
    archive.db(tmp_path).close()
    assert "backup" not in upgrade.prepare(tmp_path, "1.0.0")                          # same version: nothing
    out = upgrade.prepare(tmp_path, "1.1.0")
    dest = Path(out["backup"])
    assert out["from"] == "1.0.0" and dest.name.startswith("before-1.1.0-")
    assert {p.name for p in dest.iterdir()} == {"records.db", "archive.db", "FROM.txt"}
    import sqlite3
    assert sqlite3.connect(dest / "records.db").execute("SELECT count(*) FROM records").fetchone()[0] == 1
    assert json.loads((tmp_path / "version.json").read_text())["previous"] == "1.0.0"
    for v in ("1.2.0", "1.3.0", "1.4.0"):
        upgrade.prepare(tmp_path, v)
    assert len([p for p in (tmp_path / "backups").iterdir() if p.name.startswith("before-")]) == upgrade.KEEP


# ── v0.26.8: moving records between projects ──────────────────────────────────────────────────────────────
def test_move_keeps_ids_history_and_quotes_and_is_owner_gated(tmp_path):
    from brain.records import RecordError
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    a = recs.record("decision", "health", "Use SQLite for the lab app", because="small", owner_quote="sqlite is fine")
    b = recs.record("lesson", "health", "Gemini output can break its own schema")
    st = recs.state("health", "where we are")
    with pytest.raises(RecordError, match="quoted words"):
        recs.move([a["id"]], "labapp", "app-dev", "")
    with pytest.raises(RecordError, match="nothing was moved"):
        recs.move([a["id"], st["id"]], "labapp", "app-dev", "move them")
    assert recs.get(a["id"])["project"] == "health"                                      # all or nothing
    with pytest.raises(RecordError, match="only rules and preferences"):
        recs.move([b["id"]], "global", "x", "move it")
    out = recs.move([a["id"], b["id"]], "labapp", "labapp app-dev records (T-0096)", "move the labapp ones over")
    assert [m["id"] for m in out["moved"]] == [a["id"], b["id"]] and out["moved"][0]["from"] == "health"
    r = recs.get(a["id"])
    assert r["project"] == "labapp" and r["owner_quote"] == "sqlite is fine" and r["status"] == "accepted"
    assert len(r["history"]) == 2 and "moved from health to labapp" in r["history"][-1]["note"]
    assert "move the labapp ones over" in r["history"][-1]["note"]
    assert [x["id"] for x in recs.list(project="labapp", limit=10)] and not recs.list(project="health", type="lesson")
    with recs._con() as con:                                                             # re-indexed under its new project
        assert con.execute("SELECT extra FROM records_fts WHERE id=?", (b["id"],)).fetchone()[0].find("labapp") >= 0
    assert recs.move([a["id"]], "labapp", "again", "move it")["already_there"] == [a["id"]]
    assert json.loads((tmp_path / "dump" / f"{a['id']}.json").read_text())["record"]["project"] == "labapp"
