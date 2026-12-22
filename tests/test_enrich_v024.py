"""v0.24.0 — lever 3: the everyday questions a record answers (`asks`), written by the AI model after the nightly curator."""
import json

import pytest

from brain import enrich, tools
from brain.dupes import DupeCheck
from brain.records import Records

from test_dupes_v021 import bow


@pytest.fixture
def recs(tmp_path):
    return Records(tmp_path / "data" / "records.db", tmp_path / "data" / "dump")


class AskModel:
    """Answers the enrichment prompt with fixed questions per id; counts calls."""
    def __init__(self, qs):
        self.qs, self.calls = qs, 0

    def ask(self, instructions, text):
        self.calls += 1
        ids = [l[1:l.index("]")] for l in text.splitlines() if l.startswith("[")]
        return json.dumps({i: self.qs.get(i, ["something else"]) for i in ids}), {"input_tokens": len(text) // 4,
                                                                                   "output_tokens": 30}


def test_asks_survive_saves_but_not_edits_and_stay_out_of_history(recs, tmp_path):
    f = recs.record("fact", "homelab", "EDGEGW hung after 6.5 days — memory pressure", entity="edgegw")
    recs.set_asks(f["id"], "did my router reboot · why did the internet drop")
    assert recs.get(f["id"])["asks"].startswith("did my router")
    recs.resolve(f["id"], "supersede", superseded_by="F-0099")                  # a save that isn't an edit keeps them
    assert recs.get(f["id"])["asks"]
    g = recs.record("fact", "homelab", "nasbox is the public edge")
    recs.set_asks(g["id"], "where do public sites come in")
    recs.amend(g["id"], "typo", title="nasbox is the public edge box")
    assert recs.get(g["id"])["asks"] == ""                                      # edited → regenerated later
    with recs._con() as con:
        datas = [r[0] for r in con.execute("SELECT data FROM versions")]
    assert datas and all("asks" not in json.loads(d) for d in datas)            # generated, not history
    recs.set_asks(g["id"], "where do public sites come in")
    recs.dump(tmp_path / "d2")
    back = Records.restore_from_dump(tmp_path / "d2", tmp_path / "r.db")
    assert back.get(g["id"])["asks"] == "where do public sites come in"


def test_keyword_search_finds_a_record_by_its_questions(index):
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    f = r.record("fact", "homelab", "EDGEGW hung after 6.5 days — memory pressure", entity="edgegw")
    assert f["id"] not in [h["id"] for h in tools.search(index, r, "router reboot", 5, meaning=False)]
    r.set_asks(f["id"], "did my router reboot again")
    assert f["id"] in [h["id"] for h in tools.search(index, r, "router reboot", 5, meaning=False)]


def test_meaning_search_uses_the_questions(recs):
    f = recs.record("fact", "homelab", "EDGEGW hung after 6.5 days — memory pressure", entity="edgegw")
    dc = DupeCheck(recs, url="http://x/v1", model="m", call=bow)
    assert not dc.related("did my router reboot again", "homelab")
    recs.set_asks(f["id"], "did my router reboot again")
    assert [r["id"] for _, r in dc.related("did my router reboot again", "homelab")] == [f["id"]]


def test_enrich_runs_within_budget_newest_first_and_skips_private(recs):
    a = recs.record("fact", "homelab", "nasbox is the public edge")
    b = recs.record("lesson", "homelab", "gate reboots on success")
    recs.record("fact", "health", "private note")
    m = AskModel({a["id"]: ["where do public sites come in"], b["id"]: ["why did the box reboot by itself"]})
    out = enrich.run(recs, m, 100000, {"health"})
    assert out["enriched"] == 2 and out["left"] == 0 and m.calls == 1
    assert recs.get(b["id"])["asks"] == "why did the box reboot by itself"
    assert recs.get("F-0002")["asks"] == ""                                      # the private one untouched
    assert enrich.run(recs, m, 100000, {"health"})["enriched"] == 0             # nothing left to do
    c = recs.record("fact", "homelab", "x" * 50)
    assert enrich.run(recs, AskModel({}), 10, set())["enriched"] == 0           # no budget, no call


def test_curator_enriches_with_whats_left(tmp_path):
    from brain.curator import Curator
    from test_curator_v019 import _setup

    class Both:
        """Curates nothing; answers the enrichment prompt."""
        def __init__(self):
            self.calls = []

        def ask(self, instructions, text):
            self.calls.append(instructions[:20])
            if instructions.startswith("For each note"):
                ids = [l[1:l.index("]")] for l in text.splitlines() if l.startswith("[")]
                return json.dumps({i: ["a plain question"] for i in ids}), {"input_tokens": 10, "output_tokens": 5}
            return json.dumps({"items": []}), {"input_tokens": 10, "output_tokens": 5}
    recs, s = _setup(tmp_path)
    r = Curator(tmp_path, recs, s, owner="Alex").run(model=Both())
    assert r["enriched"] == 1 and r["enrich_left"] == 0                         # the one live fact got its questions
    s.set("budget_tokens", "1000")
    recs.record("fact", "homelab", "a second fact")
    r2 = Curator(tmp_path, recs, s, owner="Alex").run(model=Both())
    assert "enriched" not in r2                                                 # < 5,000 tokens left: skipped


