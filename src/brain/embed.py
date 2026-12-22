"""Meaning search for the conversation archive (v0.10.0, brain D-0056/D-0057, test results F-0093).

Every conversation message worth finding (the owner's words and the answers in main threads and side chats, plus compaction
summaries — the same set the 2026-12-12 test scored) gets a vector from an embedding server, stored next to it in archive.db.
Search then fuses the keyword ranking with the meaning ranking (reciprocal rank fusion), so a question worded differently from
the answer still finds it, and exact terms (error strings, names, ids) still win through the keyword side.

The server is anything with the OpenAI-style `POST /v1/embeddings`: Ollama, llama.cpp `llama-server`, TEI, a hosted API.
    BRAIN_EMBED_URL    builtin (v0.16.1: llama.cpp's llama-server INSIDE this image, CPU, model fetched once into
                       /data/models) · http://ollama:11434/v1 (your own Ollama — a GPU makes it fast) · unset = keyword only
    BRAIN_EMBED_MODEL  e.g. qwen3-embedding:0.6b — sent to the server AND recorded with the vectors: a different name wipes the
                       vectors and re-embeds everything (vectors from two models can't be mixed). Two servers running the same
                       model file (Ollama on a GPU for the first import, llama-server on CPU after) → give both the same name.
    BRAIN_EMBED_QUERY_PREFIX / BRAIN_EMBED_DOC_PREFIX   override the model's instruction prefixes (known: qwen3, nomic).

Private projects (e.g. health) are embedded like the rest (v0.10.2) — search keeps them hidden from other projects. Point
BRAIN_EMBED_URL at a server you trust with ALL your text (ours runs on the same box). `Embedder(private=…)` can still
exclude projects from embedding.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np

log = logging.getLogger("brain.embed")

MAX_CHARS = 2000            # one piece = what the test embedded; ~700 tokens — inside any server's batch
STEP = 1800                 # v0.12.0: long messages are embedded in overlapping pieces 0–2000, 1800–3800, … (200 overlap, so a
MAX_PIECES = 40             #   sentence cut at one boundary is whole in the next piece); all point at the SAME message
BATCH = 16
PENDING_CHUNK = 256
RRF_K = 60                  # reciprocal rank fusion constant (the test used 60)
PREFIXES = {                # (query, document) instruction prefixes per model family, as their model cards document
    "qwen3": ("Instruct: Given a question, retrieve the conversation message that answers it\nQuery: ", ""),
    "nomic": ("search_query: ", "search_document: "),
}
ELIGIBLE = ("t.category IN ('main', 'side') AND ((m.role IN ('user', 'assistant') AND m.kind = 'text') OR m.kind = 'summary') "
            "AND length(m.text) >= 40")


# v0.16.1 (brain decision 0003): the embedding server ships inside the brain image — one container, nothing to manage.
BUILTIN = {"model": "qwen3-embedding:0.6b",                    # same name Ollama uses → vectors stay valid if you switch
           "file": "Qwen3-Embedding-0.6B-Q8_0.gguf",
           "url": "https://huggingface.co/Qwen/Qwen3-Embedding-0.6B-GGUF/resolve/main/Qwen3-Embedding-0.6B-Q8_0.gguf",
           "sha256": "06507c7b42688469c4e7298b0a1e16deff06caf291cf0a5b278c308249c3e439"}
BUILTIN_PORT = 8781
LLAMA_SERVER = Path(os.environ.get("BRAIN_LLAMA_SERVER", "/opt/llama/llama-server"))


def builtin() -> bool:
    return os.environ.get("BRAIN_EMBED_URL", "").strip().lower() == "builtin"


def settings() -> tuple[str, str]:
    if builtin():
        return f"http://127.0.0.1:{BUILTIN_PORT}/v1", os.environ.get("BRAIN_EMBED_MODEL", "").strip() or BUILTIN["model"]
    return os.environ.get("BRAIN_EMBED_URL", "").strip().rstrip("/"), os.environ.get("BRAIN_EMBED_MODEL", "").strip()


class BuiltinServer:
    """Runs llama-server as a child process on 127.0.0.1 (never published), restarting it if it dies. The model file is
    downloaded once into /data/models and checked against its pinned SHA-256 (a bad download is thrown away)."""

    def __init__(self, data: Path, threads: int | None = None):
        self.path = data / "models" / BUILTIN["file"]
        self.threads = threads or int(os.environ.get("BRAIN_EMBED_THREADS", "4"))   # v0.24.11: 2 → 4 (a 6-core host; agents mostly wait on the network)
        self.status: dict = {"engine": "builtin llama-server", "model_file": BUILTIN["file"], "state": "starting",
                             "restarts": 0, "last_error": None}
        self.proc = None

    def ensure_model(self):
        if self.path.is_file() and self.path.stat().st_size > 0:
            return
        self.status["state"] = "downloading the model (~640 MB, once)"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_suffix(".part")
        h = hashlib.sha256()
        with urllib.request.urlopen(BUILTIN["url"], timeout=60) as r, open(part, "wb") as f:
            while chunk := r.read(1 << 20):
                h.update(chunk)
                f.write(chunk)
        if h.hexdigest() != BUILTIN["sha256"]:
            part.unlink(missing_ok=True)
            raise RuntimeError("model download failed its SHA-256 check — discarded, will retry")
        os.replace(part, self.path)

    def command(self) -> list[str]:
        # v0.24.11: TWO slots (-c is shared, so 8192 keeps 4096 per slot). With one slot a search/brief/duplicate check queued
        # behind the background job's batch — measured 12-17: idle lookup 0.1 s, during a batch it timed out after 120 s
        # (the app's limit is 20 s). The background job now sends one piece per request, so a second slot is always free.
        return [str(LLAMA_SERVER), "-m", str(self.path), "--embedding", "--pooling", "last", "-c", "8192", "-b", "4096",
                "-ub", "4096", "--parallel", "2", "--threads", str(self.threads), "--host", "127.0.0.1",
                "--port", str(BUILTIN_PORT), "--no-webui"]

    def run(self, stop: threading.Event):
        import subprocess
        backoff = 5.0
        while not stop.is_set():
            t0 = time.time()
            try:
                self.ensure_model()
                self.status["state"] = "running"
                env = {**os.environ, "LD_LIBRARY_PATH": str(LLAMA_SERVER.parent)}
                log_path = self.path.parent / "llama-server.log"          # a file, not a pipe: an unread pipe fills and hangs it
                with open(log_path, "wb") as logf:
                    self.proc = subprocess.Popen(self.command(), env=env, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf)
                t0 = time.time()                                   # the server's own uptime starts now
                while self.proc.poll() is None and not stop.is_set():
                    stop.wait(2)
                if stop.is_set():
                    self.proc.terminate()
                    break
                err = log_path.read_bytes()[-4000:].decode("utf-8", "replace").strip().splitlines()[-3:]
                raise RuntimeError(f"llama-server exited ({self.proc.returncode}): {' | '.join(err)}"[:300])
            except Exception as e:                                 # noqa: BLE001 — shown on Health; keyword search keeps working
                self.status.update(state="retrying", last_error=f"{type(e).__name__}: {e}"[:300])
                self.status["restarts"] += 1
                log.warning("builtin embedding server: %s — retry in %.0fs", self.status["last_error"], backoff)
                if time.time() - t0 > 600:
                    backoff = 5.0                                  # it ran a good while: a fresh failure, not a crash loop
                stop.wait(backoff)
                backoff = min(backoff * 2, 600)


def prefixes(model: str) -> tuple[str, str]:
    q, d = next((v for k, v in PREFIXES.items() if k in model.lower()), ("", ""))
    return os.environ.get("BRAIN_EMBED_QUERY_PREFIX", q), os.environ.get("BRAIN_EMBED_DOC_PREFIX", d)


def text_hash(model: str, text: str) -> str:
    """Hash of ONE piece (its first MAX_CHARS) — piece 0's equals the v0.10 per-message hash, so those vectors are reused."""
    return hashlib.sha1(f"{model}\0{(text or '')[:MAX_CHARS]}".encode("utf-8", "replace")).hexdigest()[:16]


