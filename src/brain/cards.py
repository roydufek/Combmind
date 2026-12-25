"""Needs-you cards that explain themselves (v0.31.0; spec: docs/ui-brand.md → Decision cards).

The owner couldn't tell what he was approving: cards showed record ids, `[201]` line numbers and a recommendation that
answered a different question than the buttons. A card is now built here, on the server, as data the console only draws:

  question   ONE plain question ("Did you decide this?")
  context    one sentence: why it's here
  subjects   what is being decided, in full — one or two records side by side (id, type, date, title, text, quote)
  evidence   the actual words from the conversation, by speaker and time, each with a link to that spot in the viewer
  since      newer facts that affect the answer ("Changed since: …", "Already recorded: …") — informs, never asks
  choices    the buttons: the answer in words + exactly what happens; `edit` = it opens an inline editor (prefilled)

Agents can read the same cards (they come with the /api/queue items).
"""
from __future__ import annotations

import datetime as dt
import re
import sqlite3
from pathlib import Path

TYPE_WORD = {"decision": "decision", "rule": "rule", "preference": "preference", "fact": "fact", "lesson": "lesson",
             "event": "event", "loose_end": "open item", "message": "message"}


def _date(iso: str) -> str:
    try:
        return dt.datetime.fromisoformat((iso or "").replace("Z", "+00:00")).strftime("%b %-d")
    except ValueError:
        return (iso or "")[:10]


def subject(r: dict, label: str = "") -> dict:
    """A record, in full, for a card."""
    text = (r.get("body") or "").strip()
    if r.get("because"):
        text = (text + "\n\nBecause: " + r["because"].strip()).strip()
    return {"label": label or f"{TYPE_WORD.get(r['type'], r['type']).upper()} {r['id']}", "id": r["id"],
            "type": TYPE_WORD.get(r["type"], r["type"]), "date": _date(r.get("created") or ""), "status": r.get("status", ""),
            "title": r.get("title") or "", "text": text[:900], "quote": (r.get("owner_quote") or "")[:400]}


def _excerpt(text: str, frag: str = "", width: int = 360) -> str:
    """The part of a message around `frag` (normalised match), else its start."""
    t = re.sub(r"<assistant_citations>.*", "", text or "", flags=re.S)   # T3's quoted-comment JSON: the words are above it
    t = re.sub(r"```\w*", "", t).replace("**", "").replace("`", "")          # markdown marks read badly in a card
    t = re.sub(r"\[assistant-quote-\d+\]\s*", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    if frag:
        from .quotes import norm
        words = norm(frag).split()[:3]
        if words:
            m = re.search(r"\b" + r"\W+".join(map(re.escape, words)), t, re.I)
            if m:
                a = max(0, m.start() - 60)
                return ("…" if a else "") + t[a:a + width] + ("…" if a + width < len(t) else "")
    return t[:width] + ("…" if len(t) > width else "")


class Archive:
    """Read-only lookups into the conversation archive for evidence."""

    def __init__(self, data: Path):
        p = Path(data) / "archive" / "archive.db"
        self.con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10) if p.is_file() else None

    def close(self):
        if self.con is not None:
            self.con.close()

    def message(self, thread: str, seq: int) -> dict | None:
        if self.con is None:
            return None
        r = self.con.execute("SELECT m.role, m.kind, m.text, m.ts, t.project, t.title FROM messages m JOIN threads t ON "
                             "t.id = m.thread WHERE m.thread=? AND m.seq=?", (thread, seq)).fetchone()
        return dict(zip(("role", "kind", "text", "ts", "project", "title"), r)) if r else None

    def around(self, thread: str, seq: int, before: int = 1, after: int = 3) -> list[dict]:
        if self.con is None:
            return []
        rows = self.con.execute("SELECT seq, role, kind, text, ts FROM messages WHERE thread=? AND seq BETWEEN ? AND ? AND "
                                "(kind IN ('text', 'relay', 'choice')) ORDER BY seq",
                                (thread, seq - before * 4, seq + after * 4)).fetchall()
        rows = [r for r in rows if r[3]]
        i = next((k for k, r in enumerate(rows) if r[0] >= seq), len(rows))
        return [dict(zip(("seq", "role", "kind", "text", "ts"), r)) for r in rows[max(0, i - before):i + after]]


