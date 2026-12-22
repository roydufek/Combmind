"""Quote verification (v0.18.0, brain decision 0003 / D-0066): a record that says "the owner said …" is checked WORD FOR WORD
against the owner's own messages in the archive — the brain enforces the rule instead of trusting the agent.

- Normalised before comparing: case, curly quotes/apostrophes, punctuation and whitespace runs (voice transcripts and
  markdown differ in commas, not words). "…" / "..." in a quote splits it into fragments; every fragment must appear in ONE
  owner message — in any order since v0.28.3 (D-0471: agents reorder the comments of a quoted-comment message; the words and
  the single message are what prove it). Parts from different messages are never stitched (D-0469): locate() tells the
  agent where each part is, so it can split the record.
- Only the owner's words count: role user, text, in main threads or side chats (a scheduled task's prompt isn't the owner).
- "Not found" can mean "said in the last few minutes" — the archive catches up every 10 minutes — so a fresh record is
  re-checked later (the nightly gardener); it is never flagged before it has had a day to show up.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

STOP = {"the", "and", "that", "this", "with", "for", "you", "your", "are", "was", "but", "not", "have", "just", "like",
        "what", "can", "its", "it's", "yeah", "okay", "know", "mean", "think", "going", "want", "would", "could", "should",
        "there", "then", "they", "them", "from", "into", "about", "also", "really", "some", "all", "get", "got", "let"}
ELLIPSIS = re.compile(r"\s*(?:\.\.\.|…|\[\.\.\.\]|\[…\])\s*")


def norm(text: str) -> str:
    t = (text or "").lower().replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    t = re.sub(r"[^a-z0-9']+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


MIN_WORDS = 3                 # v0.28.0 (D-0416): "agreed" or "yes" is in hundreds of messages — it proves nothing


def too_short(quote: str) -> bool:
    """A quote with fewer than MIN_WORDS words in all can't show WHAT the owner agreed to."""
    return bool((quote or "").strip()) and sum(len(f.split()) for f in fragments(quote) or [norm(quote)]) < MIN_WORDS


def fragments(quote: str) -> list[str]:
    return [f for f in (norm(p) for p in ELLIPSIS.split(quote or "")) if len(f.split()) >= 2 or len(f) >= 6]


def _fts_words(frags: list[str], k: int = 5) -> list[str]:
    words = {w for f in frags for w in f.split() if len(w) >= 4 and w not in STOP and "'" not in w}
    return sorted(words, key=lambda w: (-len(w), w))[:k]


CONSOLE_SIGNED = re.compile(r" — by .+ in the console \(signed in as [^)]+\)$")


def console_signed(quote: str) -> bool:
    """v0.28.4: an answer the owner gave in the console while signed in (console._owner_words) — their own act, not words in a
    conversation, so it is never searched for in the archive (it was flagged as "not found" a day later)."""
    return bool(CONSOLE_SIGNED.search((quote or "").strip()))


def _all_in(text: str, frags: list[str]) -> bool:
    """v0.28.3 (D-0471): every fragment in this one message, in any order."""
    return all(f in text for f in frags)


def _in_order(text: str, frags: list[str]) -> bool:
    i = 0
    for f in frags:
        j = text.find(f, i)
        if j < 0:
            return False
        i = j + len(f)
    return True


ANSWER = re.compile(r'"((?:[^"\\]|\\.)*)"\s*=\s*"((?:[^"\\]|\\.)*)"', re.S)


def answers(text: str) -> str:
    """v0.28.0 (D-0416): a picked multiple-choice reply ("question"="answer", …) → only the owner's answers (the options
    they picked, or what they typed), never the agent's question."""
    return "\n".join(a for _, a in ANSWER.findall(text or ""))