# ── v0.24.1: lever 2 — the history catch-up reads compaction SUMMARIES (newest first, once, no questions) ───────────
def _summary_thread(con, tid, project, owner_line, summary, ts="2026-11-01T00:00:{:02d}Z"):
    from brain import archive
    th = {"id": tid, "source": "claude", "host": "ai", "project": project, "title": "t", "started": "t", "ended": "t",
          "kind": "main", "parent": None,
          "messages": [{"role": "user", "kind": "text", "text": owner_line, "ts": ts.format(0)},
                       {"role": "user", "kind": "summary", "text": summary, "ts": ts.format(1)}]}
    con.execute("BEGIN"); archive.store(con, th, f"claude:/{tid}", 1, 1.0); con.commit()


def test_history_catch_up_reads_summaries_once(tmp_path):
    from brain import archive
    from brain.curator import Curator
    from test_curator_v019 import _setup

    class Hist:
        def __init__(self):
            self.summaries = []

        def ask(self, instructions, text):
            if instructions.startswith("For each note"):
                return "{}", {"input_tokens": 10, "output_tokens": 5}
            if "THIS TEXT IS A SUMMARY" in instructions:
                self.summaries.append(text)
                return json.dumps({"items": [
                    {"kind": "event", "title": "2026-10-30 mediabox crashed during a live backup", "seq": 0, "confidence": "high",
                     "entity": "mediabox"},
                    {"kind": "decision", "title": "Keep live backups for mediabox", "because": "it passed untouched",
                     "owner_quote": "keep the live backups", "seq": 0, "confidence": "high"},
                    {"kind": "decision", "title": "Something never said", "because": "x", "owner_quote": "words never typed",
                     "seq": 0, "confidence": "high"},
                    {"kind": "lesson", "title": "Unclear thing", "seq": 0, "confidence": "low", "question": "?"}]}), \
                    {"input_tokens": len(text) // 4, "output_tokens": 50}
            return json.dumps({"items": []}), {"input_tokens": 10, "output_tokens": 5}
    recs, s = _setup(tmp_path)
    con = archive.db(tmp_path)
    _summary_thread(con, "old1", "homelab", "ok keep the live backups please", "Summary: mediabox crashed 10-30 …")
    _summary_thread(con, "priv", "health", "my labs", "Summary: lab results …")
    con.close()
    m = Hist()
    r = Curator(tmp_path, recs, s, private_source=lambda: {"health"}, owner="Alex").run(model=m)
    made = [recs.get(i) for i in r["backfill_recorded"]]
    assert {x["type"] for x in made} == {"event", "decision"} and len(made) == 2        # unquoted + unclear skipped
    assert r["backfill_read"] == 1 and all("lab results" not in t for t in m.summaries)  # private never read
    assert not [x for x in recs.list(type="message", limit=50) if "Curator question" in x["title"]]  # no questions
    r2 = Curator(tmp_path, recs, s, private_source=lambda: {"health"}, owner="Alex").run(model=Hist())
    assert r2["backfill_read"] == 0                                                     # each summary once


def test_backfill_skip_is_reported_v0248(tmp_path):
    """v0.24.8: a history catch-up skipped for lack of budget says so (it used to vanish from the night's report)."""
    from brain.curator import Curator
    c = Curator.__new__(Curator)
    c.settings = {"budget_tokens": "250000"}
    summary = {"usage": {"input_tokens": 241278, "output_tokens": 0}, "note": ""}
    c._backfill(None, summary)
    assert summary["backfill_note"].startswith("skipped: only 8,722 tokens")
    summary2 = {"usage": {"input_tokens": 1000, "output_tokens": 0}, "note": "", "enrich_note": "stopped: x"}
    c._backfill(None, summary2)
    assert summary2["backfill_note"] == "skipped: the curator or enrich step stopped early"


def test_backfill_cap_is_a_setting_v0249(tmp_path):
    """v0.24.9: `backfill_records` caps the history catch-up per night (default 30; Alex set 100 for the cutover week)."""
    from brain import archive
    from brain.curator import Curator
    from test_curator_v019 import _setup

    class Hist:
        def ask(self, instructions, text):
            if "THIS TEXT IS A SUMMARY" in instructions:
                return json.dumps({"items": [
                    {"kind": "event", "title": f"2026-10-3{i} event number {i} in the history", "seq": 0,
                     "confidence": "high", "entity": "mediabox"} for i in range(3)]}), {"input_tokens": 50, "output_tokens": 50}
            if instructions.startswith("For each note"):
                return "{}", {"input_tokens": 10, "output_tokens": 5}
            return json.dumps({"items": []}), {"input_tokens": 10, "output_tokens": 5}
    recs, s = _setup(tmp_path)
    s.set("backfill_records", "1")
    con = archive.db(tmp_path)
    _summary_thread(con, "old1", "homelab", "hello", "Summary: three things happened …")
    con.close()
    r = Curator(tmp_path, recs, s, private_source=lambda: set(), owner="Alex").run(model=Hist())
    assert len(r["backfill_recorded"]) == 1
