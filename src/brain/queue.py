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


def items(recs, data: Path, private=frozenset(), proposals=None) -> list[dict]:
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
    from . import tidy                          # v0.28.0 (D-0416): what each answer does + the curator's recommendation
    rec = tidy.recommendations(Path(data))
    for it in out:
        it["answers"] = tidy.ANSWERS.get(it["kind"], {})
        r = rec.get(f"{it['kind']}:{it['id']}")
        if r and r.get("action") and r.get("since") == (it.get("since") or ""):
            it["recommend"] = {"action": r["action"], "why": r.get("why", ""), **({"answer": r["answer"]} if r.get("answer") else {})}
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
        if action == "decline":
            return {"ok": True, **console.resolve(recs, rid, {"outcome": "decline"}, user, owner)}
        raise RecordError("quote: confirm or decline")
    if kind == "question":
        if action == "answer":
            text = str(body.get("text") or "").strip()
            if not text:
                raise RecordError("an answer needs some text")
            return {"ok": True, **recs.resolve(rid, f"{owner} answered in the console: {text}", actor=actor)}
        if action == "dismiss":
            return {"ok": True, **recs.resolve(rid, f"dismissed by {owner} in the console (not right, or not worth keeping)",
                                               actor=actor)}
        raise RecordError("question: answer or dismiss")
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
        if action == "decline":
            item = proposals.decline(rid, actor)
            if item.get("kind_of_fix") in ("duplicate", "contradiction") and len(item.get("targets", [])) == 2:
                try:                                   # the owner read both: the gardener stops pairing them
                    recs.mark_distinct(*item["targets"], note=f"{owner} declined {rid} in the console", actor=actor)
                except Exception:                      # noqa: BLE001
                    pass
            return {"ok": True, **item}
        raise RecordError("fix: accept or decline")
    raise RecordError(f"unknown kind {kind!r}")