def check(con: sqlite3.Connection, quote: str) -> dict:
    """{'verified': True, 'where': 'archive:<thread>#<seq>'} | {'verified': False, 'reason': …}."""
    frags = fragments(quote)
    if not frags:
        return {"verified": False, "reason": "no quote to check"}
    words = _fts_words(frags)
    owner_sql = ("SELECT m.thread, m.seq, m.text, m.kind FROM messages m JOIN threads t ON t.id = m.thread "
                 "WHERE m.role = 'user' AND m.kind IN ('text', 'choice') AND t.category IN ('main', 'side')")
    if words:
        rows = con.execute(owner_sql.replace("FROM messages m", "FROM messages_fts JOIN messages m ON m.rowid = messages_fts.rowid")
                           + " AND messages_fts MATCH ? ORDER BY m.ts DESC LIMIT 400",
                           (" AND ".join(f'"{w}"' for w in words),)).fetchall()
    else:                                                    # a quote of only short words: scan recent owner messages
        rows = con.execute(owner_sql + " ORDER BY m.ts DESC LIMIT 4000").fetchall()
    for thread, seq, text, kind in rows:
        if _all_in(norm(answers(text) if kind == "choice" else text), frags):
            return {"verified": True, "where": f"archive:{thread}#{seq}", **({"picked": True} if kind == "choice" else {})}
    hit = _extra(con, frags, words)
    if hit:
        return hit
    return {"verified": False, "reason": "not found word-for-word in the owner's messages (yet — the archive catches up "
                                         "every 10 minutes)"}


def _extra(con: sqlite3.Connection, frags: list[str], words: list[str]) -> dict | None:
    """v0.28.2: the owner's words kept beside the conversations — messages sent mid-turn before v0.28.2 and picked answers
    from before v0.28.0 (archive.owner_extra). `where` points at the conversation message right after it."""
    try:
        sql = ("SELECT e.thread, e.ts, e.kind, e.text FROM owner_extra e JOIN threads t ON t.id = e.thread "
               "WHERE t.category IN ('main', 'side')")
        args: list = []
        if words:
            sql += " AND e.text LIKE ?"
            args.append(f"%{words[0]}%")
        rows = con.execute(sql + " ORDER BY e.ts DESC LIMIT 2000", args).fetchall()
    except sqlite3.Error:                                   # an archive from before v0.28.2
        return None
    for thread, ts, kind, text in rows:
        if _all_in(norm(answers(text) if kind == "choice" else text), frags):
            r = con.execute("SELECT seq FROM messages WHERE thread=? AND ts>=? ORDER BY seq LIMIT 1", (thread, ts)).fetchone() \
                or con.execute("SELECT max(seq) FROM messages WHERE thread=?", (thread,)).fetchone()
            return {"verified": True, "where": f"archive:{thread}#{r[0] if r and r[0] else 1}",
                    **({"picked": True} if kind == "choice" else {"sent_mid_turn": True})}
    return None


def locate(con: sqlite3.Connection, quote: str) -> list[dict]:
    """v0.28.3: for a quote that isn't found as a whole — where each part is on its own ({"part", "where"} or "not found"),
    so the agent can tell "these are from two messages" (split the record) from "these aren't the owner's words"."""
    out = []
    for n, f in enumerate(fragments(quote), 1):
        c = check(con, f)
        out.append({"part": n, "text": f[:60], "where": c["where"] if c.get("verified") else "not found"})
    return out


COVER_HOURS = 36


def covers(con: sqlite3.Connection, when: str) -> bool:
    """v0.26.3 (T-0081 #5): does the archive hold the owner's messages from around `when` (a record's created time)? If not
    — a harness the brain doesn't collect, a time before the brain — a quote can't be checked, so it is never flagged."""
    import datetime as dt
    try:
        t = dt.datetime.fromisoformat((when or "").replace("Z", "+00:00"))
    except ValueError:
        try:
            t = dt.datetime.strptime(when, "%Y-%m-%dT%H:%M:%S%z")
        except (TypeError, ValueError):
            return False
    if t.tzinfo is None:
        t = t.astimezone()
    t = t.astimezone(dt.timezone.utc)
    lo, hi = ((t + dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S") for h in (-COVER_HOURS, COVER_HOURS))
    return con.execute("SELECT 1 FROM messages m JOIN threads t ON t.id = m.thread WHERE m.role = 'user' AND m.kind IN ('text', 'choice') "
                       "AND t.category IN ('main', 'side') AND m.ts >= ? AND m.ts <= ? LIMIT 1", (lo, hi)).fetchone() is not None


def check_in(data: Path, quote: str) -> dict:
    p = Path(data) / "archive" / "archive.db"
    if not p.is_file():
        return {"verified": False, "reason": "no archive"}
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10)
    try:
        return check(con, quote)
    except sqlite3.Error as e:
        return {"verified": False, "reason": f"archive unavailable ({e})"}
    finally:
        con.close()
