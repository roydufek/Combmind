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
    "approve": {"approve": "make it official — agents treat it as decided",
                "decline": "turn it down — kept as turned down, so nobody proposes it again"},
    "quote": {"confirm": "yes, the owner decided this — it stays decided, unchanged",
              "confirm_changed": "yes, the owner decided this, but something changed since — stays decided with a note of "
                                 "what's different now (give it in \"changed\")",
              "decline": "no, the owner didn't decide this — marked as not decided"},
    "fix": {"accept": "do the suggested change (keep the first record, retire/replace the second)",
            "accept_swap": "the other way round (keep the second record) — only for two records",
            "decline": "keep both / keep the original — nothing changes and it isn't suggested again"},
    "question": {"keep": "keep the note — it is saved as a record agents see (reword it in \"note\" if needed)",
                 "answer": "answer the curator's free question (give the answer in \"answer\")",
                 "dismiss": "don't keep it — closed, nothing is written"},
    "stale": {"done": "it's done — closed as done", "keep": "still wanted — stays open (asked again in 30 days)",
              "drop": "not wanted any more — closed as dropped"},
    "size": {"fine": "no more reminders until the brief grows another 15 %"},
}
REC_VERSION = 2                                # v0.31.0: bump = every card is looked at again with the new rules

PROMPT = """You help {owner} answer their "Needs you" list — the calls their team memory leaves to them. Each numbered item
is a card with ONE question, what it is about, the answers it offers (and what each does) and evidence: {owner}'s own words
where they were found, the conversation around it ({owner}'s lines start with "{owner}:"), and the records most related NOW.

Rules for every item:
- "recommend": exactly one of the item's answers — the one that answers THAT card's question. Never answer a different
  question: "did {owner} decide this?" is about whether these are {owner}'s words and decision, NOT whether it is still true.
  If {owner} decided it and a newer record changed part of it, recommend "confirm_changed" and say what changed in
  "changed" ("media is 12 GB since Dec 22 (E-0110 — reboot test)"). Recommend "decline" on such a card only if the words are
  not {owner}'s.
- "why": ONE plain sentence for {owner} that a stranger could follow from the card alone. Quote the words or name a record
  WITH its title ("T-0098 — the experiment was explained and deleted"); never a bare id, never a [line number].
- "already": if a record already says or settles it, that record as "ID — title (date)"; else "".
- A note card ("question" with a proposed note): recommend "keep" only if the note is right AND still useful (if the
  wording needs fixing, put the better wording in "note"); "dismiss" if it is wrong, already recorded, or something that only
  happened and is done. A free question: "answer" with the answer in "answer", or "dismiss".
- A question ONLY: "close": true when the context ALREADY settles it — a listed record says the same thing (evidence = its id)
  or {owner} answered or dropped it later in the conversation (evidence = the [line number]); then "answer" = what settled
  it. Otherwise "close": false.
When unsure, recommend nothing ("recommend": ""). Never guess an approval for {owner}.
Answer with JSON only: {{"items": [{{"n": 0, "recommend": "", "why": "", "changed": "", "already": "", "note": "",
"answer": "", "close": false, "evidence": ""}}]}}"""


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


def _card(n: int, it: dict, related: list[dict], convo: list[str], words: list[str] | None = None) -> str:
    kind = it["kind"]
    question = {"approve": "Make this official?", "quote": "Did the owner decide this?", "fix": "Make this change?",
                "question": "Keep this as a note?", "stale": "Still wanted?"}.get(kind, "")
    lines = [f"## Item {n} — {kind} ({it['project']}) {it['id']} — card question: {question}",
             f"What: {it.get('title') or ''}"]
    if words:
        lines.append("The owner's own words, where they were found:")
        lines += ["  " + w for w in words]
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
            sig = f"v{REC_VERSION}|{it.get('since') or ''}@{top}"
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
                cards.append(_card(n, it, r, convo, _owner_words(cur, it)))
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
                changed, already, note = (str(a.get(k) or "").strip()[:300] for k in ("changed", "already", "note"))
                if act not in ANSWERS[it["kind"]] or (act == "answer" and not ans) or (act == "confirm_changed" and not changed) \
                        or (act == "accept_swap" and it.get("type") not in ("duplicate", "contradiction")):
                    act = ""
                recs_out[key] = {"sig": sig, "v": REC_VERSION, "since": it.get("since") or "", "action": act,
                                 "why": why[:300], "answer": ans[:300] if act == "answer" else "", "changed": changed,
                                 "already": already, "note": note if act == "keep" else "", "at": _now()}
                out["recommended"] += bool(act)
    except AIError as e:
        out["note"] = f"stopped: {e}"
    def fn(st):                                  # answered items drop out; new answers in
        st["recommend"] = {k: v for k, v in {**st.get("recommend", {}), **recs_out}.items() if k in live_keys}
    cur._update(fn)
    for k in summary["usage"]:
        summary["usage"][k] += used[k]


def _owner_words(cur, it: dict) -> list[str]:
    """For a "did the owner decide this?" card: each part of the quote and the owner's message it was found in."""
    if it["kind"] != "quote":
        return []
    r = cur.recs.get(it["id"]) or {}
    if not r.get("owner_quote"):
        return []
    from . import quotes
    from .cards import Archive, _excerpt
    import re as _re
    arc = Archive(cur.data)
    try:
        out = []
        for p in quotes.locate(arc.con, r["owner_quote"]) if arc.con is not None else []:
            m = _re.match(r"archive:([^#]+)#(\d+)", p["where"])
            msg = arc.message(m.group(1), int(m.group(2))) if m else None
            out.append(f"part {p['part']}: “{p['text']}” → " + (f"found in the owner's message of {(msg['ts'] or '')[:10]}: "
                                                               f"“{_excerpt(msg['text'], p['text'], 240)}”" if msg else
                                                               "NOT found in the owner's messages"))
        return out
    finally:
        arc.close()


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
