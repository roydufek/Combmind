"""Remove something for good (v0.30.0, T-0181 / docs/PURGE.md). The brain keeps history on purpose — a record's versions,
every conversation — so "delete" everywhere else means retire, supersede or resolve. This is the exception, for things that
must not be kept at all (a leaked secret, something private said in the wrong place). Run it inside the container:

  docker exec -it brain python -m brain.purge record D-0042                      # the record + all its versions
  docker exec -it brain python -m brain.purge text <thread> --pattern 'hunter2'  # blank matching text in one conversation
  docker exec -it brain python -m brain.purge text <thread> --seq 41             # blank one whole message
  docker exec -it brain python -m brain.purge thread <thread>                    # a whole conversation

Every command shows what it would do and asks before changing anything (--yes skips the question). --backups also cleans the
nightly copies in /data/backups (otherwise they age out on their own: records 14 nights, the archive 2 Sundays).

A purged conversation or pattern is remembered (archive table `purged`), so the collector never brings it back when it
re-reads the session file — but the session file itself is the harness's, on the machine it ran on: delete or edit it there
too if it must be gone everywhere (docs/PURGE.md).
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

REDACTED = "[removed]"


def _archive_tables(con) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS purged(thread TEXT, seq INTEGER, pattern TEXT, at TEXT)")


def rules(con, thread: str) -> list[tuple]:
    """(seq, pattern) rules for a thread — seq -1 + pattern '' = the whole conversation."""
    try:
        return con.execute("SELECT seq, pattern FROM purged WHERE thread=?", (thread,)).fetchall()
    except sqlite3.Error:
        return []


def apply_rules(th: dict, rs: list[tuple]) -> dict | None:
    """Used by archive.store when a conversation is (re)collected: None = purged whole; else its messages with the rules
    applied (the same positions, so nothing is renumbered)."""
    if not rs:
        return th
    if any(seq == -1 and not pat for seq, pat in rs):
        return None
    for i, m in enumerate(th["messages"], 1):
        for seq, pat in rs:
            if seq not in (-1, i):
                continue
            if pat:
                m["text"] = re.sub(pat, REDACTED, m.get("text") or "")
            else:
                m["text"] = REDACTED
    for e in th.get("extra") or []:
        for seq, pat in rs:
            if pat:
                e["text"] = re.sub(pat, REDACTED, e.get("text") or "")
    return th


def _now() -> str:
    import datetime as dt
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


# ── archive ─────────────────────────────────────────────────────────────────────────────────────────
def text_plan(con, thread: str, seq: int | None, pattern: str | None) -> list[tuple[int, int]]:
    """[(seq, matches)] the change would touch."""
    out = []
    q = "SELECT seq, text FROM messages WHERE thread=?" + (" AND seq=?" if seq is not None else "")
    for s, text in con.execute(q, (thread, seq) if seq is not None else (thread,)):
        n = len(re.findall(pattern, text or "")) if pattern else (1 if (text or "") != REDACTED else 0)
        if n:
            out.append((s, n))
    return out


def purge_text(con, thread: str, seq: int | None, pattern: str | None) -> int:
    """Blank matching text (or the whole message at `seq`) in one conversation: the message, its search-index row, its
    meaning vectors (re-made from the new text by the embedder), the owner's side words; and remember the rule."""
    _archive_tables(con)
    n = 0
    for s, text, rowid in con.execute("SELECT seq, text, rowid FROM messages WHERE thread=?" + (" AND seq=?" if seq is not None
                                      else ""), (thread, seq) if seq is not None else (thread,)).fetchall():
        new = re.sub(pattern, REDACTED, text or "") if pattern else REDACTED
        if new == text:
            continue
        con.execute("INSERT INTO messages_fts(messages_fts, rowid, text) VALUES('delete', ?, ?)", (rowid, text))
        con.execute("UPDATE messages SET text=? WHERE rowid=?", (new, rowid))
        con.execute("INSERT INTO messages_fts(rowid, text) VALUES(?, ?)", (rowid, new))
        con.execute("DELETE FROM embeddings WHERE thread=? AND seq=?", (thread, s))
        n += 1
    if pattern:
        for rowid, text in con.execute("SELECT rowid, text FROM owner_extra WHERE thread=?", (thread,)).fetchall():
            con.execute("UPDATE owner_extra SET text=? WHERE rowid=?", (re.sub(pattern, REDACTED, text or ""), rowid))
    con.execute("INSERT INTO purged(thread, seq, pattern, at) VALUES(?, ?, ?, ?)",
                (thread, -1 if seq is None else seq, pattern or "", _now()))
    return n


