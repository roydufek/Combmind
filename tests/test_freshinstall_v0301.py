"""v0.30.1 — fixes from the first fresh-install test: a CLAUDE.md-only repo is a project, skipped folders are named, and a
new project's first brief says "record here" instead of a dead end."""
from pathlib import Path
from types import SimpleNamespace

from brain import corpus, tools
from brain.records import Records


def test_claude_md_repo_is_a_project_and_skipped_folders_are_named(tmp_path):
    for name, f in (("recipes", "CLAUDE.md"), ("shop", "AGENTS.md"), ("notes", "STATUS.md"), ("scratch", "README.md")):
        (tmp_path / name).mkdir()
        (tmp_path / name / f).write_text("# x\n")
    assert corpus.is_project_root(tmp_path / "recipes") and not corpus.is_project_root(tmp_path / "scratch")
    cfg = corpus.CorpusConfig(tmp_path, tmp_path / "none")
    assert corpus.skipped_folders(cfg) == ["scratch"]
    assert any(v[0] == "recipes" for v in corpus.discover(cfg).values())


def test_first_brief_of_a_new_project_says_record_here(tmp_path):
    recs = Records(tmp_path / "records.db")
    idx = SimpleNamespace(projects=lambda: [], files=lambda **k: [], file_row=lambda *a: None, private=set(),
                          search=lambda *a, **k: [], read=lambda *a: "", manifest=lambda: {"files": []}, db_path=None)
    b = tools.brief(idx, "recipes", recs)
    assert "record under 'recipes'" in b["mode"] and "never invent" not in b["mode"]
    recs.record("fact", "recipes", "The resizer needs 2 GB")
    b = tools.brief(idx, "recipes", recs)
    assert b["project"] == "recipes" and b["mode"].startswith("records only")
