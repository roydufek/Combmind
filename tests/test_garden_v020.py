"""v0.20.0 — the gardener: a nightly report (changes nothing)."""
import sqlite3

from brain import archive, garden
from brain.jobs import Jobs
from brain.records import Records


def test_garden_report(tmp_path):
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    con = archive.db(tmp_path)
    th = {"id": "t", "source": "claude", "host": "ai", "project": "brain", "title": "x", "started": "t", "ended": "t",
          "kind": "main", "parent": None, "messages": [{"role": "user", "kind": "text", "text": "ship it on friday", "ts": "2020-01-01T12:00:00Z"}]}
    con.execute("BEGIN"); archive.store(con, th, "claude:/t", 1, 1.0); con.commit(); con.close()
    good = recs.record("decision", "brain", "ship friday", because="x", owner_quote="ship it on friday")
    bad = recs.record("decision", "brain", "ship monday", because="x", owner_quote="ship it on monday please")
    old = recs.record("loose_end", "brain", "rotate the key")
    gone = recs.record("decision", "brain", "ship sunday", because="x", owner_quote="words from a chat we never collected")
    d1 = recs.record("fact", "brain", "The ai VM has six vCPUs since the voice upgrade")
    d2 = recs.record("fact", "brain", "the AI vm has six vcpus now since voice upgrade")
    for n in range(4):                                     # templated titles that differ only by dates aren't duplicates
        recs.record("decision", "brain", f"Session roundup 2026-10-0{n} → 2026-10-1{n} (rolled out of STATUS at compaction prep)",
                    because="x")
    db = sqlite3.connect(tmp_path / "records.db")
    db.execute("UPDATE records SET created='2020-01-01T00:00:00-08:00', updated='2020-01-01T00:00:00-08:00' "
               "WHERE id IN (?,?,?)", (good["id"], bad["id"], old["id"]))
    db.execute("UPDATE records SET created='2021-06-01T00:00:00-08:00' WHERE id=?", (gone["id"],))   # the archive has nothing then
    db.commit(); db.close()
    before = {r["id"]: r["version"] for r in recs.list(limit=100)}
    r = garden.run(tmp_path, recs)
    assert [x["id"] for x in r["unverified_quotes"]] == [bad["id"]]
    assert r["quotes_not_checkable"] == 1                  # v0.26.3: no owner words archived around then → never flagged
    assert [x["id"] for x in r["stale_loose_ends"]] == [old["id"]]
    assert {(x["a"], x["b"]) for x in r["duplicates"]} == {(d1["id"], d2["id"])}
    assert {r2["id"]: r2["version"] for r2 in recs.list(limit=100)} == before           # report only: nothing changed
    assert garden.report(tmp_path)["counts"]["duplicates"] == 1
    assert set(garden.for_project(tmp_path, "brain")) >= {"unverified_quotes", "duplicates"}
    assert garden.for_project(tmp_path, "other") == {}
    j = Jobs(tmp_path, gardener=lambda: garden.run(tmp_path, recs), claude=tmp_path / "a", codex=tmp_path / "b",
             projects=tmp_path / "c")
    out = j.run("garden")
    assert out["ok"] and "1 duplicates" in out["result"]
