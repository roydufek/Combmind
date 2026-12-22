"""Records — the TRUTH tier (brain v2.1, decision 0002): rules, decisions, facts, lessons, loose ends, messages, thread state.

Small, typed, versioned entries the agents write through the brain. `records.db` is NOT disposable (unlike the search index):
every change appends a version row; a nightly plain-text dump (one JSON file per record) is the human-readable history and the
restore source (`restore_from_dump`).

The approval rule ("never write 'the owner said OK' unless they said it", built into the data): a GLOBAL rule, or anything that
claims the owner's approval without their quoted words, is stored as **proposed** — never as accepted — and shows at the top of
`brief` until the owner decides (an agent then calls `resolve` with their quote).

v0.10.0 (2026-12-12, brain D-0058): `preference` (prefix P) = how the owner likes things done — a default that can bend for
the task, unlike a rule (must/never). Short like rules (shown in full in the brief) and, since it describes the owner, stored as
PROPOSED unless it carries their words.

v0.7.0 (2026-12-12, brain D-0052): the owner is a setting (BRAIN_OWNER_NAME), the quote field is `owner_quote`, and a project's
CUTOVER to the brain is a record of type `cutover` (prefix C) — `brief` reads it.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .entities import norm_tags, split_tags
from .index import coverage, fts_query, query_terms

TYPES = {"rule": "R", "decision": "D", "fact": "F", "lesson": "L", "loose_end": "T", "message": "M", "state": "S",
         "cutover": "C", "preference": "P", "event": "E"}
EVENT_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}\b")       # v0.23.0 (brain D-0123): an event's title starts with when it happened
SHORT = ("rule", "preference")             # shown in full in every brief → length-limited
WRITABLE = set(TYPES) - {"state", "cutover"}
RULE_TITLE_MAX, RULE_TEXT_MAX = 200, 400   # brain D-0053/D-0054: rules are short by construction (the brief shows them in full)          # state → state(); cutover → mark_cutover() (the cutover command only)
OPEN_STATUSES = {"open", "proposed"}
GLOBAL = "global"


class RecordError(ValueError):
    pass


def check_rule(title: str, body: str, kind: str = "rule"):
    """Rules and preferences are short directives (D-0053/D-0054). Too long → refuse with the fix, never cut silently."""
    t, b = len(title.strip()), len(body.strip())
    if t > RULE_TITLE_MAX or b > RULE_TEXT_MAX:
        raise RecordError(f"{kind} too long (title {t}/{RULE_TITLE_MAX}, text {b}/{RULE_TEXT_MAX} characters): keep the directive "
                          f"in the {kind} and move the detail into a lesson, fact or runbook, then link it (e.g. 'Detail: L-0123').")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


# v0.25.0: records that get safe entity tags automatically (state/message/cutover never)
AUTO_TAG_TYPES = ("fact", "lesson", "decision", "rule", "preference", "loose_end", "event")


class Records:
    def __init__(self, db_path: Path, dump_dir: Path | None = None, owner: str = "the owner"):
        self.db_path = Path(db_path)
        self.owner = owner.strip() or "the owner"
        self.dump_dir = Path(dump_dir) if dump_dir else None     # each write refreshes that record's JSON file here
        self._lock = threading.Lock()
        # v0.25.0 (D-0226): tagger(type, project, title, entity) → safe tags to add at write time (set by the server from the
        # inventory; None = off). It never removes or changes a tag the writer gave.
        self.tagger = None
        with self._con() as con:
            con.executescript("""
              CREATE TABLE IF NOT EXISTS records(id TEXT PRIMARY KEY, type TEXT, project TEXT, title TEXT, body TEXT,
                  because TEXT, revisit_if TEXT, entity TEXT, status TEXT, owner_quote TEXT, created TEXT, updated TEXT,
                  version INTEGER);
              CREATE TABLE IF NOT EXISTS versions(id TEXT, version INTEGER, data TEXT, changed TEXT, actor TEXT, note TEXT,
                  PRIMARY KEY(id, version));
              CREATE TABLE IF NOT EXISTS counters(prefix TEXT PRIMARY KEY, n INTEGER);
              CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(id UNINDEXED, title, body, extra,
                  tokenize='porter unicode61 remove_diacritics 2');
              -- v0.11.0 project settings (brain D-0060): one row per project + its full history (dumped to _projects.json)
              CREATE TABLE IF NOT EXISTS projects(name TEXT PRIMARY KEY, description TEXT, visibility TEXT, embed INTEGER,
                  owner_quote TEXT, updated TEXT, version INTEGER);
              CREATE TABLE IF NOT EXISTS project_history(name TEXT, version INTEGER, data TEXT, changed TEXT, actor TEXT,
                  note TEXT, PRIMARY KEY(name, version));
              -- v0.22.0: pairs someone checked and said are NOT duplicates (the gardener stops reporting them; _distinct.json)
              CREATE TABLE IF NOT EXISTS distinct_pairs(a TEXT, b TEXT, note TEXT, actor TEXT, at TEXT, PRIMARY KEY(a, b));
            """)
            # v2.2: `source` = where an imported record came from (`project:path#Lnn`) — provenance + re-run idempotency.
            if "source" not in {r[1] for r in con.execute("PRAGMA table_info(records)")}:
                con.execute("ALTER TABLE records ADD COLUMN source TEXT DEFAULT ''")
            # v0.24.0: `asks` = the everyday questions a record answers (written nightly by the AI model, brain D-0124) —
            # searched by keyword and meaning so a question finds a record written from another angle. Generated, not
            # history: kept out of versions, cleared when the title/body changes (then regenerated).
            if "asks" not in {r[1] for r in con.execute("PRAGMA table_info(records)")}:
                con.execute("ALTER TABLE records ADD COLUMN asks TEXT DEFAULT ''")
            # v0.27.0: is the record's owner_quote really the owner's words? verified | not found | not checkable — derived
            # (written at record time and nightly), kept out of version history like `asks`; shown on every hit
            if "quote_status" not in {r[1] for r in con.execute("PRAGMA table_info(records)")}:
                con.execute("ALTER TABLE records ADD COLUMN quote_status TEXT DEFAULT ''")
            con.execute("CREATE INDEX IF NOT EXISTS records_source ON records(source)")
            con.commit()

    @contextmanager
    def _con(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA busy_timeout=10000")
            con.execute("PRAGMA journal_mode=WAL")
            yield con
        finally:
            con.close()

    # ── writes ───────────────────────────────────────────────────────────────────────────────────────
    def _save(self, con, rec: dict, actor: str, note: str, dump: bool = True):
        rec.setdefault("source", "")
        rec.setdefault("asks", "")
        rec.setdefault("quote_status", "")
        con.execute("""INSERT OR REPLACE INTO records(id, type, project, title, body, because, revisit_if, entity, status,
                       owner_quote, created, updated, version, source, asks, quote_status) VALUES(:id, :type, :project, :title,
                       :body, :because, :revisit_if, :entity, :status, :owner_quote, :created, :updated, :version, :source,
                       :asks, :quote_status)""", rec)
        con.execute("INSERT INTO versions VALUES(?,?,?,?,?,?)",
                    (rec["id"], rec["version"], json.dumps({k: v for k, v in rec.items() if k not in ("asks", "quote_status")},
                                                           ensure_ascii=False), rec["updated"], actor, note))
        self._fts(con, rec)
        if self.dump_dir and dump:
            self._dump_one(con, rec)

    def _fts(self, con, rec: dict):
        con.execute("DELETE FROM records_fts WHERE id=?", (rec["id"],))
        con.execute("INSERT INTO records_fts(id, title, body, extra) VALUES(?,?,?,?)",
                    (rec["id"], rec["title"], rec["body"],
                     " ".join(x for x in (rec["because"], rec["revisit_if"], rec["entity"], rec["project"], rec["type"],
                                          rec.get("asks") or "") if x)))

    def set_quote_status(self, id: str, status: str) -> None:
        """v0.27.0: verified | not found | not checkable (no new version — it's derived, like `asks`)."""
        with self._lock, self._con() as con:
            con.execute("UPDATE records SET quote_status=? WHERE id=?", (status, id))
            con.commit()

    def set_asks(self, id: str, asks: str) -> None:
        """v0.24.0: store the generated everyday questions a record answers (no new version — it's derived)."""
        with self._lock, self._con() as con:
            row = con.execute("SELECT * FROM records WHERE id=?", (id,)).fetchone()
            if not row:
                return
            rec = dict(row) | {"asks": asks.strip()[:1500]}
            con.execute("UPDATE records SET asks=? WHERE id=?", (rec["asks"], id))
            self._fts(con, rec)
            con.commit()

    def _dump_one(self, con, rec: dict):
        versions = [json.loads(v[0]) | {"_actor": v[1], "_note": v[2]}
                    for v in con.execute("SELECT data, actor, note FROM versions WHERE id=? ORDER BY version", (rec["id"],))]
        self.dump_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dump_dir / f".{rec['id']}.json.tmp"
        tmp.write_text(json.dumps({"record": rec, "versions": versions}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.dump_dir / f"{rec['id']}.json")

    def record(self, type: str, project: str, title: str, body: str = "", because: str = "", revisit_if: str = "",
               entity: str = "", owner_quote: str = "", claims_owner_approval: bool = False, status: str = "",
               actor: str = "agent", source: str = "", created: str = "") -> dict:
        if type not in WRITABLE:
            raise RecordError(f"type must be one of {sorted(WRITABLE)} (use `state` for thread state; a project's cutover is "
                              "set by the cutover command)")
        if not project.strip() or not title.strip():
            raise RecordError("project and title are required")
        if type == "decision" and not because.strip():
            raise RecordError("a decision needs `because` (the why) — that is what makes it worth keeping")
        if type in SHORT:
            check_rule(title, body, type)
        if type == "event" and not EVENT_DATE.match(title.strip()):
            raise RecordError("an event's title starts with the date it happened (YYYY-MM-DD …) — an event is something that "
                              "HAPPENED; for how something IS now, use a fact")
        quote = owner_quote.strip()
        default = {"rule": "active", "decision": "accepted", "fact": "current", "lesson": "active", "loose_end": "open",
                   "message": "open", "preference": "active", "event": "current"}[type]
        st = status.strip() or default
        allowed = ("accepted", "declined", "proposed") + (("superseded",) if source else ())   # history may arrive superseded
        if type == "decision" and st not in allowed:
            raise RecordError("decision status must be accepted / declined / proposed (supersede via `resolve`)")
        # THE approval rule
        proposed_reason = ""
        if claims_owner_approval and not quote:
            proposed_reason = f"claims {self.owner}'s approval without their quoted words"
        elif type == "rule" and project.strip() == GLOBAL and not quote:
            proposed_reason = f"a global rule needs {self.owner}'s quoted words"
        elif type == "preference" and not quote:
            proposed_reason = f"a preference describes {self.owner} — it needs their quoted words"
        if proposed_reason:
            st = "proposed"
        auto = []
        if self.tagger is not None and type in AUTO_TAG_TYPES:
            try:
                auto = list(self.tagger(type, project.strip(), title.strip(), entity) or [])
            except Exception:                                  # a tagging hiccup must never block a write
                auto = []
            if auto:
                entity = ", ".join([e for e in [entity.strip()] if e] + auto)
        with self._lock, self._con() as con:
            con.execute("BEGIN IMMEDIATE")
            prefix = TYPES[type]
            n = (con.execute("SELECT n FROM counters WHERE prefix=?", (prefix,)).fetchone() or [0])[0] + 1
            con.execute("INSERT OR REPLACE INTO counters VALUES(?,?)", (prefix, n))
            now = _now()
            rec = {"id": f"{prefix}-{n:04d}", "type": type, "project": project.strip(), "title": title.strip(),
                   "body": body.strip(), "because": because.strip(), "revisit_if": revisit_if.strip(),
                   "entity": norm_tags(entity), "status": st, "owner_quote": quote, "created": created or now,
                   "updated": now, "version": 1, "source": source}
            self._save(con, rec, actor, proposed_reason or ("imported from " + source if source else "created"))
            con.commit()
        return {**rec, **({"note": f"stored as PROPOSED: {proposed_reason} — ask {self.owner}"} if proposed_reason else {}),
                **({"auto_tagged": auto} if auto else {})}

    def state(self, project: str, text: str, actor: str = "agent") -> dict:
        """The live 'where this thread/project is' note (one per project, every update versioned)."""
        if not project.strip() or not text.strip():
            raise RecordError("project and text are required")
        rid = "S-" + re.sub(r"[^a-z0-9-]", "-", project.strip().lower())
        with self._lock, self._con() as con:
            con.execute("BEGIN IMMEDIATE")
            old = con.execute("SELECT * FROM records WHERE id=?", (rid,)).fetchone()
            now = _now()
            rec = {"id": rid, "type": "state", "project": project.strip(), "title": f"state of {project.strip()}",
                   "body": text.strip(), "because": "", "revisit_if": "", "entity": "", "status": "current",
                   "owner_quote": "", "created": old["created"] if old else now, "updated": now,
                   "version": (old["version"] + 1) if old else 1}
            self._save(con, rec, actor, "state update")
            con.commit()
        return rec

    def mark_cutover(self, project: str, date: str, note: str = "", owner_quote: str = "", actor: str = "cutover") -> dict:
        """Mark a project as CUT OVER to the brain (one per project): from then on its brief comes from records only and its
        STATUS/decisions files are frozen history. Idempotent: re-marking returns the existing marker."""
        p = project.strip()
        if not p or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date.strip()):
            raise RecordError("project and date (YYYY-MM-DD) are required")
        existing = self.cutover_of(p)
        if existing:
            return existing
        with self._lock, self._con() as con:
            con.execute("BEGIN IMMEDIATE")
            n = (con.execute("SELECT n FROM counters WHERE prefix='C'").fetchone() or [0])[0] + 1
            con.execute("INSERT OR REPLACE INTO counters VALUES('C',?)", (n,))
            now = _now()
            rec = {"id": f"C-{n:04d}", "type": "cutover", "project": p, "title": f"{p} cut over to the brain on {date.strip()}",
                   "body": note.strip(), "because": "", "revisit_if": "", "entity": "", "status": "active",
                   "owner_quote": owner_quote.strip(), "created": date.strip(), "updated": now, "version": 1, "source": ""}
            self._save(con, rec, actor, "cutover marked")
            con.commit()
        return rec

    def amend(self, id: str, reason: str, title: str = "", body: str = "", because: str = "", revisit_if: str = "",
              entity: str = "", actor: str = "agent") -> dict:
        """Correct a record IN PLACE (v0.9.0, global rule R-0051): a new version of the SAME id — typo, stale reference, missing
        detail. Status, type, project and the owner's quote can't be amended (a change of mind = a new record that supersedes).
        Rules are re-checked against the length limits."""
        if not reason.strip():
            raise RecordError("amend needs a reason (what you corrected and why) — it goes into the record's history")
        changes = {k: v.strip() for k, v in (("title", title), ("body", body), ("because", because),
                                              ("revisit_if", revisit_if), ("entity", entity)) if v.strip()}
        if not changes:
            raise RecordError("nothing to amend: give at least one of title, body, because, revisit_if, entity")
        with self._lock, self._con() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM records WHERE id=?", (id.strip(),)).fetchone()
            if not row:
                raise RecordError(f"no record {id}")
            rec = dict(row)
            if rec["type"] == "state":
                raise RecordError("state records change with `state`, not amend")
            if rec["status"] in ("superseded", "retired"):
                raise RecordError(f"{id} is {rec['status']} — amend its replacement instead")
            if "entity" in changes:
                changes["entity"] = norm_tags(changes["entity"])        # v0.13.0: a comma list of entity names
            rec.update(changes)
            if "title" in changes or "body" in changes:
                rec["asks"] = ""                                         # stale questions mislead; regenerated nightly
            if rec["type"] in SHORT:
                check_rule(rec["title"], rec["body"], rec["type"])
            rec["updated"], rec["version"] = _now(), rec["version"] + 1
            self._save(con, rec, actor, f"amended ({', '.join(changes)}): {reason.strip()}")
            con.commit()
        return rec

    def note(self, id: str, note: str, actor: str = "agent") -> dict:
        """v0.25.1: a history entry without changing the record's content (the owner's "confirmed" / "still wanted" from the
        console queue). Bumps the version and `updated`, so a touched loose end is no longer stale."""
        if not note.strip():
            raise RecordError("a note needs text")
        with self._lock, self._con() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM records WHERE id=?", (id.strip(),)).fetchone()
            if not row:
                raise RecordError(f"no record {id}")
            rec = dict(row)
            rec["updated"], rec["version"] = _now(), rec["version"] + 1
            self._save(con, rec, actor, note.strip())
            con.commit()
        return rec

    def move(self, ids: list[str], project: str, reason: str, owner_quote: str, actor: str = "agent") -> dict:
        """v0.26.8: move records to another project — same id, every version kept (a new version records the move), the
        owner's quote untouched, re-indexed. Owner-gated: needs their quoted words, which go into each record's history.
        All or nothing: one record that can't move stops the whole call before anything changes."""
        project, reason, quote = project.strip(), reason.strip(), owner_quote.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", project or ""):
            raise RecordError("to: a project name")
        if not quote:
            raise RecordError(f"moving records needs {self.owner}'s quoted words (owner_quote) — it changes who sees them")
        if not reason:
            raise RecordError("a move needs a reason (it goes into each record's history)")
        ids = [i.strip() for i in ids if i.strip()]
        if not ids:
            raise RecordError("ids: at least one record id")
        moved, unchanged = [], []
        with self._lock, self._con() as con:
            con.execute("BEGIN IMMEDIATE")
            rows = []
            for rid in ids:
                row = con.execute("SELECT * FROM records WHERE id=?", (rid,)).fetchone()
                if not row:
                    raise RecordError(f"no record {rid} — nothing was moved")
                if row["type"] in ("state", "cutover"):
                    raise RecordError(f"{rid} is a {row['type']} record — those belong to their project; nothing was moved")
                if project == GLOBAL and row["type"] not in ("rule", "preference"):
                    raise RecordError(f"{rid}: only rules and preferences can be global — nothing was moved")
                rows.append(dict(row))
            for rec in rows:
                if rec["project"] == project:
                    unchanged.append(rec["id"])
                    continue
                old = rec["project"]
                rec.update(project=project, updated=_now(), version=rec["version"] + 1)
                self._save(con, rec, actor, f"moved from {old} to {project}: {reason} — {self.owner}: “{quote[:300]}”")
                moved.append({"id": rec["id"], "from": old})
            con.commit()
        return {"moved": moved, "already_there": unchanged, "to": project}

    def retire_cutover(self, project: str, reason: str, owner_quote: str = "", actor: str = "cutover") -> dict:
        """Undo a cutover (v0.9.0): the marker is retired, so the brief goes back to 'files + records'. Needs the owner's words."""
        cut = self.cutover_of(project)
        if not cut:
            raise RecordError(f"{project} is not cut over")
        if not owner_quote.strip():
            raise RecordError(f"undoing a cutover needs {self.owner}'s quoted words (owner_quote)")
        with self._lock, self._con() as con:
            con.execute("BEGIN IMMEDIATE")
            rec = dict(con.execute("SELECT * FROM records WHERE id=?", (cut["id"],)).fetchone())
            rec["status"], rec["updated"], rec["version"] = "retired", _now(), rec["version"] + 1
            rec["body"] += f"\n\n[cutover undone {_now()[:10]}] {reason.strip()}"
            rec["owner_quote"] = owner_quote.strip()
            self._save(con, rec, actor, f"cutover undone: {reason.strip()}")
            con.commit()
        return rec

    def imported_files(self, project: str) -> set[str]:
        """The project files that were imported into records (from `source` = 'project:rel#…') — frozen once cut over."""
        with self._con() as con:
            rows = con.execute("SELECT DISTINCT source FROM records WHERE project=? AND source LIKE ?",
                               (project, project + ":%")).fetchall()
        return {r[0].split(":", 1)[1].split("#", 1)[0] for r in rows}

    def cut_over_projects(self) -> set[str]:
        return {r["project"] for r in self.list(type="cutover", status={"active"}, limit=1000)}

    def cutover_of(self, project: str) -> dict | None:
        rows = self.list(project=project, type="cutover", status={"active"}, limit=1)
        return rows[0] if rows else None

    def send(self, to_project: str, text: str, from_project: str = "", actor: str = "agent") -> dict:
        title = text.strip().splitlines()[0][:120] if text.strip() else ""
        body = (f"from {from_project}: " if from_project else "") + text.strip()
        return self.record("message", to_project, title, body, actor=actor)

    def resolve(self, id: str, outcome: str, owner_quote: str = "", superseded_by: str = "", actor: str = "agent") -> dict:
        """Close/decide a record. outcome: loose_end/message → any text (resolved); decision/rule proposal → `approve` /
        `decline`; decision → `supersede` (+ superseded_by); fact → `supersede`; rule → `retire`."""
        with self._lock, self._con() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM records WHERE id=?", (id.strip(),)).fetchone()
            if not row:
                raise RecordError(f"no record {id}")
            rec = dict(row)
            o = outcome.strip().lower()
            note = outcome.strip()
            if rec["type"] in ("loose_end", "message"):
                rec["status"] = "resolved"
                rec["body"] += f"\n\n[resolved {_now()[:10]}] {outcome.strip()}"
            elif o in ("approve", "approved"):
                if rec["status"] != "proposed":
                    raise RecordError(f"{id} is {rec['status']}, not proposed")
                if not owner_quote.strip():
                    raise RecordError(f"approving needs {self.owner}'s quoted words (owner_quote)")
                rec["status"] = "accepted" if rec["type"] == "decision" else "active"
                rec["owner_quote"] = owner_quote.strip()
            elif o in ("decline", "declined"):
                if rec["type"] not in ("decision", "rule", "preference"):
                    raise RecordError("only decisions/rules/preferences can be declined")
                rec["status"] = "declined"
                rec["owner_quote"] = owner_quote.strip() or rec["owner_quote"]
            elif o in ("supersede", "superseded"):
                if rec["type"] not in ("decision", "fact", "rule", "preference", "lesson", "event"):   # v0.20.8 lessons, v0.23 events
                    raise RecordError("only decisions/facts/rules/preferences/lessons/events can be superseded")
                rec["status"] = "superseded"
                rec["body"] += f"\n\n[superseded {_now()[:10]}" + (f" by {superseded_by}]" if superseded_by else "]")
            elif o == "retire" and rec["type"] in SHORT:
                rec["status"] = "retired"
            else:
                raise RecordError("outcome must be: any text (loose_end/message), approve, decline, supersede, retire "
                                  "(rule/preference)")
            rec["updated"], rec["version"] = _now(), rec["version"] + 1
            self._save(con, rec, actor, note)
            con.commit()
        return rec

    # ── "not a duplicate" (v0.22.0) ─────────────────────────────────────────────────────────────────────
    def mark_distinct(self, a: str, b: str, note: str = "", actor: str = "agent") -> dict:
        """Two records someone read and judged NOT duplicates — the gardener stops pairing them. Neither record changes."""
        a, b = sorted((a.strip(), b.strip()))
        if a == b:
            raise RecordError("a record can't be distinct from itself")
        with self._lock, self._con() as con:
            for i in (a, b):
                if not con.execute("SELECT 1 FROM records WHERE id=?", (i,)).fetchone():
                    raise RecordError(f"no record {i}")
            con.execute("INSERT OR REPLACE INTO distinct_pairs VALUES(?,?,?,?,?)", (a, b, note.strip(), actor, _now()))
            con.commit()
        self._dump_distinct()
        return {"distinct": [a, b], "note": note.strip(), "effect": "the gardener no longer reports this pair as duplicates"}

    def distinct_pairs(self) -> set[tuple[str, str]]:
        with self._con() as con:
            return {(r[0], r[1]) for r in con.execute("SELECT a, b FROM distinct_pairs")}

    def _dump_distinct(self):
        if not self.dump_dir:
            return
        with self._con() as con:
            rows = [dict(r) for r in con.execute("SELECT * FROM distinct_pairs ORDER BY a, b")]
        self.dump_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dump_dir / "._distinct.json.tmp"
        tmp.write_text(json.dumps({"distinct_pairs": rows}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.dump_dir / "_distinct.json")

    # ── project settings (v0.11.0, D-0060) ───────────────────────────────────────────────────────────
    # visibility: open (default) | private — a private project is hidden from every other project's search; its own agents
    # (searching with project=<it>) and the owner (include_private) still see it. embed: True (default) | False — False = its
    # text is never sent to the embedding server. TIGHTENING (→ private, → no embedding) is free; LOOSENING needs the owner's
    # quoted words, so an agent can never quietly un-private something.
    def project_settings(self, name: str) -> dict:
        with self._con() as con:
            row = con.execute("SELECT * FROM projects WHERE name=?", (name.strip(),)).fetchone()
        return dict(row, embed=bool(row["embed"])) if row else {"name": name.strip(), "description": "", "visibility": "open",
                                                                 "embed": True, "owner_quote": "", "version": 0}

    def sources(self) -> set[str]:
        """Every import source (`project:path#…`) — what a cutover already brought in."""
        with self._con() as con:
            return {r[0] for r in con.execute("SELECT source FROM records WHERE source != ''")}

    def all_project_settings(self) -> list[dict]:
        """v0.26.3: kept for 2 s (the entity card asked ~1,100 times per call at 10k records); set_project clears it, and
        another process's change (the cutover CLI) shows within the 2 s."""
        now = time.time()
        hit = getattr(self, "_projects_cache", None)
        if hit is None or now - hit[0] > 2.0:
            with self._con() as con:
                hit = (now, [dict(r, embed=bool(r["embed"])) for r in con.execute("SELECT * FROM projects ORDER BY name")])
            self._projects_cache = hit
        return [dict(r) for r in hit[1]]

    def private_projects(self) -> set[str]:
        return {p["name"] for p in self.all_project_settings() if p["visibility"] == "private"}

    def no_embed_projects(self) -> set[str]:
        return {p["name"] for p in self.all_project_settings() if not p["embed"]}

    def set_project(self, name: str, description: str | None = None, visibility: str | None = None, embed: bool | None = None,
                    owner_quote: str = "", actor: str = "agent", note: str = "") -> dict:
        self._projects_cache = None
        name = name.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name or ""):
            raise RecordError("project name: letters, digits, . _ - (the workspace folder's name)")
        if visibility is not None and visibility not in ("open", "private"):
            raise RecordError("visibility must be open or private")
        if description is not None and len(description.strip()) > 400:
            raise RecordError("description: one or two lines (≤400 characters) — the detail belongs in the project's docs")
        quote = owner_quote.strip()
        with self._lock, self._con() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM projects WHERE name=?", (name,)).fetchone()
            cur = dict(row) if row else {"name": name, "description": "", "visibility": "open", "embed": 1, "owner_quote": "",
                                         "version": 0}
            loosen = []
            if visibility == "open" and cur["visibility"] == "private":
                loosen.append("make it open (visible to other projects' searches)")
            if embed is True and not cur["embed"]:
                loosen.append("send its text to the embedding server")
            if loosen and not quote:
                con.rollback()
                raise RecordError(f"{name}: to {' and '.join(loosen)} needs {self.owner}'s quoted words (owner_quote) — "
                                  "tightening (private, no embedding) doesn't")
            new = dict(cur)
            if description is not None:
                new["description"] = description.strip()
            if visibility is not None:
                new["visibility"] = visibility
            if embed is not None:
                new["embed"] = int(bool(embed))
            if quote:
                new["owner_quote"] = quote
            if new == cur and row:
                con.rollback()
                return dict(cur, embed=bool(cur["embed"]))
            new["updated"], new["version"] = _now(), cur["version"] + 1
            con.execute("INSERT OR REPLACE INTO projects(name, description, visibility, embed, owner_quote, updated, version) "
                        "VALUES(:name, :description, :visibility, :embed, :owner_quote, :updated, :version)", new)
            con.execute("INSERT INTO project_history VALUES(?,?,?,?,?,?)",
                        (name, new["version"], json.dumps(new, ensure_ascii=False), new["updated"], actor,
                         note or ("created" if not row else "changed")))
            con.commit()
        if self.dump_dir:
            self._dump_projects()
        return dict(new, embed=bool(new["embed"]))

    def _dump_projects(self):
        with self._con() as con:
            data = {"projects": [dict(r) for r in con.execute("SELECT * FROM projects ORDER BY name")],
                    "history": [dict(r) for r in con.execute("SELECT * FROM project_history ORDER BY name, version")]}
        self.dump_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dump_dir / "._projects.json.tmp"
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.dump_dir / "_projects.json")

    # ── reads ────────────────────────────────────────────────────────────────────────────────────────
    def get(self, id: str) -> dict | None:
        with self._con() as con:
            row = con.execute("SELECT * FROM records WHERE id=?", (id.strip(),)).fetchone()
            if not row:
                return None
            hist = [{"version": v["version"], "changed": v["changed"], "actor": v["actor"], "note": v["note"]}
                    for v in con.execute("SELECT version, changed, actor, note FROM versions WHERE id=? ORDER BY version",
                                         (id.strip(),))]
        return {**dict(row), "history": hist}

    def list(self, project: str | None = None, type: str | None = None, status: set[str] | None = None,
             entity: str | None = None, limit: int = 50, order: str = "updated") -> list[dict]:
        sql, p = "SELECT * FROM records WHERE 1=1", []
        if project:
            sql += " AND project=?"; p.append(project)
        if type:
            sql += " AND type=?"; p.append(type)
        if status:
            sql += " AND status IN (%s)" % ",".join("?" * len(status)); p += list(status)
        if entity:                                                   # v0.13.0: matches any tag in the list
            sql += " AND (',' || replace(lower(entity), ' ', '') || ',') LIKE ?"
            p.append("%," + entity.lower().replace(" ", "") + ",%")
        order = "created" if order == "created" else "updated"              # v0.27.0: the brief lists by when it was made
        with self._con() as con:
            return [dict(r) for r in con.execute(sql + f" ORDER BY {order} DESC LIMIT ?", p + [limit])]

    def entity_tags(self) -> set[str]:
        """Every entity name any record is tagged with."""
        with self._con() as con:
            return {t for (e,) in con.execute("SELECT DISTINCT entity FROM records WHERE entity != ''") for t in split_tags(e)}

    def entity_counts(self, project: str) -> dict[str, int]:
        """How many of a project's live records are tagged with each entity (the brief's map for non-fleet projects)."""
        out: dict[str, int] = {}
        with self._con() as con:
            for (e,) in con.execute("SELECT entity FROM records WHERE project=? AND entity != '' AND status NOT IN "
                                    "('superseded', 'retired', 'declined')", (project,)):
                for t in split_tags(e):
                    out[t] = out.get(t, 0) + 1
        return out

    def tag_projects(self, tag: str) -> dict[str, int]:
        """v0.28.0: {project: live records tagged `tag`} — where a tag is already in use."""
        t, out = tag.strip().lower(), {}
        with self._con() as con:
            for p, e in con.execute("SELECT project, entity FROM records WHERE entity LIKE ? AND status NOT IN "
                                    "('superseded', 'retired', 'declined')", (f"%{t}%",)):
                if t in {x.lower() for x in split_tags(e)}:
                    out[p] = out.get(p, 0) + 1
        return out

    def search(self, q: str, n=5, projects=None, include_private=False, private=frozenset()) -> list[dict]:
        fq_and, fq_or = fts_query(q, "and"), fts_query(q, "or")
        if not fq_or:
            return []
        terms = query_terms(q)
        seen, out = set(), []
        # v0.27.0 (review F-0514): the project filter is IN the query — filtering after "best 50 overall" let big projects
        # crowd a small project's records out
        where, args = "", []
        if projects:
            ps = list(dict.fromkeys(list(projects) + [GLOBAL]))
            where, args = f" AND r.project IN ({','.join('?' * len(ps))})", ps
        with self._con() as con:
            for fq in (fq_and, fq_or):
                for r in con.execute(f"""SELECT r.*, bm25(records_fts, 0, 6.0, 1.0, 2.0) AS score FROM records_fts
                                        JOIN records r ON r.id = records_fts.id WHERE records_fts MATCH ?{where}
                                        ORDER BY score LIMIT 50""", (fq, *args)):
                    d = dict(r)
                    if d["id"] in seen or (projects and d["project"] not in projects and d["project"] != GLOBAL):
                        continue
                    if not include_private and d["project"] in private and not (projects and d["project"] in projects):
                        continue
                    seen.add(d["id"])
                    d["coverage"] = coverage(terms, f"{d['title']} {d['body']} {d['because']} {d['entity']}")
                    out.append(d)
        out.sort(key=lambda d: (-d["coverage"], d["score"]))
        return out[:n]

    # ── dump / restore ───────────────────────────────────────────────────────────────────────────────
    def dump(self, folder: Path) -> int:
        """One JSON file per record (current row + full version history) — readable history + restore source."""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        n, keep = 0, set()
        with self._con() as con:
            for row in con.execute("SELECT * FROM records ORDER BY id"):
                rec = dict(row)
                versions = [json.loads(v["data"]) | {"_actor": v["actor"], "_note": v["note"]}
                            for v in con.execute("SELECT data, actor, note FROM versions WHERE id=? ORDER BY version",
                                                 (rec["id"],))]
                name = f"{rec['id']}.json"
                keep.add(name)
                (folder / name).write_text(json.dumps({"record": rec, "versions": versions}, indent=1,
                                                      ensure_ascii=False) + "\n", encoding="utf-8")
                n += 1
        for f in folder.glob("*.json"):
            if f.name not in keep and f.name not in ("_projects.json", "_distinct.json"):
                f.unlink()
        self.dump_dir, saved = folder, self.dump_dir
        try:
            self._dump_projects()
            self._dump_distinct()
        finally:
            self.dump_dir = saved
        return n

    @classmethod
    def restore_from_dump(cls, folder: Path, db_path: Path) -> "Records":
        if Path(db_path).exists():
            raise RecordError(f"{db_path} exists — restore only into a NEW file")
        r = cls(db_path)
        with r._con() as con:
            pj = Path(folder) / "_projects.json"                 # v0.11.0 project settings
            if pj.is_file():
                d = json.loads(pj.read_text(encoding="utf-8"))
                for p in d.get("projects", []):
                    con.execute("INSERT INTO projects(name, description, visibility, embed, owner_quote, updated, version) "
                                "VALUES(:name, :description, :visibility, :embed, :owner_quote, :updated, :version)", p)
                for h in d.get("history", []):
                    con.execute("INSERT INTO project_history VALUES(:name, :version, :data, :changed, :actor, :note)", h)
            dj = Path(folder) / "_distinct.json"                 # v0.22.0 "not a duplicate" pairs
            if dj.is_file():
                for d in json.loads(dj.read_text(encoding="utf-8")).get("distinct_pairs", []):
                    con.execute("INSERT OR REPLACE INTO distinct_pairs VALUES(:a, :b, :note, :actor, :at)", d)
            for f in sorted(Path(folder).glob("*.json")):
                if f.name in ("_projects.json", "_distinct.json"):
                    continue
                d = json.loads(f.read_text(encoding="utf-8"))
                for v in d["versions"]:
                    actor, note = v.pop("_actor", "restore"), v.pop("_note", "")
                    con.execute("INSERT INTO versions VALUES(?,?,?,?,?,?)",
                                (v["id"], v["version"], json.dumps(v, ensure_ascii=False), v["updated"], actor, note))
                rec = {"source": "", "asks": "", **d["record"]}      # dumps before v2.2 / v0.24.0 lack these
                con.execute("""INSERT INTO records(id, type, project, title, body, because, revisit_if, entity, status,
                               owner_quote, created, updated, version, source, asks) VALUES(:id, :type, :project, :title,
                               :body, :because, :revisit_if, :entity, :status, :owner_quote, :created, :updated, :version,
                               :source, :asks)""", rec)
                r._fts(con, rec)
                m = re.match(r"([A-Z])-(\d+)$", rec["id"])
                if m:
                    con.execute("""INSERT INTO counters VALUES(?,?) ON CONFLICT(prefix) DO UPDATE SET
                                   n = max(n, excluded.n)""", (m.group(1), int(m.group(2))))
            con.commit()
        return r
