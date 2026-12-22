"""v0.8.0 — rule length limits, the importer's rules review, the cutover command, the repo-side script (brain D-0053/D-0054)."""
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from brain import cutover, importer
from brain.index import Index
from brain.mirror import build_tar
from brain.receive import receive
from brain.corpus import CorpusConfig
from brain.records import RecordError, Records

from conftest import w

TOOLS = Path(__file__).parent.parent / "tools"


def test_rule_limits(tmp_path):
    recs = Records(tmp_path / "r.db")
    recs.record("rule", "p", "t" * 200, body="b" * 400)                                  # exactly at the limits: fine
    with pytest.raises(RecordError, match="text 401/400"):
        recs.record("rule", "p", "short title", body="b" * 401)
    with pytest.raises(RecordError, match="title 201/200"):
        recs.record("rule", "p", "t" * 201)
    recs.record("lesson", "p", "a lesson", body="l" * 5000)                              # only RULES are limited


@pytest.fixture
def long_rule_index(corpus, tmp_path):
    """The shared corpus + one long feedback memory (an essay-length rule, like homelab's were)."""
    docs, cp = corpus
    probe = CorpusConfig(docs, cp, "teamhub")
    mem = cp / (probe.mem_slug_prefix + "homelab") / "memory"
    w(mem / "secrets-shape.md", "---\nname: secrets-shape\ndescription: Never dump env values — query shape only\ntype: feedback\n"
      "---\n\n" + "Long incident history and techniques. " * 40)
    cfg = CorpusConfig.from_hub_settings(docs, cp, "teamhub")
    buf = io.BytesIO()
    build_tar(cfg, buf)
    buf.seek(0)
    data = tmp_path / "data2"
    receive(buf, data)
    idx = Index(data / "brain.db", data / "sources")
    idx.refresh()
    return idx


def test_import_needs_rules_review(long_rule_index, tmp_path):
    items = importer.plan(long_rule_index, "homelab")
    long_ = [it for it in items if it.get("needs_review")]
    assert [it["source"] for it in long_] == ["homelab:memory/secrets-shape.md"]
    recs = Records(tmp_path / "r.db")
    with pytest.raises(RecordError, match="no approved short version"):
        importer.apply(recs, items)
    assert recs.list(limit=100) == []                                                    # all-or-nothing: nothing written
    tpl = importer.review_template(items)
    src = "homelab:memory/secrets-shape.md"
    assert tpl[src]["original_text"].startswith("Long incident history") and tpl[src]["title"] == ""
    review = {src: {"title": "Secrets: show shape, never values", "text": "Names, lengths, hashes only. History: {detail}.",
                    "detail": "lesson"}}
    out = importer.apply(recs, items, review=review)
    assert out["created"]["rule"] >= 1 and out["created"]["lesson"] >= 1
    rule = next(r for r in recs.list(type="rule", limit=50) if r["source"] == src)
    detail = next(r for r in recs.list(type="lesson", limit=50) if r["source"] == src + "#detail")
    assert rule["body"] == f"Names, lengths, hashes only. History: {detail['id']}."
    assert "Long incident history" in detail["body"] and detail["body"].startswith("# Never dump env values")
    again = importer.apply(recs, items, review=review)                                  # idempotent
    assert "rule" not in again["created"] and "lesson" not in again["created"]


def test_cutover_report_and_apply(long_rule_index, tmp_path):
    recs = Records(tmp_path / "r.db", owner="Alex")
    rep = cutover.report(long_rule_index, recs, "homelab")
    assert rep["already_cut_over"] is None and rep["rules_needing_review"][0]["text_chars"] > 400
    assert rep["agents_md_bytes"] > 0 and "Codex" in rep["codex_cap_note"]
    with pytest.raises(RecordError):
        cutover.apply(long_rule_index, recs, "homelab", "2026-12-20", {})               # review missing → refused
    assert recs.cutover_of("homelab") is None                                          # and no marker either
    review = {"homelab:memory/secrets-shape.md": {"title": "Secrets: shape only", "text": "See {detail}."}}
    res = cutover.apply(long_rule_index, recs, "homelab", "2026-12-20", review, quote="go")
    assert res["cutover"] == "C-0001" and res["mode"].startswith("cut over to the brain on 2026-12-20")
    assert cutover.report(long_rule_index, recs, "homelab")["already_cut_over"].startswith("C-0001")


def test_repo_script_is_idempotent(tmp_path):
    repo = tmp_path / "webshop"
    w(repo / "STATUS.md", "# STATUS\n\n## RESUME HERE\nstuff\n")
    w(repo / "AGENTS.md", "# webshop — operating brain\n\nrules here\n")
    (repo / "decisions").mkdir()
    run = lambda *a: subprocess.run([sys.executable, str(TOOLS / "cutover-repo.py"), str(repo), "2026-12-20", *a],
                                    capture_output=True, text=True, check=True).stdout
    dry = run()
    assert "would update STATUS.md" in dry and "DRY RUN" in dry and "FROZEN" not in (repo / "STATUS.md").read_text()
    run("--apply")
    st, ag = (repo / "STATUS.md").read_text(), (repo / "AGENTS.md").read_text()
    assert st.startswith("# STATUS\n\n> **🧊 FROZEN 2026-12-20 — webshop is cut over")
    assert ag.startswith("# webshop — operating brain\n\n## ⭐ CUT OVER TO THE BRAIN (2026-12-20)") and "rules here" in ag
    assert "FROZEN 2026-12-20" in (repo / "decisions" / "README.md").read_text()
    assert "nothing to do" in run("--apply")                                             # second run: no change
    assert (repo / "STATUS.md").read_text() == st
