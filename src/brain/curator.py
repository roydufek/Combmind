"""The curator (v0.19.0, brain decision 0003 / D-0066 / D-0069): every night it reads the day's conversations and writes down
what the agents didn't — so capture no longer depends on an agent remembering mid-task.

What it does, per project, for messages it hasn't read yet (the owner's words + the agents' replies, never tool output):
  - asks the AI model (console → Settings → AI model) for candidates, each pointing at the message it came from;
  - drops anything already recorded (similar title in that project) or repeated;
  - RECORDS clear facts, lessons and loose ends (actor "curator", with a link to the source message);
  - records a decision or preference ONLY when the owner's words are quoted and the brain finds them word for word in that
    conversation (quotes.py) — otherwise it becomes a QUESTION;
  - unclear items become questions: a message to that project ("Curator question …"), which shows in its brief;
  - never writes rules (only the owner makes rules), at most MAX_RECORDS records and MAX_QUESTIONS questions per project a
    night, and stops at the nightly token budget (the rest waits for the next night).
Private projects are skipped unless the owner allowed them (a remote AI would read them). First run: it starts from the last
24 hours, not the whole history (the first-ingestion pass for a NEW install is separate — v0.20).
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import threading
import time
from pathlib import Path

from . import quotes
from .ai import AIError, AISettings, Model

MAX_RECORDS, MAX_QUESTIONS = 8, 3
BACKFILL_RECORDS = 100             # v0.24.1: default records a night from the history catch-up (all projects together);
                                   # v0.24.9: the `backfill_records` setting overrides it; v0.26.5: default 30 → 100 (D-0306)
SUMMARY_NOTE = """

THIS TEXT IS A SUMMARY of a long earlier conversation in "{project}" (written by the agent when the conversation was
compacted), not the conversation itself. Record the decisions, events (with their date), facts and lessons it states that
still matter. A decision or preference needs {owner}'s words copied EXACTLY from the summary where it quotes them (e.g. a
list of the user's messages) — otherwise skip it. Never set confidence "low": what isn't clear, skip."""
MEANING_NEW = 48                  # v0.25.4: at most this many uncached known titles embedded per request (the rest: keyword)
CHUNK_CHARS = 40_000              # ~10k tokens of conversation per model call
MSG_CHARS = 2_000
FIRST_RUN_HOURS = 24
SHOWN_KNOWN = 40                  # v0.25.4: known titles sent per model request — the ones most related to the stretch
                                  # (the full list, up to 220 records + 150 file headings, was 35–40 % of every request)
STOP = set("""the and for with that this from are was were will not but you your our has have had its into than then
there their them they what when where which who why how all any can also just about after before over only more most
some such very would should could been being does did done doing get got let make made use used using now new one two
yes yeah okay sure please thanks here out off too each per via""".split())
PROPOSE_TAG_RECORDS, PROPOSE_PAIRS = 75, 30   # v0.25.2: at most this many candidates looked at per night
TAG_PROMPT = """You help keep {owner}'s team memory tidy. Each record below names something in its title that is ALSO the name of
one of {owner}'s machines or services (the "Names" list says what each one is), but the name may mean something else there
(e.g. "Phoenix" the web framework is not the phoenix server; "Ollama" the software is not necessarily an ollama VM). For each record,
decide which of its candidates the record is really ABOUT as that machine or service. Answer with JSON only:
{{"items": [{{"id": "<record id>", "tags": ["<candidate>", ...], "why": "<one short sentence>"}}]}}
List a record only when at least one candidate clearly applies; never add a name that isn't among its candidates."""
PAIR_PROMPT = """Below are pairs of records from {owner}'s team memory that look alike. For each pair decide:
- "same": they say the same thing (one is redundant) → keep the more complete or more specific one;
- "contradict": they disagree about the same thing → keep the one that is current (usually the newer one);
- "different": related, but each says something the other doesn't → keep both.
Answer with JSON only: {{"items": [{{"pair": <n>, "verdict": "same" | "contradict" | "different", "keep": "<id>",
"why": "<one short sentence>"}}]}}. When unsure, say "different"."""
RATE = 800                       # v0.26.0: tokens a second when no run has been timed yet (12-18: 2.35M in 2,940 s)
OVERHEAD = 2000                  # instructions + the 40 known titles, per model request (v0.25.4, F-0418)
TRIM_PROMPT = """{owner}'s agents read the rules and preferences below IN FULL at the start of every session in the project
"{project}" — its brief is ~{tokens} tokens. Suggest how to make them shorter WITHOUT losing any must/never or any how-to that
matters. Each change is one of:
- "shorten": the same rule in fewer words — the new "title" (≤ 200 chars) and "text" (≤ 400 chars); keep every constraint,
  number, name and exception;
- "merge": two of these say the same thing — "keep" = the id that stays, "id" = the one that goes;
- "retire": it only repeats one of the GLOBAL rules listed (name its id in "why"), or it is clearly obsolete.
At most 8 changes, the biggest savings first. When unsure, leave a rule alone: trim, don't gut.
Answer with JSON only: {{"items": [{{"id": "<id>", "action": "shorten|merge|retire", "keep": "", "title": "", "text": "",
"why": "<one sentence>"}}]}}"""
DEFAULT_BUDGET = 1_000_000        # v0.26.5 (D-0306): a DAILY cap for every curator run that day (was 250k a run)
KINDS = ("decision", "preference", "fact", "lesson", "event", "loose_end")

INSTRUCTIONS = """You are the curator of {owner}'s team memory ("the brain"). You read one stretch of a conversation between
{owner} and their AI agents in the project "{project}" and pick out ONLY what is worth keeping for future sessions, that is
NOT already in the brain (the existing titles most related to this stretch are listed below).

Kinds: decision (what was decided + why), preference (how {owner} likes things done), fact (how something IS: a setting, a
version, where something lives, a measured number), event (something that HAPPENED — an outage, a failure, a migration, an
incident; the title starts with its date YYYY-MM-DD; never a fact), lesson (a mistake or surprise and what to do next time), loose_end (a
concrete thing left to do). Skip chit-chat, plans that were dropped, things that only mattered for that minute, and anything
secret (passwords, keys, tokens).

Rules:
- Every item cites the line it came from: "seq" = the [number] of that line.
- decision / preference: put {owner}'s OWN words in "owner_quote", copied EXACTLY from a line that starts with "{owner}:"
  (a short span; join two spans with " … "); "quote_seq" = that line's number. If {owner} didn't say it plainly, use
  "confidence": "low" and ask in "question" instead.
- "confidence": "high" only if the conversation states it clearly; otherwise "low" and a one-line "question" for {owner}.
- Titles: one specific sentence (≤ 160 chars). "body": 1-3 sentences with the specifics. Decisions need "because".
- "entity": the machines/services it is about, comma list, if any.
- "project": ONLY if the item is clearly about ANOTHER project from this list, its name — e.g. a decision about how the
  brain works, made while working in another project → "brain". Otherwise leave it out (it stays in "{project}").
  Other projects: {projects}
- When in doubt, SKIP. Never restate something already in the list below in other words (it may sit under another
  project). Never open a loose_end that the conversation shows was done or dropped later, and never record what the list
  already shows as done.
- At most 6 items. None is a fine answer — most stretches of conversation add nothing new.

Reply with ONLY this JSON: {{"items": [{{"kind": "...", "title": "...", "body": "...", "because": "...", "entity": "...",
"owner_quote": "...", "quote_seq": 0, "seq": 0, "confidence": "high|low", "question": "...", "project": ""}}]}}

Already known — the existing titles most related to this stretch, picked from this project's records, the last 7 days
from EVERY project ([open]/[done] where it matters) and ("file: …") the headings of this project's own
decision/memory/lesson/STATUS files; "new: …" = written earlier in this run. Anything covered here: skip.
{known}"""


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) > 2}


