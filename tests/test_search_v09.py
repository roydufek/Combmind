"""v0.9.0 — archive context via get, keyword fallback, one hit per conversation, owner filter, amend, cutover undo, frozen files
hidden behind their records (brain D-0055)."""
from types import SimpleNamespace

import pytest

from brain import archive, importer, tools
from brain.records import RecordError, Records

from test_archive import _load


def test_context_window_caps_and_privacy(tmp_path):
    data, con = _load(tmp_path)
    w = archive.context(con, "s1", 100, private={"health"})
    seqs = [m["seq"] for m in w["messages"]]
    assert seqs == list(range(90, 111)) and [m for m in w["messages"] if m.get("hit")][0]["seq"] == 100
    assert w["more_before"] and w["more_after"] and w["total_messages"] > 200
    big = archive.context(con, "s1", 100, before=500, after=500)
    assert big["from_seq"] == 50 and big["to_seq"] == 150                                 # capped at 50 each side
    one = archive.context(con, "s1", 1, before=0, after=0)
    assert len(one["messages"]) == 1 and one["messages"][0]["role"] == "owner"           # Alex's words in a side chat
    assert "error" in archive.context(con, "h1", 1, private={"health"})                    # private project refused
    assert "error" not in archive.context(con, "h1", 1, private={"health"}, include_private=True)
    idx = SimpleNamespace(db_path=data / "brain.db", private={"health"})
    via_get = tools.get(idx, "archive:s1#100", before=2, after=2)
    assert [m["seq"] for m in via_get["messages"]] == [98, 99, 100, 101, 102]
    assert "error" in tools.get(idx, "archive:nope#1")


def test_search_fallback_grouping_and_owner_filter(tmp_path):
    data, con = _load(tmp_path)
    assert archive.search(con, "swap zebraword", private={"health"}) and \
        all(h["match"] == "partial" for h in archive.search(con, "swap zebraword", private={"health"}))
    full = archive.search(con, "swap partition", private={"health"})
    assert full[0]["match"] == "all"
    filler = archive.search(con, "filler", n=5, private={"health"})
    assert [h["thread"] for h in filler] == ["s1"]                                       # one hit per conversation
    best = archive.search(con, "swap", private={"health"})
    assert best[0]["thread"] == "s1" and best[0]["role"] in ("owner", "summary")           # summaries + owner beat tool lines
    owner_only = archive.search(con, "swap", role="owner", private={"health"})
    assert owner_only and all(h["role"] == "owner" for h in owner_only)
    assert all(h["role"] == "tool" for h in archive.search(con, "swap", role="tool", private={"health"}))


def test_amend_keeps_the_id(tmp_path):
    recs = Records(tmp_path / "r.db")
    d = recs.record("decision", "p", "use PBS", because="dedup", body="see T-0034")
    a = recs.amend(d["id"], "reference renamed", body="see T-0035")
    assert a["id"] == d["id"] and a["version"] == 2 and a["body"] == "see T-0035" and a["because"] == "dedup"
    assert recs.get(d["id"])["history"][-1]["note"] == "amended (body): reference renamed"
    r = recs.record("rule", "p", "short rule", body="ok")
    with pytest.raises(RecordError, match="text 401/400"):
        recs.amend(r["id"], "grow it", body="x" * 401)                                    # same limits as record (Alex)
    with pytest.raises(RecordError, match="reason"):
        recs.amend(r["id"], "", body="y")
    d2 = recs.record("decision", "p", "use PBS v2", because="b")
    recs.resolve(d["id"], "supersede", superseded_by=d2["id"])
    with pytest.raises(RecordError, match="superseded"):
        recs.amend(d["id"], "late fix", body="z")
    recs.state("p", "s")
    with pytest.raises(RecordError, match="state"):
        recs.amend("S-p", "x", body="y")


def test_cutover_undo_and_frozen_files(index, tmp_path):
    recs = Records(tmp_path / "r.db", owner="Alex")
    importer.apply(recs, importer.plan(index, "homelab"))
    doc_id = "homelab:decisions/2026-12-07-ai-os.md#L1"
    assert any(h["id"] == doc_id for h in tools.search(index, recs, "AI OS direction new box replaces oldpc", n=10))
    recs.mark_cutover("homelab", "2026-12-08")
    after = tools.search(index, recs, "AI OS direction new box replaces oldpc", n=10)
    assert not any(h["id"] == doc_id for h in after)                                      # the imported file hides …
    assert any(h["tier"] == "record" and h["title"] == "AI OS direction" for h in after)  # … behind its record
    with pytest.raises(RecordError, match="quoted words"):
        recs.retire_cutover("homelab", "testing")
    recs.retire_cutover("homelab", "too early", owner_quote="undo it")
    assert recs.cutover_of("homelab") is None
    assert tools.brief(index, "homelab", recs)["mode"].startswith("not cut over")
    assert any(h["id"] == doc_id for h in tools.search(index, recs, "AI OS direction new box replaces oldpc", n=10))
    assert recs.mark_cutover("homelab", "2026-12-20")["id"] == "C-0002"                  # can be cut over again later
