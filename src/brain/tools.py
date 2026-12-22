"""get / entity / brief — built on the index. Plain functions (the MCP layer in server.py only wraps them)."""
from __future__ import annotations

import os
import re
import time

from .index import STOPWORDS, Index, coverage, query_terms, split_sections

MAX_FILE_CHARS = 60_000
DEEPER = ("Rules are must/never — never trade one off. Preferences are how the owner likes things done: follow them by default, "
          "and say so when the task needs you to depart from one. "
          "How to go deeper: `search` (any question; kind filter e.g. decision/lesson/runbook/memory/infra; set project), "
          "`get` (open a hit's id, or `<project>:<file>` for a whole file; an `archive:…#seq` hit with before/after = the "
          "conversation around it), `entity` (everything about one box/service). Correct a record with `amend`; a change of "
          "mind is a new record that supersedes. Never assume — search the decisions (incl. declined) before proposing; cite "
          "the ids you relied on.")
PARKED = re.compile(r"^\s*\(?parked\)?[:\s—-]*", re.I)   # a loose end someone put on the back burner
FROZEN_KINDS = {"status", "decision", "lesson", "memory", "memindex"}   # a cut-over project's file-era notes


def parse_id(ref: str):
    """`project:rel[#Lnn]` → (project, rel, line|None)."""
    m = re.fullmatch(r"([^:]+):(.+?)(?:#L(\d+))?", ref.strip())
    if not m:
        raise ValueError("id must look like `project:path/file.md` or `project:path/file.md#L12`")
    return m.group(1), m.group(2), int(m.group(3)) if m.group(3) else None


# v0.25.4: built from the record types (E- events were missed when they arrived in v0.23) — every numbered prefix, plus
# the state form S-<project>
from .records import TYPES as _TYPES  # noqa: E402
RECORD_ID = re.compile(r"^(?:[%s]-\d+|S-[a-z0-9-]+)$" % "".join(sorted(p for t, p in _TYPES.items() if t != "state")))


def record_hit(r: dict) -> dict:
    h = {"id": r["id"], "tier": "record", "type": r["type"], "project": r["project"], "status": r["status"],
         "title": r["title"][:200], "date": r["updated"][:10],
         "snippet": re.sub(r"\s+", " ", (r["because"] and f"because: {r['because']} — " or "") + r["body"])[:400]}
    if (r.get("owner_quote") or "").strip():                   # v0.27.0 (F-0514): is the quoted approval real?
        h["quote"] = r.get("quote_status") or "not checked yet"
    return h


def _hidden(idx, project: str = "", include_private: bool = False) -> set:
    """v0.27.0 (F-0514): private projects whose records must not appear here — every private project except the one being
    worked on, unless the owner asked for include_private."""
    return set() if include_private else set(getattr(idx, "private", set()) or set()) - {project}


def search(idx: Index, recs, query: str, n=5, projects=None, kinds=None, since=None, include_private=False,
           meaning: bool = True) -> list[dict]:
    """Records + docs, merged: a record outranks a doc section that covers the same number of query words (records are the
    current truth; docs often restate them). `kinds` filters docs only; record types match by name too (decision, lesson…)."""
    docs = [h.as_dict() | {"tier": "doc", "_cov": int(h.match.split("/")[0]) if h.match != "all" else 99}
            for h in idx.search(query, n, projects, kinds, since, include_private)]
    rec_types = set(kinds or []) & {"rule", "preference", "decision", "fact", "lesson", "loose_end", "message", "event"}
    recs_hits = [] if (kinds and not rec_types) or since else [
        record_hit(r) | {"_cov": r["coverage"] if r["coverage"] < len(query_terms(query)) else 99}
        for r in recs.search(query, n, projects, include_private, frozenset(idx.private))
        if not rec_types or r["type"] in rec_types]
    # v0.9.0: a cut-over project's STATUS/decisions/lessons/memory files are frozen history — hide the exact files that were
    # imported into records (the record is the truth) and rank its other frozen notes after everything else.
    cut = recs.cut_over_projects() if recs is not None else set()
    imported = {p: recs.imported_files(p) for p in cut}
    kept = []
    for h in docs:
        if h["project"] in cut and h.get("kind") in FROZEN_KINDS:
            if h.get("file") in imported[h["project"]]:
                continue
            h["_frozen"] = 1
            h["note"] = "frozen history (project cut over to the brain) — prefer its records"
        kept.append(h)
    merged = sorted(recs_hits + kept, key=lambda h: (h.get("_frozen", 0), -h["_cov"], 0 if h["tier"] == "record" else 1))
    if meaning and recs is not None and not since and (not kinds or rec_types):
        merged = _fuse_meaning(idx, recs, query, merged, n, projects, rec_types, include_private)
    return [{k: v for k, v in h.items() if k not in ("_cov", "_frozen")} for h in merged[:n]]