def _evidence(m: dict, thread: str, seq: int, frag: str = "", first: bool = True) -> dict:
    who = "Another agent" if m["kind"] == "relay" else "You" if m["role"] == "user" else "Agent"
    when = _date(m.get("ts") or "")
    where = f" · {m['project']}" if first and m.get("project") else ""
    return {"who": f"{who}, {when}{where}".upper() if first else who.upper(), "text": _excerpt(m["text"], frag),
            "link": f"/t/{thread}#m{seq}"}


def _since_from(rec: dict | None) -> list[dict]:
    out = []
    if rec and rec.get("changed"):
        out.append({"label": "Changed since", "text": rec["changed"]})
    if rec and rec.get("already"):
        out.append({"label": "Already recorded", "text": rec["already"]})
    return out


CLAIM = re.compile(r"Is this right, and worth keeping\?\s*(?:\((\w+)\)\s*)?[\"“](.+?)[\"”]\s*$", re.S)


def question_parts(body: str) -> tuple[str, str, str, int | None, str]:
    """(kind, claim, free question, seq, thread) from a curator question's text."""
    m = re.search(r"archive:([^#\s)]+)#(\d+)", body or "")
    thread, seq = (m.group(1), int(m.group(2))) if m else ("", None)
    text = re.sub(r"^.*?Curator question \(from [^)]*\):\s*", "", body or "", flags=re.S).strip()
    c = CLAIM.search(text)
    if c:
        before = text[:c.start()].strip().rstrip("—").strip()
        return (c.group(1) or "", c.group(2).strip(), before, seq, thread)
    return ("", "", text, seq, thread)


