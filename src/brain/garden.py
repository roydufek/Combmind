"""The gardener (v0.20.0, brain decision 0003): a nightly look over the records for what has gone off — REPORT ONLY for now
(nothing is changed on its own; after the week of real use we decide which fixes are safe to automate).

  unverified_quotes   records whose owner_quote isn't found word for word in the owner's messages (older than a day, so the
                      archive has caught up) — usually an agent tidied the wording; worth a look
  stale_loose_ends    open loose ends untouched for 30+ days
  duplicates          live records in one project and type with near-identical titles, or (v0.22.0) that MEAN the same
                      (the duplicate check's embeddings) — minus pairs someone marked "not a duplicate" (resolve distinct_from)
                      and inventory rows vs notes about the same machine (complementary by design)
  untagged            facts/lessons that name an inventory box but aren't tagged with it
  stale_states        a project's state ("where we are + next step") not updated for 30+ days
Shown on the console's Health page and, per project, in the session check when attention is "thorough".
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from pathlib import Path


LIVE = {"accepted", "active", "current", "open", "proposed"}
STALE_DAYS = 30
# Calibrated with the write-time check (brain F-0126): true duplicates scored 0.94–0.96; the closest different pair (two hosts' inventory facts vs
# their inventory facts) 0.86 — mark such pairs "not a duplicate" once. Higher than the write-time 0.72: this is a report.
MEANING_THRESHOLD = float(os.environ.get("BRAIN_GARDEN_DUPE_THRESHOLD", "0.85"))
INVENTORY = "fleet-inventory.yaml"


def _meaning_pairs(rows: list[dict], dupes, distinct: set) -> list[dict]:
    """Pairs in one project + type whose text means the same (cosine of the duplicate check's vectors)."""
    from .dupes import CHECKED, text_of
    if dupes is None or not getattr(dupes, "available", False):
        return []
    from .dupes import template_titles
    skip = dupes.no_embed()
    templated = template_titles(rows)
    by: dict = {}
    for r in rows:
        if r["type"] in CHECKED and r["id"] not in templated and \
                not (r["project"] in skip or any(r["project"].startswith(p + "-") for p in skip)):
            by.setdefault((r["project"], r["type"]), []).append(r)
    out = []
    for group in by.values():
        if len(group) < 2:
            continue
        import numpy as np
        vecs = np.asarray(dupes._vectors([text_of(r["title"], r["body"]) for r in group]))
        sims = vecs @ vecs.T
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i], group[j]
                if sims[i, j] < MEANING_THRESHOLD or tuple(sorted((a["id"], b["id"]))) in distinct:
                    continue
                if (INVENTORY in (a.get("source") or "")) != (INVENTORY in (b.get("source") or "")):
                    continue                                   # an inventory row and a note about the same box: by design
                out.append({"a": a["id"], "b": b["id"], "project": a["project"], "title": a["title"][:120],
                            "how": f"meaning {sims[i, j]:.2f}"})
    return out


