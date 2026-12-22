"""v0.10.0 — meaning search over the archive (brain D-0057) and the `preference` record type (brain D-0058)."""
import hashlib
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import numpy as np
import pytest

from brain import archive, embed, tools
from brain.records import RecordError, Records

SYNONYMS = {"automobile": "car", "vehicle": "car", "mend": "repair", "fix": "repair"}   # the fake model's idea of "meaning"
DIMS = 64


def fake_vector(text: str) -> list[float]:
    v = np.zeros(DIMS, dtype=np.float32)
    body = text.split("Query: ", 1)[-1]
    for w in re.findall(r"[a-z]+", body.lower()):
        w = SYNONYMS.get(w, w)
        v[int(hashlib.md5(w.encode()).hexdigest(), 16) % DIMS] += 1
    return (v / max(np.linalg.norm(v), 1e-9)).tolist()


class FakeServer:
    """An OpenAI-style /v1/embeddings endpoint; counts the texts it was sent."""

    def __init__(self):
        outer = self
        self.texts, self.down, self.sizes = [], False, []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                if outer.down:
                    self.send_response(503); self.end_headers(); return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.texts += body["input"]
                outer.sizes.append(len(body["input"]))
                out = json.dumps({"data": [{"index": i, "embedding": fake_vector(t)} for i, t in enumerate(body["input"])]})
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(out.encode())

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/v1"

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def fake(monkeypatch):
    f = FakeServer()
    monkeypatch.setenv("BRAIN_EMBED_URL", f.url)
    monkeypatch.setenv("BRAIN_EMBED_MODEL", "fake-model")
    embed.INDEX.__init__()
    yield f
    f.close()


def thread(tid, project, title, msgs, kind="main"):
    return {"id": tid, "source": "claude", "host": "ai", "project": project, "title": title, "started": "2026-12-01T00:00:00Z",
            "ended": "2026-12-01T01:00:00Z", "kind": kind, "parent": "",
            "messages": [{"uuid": None, "ts": "2026-12-01T00:00:00Z", "role": r, "kind": k, "text": t} for r, k, t in msgs]}


def load(tmp_path):
    data = tmp_path / "data"
    con = archive.db(data)
    pad = " padding words so the message is long enough to count"
    th = [thread("t1", "homelab", "garage chat", [("user", "text", "my car needs repair at the garage downtown" + pad),
                                                     ("assistant", "text", "book the car repair for monday morning" + pad),
                                                     ("tool", "tool_call", "→ Bash: car repair lookup" + pad)]),
          thread("t2", "homelab", "dns chat", [("user", "text", "the dns resolver keeps timing out at night" + pad),
                                                  ("assistant", "text", "technitium cache settings fixed the timeouts" + pad)]),
          thread("h1", "health", "labs", [("user", "text", "my car accident and the repair of my knee" + pad)]),
          thread("a1", "homelab", "helper agent", [("user", "text", "car repair helper instructions" + pad)], kind="subagent")]
    for t in th:
        con.execute("BEGIN"); archive.store(con, t, t["id"], 1, 1.0); con.commit()
    return data, con


def run_until_done(emb):
    while emb.step():
        pass


def test_worker_embeds_only_eligible_and_keeps_vectors(tmp_path, fake):
    data, con = load(tmp_path)
    emb = embed.Embedder(data, fake.url, "fake-model", lambda: {"health"})
    run_until_done(emb)
    keys = {(r[0], r[1]) for r in con.execute("SELECT thread, seq FROM embeddings")}
    assert keys == {("t1", 1), ("t1", 2), ("t2", 1), ("t2", 2)}          # no tool line, no private project, no subagent
    assert not any("knee" in t for t in fake.texts)                       # private text never left the box
    sent = len(fake.texts)
    t1 = thread("t1", "homelab", "garage chat", [(r, k, t) for r, k, t in con.execute(
        "SELECT role, kind, text FROM messages WHERE thread='t1' ORDER BY seq")])
    con.execute("BEGIN"); archive.store(con, t1, "t1", 2, 2.0); con.commit()            # the thread is re-stored unchanged
    run_until_done(emb)
    assert len(fake.texts) == sent                                        # → nothing re-embedded
    t1["messages"][1]["text"] = "book the car repair for tuesday instead, padding words so it is long enough"
    con.execute("BEGIN"); archive.store(con, t1, "t1", 3, 3.0); con.commit()            # one message changed
    run_until_done(emb)
    assert len(fake.texts) == sent + 1
    t1["messages"] = t1["messages"][:1]
    con.execute("BEGIN"); archive.store(con, t1, "t1", 4, 4.0); con.commit()            # thread shortened
    assert emb.cleanup(con) == 1