def build(it: dict, recs, data: Path, proposals=None, arc: Archive | None = None, rec: dict | None = None) -> dict:
    """The card for one queue item (see the module docstring)."""
    kind = it["kind"]
    since = _since_from(rec)
    if kind == "approve":
        r = recs.get(it["id"]) or {}
        who = ((r.get("history") or [{}])[0].get("actor") or "")
        by = "the curator" if who == "curator" else "you, in the console" if who.startswith("console") else "an agent"
        return {"question": "Make this official?",
                "context": f"Written by {by} without your own words, so it's only a proposal: agents don't treat it as decided "
                           "until you answer.",
                "subjects": [subject(r, f"THE PROPOSED {TYPE_WORD.get(r.get('type'), '').upper()}")] if r else [],
                "evidence": [], "since": since,
                "choices": [{"action": "approve", "label": "Make it official", "means": "Agents treat it as decided"},
                            {"action": "decline", "label": "Turn it down",
                             "means": "Kept as turned down, so nobody proposes it again"}]}
    if kind == "quote":
        r = recs.get(it["id"]) or {}
        ev, found, missing = [], set(), []
        if arc is not None and arc.con is not None and r.get("owner_quote"):
            from . import quotes
            for p in quotes.locate(arc.con, r["owner_quote"]):
                m = re.match(r"archive:([^#]+)#(\d+)", p["where"])
                if not m:
                    missing.append(p["text"])
                    continue
                key = (m.group(1), int(m.group(2)))
                if key in found:
                    continue
                found.add(key)
                msg = arc.message(*key)
                if msg:
                    ev.append(_evidence(msg, key[0], key[1], p["text"], first=not ev))
        if missing:
            ctx = (f"An agent recorded this as your decision, but {len(missing)} part(s) of the quoted words aren't in any of "
                   "your messages.")
        elif len(found) > 1:
            ctx = (f"An agent recorded this as your decision. Your words were found, but in {len(found)} separate messages, "
                   "so Combmind asks you to confirm.")
        else:
            ctx = "An agent recorded this as your decision, but its quote doesn't match your words exactly."
        ev += [{"who": "NOT FOUND IN YOUR MESSAGES", "text": f"“{t}”", "link": ""} for t in missing]
        return {"question": "Did you decide this?", "context": ctx,
                "subjects": [subject(r, f"THE {TYPE_WORD.get(r.get('type'), 'record').upper()}")] if r else [],
                "evidence": ev, "since": since,
                "choices": [{"action": "confirm", "label": "Yes, I decided this", "means": "It stays decided, unchanged"},
                            {"action": "confirm_changed", "label": "Yes, but it's changed since…", "edit": True,
                             "prefill": (rec or {}).get("changed", ""),
                             "means": "It stays decided, with a note of what's different now"},
                            {"action": "decline", "label": "No, I didn't decide this",
                             "means": "Marked as not decided — agents won't treat it as yours"}]}
    if kind == "question":
        r = recs.get(it["id"]) or {}
        k, claim, free, seq, thread = question_parts(r.get("body") or r.get("title") or "")
        ev = []
        if arc is not None and seq is not None:
            for i, m in enumerate(arc.around(thread, seq)):
                ev.append(_evidence(m, thread, m["seq"], first=(i == 0)))
        word = TYPE_WORD.get(k, "note")
        if claim:
            return {"question": "Keep this as a note?",
                    "context": "The curator found this in a conversation and wasn't sure it understood it right."
                               + (f" It asks: “{free}”" if free else ""),
                    "subjects": [{"label": "THE NOTE IT WANTS TO KEEP", "title": claim, "text": "", "type": word}],
                    "evidence": ev, "since": since,
                    "choices": [{"action": "dismiss", "label": "Don't keep it", "means": "Closed — nothing is written"},
                                {"action": "keep", "label": "Keep it as written", "text": claim,
                                 "means": f"Saved as a {word} agents will see"},
                                {"action": "keep", "label": "Keep it, but reword…", "edit": True,
                                 "prefill": (rec or {}).get("note") or claim, "means": "You fix the wording first"}]}
        return {"question": "The curator has a question", "context": "It found this in a conversation and needs your answer.",
                "subjects": [{"label": "THE QUESTION", "title": free, "text": "", "type": "question"}],
                "evidence": ev, "since": since,
                "choices": [{"action": "answer", "label": "Answer…", "edit": True, "prefill": (rec or {}).get("answer", ""),
                             "means": "Your answer is saved and agents use it"},
                            {"action": "dismiss", "label": "Skip it", "means": "Closed — not worth keeping"}]}
    if kind == "stale":
        r = recs.get(it["id"]) or {}
        return {"question": "Still wanted?", "context": "This open item hasn't been touched for over a month.",
                "subjects": [subject(r, "THE OPEN ITEM")] if r else [], "evidence": [], "since": since,
                "choices": [{"action": "done", "label": "It's done", "means": "Closed as done"},
                            {"action": "keep", "label": "Still wanted", "means": "Stays open; asked again in 30 days"},
                            {"action": "drop", "label": "Not wanted any more", "means": "Closed as dropped"}]}
    if kind == "size":
        return {"question": "Is this brief too long?", "context": it.get("title", ""),
                "subjects": [{"label": "WHAT WEIGHS MOST", "title": "", "text": it.get("text", ""), "type": "brief"}],
                "evidence": [], "since": since,
                "choices": [{"action": "fine", "label": "It's fine as is",
                             "means": "No more reminders until it grows another 15 %; the suggested shortenings stay"}]}
    if kind == "fix":
        item = next((i for i in (proposals._load()["items"] if proposals is not None else []) if i["id"] == it["id"]), {})
        p, t = item.get("payload") or {}, item.get("targets") or []
        fk = item.get("kind_of_fix") or it.get("type")
        if fk in ("duplicate", "contradiction"):
            a, b = recs.get(p.get("keep") or "") or {}, recs.get(p.get("drop") or "") or {}
            if not a or not b:
                return {"question": "Already changed", "context": "One of these records changed meanwhile.", "subjects": [],
                        "evidence": [], "since": since, "choices": [{"action": "decline", "label": "Close it",
                                                                     "means": "Nothing changes"}]}
            replaced = "retired" if b["type"] in ("rule", "preference") else "marked replaced by it"
            if fk == "duplicate":
                return {"question": "These two say the same thing. Keep one?",
                        "context": "Agents read both. Keeping one makes every brief shorter; the other stays in history.",
                        "subjects": [subject(a), subject(b)], "evidence": [], "since": since,
                        "choices": [{"action": "accept", "label": f"Keep {a['id']}, retire {b['id']}",
                                     "means": f"{b['id']} is {replaced}; agents stop reading it"},
                                    {"action": "accept_swap", "label": f"Keep {b['id']}, retire {a['id']}",
                                     "means": "The other way round"},
                                    {"action": "decline", "label": "Keep both",
                                     "means": "They say different things — nothing changes, not suggested again"}]}
            return {"question": "These two disagree. Which is right?",
                    "context": "Agents can't follow both. The one you pick stays; the other is kept in history.",
                    "subjects": [subject(a), subject(b)], "evidence": [], "since": since,
                    "choices": [{"action": "accept", "label": f"{a['id']} is right", "means": f"{b['id']} is {replaced}"},
                                {"action": "accept_swap", "label": f"{b['id']} is right",
                                 "means": f"{a['id']} is {'retired' if a['type'] in ('rule', 'preference') else 'marked replaced by it'}"},
                                {"action": "decline", "label": "Both are right",
                                 "means": "They're about different things — nothing changes"}]}
        r = recs.get(t[0]) if t else None
        if fk == "shorten" and r:
            after = {"label": "SHORTER WORDING", "title": p.get("title", ""), "text": p.get("text", ""), "type": r["type"]}
            return {"question": "Use the shorter wording?",
                    "context": f"Every agent in {r['project']} reads this at the start of every session; the shorter one is "
                               "meant to say exactly the same.",
                    "subjects": [subject(r, f"NOW · {r['id']}"), after], "evidence": [], "since": since,
                    "choices": [{"action": "accept", "label": "Use the shorter one",
                                 "means": "The rule is reworded; the old wording stays in its history"},
                                {"action": "decline", "label": "Keep the original", "means": "Nothing changes"}]}
        if fk == "retire" and r:
            others = [recs.get(x) for x in re.findall(r"\b[RP]-\d{4}\b", item.get("why") or "") if x != r["id"]]
            return {"question": "Retire this rule?", "context": item.get("why") or "",
                    "subjects": [subject(r)] + [subject(o, f"ALREADY SAID BY {o['id']}") for o in others if o][:1],
                    "evidence": [], "since": since,
                    "choices": [{"action": "accept", "label": "Retire it", "means": "Kept in history; agents stop reading it"},
                                {"action": "decline", "label": "Keep it", "means": "Nothing changes"}]}
        if fk == "tag" and r:
            names = ", ".join(p.get("add", []))
            return {"question": f"Tag this with {names}?", "context": item.get("why") or "",
                    "subjects": [subject(r)], "evidence": [], "since": since,
                    "choices": [{"action": "accept", "label": f"Add the tag {names}",
                                 "means": f"It shows on {names}'s page; nothing else changes"},
                                {"action": "decline", "label": "Don't tag it", "means": "Nothing changes"}]}
    return {"question": it.get("title", ""), "context": it.get("why", ""), "subjects": [], "evidence": [], "since": since,
            "choices": [{"action": a, "label": a.capitalize(), "means": d} for a, d in (it.get("answers") or {}).items()]}