def _fuse_meaning(idx, recs, query, keyword, n, projects, rec_types, include_private) -> list[dict]:
    """v0.23.1: records found by MEANING join the keyword ranking by reciprocal rank fusion (rank, not raw score — scores
    aren't comparable across requests: brain/eval). A record both ways rises; a keyword-only doc keeps its place."""
    try:
        from . import dupes as dupes_mod, embed
        if not embed.settings()[0]:
            return keyword
        private = set() if include_private else set(idx.private) - set(projects or [])
        found = dupes_mod.shared(recs).related(query, (projects or [""])[0], private, n=max(n, 8), spread=None,
                                               floor=dupes_mod.SEARCH_FLOOR,
                                               projects=set(projects) if projects else None, types=rec_types or None)
    except Exception:                                              # noqa: BLE001 — a down model leaves keyword search
        return keyword
    if not found:
        return keyword
    K = 10
    score: dict = {}
    pool: dict = {}
    for rank, h in enumerate(keyword):
        score[h["id"]] = score.get(h["id"], 0) + 1 / (K + rank + 1)
        pool[h["id"]] = h
    for rank, (s, r) in enumerate(found):
        score[r["id"]] = score.get(r["id"], 0) + 1 / (K + rank + 1)
        pool.setdefault(r["id"], record_hit(r) | {"_cov": 0})
        pool[r["id"]]["meaning"] = round(s, 2)
    return sorted(pool.values(), key=lambda h: (h.get("_frozen", 0), -score[h["id"]]))


def search_with_archive(idx: Index, recs, data, query: str, n=5, projects=None, kinds=None, since=None,
                        include_private=False, archive_mode="include", role: str = "", meaning: bool = True) -> list[dict]:
    """archive_mode: include (default) = records+docs first, then up to 2 archive hits BELOW them (evidence ranks last);
    only = archive hits only (n of them); exclude = no archive."""
    from . import archive
    out = [] if archive_mode == "only" else search(idx, recs, query, n, projects, kinds, since, include_private, meaning)
    if archive_mode == "exclude" or data is None or not (data / "archive" / "archive.db").exists():
        return out
    con = archive.db(data)
    try:
        project = projects[0] if projects and len(projects) == 1 else None
        # v0.10.2: naming a private project opens ITS archive (a project's own agents search with project=<itself>), the same
        # way records and docs already work; other searches still don't see it unless include_private.
        named_private = bool(project) and any(project == p or project.startswith(p + "-") for p in idx.private)
        hits = archive.hybrid_search(con, query, n if archive_mode == "only" else 2, frozenset(idx.private),
                                     include_private or named_private, project, role=role)
    finally:
        con.close()
    for h in hits:
        private = any(h["project"] == p or h["project"].startswith(p + "-") for p in idx.private)
        viewer = os.environ.get("BRAIN_VIEWER_URL", "").strip().rstrip("/")      # v0.11.0: a setting, not our URL in code
        if viewer:
            h["open_in_viewer"] = f"{viewer}/t/{h['thread']}#m{h['seq']}"
        # v0.24.0 read-repair: an answer that lives only in a conversation should become a record once someone needs it
        h["not_a_record_yet"] = ("if this answered your question and is worth keeping, record it (decision / event / fact / "
                                 f"lesson) citing {h['id']} — the next agent then finds it in one step")
        h["context"] = (f"get('{h['id']}', before=10, after=10{', include_private=true' if private else ''}) for the "
                        "conversation around it")
    return out + hits


