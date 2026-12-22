"""v0.22.0 — friction-week fixes (brain T-0042): the brief's `about` without filler, deleted boxes marked on the map, parked
loose ends folded, STATUS bullets triaged at cutover, meaning-based gardener duplicates + "not a duplicate", and the curator
filing a record under the project it is ABOUT."""
import json

import numpy as np
import pytest

from brain import cutover, garden, importer, tools
from brain.dupes import DupeCheck
from brain.entities import Entities
from brain.records import RecordError, Records

from test_curator_v019 import FakeModel, _setup
from test_embed_prefs import fake_vector


@pytest.fixture
def recs(tmp_path):
    return Records(tmp_path / "data" / "records.db", tmp_path / "data" / "dump")


# ── 1. the brief's `about`: content words only, strong matches only ─────────────────────────────────────────────
def test_focus_drops_spoken_filler():
    q = tools.focus("So how do you feel about the brain? Are we ready to start cutting over the bigger projects, or should "
                    "we wait a little bit still?")
    assert q.split() == ["brain", "ready", "start", "cutting", "bigger", "projects", "wait"]
    assert tools.focus("yeah okay thanks") == ""


def test_strong_needs_half_the_words():
    terms = ["brain", "ready", "cutting", "bigger", "projects", "wait"]
    assert not tools._strong({"tier": "doc", "match": "1/6"}, terms)
    assert tools._strong({"tier": "doc", "match": "3/6"}, terms) and tools._strong({"tier": "doc", "match": "all"}, terms)
    assert not tools._strong({"tier": "archive", "match": "partial"}, terms)
    assert tools._strong({"tier": "archive", "match": "partial+meaning"}, terms)
    assert tools._strong({"tier": "record", "title": "Cut the bigger projects over last", "snippet": "brain ready"}, terms)
    assert not tools._strong({"tier": "record", "title": "a little bit of feeling", "snippet": ""}, terms)


def test_for_task_filler_only_gives_an_empty_list(index):
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    out = tools.for_task(index, r, "hey, how are you feeling today? thanks a lot", "homelab")
    assert out["relevant"] == [] and "relevant_note" in out and "searched_for" not in out


def test_for_task_keeps_a_real_match(index):
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    out = tools.for_task(index, r, "can you look at what runs on nasbox, the traefik edge?", "homelab")
    assert "nasbox" in out["searched_for"].split() and "look" not in out["searched_for"].split()
    assert any("nasbox" in json.dumps(h).lower() for h in out["relevant"])


# ── 2. a deleted / retired box doesn't look live on the map ───────────────────────────────────────────────────────
def test_map_line_shows_a_non_active_status(index):
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    ents = Entities.load(index, r)
    ents.items["relay"] = {"kind": "vm", "status": "DELETED 2026-11-01 (VM 120 destroyed)", "role": "bridge"}
    ents.items["nova2"] = {"kind": "vm", "status": "active", "role": "edge"}
    assert "⚠ DELETED 2026-11-01" in ents.hook("relay")
    assert "⚠" not in ents.hook("nova2")


# ── 3. parked loose ends fold into one line; STATUS bullets get a triage guess ────────────────────────────────────
def test_brief_folds_parked_loose_ends(index):
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    p = r.record("loose_end", "homelab", "(parked) Grow oldbox's disk when things are quiet")
    o = r.record("loose_end", "homelab", "Rotate the GitHub token before 2027-01-21")
    b = tools.brief(index, "homelab", r)
    assert [x["id"] for x in b["open_loose_ends"]] == [o["id"]]
    assert b["parked_loose_ends"].startswith(f"1 parked: {p['id']} Grow oldbox")


def test_cutover_report_lists_bullets_to_triage(index):
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    rep = cutover.report(index, r, "homelab")
    tri = rep["status_loose_ends_to_triage"]
    assert tri["count"] == 1 and tri["items"] == ["delete the key file"]


