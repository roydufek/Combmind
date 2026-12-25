"""The owner's queue — "Needs you" (v0.25.1, brain D-0226): the ONE place for decisions only the owner can make. Everything
the brain can fix safely it fixes by itself (garden.autotag); what needs a judgment call lands here, with one-tap answers.

It is a VIEW over data the brain already has (no second store that could drift):
  approve   records stored as PROPOSED (an approval claimed without the owner's words, a global rule, a preference)
  quote     approvals whose quote isn't found word for word in the owner's messages a day later (the gardener's list)
  fix       the curator's proposed fixes (v0.25.2): ambiguous tags, duplicates, contradictions — never applied unasked
  question  the curator's open questions ("is this right, and worth keeping?")
  stale     open items nobody touched for 30+ days
  size      v0.26.2: a project's brief above the budget (read at the start of every session) — the curator proposes trims
            (fix); "Fine as is" quiets it until the brief grows another 15 %

Every answer is stored as the owner's own decision (console actor + their words), so the consent trail stays intact.
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

ORDER = {"approve": 0, "quote": 1, "fix": 2, "question": 3, "size": 4, "stale": 5}
REGROW = 1.15
CONFIRMED_NOTE = "owner confirmed this approval in the console"
STILL_WANTED_NOTE = "still wanted (owner, console)"


def _garden(data: Path) -> dict:
    try:
        return json.loads((Path(data) / "garden.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def confirmed(rec: dict) -> bool:
    return any(CONFIRMED_NOTE in (h.get("note") or "") for h in rec.get("history") or [])


def items(recs, data: Path, private=frozenset(), proposals=None, with_cards: bool = False) -> list[dict]:
    """Every open owner decision, most important first. `private` projects are included (it's the owner's own queue)."""
    out: list[dict] = []
    for r in recs.list(status={"proposed"}, limit=1000):
        if r["type"] in ("decision", "rule", "preference"):
            out.append({"kind": "approve", "id": r["id"], "project": r["project"], "type": r["type"], "title": r["title"],
                        "text": r["body"] or r.get("because", ""), "since": r["updated"],
                        "why": "Stored as proposed — it needs your OK before agents treat it as decided."})
    g = _garden(data)
    for q in g.get("unverified_quotes", []):
        r = recs.get(q["id"])
        if not r or r["status"] in ("superseded", "retired", "declined", "proposed") or confirmed(r):
            continue
        out.append({"kind": "quote", "id": r["id"], "project": r["project"], "type": r["type"], "title": r["title"],
                    "quote": r["owner_quote"], "since": r["updated"],
                    "why": "Marked as approved by you, but these words aren't in your messages. Did you approve it?"})
    for p in (proposals.open() if proposals is not None else []):
        out.append({"kind": "fix", **p})
    for r in recs.list(type="message", status={"open"}, limit=1000):
        if (r["title"] or "").startswith("Curator question"):
            out.append({"kind": "question", "id": r["id"], "project": r["project"], "type": "message",
                        "title": _question(r), "since": r["updated"],
                        "why": "The curator found this in a conversation and isn't sure it's right or worth keeping."})
    out += oversized(data, g)
    stale_ids = {s["id"] for s in g.get("stale_loose_ends", [])}
    for sid in stale_ids:
        r = recs.get(sid)
        if not r or r["status"] != "open" or any(STILL_WANTED_NOTE in (h.get("note") or "") and
                                                  (h.get("changed") or "") >= (g.get("at") or "") for h in r.get("history", [])):
            continue
        out.append({"kind": "stale", "id": r["id"], "project": r["project"], "type": r["type"], "title": r["title"],
                    "since": r["updated"], "why": "Open for over 30 days without a touch. Still wanted?"})
    out.sort(key=lambda x: (ORDER[x["kind"]], x.get("since") or ""))
    from . import cards, tidy                   # v0.28.0 (D-0416): the curator's recommendation; v0.31.0: self-explaining cards
    rec = tidy.recommendations(Path(data))
    arc = cards.Archive(Path(data)) if with_cards else None
    try:
        for it in out:
            it["answers"] = tidy.ANSWERS.get(it["kind"], {})
            r = rec.get(f"{it['kind']}:{it['id']}")
            fresh = bool(r) and r.get("since") == (it.get("since") or "") and r.get("v") == tidy.REC_VERSION
            if fresh and r.get("action"):
                it["recommend"] = {"action": r["action"], "why": r.get("why", ""),
                                   **{k: r[k] for k in ("note", "changed", "answer") if r.get(k)}}
            if with_cards:
                try:
                    it["card"] = cards.build(it, recs, Path(data), proposals, arc, r if fresh else None)
                except Exception as e:                      # noqa: BLE001 — one odd item never breaks the page
                    it["card"] = {"question": it.get("title", ""), "context": f"(couldn't build this card: {e})",
                                  "subjects": [], "evidence": [], "since": [], "choices": []}
    finally:
        if arc is not None:
            arc.close()
    return out


def apply_recommended(recs, data: Path, user: dict, owner: str, proposals=None, ids=None) -> dict:
    """v0.28.0 (D-0416): "Apply recommendations" — the owner answers every card that has one (or just `ids`) the way it
    recommends. Each answer is the owner's own (they pressed the button and confirmed the counts); an answered question also
    says it was the curator's recommendation."""
    from .records import RecordError
    done, failed = [], []
    for it in items(recs, data, proposals=proposals):
        r = it.get("recommend")
        if not r or (ids and it["id"] not in ids):
            continue
        body = {"kind": it["kind"], "id": it["id"], "action": r["action"]}
        if r["action"] == "answer":
            body["text"] = f"{r.get('answer', '')} (the curator's recommendation, applied by {owner})"
        elif r["action"] == "confirm_changed":
            body["text"] = r.get("changed", "")
        elif r["action"] == "keep" and it["kind"] == "question":
            body["text"] = r.get("note", "")
        try:
            act(recs, body, user, owner, proposals=proposals)
            done.append({"id": it["id"], "action": r["action"]})
        except (RecordError, KeyError, ValueError) as e:
            failed.append({"id": it["id"], "error": str(e)[:200]})
    return {"ok": True, "applied": done, "failed": failed}