def test_model_change_wipes_vectors(tmp_path, fake):
    data, con = load(tmp_path)
    run_until_done(embed.Embedder(data, fake.url, "fake-model", lambda: {"health"}))
    assert con.execute("SELECT count(*) FROM embeddings").fetchone()[0] == 4
    other = embed.Embedder(data, fake.url, "other-model", lambda: {"health"})
    con2 = other._con(); other.ensure_model(con2); con2.close()
    assert con.execute("SELECT count(*) FROM embeddings").fetchone()[0] == 0


def test_hybrid_finds_by_meaning_and_falls_back(tmp_path, fake):
    data, con = load(tmp_path)
    run_until_done(embed.Embedder(data, fake.url, "fake-model", lambda: {"health"}))
    assert archive.search(con, "automobile mend", private={"health"}) == []              # no shared words
    hits = archive.hybrid_search(con, "automobile mend", private={"health"})
    assert hits and hits[0]["thread"] == "t1" and hits[0]["match"] == "meaning" and hits[0]["snippet"]
    both = archive.hybrid_search(con, "dns resolver", private={"health"})
    assert both[0]["thread"] == "t2" and both[0]["match"].endswith("+meaning")
    assert all(h["project"] != "health" for h in archive.hybrid_search(con, "car repair knee", private={"health"}))
    owner = archive.hybrid_search(con, "automobile mend", private={"health"}, role="owner")
    assert owner and all(h["role"] == "owner" for h in owner)
    fake.down = True
    embed.INDEX.__init__()
    assert archive.hybrid_search(con, "dns resolver", private={"health"})[0]["match"] == "all"   # keyword still works
    idx = SimpleNamespace(db_path=data / "brain.db", private={"health"})
    fake.down = False
    assert tools.search_with_archive(idx, None, data, "automobile mend", 3, archive_mode="only")[0]["thread"] == "t1"


def test_meaning_off_without_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("BRAIN_EMBED_URL", raising=False)
    data, con = load(tmp_path)
    assert embed.start(data) is None
    assert archive.hybrid_search(con, "dns resolver", private={"health"})[0]["thread"] == "t2"


def test_preferences(tmp_path):
    recs = Records(tmp_path / "r.db", owner="Alex")
    p = recs.record("preference", "global", "Lead with the answer, then the why")
    assert p["status"] == "proposed" and "quoted words" in p["note"]                  # describes the owner → needs their words
    ok = recs.record("preference", "homelab", "Voice a why-guess for anything odd", owner_quote="yes, always ask me why")
    assert ok["id"].startswith("P-") and ok["status"] == "active"
    with pytest.raises(RecordError, match="preference too long"):
        recs.record("preference", "homelab", "x" * 201, owner_quote="ok")
    with pytest.raises(RecordError, match="too long"):
        recs.amend(ok["id"], "expand", body="y" * 401)
    recs.resolve(p["id"], "approve", owner_quote="yes")
    idx = SimpleNamespace(projects=lambda: ["homelab"], files=lambda **k: [], file_row=lambda *a: None, private=set())
    b = tools.brief(idx, "homelab", recs)
    ids = lambda b: {ln.split(":")[0] for lines in b["preferences"].values() for ln in lines}      # v0.26.2: compact lines
    assert ids(b) == {p["id"], ok["id"]} and "rules" not in b
    assert tools.RECORD_ID.match(ok["id"]) and tools.get(idx, ok["id"], recs)["type"] == "preference"
    assert recs.resolve(ok["id"], "retire")["status"] == "retired"
    assert ids(tools.brief(idx, "homelab", recs)) == {p["id"]}


def test_fuse_adapts_to_full_keyword_matches():
    meaning = [("m1", 5, 0.9), ("k2", 7, 0.8), ("k1", 3, 0.7)]
    strong = [{"thread": "k1", "seq": 1, "match": "all"}, {"thread": "k2", "seq": 2, "match": "all"}]
    out = embed.fuse(strong, meaning, 5)
    assert out[0] == ("k1", 1, "all+meaning")                      # a full keyword match leads, keeps its own message
    assert [t for t, _, _ in out] == ["k1", "k2", "m1"]
    only_kw = [{"thread": "k9", "seq": 9, "match": "all"}]
    assert embed.fuse(only_kw, meaning, 5)[0][0] == "k9"            # full match, found by keywords alone → still first
    weak = [{"thread": "k9", "seq": 9, "match": "partial"}, {"thread": "k2", "seq": 2, "match": "partial"}]
    out = embed.fuse(weak, meaning, 5)
    assert [t for t, _, _ in out].index("m1") < [t for t, _, _ in out].index("k9")   # partial-only → meaning leads
    assert ("k2", 7, "partial+meaning") in out                       # found by both: meaning's message is shown


