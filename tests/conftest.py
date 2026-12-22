import io
import json
import os
import time
from pathlib import Path

import pytest

from brain.corpus import CorpusConfig
from brain.index import Index
from brain.mirror import build_tar
from brain.receive import receive


def w(p: Path, text: str, age_days: float = 0):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    if age_days:
        t = time.time() - age_days * 86400
        os.utime(p, (t, t))


@pytest.fixture
def corpus(tmp_path):
    docs, cp = tmp_path / "Documents", tmp_path / "claude-projects"
    hub = docs / "teamhub"
    w(hub / "AGENTS.md", "# hub\n")
    w(hub / "brain.settings.json", json.dumps({"search": {"private_projects": ["health"], "exclude_paths": []}}))
    w(hub / "INDEX.md", "# INDEX\n| **homelab** | `Documents\\homelab` | local | Ops workspace for the fleet | active |\n")
    w(hub / "shared" / "fleet-inventory.yaml",
      "boxes:\n  nasbox:      {kind: vm, lan_ip: 10.0.0.1,\n              role: \"edge\"}\n  ai: {kind: vm, lan_ip: 192.168.150.82}\n")
    w(hub / "shared" / "container-standard.md", "# Container standard\n## Healthchecks\nEvery web front-end ships a healthcheck.\n")
    it = docs / "homelab"
    w(it / "AGENTS.md", "# homelab brain\n")
    w(it / "STATUS.md", "# STATUS\n## Current state\nBaseline facts.\n## ⭐ RESUME HERE (2026-12-08)\nBrain v1 is being built.\n"
                         "## Loose ends\n- delete the key file\n")
    w(it / "infra" / "nasbox.md", "# nasbox\n## What runs on nasbox?\nTraefik edge, CrowdSec bouncer, Technitium secondary.\n")
    w(it / "runbooks" / "swap-file.md", "# VM disk standard\n## How do I add a swap file?\nfallocate -l 4G /swapfile then swapon.\n")
    w(it / "decisions" / "2026-11-01-old.md", "# Old decision about backups\nWe chose PBS.\n", age_days=30)
    w(it / "decisions" / "2026-12-07-ai-os.md", "# AI OS direction\nThe new box replaces oldpc. Declined: mem0.\n")
    w(it / "decisions" / "lessons-learned.md", "# Lessons\n- lesson one\n- **gate reboots on success**\n")
    app = it / "handle-social"
    (app / ".git").mkdir(parents=True)
    w(app / "README.md", "# public readme should NOT be indexed\nzebracorn\n")
    w(app / "CLAUDE.md", "# handle-social agent doc\nCloudflare worker deploys from GitHub.\n")
    w(app / "docs" / "deploy.md", "# deploy\nworker auto-deploy\n")
    w(docs / "health" / "STATUS.md", "# health STATUS\n## Labs\nferritin result private\n")
    w(docs / "labapp" / "STATUS.md", "# labapp\n")
    w(docs / "labapp" / "app" / "docs" / "discussions" / "case.md", "# PHI case\nsecretpatientword\n")
    (docs / "labapp" / "app" / ".git").mkdir(parents=True)
    w(docs / "notaproject" / "README.md", "# no AGENTS/STATUS → not a project\nnotaprojectword\n")
    cfg_probe = CorpusConfig(docs, cp, "teamhub")
    mem = cp / (cfg_probe.mem_slug_prefix + "homelab") / "memory"
    w(mem / "MEMORY.md", "# Memory index\n- [VM disk standard](vm-disk-standard.md) — every VM 240 GB thin + 4 GB swap FILE\n")
    w(mem / "vm-disk-standard.md", "---\nname: vm-disk-standard\ndescription: every VM 240 GB THIN with a 4 GB swap file\n---\n\nGrow only via the runbook.\n")
    return docs, cp


@pytest.fixture
def index(corpus, tmp_path):
    docs, cp = corpus
    cfg = CorpusConfig.from_hub_settings(docs, cp, "teamhub")
    buf = io.BytesIO()
    build_tar(cfg, buf)
    buf.seek(0)
    data = tmp_path / "data"
    receive(buf, data)
    idx = Index(data / "brain.db", data / "sources")
    idx.refresh()
    return idx


@pytest.fixture(autouse=True)
def owner_settings(monkeypatch):
    """v0.11.0: owner-specific names are settings (our compose sets the same values)."""
    monkeypatch.setenv("BRAIN_HUB_PROJECT", "teamhub")
    monkeypatch.setenv("BRAIN_FLEET_PROJECT", "homelab")
    monkeypatch.setenv("BRAIN_LEGACY_MIRROR_HOST", "oldpc")  # v0.26.1: the first machine of an old install feeds `sources`
    monkeypatch.setenv("BRAIN_EXCLUDE_PATHS", "labapp/app/docs/discussions")   # v0.30.0: the never-index floor
    monkeypatch.setenv("BRAIN_VIEWER_AUTH", "proxy")          # older viewer tests: a proxy signs people in (v0.14 tests set builtin)
