"""v0.18.0 — owner quotes are checked word for word against the owner's own messages."""
from brain import archive, quotes


def _thread(con, tid, category_title, msgs, cwd="/home/alex/projects/brain"):
    th = {"id": tid, "source": "claude", "host": "ai", "project": "brain", "title": category_title, "started": "t",
          "ended": "t", "kind": "main", "parent": None,
          "messages": [{"role": r, "kind": "text", "text": t, "ts": f"2026-12-14T10:00:{i:02d}Z"} for i, (r, t) in enumerate(msgs)]}
    con.execute("BEGIN"); archive.store(con, th, f"claude:/{tid}", 1, 1.0); con.commit()


def test_verified_fragments_punctuation_and_roles(tmp_path):
    con = archive.db(tmp_path)
    _thread(con, "t1", "brain work", [
        ("user", "Yeah, this all sounds really good with one caveat. I think that we should just make sure that as much of "
                 "this can be automated by the AI agent — that's the thing."),
        ("assistant", "We should definitely ship the Ollama container by default.")])
    ok = quotes.check(con, "Yeah this all sounds really good with one caveat ... as much of this can be automated by the AI agent")
    assert ok["verified"] and ok["where"] == "archive:t1#1"
    assert quotes.check(con, "“Yeah, THIS all sounds really good”")["verified"]                  # case + curly quotes
    assert quotes.check(con, "as much of this can be automated ... Yeah this all sounds")["verified"]   # v0.28.3: any order
    assert not quotes.check(con, "ship the Ollama container by default")["verified"]           # the assistant said it
    assert not quotes.check(con, "this all sounds really bad")["verified"]
    assert quotes.check(con, "")["reason"] == "no quote to check"


def test_scheduled_prompts_are_not_the_owner(tmp_path):
    con = archive.db(tmp_path)
    _thread(con, "t2", "nightly", [("user", '<scheduled-task name="x">please approve the database migration now</scheduled-task>')])
    con.execute("UPDATE threads SET category='scheduled' WHERE id='t2'"); con.commit()
    assert not quotes.check(con, "please approve the database migration now")["verified"]


def test_record_responses_carry_the_check(tmp_path):
    from brain.index import Index
    from brain.records import Records
    from brain import tools
    data = tmp_path
    con = archive.db(data)
    _thread(con, "t3", "x", [("user", "go ahead and give the new box six cores please")])
    con.close()
    idx = Index(data / "brain.db", data / "sources")
    recs = Records(data / "records.db", data / "dump", "Alex")
    rec = recs.record("decision", "homelab", "ai gets 6 cores", because="voice", owner_quote="give the new box six cores")
    assert tools.quote_check(idx, rec)["owner_quote_check"]["verified"]
    rec2 = recs.record("decision", "homelab", "ai gets 8 cores", because="voice", owner_quote="give it eight cores")
    assert tools.get(idx, rec2["id"], recs)["owner_quote_check"]["verified"] is False
    assert tools.quote_check(idx, {"owner_quote": ""}) == {}
