"""Cut a project over to the brain (v0.8.0, brain D-0052/D-0053). Runs INSIDE the brain container (it reads the mirror + writes
records); the repo side (frozen banners, the AGENTS.md "MOVED" section) is `tools/cutover-repo.py` on the host, and the human
steps (cold-start test, T3 project, scheduled tasks) are the `cutover` skill's checklist.

    python -m brain.cutover --project myproject                       DRY RUN: import plan + bloat report (nothing written)
    python -m brain.cutover --project myproject --review-template     the rules review to draft (JSON on stdout)
    python -m brain.cutover --project myproject --apply --date 2026-12-20 --review - [--quote "…"] < review.json
                                                                       import (idempotent) + cutover marker + the new brief's size
    python -m brain.cutover --project myproject --undo --reason "…" --quote "…"     back to files + records (records stay)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from . import importer, tools
from .index import Index
from .records import RULE_TEXT_MAX, RULE_TITLE_MAX, RecordError, Records

CODEX_AGENTS_CAP = 32 * 1024          # Codex's default project_doc_max_bytes: AGENTS.md chain beyond it is silently dropped


def _size(idx: Index, project: str, rel: str) -> int | None:
    row = idx.file_row(project, rel)
    return len(idx.read(row[0]).encode()) if row else None


def report(idx: Index, recs: Records, project: str) -> dict:
    """What a cutover would do, and what is too big to carry over as-is."""
    items = importer.plan(idx, project)
    with recs._con() as con:
        have = {r[0] for r in con.execute("SELECT source FROM records WHERE source != ''")}
    counts: dict = {}
    for it in items:
        key = it["type"] + (" (already imported)" if it.get("source") in have else "")
        counts[key] = counts.get(key, 0) + 1
    review = importer.review_template(items, have)
    agents = _size(idx, project, "AGENTS.md") or 0
    claude = _size(idx, project, "CLAUDE.md") or 0
    status = _size(idx, project, "STATUS.md")
    cut = recs.cutover_of(project)
    out = {
        "project": project,
        "already_cut_over": f"{cut['id']} on {cut['created'][:10]}" if cut else None,
        "import_plan": counts,
        "rules_needing_review": [{"source": s, "title_chars": len(e["original_title"]), "text_chars": len(e["original_text"])}
                                 for s, e in review.items()],
        "limits": {"rule_title": RULE_TITLE_MAX, "rule_text": RULE_TEXT_MAX},
        "status_md_bytes": status,
        "agents_md_bytes": agents, "claude_md_bytes": claude,
        "codex_cap_note": (f"AGENTS.md is {agents} bytes = {100 * agents // CODEX_AGENTS_CAP}% of Codex's default 32 KiB cap "
                           "(the project file is the first thing Codex drops)") if agents else "no AGENTS.md",
    }
    like = _like_global(recs, [it for it in items if it["type"] in ("rule", "preference") and it.get("source") not in have])
    if like:                     # v0.24.6: a project rule that only repeats a global one is noise in every brief (skill §3)
        out["rules_like_global"] = like
    tri = [it for it in items if it.get("triage") and it.get("source") not in have and it.get("triage") != "done"]
    if tri:                                   # v0.22.0: STATUS bullets become loose ends — most need a human look (skill §4)
        out["status_loose_ends_to_triage"] = {
            "count": len(tri),
            "note": "every open/parked STATUS bullet is imported as a loose end; after --apply, triage them WITH the owner "
                    "(cutover skill §4: a real task stays; a log of work done, a fact, or something done/moot → resolve)",
            "items": [it["title"][:120] for it in tri][:80]}
    lost = idx.memories_left_behind(imported=have).get(project)
    if lost:                                  # v0.26.6 (T-0081 #1, L-0422): copy them BEFORE the dry run is trusted
        out["memories_left_behind"] = {**lost, "note": "these agent memories exist only on the machine the project moved "
                                       "from, so they are NOT in this plan — copy that machine's memory folder for the project "
                                       "to this one first (cutover skill §2), wait for the next mirror run, then run the plan again"}
    if agents > 0.8 * CODEX_AGENTS_CAP:
        out["warning"] = "AGENTS.md is over 80% of Codex's cap — trim it in the same cutover"
    return out


def _like_global(recs: Records, items: list[dict]) -> list[dict]:
    """Imported rules/preferences that MEAN what a global rule or preference already says — a hint for the rules review."""
    try:
        from . import dupes, embed
        if not embed.settings()[0] or not items:
            return []
        dc = dupes.shared(recs)
        out = []
        for it in items:
            # 0.65, not the brief's 0.55: on one project's real memories 0.55–0.62 were related-but-different rules
            # (the review step's READING caught the real repeats) — a hint must be strong to be worth reading
            hit = dc.related(dupes.text_of(it["title"], it.get("body") or ""), "global", n=1, spread=None, floor=0.65,
                             projects={"global"}, types={"rule", "preference"})
            if hit:
                out.append({"source": it["source"], "title": it["title"][:120], "like": hit[0][1]["id"],
                            "like_title": hit[0][1]["title"][:120], "similarity": round(hit[0][0], 2)})
        return out
    except Exception:                                            # noqa: BLE001 — a hint, never a blocker
        return []


def apply(idx: Index, recs: Records, project: str, date: str, review: dict, quote: str = "", note: str = "") -> dict:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise RecordError("--date YYYY-MM-DD is required (the day the project's files freeze)")
    imported = importer.apply(recs, importer.plan(idx, project), actor="cutover", review=review)
    marker = recs.mark_cutover(project, date, note=note or f"cut over with brain.cutover on {date}", owner_quote=quote)
    b = tools.brief(idx, project, recs)
    return {"imported": imported, "cutover": marker["id"], "brief_bytes": len(json.dumps(b)), "mode": b["mode"]}


def template(idx: Index, recs: Records, project: str) -> dict:
    """The rules review to draft: every imported rule too long to be a rule, not imported yet."""
    items = importer.plan(idx, project)
    with recs._con() as con:
        have = {r[0] for r in con.execute("SELECT source FROM records WHERE source != ''")}
    return importer.review_template(items, have)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", required=True)
    ap.add_argument("--review-template", action="store_true", help="print the rules review to draft (JSON)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--date", default="", help="the cutover date (YYYY-MM-DD)")
    ap.add_argument("--review", default="", help="the approved rules review: a JSON file, or - for stdin")
    ap.add_argument("--quote", default="", help="the owner's words approving the cutover (or its undo)")
    ap.add_argument("--undo", action="store_true", help="retire the cutover marker: the brief goes back to files + records")
    ap.add_argument("--reason", default="", help="why the cutover is undone")
    a = ap.parse_args()
    data = Path(os.environ.get("BRAIN_DATA", "/data"))
    owner = os.environ.get("BRAIN_OWNER_NAME", "").strip() or "the owner"
    idx = Index(data / "brain.db", data / "sources")
    recs = Records(data / "records.db", data / "dump", owner)
    try:
        if a.undo:
            print(json.dumps(recs.retire_cutover(a.project, a.reason or "undone with brain.cutover --undo", a.quote),
                             indent=1, ensure_ascii=False))
        elif a.review_template:
            print(json.dumps(template(idx, recs, a.project), indent=1, ensure_ascii=False))
        elif a.apply:
            review = json.load(sys.stdin if a.review == "-" else open(a.review)) if a.review else {}
            print(json.dumps(apply(idx, recs, a.project, a.date, review, a.quote), indent=1, ensure_ascii=False))
        else:
            print(json.dumps(report(idx, recs, a.project), indent=1, ensure_ascii=False))
            print("DRY RUN — nothing written.", file=sys.stderr)
    except RecordError as e:
        print(json.dumps({"error": str(e)}, indent=1), file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
