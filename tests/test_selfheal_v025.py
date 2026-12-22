"""v0.25.x — the self-healing brain (brain D-0226): safe fixes apply themselves (write time + nightly), judgment calls wait
for the owner."""
from brain import garden, tools
from brain.entities import Entities, _parse
from brain.records import Records

from test_entities_v013 import INV, FakeIdx


def _ents(recs=None):
    return Entities(_parse(INV), recs.entity_tags() if recs else set())


def test_autotags_only_inventory_names_never_free_tags_or_common_words():
    recs = None
    e = _ents(recs)
    assert e.autotags("atlas ran out of RAM during the dream machine reboot") == ["atlas", "edgegw"]   # alias → canonical
    assert e.autotags("The edge box is slow") == []                    # common word: never automatic
    assert e.autotags("atlas is fine", entity="atlas") == []           # already tagged
    assert e.autotags("atlas notes", project="atlas") == []            # its own project
    e2 = Entities(_parse(INV), {"hub"})
    assert e2.autotags("the hub link checker") == []                   # a free tag other records use: only a suggestion
    assert "hub" in e2.mentions("the hub link checker")


def test_write_time_tagger_adds_safe_tags_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_FLEET_PROJECT", "homelab")               # the project that owns the inventory
    recs = Records(tmp_path / "r.db")
    settings = {"autofix": "on"}

    class S:
        def get(self, k):
            return settings.get(k, "")
    recs.tagger = tools.make_tagger(FakeIdx(), recs, S())
    r = recs.record("lesson", "homelab", "atlas froze when ai backed up during the dream machine update", entity="pbs")
    assert r["entity"] == "pbs, atlas, edgegw" and r["auto_tagged"] == ["atlas", "edgegw"]   # `ai`: too short to match from text
    m = recs.record("message", "homelab", "atlas question")                  # messages are never tagged
    assert m["entity"] == "" and "auto_tagged" not in m
    settings["autofix"] = "off"
    r2 = recs.record("fact", "homelab", "atlas has 12 threads")
    assert r2["entity"] == "" and "auto_tagged" not in r2

    def boom(*a):
        raise RuntimeError("inventory unreadable")
    recs.tagger = boom
    assert recs.record("fact", "homelab", "atlas again")["id"]                # a tagging failure never blocks a write


