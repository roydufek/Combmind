"""The console's JSON API (v0.14.0, brain D-0064): records you can browse and edit, preferences, settings, health.

Everything here runs for a SIGNED-IN owner (viewer.py checks the session + CSRF before calling in). What the owner does here
is the owner's own act — so approvals, preferences and opening up a private project need no quoted words: the record notes
"by <owner> in the console" as its owner_quote and `console:<username>` as the actor.
"""
from __future__ import annotations

import json
import os
import re

from .records import TYPES, RecordError

EDITABLE = ("title", "body", "because", "revisit_if", "entity")


def _owner_words(owner: str, user: dict, what: str) -> str:
    return f"{what} — by {owner} in the console (signed in as {user['username']})"


def list_records(recs, q: dict, index=None) -> dict:
    """Filter: type, project, status, entity, text; newest first; paged. v0.28.1: an inventory entity also lists the records
    tagged with its aliases (the inventory count links here; a renamed box's old records keep the old tag)."""
    limit = max(1, min(int(q.get("limit") or 50), 200))
    offset = max(0, int(q.get("offset") or 0))
    text = (q.get("q") or "").strip()
    if text:
        rows = recs.search(text, 200, [q["project"]] if q.get("project") else None, True, frozenset())
    else:
        filters = dict(project=q.get("project") or None, type=q.get("type") or None,
                       status={q["status"]} if q.get("status") else None)
        ents = None
        if q.get("entity") and index is not None:
            from .entities import Entities
            ents = Entities.load(index, recs)
        if ents is not None:
            rows = ents.tagged(recs, ents.canonical(q["entity"]), limit=5000, **filters)
        else:
            rows = recs.list(entity=q.get("entity") or None, limit=5000, **filters)
    if text:
        rows = [r for r in rows if (not q.get("type") or r["type"] == q["type"]) and
                (not q.get("status") or r["status"] == q["status"])]
    total = len(rows)
    page = rows[offset:offset + limit]
    keep = ("id", "type", "project", "status", "title", "entity", "updated", "owner_quote")
    return {"total": total, "offset": offset,
            "records": [{**{k: r.get(k, "") for k in keep}, "snippet": re.sub(r"\s+", " ", r.get("body") or "")[:240]}
                        for r in page]}


def facets(recs) -> dict:
    rows = recs.list(limit=100000)
    count = lambda key: sorted({r[key] for r in rows if r[key]})
    return {"types": sorted(t for t in TYPES), "projects": count("project"), "statuses": count("status"),
            "entities": sorted(recs.entity_tags())}


def amend(recs, rid: str, body: dict, user: dict) -> dict:
    changes = {k: str(body.get(k, "")) for k in EDITABLE if k in body}
    reason = (body.get("reason") or "").strip() or "edited by the owner in the console"
    return recs.amend(rid, reason, **changes, actor=f"console:{user['username']}")


def resolve(recs, rid: str, body: dict, user: dict, owner: str) -> dict:
    outcome = (body.get("outcome") or "").strip()
    quote = _owner_words(owner, user, f"{outcome} {rid}") if outcome.lower() in ("approve", "approved", "decline",
                                                                                "declined") else ""
    return recs.resolve(rid, outcome, quote, (body.get("superseded_by") or "").strip(), actor=f"console:{user['username']}")


def create(recs, body: dict, user: dict, owner: str) -> dict:
    typ = (body.get("type") or "").strip()
    if typ not in ("preference", "rule", "decision", "fact", "lesson", "loose_end", "event"):
        raise RecordError("the console creates preferences, rules, decisions, facts, lessons, events and loose ends")
    return recs.record(typ, (body.get("project") or "global").strip(), str(body.get("title", "")), str(body.get("body", "")),
                       str(body.get("because", "")), str(body.get("revisit_if", "")), str(body.get("entity", "")),
                       _owner_words(owner, user, "written"), True, (body.get("status") or "").strip(),
                       actor=f"console:{user['username']}")


def projects(recs, index) -> list[dict]:
    from .tools import _is_private
    names = sorted(set(index.projects()) | {r["project"] for r in recs.list(limit=100000)} |
                   {p["name"] for p in recs.all_project_settings()})
    out = []
    for n in names:
        if n == "global":
            continue
        st = recs.project_settings(n)
        out.append({"name": n, "description": st["description"], "visibility": "private" if _is_private(index, n) else "open",
                    "visibility_setting": st["visibility"], "embed": st["embed"], "version": st["version"],
                    "legacy_private": n in getattr(index, "_manifest_private", set())})
    return out


def set_project(recs, name: str, body: dict, user: dict, owner: str) -> dict:
    e = body.get("embed")
    return recs.set_project(name, body.get("description"), body.get("visibility") or None,
                            None if e is None else bool(e), _owner_words(owner, user, "project setting changed"),
                            actor=f"console:{user['username']}")


def inventory(index, recs) -> dict:
    from .entities import Entities
    ents = Entities.load(index, recs)
    counts = {}
    for t in recs.entity_tags():
        counts[t] = len(recs.list(entity=t, limit=1000))
    rows = [{"name": n, "section": c.get("section"), "kind": c.get("kind") or c.get("model") or "",
             "role": str(c.get("role") or "")[:200], "access": str(c.get("access") or ""), "runs_on": str(c.get("runs_on") or ""),
             "aliases": [a for a, x in ents.aliases.items() if x == n],
             "records": len(ents.tagged(recs, n, limit=1000)) if any(x == n for x in ents.aliases.values()) else counts.get(n, 0)}
            for n, c in ents.items.items()]
    tagged_only = sorted(t for t in counts if t not in ents.items and t not in ents.aliases)   # v0.28.1: an alias counts with its name
    return {"source": ents.source, "entities": rows,
            "tags_not_in_inventory": [{"name": t, "records": counts[t]} for t in tagged_only]}


def health(recs, index, embedder, data, jobs=None) -> dict:
    from . import garden
    rows = recs.list(limit=100000)
    live = [r for r in rows if r["status"] not in ("superseded", "retired", "declined", "resolved")]
    # v0.25.3: the untagged count comes from the gardener's nightly report — computing it here ran every entity name
    # against every title on each page load (11.5 s with ~2,000 records; the Health page timed out, 12-18)
    g = garden.report(data)
    return {"version": __import__("brain").__version__, "index": index.stats(),
            "embeddings": embedder.status if embedder is not None else {"off": True},
            "jobs": jobs.status() if jobs is not None else {},
            "garden": g,
            "records": {"total": len(rows), "live": len(live), "proposed": sum(r["status"] == "proposed" for r in rows),
                        "open_loose_ends": sum(r["type"] == "loose_end" and r["status"] == "open" for r in rows),
                        "facts_naming_an_untagged_entity": (g.get("counts") or {}).get("untagged", 0)},
            "settings": {"viewer_url": os.environ.get("BRAIN_VIEWER_URL", ""),
                         "secret_key_from_env": bool(os.environ.get("BRAIN_SECRET_KEY"))}}
