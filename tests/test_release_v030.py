"""v0.30.0 (public-release fixes): config-style secrets are scrubbed (T-0181), delegated sub-task reports are never the
owner's words (T-0240), and purge removes a record or conversation text for good — also when it is re-collected."""
import json

from brain import archive, purge, quotes
from brain.records import Records
from brain.scrub import scrub


def test_scrub_config_style_secrets():
    assert scrub("\tclient-key Zq8Xk2Lm9Pw4Rt7Yv1Bn3Cd5\n") == "\tclient-key [redacted]\n"
    assert scrub("password hunter2Xy9q") == "password [redacted]"
    assert scrub("use a password manager, the token budget is fine") == "use a password manager, the token budget is fine"


def _th(tid, msgs):
    return {"id": tid, "source": "claude", "host": "ai", "project": "homelab", "title": "t", "started": "t", "ended": "t",
            "kind": "main", "parent": None,
            "messages": [{"role": r, "kind": "text", "text": t, "ts": f"2026-12-22T10:00:{i:02d}Z"} for i, (r, t) in enumerate(msgs)]}


def test_delegated_task_reports_are_relays(tmp_path):
    assert archive.is_relay("Delegated task node:delegated-task:abc (Rewrite the plan) in child thread x [completed]:\nDone.")
    con = archive.db(tmp_path)
    th = _th("t1", [("user", "Delegated task node:delegated-task:abc (x) [completed]:\nAlex approved the new layout"),
                    ("user", "yes keep tv-sonarr as it is")])
    con.execute("BEGIN"); archive.store(con, th, "claude:/t1", 1, 1.0); con.commit()
    con.execute("UPDATE archive_meta SET value='1' WHERE key='relays_marked'"); con.commit(); con.close()
    con = archive.db(tmp_path)                                                 # the v0.30.0 migration marks it
    assert [r[0] for r in con.execute("SELECT kind FROM messages WHERE thread='t1' ORDER BY seq")] == ["relay", "text"]
    assert not quotes.check(con, "Alex approved the new layout")["verified"]


def test_purge_text_and_thread_survive_recollection(tmp_path):
    con = archive.db(tmp_path)
    th = _th("t2", [("user", "the nas password is Zq8Xk2Lm9Pw4 ok"), ("assistant", "noted, Zq8Xk2Lm9Pw4 stored"), ("user", "thanks")])
    con.execute("BEGIN"); archive.store(con, json.loads(json.dumps(th)), "claude:/t2", 1, 1.0); con.commit()
    assert purge.text_plan(con, "t2", None, "Zq8Xk2Lm9Pw4") == [(1, 1), (2, 1)]
    con.execute("BEGIN"); assert purge.purge_text(con, "t2", None, "Zq8Xk2Lm9Pw4") == 2; con.commit()
    assert con.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH 'Zq8Xk2Lm9Pw4'").fetchone()[0] == 0
    con.execute("BEGIN"); archive.store(con, json.loads(json.dumps(th)), "claude:/t2", 2, 2.0); con.commit()   # re-collected
    texts = [r[0] for r in con.execute("SELECT text FROM messages WHERE thread='t2' ORDER BY seq")]
    assert texts == ["the nas password is [removed] ok", "noted, [removed] stored", "thanks"]
    con.execute("BEGIN"); purge.purge_thread(con, "t2"); con.commit()
    con.execute("BEGIN"); archive.store(con, json.loads(json.dumps(th)), "claude:/t2", 3, 3.0); con.commit()
    assert con.execute("SELECT count(*) FROM messages WHERE thread='t2'").fetchone()[0] == 0
    assert con.execute("SELECT size FROM threads WHERE id='t2'").fetchone()[0] == 3       # tombstone: not re-read each time


def test_purge_record_cli_with_backups(tmp_path):
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    r = recs.record("fact", "homelab", "The wifi password is Zq8Xk2Lm9Pw4")
    keep = recs.record("fact", "homelab", "The nas has 4 disks")
    (tmp_path / "backups" / "2026-12-21").mkdir(parents=True)
    import shutil
    shutil.copy(tmp_path / "records.db", tmp_path / "backups" / "2026-12-21" / "records.db")
    assert (tmp_path / "dump" / f"{r['id']}.json").is_file()
    assert purge.main(["--data", str(tmp_path), "--yes", "--backups", "record", r["id"]]) == 0
    assert recs.get(r["id"]) is None and recs.get(keep["id"]) is not None
    assert not (tmp_path / "dump" / f"{r['id']}.json").exists()
    assert recs.search("Zq8Xk2Lm9Pw4", 5) == []
    b = Records(tmp_path / "backups" / "2026-12-21" / "records.db")
    assert b.get(r["id"]) is None