def _terms(s: str) -> set[str]:
    return {w for w in _words(s) if w not in STOP and not w.isdigit()}


def pick_relevant(texts: list[str], chunk: str, n: int = SHOWN_KNOWN, meaning: list[float] | None = None) -> list[int]:
    """v0.25.4: indexes of the `n` known titles most related to `chunk` — keyword overlap (rarer shared words count more)
    fused with meaning (`meaning[i]` = how close title i is to the stretch, None = keyword only) by reciprocal rank.
    Titles that match on neither are never picked. Returned in the list's own order."""
    if len(texts) <= n:
        return list(range(len(texts)))
    import math
    terms = [_terms(t) for t in texts]
    df: dict[str, int] = {}
    for ts in terms:
        for w in ts:
            df[w] = df.get(w, 0) + 1
    have, total = _terms(chunk), len(texts)
    kw = [sum(math.log(1 + total / df[w]) for w in ts & have) / math.sqrt(len(ts) + 1) if ts else 0.0 for ts in terms]
    score = [0.0] * total
    for ranks in ([i for i in sorted(range(total), key=lambda i: -kw[i]) if kw[i] > 0],
                  [i for i in sorted(range(total), key=lambda i: -meaning[i]) if meaning[i] > 0] if meaning else []):
        for r, i in enumerate(ranks):
            score[i] += 1.0 / (60 + r)
    best = [i for i in sorted(range(total), key=lambda i: -score[i]) if score[i] > 0][:n]
    return sorted(best)


def _today() -> str:
    return dt.date.today().isoformat()