def purge_thread(con, thread: str) -> int:
    _archive_tables(con)
    n = con.execute("SELECT count(*) FROM messages WHERE thread=?", (thread,)).fetchone()[0]
    con.execute("DELETE FROM messages WHERE thread=?", (thread,))         # the delete trigger removes the search rows
    con.execute("DELETE FROM embeddings WHERE thread=?", (thread,))
    con.execute("DELETE FROM owner_extra WHERE thread=?", (thread,))
    con.execute("UPDATE threads SET title=?, n=0 WHERE id=?", (REDACTED, thread))   # kept as a tombstone: file/size/mtime
    con.execute("INSERT INTO purged(thread, seq, pattern, at) VALUES(?, -1, '', ?)", (thread, _now()))
    return n


# ── records ─────────────────────────────────────────────────────────────────────────────────────────
def purge_record(con, rid: str) -> int:
    n = con.execute("SELECT count(*) FROM versions WHERE id=?", (rid,)).fetchone()[0]
    con.execute("DELETE FROM records WHERE id=?", (rid,))
    con.execute("DELETE FROM versions WHERE id=?", (rid,))
    con.execute("DELETE FROM records_fts WHERE id=?", (rid,))
    return n


def _targets(data: Path, name: str, backups: bool) -> list[Path]:
    live = data / ("archive/archive.db" if name == "archive.db" else name)
    out = [live] if live.is_file() else []
    if backups:
        out += sorted((data / "backups").glob(f"*/{name}"))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m brain.purge", description=__doc__.split("\n\n")[0])
    ap.add_argument("--data", default="/data")
    ap.add_argument("--yes", action="store_true", help="don't ask")
    ap.add_argument("--backups", action="store_true", help="also clean the nightly copies in /data/backups")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record", help="a record and all its versions")
    r.add_argument("id")
    t = sub.add_parser("text", help="text in one conversation (a pattern, or one whole message)")
    t.add_argument("thread")
    t.add_argument("--seq", type=int)
    t.add_argument("--pattern", help="a regular expression; every match becomes [removed]")
    w = sub.add_parser("thread", help="a whole conversation")
    w.add_argument("thread")
    a = ap.parse_args(argv)
    data = Path(a.data)
    if a.cmd == "text" and a.seq is None and not a.pattern:
        ap.error("text: give --seq, --pattern or both")
    if a.cmd == "text" and a.pattern:
        try:
            re.compile(a.pattern)
        except re.error as e:
            ap.error(f"--pattern: {e}")

    name = "records.db" if a.cmd == "record" else "archive.db"
    files = _targets(data, name, a.backups)
    if not files:
        print(f"nothing to do: no {name} under {data}")
        return 1
    live = sqlite3.connect(files[0], timeout=15)
    if a.cmd == "record":
        row = live.execute("SELECT type, project, title FROM records WHERE id=?", (a.id,)).fetchone()
        if not row:
            print(f"no record {a.id}")
            return 1
        print(f"will delete {a.id} ({row[0]}, {row[1]}): {row[2][:100]!r} — every version, and its search entry")
        if (data / "dump" / f"{a.id}.json").is_file():
            print(f"  + its dump file dump/{a.id}.json")
    elif a.cmd == "text":
        plan = text_plan(live, a.thread, a.seq, a.pattern)
        if not plan:
            print("nothing matches")
            return 1
        print(f"will blank text in {len(plan)} message(s) of {a.thread}: " + ", ".join(f"#{s} ({n}×)" for s, n in plan[:20]))
    else:
        n = live.execute("SELECT count(*) FROM messages WHERE thread=?", (a.thread,)).fetchone()[0]
        if not n:
            print(f"no conversation {a.thread}")
            return 1
        print(f"will delete conversation {a.thread} ({n} messages) — kept only as an empty tombstone so it isn't re-collected")
    if len(files) > 1:
        print(f"  + the same in {len(files) - 1} backup cop{'y' if len(files) == 2 else 'ies'}")
    live.close()
    if not a.yes and input("Go ahead? [y/N] ").strip().lower() not in ("y", "yes"):
        print("nothing changed")
        return 1
    for f in files:
        con = sqlite3.connect(f, timeout=15)
        try:
            con.execute("BEGIN IMMEDIATE")
            if a.cmd == "record":
                n = purge_record(con, a.id)
            elif a.cmd == "text":
                n = purge_text(con, a.thread, a.seq, a.pattern)
            else:
                n = purge_thread(con, a.thread)
            fts = "records_fts" if a.cmd == "record" else "messages_fts"
            con.execute(f"INSERT INTO {fts}({fts}) VALUES('optimize')")   # merge the index: the old words leave it too
            con.commit()
            con.execute("VACUUM")                     # the old pages are overwritten, not just marked free
            print(f"{f}: done ({n})")
        except sqlite3.Error as e:
            con.rollback()
            print(f"{f}: skipped ({e})")
        finally:
            con.close()
    if a.cmd == "record":
        (data / "dump" / f"{a.id}.json").unlink(missing_ok=True)
    print(json.dumps({"purged": a.cmd, "target": getattr(a, "id", None) or a.thread}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
