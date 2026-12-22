"""v0.21.0 — the write-time duplicate check (friction week: T-0047 was opened while T-0024, the same task, was open)."""
import json
import time

import numpy as np
import pytest
from starlette.testclient import TestClient

from brain import dupes, embed
from brain.dupes import DupeCheck, refusal
from brain.records import Records
from brain.server import build

from test_embed_prefs import FakeServer, fake_vector


def bow(texts):
    return np.asarray([fake_vector(t) for t in texts], dtype=np.float32)


@pytest.fixture
def recs(tmp_path):
    return Records(tmp_path / "data" / "records.db", tmp_path / "data" / "dump")


def check(recs, **kw):
    return DupeCheck(recs, url="http://x/v1", model="m", call=kw.pop("call", bow), no_embed=kw.pop("no_embed", None))


def test_same_task_in_other_words_is_caught(recs):
    t = recs.record("loose_end", "homelab", "Add the new box to Dockhand for image update scans", entity="ai")
    recs.record("loose_end", "homelab", "Rotate the GitHub token before January")
    # the fake model only knows shared words (the real one knows meaning: brain F-0126)
    out = check(recs).check("loose_end", "homelab", "Connect the new box to Dockhand for image update scans",
                            entity="ai, dockhand")
    assert [h["id"] for h in out["similar"]] == [t["id"]]
    assert out["similar"][0]["similarity"] >= dupes.THRESHOLD
    msg = refusal("loose_end", out["similar"])
    assert msg.startswith("NOT written") and t["id"] in msg and "new=true" in msg and "amend" in msg


def test_different_work_passes(recs):
    recs.record("loose_end", "homelab", "Add the new box to Dockhand for image update scans")
    assert check(recs).check("loose_end", "homelab", "Rotate the GitHub token before it expires") == {}


def test_only_same_project_and_type(recs):
    recs.record("loose_end", "storefront", "Add the new box to Dockhand for image update scans")
    recs.record("fact", "homelab", "Add the new box to Dockhand for image update scans")
    assert check(recs).check("loose_end", "homelab", "Add the new box to Dockhand for image update scans") == {}


def test_rules_and_preferences_also_compare_with_global(recs):
    g = recs.record("rule", "global", "Never print secrets in chat", owner_quote="never print secrets")
    out = check(recs).check("rule", "homelab", "Never print secrets in the chat")
    assert out["similar"][0]["id"] == g["id"]


def test_recently_done_loose_end_counts_old_one_does_not(recs):
    t = recs.record("loose_end", "homelab", "Pair T3 with its own brain credential")
    recs.resolve(t["id"], "done")
    out = check(recs).check("loose_end", "homelab", "Pair T3 with its own brain credential key")
    assert out["similar"][0]["status"] == "resolved"
    assert "already DONE" in refusal("loose_end", out["similar"])
    with recs._con() as con:                                     # closed long ago → no longer compared
        con.execute("UPDATE records SET updated='2020-01-01T00:00:00' WHERE id=?", (t["id"],))
        con.commit()
    assert check(recs).check("loose_end", "homelab", "Pair T3 with its own brain credential key") == {}


def test_superseded_records_are_not_compared(recs):
    d = recs.record("decision", "homelab", "Pocket ID groups admins only", because="x")
    n = recs.record("decision", "homelab", "Rotate keys yearly", because="y")
    recs.resolve(d["id"], "supersede", superseded_by=n["id"])
    assert check(recs).check("decision", "homelab", "Pocket ID groups admins only") == {}


def test_messages_and_states_are_not_checked(recs):
    recs.record("message", "homelab", "please look at the nasbox alerts")
    assert check(recs).check("message", "homelab", "please look at the nasbox alerts") == {}


def test_embedder_down_never_blocks(recs):
    recs.record("loose_end", "homelab", "Add the new box to Dockhand for image update scans")

    def down(texts):
        raise OSError("connection refused")
    out = check(recs, call=down).check("loose_end", "homelab", "Connect the new box to Dockhand for update scans")
    assert "similar" not in out and "unavailable" in out["skipped"]


def test_exact_title_is_caught_even_without_a_model(recs):
    t = recs.record("loose_end", "homelab", "Rotate the GitHub PAT")

    def down(texts):
        raise OSError("down")
    out = check(recs, call=down).check("loose_end", "homelab", "rotate the github PAT!")
    assert out["similar"][0]["id"] == t["id"]


def test_no_embed_project_is_skipped(recs):
    recs.record("loose_end", "health", "Book the ferritin retest")
    sent = []

    def spy(texts):
        sent.extend(texts)
        return bow(texts)
    out = check(recs, call=spy, no_embed=lambda: {"health"}).check("loose_end", "health", "Book a ferritin retest soon")
    assert "skipped" in out and sent == []                        # its text never reaches the model


def test_vectors_are_cached(recs):
    recs.record("loose_end", "homelab", "Add the new box to Dockhand for image update scans")
    sent = []

    def spy(texts):
        sent.append(len(texts))
        return bow(texts)
    c = check(recs, call=spy)
    c.check("loose_end", "homelab", "Connect the new box to Dockhand")
    c.check("loose_end", "homelab", "Connect the new box to Dockhand")
    assert sent == [2]                                             # second call: everything from the cache