# ── 4 + 5. the gardener: meaning duplicates, inventory rows vs notes, "not a duplicate" ───────────────────────────
def _vec(texts):
    """A fake model that knows two meanings: switch-fencing, and anything else (by its words)."""
    out = []
    for t in texts:
        if "fenc" in t.lower():
            v = np.zeros(64, dtype=np.float32); v[0] = 1
            out.append(v)
        else:
            out.append(np.asarray(fake_vector(t), dtype=np.float32))
    return np.asarray(out)


def test_gardener_finds_reworded_duplicates_and_honours_distinct(recs, tmp_path):
    a = recs.record("lesson", "homelab", "A switch reboot fences BOTH cluster hosts")
    b = recs.record("lesson", "homelab", "Rebooting the switch caused fencing of the two Proxmox nodes")
    inv = recs.record("fact", "homelab", "relay: bridge box fencing", source="teamhub:shared/fleet-inventory.yaml#relay")
    note = recs.record("fact", "homelab", "The relay box notes about fencing")
    dc = DupeCheck(recs, url="http://x/v1", model="m", call=_vec)
    rep = garden.run(tmp_path / "data", recs, dupes=dc)
    pairs = {tuple(sorted((d["a"], d["b"]))): d["how"] for d in rep["duplicates"]}
    assert pairs.get(tuple(sorted((a["id"], b["id"])))) == "meaning 1.00"           # different words, same meaning
    assert tuple(sorted((inv["id"], note["id"]))) not in pairs                       # inventory row vs note: by design
    out = recs.mark_distinct(a["id"], b["id"], "different incidents")
    assert out["distinct"] == sorted([a["id"], b["id"]])
    rep = garden.run(tmp_path / "data", recs, dupes=dc)
    assert not any({d["a"], d["b"]} == {a["id"], b["id"]} for d in rep["duplicates"])


def test_gardener_without_a_model_still_reports_word_duplicates(recs, tmp_path):
    recs.record("fact", "homelab", "phoenix pve cluster node replication schedule")
    recs.record("fact", "homelab", "phoenix pve cluster node replication schedule nightly")
    rep = garden.run(tmp_path / "data", recs, dupes=None)
    assert rep["counts"]["duplicates"] == 1 and rep["duplicates"][0]["how"] == "same words"


def test_distinct_pairs_survive_dump_and_restore(recs, tmp_path):
    a = recs.record("fact", "homelab", "phoenix: PVE cluster node")
    b = recs.record("fact", "homelab", "atlas: PVE cluster node")
    recs.mark_distinct(b["id"], a["id"], "two different hosts")
    with pytest.raises(RecordError):
        recs.mark_distinct(a["id"], a["id"])
    with pytest.raises(RecordError):
        recs.mark_distinct(a["id"], "F-9999")
    recs.dump(tmp_path / "dump2")
    back = Records.restore_from_dump(tmp_path / "dump2", tmp_path / "restored.db")
    assert back.distinct_pairs() == {tuple(sorted((a["id"], b["id"])))}


# ── 6. the curator files a record under the project it is ABOUT ──────────────────────────────────────────────────
def test_curator_files_under_the_project_it_is_about(tmp_path):
    from brain.curator import Curator
    recs, s = _setup(tmp_path)
    recs.set_project("brain", description="the team memory")
    recs.set_project("health", visibility="private")
    c = Curator(tmp_path, recs, s, private_source=lambda: {"health"}, owner="Alex")
    assert c.target("homelab", {"project": "brain"}) == "brain"
    assert c.target("homelab", {"project": ""}) == "homelab"
    assert c.target("homelab", {"project": "nonsense"}) == "homelab"
    assert c.target("homelab", {"project": "health"}) == "homelab"           # never INTO a private project
    assert c.target("health", {"project": "brain"}) == "health"                  # never OUT of one
    model = FakeModel([{"kind": "fact", "title": "The curator checks project files before it records", "seq": 2,
                        "confidence": "high", "project": "brain"}])
    r = c.run(model=model)
    rec = recs.get(r["recorded"][0])
    assert rec["project"] == "brain" and "(a conversation in homelab)" in rec["body"]
    assert "brain (the team memory)" in model.calls[0][0] and "health" not in model.calls[0][0].split("Other projects:")[1].split("\n")[0]


