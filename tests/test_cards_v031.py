"""v0.31.0: Needs-you cards explain themselves — one question, the records in full, the owner's actual words with links,
buttons that say what happens; and the answers behind them (keep a note for real, keep the other one, decided-but-changed)."""
import datetime as dt

from brain import archive, cards, queue
from brain.proposals import Proposals
from brain.records import Records

OWNER = {"username": "alex"}


def _thread(con, tid, msgs):
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M")
    th = {"id": tid, "source": "claude", "host": "ai", "project": "homelab", "title": "nas plans", "started": "t", "ended": "t",
          "kind": "main", "parent": None,
          "messages": [{"role": r, "kind": "text", "text": t, "ts": f"{now}:{i:02d}Z"} for i, (r, t) in enumerate(msgs)]}
    con.execute("BEGIN"); archive.store(con, th, f"claude:/{tid}", 1, 1.0); con.commit()


def test_did_you_decide_card_shows_your_words_and_where(tmp_path):
    con = archive.db(tmp_path)
    _thread(con, "t1", [("user", "does media at 16gb and all other boxes at 8gb fit on one node if one fails?"),
                        ("assistant", "yes, 48 GB worst case"), ("user", "great, 4gb is fine for the zfs cache then")])
    con.close()
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    d = recs.record("decision", "homelab", "Memory plan: 4 GB ZFS cache, media 16 GB", because="fits on one node",
                    owner_quote="media at 16gb and all other boxes at 8gb ... 4gb is fine for the zfs cache")
    it = {"kind": "quote", "id": d["id"], "project": "homelab", "title": d["title"]}
    arc = cards.Archive(tmp_path)
    c = cards.build(it, recs, tmp_path, None, arc, {"changed": "media is 12 GB since Dec 22 (E-0110 — reboot test)"})
    arc.close()
    assert c["question"] == "Did you decide this?" and "2 separate messages" in c["context"]
    assert [e["link"] for e in c["evidence"]] == ["/t/t1#m1", "/t/t1#m3"] and c["evidence"][0]["who"].startswith("YOU, ")
    assert "media at 16gb" in c["evidence"][0]["text"] and c["since"][0]["label"] == "Changed since"
    assert [x["action"] for x in c["choices"]] == ["confirm", "confirm_changed", "decline"]
    assert "[" not in c["context"]                                               # no bare line numbers
    out = queue.act(recs, {"kind": "quote", "id": d["id"], "action": "confirm_changed", "text": "media is 12 GB now"}, OWNER, "Alex")
    r = recs.get(d["id"])
    assert queue.confirmed(r) and "media is 12 GB now" in r["revisit_if"] and out["ok"]


def test_keep_a_note_saves_a_real_record(tmp_path):
    con = archive.db(tmp_path)
    _thread(con, "t2", [("user", "the resizer keeps crashing on 4k photos"), ("assistant", "it needs 2 GB, raised it"), ("user", "thanks")])
    con.close()
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    q = recs.send("homelab", "Curator question (from archive:t2#2): Is this right, and worth keeping? (lesson) \"The image resizer "
                              "needs 2 GB or it crashes on 4K photos\"", from_project="curator", actor="curator")
    its = {i["id"]: i for i in queue.items(recs, tmp_path, with_cards=True)}
    c = its[q["id"]]["card"]
    assert c["question"] == "Keep this as a note?" and c["subjects"][0]["title"].startswith("The image resizer")
    assert c["evidence"] and all(e["link"].startswith("/t/t2#m") for e in c["evidence"])
    out = queue.act(recs, {"kind": "question", "id": q["id"], "action": "keep", "text": "The image resizer needs 2 GB for 4K photos"},
                    OWNER, "Alex")
    new = recs.get(out["kept_as"])
    assert new["type"] == "lesson" and new["title"] == "The image resizer needs 2 GB for 4K photos"
    assert recs.get(q["id"])["status"] == "resolved"


def test_two_records_side_by_side_and_keep_the_other_one(tmp_path):
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    a = recs.record("rule", "ops", "Commit your own changes to main at the end of each piece of work", "Stage only your files.",
                    owner_quote="commit your own changes to main please")
    b = recs.record("preference", "ops", "The agent handles the git commits", owner_quote="you handle the git, that's on you")
    pr = Proposals(tmp_path)
    f = pr.add("duplicate", "ops", [a["id"], b["id"]], {"keep": a["id"], "drop": b["id"]}, "dup", "", "same thing")
    its = {i["id"]: i for i in queue.items(recs, tmp_path, proposals=pr, with_cards=True)}
    c = its[f["id"]]["card"]
    assert c["question"] == "These two say the same thing. Keep one?" and [s["id"] for s in c["subjects"]] == [a["id"], b["id"]]
    assert c["choices"][0]["label"] == f"Keep {a['id']}, retire {b['id']}" and c["subjects"][1]["quote"]
    queue.act(recs, {"kind": "fix", "id": f["id"], "action": "accept_swap"}, OWNER, "Alex", proposals=pr)
    assert recs.get(a["id"])["status"] == "retired" and recs.get(b["id"])["status"] == "active"
