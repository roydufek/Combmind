import io
import json

from brain import tools
from brain.corpus import CorpusConfig
from brain.index import Index
from brain.mirror import build_tar
from brain.receive import receive


def test_second_host_wins_for_moved_projects(corpus, tmp_path):
    docs, cp = corpus
    data = tmp_path / "data"
    buf = io.BytesIO(); build_tar(CorpusConfig.from_hub_settings(docs, cp, "teamhub"), buf); buf.seek(0)
    receive(buf, data)                                                    # oldpc → data/sources
    # the new box: homelab MOVED to ~/projects (edited there), no hub, private list passed explicitly
    ai_docs, ai_cp = tmp_path / "ai" / "projects", tmp_path / "ai" / "claude"
    (ai_docs / "homelab" / "infra").mkdir(parents=True)
    (ai_docs / "homelab" / "AGENTS.md").write_text("# homelab brain (new box)\n")
    (ai_docs / "homelab" / "infra" / "nas.md").write_text("# nas\n## What runs on nas?\nEDITED ON THE NEW BOX: Traefik + CrowdSec.\n")
    mem = ai_cp / "-home-alex-projects-homelab" / "memory"
    mem.mkdir(parents=True)
    (mem / "x.md").write_text("---\nname: x\ndescription: new-box memory note zebrafish\n---\nbody\n")
    cfg = CorpusConfig(ai_docs, ai_cp, "teamhub", {"health"}, slug_root="/home/alex/projects")
    buf = io.BytesIO(); build_tar(cfg, buf); buf.seek(0)
    assert receive(buf, data, host="ai") == 3
    assert (data / "sources-ai" / "manifest.json").is_file()

    idx = Index(data / "brain.db", data / "sources")
    idx.refresh()
    man = idx.manifest()
    it = [f for f in man["files"] if f["project"] == "homelab"]
    assert it and all(f["src"].startswith("sources-ai/") for f in it)    # oldpc's frozen homelab copy dropped
    assert any(f["project"] == "teamhub" and f["src"].startswith("sources/") for f in man["files"])   # hub still from oldpc
    assert "health" in man["private"]
    hit = idx.search("what runs on nas")[0]
    assert hit.rel == "infra/nas.md" and "EDITED ON THE NEW BOX" in tools.get(idx, hit.id)["text"]
    assert idx.search("zebrafish")[0].project == "homelab"              # new-box memory mapped via slug_root
    # v0.26.6 (T-0081 #1): the old machine's memories that didn't come along are reported, never silently dropped
    lost = idx.memories_left_behind()
    assert lost["homelab"]["count"] >= 1 and "x.md" not in lost["homelab"]["examples"]
    from brain import check
    from brain.records import Records
    sc = check.check(data, Records(data / "records.db"), "homelab")
    assert sc["memories_left_behind"]["count"] == lost["homelab"]["count"] and "cutover skill" in sc["memories_left_behind"]["note"]
    assert "left on the old machine" in check.as_text(sc, "homelab")
    sig = idx.manifests_signature()
    assert [name for name, _ in sig] == ["sources", "sources-ai"]