def _k(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{round(n / 1000):,}k" if n >= 1000 else str(n)


def parse_json_items(reply: str) -> list[dict]:
    """The `items` list of a JSON reply (tag and pair answers) — [] when there is none."""
    m = re.search(r"\{.*\}", reply or "", re.S)
    try:
        return [i for i in json.loads(m.group(0)).get("items", []) if isinstance(i, dict)] if m else []
    except (ValueError, AttributeError):
        return []


def similar(a: str, b: str) -> bool:
    x, y = _words(a), _words(b)
    return bool(x and y) and len(x & y) / len(x | y) >= 0.6


def parse_items(reply: str) -> list[dict]:
    m = re.search(r"\{.*\}", reply or "", re.S)
    if not m:
        return []
    try:
        items = json.loads(m.group(0)).get("items", [])
    except (ValueError, AttributeError):
        return []
    return [i for i in items if isinstance(i, dict) and i.get("kind") in KINDS and (i.get("title") or "").strip()][:8]


_STATE_LOCK = threading.Lock()


class Curator:
    leased = staticmethod(lambda kind: set())     # v0.26.0: items an agent holds right now (work.py wires it) — skipped here

    def __init__(self, data: Path, recs, settings: AISettings, private_source=lambda: set(), owner: str = "the owner",
                 index=None, proposals=None):
        self.data, self.recs, self.settings, self.index = Path(data), recs, settings, index
        self.proposals = proposals                     # v0.25.2: where proposed fixes go (console → Needs you)
        self.private_source, self.owner = private_source, owner
        self.state_file = self.data / "curator.json"
        self._run_new: list[str] = []                  # v0.25.4: what this run wrote — always shown to the model
        self._shown_stats = {"sent": 0, "of": 0}

    def _state(self) -> dict:
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"threads": {}, "runs": []}

    def _save(self, st: dict):
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=1), encoding="utf-8")
        tmp.replace(self.state_file)

    def _update(self, fn):
        """v0.26.0: every write to curator.json is a locked read-modify-write of the CURRENT file. A run used to save the
        copy it read at its start — which would drop what a work item (MCP `work`) marked done meanwhile."""
        with _STATE_LOCK:
            st = self._state()
            st.setdefault("threads", {})
            out = fn(st)
            self._save(st)
            return out

    def summaries_done(self) -> set[str]:
        return set(self._state().get("summaries_read", []))

    def mark_summaries(self, keys) -> None:
        self._update(lambda st: st.__setitem__("summaries_read", sorted(set(st.get("summaries_read", [])) | set(keys))))

    def considered(self, kind: str) -> set[str]:
        """v0.26.0: tag candidates / look-alike pairs already judged (by the curator or a work item) — never asked again,
        whether or not a fix came out of it."""
        return set(self._state().get("considered", {}).get(kind, []))

    def mark_considered(self, kind: str, keys) -> None:
        def fn(st):
            c = st.setdefault("considered", {})
            c[kind] = sorted(set(c.get(kind, [])) | set(keys))
        self._update(fn)

    def enabled(self) -> bool:
        return self.settings.get("provider") != "off"

    def _threads(self, con, st: dict, skip: set[str]) -> list[tuple[str, str, int]]:
        """(thread, project, last read seq) for main/side threads with unread owner/agent text."""
        rows = con.execute("SELECT t.id, t.project, max(m.seq), min(m.ts), max(m.ts) FROM threads t JOIN messages m ON m.thread=t.id "
                           "WHERE t.category IN ('main','side') AND m.role IN ('user','assistant') AND m.kind='text' "
                           "GROUP BY t.id").fetchall()
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=FIRST_RUN_HOURS)).strftime("%Y-%m-%dT%H:%M:%S")
        out = []
        for tid, project, top, _, last_ts in rows:
            project = project or ""
            if project in skip or any(project.startswith(p + "-") for p in skip):
                continue
            seen = st["threads"].get(tid)
            if seen is None:
                # v0.20.2: a conversation the curator hasn't seen yet is read from 24 h back, never from its start — a
                # months-old thread that's still active (13k messages) must not replay its history. Brand-new
                # conversations start inside the window anyway, so they're read whole.
                seen = con.execute("SELECT coalesce(max(seq), 0) FROM messages WHERE thread=? AND ts < ?",
                                   (tid, cutoff)).fetchone()[0]
                st["threads"][tid] = seen
            if top > seen:
                out.append((tid, project, seen))
        return out

    def _transcript(self, con, tid: str, after: int) -> list[tuple[int, str]]:
        lines = []
        for seq, role, kind, text in con.execute("SELECT seq, role, kind, text FROM messages WHERE thread=? AND seq>? AND "
                                                 "((kind='text' AND role IN ('user','assistant')) OR kind IN ('choice', 'relay')) ORDER BY seq",
                                                 (tid, after)):
            who = self.owner if role == "user" else "Agent"
            t = (text or "").strip()
            if kind == "choice":                   # v0.28.0: the owner's picked answers, in their own words
                t = "(picked) " + "; ".join(f"{q[:120]} → {a}" for q, a in quotes.ANSWER.findall(t))
            elif kind == "relay":                  # v0.28.2: another agent's message — context, never the owner's words
                who = "Another agent (relayed)"
            if t:
                lines.append((seq, f"[{seq}] {who}: {t[:MSG_CHARS]}"))
        return lines

    live: dict = {}           # v0.24.12: what a run in progress is doing (the console's Jobs table)
    _stop = None

    def request_stop(self) -> bool:
        """v0.24.12: stop a run in progress gracefully — the model call in flight finishes, every phase saves what it has
        read (the next run carries on from there), and the rest of the run is skipped. False = nothing is running."""
        if not self.live or self._stop is None:
            return False
        self._stop.set()
        self.live["phase"] = "stopping (finishing the current request)"
        return True

    def run(self, model: Model | None = None) -> dict:
        """One curator pass. v0.20.5: a file lock makes overlapping runs impossible — even from another process (the
        scheduler's catch-up and a manual run once read the same history twice, doubling the plan usage)."""
        if not self.enabled():
            return {"skipped": "no AI model set"}
        import fcntl
        lock = open(self.data / "curator.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            return {"skipped": "another curator run is in progress"}
        cap = int(self.settings.get("budget_tokens") or DEFAULT_BUDGET)
        day, spent = _today(), self.spent_today()
        if cap - spent < 5000:
            lock.close()
            return {"skipped": f"today's cap is used up ({spent:,} of {cap:,} tokens) — the next run starts tomorrow"}
        self._run_budget = cap - spent                 # v0.26.5 (D-0306): the cap is per DAY, shared by every run that day
        self.live = {"phase": "reading new conversations", "input_tokens": 0, "output_tokens": 0, "calls": 0,
                     "budget": self._run_budget}
        self._stop = threading.Event()
        self._run_new, self._shown_stats = [], {"sent": 0, "of": 0}
        t0, summary = time.time(), None
        try:
            model = _Counting(model or Model(self.settings), self.live, self._stop)
            summary = self._run(model)
            self.live["phase"] = "writing records' questions"
            self._enrich(model, summary)
            self.live["phase"] = "history catch-up"
            self._backfill(model, summary)
            self.live["phase"] = "proposing fixes"
            self._propose(model, summary)
            if self.proposals is not None:                       # v0.28.0 (D-0416): clear what it can from Needs you
                from . import tidy
                self.live["phase"] = "tidying Needs you"
                tidy.run(self, model, summary)
            summary["known_titles"] = dict(self._shown_stats)        # v0.25.4: titles sent vs the full lists
            summary["seconds"] = round(time.time() - t0, 1)              # v0.26.0: the speed estimates use
            self._update(lambda st: st["runs"][0].update(known_titles=summary["known_titles"], seconds=summary["seconds"],
                                                         usage=summary["usage"]) if st.get("runs") else None)
            if self._stop.is_set() and "stopped on request" not in (summary.get("note") or ""):
                summary["note"] = "stopped on request — what it read so far is saved; the next run carries on"
            return summary
        finally:
            u = (summary or {}).get("usage") or {}                         # v0.27.0 (F-0514): the cap counts BOTH ways —
            used = max(int(self.live.get("input_tokens") or 0) + int(self.live.get("output_tokens") or 0),   # replies
                       int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0))                   # cost most
            self.live, self._run_budget = {}, None

            def add(st):
                sp = st.get("spent") or {}
                st["spent"] = {"day": day, "input_tokens": (sp.get("input_tokens", 0) if sp.get("day") == day else 0) + used}
            self._update(add)
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()

    # ── v0.26.0: the judgment-fix steps, shared by the nightly run (_propose) and `work` items ──────────────────
    def _live(self, skip: set) -> list[dict]:
        from . import garden
        return [r for r in self.recs.list(limit=100000) if r["status"] in garden.LIVE and r["project"] not in skip]

    def tag_candidates(self, live: list[dict], ents, held: set | None = None) -> list[tuple[dict, list[str]]]:
        """Records whose title names a machine/service that wasn't safe to tag automatically — each judged once, ever.
        `held` = ids an agent holds right now (default: the work leases)."""
        from .records import AUTO_TAG_TYPES
        asked_before = {k.split(":")[1] for k in self.proposals.known() if k.startswith("tag:")} | self.considered("tag") \
            | (self.leased("tags") if held is None else held)
        out = []
        for r in live:
            if r["type"] not in AUTO_TAG_TYPES or r["id"] in asked_before:
                continue
            have = {ents.canonical(t) for t in (r["entity"] or "").split(",") if t.strip()}
            # v0.28.2 (Needs-you tuning): only the owner's machines and services (inventory names + aliases → canonical).
            # Free tags other records carry (project names, "apt", "fleet", a retired name) were 45 of 79 owner items.
            maybe = sorted(ents.mentions(r["title"], inventory_only=True) - have - {r["project"].lower()})
            if maybe:
                out.append((r, maybe))
        return out

    @staticmethod
    def tag_text(batch: list[tuple[dict, list[str]]], ents) -> str:
        names = sorted({n for _, ms in batch for n in ms})
        cards = "\n".join(f"- {n}: " + (ents.hook(n) if n in ents.items else "a tag other records use") for n in names)
        lines = "\n".join(f"[{r['id']}] ({r['project']}) {r['title'][:200]} | candidates: {', '.join(ms)}" for r, ms in batch)
        return f"Names:\n{cards}\n\nRecords:\n{lines}"

    last_tagged: list = []

    def apply_tags(self, batch: list[tuple[dict, list[str]]], answers: list[dict], actor: str = "curator",
                   ents=None) -> list[str]:
        """Answers → tags. v0.28.0 (D-0416): a tag the model judged right is APPLIED when it is one of the owner's machines or
        services (the inventory) or a name the record's project already uses as a tag; only a name new to the project — a
        free tag other projects use — becomes a proposal for the owner. Applied ones land in self.last_tagged. Every record
        in the batch counts as judged."""
        from .entities import Entities
        if ents is None:
            ents = Entities.load(self.index, self.recs)
        inventory = set(ents.items) | set(ents.aliases.values())
        used: dict[str, set] = {}
        made, self.last_tagged = [], []
        for it in answers:
            r = next((x for x, _ in batch if x["id"] == str(it.get("id"))), None)
            ms = next((m for x, m in batch if r and x["id"] == r["id"]), [])
            tags = [t for t in (it.get("tags") or []) if t in ms]
            if not r or not tags:
                continue
            if r["project"] not in used:
                used[r["project"]] = {ents.canonical(t) for t in self.recs.entity_counts(r["project"])}
            sure = [t for t in tags if t in inventory or t in used[r["project"]]]
            ask = [t for t in tags if t not in sure]
            why = str(it.get("why") or "")
            if sure:
                cur = self.recs.get(r["id"])
                have = {ents.canonical(x) for x in (cur["entity"] or "").split(",") if x.strip()} if cur else set()
                add = [t for t in sure if t not in have]
                if cur and add and cur["status"] not in ("superseded", "retired"):
                    try:
                        self.recs.amend(r["id"], f"automatic: tagged {', '.join(add)} (the curator judged the title is about "
                                        f"{'it' if len(add) == 1 else 'them'}: {why[:160]})",
                                        entity=", ".join([e for e in [cur["entity"]] if e] + add), actor=actor)
                        self.last_tagged.append(f"{r['id']}: {', '.join(add)}")
                    except Exception:                                      # noqa: BLE001 — one odd record never stops it
                        pass
            if ask:
                elsewhere = sorted(p for p in self.recs.tag_projects(ask[0]) if p != r["project"])[:4]
                p = self.proposals.add(
                    "tag", r["project"], [r["id"]], {"add": ask}, f"Tag {r['id']} with {', '.join(ask)}",
                    f"Adds the tag {', '.join(ask)} to {r['id']} (“{r['title'][:120]}”), so it shows up on "
                    f"{'that name' if len(ask) == 1 else 'those names'}' card and in searches for it. Nothing else changes: "
                    f"the record stays in {r['project']} and its text is untouched.",
                    (why + " " if why else "") + f"Asking because {', '.join(ask)} isn't one of your machines and "
                    f"{r['project']} hasn't used it as a tag before"
                    + (f" (other projects do: {', '.join(elsewhere)})" if elsewhere else "") + ".", by=actor)
                if p:
                    made.append(p["id"])
        self.mark_considered("tag", [r["id"] for r, _ in batch])
        return made

    def pair_candidates(self, live: list[dict], by_id: dict) -> list[tuple[str, str]]:
        """The gardener's look-alike pairs + facts that may contradict each other — each pair judged once, ever."""
        from . import garden
        known, seen = self.proposals.known(), self.considered("pair") | self.leased("pairs")
        pairs = [(d["a"], d["b"]) for d in garden.report(self.data).get("duplicates", []) if d["a"] in by_id and d["b"] in by_id]
        pairs += self._contradiction_candidates(live)
        return [p for p in dict.fromkeys(tuple(sorted(x)) for x in pairs)
                if f"duplicate:{','.join(p)}" not in known and f"contradiction:{','.join(p)}" not in known
                and ",".join(p) not in seen]

    @staticmethod
    def pair_text(batch: list[tuple[str, str]], by_id: dict) -> str:
        return "\n\n".join(f"Pair {n}:\n" + "\n".join(
            f"  [{x}] {by_id[x]['type']} ({by_id[x]['project']}, {by_id[x]['updated'][:10]}): {by_id[x]['title'][:200]}"
            f" — {(by_id[x]['body'] or '')[:400]}" for x in pr) for n, pr in enumerate(batch))

    def apply_pairs(self, batch: list[tuple[str, str]], answers: list[dict], by_id: dict, actor: str = "curator") -> list[str]:
        made = []
        for it in answers:
            try:
                a, b = batch[int(it.get("pair"))]
            except (TypeError, ValueError, IndexError):
                continue
            if a not in by_id or b not in by_id:                       # changed since it was handed out
                continue
            verdict, keep = it.get("verdict"), str(it.get("keep") or "")
            if verdict not in ("same", "contradict") or keep not in (a, b):
                continue
            drop = b if keep == a else a
            kind = "duplicate" if verdict == "same" else "contradiction"
            title = (f"{drop} repeats {keep}" if kind == "duplicate" else f"{drop} and {keep} disagree")
            change = (f"Keep {keep} (“{by_id[keep]['title'][:90]}”); {drop} is marked "
                      + ("retired" if by_id[drop]["type"] in ("rule", "preference") else "superseded by it") + ".")
            p = self.proposals.add(kind, by_id[keep]["project"], [keep, drop], {"keep": keep, "drop": drop}, title, change,
                                   str(it.get("why") or ""), by=actor)
            if p:
                made.append(p["id"])
        self.mark_considered("pair", [",".join(p) for p in batch])
        return made

    # ── v0.26.2 (T-0081 #3): trims for a brief that grew too big ─────────────────────────────────────────────────
    def trim_candidates(self) -> list[tuple[str, int, list[dict], str]]:
        """(project, brief bytes, its own live rules + preferences, the "considered" key) for each project over the budget
        whose rules changed since they were last looked at."""
        import hashlib
        from . import garden, queue
        out = []
        for item in queue.oversized(self.data):
            p = item["project"]
            rows = [r for t in ("rule", "preference") for r in self.recs.list(project=p, type=t, status={"active"}, limit=200)]
            if len(rows) < 2:
                continue
            key = f"{p}:" + hashlib.sha1("|".join(f"{r['id']}.{r['version']}" for r in sorted(rows, key=lambda r: r["id"]))
                                         .encode()).hexdigest()[:12]
            if key not in self.considered("trim") and key not in self.leased("trims"):
                out.append((p, item["bytes"], rows, key))
        return out

    def trim_text(self, project: str, rows: list[dict]) -> str:
        glob = self.recs.list(project="global", type="rule", status={"active"}, limit=200)
        return ("Rules and preferences of this project (shown in full):\n"
                + "\n".join(f"[{r['id']}] ({r['type']}) {r['title']} — {r['body'] or ''}" for r in rows)
                + "\n\nGLOBAL rules (also in every brief — titles only):\n"
                + "\n".join(f"[{r['id']}] {r['title']}" for r in glob))

    def apply_trims(self, project: str, rows: list[dict], answers: list[dict], key: str, actor: str = "curator") -> list[str]:
        """Answers → proposals (never applied here): shorten / retire, or a merge as a duplicate pair."""
        from .records import RULE_TEXT_MAX, RULE_TITLE_MAX
        by_id, made = {r["id"]: r for r in rows}, []
        for it in answers[:8]:
            r, act, why = by_id.get(str(it.get("id"))), it.get("action"), str(it.get("why") or "")
            if r is None:
                continue
            p = None
            if act == "shorten":
                title, text = str(it.get("title") or "").strip(), str(it.get("text") or "").strip()
                old = len(r["title"]) + len(r["body"] or "")
                if not title or len(title) > RULE_TITLE_MAX or len(text) > RULE_TEXT_MAX or len(title) + len(text) > old * 0.9:
                    continue
                p = self.proposals.add("shorten", project, [r["id"]], {"title": title, "text": text},
                                       f"Shorten {r['id']} ({old} → {len(title) + len(text)} characters)",
                                       f"New wording: “{title}” — {text}", why, by=actor)
            elif act == "retire":
                p = self.proposals.add("retire", project, [r["id"]], {}, f"Retire {r['id']}",
                                       f"“{r['title'][:140]}” is retired (it stays in the history).", why, by=actor)
            elif act == "merge" and str(it.get("keep")) in by_id and str(it.get("keep")) != r["id"]:
                keep = by_id[str(it["keep"])]
                p = self.proposals.add("duplicate", project, [keep["id"], r["id"]], {"keep": keep["id"], "drop": r["id"]},
                                       f"{r['id']} repeats {keep['id']}", f"Keep {keep['id']} (“{keep['title'][:90]}”); "
                                       f"{r['id']} is retired.", why, by=actor)
            if p:
                made.append(p["id"])
        self.mark_considered("trim", [key])
        return made

    _run_budget = None

    def _budget(self) -> int:
        """What this run may spend: what is left of today's cap when it started (the setting when called outside a run)."""
        return self._run_budget if self._run_budget is not None else int(self.settings.get("budget_tokens") or DEFAULT_BUDGET)

    def spent_today(self) -> int:
        sp = self._state().get("spent") or {}
        return int(sp.get("input_tokens", 0)) if sp.get("day") == _today() else 0

    def cap_info(self) -> dict:
        """v0.26.5 (D-0306): the daily cap in plain words + a suggestion from what this install's projects really used."""
        cap = int(self.settings.get("budget_tokens") or DEFAULT_BUDGET)
        spent = self.spent_today()
        days: dict[str, int] = {}
        week_ago = (dt.datetime.now().astimezone() - dt.timedelta(days=7)).isoformat()
        for r in self._state().get("runs", []):
            if (r.get("at") or "") >= week_ago:
                u = r.get("usage") or {}
                days[r["at"][:10]] = days.get(r["at"][:10], 0) + int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)
        typical = max(days.values()) if days else 0
        suggested = max(250_000, -(-int(typical * 1.5) // 250_000) * 250_000) if typical else DEFAULT_BUDGET
        plain = (f"The curator may use up to {_k(cap)} tokens a day, sent and received (the nightly run and any run you start "
                 "share it; a run checks the cap as it goes, so the last request can go slightly over); "
                 f"{_k(spent)} used today. ")
        plain += (f"Over the last week your projects needed up to {_k(typical)} a day, so {_k(suggested)} covers a busy day "
                  "with room — lower it if you want to spend less." if typical else
                  "Once it has run for a few days, this suggests a cap from what your projects really use.")
        return {"cap": cap, "spent_today": spent, "left_today": max(0, cap - spent), "busiest_day_this_week": typical,
                "suggested": suggested, "plain": plain}

    def _propose(self, model, summary: dict):
        """v0.25.2 (brain D-0226): judgment fixes the brain must not make by itself → proposals the owner answers in the
        console (Needs you). Three kinds: tags whose name is ambiguous in that project, records that say the same thing,
        facts that contradict each other. Uses what's left of the night's budget; small batches; never applies anything."""
        if self.proposals is None or self.index is None:
            return
        budget = self._budget()
        left = budget - int(summary["usage"]["input_tokens"])
        if left < 20000 or (summary.get("note") or "").startswith("stopped") or self.proposals.room() == 0:
            summary["propose_note"] = "skipped: no budget or room left" if left < 20000 or not self.proposals.room() else \
                "skipped: the run stopped early"
            return
        from .entities import Entities
        skip = set() if self.settings.get("include_private") == "on" else set(self.private_source())
        used, made = {"input_tokens": 0, "output_tokens": 0}, []

        def ask(instr: str, text: str) -> list[dict]:
            reply, usage = model.ask(instr, text)
            for k in used:
                used[k] += int(usage.get(k) or 0) or ((len(instr) + len(text)) // 4 if k == "input_tokens" else 0)
            return parse_json_items(reply)
        try:
            ents = Entities.load(self.index, self.recs)
            live = self._live(skip)
            by_id = {r["id"]: r for r in live}
            cands = self.tag_candidates(live, ents)                      # 1. tags not safe to add automatically
            for i in range(0, min(len(cands), PROPOSE_TAG_RECORDS), 25):
                if used["input_tokens"] > left - 8000 or not self.proposals.room():
                    break
                batch = cands[i:i + 25]
                made += self.apply_tags(batch, ask(TAG_PROMPT.format(owner=self.owner), self.tag_text(batch, ents)), ents=ents)
                summary.setdefault("auto_tagged", []).extend(self.last_tagged)
            pairs = self.pair_candidates(live, by_id)                    # 2. duplicates + 3. contradictions
            for i in range(0, min(len(pairs), PROPOSE_PAIRS), 10):
                if used["input_tokens"] > left - 8000 or not self.proposals.room():
                    break
                batch = pairs[i:i + 10]
                made += self.apply_pairs(batch, ask(PAIR_PROMPT.format(owner=self.owner), self.pair_text(batch, by_id)),
                                         by_id)
            for project, size, rows, key in self.trim_candidates():       # 4. trims for briefs that grew too big
                if used["input_tokens"] > left - 8000 or not self.proposals.room() or project in skip:
                    break
                made += self.apply_trims(project, rows, ask(TRIM_PROMPT.format(owner=self.owner, project=project,
                                                                               tokens=f"{size // 4:,}"),
                                                            self.trim_text(project, rows)), key)
        except AIError as e:
            summary["propose_note"] = f"stopped: {e}"
        for k in summary["usage"]:
            summary["usage"][k] += used[k]
        summary["proposed"] = made

    def _contradiction_candidates(self, live: list[dict]) -> list[tuple[str, str]]:
        """Facts in one project tagged with the same entity whose meaning is close but not a duplicate (0.80–0.93)."""
        try:
            from . import dupes, embed
            if not embed.settings()[0]:
                return []
            import numpy as np
            dc = dupes.shared(self.recs)
            groups: dict = {}
            for r in live:
                if r["type"] == "fact":
                    for t in [x.strip() for x in (r["entity"] or "").split(",") if x.strip()]:
                        groups.setdefault((r["project"], t), []).append(r)
            out = []
            for g in groups.values():
                if not 2 <= len(g) <= 40:
                    continue
                v = np.asarray(dc._vectors([dupes.text_of(r["title"], r["body"]) for r in g]))
                v = v / np.linalg.norm(v, axis=1, keepdims=True)
                sim = v @ v.T
                for i in range(len(g)):
                    for j in range(i + 1, len(g)):
                        if 0.80 <= sim[i, j] < 0.93:
                            out.append((g[i]["id"], g[j]["id"]))
                if len(out) >= PROPOSE_PAIRS:
                    break
            return out[:PROPOSE_PAIRS]
        except Exception:                                          # noqa: BLE001 — no embeddings = no candidates
            return []

    def _backfill(self, model, summary: dict):
        """v0.24.1 (lever 2): what's still left of the budget reads the compaction SUMMARIES of conversations the curator
        never read (history from before the brain, or a new install's past) — dense digests, ~1/9 of the raw text. Newest
        first; each summary once; no questions to the owner (unclear = skipped); `backfill_records` a night (default BACKFILL_RECORDS)."""
        budget = self._budget()
        left = budget - int(summary["usage"]["input_tokens"])
        cap = int(self.settings.get("backfill_records") or BACKFILL_RECORDS)
        # v0.24.8: never skip silently (12-17: it skipped with 9k left after the one-time enrich backlog, and the
        # night's report said nothing) — every early return leaves a note the job line shows.
        if left < 10000:
            summary["backfill_note"] = f"skipped: only {max(left, 0):,} tokens of the night's budget left"
            return
        if (summary.get("note") or "").startswith("stopped") or summary.get("enrich_note"):
            summary["backfill_note"] = "skipped: the curator or enrich step stopped early"
            return
        skip = set() if self.settings.get("include_private") == "on" else set(self.private_source())
        done = self.summaries_done()
        held = self.leased("summaries")
        arc = sqlite3.connect(self.data / "archive" / "archive.db", timeout=15)
        made, used, read = [], {"input_tokens": 0, "output_tokens": 0}, 0
        try:
            rows = arc.execute("SELECT m.thread, m.seq, m.text, t.project FROM messages m JOIN threads t ON t.id = m.thread "
                               "WHERE m.kind = 'summary' ORDER BY m.ts DESC").fetchall()
            todo = [r for r in rows if f"{r[0]}#{r[1]}" not in done and f"{r[0]}#{r[1]}" not in held
                    and not any((r[3] or "") == p or (r[3] or "").startswith(p + "-") for p in skip)]
            pp: dict = {}
            m = model or Model(self.settings)
            for tid, seq, text, project in todo:
                project = project or ""
                if f"{tid}#{seq}" in self.leased("summaries"):            # v0.26.0: an agent took it meanwhile
                    continue
                size = len(text or "") // 4
                if used["input_tokens"] + size > left or len(made) >= cap:
                    break
                known, instr, body = self.summary_prompt(arc, tid, seq, text, project, skip)
                reply, usage = m.ask(instr, body)
                for k in used:
                    used[k] += int(usage.get(k) or 0) or (size if k == "input_tokens" else 0)
                p = pp.setdefault(project, {"records": 0, "questions": MAX_QUESTIONS})    # no questions from history
                for item in parse_items(reply):
                    if len(made) < cap:
                        self._apply(arc, tid, project, item, {seq}, known, p, made, [], cap=cap)
                done.add(f"{tid}#{seq}")
                read += 1
        except AIError as e:
            summary["backfill_note"] = f"stopped: {e}"
        finally:
            arc.close()

            def fn(st):
                st["summaries_read"] = sorted(set(st.get("summaries_read", [])) | done)
                if st.get("runs"):
                    st["runs"][0].update({"backfill_read": read, "backfill_recorded": made})
            self._update(fn)
        summary["backfill_read"], summary["backfill_recorded"] = read, made
        summary["backfill_left"] = max(0, len(todo) - read) if "todo" in locals() else None
        for k in summary["usage"]:
            summary["usage"][k] += used[k]

    def summary_prompt(self, arc, tid: str, seq: int, text: str, project: str, skip: set, new=None) -> tuple[list[str], str, str]:
        """(the full known list for the local checks, the instructions, the text) for one history summary — the nightly
        catch-up and a `work` item use the same."""
        rows = self._known_rows(project)
        shown = self._shown(project, rows, arc, tid, {seq}, text or "", new)
        instr = INSTRUCTIONS.format(owner=self.owner, project=project,
                                    projects=self._other_projects(project, skip) or "(none)",
                                    known="\n".join("- " + k for k in shown) or "(nothing yet)") \
            + SUMMARY_NOTE.format(project=project, owner=self.owner)
        return [line for line, _ in rows], instr, f"[{seq}] Summary: {(text or '')[:60000]}"

    def apply_summary(self, arc, tid: str, seq: int, project: str, items: list[dict], known: list[str], actor: str,
                      cap: int = MAX_RECORDS) -> list[str]:
        """A summary's candidates → records, through every check the nightly curator uses (no questions from history)."""
        made: list[str] = []
        p = {"records": 0, "questions": MAX_QUESTIONS}
        for item in items:
            if len(made) < cap:
                self._apply(arc, tid, project, item, {seq}, known, p, made, [], cap=cap, actor=actor)
        return made

    def _enrich(self, model, summary: dict):
        """v0.24.0 (lever 3): what's left of the night's budget writes the everyday questions records answer (enrich.py)."""
        from . import enrich
        budget = self._budget()
        left = budget - int(summary["usage"]["input_tokens"])
        if left < 5000 or (summary.get("note") or "").startswith("stopped"):
            return
        skip = (set() if self.settings.get("include_private") == "on" else set(self.private_source())) \
            | set(self.recs.no_embed_projects())
        try:
            e = enrich.run(self.recs, model or Model(self.settings), left, skip, exclude=self.leased("questions"))
        except AIError as err:
            summary["enrich_note"] = f"stopped: {err}"
            return
        summary["enriched"], summary["enrich_left"] = e["enriched"], e["left"]
        for k in summary["usage"]:
            summary["usage"][k] += e["usage"][k]
        self._update(lambda st: st["runs"][0].update({"enriched": e["enriched"], "enrich_left": e["left"],
                                                       "usage": summary["usage"]}) if st.get("runs") else None)

    def _run(self, model: Model | None = None) -> dict:
        model = model or Model(self.settings)
        st = self._state()
        budget = self._budget()
        skip = set() if self.settings.get("include_private") == "on" else set(self.private_source())
        used = {"input_tokens": 0, "output_tokens": 0}
        recorded, asked, per_project = [], [], {}
        arc = sqlite3.connect(self.data / "archive" / "archive.db", timeout=15)
        stopped = ""
        try:
            for tid, project, after in self._threads(arc, st, skip):
                lines = self._transcript(arc, tid, after)
                i = 0
                while i < len(lines):
                    chunk, size = [], 0
                    while i < len(lines) and (not chunk or size + len(lines[i][1]) < CHUNK_CHARS):
                        chunk.append(lines[i]); size += len(lines[i][1]); i += 1
                    if used["input_tokens"] + size // 4 > budget:
                        stopped = "nightly budget reached — the rest waits for the next night"
                        break
                    pp = per_project.setdefault(project, {"records": 0, "questions": 0})
                    rows = self._known_rows(project)
                    known = [line for line, _ in rows]
                    text = "\n".join(t for _, t in chunk)
                    shown = self._shown(project, rows, arc, tid, {s for s, _ in chunk}, text)
                    instr = INSTRUCTIONS.format(owner=self.owner, project=project,
                                                projects=self._other_projects(project, skip) or "(none)",
                                                known="\n".join("- " + k for k in shown) or "(nothing yet)")
                    reply, usage = model.ask(instr, text)
                    for k in used:
                        used[k] += int(usage.get(k) or 0) or (size // 4 if k == "input_tokens" else 0)
                    seqs = {s for s, _ in chunk}
                    for item in parse_items(reply):
                        self._apply(arc, tid, project, item, seqs, known, pp, recorded, asked)
                    st["threads"][tid] = chunk[-1][0]
                if stopped:
                    break
        except AIError as e:
            stopped = f"stopped: {e}"
        finally:
            arc.close()
            summary = {"at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "recorded": recorded,
                       "questions": asked, "usage": used, "note": stopped}

            def fn(cur):
                cur["threads"] = {**cur.get("threads", {}), **st["threads"]}
                cur["runs"] = ([summary] + cur.get("runs", []))[:30]
            self._update(fn)
        return summary

    def _open_projects(self, skip: set) -> dict[str, str]:
        """v0.22.0: projects a record may be filed under instead of the thread's — never a private one, never `global`."""
        names = set(self.index.projects()) if self.index is not None else set()
        desc = {p["name"]: (p.get("description") or "") for p in self.recs.all_project_settings()}
        names |= set(desc)
        priv = set(self.private_source()) | set(self.recs.private_projects())
        return {n: desc.get(n, "")[:80] for n in sorted(names)
                if n and n != "global" and not any(n == p or n.startswith(p + "-") for p in priv)}

    def _other_projects(self, project: str, skip: set) -> str:
        if any(project == p or project.startswith(p + "-") for p in set(self.private_source()) | set(self.recs.private_projects())):
            return ""                                    # a private conversation's records never leave its project
        return "; ".join(f"{n}" + (f" ({d})" if d else "") for n, d in self._open_projects(skip).items() if n != project)

    def target(self, project: str, item: dict) -> str:
        """Where an item is filed: the project it is ABOUT when the model named another open project; else the thread's."""
        want = (item.get("project") or "").strip().lower()
        if not want or want == project:
            return project
        priv = set(self.private_source()) | set(self.recs.private_projects())
        if any(project == p or project.startswith(p + "-") for p in priv):
            return project                               # private stays private (in both directions)
        return want if want in self._open_projects(set()) else project

    def _known(self, project: str) -> list[str]:
        """v0.20.7: what the model must not repeat — this project's latest records AND the last 7 days from every project
        (a conversation in one project often records into another: the night of 12-14 re-recorded brain decisions under
        another project). Loose ends/messages carry [open]/[done]. v0.25.4: the model sees only the part `_shown` picks; this
        FULL list stays the local duplicate check (`similar` in _apply)."""
        return [line for line, _ in self._known_rows(project)]

    def _shown(self, project: str, rows: list[tuple[str, str]], arc, tid: str, seqs, text: str, new=None) -> list[str]:
        """v0.25.4: the known lines sent to the model for one stretch — the SHOWN_KNOWN most related to it (keyword +
        meaning) plus everything this run already wrote. Meaning uses the stretch's stored archive vectors and the records'
        cached ones; without an embedding model it is keyword only."""
        lines = [line for line, _ in rows]
        meaning = None
        if len(rows) > SHOWN_KNOWN:
            try:
                meaning = self._meaning([m for _, m in rows], arc, tid, seqs)
            except Exception:                          # noqa: BLE001 — a down embedder never stops the curator
                meaning = None
        keep = [lines[i] for i in pick_relevant(lines, text, SHOWN_KNOWN, meaning)]
        extra = [x for x in (self._run_new if new is None else new) if x not in keep]
        self._shown_stats["sent"] += len(keep) + len(extra)
        self._shown_stats["of"] += len(lines) + len(extra)
        return keep + extra

    def _meaning(self, texts: list[str], arc, tid: str, seqs) -> list[float] | None:
        from . import dupes, embed
        url, model = embed.settings()
        if not url or not seqs:
            return None
        meta = arc.execute("SELECT value FROM embed_meta WHERE key = 'model'").fetchone()
        if not meta or meta[0] != model:
            return None
        seqs = sorted(seqs)
        vecs = [v for (v,) in arc.execute(f"SELECT vec FROM embeddings WHERE thread = ? AND seq IN ({','.join('?' * len(seqs))})",
                                          [tid, *seqs])]
        if not vecs:
            return None                               # the stretch isn't embedded yet → keyword only
        import numpy as np
        d = len(vecs[0]) // 2
        q = np.frombuffer(b"".join(v for v in vecs if len(v) == d * 2), dtype=np.float16).reshape(-1, d).astype(np.float32)
        kv = dupes.shared(self.recs).vectors_cached(texts, max_new=MEANING_NEW)
        return [float((q @ v).max()) if v is not None and v.shape[0] == d else 0.0 for v in kv]

    def _known_rows(self, project: str) -> list[tuple[str, str]]:
        """(the line the model sees, the text its meaning is taken from)."""
        from .dupes import text_of
        cutoff = (dt.datetime.now().astimezone() - dt.timedelta(days=7)).isoformat()
        rows, seen = [], set()
        for r in self.recs.list(project=project, limit=80) + [x for x in self.recs.list(limit=400)
                                                               if (x["updated"] or "") >= cutoff]:
            if r["id"] in seen or r["type"] == "state":
                continue
            seen.add(r["id"])
            tag = (" [done]" if r["status"] in ("resolved", "superseded", "retired") else " [open]") \
                if r["type"] in ("loose_end", "message") else ""
            where = "" if r["project"] == project else f" ({r['project']})"
            rows.append((f"{r['id']}{where}: {r['title'][:160]}{tag}", text_of(r["title"], r["body"])))
        rows = rows[:220]
        if self.index is not None:                     # v0.20.9: a project not cut over keeps its knowledge in FILES
            try:
                rows += [(f"file: {h[:160]}", h[:300]) for h in self.index.headings(project)]
            except Exception:                          # noqa: BLE001 — no index = records only
                pass
        return rows

    def _in_files(self, project: str, title: str) -> bool:
        """v0.20.9: already written in the project's own decision/memory/lesson/STATUS files (one section covers every word of
        the title)? Then the cutover import brings it in — recording it now would only make a duplicate."""
        if self.index is None:
            return False
        try:
            hits = self.index.search(title, n=1, projects=[project], kinds=["decision", "memory", "lesson", "status"])
        except Exception:                              # noqa: BLE001
            return False
        return bool(hits) and hits[0].match == "all"

    def _apply(self, arc, tid, project, item, seqs, known, pp, recorded, asked, cap: int = MAX_RECORDS, actor: str = "curator"):
        kind, title = item["kind"], item["title"].strip()[:200]
        seq = item.get("seq") if item.get("seq") in seqs else min(seqs)
        src = f"archive:{tid}#{seq}"
        home, project = project, self.target(project, item)          # v0.22.0: filed under the project it is ABOUT
        if any(similar(title, k.split(": ", 1)[-1]) for k in known) or self._in_files(project, title) \
                or (project != home and any(similar(title, k.split(": ", 1)[-1]) for k in self._known(project))):
            return
        known.append(f"new: {title}")
        self._run_new.append(f"new: {title}")

        def ask(q: str):
            if pp["questions"] >= MAX_QUESTIONS:
                return
            m = self.recs.send(project, f"Curator question (from {src}): {q.strip()[:500]}", from_project="curator",
                               actor=actor)
            pp["questions"] += 1
            asked.append(m["id"])

        quote, verified = (item.get("owner_quote") or "").strip(), False
        if quote:
            chk = quotes.check(arc, quote)
            verified = chk["verified"] and chk["where"].startswith(f"archive:{tid}#")
        if item.get("confidence") != "high" or (kind in ("decision", "preference") and not verified) \
                or (kind == "decision" and not (item.get("because") or "").strip()):
            # v0.31.0: the note it would keep (and its kind) always rides along, so the owner's "Keep it" can save it
            q = (item.get("question") or "").strip()
            ask((q + " — " if q else "") + f"Is this right, and worth keeping? ({kind}) \"{title}\"")
            return
        if pp["records"] >= cap:
            return
        try:                                     # v0.24.0: the curator goes through the same meaning check as agents do
            from . import dupes as dupes_mod, embed
            if embed.settings()[0] and dupes_mod.shared(self.recs).check(kind, project, title, item.get("body") or "",
                                                                       item.get("entity") or "").get("similar"):
                return
        except Exception:                        # noqa: BLE001 — a down model never stops the curator
            pass
        moved = f" (a conversation in {home})" if project != home else ""
        who = "the curator" if actor == "curator" else f"{actor} (a curator work item)"
        body = ((item.get("body") or "").strip() + f"\n\nFound by {who} in {src}{moved}.").strip()
        try:
            rec = self.recs.record(kind, project, title, body if kind not in ("preference",) else (item.get("body") or ""),
                                   because=(item.get("because") or "").strip(), entity=(item.get("entity") or "").strip(),
                                   owner_quote=quote if verified else "", actor=actor)
        except Exception as e:                                   # too long for a preference, unknown project shape, …
            ask(f"{title} — couldn't record it automatically ({e}). Worth keeping?")
            return
        pp["records"] += 1
        recorded.append(rec["id"])

    # ── v0.26.0: what's waiting, and what it would cost (MCP `jobs` estimate, `work` list, the cutover skill) ─────
    def rate(self) -> float:
        """Input tokens a second over the recent timed runs (≥ 20k tokens each); RATE when none."""
        rs = [r["usage"]["input_tokens"] / r["seconds"] for r in self._state().get("runs", [])[:10]
              if r.get("seconds") and (r.get("usage") or {}).get("input_tokens", 0) >= 20000]
        return sorted(rs)[len(rs) // 2] if rs else float(RATE)

    def backlog(self, project: str = "") -> dict:
        """Unread conversation, unread history summaries, records without questions — counts and estimated input tokens.
        `project` narrows it to one project (and its sub-projects)."""
        from . import enrich
        priv = set() if self.settings.get("include_private") == "on" else set(self.private_source())
        mine = lambda p: not project or (p or "") == project or (p or "").startswith(project + "-")
        out = {"conversations": {"messages": 0, "tokens": 0}, "summaries": {"count": 0, "tokens": 0},
               "questions": {"records": 0, "tokens": 0}}
        arc_path = self.data / "archive" / "archive.db"
        if arc_path.is_file():
            arc = sqlite3.connect(f"file:{arc_path}?mode=ro", uri=True, timeout=15)
            try:
                st = json.loads(json.dumps(self._state()))
                st.setdefault("threads", {})
                for tid, proj, after in self._threads(arc, st, priv):
                    if not mine(proj):
                        continue
                    n, chars = arc.execute(f"SELECT count(*), coalesce(sum(min(length(text), {MSG_CHARS}) + 20), 0) FROM messages "
                                           "WHERE thread=? AND seq>? AND kind='text' AND role IN ('user','assistant')",
                                           (tid, after)).fetchone()
                    out["conversations"]["messages"] += n
                    out["conversations"]["tokens"] += chars // 4 + (chars // CHUNK_CHARS + 1) * OVERHEAD
                done = self.summaries_done()
                for tid, seq, size, proj in arc.execute("SELECT m.thread, m.seq, length(m.text), t.project FROM messages m "
                                                        "JOIN threads t ON t.id = m.thread WHERE m.kind = 'summary'"):
                    hidden = any((proj or "") == p or (proj or "").startswith(p + "-") for p in priv)
                    if f"{tid}#{seq}" in done or hidden or not mine(proj):
                        continue
                    out["summaries"]["count"] += 1
                    out["summaries"]["tokens"] += min(size or 0, 60000) // 4 + OVERHEAD
            finally:
                arc.close()
        todo = [r for r in enrich.backlog(self.recs, priv | set(self.recs.no_embed_projects())) if mine(r["project"])]
        out["questions"]["records"] = len(todo)
        out["questions"]["tokens"] = sum(len(enrich._text(r)) for r in todo) // 4 + (len(todo) // enrich.BATCH + 1) * 300 \
            if todo else 0
        return out

    def estimate(self, project: str = "") -> dict:
        """The backlog in plain words: tokens, nights at the current budget, minutes at the measured speed."""
        b = self.backlog(project)
        total = sum(v["tokens"] for v in b.values())
        budget = int(self.settings.get("budget_tokens") or DEFAULT_BUDGET)
        left = max(0, budget - self.spent_today())
        rate = self.rate()
        minutes = max(1, round(total / rate / 60)) if total else 0
        nights = -(-total // budget) if total else 0
        where = f" for {project}" if project else ""
        if not total:
            plain = f"Nothing is waiting{where}: every conversation, history summary and record has been read."
        else:
            parts = [f"{b['conversations']['messages']:,} unread messages" if b["conversations"]["messages"] else "",
                     f"{b['summaries']['count']:,} history summaries" if b["summaries"]["count"] else "",
                     f"{b['questions']['records']:,} records still without their questions" if b["questions"]["records"] else ""]
            plain = (f"Waiting{where}: " + ", ".join(p for p in parts if p) + f". Reading it all takes about {_k(total)} tokens "
                     f"(~{minutes} min at the brain's measured speed). The curator's cap is {_k(budget)} tokens a day ({_k(left)} "
                     f"left today), so " + ("one run covers it." if nights <= 1 else f"it would take about {nights} days on its own.")
                     + " An agent can also do it now with its own tokens (MCP `work`).")
        return {"backlog": b, "tokens": total, "budget_per_night": budget, "cap_per_day": budget, "left_today": left,
                "nights": nights, "minutes": minutes,
                "tokens_per_second": round(rate), "plain": plain}

    def last_for(self, project: str) -> dict | None:
        """For the brief: what the curator did for this project on its last run."""
        runs = self._state().get("runs", [])
        if not runs:
            return None
        r = runs[0]
        mine = [i for i in r["recorded"] if (self.recs.get(i) or {}).get("project") == project]
        qs = [i for i in r["questions"] if (self.recs.get(i) or {}).get("project") == project]
        return {"at": r["at"], "recorded": mine, "questions": qs, "note": r.get("note", "")}


class _Counting:
    """v0.24.12: wraps the curator's model so a run in progress can show its token count (Curator.live)."""

    def __init__(self, model, live: dict, stop=None):
        self._m, self._live, self._stopev = model, live, stop

    def ask(self, *a, **k):
        if self._stopev is not None and self._stopev.is_set():
            raise AIError("stopped on request (console → Health → Stop); what was read so far is saved")
        reply, usage = self._m.ask(*a, **k)
        for key in ("input_tokens", "output_tokens"):
            self._live[key] = self._live.get(key, 0) + int((usage or {}).get(key) or 0)
        self._live["calls"] = self._live.get("calls", 0) + 1
        return reply, usage

    def __getattr__(self, name):
        return getattr(self._m, name)
