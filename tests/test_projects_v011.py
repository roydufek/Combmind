"""v0.11.0 — project settings (privacy, embedding, description), the refresh no longer needs oldpc's mirror, the viewer URL
is a setting (brain D-0060)."""
import json
import os
from types import SimpleNamespace

import pytest

from brain import tools
from brain.index import Index
from brain.records import RecordError, Records


def test_tighten_free_loosen_needs_owner_words(tmp_path):
    recs = Records(tmp_path / "r.db", tmp_path / "dump", owner="Alex")
    assert recs.project_settings("health")["visibility"] == "open" and recs.project_settings("health")["version"] == 0
    st = recs.set_project("health", visibility="private", embed=False, description="Personal health KB")
    assert st["visibility"] == "private" and st["embed"] is False and recs.private_projects() == {"health"}
    assert recs.no_embed_projects() == {"health"}
    with pytest.raises(RecordError, match="quoted words"):
        recs.set_project("health", visibility="open")
    with pytest.raises(RecordError, match="quoted words"):
        recs.set_project("health", embed=True)
    assert recs.set_project("health", embed=True, owner_quote="embed it, it's local")["embed"] is True
    assert recs.set_project("health", description="Health KB + labs")["description"] == "Health KB + labs"   # free
    with pytest.raises(RecordError):
        recs.set_project("../etc", visibility="private")
    dumped = json.loads((tmp_path / "dump" / "_projects.json").read_text())
    assert dumped["projects"][0]["name"] == "health" and len(dumped["history"]) == 3
    recs.record("fact", "p", "a fact")
    recs.dump(tmp_path / "dump")                                         # the full dump keeps the settings file
    restored = Records.restore_from_dump(tmp_path / "dump", tmp_path / "r2.db")
    assert restored.project_settings("health")["description"] == "Health KB + labs"
    assert restored.private_projects() == {"health"} and restored.get("F-0001")


def _index(tmp_path, roots):
    """Mirror roots without the oldpc one: e.g. {'sources-ai': {'proj': 'text'}}."""
    data = tmp_path / "data"
    for root, files in roots.items():
        d = data / root
        man = {"version": 1, "generated": "2026-12-12", "private": [], "files": []}
        for proj, text in files.items():
            f = d / proj / "STATUS.md"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
            st = f.stat()
            man["files"].append({"src": f"{proj}/STATUS.md", "project": proj, "kind": "status", "rel": "STATUS.md",
                                 "mtime": st.st_mtime, "size": st.st_size})
        (d / "manifest.json").write_text(json.dumps(man))
    return data, Index(data / "brain.db", data / "sources")


def test_refresh_without_oldpc_and_mid_swap(tmp_path):
    data, idx = _index(tmp_path, {"sources-ai": {"homelab": "# STATUS\nzebrafish rollout\n"}})
    assert idx.refresh()[0] == 1 and idx.search("zebrafish")                      # no oldpc `sources` root needed
    (data / "sources-ai").rename(data / "sources-ai.old")                         # receive, mid-swap
    (data / "sources-ai.new").mkdir()
    assert idx.refresh() == (0, 0) or idx.search("zebrafish")                     # nothing at all → kept
    data2, idx2 = _index(tmp_path / "b", {"sources-ai": {"homelab": "# STATUS\nzebrafish\n"},
                                          "sources-x": {"other": "# STATUS\nquokka\n"}})
    idx2.refresh()
    (data2 / "sources-x").rename(data2 / "sources-x.old")                          # one host mid-swap, another fine
    idx2.refresh()
    assert idx2.search("quokka")                                                  # the swapping host's files are kept
    import shutil
    shutil.rmtree(data2 / "sources-x.old")                                        # a retired host's mirror deleted
    idx2.refresh()
    assert not idx2.search("quokka") and idx2.search("zebrafish")


def test_brief_privacy_and_project_view(tmp_path, monkeypatch):
    recs = Records(tmp_path / "r.db", owner="Alex")
    recs.set_project("health", visibility="private", description="Personal health KB")
    recs.record("loose_end", "homelab", "x")
    idx = SimpleNamespace(projects=lambda: ["homelab", "health"], files=lambda **k: [], file_row=lambda *a: None,
                          _manifest_private={"legacy"}, private={"health", "legacy"})
    b = tools.brief(idx, "health", recs)
    assert b["settings"]["visibility"] == "private" and "PRIVATE project" in b["privacy"] and b["card"] == "Personal health KB"
    assert "privacy" not in tools.brief(idx, "homelab", recs)
    unknown = tools.brief(idx, "nope", recs)
    assert unknown["private"] == ["health"]
    v = tools.project_view(idx, recs, "legacy")
    assert v["visibility"] == "private" and v["private_because"] == ["legacy hub settings file (mirror manifest)"]


def test_index_private_is_settings_union_manifest(tmp_path):
    data, idx = _index(tmp_path, {"sources-ai": {"homelab": "# STATUS\nx\n"}})
    idx.private = {"health"}                                                       # what a manifest said
    idx.private_source = lambda: {"labapp"}                                       # the brain's own settings
    assert idx.private == {"health", "labapp"}
    idx.private_source = lambda: (_ for _ in ()).throw(RuntimeError("db locked"))
    assert idx.private == {"health"}                                               # settings unreadable → manifest list


def test_viewer_url_is_a_setting(tmp_path, monkeypatch):
    from test_embed_prefs import load
    data, con = load(tmp_path)
    idx = SimpleNamespace(db_path=data / "brain.db", private={"health"})
    monkeypatch.delenv("BRAIN_VIEWER_URL", raising=False)
    monkeypatch.delenv("BRAIN_EMBED_URL", raising=False)
    hits = tools.search_with_archive(idx, None, data, "dns resolver", 3, archive_mode="only")
    assert hits and "open_in_viewer" not in hits[0]
    monkeypatch.setenv("BRAIN_VIEWER_URL", "https://chat.example.com/")
    hits = tools.search_with_archive(idx, None, data, "dns resolver", 3, archive_mode="only")
    assert hits[0]["open_in_viewer"].startswith("https://chat.example.com/t/")