def _acks(data: Path) -> dict:
    try:
        return json.loads((Path(data) / "brief_ack.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def oversized(data: Path, g: dict | None = None) -> list[dict]:
    """Projects whose brief (measured nightly by the gardener) is above the budget and not waved through at this size."""
    from .garden import brief_budget
    budget, acks, out = brief_budget(), _acks(data), []
    if budget <= 0:
        return out
    for p, b in ((g if g is not None else _garden(data)).get("briefs") or {}).items():
        size = int(b.get("bytes") or 0)
        if size <= budget or size <= int(acks.get(p, 0) * REGROW):
            continue
        parts = ", ".join(f"{k.replace('_', ' ')} {v / 1024:.0f} KB" for k, v in (b.get("parts") or {}).items())
        out.append({"kind": "size", "id": f"brief:{p}", "project": p, "type": "brief",
                    "title": f"{p}'s brief is ~{size // 4 / 1000:.0f}k tokens — every agent reads it at the start of every session",
                    "text": f"Biggest parts: {parts}. Rules: {b.get('rules', 0)} of its own + {b.get('global_rules', 0)} global.",
                    "since": "", "bytes": size,
                    "why": "The curator suggests shorter wording, merges and rules that only repeat a global one (Suggested "
                           "fixes). Trim, don't gut: a context-heavy project can stay big — then it's fine as is."})
    return out


def _question(r: dict) -> str:
    """The curator's question text without its boilerplate prefix."""
    body = r.get("body") or ""
    q = body.split("Is this right, and worth keeping?", 1)
    return ("Is this right, and worth keeping? " + q[1].strip()) if len(q) == 2 else (r["title"] or "")


def summary(recs, data: Path, project: str = "", proposals=None) -> dict:
    its = items(recs, data, proposals=proposals)
    by = Counter(i["project"] for i in its)
    return {"total": len(its), "this_project": by.get(project, 0) if project else 0, "by_project": dict(by),
            "ids": sorted(i["id"] for i in its)}


def act(recs, body: dict, user: dict, owner: str, proposals=None) -> dict:
    """One answer from the owner. body: {kind, id, action, text?}. Returns {"ok": True, ...} or raises RecordError."""
    from . import console
    from .records import RecordError
    kind, rid, action = body.get("kind"), str(body.get("id") or "").strip(), body.get("action")
    actor = f"console:{user['username']}"
    if kind == "approve":
        if action not in ("approve", "decline"):
            raise RecordError("approve: approve or decline")
        return {"ok": True, **console.resolve(recs, rid, {"outcome": action}, user, owner)}
    if kind == "quote":
        if action == "confirm":
            return {"ok": True, **recs.note(rid, CONFIRMED_NOTE + " (the quoted words weren't found word for word)", actor)}
        if action == "confirm_changed":                       # v0.31.0: decided — but something moved on since
            what = str(body.get("text") or "").strip()
            if not what:
                raise RecordError("say what changed")
            recs.note(rid, CONFIRMED_NOTE + " (the quoted words weren't found word for word)", actor)
            return {"ok": True, **recs.amend(rid, f"{owner} in the console: decided, but changed since", revisit_if=
                                            f"Changed since ({owner}, console): {what}"[:400], actor=actor)}
        if action == "decline":
            return {"ok": True, **console.resolve(recs, rid, {"outcome": "decline"}, user, owner)}
        raise RecordError("quote: confirm, confirm_changed or decline")
    if kind == "question":
        if action == "keep":                                  # v0.31.0: the note becomes a real record
            from .cards import question_parts
            q = recs.get(rid) or {}
            k, claim, free, seq, thread = question_parts(q.get("body") or q.get("title") or "")
            text = str(body.get("text") or claim).strip()
            if not text:
                raise RecordError("nothing to keep")
            typ = k if k in ("fact", "lesson", "event", "loose_end", "decision", "preference") else "fact"
            src = f"archive:{thread}#{seq}" if thread else ""
            new = console.create(recs, {"type": typ, "project": q.get("project") or "global", "title": text[:200],
                                        "body": f"Kept by {owner} in the console from the curator's question {rid}"
                                                + (f" (found in {src})." if src else "."),
                                        "because": "the owner kept it from the curator's question" if typ == "decision" else ""},
                                 user, owner)
            recs.resolve(rid, f"kept by {owner} in the console as {new['id']}", actor=actor)
            return {"ok": True, "kept_as": new["id"]}
        if action == "answer":
            text = str(body.get("text") or "").strip()
            if not text:
                raise RecordError("an answer needs some text")
            return {"ok": True, **recs.resolve(rid, f"{owner} answered in the console: {text}", actor=actor)}
        if action == "dismiss":
            return {"ok": True, **recs.resolve(rid, f"dismissed by {owner} in the console (not right, or not worth keeping)",
                                               actor=actor)}
        raise RecordError("question: keep, answer or dismiss")
    if kind == "stale":
        if action == "keep":
            return {"ok": True, **recs.note(rid, STILL_WANTED_NOTE, actor)}
        if action == "done":
            return {"ok": True, **recs.resolve(rid, f"done ({owner}, console)", actor=actor)}
        if action == "drop":
            return {"ok": True, **recs.resolve(rid, f"dropped by {owner} in the console (no longer wanted)", actor=actor)}
        raise RecordError("stale: keep, done or drop")
    if kind == "size":
        if action != "fine":
            raise RecordError("size: fine")
        project = rid.split(":", 1)[-1]
        size = next((i["bytes"] for i in oversized(recs.db_path.parent) if i["project"] == project), 0)
        acks = _acks(recs.db_path.parent)
        acks[project] = size
        tmp = recs.db_path.parent / "brief_ack.json.tmp"
        tmp.write_text(json.dumps(acks, indent=1), encoding="utf-8")
        tmp.replace(recs.db_path.parent / "brief_ack.json")
        return {"ok": True, "project": project, "quiet_until_bytes": int(size * REGROW)}
    if kind == "fix":
        if proposals is None:
            raise RecordError("fix proposals aren't available on this install")
        if action == "accept":
            return {"ok": True, **proposals.accept(rid, recs, actor)}
        if action == "accept_swap":                           # v0.31.0: keep the other one of the pair
            return {"ok": True, **proposals.accept(rid, recs, actor, swap=True)}
        if action == "decline":
            item = proposals.decline(rid, actor)
            if item.get("kind_of_fix") in ("duplicate", "contradiction") and len(item.get("targets", [])) == 2:
                try:                                   # the owner read both: the gardener stops pairing them
                    recs.mark_distinct(*item["targets"], note=f"{owner} declined {rid} in the console", actor=actor)
                except Exception:                      # noqa: BLE001
                    pass
            return {"ok": True, **item}
        raise RecordError("fix: accept, accept_swap or decline")
    raise RecordError(f"unknown kind {kind!r}")