ARCHIVE_ID = re.compile(r"^archive:([^#\s]+)#(\d+)$")


def get(idx: Index, ref: str, recs=None, before: int | None = None, after: int | None = None,
        include_private: bool = False) -> dict:
    m = ARCHIVE_ID.match(ref.strip())
    if m:                                                     # v0.9.0: a past-conversation hit → the messages around it
        from . import archive
        data = idx.db_path.parent
        if not (data / "archive" / "archive.db").exists():
            return {"error": "no conversation archive on this brain"}
        con = archive.db(data)
        try:
            return archive.context(con, m.group(1), int(m.group(2)),
                                   archive.CONTEXT_DEFAULT if before is None else before,
                                   archive.CONTEXT_DEFAULT if after is None else after,
                                   frozenset(idx.private), include_private)
        finally:
            con.close()
    if recs is not None and RECORD_ID.match(ref.strip()):
        r = recs.get(ref)
        if r and r["project"] in _hidden(idx, "", include_private):        # v0.27.0: like a private conversation
            return {"error": f"{ref} belongs to the PRIVATE project {r['project']} — open it with include_private=true only "
                             "when the owner asked for that project in this conversation"}
        return {**r, **quote_check(idx, r)} if r else {"error": f"no record {ref}"}
    project, rel, line = parse_id(ref)
    row = idx.file_row(project, rel)
    if not row:
        return {"error": f"no file {project}:{rel} in the brain — search first, then use a hit's id"}
    src, _, kind, _, mtime = row
    text = idx.read(src)
    date = time.strftime("%Y-%m-%d", time.localtime(mtime))
    if line is not None:
        for ln, heading, body in split_sections(text):
            if ln == line:
                return {"id": ref, "kind": kind, "date": date, "heading": heading, "text": body}
        return {"error": f"no section starts at line {line} in {project}:{rel} (the file changed?) — get the whole file"}
    truncated = len(text) > MAX_FILE_CHARS
    return {"id": f"{project}:{rel}", "kind": kind, "date": date, "truncated": truncated, "text": text[:MAX_FILE_CHARS]}


def _inventory_block(text: str, name: str) -> str | None:
    """The `  <name>: {…}` flow-mapping block from fleet-inventory.yaml (no YAML dependency)."""
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if re.match(rf"^\s{{2}}{re.escape(name)}:\s*\{{", ln, re.I):
            block, depth = [], 0
            for l2 in lines[i:]:
                block.append(l2)
                depth += l2.count("{") - l2.count("}")
                if depth <= 0:
                    break
            return "\n".join(block)
    return None