def msg_hash(model: str, text: str) -> str:
    """Hash of the WHOLE message: when it changes, the message's pieces are re-checked."""
    return hashlib.sha1(f"{model}\0pieces\0{text or ''}".encode("utf-8", "replace")).hexdigest()[:16]


def pieces(text: str) -> list[str]:
    """The overlapping pieces of a message (one for anything up to MAX_CHARS)."""
    t = text or ""
    out, i = [t[:MAX_CHARS]], STEP
    while i + (MAX_CHARS - STEP) < len(t) and len(out) < MAX_PIECES:
        out.append(t[i:i + MAX_CHARS])
        i += STEP
    return out


def _private_sql(private) -> tuple[str, list]:
    sql = "".join(" AND t.project != ? AND t.project NOT LIKE ?" for _ in private)
    return sql, [x for p in sorted(private) for x in (p, p + "-%")]


def call(url: str, model: str, texts: list[str], timeout: float = 300) -> np.ndarray:
    """POST {url}/embeddings → L2-normalised float32 rows, in input order."""
    body = json.dumps({"model": model, "input": texts, "encoding_format": "float"}).encode()
    req = urllib.request.Request(f"{url}/embeddings", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.load(r)["data"]
    vecs = [d["embedding"] for d in sorted(data, key=lambda d: d.get("index", 0))]
    v = np.asarray(vecs, dtype=np.float32)
    if v.ndim != 2 or len(v) != len(texts):
        raise ValueError(f"embedding server returned {v.shape} for {len(texts)} texts")
    return v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-12)


