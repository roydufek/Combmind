"""v0.28.2 (Needs-you tuning, D-0469): mid-turn owner messages are collected without renumbering what records cite, picked
answers in the harness's newer wording count, relayed agent messages never count as the owner, tag fixes are only ever
about the owner's machines, and trims for a brief under the (raised) budget close themselves."""
import json

from brain import archive, quotes, tidy
from brain.proposals import Proposals
from brain.records import Records

RELAY = "[T3 Code: the agent in T3 thread \"abc\" sent this message, not the user.]\n\nFrom ops: please approve the nas swap"
PICKED = 'Your questions have been answered: "Build the two VMs now?"="Go as proposed (Recommended)". You can now continue.'


def _session(tmp_path, name="s"):
    rows = [
        {"type": "user", "uuid": "u1", "sessionId": name, "cwd": "/home/alex/projects/homelab", "timestamp": "2026-12-19T10:00:00Z",
         "message": {"content": "start the migration please"}},
        {"type": "assistant", "uuid": "a1", "timestamp": "2026-12-19T10:00:05Z", "message": {"content": [{"type": "text", "text": "working on it"}]}},
        {"type": "attachment", "uuid": "q1", "timestamp": "2026-12-19T10:00:30Z",          # sent mid-turn, BEFORE the cutoff
         "attachment": {"type": "queued_command", "prompt": "I'm going with your recommendation on the switch, thank you."}},
        {"type": "user", "uuid": "u2", "timestamp": "2026-12-19T10:01:00Z", "message": {"content": RELAY}},
        {"type": "user", "uuid": "u3", "timestamp": "2026-12-19T10:02:00Z",
         "message": {"content": [{"type": "tool_result", "content": PICKED}]}},
        {"type": "attachment", "uuid": "q2", "timestamp": "2026-12-23T09:00:00Z",          # sent mid-turn, AFTER the cutoff
         "attachment": {"type": "queued_command", "prompt": "also keep jitsi running through the move"}},
        {"type": "user", "uuid": "u4", "timestamp": "2026-12-23T09:05:00Z",                # …later delivered as a turn too
         "message": {"content": "also keep jitsi running through the move"}},
    ]
    f = tmp_path / f"{name}.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows))
    return f


def test_mid_turn_messages_relays_and_new_picked_wording(tmp_path):
    f = _session(tmp_path)
    old = archive.parse_claude(f, "ai")                                        # remote collectors / no cutoff known
    assert [e["text"] for e in old["extra"]] == ["I'm going with your recommendation on the switch, thank you.",
                                                 "also keep jitsi running through the move"]
    th = archive.parse_claude(f, "ai", "2026-12-22T00:00:00.000Z")
    kinds = [(m["role"], m["kind"]) for m in th["messages"]]
    assert kinds == [("user", "text"), ("assistant", "text"), ("user", "relay"), ("user", "choice"), ("user", "text")]
    assert th["messages"][-1]["text"] == "also keep jitsi running through the move"    # once, not twice
    assert [e["text"] for e in th["extra"]] == ["I'm going with your recommendation on the switch, thank you."]
    # the messages BEFORE the cutoff keep their numbers: same count as a parse that ignores the queue entirely
    assert len([m for m in th["messages"] if m["ts"] < "2026-12-22"]) == 4


def test_quote_check_reads_extra_and_picked_and_ignores_relays(tmp_path):
    con = archive.db(tmp_path)
    th = archive.parse_claude(_session(tmp_path), "ai", "2026-12-22T00:00:00.000Z")
    con.execute("BEGIN"); archive.store(con, th, "claude:/s", 1, 1.0); con.commit()
    ok = quotes.check(con, "going with your recommendation on the switch")
    assert ok["verified"] and ok.get("sent_mid_turn") and ok["where"].startswith("archive:s#")
    assert quotes.check(con, "Go as proposed (Recommended)").get("picked")
    assert not quotes.check(con, "please approve the nas swap")["verified"]          # another agent said it