def entity(idx: Index, name: str, include_private=False, recs=None) -> dict:
    """The card for one box / VM / device / service (v0.13.0): how to reach it, what it runs on and hosts, its inventory
    entry, the records ABOUT it (tagged), records and docs that MENTION it, files named after it. Aliases resolve."""
    from .entities import Entities
    ents = Entities.load(idx, recs)
    asked = name.strip().lower()
    name = ents.canonical(asked)
    out: dict = {"name": name, **({"alias_of": f"'{asked}' is an alias of '{name}'"} if name != asked else {})}
    hide = _hidden(idx, "", include_private)
    if recs is not None:
        out["preflight"] = preflight(ents, recs, name, hide)
    card = ents.items.get(name)
    if card:
        if card.get("access"):
            out["access"] = card["access"]
        out["summary"] = ents.hook(name)
        out.update(ents.related(name))
    tagged = []
    if recs is not None:
        tagged = [record_hit(r) for r in ents.tagged(recs, name, limit=60)
                  if r["status"] not in ("superseded", "retired") and r["project"] not in hide][:30]
        out["records"] = tagged
        hist = sorted((r for r in ents.tagged(recs, name, type="event", limit=200)
                       if r["status"] != "superseded" and r["project"] not in hide),
                      key=lambda r: r["title"], reverse=True)          # v0.23.0: what HAPPENED to it, newest first
        if hist:
            out["history"] = [f"{r['id']}: {r['title'][:160]}" for r in hist[:15]]
        words = [name] + [a for a, n in ents.aliases.items() if n == name]
        seen, mentioned = {r["id"] for r in tagged}, []
        for w in words:
            for r in recs.search(w, 12, None, include_private, frozenset(idx.private)):
                if r["id"] in seen or r["status"] in ("superseded", "retired"):
                    continue
                if re.search(rf"(?<![\w-]){re.escape(w)}(?![\w-])", f"{r['title']} {r['body']}".lower()):
                    seen.add(r["id"])
                    mentioned.append(record_hit(r))
        if mentioned:
            out["mentioned_in"] = {"note": "records that MENTION it but aren't tagged with it — may still be about it",
                                   "records": mentioned[:6]}
    from .entities import inventory_file
    inv = inventory_file(idx)
    if inv:
        out["inventory"] = _inventory_block(idx.read(inv[0]), name) or f"(not in the inventory file {inv[1]}:{inv[3]})"
    named = []
    for src, project, kind, rel, mtime in idx.files():
        if kind in ("memindex", "inventory") or (project in idx.private and not include_private):
            continue
        stem = rel.rsplit("/", 1)[-1].lower()
        if re.search(rf"(^|[-_.]){re.escape(name)}([-_.]|$)", stem):
            named.append({"id": f"{project}:{rel}", "kind": kind,
                          "date": time.strftime("%Y-%m-%d", time.localtime(mtime))})
    out["files_named_after_it"] = named[:20]
    out["top_hits"] = [h.as_dict() for h in idx.search(name, n=8, include_private=include_private)]
    if not tagged:
        out["note"] = (f"Nothing is TAGGED '{name}' yet. That doesn't mean it's unknown or unreachable: check mentioned_in, "
                       f"top_hits and `search('{name}')` before concluding anything — then tag what you find (`amend`).")
    out["next"] = "Open the ids with `get`; read before asserting or changing anything about it."
    return out


def make_tagger(idx: Index, recs, settings=None):
    """v0.25.0 (brain D-0226): the write-time tagger Records calls — safe inventory tags for a record's title, unless the
    owner switched automatic fixes off (console → Settings)."""
    from .entities import Entities

    def tagger(type: str, project: str, title: str, entity: str) -> list[str]:
        if settings is not None and settings.get("autofix") == "off":
            return []
        ents = Entities.load(idx, recs)
        return ents.autotags(title, entity, project, ents.safe_for(recs, project))
    return tagger


def entity_check(idx: Index, recs, rec: dict) -> dict:
    """After a record is written/amended: tags nobody else knows (typo?) + entities its text names without tagging them.
    Suggestions only — never changes the record."""
    from .entities import Entities, split_tags
    try:
        ents = Entities.load(idx, recs)
        # a tag counts as known if the inventory has it or ANOTHER record uses it
        others = {t for t in recs.entity_tags()
                  if t in ents.items or t in ents.aliases
                  or any(r["id"] != rec["id"] for r in recs.list(entity=t, limit=2))}
        check = ents.check(rec.get("entity", ""), rec.get("title", ""), others, rec.get("project", ""))
        return {"entity_check": check} if check else {}
    except Exception:                      # a check must never make a successful write look failed
        return {}


def _section(text: str, pattern: str, max_chars: int) -> str | None:
    """First section whose heading matches — the `|` alternatives are tried IN ORDER of preference across the whole
    file (a STATUS with 'Current state' above '⭐ RESUME HERE' must still return the resume anchor)."""
    secs = split_sections(text)
    for alt in pattern.split("|"):
        for _, heading, body in secs:
            if re.search(alt, heading, re.I):
                return (f"## {heading}\n{body}")[:max_chars]
    return None


