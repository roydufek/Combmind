"""Write-time duplicate check (v0.21.0).

Before `record` writes a loose end / decision / fact / lesson / preference / rule, the new text is compared BY MEANING with
the same project's live records of the same type (plus loose ends closed in the last two weeks — re-opening done work was
the curator's first-night mistake). A close match means the record is NOT written: the agent is told which record it
looks like and either amends that one or sends again with `new=true`. Found in the friction week: an agent opened T-0047
while T-0024 — the same task in other words — was still open.

Two steps, so a write stays fast: (1) keyword candidates from the records' full-text index (same project + type, best
12); (2) the built-in embedding model scores those against the new text (vectors cached by text hash). Without an
embedding model — or for a project whose text may not be embedded — the check is skipped, never guessed.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path

import numpy as np

from . import embed
from .index import fts_query
from .records import GLOBAL

CHECKED = {"loose_end", "decision", "fact", "lesson", "preference", "rule", "event"}
LIVE = {"open", "accepted", "current", "active", "proposed"}
RECENT_DONE_DAYS = 14
MAX_CANDIDATES = 12
MAX_SHOWN = 3
BODY_CHARS = 300
# Calibrated 2026-12-15 on 466 live records (qwen3-embedding 0.6B, title + first 300 chars of body, symmetric
# "same task/decision/fact" instruction) — brain record F-0126: the motivating pair scored 0.73; ~5 % of records have any
# neighbour above 0.72, mostly real duplicates or superseded relatives. A false flag costs one retry with new=true.
THRESHOLD = float(os.environ.get("BRAIN_DUPE_THRESHOLD", "0.72"))
INSTRUCT = "Instruct: Given a project note, retrieve notes that record the same task, decision or fact\nQuery: "
# v0.23.1, graded on brain/eval (D-0122): the BRIEF (shown unasked) keeps 0.55 — lowering it to 0.50 looked good on the dev
# half (6/13 → 9/13) but on the sealed half bought 8/22 → 9/22 for noise 0.6 → 1.5 per request (it didn't generalise).
# SEARCH (the agent asked) uses 0.50 inside rank fusion: sealed half 3/22 → 9/22 found, noise 0.7 → 1.0.
RELATED_FLOOR, RELATED_SPREAD, RELATED_MAX = 0.55, 0.10, 4
EMBED_BATCH = 4   # v0.24.11: 16 → 4 so a warm-up never holds both server slots for long
SEARCH_FLOOR = 0.50
TIMEOUT = 20.0


def text_of(title: str, body: str = "") -> str:
    title, body = (title or "").strip(), (body or "").strip()
    return f"{title} — {body[:BODY_CHARS]}" if body else title


def _norm(s: str) -> str:
    return " ".join("".join(ch.lower() if ch.isalnum() else " " for ch in s).split())


class DupeCheck:
    def __init__(self, recs, url: str = "", model: str = "", call=None, no_embed=None, cache_size: int = 4000,
                 store: Path | None = None):
        if not url or not model:
            url, model = embed.settings()
        self.recs, self.url, self.model = recs, url, model
        self.call = call or (lambda texts: embed.call(self.url, self.model, texts, timeout=TIMEOUT))
        self.no_embed = no_embed or (lambda: set())
        self._cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._cache_size = cache_size
        self._lock = threading.Lock()
        # v0.22.1: vectors are kept on disk (like the archive's) — a restart reloads them instead of re-embedding every
        # record (7.5 min on 2 threads for 480 records, with checks timing out meanwhile). Keyed by model + text hash.
        self.failures, self.last_error = 0, None        # v0.24.3: a meaning search that keeps failing must be SEEN
        self.store = Path(store) if store else None
        if self.store:
            with self._db() as con:
                con.execute("CREATE TABLE IF NOT EXISTS vecs(key TEXT PRIMARY KEY, dim INTEGER, vec BLOB, at TEXT)")
                con.commit()

    def _db(self):
        con = sqlite3.connect(self.store, timeout=10)
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def _load(self, keys: list[str]) -> dict[str, np.ndarray]:
        if not self.store or not keys:
            return {}
        out = {}
        with self._db() as con:
            for i in range(0, len(keys), 500):
                part = keys[i:i + 500]
                for k, dim, blob in con.execute(f"SELECT key, dim, vec FROM vecs WHERE key IN ({','.join('?' * len(part))})",
                                                part):
                    out[k] = np.frombuffer(blob, dtype=np.float32, count=dim).copy()
        return out

    def _save(self, items: dict[str, np.ndarray]):
        if not self.store or not items:
            return
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        with self._db() as con:
            con.executemany("INSERT OR REPLACE INTO vecs VALUES(?,?,?,?)",
                            [(k, int(v.shape[0]), np.asarray(v, dtype=np.float32).tobytes(), now) for k, v in items.items()])
            con.commit()

    @property
    def available(self) -> bool:
        return bool(self.url and self.model)

    # ── step 1: keyword candidates ──────────────────────────────────────────────────────────────────────────────
    def candidates(self, type: str, project: str, title: str, body: str = "", entity: str = "") -> list[dict]:
        q = f"{title} {entity.replace(',', ' ')}"
        fq = fts_query(q, "or")
        if not fq:
            return []
        projects = [project] + ([GLOBAL] if type in ("rule", "preference") and project != GLOBAL else [])
        since = time.strftime("%Y-%m-%d", time.localtime(time.time() - RECENT_DONE_DAYS * 86400))
        out = []
        with self.recs._con() as con:
            for r in con.execute(
                    f"""SELECT r.* FROM records_fts JOIN records r ON r.id = records_fts.id
                        WHERE records_fts MATCH ? AND r.type = ? AND r.project IN ({','.join('?' * len(projects))})
                        ORDER BY bm25(records_fts, 0, 6.0, 1.0, 2.0) LIMIT 60""", (fq, type, *projects)):
                d = dict(r)
                live = d["status"] in LIVE
                recently_done = type == "loose_end" and d["status"] == "resolved" and (d["updated"] or "") >= since
                if live or recently_done:
                    out.append(d)
                if len(out) >= MAX_CANDIDATES:
                    break
        return out

    # ── step 2: meaning ─────────────────────────────────────────────────────────────────────────────────────────
    def _vectors(self, texts: list[str]) -> list[np.ndarray]:
        keys = [hashlib.sha1(f"{self.model}\0{t}".encode("utf-8", "replace")).hexdigest() for t in texts]
        with self._lock:
            have = {k: self._cache[k] for k in keys if k in self._cache}
        if len(have) < len(set(keys)):
            have.update(self._load([k for k in dict.fromkeys(keys) if k not in have]))       # saved by an earlier run
        missing = list({k: t for k, t in zip(keys, texts) if k not in have}.items())
        for i in range(0, len(missing), EMBED_BATCH):   # v0.24.2: small requests — 501 in one call timed out (v0.24.11: 4 per request)
            part = missing[i:i + EMBED_BATCH]
            vecs = self.call([INSTRUCT + t for _, t in part])         # outside the lock: the model call is the slow part
            new = {k: np.asarray(v, dtype=np.float32) for (k, _), v in zip(part, vecs)}
            have.update(new)
            self._save(new)                                          # saved as it goes: a later failure loses nothing
        with self._lock:
            for k in keys:
                self._cache[k] = have[k]
                self._cache.move_to_end(k)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
        return [have[k] for k in keys]

    def vectors_cached(self, texts: list[str], max_new: int = 48) -> list[np.ndarray | None]:
        """v0.25.4 (the curator's known-title pick): vectors from memory or disk; at most `max_new` missing ones are embedded
        now (and kept), the rest come back None this time — a long list never stalls a run on the embedder."""
        keys = [hashlib.sha1(f"{self.model}\0{t}".encode("utf-8", "replace")).hexdigest() for t in texts]
        with self._lock:
            have = {k: self._cache[k] for k in keys if k in self._cache}
        if len(have) < len(set(keys)):
            have.update(self._load([k for k in dict.fromkeys(keys) if k not in have]))
        todo = [t for k, t in dict(zip(keys, texts)).items() if k not in have][:max_new]
        if todo and self.available:
            for t, v in zip(todo, self._vectors(todo)):
                have[hashlib.sha1(f"{self.model}\0{t}".encode("utf-8", "replace")).hexdigest()] = v
        return [have.get(k) for k in keys]

    def related(self, text: str, project: str, private=frozenset(), n: int = RELATED_MAX, floor: float = RELATED_FLOOR,
                spread: float | None = RELATED_SPREAD, projects=None, types=None) -> list[tuple[float, dict]]:
        """v0.22.1: live records that MEAN what `text` asks about (the brief's `about`) — calibrated on real requests
        (brain F-0132): right answers scored 0.56–0.84, chit-chat ≤ 0.43. Keeps hits ≥ floor and within `spread` of the
        best. Private projects other than `project` and no-embed projects are never read."""
        if not self.available or not (text or "").strip():
            return []
        skip = set(self.no_embed())
        priv = set(private) - {project}
        hidden = lambda p: any(p == x or p.startswith(x + "-") for x in skip | priv)
        with self.recs._con() as con:
            rows = [dict(r) for r in con.execute(
                f"SELECT * FROM records WHERE type IN ({','.join('?' * len(CHECKED))}) AND status IN "
                f"({','.join('?' * len(LIVE))})", (*sorted(CHECKED), *sorted(LIVE)))
                    if not hidden(r["project"]) and (not projects or r["project"] in projects or r["project"] == GLOBAL)
                    and (not types or r["type"] in types)]
        if not rows:
            return []
        try:
            vecs = np.asarray(self._vectors([text.strip()[:2000]] + [text_of(r["title"], r["body"]) for r in rows]))
            sims = vecs[1:] @ vecs[0]
            withq = [i for i, r in enumerate(rows) if (r.get("asks") or "").strip()]
            if withq:                             # v0.24.0: a request may match the questions a record answers better
                qv = np.asarray(self._vectors([rows[i]["asks"] for i in withq]))
                sims[withq] = np.maximum(sims[withq], qv @ vecs[0])
        except Exception as e:
            self.failures, self.last_error = self.failures + 1, f"{type(e).__name__}: {e}"[:200]
            raise
        self.failures = 0
        order = np.argsort(-sims)
        best = float(sims[order[0]])
        return [(float(sims[i]), rows[i]) for i in order[:n]
                if sims[i] >= floor and (spread is None or sims[i] >= best - spread)]

    def warm(self, stop=None, batch: int = 16, retry_s: float = 30.0, tries: int = 20) -> int:
        """Embed every live record once (in the background at start-up) so a write only embeds its own text — without
        this the first writes wait ~10 s while their candidates are embedded. Retries while the model is starting."""
        if not self.available:
            return 0
        skip = self.no_embed()
        with self.recs._con() as con:
            rows = [r for r in con.execute(
                f"SELECT title, body, project, asks FROM records WHERE type IN ({','.join('?' * len(CHECKED))}) "
                f"AND status IN ({','.join('?' * len(LIVE))}) ORDER BY updated DESC", (*sorted(CHECKED), *sorted(LIVE)))
                if not (r["project"] in skip or any(r["project"].startswith(p + "-") for p in skip))]
        texts = [text_of(r["title"], r["body"]) for r in rows] + [r["asks"] for r in rows if (r["asks"] or "").strip()]
        done, i = 0, 0
        while i < len(texts) and tries > 0:
            if stop is not None and stop.is_set():
                break
            try:
                self._vectors(texts[i:i + batch])
                done, i = done + len(texts[i:i + batch]), i + batch
            except Exception:
                tries -= 1
                if stop is not None:
                    if stop.wait(retry_s):
                        break
                else:
                    time.sleep(retry_s)
        return done

    def check(self, type: str, project: str, title: str, body: str = "", entity: str = "") -> dict:
        """→ {"similar": [...]} when the new record looks like existing ones; {"skipped": why} when it can't tell; {}."""
        if type not in CHECKED:
            return {}
        if project in self.no_embed() or any(project.startswith(p + "-") for p in self.no_embed()):
            return {"skipped": "this project's text is never sent to the embedding model"}
        cands = self.candidates(type, project, title, body, entity)
        if type == "event":                     # v0.23.0: two outages of one box on different days are two events
            cands = [c for c in cands if c["title"][:10] == title.strip()[:10]]
        if not cands:
            return {}
        new_text = text_of(title, body)
        exact = [c for c in cands if _norm(c["title"]) == _norm(title)]
        scored: list[tuple[float, dict]] = [(1.0, c) for c in exact]
        rest = [c for c in cands if c not in exact]
        if rest:
            if not self.available:
                return {"similar": [_shown(s, c) for s, c in scored]} if scored else \
                       {"skipped": "no embedding model configured"}
            try:
                vecs = self._vectors([new_text] + [text_of(c["title"], c["body"]) for c in rest])
            except Exception as e:                  # a down embedder must never block a write
                return ({"similar": [_shown(s, c) for s, c in scored]} if scored else
                        {"skipped": f"embedding model unavailable ({type_name(e)})"})
            nv = vecs[0]
            scored += [(float(nv @ v), c) for v, c in zip(vecs[1:], rest)]
        hits = sorted((sc for sc in scored if sc[0] >= THRESHOLD), key=lambda sc: -sc[0])[:MAX_SHOWN]
        return {"similar": [_shown(s, c) for s, c in hits]} if hits else {}


def template_titles(rows: list[dict], min_count: int = 5) -> set[str]:
    """v0.22.2: ids of records whose title starts like many others in the same project + type ("Session roundup …",
    "Weekly report …") — a template, not a topic; meaning-based pairing would match them all with each other."""
    import re as _re
    key = lambda r: (r["project"], r["type"], " ".join(_re.findall(r"[a-z]+", r["title"].lower())[:3]))
    count: dict = {}
    for r in rows:
        count[key(r)] = count.get(key(r), 0) + 1
    return {r["id"] for r in rows if count[key(r)] >= min_count}


_SHARED: dict[str, DupeCheck] = {}
_SHARED_LOCK = threading.Lock()


def shared(recs) -> DupeCheck:
    """One DupeCheck (and one vector cache) per records database — the record tool and the nightly gardener share it."""
    key = str(recs.db_path.resolve())
    with _SHARED_LOCK:
        if key not in _SHARED:
            _SHARED[key] = DupeCheck(recs, no_embed=recs.no_embed_projects, store=recs.db_path.parent / "dupes.db")
        return _SHARED[key]


def type_name(e: Exception) -> str:
    return type(e).__name__


def _shown(score: float, c: dict) -> dict:
    return {"id": c["id"], "title": c["title"][:160], "status": c["status"], "project": c["project"],
            "similarity": round(score, 2)}


def refusal(type: str, hits: list[dict]) -> str:
    h = hits[0]
    if h["status"] == "resolved":
        fix = (f"{h['id']} was already DONE — check it before re-opening the work; if this really is new work, call "
               "`record` again with new=true.")
    else:
        fix = (f"If it's the same thing, `amend` {h['id']} instead (a change of mind = a new record that supersedes it, "
               "via new=true then `resolve`). If it is genuinely different, call `record` again with new=true.")
    return f"NOT written — this {type.replace('_', ' ')} looks like {h['id']} ({h['status']}): \"{h['title'][:100]}\". {fix}"