def test_old_relays_are_marked_once_and_backfill_fills_extra(tmp_path):
    con = archive.db(tmp_path)
    th = {"id": "t1", "source": "claude", "host": "ai", "project": "homelab", "title": "t", "started": "t", "ended": "t",
          "kind": "main", "parent": None, "messages": [{"role": "user", "kind": "text", "text": RELAY, "ts": "2026-12-19T10:00:00Z"},
                                                        {"role": "user", "kind": "text", "text": "yes do the nas swap now", "ts": "2026-12-19T10:01:00Z"}]}
    con.execute("BEGIN"); archive.store(con, th, "claude:/t1", 1, 1.0); con.commit()
    con.execute("DELETE FROM archive_meta WHERE key='relays_marked'"); con.commit()
    con.close()
    con = archive.db(tmp_path)                                                   # the migration runs on open
    assert [r[0] for r in con.execute("SELECT kind FROM messages WHERE thread='t1' ORDER BY seq")] == ["relay", "text"]
    root = tmp_path / "claude" / "-home-alex-projects-homelab"
    root.mkdir(parents=True)
    _session(root, "s2")
    assert archive.backfill_extra(con, {"claude": tmp_path / "claude"}, "ai") == 3        # 2 queued + 1 picked answer
    assert archive.queued_since(con) == archive.queued_since(con)                        # set once, then stable


class _Ents:
    items = {"node3": {}, "pbs": {}}
    aliases = {"atlas": "node3", "vault": "pbs"}

    def canonical(self, n):
        n = n.strip().lower()
        return self.aliases.get(n, n)


def test_moot_free_tags_and_trims_under_budget(tmp_path):
    recs = Records(tmp_path / "records.db")
    a = recs.record("lesson", "trading", "oldbox ran out of disk")
    b = recs.record("fact", "labapp", "builds moved off oldbox and vault")
    r1 = recs.record("rule", "trading", "Always test before deploy", "", owner_quote="always test before deploy please")
    r2 = recs.record("rule", "ops", "Never skip backups", "", owner_quote="never skip backups please")
    pr = Proposals(tmp_path)
    fa = pr.add("tag", "trading", [a["id"]], {"add": ["oldbox"]}, "Tag a", "", "")
    fb = pr.add("tag", "labapp", [b["id"]], {"add": ["oldbox", "vault"]}, "Tag b", "", "")
    s1 = pr.add("shorten", "trading", [r1["id"]], {"title": "Test first", "text": ""}, "Shorten", "", "")
    s2 = pr.add("shorten", "ops", [r2["id"]], {"title": "No skipped backups", "text": ""}, "Shorten", "", "")
    assert tidy.moot(recs, pr, _Ents(), tmp_path) == [fa["id"], fb["id"]]     # no garden.json yet: trims stay
    assert recs.get(b["id"])["entity"] == "pbs"                                # the machine part of a mixed fix still went on
    (tmp_path / "garden.json").write_text(json.dumps({"briefs": {"trading": {"bytes": 44000}, "ops": {"bytes": 64000}}}))
    assert tidy.moot(recs, pr, _Ents(), tmp_path) == [s1["id"]]               # 44 KB < 48 KB budget; ops stays
    assert [p["id"] for p in pr.open()] == [s2["id"]]


def test_tag_fixes_for_the_owners_machines_settle_themselves(tmp_path):
    recs = Records(tmp_path / "records.db")
    a = recs.record("lesson", "trading", "atlas ran out of disk during the backtest")
    b = recs.record("fact", "trading", "the strategy notes mention atlas once")
    pr = Proposals(tmp_path)
    fa = pr.add("tag", "trading", [a["id"]], {"add": ["atlas"]}, "Tag a", "", "")
    fb = pr.add("tag", "trading", [b["id"]], {"add": ["atlas"]}, "Tag b", "", "")
    (tmp_path / "curator.json").write_text(json.dumps({"recommend": {f"fix:{fb['id']}": {"action": "decline", "since": ""}}}))
    assert tidy.moot(recs, pr, _Ents(), tmp_path) == [fa["id"], fb["id"]] and pr.open() == []
    assert recs.get(a["id"])["entity"] == "node3" and recs.get(b["id"])["entity"] == ""   # current name; the declined one: none


def test_tag_candidates_are_only_inventory_names(tmp_path, monkeypatch):
    from brain.ai import AISettings
    from brain.curator import Curator
    from brain.entities import Entities
    recs = Records(tmp_path / "records.db")
    recs.record("fact", "ops", "apt mirror lives on the hub", entity="apt, hub")
    r = recs.record("lesson", "webshop", "apt upgrades broke atlas and the hub")
    cur = Curator(tmp_path, recs, AISettings(tmp_path), proposals=Proposals(tmp_path))
    ents = Entities({"atlas": {"kind": "vm"}}, recs.entity_tags())
    cands = cur.tag_candidates(cur._live(set()), ents, held=set())
    assert [(x["id"], ms) for x, ms in cands] == [(r["id"], ["atlas"])]