def _is_private(idx: Index, project: str) -> bool:
    return any(project == p or project.startswith(p + "-") for p in idx.private)


def project_view(idx: Index, recs, name: str) -> dict:
    """What the `project` tool returns: the stored settings + the EFFECTIVE privacy (and where it comes from)."""
    st = recs.project_settings(name)
    by = []
    if st["visibility"] == "private":
        by.append("brain setting")
    if any(name == p or name.startswith(p + "-") for p in getattr(idx, "_manifest_private", set())):
        by.append("legacy hub settings file (mirror manifest)")
    return {"name": st["name"], "description": st["description"], "visibility": "private" if by else "open",
            **({"private_because": by} if by else {}), "embed": st["embed"], "version": st["version"],
            **({"owner_quote": st["owner_quote"]} if st["owner_quote"] else {}), "updated": st.get("updated", "")}


def title_hit(r: dict) -> dict:
    """A compact list entry: enough to recognise and `get` it (v0.7.0 — keeps the brief small)."""
    return {"id": r["id"], "type": r["type"], "status": r["status"], "title": r["title"][:200],
            "date": (r.get("created") or r["updated"])[:10]}                # v0.27.0: when it was made, not last touched


def rule_hit(r: dict) -> dict:
    """Every rule (and preference) goes into the brief IN FULL (v0.8.0, D-0053): short by construction (records.check_rule)."""
    return {"id": r["id"], "project": r["project"], "title": r["title"], "text": r["body"]}


def rule_lines(rows: list[dict]) -> dict[str, list[str]]:
    """v0.26.2 (T-0081 #3): the brief's rules/preferences, compact and still IN FULL — grouped by project, one line each:
    "R-0014: <title> — <text>". The same words as before without the per-rule field names (~6 % of a big brief)."""
    out: dict[str, list[str]] = {}
    for r in rows:
        text = (r.get("body") or "").strip()
        out.setdefault(r["project"], []).append(f"{r['id']}: {r['title']}" + (f" — {text}" if text else ""))
    return out


def general_brief(idx: Index, project: str, recs, known: list[str]) -> dict:
    """v0.24.4: a conversation outside any project (a home-folder or scratch thread, a quick general question) still gets a
    useful brief: the owner's global rules + preferences and the projects with their one-line cards — and, with `about`,
    what's relevant across every open project. Records written from here belong to the project they're about."""
    private = sorted(p for p in known if _is_private(idx, p))
    cards = {}
    if recs is not None:
        cards = {p["name"]: p.get("description") or "" for p in recs.all_project_settings()}
    out: dict = {
        "project": None,
        "mode": (f"general or new — {project!r} has no records yet. If it is the folder you are working in, it is simply new here: record under "
                 f"{project!r} (the first record creates it) and `state` where things stand. If it is NOT (a thread outside "
                 "any project), answer from the records of every open project and file records under the project they're "
                 "ABOUT (from the list) — don't invent other names."
                 if project.strip() else "general — no project given"),
        "projects": [{"name": p, **({"card": cards[p][:160]} if cards.get(p) else {})} for p in known
                     if p not in private and p != "global"],
    }
    if private:
        out["private"] = private
        out["private_note"] = "private projects: only for their own agents, or when the owner asks"
    if recs is not None:
        rules = recs.list(project="global", type="rule", status={"active"}, limit=40)
        prefs = recs.list(project="global", type="preference", status={"active"}, limit=40)
        if rules:
            out["rules"] = rule_lines(rules)
        if prefs:
            out["preferences"] = rule_lines(prefs)
    out["how_to_go_deeper"] = DEEPER
    return out


