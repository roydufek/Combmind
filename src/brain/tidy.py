"""The curator's tidy pass (v0.28.0, brain D-0416): after the nightly run, with what's left of the day's cap, it clears what
it can from the owner's "Needs you" list and makes the rest quick to answer.

  1. moot fixes — a proposed fix whose record changed meanwhile (superseded, retired, the tag already there) is closed.
     Deterministic, no model.
  2. settled questions — a curator question that a record already answers, or that the owner answered or dropped later in
     the same conversation, is closed with what settled it (the record id or the conversation line). Same effect as the
     owner answering it in the console.
  3. a recommendation on every other card — the answer the model would give and ONE plain sentence why, from the records
     most related to it now. The console shows it on the card; "Apply recommendations" answers them all at once (as the
     owner's own answers — the owner pressed the button). Nothing else is ever changed here.

Each item is looked at once; again only when it changed (its time) or, for a question, its conversation grew.
Private projects are never sent to the model unless the owner allowed it (curator setting include_private).
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3

from .ai import AIError

BATCH, MAX_ITEMS = 8, 48                       # items per model request, items looked at per night
CONTEXT_CHARS = 3_500                          # conversation after a question, per item

ANSWERS = {                                    # the answers a card offers, in plain words (also shown on the card)
    "approve": {"approve": "agents treat it as decided", "decline": "it is kept as declined, so nobody proposes it again"},
    "quote": {"confirm": "you did approve it — it stays decided", "decline": "you didn't — it becomes a declined decision"},
    "fix": {"accept": "the change is made (kept in the record's history)", "decline": "nothing changes and it isn't suggested again"},
    "question": {"answer": "your answer is saved with it and agents use it",
                 "dismiss": "it's wrong or not worth keeping — closed"},
    "stale": {"done": "closed as done", "keep": "stays open (asked again in 30 days)", "drop": "closed as no longer wanted"},
    "size": {"fine": "no more reminders until the brief grows another 15 %"},
}

PROMPT = """You help {owner} clear their "Needs you" list — the calls their team memory (the brain) leaves to them. For each
numbered item you get what it is, the answers it offers (and what each does), and context: the records most related to it
NOW and, for a question, what was said afterwards in the conversation it came from ({owner}'s lines start with "{owner}:").

For each item:
- "recommend": the answer you would give — exactly one of the item's answers — and "why": ONE plain sentence for {owner}
  (no jargon; name the record ids or [line numbers] it rests on). Things change: a proposal that later records contradict
  should be declined, one that matches how things are now approved.
- For a question with answer "answer", also "answer": the answer to save, one sentence.
- A question ONLY: "close": true when the context ALREADY settles it — a listed record says the same thing (evidence = its id)
  or {owner} answered it or dropped it later in the conversation (evidence = the [line number]); then "answer" = what settled
  it, one sentence. Otherwise "close": false.
When unsure, recommend nothing ("recommend": ""). Never guess an approval for {owner}.
Answer with JSON only: {{"items": [{{"n": 0, "recommend": "", "why": "", "answer": "", "close": false, "evidence": ""}}]}}"""


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def moot(recs, proposals, ents=None, data=None) -> list[str]:
    """Close open fixes whose records changed meanwhile. Returns the closed ids. v0.28.2: also tag fixes for a name that
    isn't one of the owner's machines (free tags are no longer suggested — `ents` = the inventory) and trims for a brief
    that is under the budget now (`data` = the data folder, for the gardener's sizes)."""
    if proposals is None:
        return []
    out = []
    big = None
    if data is not None:
        from . import queue
        if (queue._garden(data).get("briefs")):                # only once the gardener has measured the briefs
            big = {i["project"] for i in queue.oversized(data)}
    inventory = (set(ents.items) | set(ents.aliases)) if ents is not None else None
    second = recommendations(data) if data is not None else {}
    for p in proposals.open():
        rs = [recs.get(t) for t in p["targets"]]
        dead = [t for t, r in zip(p["targets"], rs) if not r or r["status"] in ("superseded", "retired", "declined", "resolved")]
        why = ""
        if dead:
            why = f"{', '.join(dead)} changed meanwhile (no longer live)"
        elif p["type"] == "tag" and rs[0]:
            have = {x.strip().lower() for x in (rs[0]["entity"] or "").split(",") if x.strip()}
            add = next((i["payload"].get("add", []) for i in proposals._load()["items"] if i["id"] == p["id"]), [])
            if add and all(a.lower() in have for a in add):
                why = "the tag is already there"
            elif inventory is not None and add and not all(a.lower() in inventory for a in add):
                mine = [ents.canonical(a) for a in add if a.lower() in inventory and ents.canonical(a) not in have]
                if mine:                                       # the judged machine names of a mixed fix still go on
                    try:
                        recs.amend(rs[0]["id"], f"automatic: tagged {', '.join(mine)} (judged by the curator in {p['id']})",
                                   entity=", ".join([e for e in [rs[0]["entity"]] if e] + mine), actor="curator")
                    except Exception:                          # noqa: BLE001
                        pass
                why = "not one of your machines — free tags aren't suggested any more (v0.28.2)" + \
                    (f"; {', '.join(mine)} tagged" if mine else "")
            elif inventory is not None and add:
                # all of them ARE the owner's machines (often under an older name): the brain settles these itself (D-0416)
                # — tagged with the current name, unless the curator's second look said the record isn't about it
                if (second.get(f"fix:{p['id']}") or {}).get("action") == "decline":
                    why = "settled by the brain: a second look found the record isn't about that machine — not tagged"
                else:
                    names = [ents.canonical(a) for a in add if ents.canonical(a) not in have]
                    if names:
                        try:
                            recs.amend(rs[0]["id"], f"automatic: tagged {', '.join(names)} (one of your machines, judged by "
                                       f"the curator in {p['id']})",
                                       entity=", ".join([e for e in [rs[0]["entity"]] if e] + names), actor="curator")
                        except Exception:                      # noqa: BLE001
                            pass
                    why = f"settled by the brain: tagged {', '.join(names) or 'already there'} (one of your machines)"
        if not why and big is not None and p["type"] in ("shorten", "retire") and p["project"] not in big:
            why = "the brief is under the budget now"
        if why:
            try:
                proposals.close_moot(p["id"], why)
                out.append(p["id"])
            except Exception:                                  # noqa: BLE001 — decided meanwhile
                pass
    return out


def _src(title: str) -> tuple[str, int] | None:
    m = re.search(r"archive:([^#\s)]+)#(\d+)", title or "")
    return (m.group(1), int(m.group(2))) if m else None


def _related(recs, it: dict, skip: set) -> list[dict]:
    q = " ".join(x for x in (it.get("title"), it.get("text") or "") if x)[:600]
    try:
        hits = recs.search(q, n=6, projects=[it["project"]] if it.get("project") else None)
    except Exception:                                          # noqa: BLE001 — an odd query never stops the pass
        hits = []
    targets = set(it.get("targets") or []) | {it.get("id")}
    return [h for h in hits if h["id"] not in targets and h["project"] not in skip][:5]


def _card(n: int, it: dict, related: list[dict], convo: list[str]) -> str:
    kind = it["kind"]
    lines = [f"## Item {n} — {kind} ({it['project']}) {it['id']}", f"What: {it.get('title') or ''}"]
    for k in ("text", "change", "quote"):
        if it.get(k):
            lines.append(f"{k.capitalize()}: {str(it[k])[:600]}")
    if it.get("why"):
        lines.append(f"Why it's here: {it['why'][:300]}")
    lines.append("Answers: " + "; ".join(f"{a} = {d}" for a, d in ANSWERS[kind].items()))
    if related:
        lines.append("Related records now:")
        lines += [f"  [{r['id']}] {r['type']}, {r['status']}, {(r.get('updated') or '')[:10]}: {r['title'][:160]}"
                  + (f" — {(r.get('body') or '')[:200]}" if r.get("body") else "") for r in related]
    if convo:
        lines.append("The conversation it came from, from that point on:")
        lines += ["  " + c for c in convo]
    return "\n".join(lines)


def run(cur, model, summary: dict) -> None:
    """The nightly tidy pass (curator.run calls it last). Adds summary["tidy"] = {moot, closed, recommended}."""
    from . import queue
    try:
        from .entities import Entities
        ents = Entities.load(cur.index, cur.recs) if cur.index is not None else None
    except Exception:                                          # noqa: BLE001 — no inventory: only the record checks
        ents = None
    out = {"moot": moot(cur.recs, cur.proposals, ents, cur.data), "closed": [], "recommended": 0}
    summary["tidy"] = out
    left = cur._budget() - int(summary["usage"]["input_tokens"]) - int(summary["usage"].get("output_tokens") or 0)
    if left < 15000 or (summary.get("note") or "").startswith("stopped"):
        out["note"] = "skipped: no budget left" if left < 15000 else "skipped: the run stopped early"
        return
    skip = set() if cur.settings.get("include_private") == "on" else set(cur.private_source())
    seen = cur._state().get("recommend", {})
    arc_path = cur.data / "archive" / "archive.db"
    arc = sqlite3.connect(f"file:{arc_path}?mode=ro", uri=True, timeout=15) if arc_path.is_file() else None
    todo, live_keys = [], set()
    try:
        for it in queue.items(cur.recs, cur.data, proposals=cur.proposals):
            live_keys.add(f"{it['kind']}:{it['id']}")
            if len(todo) >= MAX_ITEMS or it["kind"] not in ANSWERS or it["kind"] == "size" or it["project"] in skip:
                continue
            convo, top, after = [], 0, 0
            if it["kind"] == "question" and arc is not None:
                src = _src((cur.recs.get(it["id"]) or {}).get("title", ""))
                if src:
                    after = src[1]
                    top = arc.execute("SELECT coalesce(max(seq), 0) FROM messages WHERE thread=?", (src[0],)).fetchone()[0]
                    size = 0
                    for _, line in cur._transcript(arc, src[0], max(0, src[1] - 3)):
                        if size + len(line) > CONTEXT_CHARS:
                            break
                        convo.append(line[:900])
                        size += len(line[:900])
            sig = f"{it.get('since') or ''}@{top}"
            if seen.get(f"{it['kind']}:{it['id']}", {}).get("sig") == sig:
                continue
            todo.append((it, sig, convo, after))
    finally:
        if arc is not None:
            arc.close()
    used = {"input_tokens": 0, "output_tokens": 0}
    recs_out: dict = {}
    try:
        for i in range(0, len(todo), BATCH):
            if used["input_tokens"] + used["output_tokens"] > left - 8000:
                out["note"] = "stopped at the day's cap — the rest is looked at next night"
                break
            batch = todo[i:i + BATCH]
            cards, rel = [], []
            for n, (it, _, convo, _a) in enumerate(batch):
                r = _related(cur.recs, it, skip)
                rel.append({x["id"] for x in r})
                cards.append(_card(n, it, r, convo))
            reply, usage = model.ask(PROMPT.format(owner=cur.owner), "\n\n".join(cards))
            for k in used:
                used[k] += int(usage.get(k) or 0)
            from .curator import parse_json_items
            answers = {}
            for a in parse_json_items(reply):
                try:
                    answers[int(a.get("n"))] = a
                except (TypeError, ValueError):
                    continue
            for n, (it, sig, convo, after) in enumerate(batch):
                a = answers.get(n) or {}
                act, why, ans = str(a.get("recommend") or ""), str(a.get("why") or "").strip(), str(a.get("answer") or "").strip()
                ev = str(a.get("evidence") or "").strip()
                key = f"{it['kind']}:{it['id']}"
                if it["kind"] == "question" and a.get("close") is True and ans and _evidence_ok(ev, rel[n], convo, after):
                    try:
                        cur.recs.resolve(it["id"], f"settled — {ans[:300]} (the curator found it: {ev})", actor="curator")
                        out["closed"].append(it["id"])
                        continue
                    except Exception:                          # noqa: BLE001 — answered meanwhile
                        continue
                if act not in ANSWERS[it["kind"]] or (act == "answer" and not ans):
                    act = ""
                recs_out[key] = {"sig": sig, "since": it.get("since") or "", "action": act, "why": why[:300],
                                 "answer": ans[:300] if act == "answer" else "", "at": _now()}
                out["recommended"] += bool(act)
    except AIError as e:
        out["note"] = f"stopped: {e}"
    def fn(st):                                  # answered items drop out; new answers in
        st["recommend"] = {k: v for k, v in {**st.get("recommend", {}), **recs_out}.items() if k in live_keys}
    cur._update(fn)
    for k in summary["usage"]:
        summary["usage"][k] += used[k]


def _evidence_ok(ev: str, related: set, convo: list[str], after: int = 0) -> bool:
    """A close must point at something the model was shown: a listed record id, or a conversation [line] AFTER the one the
    question came from."""
    if not ev:
        return False
    if any(rid in ev for rid in related):
        return True
    lines = {m.group(1) for c in convo for m in [re.match(r"\[(\d+)\]", c)] if m}
    return any(n in lines and int(n) > after for n in re.findall(r"\d+", ev))


def recommendations(data) -> dict:
    """{"<kind>:<id>": {since, action, why, answer}} from curator.json (the console's Needs-you cards)."""
    try:
        return json.loads((data / "curator.json").read_text(encoding="utf-8")).get("recommend", {})
    except (OSError, ValueError):
        return {}
