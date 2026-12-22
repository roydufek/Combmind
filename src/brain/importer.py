"""Importers (brain v2.2, decision 0002): turn one project's markdown brain into records — at that project's CUTOVER.

    python -m brain.importer --project myproject            DRY RUN: what would be created (counts + samples)
    python -m brain.importer --project myproject --apply    write the records (idempotent: a source already imported is skipped)

Reads the brain's own mirror (`sources*/manifest.json`), never another machine. Every record keeps `source` = `project:path#Lnn` (provenance
and re-run safety). After a project is applied its markdown is FROZEN (the owner decides when): new items go to records only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path

from .index import Index, split_sections
from .records import RULE_TEXT_MAX, RULE_TITLE_MAX, RecordError, Records

DATE = re.compile(r"(20\d\d-\d\d-\d\d)")
BOX = re.compile(r"^\s{2}([a-z0-9][a-z0-9-]*):\s*\{", re.M)
OPEN_HEAD = re.compile(r"open|loose ends|pending|waiting|todo|to do", re.I)
PARKED_HEAD = re.compile(r"parked|back-?burner|someday|later", re.I)
# v0.22.0/v0.22.2: a STATUS "open" bullet is often not a task (a log of work done, a fact). The import keeps every bullet as
# a loose end (nothing lost) and the cutover's triage step decides with the owner (skill §4) — no guessing from wording.


def fp(text: str) -> str:
    """Content fingerprint for bullet-derived records (lessons, loose ends): line numbers shift when a file is edited, so
    they can't be the re-run key; the bullet's own (whitespace-normalised) text can."""
    import hashlib
    return hashlib.sha1(re.sub(r"\s+", " ", text).strip().encode()).hexdigest()[:10]


def plain(s: str) -> str:
    """Markdown → a plain one-line title."""
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"\*\*([^*]*)\*\*|__([^_]*)__", lambda m: m.group(1) or m.group(2) or "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"^[#>\-*+\s]+|[*_]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def short_title(s: str, n=140) -> str:
    t = plain(s.splitlines()[0] if s else "")
    m = re.match(r"(.{20,}?[.!?])\s", t + " ")                     # first SENTENCE (not a colon/dash cut) if long enough
    t = (m.group(1) if m and len(m.group(1)) <= n else t).rstrip(" —–-:")
    return (t[:n - 1] + "…") if len(t) > n else t


def bullets(text: str, start_line: int = 1):
    """Top-level bullets — `- ` / `* ` / `+ ` and numbered `1. ` / `1) ` (v0.24.10: a real STATUS numbered its six
    open items and the import dropped every one) — with their indented continuation lines → [(line_no, text)]."""
    out, cur, ln0 = [], None, 0
    for i, ln in enumerate(text.splitlines()):
        m = re.match(r"^(?:[-*+]|\d{1,3}[.)]) (?=\S)", ln)
        if m:
            if cur:
                out.append((ln0, "\n".join(cur)))
            cur, ln0 = [ln[m.end():]], start_line + i
        elif cur is not None and (ln.startswith("  ") or ln.startswith("\t")) and ln.strip():
            cur.append(ln.strip())
        elif cur is not None and not ln.strip():
            continue
        elif cur is not None:
            out.append((ln0, "\n".join(cur)))
            cur = None
    if cur:
        out.append((ln0, "\n".join(cur)))
    return out


def frontmatter(text: str) -> dict:
    m = re.match(r"^---\n(.*?)\n---\n?", text, re.S)
    fm = {}
    if m:
        for k in ("name", "description", "type"):
            mm = re.search(rf"^\s*{k}:\s*(.+)$", m.group(1), re.M)
            if mm:
                fm[k] = mm.group(1).strip().strip("\"'")
        fm["body"] = text[m.end():].strip()
    else:
        fm["body"] = text.strip()
    return fm


def decision_from(text: str, project: str, rel: str) -> dict:
    secs = split_sections(text)
    title = plain(next((h for _, h, _ in secs if h), rel)).split(" › ")[0][:200]
    # Strict on purpose: accepted decisions often MENTION a declined proposal ("declined again …"). Declined only when the
    # title says so or a `Status: declined` line sits at the top; superseded only via our uppercase SUPERSEDED marker.
    if re.search(r"SUPERSEDED", title + "\n" + text[:600]):
        status = "superseded"
    elif (re.search(r"\b(declined|rejected|won'?t do|not doing)\b", title, re.I)
          or re.search(r"^\W*status\W*:\s*\**\s*declined", text[:600], re.I | re.M)):
        status = "declined"
    else:
        status = "accepted"
    because = ""
    for _, h, b in secs:
        if re.search(r"\bwhy\b|because|reason|rationale|the decision|decided", h, re.I) and b.strip():
            because = b.strip().split("\n\n")[0]
            break
    if not because:
        because = next((b.strip().split("\n\n")[0] for _, h, b in secs if b.strip()), "") or "(see the source doc)"
    d = DATE.search(rel) or DATE.search(text[:400])
    body = text.strip()
    body = (body[:2500] + "\n…") if len(body) > 2500 else body
    return {"type": "decision", "project": project, "title": title, "because": plain(because)[:800], "status": status,
            "body": f"{body}\n\nFull text: `{project}:{rel}`", "source": f"{project}:{rel}",
            "created": f"{d.group(1)}T00:00:00" if d else ""}


def plan(idx: Index, project: str, hub: str | None = None, fleet_owner: str | None = None) -> list[dict]:
    # v0.11.0: owner-specific names are settings — the legacy hub project (inbox notes) and the project that owns the fleet
    # inventory. Unset = those two imports are skipped.
    hub = hub if hub is not None else os.environ.get("BRAIN_HUB_PROJECT", "")
    fleet_owner = fleet_owner if fleet_owner is not None else os.environ.get("BRAIN_FLEET_PROJECT", "")
    man = idx.manifest()
    files = [f for f in man.get("files", []) if f["project"] == project]
    read = lambda f: idx.read(f["src"])
    mdate = lambda f: time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(f["mtime"]))
    out: list[dict] = []
    boxes: list[str] = []
    inv = next((f for f in man.get("files", []) if f["kind"] == "inventory"), None)
    from .entities import Entities, _parse, norm_tags
    ents = Entities(_parse(read(inv)) if inv else {})
    if inv:
        boxes = BOX.findall(read(inv))
    # memories → rules (feedback/user) / facts (project/reference)
    for f in files:
        if f["kind"] != "memory":
            continue
        fm = frontmatter(read(f))
        # feedback/user memories are rules; so is any memory whose description carries a hard never/always (⛔ NEVER …)
        hard = re.search(r"⛔|\bNEVER\b|\bALWAYS\b", fm.get("description", ""))
        kind = "rule" if fm.get("type") in ("feedback", "user") or hard else "fact"
        name = fm.get("name") or Path(f["rel"]).stem
        # v0.13.0: the memory's own name (router-profile → router, aliases too) + every entity its description names
        names = sorted(set(boxes) | set(ents.aliases), key=len, reverse=True)
        first = next((ents.canonical(b) for b in names if name == b or name.startswith(b + "-")), "")
        entity = norm_tags(", ".join([first] + sorted(ents.mentions(fm.get("description", "")) - {first})))
        it = {"type": kind, "project": project, "title": short_title(fm.get("description") or name, 200),
              "body": fm["body"], "entity": entity, "source": f"{project}:{f['rel']}", "created": mdate(f)}
        if kind == "rule" and (len(it["title"]) > RULE_TITLE_MAX or len(it["body"].strip()) > RULE_TEXT_MAX):
            it["needs_review"] = True                    # v0.8.0: rules are short — a long one needs an approved short version
        out.append(it)
    for f in files:
        rel, text = f["rel"], None
        if f["kind"] == "decision" and rel.startswith("decisions/") and not rel.endswith(("lessons-learned.md", "README.md")):
            out.append(decision_from(read(f), project, rel))
        elif f["kind"] == "lesson":
            text = read(f)
            for ln, b in bullets(text):
                out.append({"type": "lesson", "project": project, "title": short_title(b), "body": b,
                            "source": f"{project}:{rel}#{fp(b)}", "created": mdate(f)})
        elif f["kind"] == "status" and rel == "STATUS.md":
            text = read(f)
            for ln, h, body in split_sections(text):
                if "resume here" in h.lower():
                    out.append({"type": "state", "project": project, "body": f"## {h}\n{body}"[:6000],
                                "source": f"{project}:{rel}#L{ln}", "created": mdate(f)})
                elif OPEN_HEAD.search(h) or PARKED_HEAD.search(h):
                    parked = bool(PARKED_HEAD.search(h))
                    for bl, b in bullets(body, ln + 1):
                        done = "✅" in b[:40] or re.match(r"\W*(done|closed|resolved)\b", b, re.I)
                        out.append({"type": "loose_end", "project": project, "status": "resolved" if done else "",
                                    "title": ("(parked) " if parked else "") + short_title(b), "body": b,
                                    "source": f"{project}:{rel}#{fp(b)}", "created": mdate(f),
                                    "triage": "done" if done else "review"})
    # hub inbox notes queued FOR this project → messages
    for f in man.get("files", []):
        if f["project"] == hub and f["rel"].startswith(f"inbox/{project}/") and not f["rel"].endswith("README.md"):
            text = read(f)
            title = plain(next((h for _, h, _ in split_sections(text) if h), Path(f["rel"]).stem)).split(" › ")[0]
            out.append({"type": "message", "project": project, "title": title[:200], "body": text[:6000],
                        "source": f"{hub}:{f['rel']}", "created": mdate(f)})
    # fleet inventory → one fact per box (owned by BRAIN_FLEET_PROJECT)
    if inv and project == fleet_owner:
        text = read(inv)
        from .tools import _inventory_block
        for b in boxes:
            block = _inventory_block(text, b) or ""
            role = re.search(r'role:\s*"?([^"}\n]+)', block)
            out.append({"type": "fact", "project": project, "entity": b,
                        "title": f"{b}: {role.group(1).strip() if role else 'fleet inventory entry'}"[:200],
                        "body": block, "source": f"{hub}:shared/fleet-inventory.yaml#{b}", "created": mdate(inv)})
    return out


def review_template(items: list[dict], have: set[str] = frozenset()) -> dict:
    """The rules review (v0.8.0, D-0053): every imported rule too long to be a rule, with its original text, and empty `title` /
    `text` for the short version to be drafted (then approved by the owner). `detail` = the record type that keeps the original
    word for word (fact or lesson); `{detail}` in `text` becomes its id (else ' Detail: <id>.' is appended)."""
    return {it["source"]: {"original_title": it["title"], "original_text": it["body"], "title": "", "text": "", "detail": "fact"}
            for it in items if it.get("needs_review") and it["source"] not in have}


def apply(recs: Records, items: list[dict], actor: str = "importer", review: dict | None = None) -> dict:
    done, skipped, review, kept = {}, 0, review or {}, []
    with recs._con() as con:
        have = {r[0] for r in con.execute("SELECT source FROM records WHERE source != ''")}
    # all-or-nothing: refuse BEFORE writing anything while a long rule has no approved short version
    missing = [s for s, e in review_template(items, have).items() if not (review.get(s, {}).get("title") and
                                                                           review.get(s, {}).get("text"))]
    if missing:
        raise RecordError(f"{len(missing)} imported rule(s) are too long to be rules (limit: title {RULE_TITLE_MAX}, text "
                          f"{RULE_TEXT_MAX}) and have no approved short version yet: {missing}. Draft them in the rules review "
                          "(`brain.cutover --review-template`), get the owner's OK, then apply with --review.")
    for it in items:
        if it.get("needs_review") and it["source"] not in have:
            rv = review[it["source"]]
            d = recs.record(rv.get("detail", "fact") if rv.get("detail") in ("fact", "lesson") else "fact", it["project"],
                            f"Detail of the rule '{rv['title'][:150]}' (imported word for word)",
                            f"# {it['title']}\n\n{it['body']}", entity=it.get("entity", ""), actor=actor,
                            source=it["source"] + "#detail", created=it.get("created", ""))
            text = rv["text"].replace("{detail}", d["id"]) if "{detail}" in rv["text"] else f"{rv['text'].rstrip()} Detail: {d['id']}."
            recs.record("rule", it["project"], rv["title"], text, entity=it.get("entity", ""), actor=actor,
                        source=it["source"], created=it.get("created", ""))
            done["rule"] = done.get("rule", 0) + 1
            done[d["type"]] = done.get(d["type"], 0) + 1
            continue
    for it in items:
        if it.get("needs_review"):
            if it["source"] in have:
                skipped += 1
            continue
        if it["type"] == "state":
            # v0.25.4: never replace a live, NEWER state with STATUS.md's old "RESUME HERE" (seen 12-17: a re-run of
            # the cutover put its 12-08 note back). Import it only when the project has no state yet, or its state is
            # older than STATUS.md (both are local times; compared to the second).
            cur = recs.get("S-" + re.sub(r"[^a-z0-9-]", "-", it["project"].strip().lower()))
            if cur and (not it.get("created") or (cur["updated"] or "")[:19] >= it["created"][:19]):
                kept.append(it["project"])
                continue
            recs.state(it["project"], it["body"], actor=actor)
            done["state"] = done.get("state", 0) + 1
            continue
        if it["source"] in have:
            skipped += 1
            continue
        recs.record(it["type"], it["project"], it["title"], it.get("body", ""), it.get("because", ""), "", it.get("entity", ""),
                    "", False, it.get("status", ""), actor=actor, source=it["source"], created=it.get("created", ""))
        done[it["type"]] = done.get(it["type"], 0) + 1
    out = {"created": done, "skipped_already_imported": skipped}
    if kept:
        out["state"] = "state kept (newer): " + ", ".join(f"S-{p}" for p in kept)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--samples", type=int, default=3)
    a = ap.parse_args()
    data = Path(os.environ.get("BRAIN_DATA", "/data"))
    idx = Index(data / "brain.db", data / "sources")
    items = plan(idx, a.project)
    counts = {}
    for it in items:
        counts[it["type"]] = counts.get(it["type"], 0) + 1
    print(f"{a.project}: {len(items)} items → {counts}")
    for t in counts:
        for it in [x for x in items if x["type"] == t][:a.samples]:
            extra = f" [{it['status']}]" if it.get("status") else ""
            extra += f" entity={it['entity']}" if it.get("entity") else ""
            print(f"  {t:<9} {it.get('title', '(state)')[:110]}{extra}  ← {it['source']}")
    if a.apply:
        print(json.dumps(apply(Records(data / "records.db", data / "dump"), items)))
    else:
        print("DRY RUN — nothing written. Re-run with --apply.")


if __name__ == "__main__":
    main()