def test_gardener_tags_old_records_once_and_logs_it(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_FLEET_PROJECT", "homelab")
    recs = Records(tmp_path / "r.db")
    old = recs.record("fact", "homelab", "edgegw firmware 4.1 on atlas's switch port")
    done = recs.record("fact", "homelab", "new box retired")
    recs.resolve(done["id"], "supersede", superseded_by=old["id"])
    rep = garden.run(tmp_path, recs, FakeIdx(), None, autofix=False)
    assert rep["fixed"] == {"tagged": 0} and recs.get(old["id"])["entity"] == ""
    rep = garden.run(tmp_path, recs, FakeIdx(), None, autofix=True)
    assert rep["fixed"] == {"tagged": 1}
    r = recs.get(old["id"])
    assert r["entity"] == "atlas, edgegw" and r["history"][-1]["actor"] == "gardener"
    assert "automatic" in r["history"][-1]["note"]
    assert recs.get(done["id"])["entity"] == ""                                 # superseded records are left alone
    assert garden.run(tmp_path, recs, FakeIdx(), None, autofix=True)["fixed"] == {"tagged": 0}   # idempotent


def test_other_projects_only_get_names_they_already_use(tmp_path, monkeypatch):
    """Dry run on real data 12-18: "Phoenix" (an image model) in a marketing lesson must not get the phoenix node's tag."""
    monkeypatch.setenv("BRAIN_FLEET_PROJECT", "homelab")
    recs = Records(tmp_path / "r.db")
    recs.tagger = tools.make_tagger(FakeIdx(), recs, None)
    first = recs.record("lesson", "webshop", "atlas render notes")              # webshop never tagged atlas → ask
    assert first["entity"] == "" and "auto_tagged" not in first
    recs.amend(first["id"], "it is about the box", entity="atlas")                 # the project says "this is that box"
    again = recs.record("lesson", "webshop", "atlas render notes, part 2")
    assert again["auto_tagged"] == ["atlas"]
    fleet = recs.record("fact", "homelab", "edgegw reboots at 4 am")                # the inventory's own project: all names
    assert fleet["auto_tagged"] == ["edgegw"]


# ── v0.25.1: the owner's queue ("Needs you") + the global nudge ────────────────────────────────────────────
import json

from brain import check, queue
from brain.records import RecordError

OWNER = {"username": "alex"}


def _queue_setup(tmp_path):
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    prop = recs.record("decision", "homelab", "Move ai to nova2", because="rebuild", claims_owner_approval=True)
    acc = recs.record("decision", "brain", "Curator budget 5M", because="usage", owner_quote="set it to five million please")
    q = recs.record("message", "webshop", "Curator question (from archive:x#1): Is this right, and worth keeping? \"Use the Actions board\"",
                    "from curator: Curator question (from archive:x#1): Is this right, and worth keeping? \"Use the Actions board\"")
    stale = recs.record("loose_end", "trading", "Check the broker fee table")
    (tmp_path / "garden.json").write_text(json.dumps({"at": "2026-12-18T04:00:00-08:00",
        "unverified_quotes": [{"id": acc["id"], "project": "brain", "title": acc["title"]}],
        "stale_loose_ends": [{"id": stale["id"], "project": "trading", "title": stale["title"], "since": "2026-10-01"}]}))
    return recs, prop, acc, q, stale


def test_queue_lists_owner_decisions_in_order(tmp_path):
    recs, prop, acc, q, stale = _queue_setup(tmp_path)
    its = queue.items(recs, tmp_path)
    assert [i["kind"] for i in its] == ["approve", "quote", "question", "stale"]
    assert [i["id"] for i in its] == [prop["id"], acc["id"], q["id"], stale["id"]]
    assert its[1]["quote"] == "set it to five million please"
    assert its[2]["title"].startswith("Is this right, and worth keeping?")
    s = queue.summary(recs, tmp_path, "trading")
    assert s["total"] == 4 and s["this_project"] == 1 and s["by_project"]["homelab"] == 1


def test_queue_answers_are_the_owners_and_clear_the_item(tmp_path):
    recs, prop, acc, q, stale = _queue_setup(tmp_path)
    act = lambda **b: queue.act(recs, b, OWNER, "Alex")
    act(kind="approve", id=prop["id"], action="approve")
    r = recs.get(prop["id"])
    assert r["status"] == "accepted" and r["owner_quote"] and r["history"][-1]["actor"] == "console:alex"
    act(kind="quote", id=acc["id"], action="confirm")
    assert queue.confirmed(recs.get(acc["id"])) and recs.get(acc["id"])["status"] == "accepted"
    act(kind="question", id=q["id"], action="answer", text="yes, keep it")
    assert recs.get(q["id"])["status"] == "resolved" and "yes, keep it" in recs.get(q["id"])["body"]
    act(kind="stale", id=stale["id"], action="keep")
    assert queue.items(recs, tmp_path) == []                                   # everything answered → nothing waits
    act(kind="stale", id=stale["id"], action="done")
    assert recs.get(stale["id"])["status"] == "resolved"
    try:
        act(kind="approve", id=prop["id"], action="maybe")
        raise AssertionError("bad action accepted")
    except RecordError:
        pass


def test_quote_decline_marks_the_decision_declined(tmp_path):
    recs, prop, acc, q, stale = _queue_setup(tmp_path)
    queue.act(recs, {"kind": "quote", "id": acc["id"], "action": "decline"}, OWNER, "Alex")
    assert recs.get(acc["id"])["status"] == "declined"


def test_nudge_is_one_global_line_paced_by_attention(tmp_path):
    recs, *_ = _queue_setup(tmp_path)
    settings = {"attention": "normal"}

    class S:
        def get(self, k):
            return settings.get(k, "")
    first = check.check(tmp_path, recs, "webshop", S())
    assert first["waiting"] == {"total": 4, "this_project": 1, "elsewhere": 3, "where": "console → Needs you"}
    assert "ONE line" in first["waiting_note"]
    assert "waiting" not in check.check(tmp_path, recs, "homelab", S())     # normal: once a day — not again right away
    recs.record("decision", "tvapp", "New thing", because="x", claims_owner_approval=True)
    assert check.check(tmp_path, recs, "homelab", S())["waiting"]["total"] == 5   # …unless something new arrived
    settings["attention"] = "thorough"
    assert check.check(tmp_path, recs, "homelab", S())["waiting"]["total"] == 5   # thorough: every session
    settings["attention"] = "quiet"
    assert "waiting" not in check.check(tmp_path, recs, "homelab", S())     # quiet: console only
    assert "Needs you" in check.as_text(first, "webshop")


# ── v0.25.2: the curator proposes judgment fixes; the owner answers ─────────────────────────────────────────
from brain.ai import AISettings
from brain.curator import Curator
from brain.proposals import Proposals


def test_proposals_never_repeat_and_apply_as_the_owners_change(tmp_path):
    recs = Records(tmp_path / "records.db")
    lesson = recs.record("lesson", "webshop", "Phoenix renders faster on the 1650")
    a = recs.record("fact", "homelab", "orbit has 32 GB RAM")
    b = recs.record("fact", "homelab", "orbit has 32 GB of memory")
    pr = Proposals(tmp_path)
    t = pr.add("tag", "webshop", [lesson["id"]], {"add": ["phoenix"]}, "Tag it", "gets phoenix", "it's about the node")
    assert t and pr.add("tag", "webshop", [lesson["id"]], {"add": ["phoenix"]}, "again", "", "") is None   # same fix: once
    d = pr.add("duplicate", "homelab", [a["id"], b["id"]], {"keep": a["id"], "drop": b["id"]}, "dup", "keep a", "same")
    its = queue.items(recs, tmp_path, proposals=pr)
    assert [i["kind"] for i in its] == ["fix", "fix"] and its[0]["type"] in ("tag", "duplicate")
    queue.act(recs, {"kind": "fix", "id": t["id"], "action": "accept"}, OWNER, "Alex", proposals=pr)
    r = recs.get(lesson["id"])
    assert r["entity"] == "phoenix" and r["history"][-1]["actor"] == "console:alex" and t["id"] in r["history"][-1]["note"]
    queue.act(recs, {"kind": "fix", "id": d["id"], "action": "decline"}, OWNER, "Alex", proposals=pr)
    assert recs.get(b["id"])["status"] == "current"                       # declined: nothing changed…
    assert tuple(sorted((a["id"], b["id"]))) in recs.distinct_pairs()    # …and the gardener stops pairing them
    assert pr.add("duplicate", "homelab", [b["id"], a["id"]], {"keep": b["id"], "drop": a["id"]}, "", "", "") is None
    d2 = pr.add("contradiction", "homelab", [a["id"], b["id"]], {"keep": a["id"], "drop": b["id"]}, "c", "keep a", "newer")
    queue.act(recs, {"kind": "fix", "id": d2["id"], "action": "accept"}, OWNER, "Alex", proposals=pr)
    assert recs.get(b["id"])["status"] == "superseded" and queue.items(recs, tmp_path, proposals=pr) == []


class ScriptedModel:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def ask(self, instructions, text):
        self.calls.append((instructions, text))
        return (self.replies.pop(0) if self.replies else '{"items": []}'), {"input_tokens": 1000, "output_tokens": 50}


def test_curator_applies_judged_inventory_tags_and_asks_only_for_names_new_to_the_project(tmp_path, monkeypatch):
    """v0.28.0 (D-0416): the model confirmed it → an inventory name is tagged; a free tag the project never used is asked."""
    monkeypatch.setenv("BRAIN_FLEET_PROJECT", "homelab")
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    recs.record("fact", "homelab", "Gitea runs on the hub", entity="hub")             # `hub`: a free tag, used in homelab
    les = recs.record("lesson", "webshop", "atlas renders were slow while the hub synced")   # webshop never tagged either
    s = AISettings(tmp_path)
    s.set("provider", "address"); s.set("model", "m"); s.set("url", "http://x"); s.set("budget_tokens", "900000")
    pr = Proposals(tmp_path)
    cur = Curator(tmp_path, recs, s, owner="Alex", index=FakeIdx(), proposals=pr)
    m = ScriptedModel([json.dumps({"items": [{"id": les["id"], "tags": ["atlas", "hub", "invented"], "why": "the render box"}]})])
    summary = {"usage": {"input_tokens": 0, "output_tokens": 0}, "note": ""}
    cur._propose(m, summary)
    assert len(m.calls) == 1 and "atlas" in m.calls[0][1] and "Phoenix" in m.calls[0][0]
    assert recs.get(les["id"])["entity"] == "atlas"                            # inventory + judged: applied
    assert recs.get(les["id"])["history"][-1]["actor"] == "curator"
    assert pr.open() == [] and m.calls[0][1].rstrip().endswith("candidates: atlas")   # v0.28.2: free tags never asked
    assert summary["proposed"] == [] and summary["auto_tagged"] == [f"{les['id']}: atlas"]
    m2 = ScriptedModel([])
    cur._propose(m2, {"usage": {"input_tokens": 0, "output_tokens": 0}, "note": ""})
    assert m2.calls == []                                                     # asked once per record, ever
