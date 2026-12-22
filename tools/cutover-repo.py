"""The repo side of a cutover (brain v0.8.0): mark a project's markdown as frozen history and point its agents at the brain.

Runs on the HOST as the project's owner user (the brain container never writes into repos). Idempotent: every insert carries the
marker `<!-- brain-cutover -->`, so a second run changes nothing. Stdlib only.

    python3 tools/cutover-repo.py ~/projects/myproject 2026-12-20            # dry run: what would change + file sizes
    python3 tools/cutover-repo.py ~/projects/myproject 2026-12-20 --apply    # write (then review + commit in that repo)
"""
import argparse
import re
import sys
from pathlib import Path

MARK = "<!-- brain-cutover -->"
CODEX_CAP = 32 * 1024


def status_banner(project, date):
    return (f"> **🧊 FROZEN {date} — {project} is cut over to the brain.** Current state, next steps and every open item live in "
            f"the brain: `brief(\"{project}\")`. This file is history: still searchable, never edited. {MARK}\n")


def decisions_banner(project, date):
    return (f"> **🧊 FROZEN {date}.** New decisions and lessons go to the brain (`record`, ids `D-…` / `L-…`); these files were "
            f"imported and stay as searchable history. {MARK}\n")


def agents_section(project, date):
    return (f"## ⭐ CUT OVER TO THE BRAIN ({date}) — read this first {MARK}\n"
            f"- Start every session with `brief(\"{project}\")`. Decisions, lessons, open items, facts and state are written to the "
            "brain (`record` / `state` / `resolve`), not to files.\n"
            "- `STATUS.md`, `decisions/` and `lessons-learned.md` are frozen history (still searchable — never edit them).\n"
            "- Runbooks, infra docs, scripts and config stay live in this repo: edit and commit them as before.\n\n")


def insert_after_h1(text, block):
    """After the first `# ` heading (and the blank line after it); at the top if there is none."""
    m = re.match(r"(# [^\n]*\n(?:[ \t]*\n)?)", text)
    return (text[:m.end()] + block + "\n" + text[m.end():]) if m else block + "\n" + text


def plan(root: Path, project: str, date: str):
    changes = []
    for rel, block in (("STATUS.md", status_banner(project, date)), ("AGENTS.md", agents_section(project, date))):
        p = root / rel
        if p.exists() and MARK not in p.read_text(encoding="utf-8"):
            changes.append((p, insert_after_h1(p.read_text(encoding="utf-8"), block)))
    if (root / "decisions").is_dir():
        p = root / "decisions" / "README.md"
        old = p.read_text(encoding="utf-8") if p.exists() else "# decisions/\n"
        if MARK not in old:
            changes.append((p, insert_after_h1(old, decisions_banner(project, date))))
    return changes


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("repo")
    ap.add_argument("date")
    ap.add_argument("--project", default="", help="defaults to the repo folder's name")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    root = Path(a.repo).expanduser()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", a.date) or not root.is_dir():
        sys.exit("usage: cutover-repo.py <repo dir> <YYYY-MM-DD> [--apply]")
    project = a.project or root.name
    changes = plan(root, project, a.date)
    for p, new in changes:
        print(("wrote " if a.apply else "would update ") + str(p.relative_to(root)))
        if a.apply:
            p.write_text(new, encoding="utf-8")
    if not changes:
        print("nothing to do (already marked)")
    for rel in ("AGENTS.md", "CLAUDE.md"):
        f = root / rel
        if f.exists():
            n = len(f.read_bytes())
            print(f"{rel}: {n} bytes" + (f" — {100 * n // CODEX_CAP}% of Codex's 32 KiB cap, TRIM IT" if n > 0.8 * CODEX_CAP else ""))
    if not a.apply and changes:
        print("DRY RUN — re-run with --apply, then review the diff and commit in that repo.")


if __name__ == "__main__":
    main()