def brief(idx: Index, project: str, recs=None) -> dict:
    """The computed 'where are we' for one project. Records first (the truth). A project that is CUT OVER (a `cutover` record,
    v0.7.0) gets records only — its STATUS/decisions files are frozen history, still searchable but not repeated here. A project
    not cut over yet also gets the sections from its markdown (STATUS resume anchor, decisions/lessons files)."""
    known = sorted(set(idx.projects()) | ({r["project"] for r in recs.list(limit=10000)} if recs else set())
                   | ({p["name"] for p in recs.all_project_settings()} if recs else set()))
    if project not in known:
        return general_brief(idx, project, recs, known)
    out: dict = {"project": project}
    if recs is not None:                                     # v0.11.0: the project's own settings
        st = recs.project_settings(project)
        out["settings"] = {"visibility": "private" if _is_private(idx, project) else "open", "embed": st["embed"],
                           **({"description": st["description"]} if st["description"] else {})}
        if out["settings"]["visibility"] == "private":
            out["privacy"] = (f"PRIVATE project: other projects' searches never see it. Your own searches must name "
                              f"project='{project}'; opening one of its records or past conversations with `get` needs include_private=true. "
                              "Don't copy its content into other projects.")
    cut = recs.cutover_of(project) if recs is not None else None
    has_notes = any(f[1] == project and (f[3] in ("STATUS.md",) or f[3].startswith("decisions/"))
                    for f in (idx.files(project=project) if hasattr(idx, "files") else []))
    out["mode"] = (f"cut over to the brain on {cut['created'][:10]} ({cut['id']}): records only — write here, its STATUS/"
                   "decisions files are frozen history" if cut else
                   "not cut over yet: keep its files (STATUS.md, decisions/) current too, as its AGENTS.md says" if has_notes else
                   "records only: write decisions, lessons, open items and `state` here")
    if recs is not None:
        hide = _hidden(idx, project)
        proposed = [r for r in recs.list(status={"proposed"}, limit=100) if r["project"] not in hide][:50]
        if proposed:
            out["awaiting_owner"] = {"note": f"PROPOSED items — not approved. Ask {recs.owner}; record the answer with "
                                             "`resolve` (approve needs their quoted words in owner_quote).",
                                     "items": [record_hit(r) for r in proposed]}
        st = recs.get("S-" + re.sub(r"[^a-z0-9-]", "-", project.lower()))
        if st:
            out["thread_state"] = {"text": st["body"][:4000], "updated": st["updated"]}
        for key, typ, status, lim, fmt in (("messages_for_you", "message", {"open"}, 30, record_hit),
                                           ("open_loose_ends", "loose_end", {"open"}, 40, title_hit),
                                           ("decision_records", "decision", {"accepted", "proposed", "declined"}, 10, title_hit),
                                           ("lesson_records", "lesson", {"active"}, 12, title_hit),
                                           ("rules", "rule", {"active"}, 40, None),
                                           ("preferences", "preference", {"active"}, 40, None)):
            rows = recs.list(project=project, type=typ, status=status, limit=lim,
                             order="created" if typ in ("decision", "lesson") else "updated")   # v0.27.0 (F-0514)
            if typ in ("rule", "preference"):
                rows += recs.list(project="global", type=typ, status={"active"}, limit=lim)
            if typ == "loose_end":                    # v0.22.0: parked items fold into one line (they're not today's work)
                parked = [r for r in rows if PARKED.match(r["title"])]
                rows = [r for r in rows if not PARKED.match(r["title"])]
                if parked:
                    out["parked_loose_ends"] = (f"{len(parked)} parked: " + " · ".join(
                        f"{r['id']} {PARKED.sub('', r['title'])[:60]}" for r in parked))
            if rows:
                out[key] = rule_lines(rows) if fmt is None else [fmt(r) for r in rows]
    # v0.13.0: the MAP — one line per entity this project works with (recognition; `entity` = the card)
    if recs is not None:
        from .entities import project_map
        try:
            m = project_map(idx, recs, project)
        except Exception:
            m = None
        if m:
            out["map"] = m
    # project card = its description setting (v0.11.0); else its row in the legacy hub INDEX.md
    if out.get("settings", {}).get("description"):
        out["card"] = out["settings"]["description"]
    else:
        for src, _, _, _, _ in idx.files(kind="index"):
            for ln in idx.read(src).splitlines():
                if ln.startswith(f"| **{project}**"):
                    out["card"] = ln[:1500]
    if not cut:
        status = idx.file_row(project, "STATUS.md")
        if status:
            text = idx.read(status[0])
            out["status_date"] = time.strftime("%Y-%m-%d", time.localtime(status[4]))
            out["where_we_are"] = _section(text, r"resume here|where we are|current state", 6000) or text[:4000]
            loose = _section(text, r"loose ends|open threads|pending|waiting on|next steps", 3000)
            if loose:
                out["loose_ends"] = loose
            age = (time.time() - status[4]) / 86400
            if age > 30:
                out["stale_flag"] = f"STATUS.md untouched for {int(age)} days — ask if it still holds before acting on it"
        mem = idx.file_row(project, "memory/MEMORY.md")
        if mem:
            out["memory_hooks"] = idx.read(mem[0])[:5000]
        decisions = [r for r in idx.files(project=project, kind="decision") if not r[3].endswith("lessons-learned.md")]
        out["recent_decisions"] = []
        for src, _, _, rel, mtime in decisions[:10]:
            first = next((h for _, h, _ in split_sections(idx.read(src)) if h), rel)
            out["recent_decisions"].append({"id": f"{project}:{rel}", "date": time.strftime("%Y-%m-%d", time.localtime(mtime)),
                                            "title": first[:160]})
        lessons = idx.file_row(project, "decisions/lessons-learned.md")
        if lessons:
            bullets = [l for l in idx.read(lessons[0]).splitlines() if l.startswith("- ")]
            out["recent_lessons"] = bullets[-12:]
    out["how_to_go_deeper"] = DEEPER
    return out


