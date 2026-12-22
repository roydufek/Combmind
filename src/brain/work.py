"""Work items (v0.26.0, brain D-0244): the curator's processing, handed to ANY capable agent over MCP.

The owner shouldn't wait a night after a cutover, and a public user's agent may have no shell on the brain's host. So the
brain hands out the curator's work in leased batches — with the curator's exact instructions — and applies the answers with
the curator's own checks. The curator and an agent are interchangeable workers; the brain owns the work and the validation.

Kinds (what the agent gets → what it sends back → what the brain does with it):
  questions  records without their everyday questions (enrich.py) → {"<id>": ["question", …]} → stored as the record's `asks`
  summaries  one project's history summaries the curator never read → {"<thread>#<seq>": {"items": [...]}} per summary →
             records, through every curator check (similar titles, the project's files, the meaning duplicate check,
             verified owner quotes for decisions/preferences); never questions to the owner
  tags       names in titles that weren't safe to tag automatically → {"items": [{"id", "tags", "why"}]} → PROPOSALS
  pairs      look-alike / contradicting record pairs → {"items": [{"pair", "verdict", "keep", "why"}]} → PROPOSALS
Tags and pairs are never applied: they become fixes the owner accepts or declines (console → Needs you).

A lease holds its items for LEASE_MINUTES; nobody else (another agent, the nightly curator) gets them meanwhile. Submitting
marks them done (summaries read, candidates judged, questions written) — finished items are never handed out again. An
expired lease simply returns its items to the pool. The actor on everything written is the agent's connection.
Private projects are skipped unless the owner let the curator read them (console → AI model).
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path

from . import curator as cur_mod, enrich

KINDS = ("questions", "summaries", "tags", "pairs")
BATCH = {"questions": enrich.BATCH, "summaries": 3, "tags": 25, "pairs": 10}
MAX_BATCH = {"questions": 40, "summaries": 10, "tags": 50, "pairs": 20}
LEASE_MINUTES = 30
REPLY = {
    "questions": 'results = {"<record id>": ["question 1", "question 2", ...], ...} — 3-5 per record, as the instructions say',
    "summaries": 'results = {"<item key>": {"items": [...]}, ...} — for EACH item, exactly the JSON the instructions ask for, '
                 'read against THAT item\'s `known` list ({"items": []} when nothing is worth keeping)',
    "tags": 'results = {"items": [{"id": "<record id>", "tags": ["<candidate>"], "why": "<one sentence>"}, ...]}',
    "pairs": 'results = {"items": [{"pair": <n>, "verdict": "same|contradict|different", "keep": "<id>", "why": "..."}, ...]}',
}


class WorkError(ValueError):
    pass


class Work:
    def __init__(self, data: Path, recs, curator, index=None):
        self.data, self.recs, self.cur, self.index = Path(data), recs, curator, index
        self.file = self.data / "work.json"
        self._lock = threading.Lock()
        curator.leased = self.leased                   # the nightly curator skips what an agent holds right now

    # ── leases ───────────────────────────────────────────────────────────────────────────────────────────────
    def _load(self) -> dict:
        try:
            d = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}
        d.setdefault("leases", {})
        d.setdefault("log", [])
        now = time.time()
        d["leases"] = {k: v for k, v in d["leases"].items() if v["expires"] > now}
        return d

    def _write(self, d: dict):
        d["log"] = d["log"][-200:]
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
        tmp.replace(self.file)

    def leased(self, kind: str) -> set[str]:
        return {k for v in self._load()["leases"].values() if v["kind"] == kind for k in v["keys"]}

    def _skip(self) -> set[str]:
        return set() if self.cur.settings.get("include_private") == "on" else set(self.cur.private_source())

    # ── what's waiting ───────────────────────────────────────────────────────────────────────────────────────
    def overview(self, project: str = "") -> dict:
        """Open work per kind (+ the estimate an agent quotes to the owner before offering to do it)."""
        est = self.cur.estimate(project)
        out = {"questions": est["backlog"]["questions"], "summaries": est["backlog"]["summaries"],
               "estimate": {k: est[k] for k in ("tokens", "minutes", "nights", "budget_per_night", "plain")}}
        if self.cur.proposals is not None and self.index is not None and not project:
            from .entities import Entities
            live = self.cur._live(self._skip())
            out["tags"] = {"records": len(self.cur.tag_candidates(live, Entities.load(self.index, self.recs)))}
            out["pairs"] = {"pairs": len(self.cur.pair_candidates(live, {r["id"]: r for r in live}))}
        out["held_now"] = [{"lease": k, "kind": v["kind"], "items": len(v["keys"]), "by": v["by"],
                            "expires_in_min": max(0, round((v["expires"] - time.time()) / 60))}
                           for k, v in self._load()["leases"].items()]
        out["how"] = ("work(action='take', kind=…) → a batch with the curator's exact instructions; do what they say; "
                      "work(action='submit', lease=…, results=…) → the brain checks and applies it; repeat until nothing is left.")
        return out

    # ── take ─────────────────────────────────────────────────────────────────────────────────────────────────
    def take(self, kind: str, by: str, project: str = "", n: int = 0) -> dict:
        if kind not in KINDS:
            raise WorkError(f"kind must be one of: {', '.join(KINDS)}")
        n = max(1, min(int(n or BATCH[kind]), MAX_BATCH[kind]))
        with self._lock:
            d = self._load()
            held = {k for v in d["leases"].values() if v["kind"] == kind for k in v["keys"]}
            batch = getattr(self, f"_take_{kind}")(project, n, held)
            if not batch["keys"]:
                return {"kind": kind, "items": [], "done": True,
                        "note": f"nothing left to do for {kind}" + (f" in {project}" if project else "")
                                + (" (some items are held by another worker right now)" if held else "")}
            lid = "w_" + secrets.token_hex(5)
            d["leases"][lid] = {"kind": kind, "keys": batch["keys"], "by": by, "project": batch.get("project", ""),
                                "expires": time.time() + LEASE_MINUTES * 60, "taken": time.time()}
            self._write(d)
        out = {"lease": lid, "kind": kind, "expires_in_min": LEASE_MINUTES, "instructions": batch["instructions"],
               "items": batch["items"], "reply_with": REPLY[kind],
               "then": f"work(action='submit', lease='{lid}', results=<JSON as reply_with says>). Not finishing? "
                       f"work(action='release', lease='{lid}') hands the items back."}
        if batch.get("project"):
            out["project"] = batch["project"]
        return out

    def _take_questions(self, project: str, n: int, held: set) -> dict:
        skip = self._skip() | set(self.recs.no_embed_projects())
        todo = [r for r in enrich.backlog(self.recs, skip, held)
                if not project or r["project"] == project or r["project"].startswith(project + "-")][:n]
        return {"keys": [r["id"] for r in todo], "instructions": enrich.PROMPT,
                "items": [{"key": r["id"], "text": f"[{r['id']}] {enrich._text(r)}"} for r in todo]}

    def _summaries(self, held: set) -> list[tuple]:
        skip, done = self._skip(), self.cur.summaries_done()
        arc = sqlite3.connect(f"file:{self.data / 'archive' / 'archive.db'}?mode=ro", uri=True, timeout=15)
        try:
            rows = arc.execute("SELECT m.thread, m.seq, m.text, t.project FROM messages m JOIN threads t ON t.id = m.thread "
                               "WHERE m.kind = 'summary' ORDER BY m.ts DESC").fetchall()
        finally:
            arc.close()
        return [r for r in rows if f"{r[0]}#{r[1]}" not in done and f"{r[0]}#{r[1]}" not in held
                and not any((r[3] or "") == p or (r[3] or "").startswith(p + "-") for p in skip)]

    def _take_summaries(self, project: str, n: int, held: set) -> dict:
        rows = self._summaries(held)
        if not project:                                    # the project with the most left, so a batch shares one project
            counts: dict = {}
            for r in rows:
                counts[r[3] or ""] = counts.get(r[3] or "", 0) + 1
            project = max(counts, key=counts.get) if counts else ""
        rows = [r for r in rows if (r[3] or "") == project][:n]
        if not rows:
            return {"keys": [], "items": [], "instructions": ""}
        skip = self._skip()
        arc = sqlite3.connect(f"file:{self.data / 'archive' / 'archive.db'}?mode=ro", uri=True, timeout=15)
        items, common = [], ""
        try:
            for tid, seq, text, _ in rows:
                _, instr, body = self.cur.summary_prompt(arc, tid, seq, text, project, skip, new=[])
                head, _, known = instr.partition("Anything covered here: skip.\n")
                tail = known.split("\n\nTHIS TEXT IS A SUMMARY", 1)
                common = common or (head + "Anything covered here: skip.\n(the list is each item's `known`)"
                                    + ("\n\nTHIS TEXT IS A SUMMARY" + tail[1] if len(tail) > 1 else ""))
                items.append({"key": f"{tid}#{seq}", "known": [k[2:] for k in tail[0].splitlines() if k.startswith("- ")],
                              "text": body})
        finally:
            arc.close()
        return {"keys": [i["key"] for i in items], "items": items, "instructions": common, "project": project}

    def _take_tags(self, project: str, n: int, held: set) -> dict:
        from .entities import Entities
        if self.cur.proposals is None or self.index is None:
            return {"keys": [], "items": [], "instructions": ""}
        ents = Entities.load(self.index, self.recs)
        live = self.cur._live(self._skip())
        batch = [(r, ms) for r, ms in self.cur.tag_candidates(live, ents)
                 if r["id"] not in held and (not project or r["project"] == project)][:n]
        return {"keys": [r["id"] for r, _ in batch], "instructions": cur_mod.TAG_PROMPT.format(owner=self.cur.owner),
                "items": [{"key": "all", "text": self.cur.tag_text(batch, ents)}] if batch else []}

    def _take_pairs(self, project: str, n: int, held: set) -> dict:
        if self.cur.proposals is None:
            return {"keys": [], "items": [], "instructions": ""}
        live = self.cur._live(self._skip())
        by_id = {r["id"]: r for r in live}
        batch = [p for p in self.cur.pair_candidates(live, by_id) if ",".join(p) not in held
                 and (not project or by_id[p[0]]["project"] == project or by_id[p[1]]["project"] == project)][:n]
        return {"keys": [",".join(p) for p in batch], "instructions": cur_mod.PAIR_PROMPT.format(owner=self.cur.owner),
                "items": [{"key": "all", "text": self.cur.pair_text(batch, by_id)}] if batch else []}

    # ── submit / release ─────────────────────────────────────────────────────────────────────────────────────
    def _lease(self, lid: str, by: str, d: dict) -> dict:
        lease = d["leases"].get(lid)
        if lease is None:
            raise WorkError(f"no active lease {lid} — it expired ({LEASE_MINUTES} min) or was already submitted; take a new batch")
        if lease["by"] != by:
            raise WorkError(f"lease {lid} belongs to {lease['by']}")
        return lease

    def release(self, lid: str, by: str) -> dict:
        with self._lock:
            d = self._load()
            self._lease(lid, by, d)
            d["leases"].pop(lid)
            self._write(d)
        return {"released": lid}

    def submit(self, lid: str, results, by: str) -> dict:
        if isinstance(results, str):
            try:
                results = json.loads(results) if results.strip() else {}
            except ValueError as e:
                raise WorkError(f"results must be JSON ({e})") from None
        if not isinstance(results, dict):
            raise WorkError("results must be a JSON object, as the lease's reply_with says")
        with self._lock:                                   # the lease stays held while its answers are applied
            lease = dict(self._lease(lid, by, self._load()))
        kind, keys = lease["kind"], lease["keys"]
        out = getattr(self, f"_submit_{kind}")(keys, results, by, lease.get("project", ""))
        with self._lock:
            d = self._load()
            d["leases"].pop(lid, None)
            d["log"].append({"at": time.time(), "by": by, "kind": kind, "items": len(keys),
                             **{k: v for k, v in out.items() if isinstance(v, int)}})
            self._write(d)
        out["left"] = self._left(kind, lease.get("project", ""))
        return out

    def _left(self, kind: str, project: str) -> int:
        try:
            if kind == "summaries":
                return sum(1 for r in self._summaries(self.leased("summaries")) if (r[3] or "") == project)
            if kind == "questions":
                return len(enrich.backlog(self.recs, self._skip() | set(self.recs.no_embed_projects()), self.leased("questions")))
        except Exception:                                  # noqa: BLE001 — a count is a courtesy
            pass
        return -1

    def _submit_questions(self, keys, results, by, project) -> dict:
        got = {str(k): [str(q).strip() for q in v if str(q).strip()] for k, v in results.items() if isinstance(v, list)}
        batch = [r for r in (self.recs.get(k) for k in keys) if r]
        n = enrich.apply(self.recs, batch, got)
        return {"written": n, "ignored": len([k for k in got if k not in keys])}

    def _submit_summaries(self, keys, results, by, project) -> dict:
        skip, recorded, read = self._skip(), [], []
        arc = sqlite3.connect(self.data / "archive" / "archive.db", timeout=15)
        try:
            for key in keys:
                if key not in results:
                    continue                                # not answered → back to the pool
                ans = results[key]
                items = ans.get("items", []) if isinstance(ans, dict) else ans if isinstance(ans, list) else []
                items = [i for i in items if isinstance(i, dict) and i.get("kind") in cur_mod.KINDS
                         and (i.get("title") or "").strip()][:8]
                tid, seq = key.rsplit("#", 1)
                known = self.cur._known(project)
                recorded += self.cur.apply_summary(arc, tid, int(seq), project, items, known, by)
                read.append(key)
        finally:
            arc.close()
        self.cur.mark_summaries(read)
        return {"read": len(read), "recorded": recorded, "unanswered": len(keys) - len(read)}

    def _submit_tags(self, keys, results, by, project) -> dict:
        from .entities import Entities
        ents = Entities.load(self.index, self.recs)
        want = set(keys)
        found = {r["id"]: (r, ms) for r, ms in self.cur.tag_candidates(self.cur._live(set()), ents, held=set()) if r["id"] in want}
        batch = [found[k] for k in keys if k in found]
        made = self.cur.apply_tags(batch, cur_mod.parse_json_items(json.dumps(results)), actor=by, ents=ents)
        self.cur.mark_considered("tag", keys)
        return {"proposed": made, "tagged": list(self.cur.last_tagged), "judged": len(keys)}

    def _submit_pairs(self, keys, results, by, project) -> dict:
        live = self.cur._live(set())
        by_id = {r["id"]: r for r in live}
        batch = [tuple(k.split(",")) for k in keys]          # same order as handed out: answers point at positions
        made = self.cur.apply_pairs(batch, cur_mod.parse_json_items(json.dumps(results)), by_id, actor=by)
        self.cur.mark_considered("pair", keys)
        return {"proposed": made, "judged": len(keys)}
