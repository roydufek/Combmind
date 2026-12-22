"""v0.25.4 — the curator sends the model only the known titles related to the stretch (+ this run's own); the local
duplicate check still uses the full list."""
import re

from brain import archive
from brain.curator import SHOWN_KNOWN, Curator, pick_relevant

from test_curator_v019 import FakeModel, _setup, _thread


def test_pick_relevant_keyword_and_meaning():
    texts = [f"T-{i}: the grafana dashboard number {i} for unrelated stuff zz{i}" for i in range(100)]
    texts[17] = "T-17: Bastion sessions drop after 30 minutes without output"
    texts[63] = "T-63: Move the PBS backups of atlas to the new datastore"
    picked = pick_relevant(texts, "Alex: the bastion session dropped again while the backup to PBS ran", n=5)
    assert 17 in picked and 63 in picked and len(picked) <= 5 and picked == sorted(picked)
    meaning = [0.0] * 100
    meaning[42] = 0.9                                   # no shared word, but close in meaning
    assert 42 in pick_relevant(texts, "Alex: the bastion session dropped", n=5, meaning=meaning)
    assert pick_relevant(texts[:10], "anything", n=40) == list(range(10))     # short list: all of it
    assert pick_relevant(texts, "nothing in common qqq", n=5) == []          # no match on either side: none shown


def test_curator_shows_a_slice_but_checks_the_full_list(tmp_path):
    recs, s = _setup(tmp_path)
    for i in range(SHOWN_KNOWN + 60):
        recs.record("fact", "homelab", f"Printer {i} in office {i} uses toner model x{i}")
    recs.record("fact", "homelab", "The ai VM 105 has 6 vCPUs for voice typing")
    model = FakeModel([
        {"kind": "fact", "title": "Printer 7 in office 7 uses toner model x7", "seq": 2, "confidence": "high"},  # known, not shown
        {"kind": "fact", "title": "Atlas has twelve threads in total", "seq": 2, "confidence": "high"}])
    c = Curator(tmp_path, recs, s, owner="Alex")
    r = c.run(model=model)
    instr = model.calls[0][0]
    shown = [ln for ln in instr.splitlines() if re.match(r"- [A-Z]-\d{4}", ln)]
    assert "6 vCPUs for voice typing" in instr                          # related to the stretch → shown
    assert 0 < len(shown) <= SHOWN_KNOWN and not any("Printer" in ln for ln in shown)
    titles = [recs.get(i)["title"] for i in r["recorded"]]
    assert titles == ["Atlas has twelve threads in total"]             # the printer repeat was caught by the full list
    assert r["known_titles"]["sent"] < r["known_titles"]["of"]


def test_this_runs_new_titles_are_always_shown(tmp_path):
    recs, s = _setup(tmp_path)
    for i in range(SHOWN_KNOWN + 20):
        recs.record("fact", "homelab", f"Printer {i} in office {i} uses toner model x{i}")
    con = archive.db(tmp_path)
    _thread(con, "t3", "homelab", [("user", "x" * 1900)] * 30)      # two stretches → two requests
    con.close()
    model = FakeModel([{"kind": "fact", "title": "Zebra quokka lemur ocelot", "seq": 1, "confidence": "high"}])
    Curator(tmp_path, recs, s, owner="Alex").run(model=model)
    later = [i for i, _ in model.calls[1:] if not i.startswith("For each note")]
    assert later and all("new: Zebra quokka lemur ocelot" in i for i in later)
