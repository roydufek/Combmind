"""Which files make up the brain, and what each one is (project, kind, display path).

A faithful port of hub `scripts/brain-search.py` discovery (the thing that gives recall today). It runs where the markdown
LIVES: on the machine whose projects it reads (the brain's own `mirror` job, or a collector). The server never walks
folders itself; it reads the manifest this module produces.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", ".claude", "memory-snapshots", "dist", "build", ".next", "vendor",
             "__pycache__", ".venv", "venv", "target", "coverage"}
# v0.30.0: folders that must NEVER be indexed or mirrored (patient notes, a client's confidential files) — a floor set in the
# environment, so it holds even when every other setting is unreadable: BRAIN_EXCLUDE_PATHS=<project>/<path>,<project>/<path>
# (relative to the projects folder, case-insensitive). Was one hard-coded path before the public release.


def exclude_floor() -> set[str]:
    return {x.strip().strip("/").lower() for x in os.environ.get("BRAIN_EXCLUDE_PATHS", "").split(",") if x.strip()}
MAX_BYTES = 512 * 1024
KIND_BY_DIR = {"decisions": "decision", "runbooks": "runbook", "infra": "infra", "reference": "reference",
               "findings": "finding", "inbox": "inbox", "shared": "shared", "standards": "standard",
               "methodology": "methodology", "ideas": "idea"}
# Non-markdown / non-searchable files the brain still needs (entity cards, briefs).
EXTRA_FILES = {"shared/fleet-inventory.yaml": "inventory"}
INVENTORY_NAMES = ("fleet-inventory.yaml", "inventory.yaml")


@dataclass
class CorpusConfig:
    docs_root: Path                         # the folder holding every project (e.g. ~/projects)
    claude_projects: Path                   # Claude Code native memory root (~/.claude/projects)
    hub: str = ""                           # a legacy file-era hub project's folder name ("" = none)
    private: set[str] = field(default_factory=set)
    exclude_paths: set[str] = field(default_factory=set)
    slug_root: str = ""                     # the REAL docs path when it is mounted elsewhere (container: /src/projects)

    @property
    def mem_slug_prefix(self) -> str:
        return re.sub(r"[^A-Za-z0-9]", "-", self.slug_root or str(self.docs_root)) + "-"

    @classmethod
    def from_hub_settings(cls, docs_root: Path, claude_projects: Path, hub: str = "") -> "CorpusConfig":
        """Read the private list + exclusions from <hub>/brain.settings.json. Unreadable settings = FAIL CLOSED."""
        p = docs_root / hub / "brain.settings.json"
        s = json.loads(p.read_text(encoding="utf-8-sig"))      # raises -> the caller refuses to publish a mirror
        search = s.get("search", {})
        return cls(docs_root, claude_projects, hub, set(search.get("private_projects", [])),
                   {x.strip("/").lower() for x in search.get("exclude_paths", [])})


def kind_for(cfg: CorpusConfig, project: str, rel: str) -> str:
    parts = rel.split("/")
    name = parts[-1]
    if len(parts) == 1:
        if name == "AGENTS.md":
            return "agents"
        if name == "STATUS.md":
            return "status"
        if name == "INDEX.md":
            return "index"
    if name == "lessons-learned.md":
        return "lesson"
    if project == cfg.hub and parts[0] == "kernel":
        return "kernel"
    return KIND_BY_DIR.get(parts[0], "doc")


def _excluded(cfg: CorpusConfig, d: Path) -> bool:
    try:
        rel = d.relative_to(cfg.docs_root).as_posix().lower()
    except ValueError:
        return False
    return rel in (exclude_floor() | cfg.exclude_paths)


def _md_files(here: Path, filenames):
    for fn in filenames:
        if fn.lower().endswith(".md"):
            p = here / fn
            try:
                if p.stat().st_size <= MAX_BYTES:
                    yield p
            except OSError:
                pass


def is_project_root(d: Path) -> bool:
    if not d.is_dir() or d.name.startswith("."):
        return False
    if (d / ".git").is_file():              # linked git worktree — not a project
        return False
    return any((d / n).exists() for n in PROJECT_MARKERS)


PROJECT_MARKERS = ("AGENTS.md", "CLAUDE.md", "STATUS.md")   # v0.30.1: CLAUDE.md too (a Claude Code repo often has only that)


def skipped_folders(cfg: CorpusConfig) -> list[str]:
    """v0.30.1: folders in the projects folder that are NOT read (no AGENTS.md / CLAUDE.md / STATUS.md) — shown on Health,
    so a project that never shows up in search isn't a silent mystery."""
    if not cfg.docs_root.is_dir():
        return []
    return sorted(d.name for d in cfg.docs_root.iterdir()
                  if d.is_dir() and not d.name.startswith(".") and not (d / ".git").is_file() and not is_project_root(d))


