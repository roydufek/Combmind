"""The search index: markdown split into sections, SQLite FTS5, ranked the way hub `brain-search.py` ranks (ported as-is:
bm25 weights 6/1/3, AND+OR candidate pool, coverage re-rank, canonical-doc edge, one hit per file).

The index is a disposable cache built from the mirror (`<sources>/manifest.json` + the files it lists). Delete it any time.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

SCHEMA_VERSION = 2          # 2: src = <root dir>/<src> (multi-host mirror, 12-08) → rebuild
UNSEARCHED_KINDS = {"memindex", "inventory"}       # in the corpus for briefs/entities, not ranked search
CANONICAL = {"infra", "shared", "standard", "kernel", "memory", "runbook", "reference"}
CANONICAL_EDGE = 1.3
STOPWORDS = set("""a an and are as at be but by can did do does done for from had has have how i if in into is it its
me my no not of on or our so than that the their then there these this those to was we were what when where which
who why will with you your about after again all also any because been before being both each few further here
just more most other over same should some such too under until up very via vs get got gets use used using
need needs want make way thing things""".split())
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def split_sections(text: str):
    """Split markdown by ATX headings (ignoring fenced code). Returns [(line_no, heading_path, body)]."""
    lines = text.splitlines()
    meta_title, start = "", 0
    if lines and lines[0].strip() == "---":                      # memory-style frontmatter
        for i in range(1, min(len(lines), 40)):
            if lines[i].strip() == "---":
                fm = lines[1:i]
                name = next((l.split(":", 1)[1].strip() for l in fm if l.startswith("name:")), "")
                desc = next((l.split(":", 1)[1].strip() for l in fm if l.startswith("description:")), "")
                meta_title = " — ".join(x for x in (name, desc) if x)
                start = i + 1
                break
    stack, cur_line, cur_body, fence = [], start + 1, [], None
    sections = []

    def flush():
        body = "\n".join(cur_body).strip()
        path = " › ".join(h for _, h in stack)
        if body or path:
            sections.append((cur_line, path, body))

    for i in range(start, len(lines)):
        ln = lines[i]
        f = FENCE.match(ln)
        if f:
            mark = f.group(1)
            if fence is None:
                fence = (mark[0], len(mark))
            elif mark[0] == fence[0] and len(mark) >= fence[1] and not ln.strip()[len(mark):].strip():
                fence = None
        m = None if fence else HEADING.match(ln)
        if m:
            flush()
            level, title = len(m.group(1)), m.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            cur_line, cur_body = i + 1, []
        else:
            cur_body.append(ln)
    flush()
    if meta_title:
        sections = [(l, (meta_title + (" › " + h if h else "")), b) for l, h, b in sections] or [(1, meta_title, "")]
    return sections


def query_terms(raw: str):
    words = re.findall(r"\w+", raw.lower())
    kept = [w for w in words if w not in STOPWORDS] or words
    return list(dict.fromkeys(kept))


def fts_query(raw: str, mode: str) -> str:
    phrases = re.findall(r'"([^"]+)"', raw)
    rest = re.sub(r'"[^"]+"', " ", raw)
    parts = ['"' + " ".join(re.findall(r"\w+", ph)) + '"' for ph in phrases if re.findall(r"\w+", ph)]
    parts += ['"' + t + '"' for t in query_terms(rest)]
    return (" OR " if mode == "or" else " ").join(parts) if parts else ""


def coverage(terms, text):
    """How many query terms appear in text (cheap stem: long words match on their first len-2 chars)."""
    toks = set(re.findall(r"\w+", text.lower()))
    n = 0
    for t in terms:
        if len(t) <= 4:
            n += any(x == t or (x.startswith(t) and len(x) <= len(t) + 2) for x in toks)
        else:
            stem = t[:max(4, len(t) - 2)]
            n += any(x.startswith(stem) for x in toks)
    return n


@dataclass
class Hit:
    project: str
    kind: str
    rel: str
    line: int
    heading: str
    mtime: float
    snippet: str
    match: str            # "all" or "k/n" query words covered
    more: int             # other matching sections in the same file

    @property
    def id(self) -> str:
        return f"{self.project}:{self.rel}#L{self.line}"

    def as_dict(self) -> dict:
        return {"id": self.id, "project": self.project, "kind": self.kind, "file": self.rel, "line": self.line,
                "heading": self.heading[:200], "date": time.strftime("%Y-%m-%d", time.localtime(self.mtime)),
                "match": self.match, "more_sections_in_file": self.more,
                "snippet": re.sub(r"\s+", " ", self.snippet or "").strip()[:400]}


def memories_left_behind(data: Path, legacy: str = "sources", imported=frozenset()) -> dict[str, dict]:
    """See Index.memories_left_behind — usable without an Index (the session check has only the data folder). `imported` =
    record sources (`project:rel`): a memory already imported as a record (a cutover) isn't lost, so it isn't reported."""
    data = Path(data)
    per = []
    for root in [data / legacy] + [p for p in sorted(data.glob("sources-*")) if p.is_dir() and "." not in p.name]:
        try:
            per.append((root, json.loads((root / "manifest.json").read_text(encoding="utf-8"))))
        except (OSError, ValueError):
            continue
    moved: dict[str, set] = {}
    for root, m in per:
        if root.name != legacy:
            for f in m.get("files", []):
                moved.setdefault(f["project"], set()).add(f["rel"].rsplit("/", 1)[-1] if f.get("kind") == "memory" else "")
    out: dict[str, dict] = {}
    for root, m in per:
        if root.name != legacy:
            continue
        for f in m.get("files", []):
            name = f["rel"].rsplit("/", 1)[-1]
            if f.get("kind") == "memory" and f["project"] in moved and name not in moved[f["project"]] and name != "MEMORY.md" \
                    and f"{f['project']}:{f['rel']}" not in imported:
                d = out.setdefault(f["project"], {"count": 0, "examples": [], "from": "the first machine's copy (legacy root)"})
                d["count"] += 1
                if len(d["examples"]) < 5:
                    d["examples"].append(name)
    return out


class Index:
    """One writer (the refresher), many readers. Each call opens its own connection (thread-safe, WAL)."""

    def __init__(self, db_path: Path, sources: Path):
        self.db_path, self.sources = Path(db_path), Path(sources)
        self._lock = threading.Lock()
        self._manifest_private: set[str] = set()       # from the mirror manifests (the legacy hub settings file)
        self.private_source = lambda: set()             # v0.11.0: the brain's own project settings (server wires Records in)
        with self._con() as con:
            self._init(con)

    @contextmanager
    def _con(self):
        """A short-lived connection, always CLOSED (sqlite3's own context manager only commits)."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=5)
        try:
            con.execute("PRAGMA busy_timeout=5000")
            con.execute("PRAGMA journal_mode=WAL")
            yield con
        finally:
            con.close()

    def _init(self, con):
        con.executescript("""
          CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
          CREATE TABLE IF NOT EXISTS files(src TEXT PRIMARY KEY, project TEXT, kind TEXT, rel TEXT, mtime REAL, size INTEGER);
          CREATE VIRTUAL TABLE IF NOT EXISTS sections USING fts5(
              title, body, fileword, src UNINDEXED, project UNINDEXED, kind UNINDEXED, rel UNINDEXED,
              line UNINDEXED, mtime UNINDEXED, tokenize='porter unicode61 remove_diacritics 2');
        """)
        row = con.execute("SELECT v FROM meta WHERE k='schema'").fetchone()
        if row is None:
            con.execute("INSERT OR REPLACE INTO meta VALUES('schema', ?)", (str(SCHEMA_VERSION),))
            con.commit()
        elif row[0] != str(SCHEMA_VERSION):
            con.executescript("DROP TABLE IF EXISTS sections; DROP TABLE IF EXISTS files; DELETE FROM meta;")
            self._init(con)

    @property
    def private(self) -> set[str]:
        """Private projects = the brain's project settings ∪ any mirror manifest's list (v0.11.0: both, so moving the list
        from the hub file into the brain never opens a gap)."""
        try:
            own = set(self.private_source())
        except Exception:                      # settings unreadable → fail closed on what the manifests say
            own = set()
        return own | self._manifest_private

    @private.setter
    def private(self, value):
        self._manifest_private = set(value)

    # ── refresh from the mirror ──────────────────────────────────────────────────────────────────────
    def roots(self) -> list[Path]:
        """Mirror roots: `sources-<host>` per pushing host (e.g. the brain host's own projects = `sources-<its name>`) + the
        legacy `sources` (the first host of an early install — lowest priority: a project present on any other host is
        indexed from there). No root is required: v0.11.0 refreshes from whichever roots exist, so a host can be retired. Swap temp dirs (`*.new`/`*.old`)
        are never roots."""
        data = self.sources.parent
        extra = [p for p in sorted(data.glob("sources-*")) if p.is_dir() and "." not in p.name]
        return [self.sources] + extra

    def manifest(self) -> dict:
        """All roots merged. `src` becomes `<root dir>/<src>`. A project that exists on another host MOVED there: the legacy
        root's (now frozen) copy of it is dropped, so it is indexed once, from its live home. Private lists are unioned."""
        per = []
        for root in self.roots():
            p = root / "manifest.json"
            if p.is_file():
                per.append((root, json.loads(p.read_text(encoding="utf-8"))))
        moved = {f["project"] for root, m in per if root != self.sources for f in m.get("files", [])}
        files, private, gen = [], set(), ""
        for root, m in per:
            private |= set(m.get("private", []))
            gen = max(gen, m.get("generated", ""))
            for f in m.get("files", []):
                if root == self.sources and f["project"] in moved:
                    continue
                files.append({**f, "src": f"{root.name}/{f['src']}"})
        return {"files": files, "private": sorted(private), "generated": gen}

    def memories_left_behind(self, imported=frozenset()) -> dict[str, dict]:
        """v0.26.6 (T-0081 #1, L-0422): a project that MOVED to another host is indexed from there only — so the agent
        memories that exist only in the legacy root's copy (Claude keeps them outside the project folder, so a moved repo
        doesn't bring them) would silently stop being read. {project: {"count", "examples", "from"}}; empty = nothing lost."""
        return memories_left_behind(self.sources.parent, self.sources.name, imported)

    def manifests_signature(self):
        """Changes whenever any root's manifest is swapped in (the server's refresher polls this)."""
        sig = []
        for root in self.roots():
            p = root / "manifest.json"
            sig.append((root.name, p.stat().st_mtime if p.exists() else None))
        return tuple(sig)

    def _swapping(self) -> tuple[str, ...]:
        """Roots caught MID-SWAP: `receive` renames <root> → <root>.old, then <root>.new → <root>, so for a moment the root
        has no manifest (or doesn't exist) while a `.new`/`.old` sits next to it. Returns their `src` prefixes."""
        data, out = self.sources.parent, set()
        for p in list(data.glob("sources*.new")) + list(data.glob("sources*.old")):
            base = p.name.rsplit(".", 1)[0]
            if not (data / base / "manifest.json").is_file():
                out.add(base + "/")
        return tuple(sorted(out))

    def refresh(self) -> tuple[int, int]:
        """Re-index only what changed (mtime/size); drop files no longer in any manifest. Returns (changed, removed).
        v0.11.0: works from whichever roots have a manifest (the legacy root's is no longer required). A root caught MID-SWAP keeps its
        indexed files; a root that is simply gone (a retired host's mirror deleted) has its files dropped."""
        if not any((r / "manifest.json").is_file() for r in self.roots()):
            return 0, 0                   # no mirror at all yet: keep what we have (never wipe on missing manifests)
        with self._lock, self._con() as con:
            man = self.manifest()
            self.private = set(man.get("private", []))
            found = {f["src"]: f for f in man.get("files", [])}
            known = {r[0]: (r[1], r[2]) for r in con.execute("SELECT src, mtime, size FROM files")}
            keep = self._swapping()
            con.execute("BEGIN IMMEDIATE")
            removed = [s for s in known if s not in found and not (keep and s.startswith(keep))]
            for s in removed:
                con.execute("DELETE FROM sections WHERE src=?", (s,))
                con.execute("DELETE FROM files WHERE src=?", (s,))
            changed = 0
            for s, f in found.items():
                if known.get(s) == (f["mtime"], f["size"]):
                    continue
                con.execute("DELETE FROM sections WHERE src=?", (s,))
                if f["kind"] not in UNSEARCHED_KINDS:
                    self._index_file(con, s, f)
                con.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?)",
                            (s, f["project"], f["kind"], f["rel"], f["mtime"], f["size"]))
                changed += 1
            con.execute("INSERT OR REPLACE INTO meta VALUES('last_refresh', ?)", (time.strftime("%Y-%m-%d %H:%M:%S"),))
            con.execute("INSERT OR REPLACE INTO meta VALUES('manifest_generated', ?)", (man.get("generated", ""),))
            con.commit()
            return changed, len(removed)

    def _index_file(self, con, src, f):
        try:
            text = (self.sources.parent / src).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        rel = f["rel"]
        fileword = re.sub(r"[-_/.]+", " ", rel.rsplit(".", 1)[0])
        con.executemany(
            "INSERT INTO sections(title, body, fileword, src, project, kind, rel, line, mtime) VALUES(?,?,?,?,?,?,?,?,?)",
            [(title or rel, body, fileword, src, f["project"], f["kind"], rel, line, f["mtime"])
             for line, title, body in split_sections(text)])

    # ── query ────────────────────────────────────────────────────────────────────────────────────────
    def search(self, q: str, n=5, projects=None, kinds=None, since=None, include_private=False) -> list[Hit]:
        filters, params = [], []
        if projects:
            filters.append("project IN (%s)" % ",".join("?" * len(projects))); params += list(projects)
        # Private projects stay hidden unless named or include_private: their files, memory slugs of subfolders
        # (health-app), and notes queued for them in the hub's inbox/<project>/.
        for pv in ([] if include_private else sorted(p for p in self.private if not projects or p not in projects)):
            filters.append("project != ? AND project NOT LIKE ? AND rel NOT LIKE ?")
            params += [pv, pv + "-%", f"inbox/{pv}/%"]
        if kinds:
            filters.append("kind IN (%s)" % ",".join("?" * len(kinds))); params += list(kinds)
        if since:
            filters.append("mtime >= ?"); params.append(time.mktime(time.strptime(since, "%Y-%m-%d")))
        where = "".join(" AND " + f for f in filters)
        terms = query_terms(q)
        cands = {}
        with self._con() as con:
            for mode, limit in (("and", 100), ("or", 300)):
                fq = fts_query(q, mode)
                if not fq:
                    break
                for r in con.execute(
                        "SELECT project, kind, src, rel, line, title, mtime, "
                        "snippet(sections, 1, '[', ']', ' … ', 18), bm25(sections, 6.0, 1.0, 3.0) AS score, body "
                        "FROM sections WHERE sections MATCH ?" + where + " ORDER BY score LIMIT ?",
                        [fq] + params + [limit]):
                    cands.setdefault((r[2], r[4]), r)
        ranked = []
        for r in cands.values():
            covered = coverage(terms, f"{r[5]} {r[3]} {r[9]}")
            ranked.append((-covered, r[8] * (CANONICAL_EDGE if r[1] in CANONICAL else 1.0), r, covered))
        ranked.sort(key=lambda x: (x[0], x[1]))
        out, by_src = [], {}
        for _, _, r, c in ranked:
            if r[2] in by_src:
                by_src[r[2]].more += 1
                continue
            h = Hit(r[0], r[1], r[3], int(r[4]), r[5] or "", float(r[6]), r[7] or "",
                    "all" if c >= len(terms) else f"{c}/{len(terms)}", 0)
            by_src[r[2]] = h
            if len(out) < n:
                out.append(h)
        return out

    def headings(self, project: str, kinds=("decision", "memory", "lesson", "status"), limit: int = 150) -> list[str]:
        """v0.20.9: the section headings of a project's knowledge FILES (decisions, memories, lessons, STATUS) — what a project
        not yet cut over has written down outside the records. The curator checks against them."""
        with self._con() as con:
            rows = con.execute("SELECT DISTINCT title FROM sections WHERE project=? AND kind IN (%s) AND title != '' "
                               "ORDER BY mtime DESC LIMIT ?" % ",".join("?" * len(kinds)),
                               [project, *kinds, limit]).fetchall()
        return [r[0] for r in rows]

    # ── lookups used by get / entity / brief ─────────────────────────────────────────────────────────
    def file_row(self, project: str, rel: str):
        with self._con() as con:
            return con.execute("SELECT src, project, kind, rel, mtime FROM files WHERE project=? AND rel=?",
                               (project, rel)).fetchone()

    def files(self, project: str | None = None, kind: str | None = None):
        sql, params = "SELECT src, project, kind, rel, mtime FROM files WHERE 1=1", []
        if project:
            sql += " AND project=?"; params.append(project)
        if kind:
            sql += " AND kind=?"; params.append(kind)
        with self._con() as con:
            return con.execute(sql + " ORDER BY mtime DESC", params).fetchall()

    def read(self, src: str) -> str:
        return (self.sources.parent / src).read_text(encoding="utf-8", errors="replace")

    def projects(self) -> list[str]:
        with self._con() as con:
            return [r[0] for r in con.execute("SELECT DISTINCT project FROM files ORDER BY 1")]

    def stats(self) -> dict:
        with self._con() as con:
            nf = con.execute("SELECT count(*) FROM files").fetchone()[0]
            ns = con.execute("SELECT count(*) FROM sections").fetchone()[0]
            meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
        return {"files": nf, "sections": ns, "last_refresh": meta.get("last_refresh"),
                "mirror_generated": meta.get("manifest_generated")}

    def acceptance(self, lines, n=3):
        """`query | expected path substring(s, ';'-separated)` per line → (passed, total, report lines)."""
        passed = total = 0
        report = []
        for raw in lines:
            if not raw.strip() or raw.lstrip().startswith("#") or "|" not in raw:
                continue
            q, expect = [x.strip() for x in raw.split("|", 1)]
            wants = [w.strip().lower() for w in expect.split(";") if w.strip()]
            total += 1
            hits = self.search(q, n=10)
            rank = next((i + 1 for i, h in enumerate(hits)
                         if any(w in f"{h.project}/{h.rel}".lower() for w in wants)), None)
            ok = rank is not None and rank <= n
            passed += ok
            report.append(f"{'PASS' if ok else 'FAIL'}  rank {rank or '-':>2}  {q}  →  {expect}")
        return passed, total, report
