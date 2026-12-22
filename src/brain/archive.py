"""The archive — every past conversation, evidence only (brain v2.3, decisions 0002 + D-0005).

Sources: Claude Code session JSONL (`~/.claude/projects` — also T3 Code's Claude threads) and Codex rollouts
(`~/.codex/sessions`), on the brain's host (mounted read-only) or pushed from other machines. Kept: the owner's words in full, assistant replies (not the hidden "thinking"), every tool
call / result as a one-liner, images (→ their description), compaction summaries. Everything is secret-scrubbed BEFORE it is
stored. A thread = one session file; a re-changed file replaces its thread (idempotent).

    elsewhere: python -m brain.archive push --ssh brain-host    (parse + scrub locally, send only changed files)
    in brain: python -m brain.archive receive                    (stdin JSON lines → archive.db)
              python -m brain.archive ingest-local               (the brain host's own sessions, mounted read-only)
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import socket
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from .scrub import scrub

SYSREM = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
NOISE_TAGS = re.compile(r"</?(command-name|command-message|command-args|local-command-stdout|local-command-caveat)>")
MAX_TEXT = 40_000
SCHED = re.compile(r'^\s*<scheduled-task\s+name="([^"]+)"')
CATEGORIES = ("main", "side", "scheduled")                     # the viewer's tabs; subagents = "agent" (collapsed under a parent)


def categorize(kind: str, title: str, project: str, first_user: str) -> tuple[str, str]:
    """Which tab a thread belongs in (owner, 12-09, brain M-0003). Decided SERVER-side from what is stored, so an older collector's feed (which
    parses with its own frozen copy of this module) is classified too. Returns (category, scheduled-task name).
      agent     = a subagent / sidechain (already collapsed under the thread that started it)
      scheduled = the first user message is a Claude scheduled-task wrapper (`<scheduled-task name="…">`)
      main      = the long-running per-project thread: titled after the project, or `<project>_cd` (Claude Desktop era)
      side      = every other thread the owner started"""
    if kind == "subagent":
        return "agent", ""
    m = SCHED.match(first_user or "")
    if m:
        return "scheduled", m.group(1)
    t, p = (title or "").strip().lower(), (project or "").strip().lower()
    if p and t in (p, p + "_cd"):
        return "main", ""
    return "side", ""


PROJECT_FOLDERS = "projects,Documents,code,repos,src,dev,git,workspace"


def project_from_cwd(cwd: str) -> str:
    c = (cwd or "").replace("\\", "/").rstrip("/")
    if "/.t3/scratch" in c:
        return "scratch"                                   # a T3 thread started without a project
    # v0.26.7 (T-0038 in T-0081 #4): where projects live is a setting — the projects folder's real path (BRAIN_PROJECTS_PATH)
    # and folder names that hold projects (BRAIN_PROJECT_FOLDERS); the project is the first folder below one of them
    root = os.environ.get("BRAIN_PROJECTS_PATH", "").replace("\\", "/").rstrip("/")
    if root and (c + "/").startswith(root + "/") and c != root:
        return c[len(root) + 1:].split("/", 1)[0]
    names = [re.escape(n.strip()) for n in os.environ.get("BRAIN_PROJECT_FOLDERS", PROJECT_FOLDERS).split(",") if n.strip()]
    m = re.search(r"/(?:%s)/([^/]+)" % "|".join(names), c) if names else None
    if m:
        return m.group(1)
    return c.rsplit("/", 1)[-1] or "unknown"


def _clean(text: str) -> str:
    text = NOISE_TAGS.sub("", SYSREM.sub("", text or "")).strip()
    return scrub(text[:MAX_TEXT])


def _one_liner(name: str, inp) -> str:
    inp = inp if isinstance(inp, dict) else {}
    for k in ("description", "command", "file_path", "path", "url", "query", "pattern", "prompt", "skill", "name"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return scrub(f"→ {name}: {v.strip().splitlines()[0][:200]}")
    return f"→ {name}"


CHOICE_PREFIXES = ("User has answered your questions:", "Your questions have been answered:")   # v0.28.2: the harness's newer wording
CHOICE_PREFIX = CHOICE_PREFIXES[0]
RELAY_PREFIX = "[T3 Code: the agent in T3 thread"      # v0.28.2: another agent's message, delivered as a user turn — not the owner
RELAY_PREFIXES = (RELAY_PREFIX, "Delegated task node:delegated-task:")   # v0.30.0 (T-0240): a delegated sub-task's report


def is_relay(text: str) -> bool:
    return (text or "").lstrip().startswith(RELAY_PREFIXES)


def _choice(content) -> str:
    """v0.28.0 (D-0416): the reply to an agent's multiple-choice question (Claude Code's AskUserQuestion) — the owner's own
    answer, so it is kept whole as role user / kind choice instead of the one-line tool-result summary."""
    if isinstance(content, list):
        content = "\n".join(x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") == "text")
    t = (content or "").strip() if isinstance(content, str) else ""
    return scrub(t[:MAX_TEXT]) if t.startswith(CHOICE_PREFIXES) else ""


def _result_line(content) -> tuple[str, list[str]]:
    texts, images = [], []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for x in content:
            if isinstance(x, dict) and x.get("type") == "text":
                texts.append(x.get("text", ""))
            elif isinstance(x, dict) and x.get("type") == "image":
                data = (x.get("source") or {}).get("data")
                if data:
                    try:
                        images.append(hashlib.sha256(base64.b64decode(data)).hexdigest())
                    except ValueError:
                        pass
    full = "\n".join(texts).strip()
    first = next((l for l in full.splitlines() if l.strip()), "")
    line = f"← {first[:160]}" + (f"  ({len(full):,} chars)" if len(full) > 200 else "") if full else ""
    return scrub(line), images


def _queued(d: dict) -> str:
    """v0.28.2: a message the owner sent while the agent was working (Claude Code / T3 queue it as an attachment, never as a
    user line) — the prompt text, or ''."""
    a = d.get("attachment")
    if d.get("type") != "attachment" or not isinstance(a, dict) or a.get("type") != "queued_command":
        return ""
    p = a.get("prompt")
    if isinstance(p, list):
        p = "\n".join(x.get("text", "") for x in p if isinstance(x, dict) and x.get("type") == "text")
    return p if isinstance(p, str) else ""


def parse_claude(path: Path, host: str, queued_since: str | None = None) -> dict | None:
    """One Claude Code session file → {thread…, messages:[…], extra:[…]}.

    v0.28.2: messages the owner sent mid-turn (queued) used to be skipped. From `queued_since` on (the time this version
    first ran — earlier ones would shift the message numbers records already cite) they are ordinary owner messages; older
    ones (or all, when `queued_since` is None) go to `extra` — kept for the quote check only, never renumbering anything.
    A message another agent sent (T3's relay) is kind `relay`: shown, read by the curator as such, never the owner's words."""
    msgs, meta = [], {"title": "", "cwd": "", "session": "", "started": "", "ended": "", "sidechain": False}
    titles, extra, queued_in = {}, [], set()
    for ln in open(path, encoding="utf-8", errors="replace"):
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        t = d.get("type")
        if t in ("custom-title", "ai-title"):
            titles[t] = d.get("customTitle") or d.get("aiTitle") or d.get("title") or titles.get(t, "")
            continue
        q = _queued(d)
        if q:
            text, ts = _clean(q), d.get("timestamp", "")
            if text and not is_relay(text):
                if queued_since and ts >= queued_since:
                    msgs.append({"uuid": d.get("uuid"), "ts": ts, "role": "user", "kind": "text", "text": text})
                    queued_in.add(text)
                else:
                    extra.append({"ts": ts, "kind": "queued", "text": text})
            elif text and queued_since and ts >= queued_since:
                msgs.append({"uuid": d.get("uuid"), "ts": ts, "role": "user", "kind": "relay", "text": text})
                queued_in.add(text)
            continue
        if t not in ("user", "assistant") or d.get("isMeta") or d.get("isApiErrorMessage"):
            continue
        meta["session"] = meta["session"] or d.get("sessionId", "")
        meta["cwd"] = meta["cwd"] or d.get("cwd", "")
        meta["sidechain"] = meta["sidechain"] or bool(d.get("isSidechain"))
        ts = d.get("timestamp", "")
        meta["started"] = meta["started"] or ts
        meta["ended"] = ts or meta["ended"]
        content = (d.get("message") or {}).get("content")
        base = {"uuid": d.get("uuid"), "ts": ts}
        if d.get("isCompactSummary"):
            text = content if isinstance(content, str) else " ".join(
                x.get("text", "") for x in content or [] if isinstance(x, dict))
            msgs.append({**base, "role": "user", "kind": "summary", "text": _clean(text)})
            continue
        if isinstance(content, str):
            text = _clean(content)
            if text and t == "user" and text in queued_in:            # v0.28.2: a queued message delivered later as a turn
                queued_in.discard(text)
                continue
            if text:
                msgs.append({**base, "role": t, "kind": "relay" if t == "user" and is_relay(text) else "text", "text": text})
            continue
        for it in content or []:
            if not isinstance(it, dict):
                continue
            k = it.get("type")
            if k == "text":
                text = _clean(it.get("text", ""))
                if text and t == "user" and text in queued_in:
                    queued_in.discard(text)
                    continue
                if text:
                    msgs.append({**base, "role": t, "kind": "relay" if t == "user" and is_relay(text) else "text", "text": text})
            elif k == "image":
                data = (it.get("source") or {}).get("data")
                if data:
                    try:
                        sha = hashlib.sha256(base64.b64decode(data)).hexdigest()
                        msgs.append({**base, "role": t, "kind": "image", "text": "", "image": sha})
                    except ValueError:
                        pass
            elif k == "tool_use":
                msgs.append({**base, "role": "tool", "kind": "tool_call", "text": _one_liner(it.get("name", "?"),
                                                                                         it.get("input")),
                             "tool": it.get("name")})
            elif k == "tool_result":
                picked = _choice(it.get("content"))
                if picked:                     # v0.28.0 (D-0416): the owner's picked answers ARE their words — kept in full
                    msgs.append({**base, "role": "user", "kind": "choice", "text": picked})
                    continue
                line, imgs = _result_line(it.get("content"))
                if line:
                    msgs.append({**base, "role": "tool", "kind": "tool_result", "text": line,
                                 "error": bool(it.get("is_error"))})
                msgs += [{**base, "role": "tool", "kind": "image", "text": "", "image": s} for s in imgs]
    if not msgs:
        return None
    first_user = next((m["text"] for m in msgs if m["role"] == "user" and m["kind"] == "text"), "")
    title = (titles.get("custom-title") or titles.get("ai-title")
             or (first_user.splitlines()[0][:120] if first_user else "") or "(untitled)")
    tid = path.stem if "subagents" in path.parts else (meta["session"] or path.stem)
    parent = path.parent.parent.name if "subagents" in path.parts else ""
    return {"id": tid, "source": "claude", "host": host, "project": project_from_cwd(meta["cwd"]), "title": scrub(title or "(untitled)"),
            "started": meta["started"], "ended": meta["ended"], "kind": "subagent" if parent or meta["sidechain"] else "main",
            "parent": parent, "messages": msgs, "extra": extra}


def parse_codex(path: Path, host: str) -> dict | None:
    msgs, meta = [], {"cwd": "", "id": path.stem, "started": "", "ended": ""}
    for ln in open(path, encoding="utf-8", errors="replace"):
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        p = d.get("payload") or {}
        ts = d.get("timestamp", "")
        if d.get("type") == "session_meta":
            meta.update(cwd=p.get("cwd", ""), id=p.get("id") or p.get("session_id") or path.stem, started=ts)
            continue
        if d.get("type") != "response_item":
            continue
        meta["ended"] = ts
        pt = p.get("type")
        if pt == "message" and p.get("role") in ("user", "assistant"):
            text = "\n".join(x.get("text", "") for x in p.get("content") or [] if isinstance(x, dict))
            text = _clean(text)
            if text and not text.startswith("<environment_context>") and not text.startswith("# AGENTS.md"):
                msgs.append({"uuid": None, "ts": ts, "role": p["role"], "kind": "text", "text": text})
        elif pt in ("function_call", "custom_tool_call", "local_shell_call"):
            args = p.get("arguments") or p.get("input") or p.get("action") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {"command": args}
            if isinstance(args.get("command"), list):
                args = {**args, "command": " ".join(map(str, args["command"]))}
            msgs.append({"uuid": None, "ts": ts, "role": "tool", "kind": "tool_call",
                         "text": _one_liner(p.get("name") or pt, args), "tool": p.get("name") or pt})
        elif pt in ("function_call_output", "custom_tool_call_output"):
            out = p.get("output")
            if isinstance(out, dict):
                out = out.get("content") or out.get("output") or ""
            line, _ = _result_line(out if isinstance(out, (str, list)) else str(out))
            if line:
                msgs.append({"uuid": None, "ts": ts, "role": "tool", "kind": "tool_result", "text": line})
    if not msgs:
        return None
    first_user = next((m["text"] for m in msgs if m["role"] == "user"), "(untitled)")
    return {"id": "codex-" + meta["id"], "source": "codex", "host": host, "project": project_from_cwd(meta["cwd"]),
            "title": first_user.splitlines()[0][:120], "started": meta["started"], "ended": meta["ended"], "kind": "main",
            "parent": "", "messages": msgs}


def session_files(roots: dict[str, Path]):
    """{'claude': root, 'codex': root} → (source, path) for every session file."""
    for source, root in roots.items():
        if str(root).lower() in ("", "none", "-"):
            continue                    # a source switched off (e.g. Codex threads that are imported Claude copies)
        if Path(root).is_dir():
            for p in sorted(Path(root).rglob("*.jsonl")):
                if source == "claude" and "--claude-worktrees-" in str(p):
                    continue
                yield source, p


# ── archive.db ───────────────────────────────────────────────────────────────────────────────────────
def db(data: Path) -> sqlite3.Connection:
    (data / "archive").mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data / "archive" / "archive.db", timeout=15)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=15000")
    con.executescript("""
      CREATE TABLE IF NOT EXISTS threads(id TEXT PRIMARY KEY, source TEXT, host TEXT, project TEXT, title TEXT, started TEXT,
          ended TEXT, kind TEXT, parent TEXT, n INTEGER, file TEXT, size INTEGER, mtime REAL);
      CREATE TABLE IF NOT EXISTS messages(thread TEXT, seq INTEGER, uuid TEXT, ts TEXT, role TEXT, kind TEXT, text TEXT,
          image TEXT, tool TEXT, error INTEGER, PRIMARY KEY(thread, seq));
      CREATE INDEX IF NOT EXISTS threads_ended ON threads(ended);
      CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(text, content='messages', content_rowid='rowid',
          tokenize='porter unicode61 remove_diacritics 2');
      CREATE TRIGGER IF NOT EXISTS m_ai AFTER INSERT ON messages BEGIN
          INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text); END;
      CREATE TRIGGER IF NOT EXISTS m_ad AFTER DELETE ON messages BEGIN
          INSERT INTO messages_fts(messages_fts, rowid, text) VALUES('delete', old.rowid, old.text); END;
      CREATE TABLE IF NOT EXISTS image_descriptions(sha TEXT PRIMARY KEY, text TEXT, model TEXT, seconds REAL, created TEXT);
      -- v0.10.0 meaning search (brain.embed): one float16 vector per eligible message, keyed by position + a hash of the text
      -- (a re-stored thread keeps its vectors; a changed message is re-embedded); embed_meta = which model made them.
      -- v0.12.0: long messages get several overlapping pieces (chunk 0, 1, …); fh = whole-message hash, stamped on every piece.
      CREATE TABLE IF NOT EXISTS embeddings(thread TEXT, seq INTEGER, chunk INTEGER, h TEXT, fh TEXT, vec BLOB,
          PRIMARY KEY(thread, seq, chunk));
      CREATE TABLE IF NOT EXISTS embed_meta(key TEXT PRIMARY KEY, value TEXT);
      -- v0.28.2: the owner's words the conversation view doesn't hold — messages sent mid-turn before this version (adding
      -- them to `messages` would renumber what records cite). Read by the quote check only.
      CREATE TABLE IF NOT EXISTS owner_extra(thread TEXT, ts TEXT, kind TEXT, text TEXT);
      CREATE INDEX IF NOT EXISTS owner_extra_thread ON owner_extra(thread);
      CREATE TABLE IF NOT EXISTS archive_meta(key TEXT PRIMARY KEY, value TEXT);
    """)
    _migrate_categories(con)
    _migrate_embedding_pieces(con)
    _migrate_relays(con)
    return con


def meta_get(con, key: str) -> str:
    r = con.execute("SELECT value FROM archive_meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else ""


def meta_set(con, key: str, value: str) -> None:
    con.execute("INSERT OR REPLACE INTO archive_meta(key, value) VALUES(?, ?)", (key, value))
    con.commit()


def queued_since(con) -> str:
    """v0.28.2: from when mid-turn owner messages join the conversation itself — the first time this version ran here."""
    v = meta_get(con, "queued_since")
    if not v:
        import datetime as _dt
        v = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        con.execute("INSERT OR IGNORE INTO archive_meta(key, value) VALUES('queued_since', ?)", (v,))
        con.commit()
        v = meta_get(con, "queued_since")
    return v


def _migrate_relays(con):
    """v0.28.2: messages another agent sent (T3 relays) were stored as the owner's text — mark them `relay` (same position,
    same text: nothing is renumbered) and drop their meaning vectors (only the owner's and the agents' own text is embedded)."""
    if meta_get(con, "relays_marked") == "2":                 # 1 = v0.28.2 (T3 relays), 2 = v0.30.0 (+ delegated tasks)
        return
    con.execute("BEGIN IMMEDIATE")
    try:
        rows = [r for p in RELAY_PREFIXES for r in con.execute(
            "SELECT thread, seq FROM messages WHERE role='user' AND kind='text' AND text LIKE ?", (p + "%",)).fetchall()]
        con.execute("DELETE FROM owner_extra WHERE " + " OR ".join("text LIKE ?" for _ in RELAY_PREFIXES),
                    [p + "%" for p in RELAY_PREFIXES])
        con.executemany("UPDATE messages SET kind='relay' WHERE thread=? AND seq=?", rows)
        con.executemany("DELETE FROM embeddings WHERE thread=? AND seq=?", rows)
        con.execute("INSERT OR REPLACE INTO archive_meta(key, value) VALUES('relays_marked', '2')")
        con.commit()
    except BaseException:
        con.rollback()
        raise


def _migrate_embedding_pieces(con):
    """v0.12.0: the v0.10 embeddings table (one vector per message) gains `chunk` + `fh`. Every existing vector becomes piece 0
    (its hash is unchanged, so it is reused); fh stays empty, so the worker re-checks each message once and adds the pieces of
    the long ones. One transaction, re-checked under the lock (several processes open archive.db)."""
    if "chunk" in {r[1] for r in con.execute("PRAGMA table_info(embeddings)")}:
        return
    con.execute("BEGIN IMMEDIATE")
    try:
        if "chunk" not in {r[1] for r in con.execute("PRAGMA table_info(embeddings)")}:
            con.execute("""CREATE TABLE embeddings_v12(thread TEXT, seq INTEGER, chunk INTEGER, h TEXT, fh TEXT, vec BLOB,
                           PRIMARY KEY(thread, seq, chunk))""")
            con.execute("INSERT INTO embeddings_v12(thread, seq, chunk, h, fh, vec) SELECT thread, seq, 0, h, NULL, vec FROM embeddings")
            con.execute("DROP TABLE embeddings")
            con.execute("ALTER TABLE embeddings_v12 RENAME TO embeddings")
        con.commit()
    except BaseException:
        con.rollback()
        raise


def _first_user(con, thread: str) -> str:
    r = con.execute("SELECT text FROM messages WHERE thread=? AND role='user' AND kind='text' ORDER BY seq LIMIT 1",
                    (thread,)).fetchone()
    return r[0] if r else ""


def _migrate_categories(con):
    """v0.6.0: threads gain `category` + `task`. Added once and back-filled from the stored first user message; BEGIN IMMEDIATE
    serialises the viewer and `receive` if both open an old db at the same moment."""
    if "category" in {r[1] for r in con.execute("PRAGMA table_info(threads)")}:
        return
    con.execute("BEGIN IMMEDIATE")
    try:
        if "category" not in {r[1] for r in con.execute("PRAGMA table_info(threads)")}:
            con.execute("ALTER TABLE threads ADD COLUMN category TEXT")
            con.execute("ALTER TABLE threads ADD COLUMN task TEXT")
            rows = con.execute("SELECT id, kind, title, project FROM threads").fetchall()
            con.executemany("UPDATE threads SET category=?, task=? WHERE id=?",
                            [(*categorize(k, t, p, _first_user(con, i)), i) for i, k, t, p in rows])
            con.execute("CREATE INDEX IF NOT EXISTS threads_cat ON threads(category, ended)")
        con.commit()
    except BaseException:
        con.rollback()
        raise


def store(con, th: dict, file: str, size: int, mtime: float):
    from . import purge                                   # v0.30.0: what the owner purged stays purged when re-collected
    kept = purge.apply_rules(th, purge.rules(con, th["id"]))
    if kept is None:                                      # the whole conversation: only its tombstone (file/size/mtime)
        con.execute("UPDATE threads SET file=?, size=?, mtime=? WHERE id=?", (file, size, mtime, th["id"]))
        return
    th = kept
    con.execute("DELETE FROM messages WHERE thread=?", (th["id"],))
    con.executemany("INSERT INTO messages(thread, seq, uuid, ts, role, kind, text, image, tool, error) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    [(th["id"], i, m.get("uuid"), m.get("ts"), m["role"], m["kind"], m.get("text", ""), m.get("image"),
                      m.get("tool"), int(bool(m.get("error")))) for i, m in enumerate(th["messages"], 1)])
    if "extra" in th:                                   # v0.28.2 (a collector older than this sends none: keep what's there)
        store_extra(con, th["id"], th["extra"])
    first = next((m.get("text", "") for m in th["messages"] if m["role"] == "user" and m["kind"] == "text"), "")
    cat, task = categorize(th["kind"], th["title"], th["project"], first)
    con.execute("INSERT OR REPLACE INTO threads(id, source, host, project, title, started, ended, kind, parent, n, file, size, "
                "mtime, category, task) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (th["id"], th["source"], th["host"], th["project"], th["title"], th["started"], th["ended"], th["kind"],
                 th["parent"], len(th["messages"]), file, size, mtime, cat, task))


def store_extra(con, thread: str, extra: list[dict]) -> None:
    con.execute("DELETE FROM owner_extra WHERE thread=?", (thread,))
    con.executemany("INSERT INTO owner_extra(thread, ts, kind, text) VALUES(?,?,?,?)",
                    [(thread, e.get("ts", ""), e.get("kind", "queued"), e.get("text", "")) for e in extra])


def backfill_extra(con, roots: dict[str, Path], host: str) -> int:
    """v0.28.2, once: the owner's mid-turn messages from every session file already collected — into owner_extra only (the
    conversations themselves are not re-stored, so nothing is renumbered). Also the full text of picked answers that were
    stored as one-line tool results before v0.28.0."""
    n = 0
    for source, p in session_files(roots):
        if source != "claude":
            continue
        try:
            th = parse_claude(p, host)               # queued_since=None: every mid-turn message lands in extra
        except OSError:
            continue
        if not th:
            continue
        extra = list(th["extra"]) + [{"ts": m.get("ts", ""), "kind": "choice", "text": m["text"]}
                                     for m in th["messages"] if m["kind"] == "choice"]
        con.execute("BEGIN")
        store_extra(con, th["id"], extra)
        con.commit()
        n += len(extra)
    return n


def known(con, host: str) -> dict[str, tuple[int, float]]:
    return {r[0]: (r[1], r[2]) for r in con.execute("SELECT file, size, mtime FROM threads WHERE host=?", (host,))}


def changed_threads(roots: dict[str, Path], host: str, already: dict, queued_since: str | None = None):
    """Parse only files whose size/mtime differ from what the archive has. Yields (thread, file, size, mtime)."""
    for source, p in session_files(roots):
        st = p.stat()
        key = f"{source}:{p.as_posix()}"
        if already.get(key) == (st.st_size, round(st.st_mtime, 3)):
            continue
        th = parse_claude(p, host, queued_since) if source == "claude" else parse_codex(p, host)
        if th:
            yield th, key, st.st_size, round(st.st_mtime, 3)


def receive(stream, data: Path) -> str:
    con = db(data)
    n = m = 0
    for ln in stream:
        if not ln.strip():
            continue
        rec = json.loads(ln)
        con.execute("BEGIN")
        store(con, rec["thread"], rec["file"], rec["size"], rec["mtime"])
        con.commit()
        n += 1
        m += len(rec["thread"]["messages"])
    return f"stored {n} threads ({m} messages); archive holds {con.execute('SELECT count(*) FROM threads').fetchone()[0]} threads"


# ── queries (brain search + the chat viewer) ─────────────────────────────────────────────────────────
def _private_clause(private: set[str], include_private: bool, alias="t"):
    if include_private or not private:
        return "", []
    sql = "".join(f" AND {alias}.project != ? AND {alias}.project NOT LIKE ?" for _ in private)
    return sql, [x for p in sorted(private) for x in (p, p + "-%")]


# How much each kind of message counts in archive search (v0.9.0, D-0055). bm25 is NEGATIVE (lower = better), so a weight
# above 1 pushes a hit up. The owner's own words only count as theirs in main threads and side chats (a scheduled run's prompt
# or a helper agent's instructions are also role "user").
WEIGHTS = {"owner": 1.6, "answer": 1.3, "summary": 1.4, "other_user": 0.8, "tool": 0.5}
ROLES = ("owner", "assistant", "tool", "summary")


def _weight(role: str, kind: str, category: str) -> float:
    if kind == "summary":
        return WEIGHTS["summary"]
    if role == "user":
        return WEIGHTS["owner"] if category in ("main", "side") else WEIGHTS["other_user"]
    if role == "assistant":
        return WEIGHTS["answer"]
    return WEIGHTS["tool"]


def search(con, q: str, n=10, private=frozenset(), include_private=False, project=None, before=None, role: str = "",
           per_thread: int = 1) -> list[dict]:
    """Archive search (v0.9.0): every word first; if that finds fewer than `n` conversations, fill up with ANY-word matches
    (labelled match='partial'). Best hit(s) per conversation, weighted by who wrote it. role: owner | assistant | tool | summary."""
    from .index import fts_query
    psql, pp = _private_clause(set(private), include_private)
    extra, ep = "", []
    if project:
        extra, ep = " AND t.project = ?", [project]
    if role == "owner":
        extra += " AND m.role = 'user' AND m.kind = 'text' AND t.category IN ('main', 'side')"
    elif role == "assistant":
        extra += " AND m.role = 'assistant'"
    elif role == "tool":
        extra += " AND m.role = 'tool'"
    elif role == "summary":
        extra += " AND m.kind = 'summary'"
    out, per = [], {}
    for mode, label in (("and", "all"), ("or", "partial")):
        fq = fts_query(q, mode) or ""
        if not fq or len({h["thread"] for h in out}) >= n:
            continue
        rows = con.execute(f"""
            SELECT m.thread, m.seq, m.ts, m.role, m.kind, snippet(messages_fts, 0, '[', ']', ' … ', 20), t.title, t.project,
                   bm25(messages_fts) AS score, t.category
            FROM messages_fts JOIN messages m ON m.rowid = messages_fts.rowid JOIN threads t ON t.id = m.thread
            WHERE messages_fts MATCH ?{psql}{extra} ORDER BY score LIMIT ?""", [fq] + pp + ep + [n * 40]).fetchall()
        ranked = sorted(rows, key=lambda r: r[8] * _weight(r[3], r[4], r[9] or ""))
        seen = {(h["thread"], h["seq"]) for h in out}
        for r in ranked:
            if (r[0], r[1]) in seen or per.get(r[0], 0) >= per_thread:
                continue
            if len({h["thread"] for h in out} | {r[0]}) > n:
                break
            per[r[0]] = per.get(r[0], 0) + 1
            out.append({"id": f"archive:{r[0]}#{r[1]}", "tier": "archive", "thread": r[0], "seq": r[1],
                        "date": (r[2] or "")[:10], "role": "summary" if r[4] == "summary" else "owner" if r[3] == "user"
                        and (r[9] or "") in ("main", "side") and r[4] == "text" else r[3], "kind": r[4], "snippet": r[5],
                        "thread_title": r[6], "project": r[7],
                        "category": r[9], "match": label})
    return out


def hit(con, thread: str, seq: int, match: str, piece: int = 0) -> dict | None:
    """One message as a search hit (the same shape `search` returns) — for hits found by meaning, which have no keyword
    snippet: the part of the message that matched (`piece` of a long message, v0.12.0), else its start."""
    r = con.execute("""SELECT m.ts, m.role, m.kind, m.text, t.title, t.project, t.category FROM messages m
                         JOIN threads t ON t.id = m.thread WHERE m.thread = ? AND m.seq = ?""", (thread, seq)).fetchone()
    if not r:
        return None
    from .embed import STEP
    raw = r[3] or ""
    start = piece * STEP if 0 < piece * STEP < len(raw) else 0
    text = ("… " if start else "") + re.sub(r"\s+", " ", raw[start:]).strip()
    return {"id": f"archive:{thread}#{seq}", "tier": "archive", "thread": thread, "seq": seq, "date": (r[0] or "")[:10],
            "role": "summary" if r[2] == "summary" else "owner" if r[1] == "user" and (r[6] or "") in ("main", "side")
            and r[2] == "text" else r[1], "kind": r[2], "snippet": text[:240] + (" …" if len(text) > 240 else ""),
            "thread_title": r[4], "project": r[5], "category": r[6], "match": match}


def hybrid_search(con, q: str, n=10, private=frozenset(), include_private=False, project=None, role: str = "") -> list[dict]:
    """v0.10.0: keyword ranking + meaning ranking (brain.embed), fused per conversation. Falls back to keyword search alone
    when meaning search is off or unavailable. match: all | partial (keyword) · +meaning (both) · meaning (meaning only)."""
    from . import embed
    depth = max(n, 20)
    keyword = search(con, q, depth, private, include_private, project, role=role)
    meaning = embed.meaning_hits(con, q, depth, private, include_private, project, role)
    if not meaning:
        return keyword[:n]
    by_key = {(h["thread"], h["seq"]): h for h in keyword}
    piece_of = {(m[0], m[1]): (m[3] if len(m) > 3 else 0) for m in meaning}
    out = []
    for th, seq, how in embed.fuse(keyword, meaning, n):
        h = by_key.get((th, seq))
        h = dict(h, match=how) if h else hit(con, th, seq, how, piece_of.get((th, seq), 0))
        if h:
            out.append(h)
    return out


CONTEXT_DEFAULT, CONTEXT_MAX, CONTEXT_TRIM = 10, 50, 3000


def context(con, thread: str, seq: int, before: int = CONTEXT_DEFAULT, after: int = CONTEXT_DEFAULT,
            private=frozenset(), include_private=False) -> dict:
    """The messages around one archive hit (v0.9.0, "10 + id + 10"): `before`/`after` capped at CONTEXT_MAX each; page
    further by calling again from the edge. A single message (0/0) comes back whole; in a window each is trimmed to
    CONTEXT_TRIM chars (open that one with 0/0 for all of it)."""
    t = con.execute("SELECT id, title, project, category, n, started, ended FROM threads WHERE id = ?", (thread,)).fetchone()
    if not t:
        return {"error": f"no archived conversation {thread}"}
    if not include_private and (t[2] in private or any(t[2].startswith(p + "-") for p in private)):
        return {"error": f"{thread} belongs to a private project — pass include_private=true if the owner asked for it"}
    before, after = max(0, min(int(before), CONTEXT_MAX)), max(0, min(int(after), CONTEXT_MAX))
    lo, hi = max(1, seq - before), seq + after
    rows = con.execute("""SELECT m.seq, m.ts, m.role, m.kind, m.text, d.text FROM messages m
                          LEFT JOIN image_descriptions d ON d.sha = m.image WHERE m.thread = ? AND m.seq BETWEEN ? AND ?
                          ORDER BY m.seq""", (thread, lo, hi)).fetchall()
    whole = before == 0 and after == 0
    msgs = []
    for r in rows:
        text = r[4] or (f"[image] {r[5]}" if r[5] else "")
        if not whole and len(text) > CONTEXT_TRIM:
            text = text[:CONTEXT_TRIM] + f" … [trimmed, {len(r[4])} chars — get with before=0, after=0 for all of it]"
        who = "summary" if r[3] == "summary" else "owner" if r[2] == "user" and (t[3] or "") in ("main", "side") \
            and r[3] == "text" else r[2]
        msgs.append({"seq": r[0], "ts": r[1], "role": who, "kind": r[3], "text": text, **({"hit": True} if r[0] == seq else {})})
    return {"id": f"archive:{thread}#{seq}", "thread": thread, "title": t[1], "project": t[2], "category": t[3],
            "total_messages": t[4], "from_seq": rows[0][0] if rows else None, "to_seq": rows[-1][0] if rows else None,
            "more_before": bool(rows) and rows[0][0] > 1, "more_after": bool(rows) and rows[-1][0] < (t[4] or 0),
            "messages": msgs,
            "next": "evidence, not truth — records/docs outrank it. Read further with get(id of an edge message, before=…/after=…)."}


def threads(con, q="", project=None, private=frozenset(), include_private=False, before=None, limit=50, kind="main",
            category=None):
    psql, pp = _private_clause(set(private), include_private)
    where, p = "WHERE 1=1" + psql, list(pp)
    if kind:
        where += " AND t.kind = ?"; p.append(kind)
    if category:
        where += " AND t.category = ?"; p.append(category)
    if project:
        where += " AND t.project = ?"; p.append(project)
    if q:
        where += " AND t.title LIKE ?"; p.append(f"%{q}%")
    if before:                                                   # keyset: (ended, id) < cursor
        e, i = before.split("|", 1)
        where += " AND (t.ended < ? OR (t.ended = ? AND t.id < ?))"; p += [e, e, i]
    rows = con.execute(f"SELECT t.id, t.title, t.project, t.started, t.ended, t.n, t.source, t.kind, t.category, t.task "
                       f"FROM threads t {where} ORDER BY t.ended DESC, t.id DESC LIMIT ?", p + [limit]).fetchall()
    return [{"id": r[0], "title": r[1], "project": r[2], "started": r[3], "ended": r[4], "n": r[5], "source": r[6],
             "kind": r[7], "category": r[8], "task": r[9]} for r in rows]


def category_counts(con, q="", project=None, private=frozenset(), include_private=False) -> dict[str, int]:
    """Thread counts per viewer tab under the same filters as `threads` (subagents excluded, like the list)."""
    psql, pp = _private_clause(set(private), include_private)
    where, p = "WHERE t.kind = 'main'" + psql, list(pp)
    if project:
        where += " AND t.project = ?"; p.append(project)
    if q:
        where += " AND t.title LIKE ?"; p.append(f"%{q}%")
    got = dict(con.execute(f"SELECT t.category, count(*) FROM threads t {where} GROUP BY t.category", p).fetchall())
    return {c: got.get(c, 0) for c in CATEGORIES}


def window(con, thread: str, around: int | None = None, after: int | None = None, before: int | None = None, limit=100):
    """Keyset pagination over one thread's messages (constant cost at any depth)."""
    cols = "m.seq, m.ts, m.role, m.kind, m.text, m.image, m.tool, m.error, d.text"
    base = f"SELECT {cols} FROM messages m LEFT JOIN image_descriptions d ON d.sha = m.image WHERE m.thread = ?"
    if after is not None:
        rows = con.execute(base + " AND m.seq > ? ORDER BY m.seq LIMIT ?", (thread, after, limit)).fetchall()
    elif before is not None:
        rows = con.execute(base + " AND m.seq < ? ORDER BY m.seq DESC LIMIT ?", (thread, before, limit)).fetchall()[::-1]
    else:
        a = around or 1
        up = con.execute(base + " AND m.seq < ? ORDER BY m.seq DESC LIMIT ?", (thread, a, limit // 2)).fetchall()[::-1]
        down = con.execute(base + " AND m.seq >= ? ORDER BY m.seq LIMIT ?", (thread, a, limit - len(up))).fetchall()
        rows = up + down
    return [{"seq": r[0], "ts": r[1], "role": r[2], "kind": r[3], "text": r[4], "image": r[5], "tool": r[6],
             "error": bool(r[7]), "image_description": r[8]} for r in rows]


# ── CLI ──────────────────────────────────────────────────────────────────────────────────────────────
def rescrub(con, dry_run: bool = True) -> dict:
    """Run today's scrub() over everything ALREADY stored (v0.9.0, L-0193): message text, thread titles, screenshot
    descriptions; then rebuild the full-text index (UPDATEs bypass the FTS triggers). One transaction. Prints no content."""
    changed = {"messages": 0, "titles": 0, "image_descriptions": 0}
    con.execute("BEGIN IMMEDIATE")
    try:
        for table, key, col in (("messages", "rowid", "text"), ("threads", "id", "title"), ("image_descriptions", "sha", "text")):
            name = {"messages": "messages", "threads": "titles", "image_descriptions": "image_descriptions"}[table]
            for k, v in con.execute(f"SELECT {key}, {col} FROM {table} WHERE {col} IS NOT NULL AND {col} != ''").fetchall():
                new = scrub(v)
                if new != v:
                    changed[name] += 1
                    if not dry_run:
                        con.execute(f"UPDATE {table} SET {col} = ? WHERE {key} = ?", (new, k))
        if not dry_run and changed["messages"]:
            con.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        con.execute("ROLLBACK" if dry_run else "COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return changed | {"dry_run": dry_run}


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pu = sub.add_parser("push")
    pu.add_argument("--ssh", required=True)
    pu.add_argument("--host", default=socket.gethostname().split(".")[0].lower())
    pu.add_argument("--claude", default=str(Path.home() / ".claude" / "projects"))
    pu.add_argument("--codex", default=str(Path.home() / ".codex" / "sessions"))
    sub.add_parser("receive")
    rs = sub.add_parser("rescrub", help="re-apply the current scrubber to the stored archive (default: dry run)")
    rs.add_argument("--apply", action="store_true")
    k = sub.add_parser("known"); k.add_argument("--host", required=True)
    # emit: parse + scrub → JSON lines on stdout. On a host it can run in a throwaway container AS the sessions' user (the
    # session files are mode 600), --network none, sources read-only; its output is piped into `receive` in the brain container.
    em = sub.add_parser("emit")
    em.add_argument("--host", required=True)
    em.add_argument("--claude", default="/src/claude")
    em.add_argument("--codex", default="/src/codex")
    em.add_argument("--known", default="-", help="JSON from `known` (file, or - for stdin)")
    a = ap.parse_args()
    data = Path(os.environ.get("BRAIN_DATA", "/data"))
    if a.cmd == "rescrub":
        print(json.dumps(rescrub(db(data), dry_run=not a.apply)))
    elif a.cmd == "known":
        print(json.dumps(known(db(data), a.host)))
    elif a.cmd == "receive":
        print(receive(sys.stdin, data))
    elif a.cmd == "emit":
        raw = sys.stdin.read() if a.known == "-" else Path(a.known).read_text()
        already = {k: tuple(v) for k, v in json.loads(raw or "{}").items()}
        n = 0
        for th, f, size, mtime in changed_threads({"claude": Path(a.claude), "codex": Path(a.codex)}, a.host, already):
            sys.stdout.write(json.dumps({"thread": th, "file": f, "size": size, "mtime": mtime}) + "\n")
            n += 1
        print(f"emitted {n} changed threads from {a.host}", file=sys.stderr)
    elif a.cmd == "push":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        already = {k: tuple(v) for k, v in json.loads(subprocess.run(
            ["ssh", "-o", "BatchMode=yes", a.ssh, f"docker exec brain python -m brain.archive known --host {a.host}"],
            capture_output=True, text=True, check=True, creationflags=flags).stdout or "{}").items()}
        proc = subprocess.Popen(["ssh", "-o", "BatchMode=yes", a.ssh, "docker exec -i brain python -m brain.archive receive"],
                                stdin=subprocess.PIPE, stdout=sys.stdout, stderr=sys.stderr, creationflags=flags)
        n = 0
        for th, f, size, mtime in changed_threads({"claude": Path(a.claude), "codex": Path(a.codex)}, a.host, already):
            proc.stdin.write((json.dumps({"thread": th, "file": f, "size": size, "mtime": mtime}) + "\n").encode())
            n += 1
        proc.stdin.close()
        rc = proc.wait()
        print(f"pushed {n} changed threads from {a.host} (rc {rc})", file=sys.stderr)
        sys.exit(rc)


if __name__ == "__main__":
    main()