# ── the worker: fills in missing vectors, forever ──────────────────────────────────────────────────────
class Embedder:
    def __init__(self, data: Path, url: str, model: str, private=frozenset, idle: float = 60):
        """private: a callable returning the current private projects (the index learns them from the mirror manifests)."""
        self.data, self.url, self.model, self._private, self.idle = Path(data), url, model, private, idle
        self.doc_prefix = prefixes(model)[1]
        self.status: dict = {"model": model, "embedded": None, "pending": None, "last_error": None}
        self.vectors_done = 0

    @property
    def private(self) -> frozenset:
        return frozenset(self._private())

    def _con(self) -> sqlite3.Connection:
        from . import archive
        con = archive.db(self.data)
        con.create_function("fhash", 1, lambda t: msg_hash(self.model, t), deterministic=True)
        return con

    def ensure_model(self, con):
        """A different model than the stored vectors' → wipe them (they can't be compared with the new model's)."""
        row = con.execute("SELECT value FROM embed_meta WHERE key = 'model'").fetchone()
        if row and row[0] == self.model:
            return
        n = con.execute("SELECT count(*) FROM embeddings").fetchone()[0]
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM embeddings")
        con.execute("INSERT OR REPLACE INTO embed_meta(key, value) VALUES('model', ?)", (self.model,))
        con.commit()
        if n:
            log.warning("embedding model changed (%s → %s): %d vectors dropped, re-embedding", row and row[0], self.model, n)

    def pending(self, con, limit: int = PENDING_CHUNK) -> list[tuple[str, int, str]]:
        """Messages whose pieces aren't all current: no piece 0 yet, or the whole-message hash on piece 0 doesn't match."""
        psql, pp = _private_sql(self.private)
        return con.execute(f"""SELECT m.thread, m.seq, m.text FROM messages m JOIN threads t ON t.id = m.thread
                               LEFT JOIN embeddings e ON e.thread = m.thread AND e.seq = m.seq AND e.chunk = 0
                               WHERE {ELIGIBLE}{psql} AND (e.fh IS NULL OR e.fh != fhash(m.text)) LIMIT ?""",
                           pp + [limit]).fetchall()

    def count_pending(self, con) -> int:
        psql, pp = _private_sql(self.private)
        return con.execute(f"""SELECT count(*) FROM messages m JOIN threads t ON t.id = m.thread
                               LEFT JOIN embeddings e ON e.thread = m.thread AND e.seq = m.seq AND e.chunk = 0
                               WHERE {ELIGIBLE}{psql} AND (e.fh IS NULL OR e.fh != fhash(m.text))""", pp).fetchone()[0]

    def cleanup(self, con) -> int:
        """Drop vectors whose message is gone or no longer eligible (thread shortened, re-categorised, made private)."""
        psql, pp = _private_sql(self.private)
        con.execute("BEGIN IMMEDIATE")
        cur = con.execute(f"""DELETE FROM embeddings WHERE NOT EXISTS (SELECT 1 FROM messages m JOIN threads t ON t.id = m.thread
                              WHERE m.thread = embeddings.thread AND m.seq = embeddings.seq AND {ELIGIBLE}{psql})""", pp)
        con.commit()
        return cur.rowcount

    def step(self) -> int:
        """Bring up to PENDING_CHUNK messages fully up to date: embed only the pieces whose text changed or that are missing
        (an unchanged piece keeps its vector), drop surplus pieces, then stamp the whole-message hash. Returns how many
        messages were processed (self.vectors_done counts the vectors actually embedded)."""
        con = self._con()
        try:
            self.ensure_model(con)
            msgs = self.pending(con)
            if not msgs:
                return 0
            have: dict = {}
            keys = [(th, seq) for th, seq, _ in msgs]
            for i in range(0, len(keys), 400):
                part = keys[i:i + 400]
                ph = ",".join("(?,?)" for _ in part)
                for th, seq, c, h in con.execute(f"SELECT thread, seq, chunk, h FROM embeddings WHERE (thread, seq) IN "
                                                 f"(VALUES {ph})", [x for k in part for x in k]):
                    have.setdefault((th, seq), {})[c] = h
            todo, stamps = [], []
            for th, seq, text in msgs:
                ps = pieces(text)
                old = have.get((th, seq), {})
                for c, p in enumerate(ps):
                    h = text_hash(self.model, p)
                    if old.get(c) != h:
                        todo.append((th, seq, c, h, p))
                stamps.append((th, seq, len(ps), msg_hash(self.model, text)))
            rows = []
            for i in range(0, len(todo), BATCH):
                part = todo[i:i + BATCH]
                # v0.24.11: ONE piece per request — a multi-input request fills every server slot, so interactive lookups wait
                vecs = [call(self.url, self.model, [self.doc_prefix + p])[0] for *_, p in part]
                rows += [(th, seq, c, h, v.astype(np.float16).tobytes()) for (th, seq, c, h, _), v in zip(part, vecs)]
            con.execute("BEGIN IMMEDIATE")
            con.executemany("INSERT OR REPLACE INTO embeddings(thread, seq, chunk, h, fh, vec) VALUES(?,?,?,?,NULL,?)", rows)
            for th, seq, n, fh in stamps:
                con.execute("DELETE FROM embeddings WHERE thread = ? AND seq = ? AND chunk >= ?", (th, seq, n))
                con.execute("UPDATE embeddings SET fh = ? WHERE thread = ? AND seq = ?", (fh, th, seq))
            if rows:
                con.execute("INSERT OR REPLACE INTO embed_meta(key, value) VALUES('dims', ?)", (str(len(rows[0][4]) // 2),))
            con.commit()
            self.vectors_done += len(rows)
            return len(msgs)
        finally:
            con.close()

    def _report(self, total: int, t0: float):
        con = self._con()
        try:
            left = self.count_pending(con)
            have = con.execute("SELECT count(*) FROM embeddings").fetchone()[0]
        finally:
            con.close()
        self.status.update(embedded=have, pending=left, last_error=None, paused_since=None)
        log.info("checked %d messages, embedded %d pieces this run (%.1f pieces/s) · %d vectors stored · %d messages pending",
                 total, self.vectors_done, self.vectors_done / max(time.time() - t0, 1e-6), have, left)

    def run(self, stop: threading.Event):
        backoff, total, unlogged, t0 = 30.0, 0, 0, time.time()
        while not stop.is_set():
            try:
                n = self.step()
                total += n
                unlogged += n
                if n:
                    backoff = 30.0
                    if unlogged >= 2048 or n < PENDING_CHUNK:
                        self._report(total, t0)
                        unlogged = 0
                    continue
                con = self._con()
                try:
                    dropped = self.cleanup(con)
                    self.status.update(embedded=con.execute("SELECT count(*) FROM embeddings").fetchone()[0], pending=0,
                                       last_error=None, paused_since=None)
                finally:
                    con.close()
                if dropped:
                    log.info("dropped %d vectors of removed/ineligible messages", dropped)
                total, unlogged, t0 = 0, 0, time.time()
                self.vectors_done = 0
                stop.wait(self.idle)
            except Exception as e:                     # server down / db busy: keyword search keeps working; retry later
                self.status["last_error"] = f"{type(e).__name__}: {e}"[:300]
                if not self.status.get("paused_since"):         # v0.22.2: a start-up 503 is not "broken" (check.py)
                    self.status["paused_since"] = time.time()
                log.warning("embedding paused (%s) — retry in %.0fs", self.status["last_error"], backoff)
                stop.wait(backoff)
                backoff = min(backoff * 2, 900)


# ── search side ─────────────────────────────────────────────────────────────────────────────────────────
class VectorIndex:
    """All stored vectors as one float32 matrix in memory (~50k pieces × 1024 ≈ 200 MB); reloaded when the table changes."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sig = None
        self.keys: list[tuple[str, int, int]] = []          # (thread, seq, piece)
        self.mat = np.zeros((0, 0), dtype=np.float32)

    def load(self, con, model: str):
        sig = tuple(con.execute("SELECT count(*), max(rowid) FROM embeddings").fetchone())
        meta = con.execute("SELECT value FROM embed_meta WHERE key = 'model'").fetchone()
        sig = sig + ((meta[0] if meta else None),)
        with self._lock:
            if sig == self._sig:
                return
            if not meta or meta[0] != model:            # vectors of another model (or none yet): nothing usable
                self.keys, self.mat, self._sig = [], np.zeros((0, 0), dtype=np.float32), sig
                return
            rows = con.execute("SELECT thread, seq, chunk, vec FROM embeddings").fetchall()
            if rows:
                d = len(rows[0][3]) // 2
                rows = [r for r in rows if len(r[3]) == d * 2]
                self.mat = np.frombuffer(b"".join(r[3] for r in rows), dtype=np.float16).reshape(len(rows), d).astype(np.float32)
            else:
                self.mat = np.zeros((0, 0), dtype=np.float32)
            self.keys = [(r[0], r[1], r[2]) for r in rows]
            self._sig = sig

    def top(self, qv: np.ndarray, k: int) -> list[tuple[str, int, int, float]]:
        with self._lock:
            if not len(self.keys) or self.mat.shape[1] != qv.shape[0]:
                return []
            s = self.mat @ qv
            k = min(k, len(s))
            idx = np.argpartition(-s, k - 1)[:k]
            idx = idx[np.argsort(-s[idx])]
            return [(*self.keys[i], float(s[i])) for i in idx]


INDEX = VectorIndex()


def meaning_hits(con, q: str, n: int, private=frozenset(), include_private=False, project=None, role: str = "") -> list[tuple]:
    """Best message per conversation by meaning: [(thread, seq, score, piece)], up to n conversations (piece = which part of a
    long message matched). [] when not configured, the server is down, or nothing is embedded yet — keyword search then works
    alone."""
    url, model = settings()
    if not url or not model or role == "tool":
        return []
    try:
        INDEX.load(con, model)
        if not INDEX.keys:
            return []
        qv = call(url, model, [prefixes(model)[0] + q], timeout=20)[0]
    except Exception as e:
        log.warning("meaning search skipped: %s", e)
        return []
    cand = INDEX.top(qv, 4000 if (project or role) else 600)
    if not cand:
        return []
    meta = {}
    for i in range(0, len(cand), 500):          # SQLite's variable limit
        part = cand[i:i + 500]
        ph = ",".join("(?,?)" for _ in part)
        for r in con.execute(f"""SELECT m.thread, m.seq, m.role, m.kind, t.project, t.category FROM messages m
                                 JOIN threads t ON t.id = m.thread WHERE (m.thread, m.seq) IN (VALUES {ph})""",
                             [x for th, seq, _, _ in part for x in (th, seq)]):
            meta[(r[0], r[1])] = r[2:]
    out, seen = [], set()
    for th, seq, piece, score in cand:
        m = meta.get((th, seq))
        if not m or th in seen:
            continue
        mrole, kind, proj, cat = m
        if not include_private and (proj in private or any(proj.startswith(p + "-") for p in private)):
            continue
        if project and proj != project:
            continue
        if role == "owner" and not (mrole == "user" and kind == "text" and cat in ("main", "side")):
            continue
        if role == "assistant" and mrole != "assistant":
            continue
        if role == "summary" and kind != "summary":
            continue
        seen.add(th)
        out.append((th, seq, score, piece))
        if len(out) >= n:
            break
    return out


# v0.10.1 fusion weights, tuned on the live archive (2026-12-12, brain F-0093): 20 reworded questions + 10 exact-term ones.
# A keyword hit containing EVERY word = the question names something exact (an error string, a name, an id) → that hit leads
# and meaning only fills in behind it; otherwise the words don't pin it down → meaning leads. Results vs the plain 1:1 fusion:
# reworded right-conversation-in-top-5 13 → 15, right message 6 → 9; exact-term right-conversation-first 6 → 8 (= keyword alone).
STRONG_MEANING_WEIGHT = 0.5      # behind a full keyword match
WEAK_KEYWORD_WEIGHT = 0.3        # when no keyword hit has all the words


def fuse(keyword: list[dict], meaning: list[tuple], n: int) -> list[tuple[str, int, str]]:
    """Fuse two per-conversation rankings → [(thread, seq, how)]; how = the keyword match label (all|partial), '+meaning' when
    both sides found the conversation, or 'meaning' when only the meaning side did."""
    strong = any(h.get("match") == "all" for h in keyword)
    wk, wm = (1.0, STRONG_MEANING_WEIGHT) if strong else (WEAK_KEYWORD_WEIGHT, 1.0)
    in_meaning = {th: (r, seq) for r, (th, seq, *_) in enumerate(meaning, 1)}
    in_keyword = {h["thread"]: (r, h["seq"], h.get("match", "all")) for r, h in enumerate(keyword, 1)}
    score = {}
    for th, (r, _, _) in in_keyword.items():
        score[th] = score.get(th, 0) + wk / (RRF_K + r)
    for th, (r, _) in in_meaning.items():
        score[th] = score.get(th, 0) + wm / (RRF_K + r)
    order = sorted(score, key=lambda th: -score[th])
    if strong and keyword:                                    # the full keyword match keeps first place
        lead = keyword[0]["thread"]
        order = [lead] + [th for th in order if th != lead]

    def shown(th):
        k, m = in_keyword.get(th), in_meaning.get(th)
        if k and m:                       # strong: the side that ranked it higher; weak: meaning's message
            seq = (k[1] if k[0] <= m[0] else m[1]) if strong else m[1]
            return th, seq, f"{k[2]}+meaning"
        return (th, k[1], k[2]) if k else (th, m[1], "meaning")

    return [shown(th) for th in order[:n]]


def start(data: Path, private=frozenset) -> Embedder | None:
    url, model = settings()
    if not url or not model:
        log.info("meaning search off (BRAIN_EMBED_URL / BRAIN_EMBED_MODEL not set) — keyword search only")
        return None
    emb = Embedder(data, url, model, private, float(os.environ.get("BRAIN_EMBED_IDLE_SECONDS", "60")))
    stop = threading.Event()
    if builtin():
        srv = BuiltinServer(data)
        emb.status["server"] = srv.status
        threading.Thread(target=srv.run, args=(stop,), daemon=True, name="embed-server").start()
    threading.Thread(target=emb.run, args=(stop,), daemon=True, name="embedder").start()
    log.info("meaning search on: %s via %s", model, "the builtin llama-server" if builtin() else url)
    return emb