def quote_check(idx: Index, rec: dict) -> dict:
    """v0.18.0: is the record's owner_quote really the owner's words? Checked word for word against the archive."""
    q = (rec or {}).get("owner_quote") or ""
    if not q.strip() or getattr(idx, "db_path", None) is None:
        return {}
    from . import quotes
    return {"owner_quote_check": quotes.check_in(idx.db_path.parent, q)}


def preflight(ents, recs, name: str, hidden=frozenset()) -> dict:
    """v0.20.1: read this BEFORE touching a box — how to reach it, its gotchas (lessons tagged with it), the last things done
    to it. (The router miss, F-0095/L-0196: the brain knew the way in; the agent never looked.)"""
    rows = [r for r in ents.tagged(recs, name, limit=200)
            if r["status"] not in ("superseded", "retired") and r["project"] not in hidden]
    card = ents.items.get(name) or {}
    out = {"box": ents.hook(name)}
    if card.get("access"):
        out["reach_it"] = card["access"]
    gotchas = [r for r in rows if r["type"] == "lesson"][:5]
    if gotchas:
        out["gotchas"] = [f"{r['id']}: {r['title']}" for r in gotchas]
    recent = sorted((r for r in rows if r["type"] in ("decision", "fact", "loose_end")), key=lambda r: r["updated"] or "",
                    reverse=True)[:3]
    if recent:
        out["last_done"] = [f"{r['id']} ({(r['updated'] or '')[:10]}): {r['title']}" for r in recent]
    events = sorted((r for r in rows if r["type"] == "event"), key=lambda r: r["title"], reverse=True)[:3]
    if events:                                                   # v0.23.0: "did my router reboot again?" → its recent history
        out["recent_events"] = [f"{r['id']}: {r['title'][:160]}" for r in events]
    return out