def test_naming_a_private_project_opens_its_archive(tmp_path, fake):
    data, con = load(tmp_path)
    run_until_done(embed.Embedder(data, fake.url, "fake-model"))                     # default: private projects embedded too
    assert con.execute("SELECT count(*) FROM embeddings WHERE thread='h1'").fetchone()[0] == 1
    idx = SimpleNamespace(db_path=data / "brain.db", private={"health"})
    assert all(h["project"] != "health" for h in tools.search_with_archive(idx, None, data, "knee", 5, archive_mode="only"))
    own = tools.search_with_archive(idx, None, data, "knee", 5, projects=["health"], archive_mode="only")
    assert own and own[0]["project"] == "health" and "include_private=true" in own[0]["context"]


def test_long_messages_are_embedded_in_pieces(tmp_path, fake):
    data, con = load(tmp_path)
    head = "kubernetes cluster upgrade notes " * 62                          # ~2,000 chars about one topic …
    tail = " the zebrafish aquarium heater broke and flooded the garage floor"  # … and the answer only at the end
    long_text = head + tail * 40                                           # pieces 1.. are about the tail topic
    t = thread("t9", "homelab", "long summary", [("user", "summary", long_text)])
    t["messages"][0]["kind"] = "summary"
    con.execute("BEGIN"); archive.store(con, t, "t9", 1, 1.0); con.commit()
    emb = embed.Embedder(data, fake.url, "fake-model")
    run_until_done(emb)
    n = len(embed.pieces(long_text))
    assert n >= 3 and con.execute("SELECT count(*) FROM embeddings WHERE thread='t9'").fetchone()[0] == n
    assert all(len(p) <= embed.MAX_CHARS for p in embed.pieces(long_text))
    assert embed.pieces(long_text)[1][:200] == embed.pieces(long_text)[0][-200:]           # 200-char overlap
    hits = archive.hybrid_search(con, "aquarium heater flooded", private={"health"})
    assert hits[0]["thread"] == "t9" and hits[0]["snippet"].startswith("…") and "aquarium" in hits[0]["snippet"] or \
        hits[0]["match"].startswith("all")                                                # keyword may lead; both fine
    meaning_only = embed.meaning_hits(con, "aquarium heater flooded", 5)
    assert meaning_only[0][0] == "t9" and meaning_only[0][3] > 0                          # matched a LATER piece
    sent = len(fake.texts)
    t["messages"][0]["text"] = long_text[:-20] + " the pump was fine too"                  # edit only the end
    assert len(embed.pieces(t["messages"][0]["text"])) == n
    con.execute("BEGIN"); archive.store(con, t, "t9", 2, 2.0); con.commit()
    run_until_done(emb)
    assert len(fake.texts) - sent == 1                                                     # only the last piece re-embedded
    t["messages"][0]["text"] = "short now, padding words so the message is long enough to count"
    con.execute("BEGIN"); archive.store(con, t, "t9", 3, 3.0); con.commit()
    run_until_done(emb)
    assert con.execute("SELECT count(*) FROM embeddings WHERE thread='t9'").fetchone()[0] == 1   # surplus pieces dropped


def test_v010_table_migrates_without_reembedding(tmp_path, fake):
    import sqlite3
    data = tmp_path / "data"
    (data / "archive").mkdir(parents=True)
    old = sqlite3.connect(data / "archive" / "archive.db")
    old.executescript("""CREATE TABLE embeddings(thread TEXT, seq INTEGER, h TEXT, vec BLOB, PRIMARY KEY(thread, seq));
                         CREATE TABLE embed_meta(key TEXT PRIMARY KEY, value TEXT);""")
    old.close()
    data, con = load(tmp_path)                                  # opening archive.db migrates the table
    assert {r[1] for r in con.execute("PRAGMA table_info(embeddings)")} >= {"chunk", "fh"}
    emb = embed.Embedder(data, fake.url, "fake-model")
    run_until_done(emb)
    sent = len(fake.texts)
    con.execute("UPDATE embeddings SET fh = NULL"); con.commit()  # = the state right after migrating a v0.10 table
    emb.vectors_done = 0
    run_until_done(emb)
    assert len(fake.texts) == sent and emb.vectors_done == 0     # every message re-checked, nothing re-embedded
    assert con.execute("SELECT count(*) FROM embeddings WHERE fh IS NULL").fetchone()[0] == 0



def test_background_sends_one_piece_per_request_and_server_has_two_slots_v02411(tmp_path, fake):
    """v0.24.11: with one slot, a search waited behind the background batch (lookup timed out after 120 s, limit 20 s).
    Two slots + one piece per background request keep a slot free for interactive lookups."""
    data, con = load(tmp_path)
    run_until_done(embed.Embedder(data, fake.url, "fake-model", lambda: {"health"}))
    assert fake.sizes and max(fake.sizes) == 1                       # never a multi-input request from the background job
    cmd = embed.BuiltinServer(tmp_path).command()
    assert cmd[cmd.index("--parallel") + 1] == "2"
    assert int(cmd[cmd.index("-c") + 1]) // 2 >= 4096                # each slot keeps a 4096-token context