def run(data: Path, recs, index=None, dupes=None, autofix: bool = False) -> dict:
    data = Path(data)
    now = dt.datetime.now().astimezone()
    day_ago, stale = (now - dt.timedelta(days=1)).isoformat(), (now - dt.timedelta(days=STALE_DAYS)).isoformat()
    rep: dict = {"at": now.isoformat(timespec="seconds")}
    # v0.25.0 (brain D-0226): safe fixes first — deterministic, additive, logged in each record's history, reversible
    fixed = {"tagged": autotag(recs, index) if autofix and index is not None else 0}
    rows = [r for r in recs.list(limit=100000) if r["status"] in LIVE]
    # quotes
    bad, uncovered = [], 0
    arc_path = data / "archive" / "archive.db"
    if arc_path.is_file():
        from . import quotes
        con = sqlite3.connect(f"file:{arc_path}?mode=ro", uri=True, timeout=15)
        try:
            from .queue import confirmed
            for r in rows:
                if not r.get("owner_quote"):
                    continue
                if quotes.console_signed(r["owner_quote"]):           # v0.28.4: approved in the console, signed in
                    if (r.get("quote_status") or "") != "signed in the console":
                        recs.set_quote_status(r["id"], "signed in the console")
                    continue
                ok = quotes.check(con, r["owner_quote"])["verified"]
                status = "verified" if ok else ("not found" if quotes.covers(con, r["created"]) else "not checkable")
                if status != (r.get("quote_status") or ""):             # v0.27.0: shown on every hit (F-0514)
                    recs.set_quote_status(r["id"], status)
                if ok or (r["created"] or "") >= day_ago or confirmed(recs.get(r["id"]) or {}):   # confirmed in the queue
                    continue
                if status == "not checkable":                      # v0.26.3: nothing to check against — never flagged
                    uncovered += 1
                    continue
                bad.append({"id": r["id"], "project": r["project"], "title": r["title"][:120]})
        finally:
            con.close()
    rep["unverified_quotes"] = bad
    rep["quotes_not_checkable"] = uncovered                   # said where/when the archive has none of the owner's words
    rep["stale_loose_ends"] = [{"id": r["id"], "project": r["project"], "title": r["title"][:120], "since": r["updated"][:10]}
                               for r in rows if r["type"] == "loose_end" and r["status"] == "open" and (r["updated"] or "") < stale]
    distinct = recs.distinct_pairs() if hasattr(recs, "distinct_pairs") else set()
    dups, by = [], {}
    for r in rows:
        if r["type"] in ("state", "message"):
            continue
        by.setdefault((r["project"], r["type"]), []).append(r)
    for group in by.values():
        # v0.20.6: words that recur across many titles in this project+type (a template like "Session roundup … rolled out of
        # STATUS at compaction prep") don't count; neither do numbers/dates. Two titles must share real, distinctive words.
        import re as _re
        words = {r["id"]: {w for w in _re.findall(r"[a-z]+", r["title"].lower()) if len(w) > 2} for r in group}
        df: dict = {}
        for ws in words.values():
            for w in ws:
                df[w] = df.get(w, 0) + 1
        common = {w for w, n in df.items() if n >= max(3, len(group) // 10)}
        core = {i: ws - common for i, ws in words.items()}
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                x, y = core[a["id"]], core[b["id"]]
                if len(x) >= 3 and len(y) >= 3 and len(x & y) / len(x | y) >= 0.6 \
                        and tuple(sorted((a["id"], b["id"]))) not in distinct:
                    dups.append({"a": a["id"], "b": b["id"], "project": a["project"], "title": a["title"][:120],
                                 "how": "same words"})
    try:
        seen = {tuple(sorted((d["a"], d["b"]))) for d in dups}
        dups += [d for d in _meaning_pairs(rows, dupes, distinct) if tuple(sorted((d["a"], d["b"]))) not in seen]
    except Exception as e:                                         # noqa: BLE001 — a down model must not stop the report
        rep["duplicates_note"] = f"meaning check skipped: {type(e).__name__}"
    rep["duplicates"] = dups[:50]
    untagged = []
    if index is not None:
        try:
            from .entities import Entities
            ents = Entities.load(index, recs)
            for r in rows:
                if r["type"] in ("fact", "lesson", "event") and not r["entity"]:
                    names = ents.mentions(r["title"])
                    if names:
                        untagged.append({"id": r["id"], "project": r["project"], "suggest": ", ".join(sorted(names))[:80]})
        except Exception:                                          # noqa: BLE001 — no inventory = nothing to suggest
            pass
    rep["untagged"] = untagged[:100]
    rep["stale_states"] = [{"id": r["id"], "project": r["project"], "since": r["updated"][:10]}
                           for r in rows if r["type"] == "state" and (r["updated"] or "") < stale]
    rep["briefs"] = brief_sizes(index, recs) if index is not None else {}     # v0.26.2 (T-0081 #3)
    rep["counts"] = {k: len(v) for k, v in rep.items() if isinstance(v, list)}
    rep["fixed"] = fixed
    # v0.25.1: a trend, not a pile — the last 30 runs (fixed automatically, and what the report found)
    prev = report(data).get("history", [])
    rep["history"] = ([{"at": rep["at"], "fixed": sum(fixed.values()), "counts": rep["counts"]}] + prev)[:30]
    tmp = data / "garden.json.tmp"
    tmp.write_text(json.dumps(rep, indent=1), encoding="utf-8")
    tmp.replace(data / "garden.json")
    return rep


def autotag(recs, index) -> int:
    """v0.25.0: add the SAFE tags (inventory names a record's title gives — Entities.autotags) to every live record that lacks
    them. One amend per record, actor `gardener`, so the history says what was added and it can be undone."""
    from .entities import Entities
    from .records import AUTO_TAG_TYPES
    try:
        ents = Entities.load(index, recs)
    except Exception:                                              # noqa: BLE001 — no inventory = nothing safe to add
        return 0
    n, safe = 0, {}
    for r in recs.list(limit=100000):
        if r["type"] not in AUTO_TAG_TYPES or r["status"] not in LIVE:
            continue
        if r["project"] not in safe:
            safe[r["project"]] = ents.safe_for(recs, r["project"])
        add = ents.autotags(r["title"], r["entity"], r["project"], safe[r["project"]])
        if not add:
            continue
        try:
            recs.amend(r["id"], "automatic: tagged the inventory entities its title names (" + ", ".join(add) + ")",
                       entity=", ".join([e for e in [r["entity"]] if e] + add), actor="gardener")
            n += 1
        except Exception:                                          # noqa: BLE001 — one odd record never stops the pass
            continue
    return n


BRIEF_BUDGET_KB = 48          # a brief above this (~12k tokens, read at the start of EVERY session) gets a Needs-you item (v0.26.2: 32; v0.28.2: 48, D-0469)


def brief_budget() -> int:
    """Bytes; BRAIN_BRIEF_BUDGET_KB overrides it (0 = never nudge)."""
    try:
        return int(float(os.environ.get("BRAIN_BRIEF_BUDGET_KB", BRIEF_BUDGET_KB)) * 1024)
    except ValueError:
        return BRIEF_BUDGET_KB * 1024


def brief_sizes(index, recs) -> dict:
    """{project: {"bytes", "parts": {section: bytes} (the 4 biggest), "rules": n own, "global_rules": n}} for every project."""
    from . import tools
    out = {}
    names = set(index.projects()) | {p["name"] for p in recs.all_project_settings()}
    for p in sorted(n for n in names if n and n != "global"):
        try:
            b = tools.brief(index, p, recs)
        except Exception:                                          # noqa: BLE001 — one odd project never stops the pass
            continue
        if not isinstance(b, dict) or "error" in b:
            continue
        parts = sorted(((k, len(json.dumps(v, ensure_ascii=False))) for k, v in b.items()), key=lambda x: -x[1])[:4]
        rules = b.get("rules") or {}
        out[p] = {"bytes": len(json.dumps(b, ensure_ascii=False)), "parts": dict(parts),
                  "rules": len(rules.get(p, [])) if isinstance(rules, dict) else 0,
                  "global_rules": len(rules.get("global", [])) if isinstance(rules, dict) else 0}
    return out


def report(data: Path) -> dict:
    try:
        return json.loads((Path(data) / "garden.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def for_project(data: Path, project: str) -> dict:
    r = report(data)
    out = {k: [x for x in r.get(k, []) if x.get("project") == project]
           for k in ("unverified_quotes", "stale_loose_ends", "duplicates", "untagged", "stale_states")}
    return {k: v for k, v in out.items() if v}