def test_warm_embeds_live_records_once(recs):
    recs.record("loose_end", "homelab", "Add the new box to Dockhand for image update scans")
    recs.record("fact", "homelab", "nasbox is the public edge")
    done = recs.record("loose_end", "homelab", "old finished thing")
    recs.resolve(done["id"], "done")
    recs.record("loose_end", "health", "private thing")
    sent = []

    def spy(texts):
        sent.append(list(texts))
        return bow(texts)
    c = check(recs, call=spy, no_embed=lambda: {"health"})
    assert c.warm() == 2                                          # live + embeddable only
    sent.clear()
    c.check("loose_end", "homelab", "Connect the new box to Dockhand for image update scans")
    assert len(sent) == 1 and len(sent[0]) == 1                   # a write now embeds only its own text


def test_warm_retries_while_the_model_starts(recs):
    recs.record("fact", "homelab", "nasbox is the public edge")
    calls = {"n": 0}

    def flaky(texts):
        calls["n"] += 1
        if calls["n"] < 3:
            raise OSError("loading model")
        return bow(texts)
    assert check(recs, call=flaky).warm(retry_s=0) == 1


# ── through the MCP tool ─────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def fake(monkeypatch):
    f = FakeServer()
    monkeypatch.setenv("BRAIN_EMBED_URL", f.url)
    monkeypatch.setenv("BRAIN_EMBED_MODEL", "fake-model")
    yield f
    f.close()


def test_record_tool_refuses_then_new_true_writes(index, fake):
    token, url = "t" * 40, "http://127.0.0.1:8790"
    h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", "Authorization": "Bearer " + token}
    with TestClient(build(index, token, url), base_url=url) as c:
        init = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).json()
        h["mcp-protocol-version"] = init["result"]["protocolVersion"]

        def call(name, args, i):
            return json.dumps(c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                                               "params": {"name": name, "arguments": args}}).json())
        first = call("record", {"type": "loose_end", "project": "homelab",
                                "title": "Add the new box to Dockhand for image update scans"}, 2)
        assert "T-0001" in first and "NOT written" not in first
        again = call("record", {"type": "loose_end", "project": "homelab",
                                "title": "Connect the new box to Dockhand for image update scans"}, 3)
        assert "NOT written" in again and "T-0001" in again and "T-0002" not in again
        forced = call("record", {"type": "loose_end", "project": "homelab", "new": True,
                                 "title": "Connect the new box to Dockhand for image update scans"}, 4)
        assert "T-0002" in forced and "NOT written" not in forced
        other = call("record", {"type": "loose_end", "project": "homelab", "title": "Rotate the GitHub token"}, 5)
        assert "T-0003" in other
        fake.down = True                                           # model down → the write still happens
        down = call("record", {"type": "loose_end", "project": "homelab",
                               "title": "Connect the new box to Dockhand for scans"}, 6)
        assert "T-0004" in down and "duplicate_check" in down


def test_vectors_survive_a_restart(recs, tmp_path):
    """v0.22.1: a new DupeCheck on the same store reloads the vectors instead of embedding again."""
    recs.record("loose_end", "homelab", "Add the new box to Dockhand for image update scans")
    sent = []

    def spy(texts):
        sent.append(len(texts))
        return bow(texts)
    store = tmp_path / "dupes.db"
    a = DupeCheck(recs, url="http://x/v1", model="m", call=spy, store=store)
    assert a.warm() == 1 and sent == [1]
    b = DupeCheck(recs, url="http://x/v1", model="m", call=spy, store=store)      # "after a restart"
    assert b.warm() == 1 and sent == [1]                                         # loaded from disk, nothing embedded
    out = b.check("loose_end", "homelab", "Connect the new box to Dockhand for image update scans")
    assert out["similar"] and sent == [1, 1]                                    # only the new text was embedded
    c = DupeCheck(recs, url="http://x/v1", model="other-model", call=spy, store=store)
    c.warm()
    assert sent == [1, 1, 1]                                                    # another model = other vectors


def test_many_new_texts_are_embedded_in_batches(recs, tmp_path):
    """v0.24.2: 501 question-sets in ONE request timed out (20 s) and left meaning search off; small batches finish.
    v0.24.11: 4 per request (was 16) so a warm-up never holds both embedding-server slots for long."""
    sizes = []

    def spy(texts):
        sizes.append(len(texts))
        return bow(texts)
    dc = DupeCheck(recs, url="http://x/v1", model="m", call=spy, store=tmp_path / "v.db")
    dc._vectors([f"text number {i}" for i in range(40)])
    assert sizes == [4] * 10


def test_repeated_meaning_failures_show_in_the_session_check(recs, tmp_path):
    """v0.24.3: v0.24.2's bug left meaning search off silently — three failures in a row now show as broken."""
    from brain import check, dupes as dupes_mod
    recs.record("fact", "homelab", "nasbox is the public edge")

    def down(texts):
        raise TimeoutError("timed out")
    dc = DupeCheck(recs, url="http://x/v1", model="m", call=down)
    dupes_mod._SHARED["test-key"] = dc
    try:
        for _ in range(3):
            with pytest.raises(TimeoutError):
                dc.related("where is the public edge", "homelab")
        assert any("keeps failing" in b for b in check.broken(tmp_path))
        dc.call = bow
        dc.related("where is the public edge", "homelab")
        assert not any("keeps failing" in b for b in check.broken(tmp_path))
    finally:
        dupes_mod._SHARED.pop("test-key", None)
