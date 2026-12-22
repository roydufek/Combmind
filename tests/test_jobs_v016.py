"""v0.16.0 — the in-container jobs that replace the host cron scripts (collect, mirror, backup)."""
import datetime as dt
import json
import sqlite3
import time

from starlette.testclient import TestClient

from brain import archive
from brain.index import Index
from brain.jobs import Jobs
from brain.records import Records
from brain.viewer import build_viewer

from test_archive import claude_session, codex_session


def _jobs(tmp_path, **kw):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    return Jobs(data, private_source=lambda: {"health"}, host="ai", claude=tmp_path / "claude", codex=tmp_path / "codex",
                projects=tmp_path / "projects", **kw)


def test_enabled_follows_mounts(tmp_path):
    j = _jobs(tmp_path)
    assert j.enabled() == {"collect": False, "mirror": False, "backup": True, "curate": False, "garden": False}
    (tmp_path / "codex").mkdir()
    (tmp_path / "projects").mkdir()
    assert j.enabled() == {"collect": True, "mirror": True, "backup": True, "curate": False, "garden": False}


def test_collect_imports_only_changed_files(tmp_path):
    claude_session(tmp_path / "claude" / "-home-ai-projects-homelab", cwd="/home/alex/projects/homelab")
    codex_session(tmp_path / "codex" / "2026" / "12" / "01")
    j = _jobs(tmp_path)
    r = j.run("collect")
    assert r["ok"] and r["result"].startswith("2 changed threads")
    con = archive.db(j.data)
    assert {row[0] for row in con.execute("SELECT host FROM threads")} == {"ai"}
    assert con.execute("SELECT count(*) FROM messages").fetchone()[0] > 0
    con.close()
    assert j.run("collect")["result"].startswith("0 changed")          # nothing new → nothing parsed
    # a session that grew is re-imported
    f = next((tmp_path / "claude").rglob("*.jsonl"))
    f.write_text(f.read_text() + "\n" + json.dumps({"type": "assistant", "uuid": "z", "timestamp": "2026-12-07T13:00:00Z",
                                                     "message": {"content": [{"type": "text", "text": "later"}]}}))
    assert j.run("collect")["result"].startswith("1 changed")
    st = json.loads((j.data / "jobs.json").read_text())
    assert st["collect"]["ok"] and st["collect"]["last_ok"]


def test_mirror_swaps_in_a_host_root_and_index_reads_it(tmp_path):
    p = tmp_path / "projects"
    (p / "homelab" / "infra").mkdir(parents=True)
    (p / "homelab" / "AGENTS.md").write_text("# homelab\n")
    (p / "homelab" / "infra" / "nasbox.md").write_text("# nasbox\n## What runs on nasbox?\nTraefik edge.\n")
    (tmp_path / "claude").mkdir()
    j = _jobs(tmp_path)
    r = j.run("mirror")
    assert r["ok"], r
    man = json.loads((j.data / "sources-ai" / "manifest.json").read_text())
    assert "health" in man["private"] and any(f["rel"] == "infra/nasbox.md" for f in man["files"])
    idx = Index(j.data / "brain.db", j.data / "sources")
    idx.refresh()
    assert idx.stats()["files"] >= 2


def test_failed_job_is_recorded_not_raised(tmp_path):
    j = _jobs(tmp_path)
    j.collect = lambda: (_ for _ in ()).throw(RuntimeError("disk gone"))
    r = j.run("collect")
    assert r["ok"] is False and "disk gone" in r["result"] and r["last_ok"] == ""


def test_backup_copies_and_rotates(tmp_path):
    j = _jobs(tmp_path)
    Records(j.data / "records.db", j.data / "dump", "Alex").record(type="fact", project="homelab", title="x is y")
    con = archive.db(j.data)
    con.close()
    start = dt.date(2026, 11, 1)                                   # a Sunday
    for i in range(20):
        j.backup(start + dt.timedelta(days=i))
    nights = sorted(p.name for p in (j.data / "backups").iterdir())
    assert len(nights) == 14 and nights[-1] == (start + dt.timedelta(days=19)).isoformat()
    assert sum((j.data / "backups" / n / "archive.db").is_file() for n in nights) == 2
    copy = sqlite3.connect(j.data / "backups" / nights[-1] / "records.db")
    assert copy.execute("SELECT count(*) FROM records").fetchone()[0] == 1


def test_due(tmp_path, monkeypatch):
    j = _jobs(tmp_path)
    now = time.time()
    assert j.due("collect", now) and j.due("backup", now)          # never ran → due (backup catches up once on start)
    j.state["collect"] = {"last_run": dt.datetime.fromtimestamp(now - 60).astimezone().isoformat()}
    assert not j.due("collect", now)
    monkeypatch.setenv("BRAIN_COLLECT_SECONDS", "30")
    assert j.due("collect", now)
    j.state["backup"] = {"last_run": dt.datetime.fromtimestamp(now).astimezone().isoformat()}
    assert not j.due("backup", now)


def test_health_and_run_now_api(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_VIEWER_AUTH", "proxy")
    (tmp_path / "projects" / "demo").mkdir(parents=True)
    (tmp_path / "projects" / "demo" / "AGENTS.md").write_text("# demo\n")
    j = _jobs(tmp_path)
    recs = Records(j.data / "records.db", j.data / "dump", "Alex")
    idx = Index(j.data / "brain.db", j.data / "sources")
    c = TestClient(build_viewer(j.data, "Alex", recs, idx, None, jobs=j))
    h = {"Remote-User": "alex"}
    hc = {**h, "Origin": "http://testserver"}
    body = c.get("/api/health", headers=h).json()
    assert body["jobs"]["mirror"]["enabled"] and not body["jobs"]["collect"]["enabled"]
    assert c.post("/api/jobs/collect/run", headers=hc, json={}).status_code == 400
    assert c.post("/api/jobs/nope/run", headers=hc, json={}).status_code == 404
    r = c.post("/api/jobs/mirror/run", headers=hc, json={})          # v0.24.12: starts it, returns at once
    assert r.status_code == 200 and r.json()["started"]
    for _ in range(100):
        if "mirror" not in j.running and j.state.get("mirror"):
            break
        time.sleep(0.05)
    assert j.state["mirror"]["ok"]
    jobs = c.get("/api/jobs", headers=h).json()                     # v0.24.13: the jobs alone (the Health page polls it)
    assert jobs["mirror"]["ok"] and set(jobs) == {"collect", "mirror", "backup", "curate", "garden"}