# ── 1b (v0.22.1). the brief's `about` finds records by MEANING ────────────────────────────────────────────────────
@pytest.fixture
def fake_model(monkeypatch):
    from test_embed_prefs import FakeServer
    f = FakeServer()
    monkeypatch.setenv("BRAIN_EMBED_URL", f.url)
    monkeypatch.setenv("BRAIN_EMBED_MODEL", "fake-model")
    yield f
    f.close()


def test_for_task_finds_records_by_meaning(index, fake_model):
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    d = r.record("decision", "homelab", "Cut over the bigger projects last", because="friction week")
    r.record("fact", "homelab", "The office printer is a Dymo 4XL on mira")
    r.record("fact", "health", "cut over the bigger projects ferritin")                    # private: never shown elsewhere
    r.set_project("health", visibility="private")
    index.private = {"health"}
    out = tools.for_task(index, r, "are we ready to cut over the bigger projects?", "homelab")
    assert "meaning_note" not in out
    ids = [h["id"] for h in out["relevant"]]
    assert ids[0] == d["id"] and out["relevant"][0]["match"].startswith("meaning ")
    assert all(h.get("project") != "health" for h in out["relevant"])
    assert tools.for_task(index, r, "hey thanks, that's all for now", "homelab")["relevant"] == []


# ── v0.22.2: generic template titles; a start-up 503 isn't "broken" ───────────────────────────────────────────────
def test_template_titles_are_generic():
    from brain.dupes import template_titles
    rows = [{"id": f"D-{i}", "project": "p", "type": "decision", "title": f"Weekly report {i}: lots of things"} for i in range(6)]
    rows += [{"id": "D-99", "project": "p", "type": "decision", "title": "Use Postgres for the ledger"}]
    assert template_titles(rows) == {f"D-{i}" for i in range(6)}


def test_short_embedding_pause_is_not_broken(tmp_path):
    import time
    from types import SimpleNamespace
    from brain import check
    emb = SimpleNamespace(status={"last_error": "HTTPError: 503", "paused_since": time.time() - 20})
    assert not any("paused" in b for b in check.broken(tmp_path, embedder=emb))
    emb.status["paused_since"] = time.time() - 900
    assert any("paused" in b for b in check.broken(tmp_path, embedder=emb))


# ── v0.23.1: search fuses records found by MEANING into the keyword ranking ──────────────────────────────────────
def test_search_finds_a_record_by_meaning(index, fake_model):
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    d = r.record("decision", "homelab", "Cut over the bigger projects last", because="friction week")
    hits = tools.search(index, r, "are we ready to cut over the bigger projects", 5)
    assert d["id"] in [h["id"] for h in hits]
    assert any(h.get("meaning") for h in hits if h["id"] == d["id"])
    assert tools.search(index, r, "are we ready to cut over the bigger projects", 5, kinds=["runbook"]) == [] or \
        all(h.get("tier") != "record" for h in tools.search(index, r, "cut over", 5, kinds=["runbook"]))


def test_cutover_flags_rules_that_repeat_a_global_one(index, fake_model):
    """v0.24.6: a project memory that only repeats a global rule/preference (a profile, "how to notify me") is flagged."""
    from brain.cutover import _like_global
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    g = r.record("preference", "global", "Talk to Alex plainly tradeoffs first candid terse", owner_quote="talk plainly")
    items = [{"type": "rule", "source": "p:memory/user_profile.md", "title": "Talk to Alex plainly tradeoffs first candid",
              "body": ""},
             {"type": "rule", "source": "p:memory/feedback_changelog.md", "title": "Every change bumps the app version",
              "body": ""}]
    like = _like_global(r, items)
    assert [x["source"] for x in like] == ["p:memory/user_profile.md"] and like[0]["like"] == g["id"]