def _walk_app_docs(cfg: CorpusConfig, repo: Path):
    """A nested app repo's AGENT-FACING docs only: CLAUDE.md / AGENTS.md + docs/** (kind appdoc)."""
    yield from _md_files(repo, [n for n in ("CLAUDE.md", "AGENTS.md") if (repo / n).is_file()])
    for dirpath, dirnames, filenames in os.walk(repo / "docs"):
        if _excluded(cfg, Path(dirpath)):
            dirnames[:] = []
            continue
        dirnames[:] = [dn for dn in dirnames if dn not in SKIP_DIRS and not dn.startswith(".")]
        yield from _md_files(Path(dirpath), filenames)


def _walk_project(cfg: CorpusConfig, root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        keep = []
        for dn in dirnames:
            if dn in SKIP_DIRS or dn.startswith(".") or _excluded(cfg, here / dn):
                continue
            if (here / dn / ".git").exists():          # nested repo = app code → agent docs only
                yield from ((p, True) for p in _walk_app_docs(cfg, here / dn))
                continue
            keep.append(dn)
        dirnames[:] = keep
        yield from ((p, False) for p in _md_files(here, filenames))


def discover(cfg: CorpusConfig) -> dict[str, tuple[str, str, str]]:
    """{absolute path: (project, kind, display rel)} for every brain file.
    Kinds `memindex` (a MEMORY.md) and `inventory` are for briefs/entities, not ranked search."""
    out: dict[str, tuple[str, str, str]] = {}
    if cfg.docs_root.is_dir():
        for d in sorted(cfg.docs_root.iterdir()):
            if not is_project_root(d):
                continue
            for p, is_appdoc in _walk_project(cfg, d):
                rel = p.relative_to(d).as_posix()
                out[str(p)] = (d.name, "appdoc" if is_appdoc else kind_for(cfg, d.name, rel), rel)
        for rel, kind in (EXTRA_FILES.items() if cfg.hub else ()):
            p = cfg.docs_root / cfg.hub / rel
            if p.is_file():
                out[str(p)] = (cfg.hub, kind, rel)
        # v0.13.2: an inventory file in ANY project (root, infra/ or shared/) — the brain's entity list (D-0063)
        for d in sorted(cfg.docs_root.iterdir()):
            if not is_project_root(d):
                continue
            for sub in ("", "infra", "shared"):
                for fn in INVENTORY_NAMES:
                    p = d / sub / fn if sub else d / fn
                    if p.is_file():
                        out[str(p)] = (d.name, "inventory", p.relative_to(d).as_posix())
    if cfg.claude_projects.is_dir():
        prefix = cfg.mem_slug_prefix.lower()
        for slug in sorted(cfg.claude_projects.iterdir()):
            mem = slug / "memory"
            if "--claude-worktrees-" in slug.name or not mem.is_dir():
                continue
            hit = slug.name.lower().startswith(prefix)
            project = (slug.name[len(prefix):] if hit else slug.name) or slug.name
            for p in sorted(mem.glob("*.md")):
                kind = "memindex" if p.name == "MEMORY.md" else "memory"
                out[str(p)] = (project, kind, "memory/" + p.name)
    return out