# FROZEN (v0.22.2, brain D-0122): generic conversational English + request verbs only — don't grow it to fit one sentence;
# meaning search does the real work.
# v0.22.0: the owner's first request is often spoken ("how do you feel about… a little bit…") — those words matched ad copy
# and course transcripts. The brief's `about` search uses only the request's CONTENT words and keeps only strong matches.
FILLER = set("""feel feeling feelings think thinking thought guess kind sort little bit lot lots pretty really maybe probably
actually basically honestly literally yeah yep yes okay ok right well like still even ever going gonna wanna gotta let lets
alright sure good great nice cool awesome know knowing mean meaning say saying said tell ask asking wondering wonder hey hi
thanks thank please could would might stuff something anything everything one ones go goes went come doing done able
first now currently already soon later today tonight tomorrow morning check look see help figure try quick
real""".split())


def focus(about: str) -> str:
    """The request's content words, in order, once each (filler + stop words dropped)."""
    words = re.findall(r"\w+", (about or "").lower())
    kept = [w for w in words if len(w) > 2 and w not in FILLER and w not in STOPWORDS]
    return " ".join(dict.fromkeys(kept))


def _strong(h: dict, terms: list[str]) -> bool:
    """A hit worth showing in the brief: a doc/record covering at least half the content words (and 2+ of them), or an
    archive hit that matched by meaning or by all of them. Nothing beats noise."""
    need = 1 if len(terms) <= 2 else max(2, -(-len(terms) // 2))       # "why is the nas slow" → one match is enough
    if h.get("tier") == "archive":
        m = str(h.get("match", ""))
        return m.startswith("all") or "meaning" in m
    if h.get("tier") == "doc":
        m = str(h.get("match", ""))
        if m == "all":
            return True
        k = int(m.split("/")[0]) if m.split("/")[0].isdigit() else 0
        return k >= need
    return coverage(terms, f"{h.get('title', '')} {h.get('snippet', '')}") >= need


def for_task(idx: Index, recs, about: str, project: str) -> dict:
    """v0.20.1: the brief's `about` — what's most relevant to the task the owner just asked for, plus a pre-flight card for
    every box the request names. v0.22.0: content words only + a quality floor (an empty list beats a noisy one)."""
    from .entities import Entities
    out: dict = {"about": about.strip()[:300]}
    q = focus(about)
    terms = query_terms(q) if q else []
    by_meaning: list[dict] = []
    if recs is not None:                                           # v0.22.1: records by MEANING first (brain F-0132)
        try:
            from . import dupes as dupes_mod, embed
            if embed.settings()[0]:
                by_meaning = [record_hit(r) | {"match": f"meaning {s:.2f}"}
                              for s, r in dupes_mod.shared(recs).related(about, project, set(idx.private))]
        except Exception as e:                                     # noqa: BLE001 — a down model must not break the brief
            out["meaning_note"] = f"meaning search unavailable ({type(e).__name__})"
    if terms:
        out["searched_for"] = q
        try:
            hits = search_with_archive(idx, recs, idx.db_path.parent, q, 10, None, None, None, False, "include", "",
                                       meaning=False)
            seen = {h["id"] for h in by_meaning}
            # with meaning hits in hand, a keyword-only DOC must contain every content word (that's where the noise was)
            keep = [h for h in hits if h["id"] not in seen and _strong(h, terms)
                    and not (by_meaning and h.get("tier") == "doc" and h.get("match") != "all")]
            out["relevant"] = (by_meaning + keep)[:6]
        except Exception as e:                                     # noqa: BLE001 — the brief must never fail over this
            out["relevant_error"] = str(e)[:200]
            out["relevant"] = by_meaning
    elif by_meaning:
        out["relevant"] = by_meaning
    if not out.get("relevant") and "relevant_error" not in out:
        out["relevant"] = []
        out["relevant_note"] = ("nothing in the brain matched the request strongly — `search` in your own words if the task "
                                "needs history")
    ents = Entities.load(idx, recs)
    boxes = sorted(ents.mentions(about))[:3]
    if boxes:
        out["preflight"] = {b: preflight(ents, recs, b, _hidden(idx, project)) for b in boxes}
    out["note"] = "Read these before acting; open ids with `get`. A box's preflight = how to reach it + its gotchas."
    return out
