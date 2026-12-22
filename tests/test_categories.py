"""v0.6.0 — viewer tabs: Main / Side chats / Scheduled (Alex 12-09, brain M-0003)."""
import io
import json
import sqlite3

from starlette.testclient import TestClient

from brain import archive
from brain.viewer import build_viewer

SCHED = ('<scheduled-task name="am-gate-check" file="C:\\Users\\alex\\.claude\\scheduled-tasks\\am-gate-check\\SKILL.md">\n'
         'This is an automated run of a scheduled task.')


def test_categorize():
    c = archive.categorize
    assert c("subagent", "x", "homelab", SCHED) == ("agent", "")
    assert c("main", "Affiliate Machine — gate check", "webshop", SCHED) == ("scheduled", "am-gate-check")
    assert c("main", "homelab_cd", "homelab", "hi") == ("main", "")
    assert c("main", "homelab", "homelab", "Hey there!") == ("main", "")
    assert c("main", " Trading_CD ", "trading", "") == ("main", "")
    assert c("main", "Homelab Status and Swap File Decision", "scratch", "Where are we?") == ("side", "")
    assert c("main", "homelab", "scratch", "") == ("side", "")                 # named like ANOTHER project = not main
    assert c("main", "", "", "") == ("side", "")
    assert c("main", "x", "p", "  " + SCHED) == ("scheduled", "am-gate-check")    # leading whitespace tolerated
    assert c("main", "x", "p", "please run <scheduled-task name=\"a\">") == ("side", "")   # only a LEADING wrapper counts


def thread(tid, title, project, first, kind="main", parent=""):
    return {"id": tid, "source": "claude", "host": "oldpc", "project": project, "title": title, "started": "2026-12-01T00:00:00Z",
            "ended": f"2026-12-0{len(tid) % 9 + 1}T00:00:00Z", "kind": kind, "parent": parent,
            "messages": [{"role": "user", "kind": "text", "text": first, "ts": "t"},
                         {"role": "assistant", "kind": "text", "text": "ok", "ts": "t"}]}


def load(data):
    rows = [thread("m1", "webshop_cd", "webshop", "let's go"),
            thread("s1", "Affiliate Machine — gate check every 3 hours", "webshop", SCHED),
            thread("s22", "Affiliate Machine — gate check every 3 hours", "webshop", SCHED),
            thread("x1", "Quick question about DNS", "homelab", "why is DNS slow?"),
            thread("a1", "review", "webshop", "review this", kind="subagent", parent="m1"),
            thread("h1", "health", "health", "labs")]
    lines = "\n".join(json.dumps({"thread": t, "file": f"claude:{t['id']}", "size": 1, "mtime": 1.0}) for t in rows)
    archive.receive(io.StringIO(lines), data)
    (data / "sources").mkdir(parents=True, exist_ok=True)
    (data / "sources" / "manifest.json").write_text(json.dumps({"files": [], "private": ["health"]}))


def test_store_classifies_and_viewer_tabs(tmp_path):
    data = tmp_path / "data"
    load(data)
    con = archive.db(data)
    got = dict(con.execute("SELECT id, category || ':' || task FROM threads").fetchall())
    assert got == {"m1": "main:", "s1": "scheduled:am-gate-check", "s22": "scheduled:am-gate-check", "x1": "side:",
                   "a1": "agent:", "h1": "main:"}
    c = TestClient(build_viewer(data))
    assert c.get("/api/counts").json() == {"main": 1, "side": 1, "scheduled": 2}          # health hidden, subagent excluded
    assert c.get("/api/counts?private=1").json()["main"] == 2
    assert c.get("/api/counts?project=homelab").json() == {"main": 0, "side": 1, "scheduled": 0}
    assert c.get("/api/counts?q=gate").json()["scheduled"] == 2
    assert {t["id"] for t in c.get("/api/threads?category=scheduled").json()} == {"s1", "s22"}
    assert [t["id"] for t in c.get("/api/threads?category=side").json()] == ["x1"]
    assert c.get("/api/threads?category=scheduled").json()[0]["task"] == "am-gate-check"
    assert len(c.get("/api/threads?category=bogus").json()) == 4                        # unknown tab = no filter (old behaviour)
    assert c.get("/api/thread/s1").json()["category"] == "scheduled"
    page = c.get("/").text
    assert 'data-cat="main"' in page and 'data-cat="side"' in page and 'data-cat="scheduled"' in page


def test_migration_backfills_an_old_archive(tmp_path):
    """A v0.5 archive.db (no category/task columns) is upgraded in place the first time it is opened."""
    db = tmp_path / "data" / "archive" / "archive.db"
    db.parent.mkdir(parents=True)
    old = sqlite3.connect(db)
    old.executescript("""
      CREATE TABLE threads(id TEXT PRIMARY KEY, source TEXT, host TEXT, project TEXT, title TEXT, started TEXT,
          ended TEXT, kind TEXT, parent TEXT, n INTEGER, file TEXT, size INTEGER, mtime REAL);
      CREATE TABLE messages(thread TEXT, seq INTEGER, uuid TEXT, ts TEXT, role TEXT, kind TEXT, text TEXT,
          image TEXT, tool TEXT, error INTEGER, PRIMARY KEY(thread, seq));""")
    old.executemany("INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", [
        ("t1", "claude", "oldpc", "trading", "trading_cd", "s", "e1", "main", "", 1, "f1", 1, 1.0),
        ("t2", "claude", "oldpc", "trading", "Morning brief (trading, shadow)", "s", "e2", "main", "", 2, "f2", 1, 1.0),
        ("t3", "claude", "oldpc", "trading", "agent", "s", "e3", "subagent", "t1", 1, "f3", 1, 1.0),
        ("t4", "claude", "ai", "scratch", "Side question", "s", "e4", "main", "", 0, "f4", 1, 1.0)])
    old.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)", [
        ("t1", 1, None, "t", "user", "text", "hello", None, None, 0),
        ("t2", 1, None, "t", "tool", "tool_call", "→ x", None, None, 0),          # first USER TEXT message is what counts
        ("t2", 2, None, "t", "user", "text", '<scheduled-task name="morning-brief" file="x">\nrun', None, None, 0),
        ("t3", 1, None, "t", "user", "text", "do it", None, None, 0)])
    old.commit(); old.close()
    con = archive.db(tmp_path / "data")
    got = {r[0]: (r[1], r[2]) for r in con.execute("SELECT id, category, task FROM threads")}
    assert got == {"t1": ("main", ""), "t2": ("scheduled", "morning-brief"), "t3": ("agent", ""), "t4": ("side", "")}
    con.close()
    archive.db(tmp_path / "data").close()                                                # second open: no-op, no error
