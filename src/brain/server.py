"""The brain MCP server (Streamable HTTP, stateless, bearer token). Internal by default: published on 127.0.0.1 of its host.

Env: BRAIN_TOKEN (optional since v0.17.5 — the old shared key; paired connections replace it), BRAIN_DATA (/data), BRAIN_PORT (8790), BRAIN_PUBLIC_URL (http://127.0.0.1:8790 — the URL clients
use; its host:port is the only accepted Host header and the token audience), BRAIN_REFRESH_SECONDS (30), BRAIN_OWNER_NAME (the
person the brain belongs to — used in the agent instructions, approval messages and the chat viewer; default "the owner"),
BRAIN_EMBED_URL + BRAIN_EMBED_MODEL (meaning search over the archive — see brain.embed; unset = keyword search only),
BRAIN_VIEWER_URL (the chat viewer's public URL, e.g. https://chat.example.com — archive hits then carry an `open_in_viewer`
link; unset = no links), BRAIN_PRIVATE_PROJECTS (comma list — marks these projects private on first start if they have no
setting yet; afterwards the brain's own project settings are the truth).
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import uvicorn
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__, dupes as dupes_mod, embed, jobs as jobs_mod, tools
from . import connections as connmod
from .connections import ConnError, Connections
from .index import Index
from .records import RecordError, Records
from .viewer import build_viewer

log = logging.getLogger("brain")
SCOPE = "brain"

# The ONE place for the agent rules: T3 hands this server to every agent (Claude, Codex, Grok, OpenCode, ACP) and MCP sends
# these instructions to whatever connects — T3 itself has no global agent-instructions setting (checked 12-08).
# v2 wording approved by the owner 2026-12-12 (brain D-0052): same behaviour, plainer, owner-neutral.
# v0.20.4: step 1 passes `about` (2026-12-14, D-0075).
INSTRUCTIONS = """You are joining {owner}'s team, and you start every session with no memory of the last. This server is the
team's memory: every project's decisions (including the declined ones), lessons, open items, runbooks, infrastructure docs and
past conversations. Trust it over your own recollection.
1. Start with `brief(project, about=<{owner}'s first request, in their words>)` (project = your workspace folder's name; an
   unknown name lists the projects). It tells you where things stand, what's next, the house rules (must/never), {owner}'s
   preferences (how they like things done — follow them unless the task needs otherwise, and say so), whether this project
   still keeps notes in files — and, from `about`, what's most relevant to the request plus a pre-flight card (how to reach
   it, gotchas, last changes) for every machine it names. Read those before you act.
2. Look before you act. Before proposing, changing or deleting anything, `search`, open the hits with `get`, and cite the ids you
   relied on. For a machine or service, use `entity(name)`. Never re-propose something {owner} declined. A PRIVATE project
   (the brief and the project list say so) is off-limits from other projects: don't search it or pass include_private unless
   {owner} asks for it in this conversation.
3. Past conversations are evidence, not truth. Read the messages around a hit (`get` with before/after) before relying on it.
   Records and docs outrank the archive. If what you needed was ONLY in a past conversation (a decision, something that
   happened, a fact) and it's worth keeping, record it now — cite the `archive:…` id in the body — so the next agent finds it
   in one step instead of digging again.
4. When the brain and reality disagree, trust what you can verify live, tell {owner} in one line, and fix the record as you
   go: a wrong or outdated fact or lesson → `amend` it (a small correction) or record the new one and `resolve` the old as
   superseded; a loose end you see is done → `resolve` it. Never change what a decision, rule or preference SAYS on your
   own — record the new version without a quote (it waits for {owner} in the console). Not sure it's outdated? Say so
   instead of changing it.
5. When the brain has no answer, ask {owner}. {owner}'s words in this conversation override everything here.
6. Write it down when it happens, not at the end: a decision → `record(type=decision, because=…)`, with {owner}'s exact words in
   `owner_quote` when {owner} decided it; how {owner} likes things done → `record(type=preference)` with their words; also
   lessons, loose ends, facts (how something IS — `entity=` the box/service), events (something that HAPPENED to it: an
   outage, a failure, a migration — title starts with its date) and messages to other projects (`send`). At the end of a piece of
   work, `state(project, where we are + the exact next step)`; when something is done, `resolve`.
7. Never claim {owner} approved something without their quoted words (such records are stored as PROPOSED). Never put secrets
   in records.
8. Write for the next person: what, why, and where to look."""


def instructions(owner: str) -> str:
    return INSTRUCTIONS.replace("{owner}", owner)


class ConnectionVerifier(TokenVerifier):
    """v0.17.0: every caller has its own key (a connection) — or, until each harness is paired, the old shared BRAIN_TOKEN.
    The key's scopes ride on the AccessToken; each tool checks the one it needs. `resource` = our URL (the SDK's audience
    check, GHSA-w4fh-qvv9-3v23)."""

    def __init__(self, conns: Connections, resource: str):
        self.conns, self._resource = conns, resource

    async def verify_token(self, token: str) -> AccessToken | None:
        c = self.conns.verify(token)
        if not c:
            return None
        return AccessToken(token=token, client_id=c["name"], scopes=c["scopes"], resource=self._resource)


class StaticTokenVerifier(TokenVerifier):
    """One shared bearer token (agents on the same host). Sets `resource` = our URL so the SDK's audience check
    (validate_token_resource, GHSA-w4fh-qvv9-3v23) has something correct to compare."""

    def __init__(self, token: str, resource: str):
        self._token, self._resource = token.encode(), resource

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token.encode(), self._token):
            return AccessToken(token=token, client_id="local-agent", scopes=[SCOPE], resource=self._resource)
        return None


def build(index: Index, token: str, public_url: str, recs: Records | None = None, owner: str | None = None,
          embedder: "embed.Embedder | None" = None, conns: Connections | None = None, jobs=None, curator=None,
          ai_settings=None, warm_dupes: "threading.Event | None" = None, proposals=None, work=None):
    owner = (owner or os.environ.get("BRAIN_OWNER_NAME", "")).strip() or "the owner"
    recs = recs or Records(index.db_path.parent / "records.db", index.db_path.parent / "dump", owner)
    index.private_source = recs.private_projects            # v0.11.0: the brain's own project settings (∪ legacy hub list)
    public_url = public_url.rstrip("/")
    resource = public_url + "/mcp"
    hostport = urlparse(public_url).netloc
    data = index.db_path.parent
    conns = conns or Connections(data, token)
    jobs_ref = jobs
    work_ref = work
    if work_ref is None and curator is not None and proposals is not None:
        from .work import Work
        work_ref = Work(data, recs, curator, index)          # v0.26.0: the curator's work, over MCP
    viewer_url = os.environ.get("BRAIN_VIEWER_URL", "").rstrip("/")
    dupes = dupes_mod.shared(recs) if embed.settings()[0] else None
    if dupes is not None and warm_dupes is not None:       # the running server (not tests): embed live records once
        threading.Thread(target=lambda: log.info("duplicate check: %d records ready", dupes.warm(stop=warm_dupes)),
                         daemon=True, name="dupes-warm").start()
    mcp = MCPServer(
        name="brain", version=__version__, instructions=instructions(owner),
        token_verifier=ConnectionVerifier(conns, resource),
        auth=AuthSettings(issuer_url=public_url, resource_server_url=resource, required_scopes=None,
                          validate_token_resource=True),
    )

    def words_check(quote: str, created: str = "") -> dict:
        """v0.27.0 (D-0413): is `quote` the owner's words? If not found yet, re-read this machine's conversations right away
        (session files are written as each message happens — only the brain's 10-minute pickup lagged) and check again.
        status: verified | not found | not checkable (the archive has none of the owner's messages from around then)."""
        from . import quotes
        q = (quote or "").strip()
        if not q:
            return {}
        chk = quotes.check_in(data, q)
        if not chk.get("verified") and jobs is not None and jobs.enabled().get("collect"):
            try:
                jobs.run("collect")
            except Exception:                                      # noqa: BLE001 — a check never fails a write
                pass
            chk = quotes.check_in(data, q)
        if chk.get("verified"):
            chk["status"] = "verified"
        else:
            import sqlite3 as _sq
            try:
                con = _sq.connect(f"file:{data / 'archive' / 'archive.db'}?mode=ro", uri=True, timeout=10)
                try:
                    covered = quotes.covers(con, created or time.strftime("%Y-%m-%dT%H:%M:%S%z"))
                finally:
                    con.close()
            except Exception:                                      # noqa: BLE001
                covered = False
            chk["status"] = "not found" if covered else "not checkable"
        return chk

    def stamp(rec: dict) -> dict:
        """Check a just-written record's quote, store the status on it (shown on every hit), return the reply part."""
        if not (rec or {}).get("owner_quote"):
            return {}
        chk = words_check(rec["owner_quote"], rec.get("created", ""))
        recs.set_quote_status(rec["id"], chk["status"])
        if chk["status"] == "not found":            # v0.28.0 (D-0416): say so NOW, while the owner is still here
            parts = []
            try:                                      # v0.28.3: where each part is on its own
                import sqlite3 as _sq
                from . import quotes as _q
                con = _sq.connect(f"file:{data / 'archive' / 'archive.db'}?mode=ro", uri=True, timeout=10)
                try:
                    parts = _q.locate(con, rec["owner_quote"]) if len(_q.fragments(rec["owner_quote"])) > 1 else []
                finally:
                    con.close()
            except Exception:                         # noqa: BLE001 — a check never fails a write
                parts = []
            msgs = {p["where"] for p in parts if p["where"] != "not found"}
            if parts and len(msgs) > 1 and all(p["where"] != "not found" for p in parts):
                chk["parts"] = parts
                chk["fix"] = (f"Every part IS {owner}'s words, but from {len(msgs)} different messages — a quote must come from "
                              "one message. Split it: supersede this record with one whose owner_quote holds only the parts "
                              "from the message that decided it (the others can go in the body, citing their archive ids), "
                              "or record each part's decision separately.")
            else:
                if parts:
                    chk["parts"] = parts
                chk["fix"] = (f"These words aren't in {owner}'s messages, so the record shows as unconfirmed and lands in their "
                              f"console (Needs you). Find their exact words (search with role=owner, or scroll up) and supersede "
                              f"this record with them — or ask {owner} now and quote the reply.")
        return {"owner_quote_check": chk}

    def short_quote(quote: str) -> dict:
        """v0.28.0 (D-0416): refuse a quote too short to show WHAT the owner agreed to."""
        from . import quotes
        if not quotes.too_short(quote):
            return {}
        return {"error": (f"owner_quote {quote.strip()[:40]!r} is too short to show what {owner} agreed to (words like that are "
                          f"in hundreds of their messages). Quote at least {quotes.MIN_WORDS} of their words that say WHAT "
                          "they decided — if their message quoted your text, that part counts; if they picked an option from "
                          "your multiple-choice question, the option they picked counts. Or leave owner_quote empty: the "
                          f"record is stored as PROPOSED and {owner} confirms it in the console.")}

    def need(scope: str):
        """Refuse a tool call whose key lacks `scope` (scopes are granted by the owner in the console, per connection)."""
        tok = get_access_token()
        if tok is None or not connmod.has(tok.scopes, scope):
            who = tok.client_id if tok else "this caller"
            raise ToolError(f"{who}'s key has no `{scope}` access — the owner grants scopes per connection in the "
                                  f"console (Connections).")

    @mcp.tool(description="The 'where are we' briefing for one project: where we are + the next step, open loose ends, messages "
                          f"for you, recent decisions and lessons, the house rules and {owner}'s preferences in full, and whether "
                          "the project is cut over to the brain (records only) or still keeps notes in files. Call this FIRST "
                          "in every session, with `about` = the owner's first request (their words) — the brief then adds "
                          "what's most relevant to it and a pre-flight card (how to reach it, gotchas, last changes) for "
                          "every machine it names. A `session_check` appears only when something needs attention.")
    def brief(project: str, about: str = "") -> dict:
        need("read")
        b = tools.brief(index, project, recs)
        if about.strip() and isinstance(b, dict) and "error" not in b:   # v0.20.1: what the owner just asked for
            b["for_this_task"] = tools.for_task(index, recs, about, project or "")
        if about.strip() and isinstance(b, dict) and b.get("project") is None:    # v0.24.5: a general thread naming a project
            import re as _re
            named = [p["name"] for p in b.get("projects", [])
                     if _re.search(rf"(?<![\w-]){_re.escape(p['name'])}(?![\w-])", about, _re.I)]
            if named:
                b["next_step"] = (f"the request is about {', '.join(named)} — call brief('{named[0]}', about=<the request>) "
                                  "first: that project's state, open items and its own rules")
        last = curator.last_for(project) if curator is not None and isinstance(b, dict) and "error" not in b else None
        if isinstance(b, dict) and "error" not in b:                 # v0.20.0: the session check — absent when all is well
            from . import check as check_mod
            sc = check_mod.check(data, recs, project, ai_settings, jobs, conns, embedder, proposals)
            if sc:
                b["session_check"] = sc
        if last and (last["recorded"] or last["questions"]):          # v0.19.0: what the curator did overnight
            b["since_last_time"] = (f"The curator ({last['at'][:16].replace('T', ' ')}) recorded {len(last['recorded'])} "
                                    f"for this project ({', '.join(last['recorded']) or '—'}) and asked {len(last['questions'])} "
                                    "question(s) (in messages above). Open the ids if they matter to today's task.")
        return b

    @mcp.tool(description="Ranked search across every project's records (decisions incl. declined, lessons, rules, "
                          "preferences, facts, events, loose ends, messages) and docs (runbooks, infra docs, standards, STATUS, memories). Records outrank "
                          "docs that restate them. Filters: project (comma list), kind (comma list: decision, lesson, rule, fact, event, "
                          "loose_end, message, runbook, infra, standard, memory, status, agents, reference, appdoc, doc), since "
                          "(YYYY-MM-DD, docs only). Private projects only when named in project or include_private. archive: include (default: up to 2 hits from past "
                          "conversations, ranked BELOW records/docs — evidence, not truth), only (search the conversation "
                          "archive itself: 'what did we say about X, when?'), exclude. Archive search matches words AND meaning "
                          "(ask in your own words); hits: best one per conversation, match=all|partial (keyword: all / some of "
                          "your words), +meaning (both), meaning (found by meaning only), open the conversation around one with "
                          f"`get`. role (archive only): owner ({owner}'s own words in main threads/side chats — e.g. to find "
                          "their exact quote), assistant, tool, summary.")
    def search(query: str, n: int = 5, project: str = "", kind: str = "", since: str = "",
               include_private: bool = False, archive: str = "include", role: str = "") -> list[dict]:
        need("read")
        projects = [x.strip() for x in project.split(",") if x.strip()] or None
        kinds = [x.strip() for x in kind.split(",") if x.strip()] or None
        mode = archive if archive in ("include", "only", "exclude") else "include"
        return tools.search_with_archive(index, recs, index.db_path.parent, query, max(1, min(n, 25)), projects, kinds,
                                         since or None, include_private, mode, role if role in ("owner", "assistant", "tool",
                                                                                               "summary") else "")

    @mcp.tool(description="Open a hit by its id: a record (`D-0042`, `L-0007`, `S-myproject`… incl. its version history), "
                          "a doc section (`project:path/file.md#L12`), a whole doc (`project:path/file.md`), or a past-conversation "
                          "hit (`archive:<thread>#<seq>`) → the messages around it: before/after (default 10 each, max 50; "
                          "0/0 = that one message in full; page further from the edge). Private projects need include_private.")
    def get(id: str, before: int = -1, after: int = -1, include_private: bool = False) -> dict:
        need("read")
        return tools.get(index, id, recs, None if before < 0 else before, None if after < 0 else after, include_private)

    @mcp.tool(description="Correct a record IN PLACE — same id, a new version in its history: a typo, a "
                          "stale reference, a missing detail. Give `reason` + only the fields you change (title, body, because, "
                          "revisit_if, entity). Status, type, project and the owner's quote can't be amended; changing what a "
                          "decision or rule MEANS is never an amend — record a new one that supersedes it. Rules stay within "
                          "200/400 characters.")
    def amend(id: str, reason: str, title: str = "", body: str = "", because: str = "", revisit_if: str = "",
              entity: str = "") -> dict:
        need("write")
        try:
            rec = recs.amend(id, reason, title, body, because, revisit_if, entity, actor="mcp")
            return {**rec, **tools.entity_check(index, recs, rec),
                    **(stamp(rec) if not rec.get("quote_status") else {})}    # v0.28.0: older records get their status
        except RecordError as e:
            return {"error": str(e)}

    @mcp.tool(description="The card for one box / VM / device / service (e.g. nas, router, vpn): how to reach it, what it "
                          "runs on and hosts, its inventory entry, the records tagged with it, records and docs that mention "
                          "it, files named after it. Aliases resolve. Nothing tagged ≠ unknown: read mentioned_in / search.")
    def entity(name: str, include_private: bool = False) -> dict:
        need("read")
        return tools.entity(index, name, include_private, recs)

    @mcp.tool(description=f"Write a record WHEN it happens. type: decision (needs `because`; put {owner}'s exact words in "
                          f"owner_quote when {owner} decided; status accepted/declined/proposed), lesson, rule (must/never; "
                          "project 'global' = for every project — needs owner_quote or it is PROPOSED), preference (how "
                          f"{owner} likes things done — a default, not a must; needs owner_quote or it is PROPOSED; rules and "
                          "preferences: title ≤200, text ≤400 characters), fact (how something IS now), event (something that HAPPENED — an "
                          "outage, failure, migration, incident; title starts with its date YYYY-MM-DD; tag the entities it "
                          "happened to), loose_end, message. entity = the boxes/"
                          "services it is ABOUT, comma list (e.g. 'router, nas') — inventory names in the title are tagged "
                          "automatically (reply: auto_tagged); the reply flags unknown tags and suggests other entities the "
                          "text names. "
                          f"Set claims_owner_approval=true if you are recording that {owner} approved "
                          "something — without owner_quote it is stored as PROPOSED. owner_quote = their words VERBATIM and "
                          "all from ONE of their messages (use … between parts; a second message's words → a second record): the reply's owner_quote_check says whether the brain "
                          "found them word for word in their messages (it can lag ~10 min). Returns the new id (cite it). "
                          "DUPLICATE CHECK: if the project already has a live record of the same type that means the same "
                          "thing (or a loose end closed in the last 2 weeks), nothing is written and the reply names it — "
                          "amend that one instead; only if yours is genuinely different, send again with new=true.")
    def record(type: str, project: str, title: str, body: str = "", because: str = "", revisit_if: str = "",
               entity: str = "", owner_quote: str = "", claims_owner_approval: bool = False, status: str = "",
               new: bool = False) -> dict:
        need("write")
        if short_quote(owner_quote):
            return short_quote(owner_quote)
        dup = {}
        if dupes is not None and not new:
            try:
                dup = dupes.check(type, project.strip(), title, body, entity)
            except Exception as e:                    # the check must never block a write
                log.warning("duplicate check failed: %s", e)
            if dup.get("similar"):
                return {"error": dupes_mod.refusal(type, dup["similar"]), "similar": dup["similar"]}
        try:
            rec = recs.record(type, project, title, body, because, revisit_if, entity, owner_quote, claims_owner_approval,
                              status, actor="mcp")
            return {**rec, **tools.entity_check(index, recs, rec), **stamp(rec),
                    **({"duplicate_check": dup["skipped"]} if dup.get("skipped") else {})}
        except RecordError as e:
            return {"error": str(e)}

    @mcp.tool(description="Set the live state of a project/thread: where we are + the exact next step. Call at the end of "
                          "every work chunk (it replaces the STATUS resume anchor once the project is cut over).")
    def state(project: str, text: str) -> dict:
        need("write")
        try:
            return recs.state(project, text, actor="mcp")
        except RecordError as e:
            return {"error": str(e)}

    @mcp.tool(description="Send a message to another project's agents (shows in its brief until resolved).")
    def send(to_project: str, text: str, from_project: str = "") -> dict:
        need("write")
        try:
            return recs.send(to_project, text, from_project, actor="mcp")
        except RecordError as e:
            return {"error": str(e)}

    @mcp.tool(description="Close or decide a record: a loose end / message → outcome text; a PROPOSED item → 'approve' (needs "
                          f"{owner}'s quoted words in owner_quote) or 'decline'; a decision/fact/lesson/event → 'supersede' (+ "
                          "superseded_by id); a rule/preference → 'retire'. NOT A DUPLICATE: when the gardener (or anyone) "
                          "paired two records that you read and found different, pass distinct_from=<the other id> with "
                          "outcome = why they differ — neither record changes, the pair just stops being reported.")
    def resolve(id: str, outcome: str, owner_quote: str = "", superseded_by: str = "", distinct_from: str = "") -> dict:
        need("write")
        try:
            if distinct_from.strip():
                return recs.mark_distinct(id, distinct_from, outcome, actor="mcp")
            if short_quote(owner_quote):
                return short_quote(owner_quote)
            out = recs.resolve(id, outcome, owner_quote, superseded_by, actor="mcp")
            return {**out, **(stamp(out) if owner_quote.strip() else {})}
        except RecordError as e:
            return {"error": str(e)}

    @mcp.tool(description="A project's settings (v0.11): call with just `name` to read them. visibility: open (default) | "
                          "private — a private project is hidden from every other project's search; its own agents (searching "
                          f"with project=<it>) and {owner}, when they ask, still see it. embed: yes (default) | no — no = its "
                          "text is never sent to the embedding server (meaning search; keyword search still works). description: "
                          f"one line, shown in its brief. Making something private or switching embedding off is free; opening "
                          f"it up again needs {owner}'s quoted words in owner_quote.")
    def project(name: str, description: str = "", visibility: str = "", embed: str = "", owner_quote: str = "") -> dict:
        need("write" if (description.strip() or visibility.strip() or embed.strip()) else "read")
        e = {"yes": True, "true": True, "no": False, "false": False}.get(embed.strip().lower()) if embed.strip() else None
        if embed.strip() and e is None:
            return {"error": "embed must be yes or no"}
        try:
            if description.strip() or visibility.strip() or e is not None:
                recs.set_project(name, description.strip() or None, visibility.strip().lower() or None, e, owner_quote,
                                 actor="mcp")
            return tools.project_view(index, recs, name)
        except RecordError as e2:
            return {"error": str(e2)}

    # ── v0.26.0 (brain D-0244): run the brain's jobs, cut a project over, and take the curator's work — from any agent ──
    def _who() -> str:
        tok = get_access_token()
        return tok.client_id if tok else "local"

    @mcp.tool(name="move", description="Move records to another project (v0.26.8) — the same ids, every version kept, a new "
                          "version saying what moved where and why. It changes who sees them (a private project's records "
                          "become visible to the target's readers), so it needs `write` AND owner_quote = the owner's words "
                          "asking for the move, verbatim. ids: comma list (all or nothing). State and cutover records never move.")
    def move_tool(ids: str, to: str, reason: str, owner_quote: str) -> dict:
        need("write")
        try:
            out = recs.move(ids.split(","), to, reason, owner_quote, actor=_who())
        except RecordError as e:
            return {"error": str(e)}
        if out["moved"]:
            conns.note(_who(), "move", f"{len(out['moved'])} record(s) → {to}: {', '.join(m['id'] for m in out['moved'])[:300]}")
        return {**out, "owner_quote_check": words_check(owner_quote)}

    @mcp.tool(name="jobs", description="The brain's background jobs (the curator reads conversations into records; collect, mirror, "
                          "backup, garden). action: status (what runs now: phase, tokens so far, running since, who started "
                          "it; last results) | estimate (what's waiting for the curator and what reading it costs — tokens, "
                          "time, nights at the owner's budget — in plain words; project= narrows it) | run (name=curate|"
                          "garden|collect|mirror|backup; needs the `jobs` scope, \"Run jobs\", which only the owner grants in "
                          "the console; a curator run spends the owner's AI budget, so it ALSO needs `owner_quote` = the "
                          f"owner's words asking for it, verbatim — logged) | stop (name=curate: finishes the current request, "
                          "saves what it read, stops). Tell the owner they can watch it in the console → Health → Jobs.")
    def jobs_tool(action: str = "status", name: str = "curate", owner_quote: str = "", project: str = "") -> dict:
        a, name = action.strip().lower(), (name or "curate").strip().lower()
        if jobs_ref is None:
            return {"error": "jobs aren't available on this install"}
        watch = (viewer_url or public_url) + "/console#/health"
        if a in ("status", "estimate"):
            need("read")
            if a == "estimate":
                if curator is None or not curator.enabled():
                    return {"error": "no AI model set for the curator (console → AI model)"}
                return {**curator.estimate(project.strip()), "watch": watch}
            out = {}
            for n, st in jobs_ref.status().items():
                item = {k: st[k] for k in ("enabled", "running_since", "started_by", "last_run", "ok", "result", "seconds")
                        if k in st}
                if st.get("progress"):
                    p = st["progress"]
                    item["now"] = {"phase": p.get("phase"), "tokens_in": p.get("input_tokens"),
                                   "tokens_out": p.get("output_tokens"), "model_calls": p.get("calls"), "budget": p.get("budget")}
                out[n] = item
            return {"jobs": out, "watch": watch}
        if a not in ("run", "stop"):
            return {"error": "action: status | estimate | run | stop"}
        tok = get_access_token()
        if tok is None or not connmod.has(tok.scopes, "jobs"):
            raise ToolError(f"{_who()}'s key has no `jobs` access (\"Run jobs\") — only the owner grants it, per "
                            "connection, in the console (Connections → Change access).")
        if name not in jobs_mod.JOB_NAMES:
            return {"error": f"name must be one of: {', '.join(jobs_mod.JOB_NAMES)}"}
        if a == "stop":
            out = jobs_ref.stop(name)
            if "stopping" in out:
                conns.note(_who(), "job stop", name)
            return out
        if not jobs_ref.enabled().get(name):
            return {"error": f"{name} is off on this install"}
        detail = name
        if name == "curate":
            q = (owner_quote or "").strip()
            if len(q.split()) < 2:
                return {"error": "a curator run spends the owner's AI budget: pass owner_quote = the owner's own words asking "
                                 "for it (verbatim). Ask them first, with the estimate (jobs action=estimate)."}
            chk = words_check(q)
            detail = (f"curate — owner: “{q[:300]}” (" + (f"verified {chk['where']}" if chk["verified"] else chk["status"]) + ")")
        r = jobs_ref.start(name, by=_who())
        if "started" in r:
            conns.note(_who(), "job run", detail)
        return {**r, "watch": watch, "status": "jobs(action='status') shows its phase and tokens"}

    @mcp.tool(name="cutover", description="Cut a project over to the brain (its decisions, lessons, open items and state become records; its "
                          "STATUS/decisions files freeze). action: plan (dry run: what would be imported, rules that need a "
                          "short version, file sizes, plus what's waiting for the curator in that project) | template (the "
                          "rules review to draft with the owner: JSON) | apply (needs `write`, the approved review as JSON "
                          "in `review`, date=YYYY-MM-DD, and owner_quote = the owner's words approving the cutover) | undo "
                          "(needs owner_quote and reason). Follow the cutover skill: "
                          "<brain>/skills/cutover.md.")
    def cutover_tool(action: str, project: str, date: str = "", review: str | dict = "", owner_quote: str = "",
                reason: str = "") -> dict:
        from . import cutover as cutover_mod
        a, project = action.strip().lower(), project.strip()
        if not project:
            return {"error": "project is required"}
        if a in ("plan", "template"):
            need("read")
            if a == "template":
                return {"review": cutover_mod.template(index, recs, project),
                        "next": "fill title + text (≤200/≤400 chars) and detail (fact|lesson) for each rule WITH the owner, "
                                "then cutover(action='apply', review=<that JSON>, …)"}
            out = cutover_mod.report(index, recs, project)
            if curator is not None and curator.enabled():
                out["processing"] = curator.estimate(project)
            return out
        if a not in ("apply", "undo"):
            return {"error": "action: plan | template | apply | undo"}
        need("write")
        q = (owner_quote or "").strip()
        if len(q.split()) < 2:
            return {"error": f"{a} needs owner_quote = the owner's own words approving it, verbatim"}
        chk = words_check(q)
        try:
            if a == "undo":
                out = recs.retire_cutover(project, reason.strip() or f"undone over MCP by {_who()}", q, actor=_who())
            else:
                if isinstance(review, str):
                    try:
                        review = json.loads(review) if review.strip() else {}
                    except ValueError as e:
                        return {"error": f"review must be JSON ({e})"}
                out = cutover_mod.apply(index, recs, project, date.strip(), review or {}, q,
                                        note=f"cut over over MCP by {_who()} on {date.strip()}")
        except RecordError as e:
            return {"error": str(e)}
        conns.note(_who(), f"cutover {a}", f"{project} — owner: “{q[:200]}”")
        return {**out, "owner_quote_check": chk}

    @mcp.tool(name="work", description="Do the curator's processing yourself, with your own tokens, instead of waiting for its nightly "
                          "run (e.g. right after a cutover). action: list (what's waiting per kind + an estimate to quote to "
                          "the owner; project= narrows it) | take (kind = questions | summaries | tags | pairs; project=, n= "
                          "optional → a leased batch, 30 min, with the curator's EXACT instructions — follow them) | submit "
                          "(lease=, results = the JSON the batch's reply_with describes → the brain checks it like the "
                          "curator's own and applies it; tags/pairs become fixes the owner decides in the console) | release "
                          "(hand a batch back). Finished items are never handed out again. Helper agents can each take "
                          "their own batch. Needs `write` (take/submit).")
    def work_tool(action: str = "list", kind: str = "", project: str = "", n: int = 0, lease: str = "",
             results: str | dict = "") -> dict:
        from .work import WorkError
        if work_ref is None:
            return {"error": "work items need the curator (console → AI model)"}
        a = action.strip().lower()
        try:
            if a == "list":
                need("read")
                return work_ref.overview(project.strip())
            need("write")
            if a == "take":
                return work_ref.take(kind.strip().lower(), _who(), project.strip(), n)
            if a == "submit":
                return work_ref.submit(lease.strip(), results, _who())
            if a == "release":
                return work_ref.release(lease.strip(), _who())
        except WorkError as e:
            return {"error": str(e)}
        return {"error": "action: list | take | submit | release"}

    @mcp.tool(description="Run the brain itself — needs the `admin` scope (granted only by the owner, in the console). action: "
                          "health (versions, records, embeddings, jobs) | "
                          "connections (every key: name, kind, scopes, last used) | pending (pairing requests waiting for the "
                          "owner) | revoke (id = a connection id — that key stops working at once) | audit (recent connection "
                          "changes). Approving a new connection or widening access is NEVER possible here: tell the owner to "
                          "approve it in the console (Connections).")
    def admin(action: str, name: str = "", id: str = "") -> dict:
        need("admin")
        from . import console as console_mod
        who = (get_access_token().client_id if get_access_token() else "admin")
        a = action.strip().lower()
        if a == "health":
            return console_mod.health(recs, index, embedder, data, jobs)
        if a == "connections":
            return {"connections": conns.list()}
        if a == "pending":
            return {"pending": conns.pending(), "approve_in": (viewer_url or public_url) + "/console#/connections"}
        if a == "revoke":
            try:
                return {"revoked": conns.revoke(id, who)}
            except ConnError as e:
                return {"error": str(e)}
        if a == "audit":
            return {"audit": conns.audit_log()}
        return {"error": "action: health | connections | pending | revoke | audit (jobs run through the `jobs` tool)"}

    # ── network endpoints (v0.17.0, D-0067): pairing, collectors, the agent manual. Same port as MCP. ───────────────
    def _ip(request: Request) -> str:
        fwd = request.headers.get("x-forwarded-for", "")
        return (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else ""))[:64]

    def _caller(request: Request, scope: str):
        h = request.headers.get("authorization", "")
        c = conns.verify(h[7:].strip() if h.lower().startswith("bearer ") else "", _ip(request))
        if not c:
            return None, JSONResponse({"error": "no valid key — pair this machine first (see /agents.md)"}, status_code=401)
        if scope not in c["scopes"]:
            return None, JSONResponse({"error": f"this key has no `{scope}` access"}, status_code=403)
        if c.get("legacy") and scope == "collect":
            return None, JSONResponse({"error": "the shared key can't collect — pair the machine as a collector"}, 403)
        return c, None

    async def _spool(request: Request, limit: int = 4 << 30) -> Path:
        import gzip
        import shutil
        import tempfile
        tmpdir = data / "tmp"
        tmpdir.mkdir(exist_ok=True)
        fd, raw = tempfile.mkstemp(dir=tmpdir)
        n = 0
        with os.fdopen(fd, "wb") as f:
            async for chunk in request.stream():
                n += len(chunk)
                if n > limit:
                    os.unlink(raw)
                    raise ValueError("upload too large")
                f.write(chunk)
        if request.headers.get("content-encoding", "").lower() == "gzip":
            out = raw + ".u"
            with gzip.open(raw, "rb") as g, open(out, "wb") as f:
                shutil.copyfileobj(g, f)
            os.unlink(raw)
            os.replace(out, raw)
        return Path(raw)

    @mcp.custom_route("/pair/start", methods=["POST"])
    async def pair_start(request: Request):
        try:
            body = await request.json()
            out = conns.start_pairing(body.get("name", ""), body.get("kind", ""), body.get("scopes"), _ip(request),
                                      request.headers.get("user-agent", ""))
        except (ConnError, ValueError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse({**out, "approve_at": (viewer_url or public_url) + "/console#/connections"})

    @mcp.custom_route("/pair/poll", methods=["POST"])
    async def pair_poll(request: Request):
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "JSON body with device_code"}, status_code=400)
        return JSONResponse(conns.poll(str(body.get("device_code", ""))))

    @mcp.custom_route("/pair/rotate", methods=["POST"])
    async def pair_rotate(request: Request):
        h = request.headers.get("authorization", "")
        try:
            return JSONResponse({"token": conns.rotate(h[7:].strip() if h.lower().startswith("bearer ") else "")})
        except ConnError as e:
            return JSONResponse({"error": str(e)}, status_code=401)

    @mcp.custom_route("/collect/settings", methods=["GET"])
    async def collect_settings(request: Request):
        c, err = _caller(request, "collect")
        if err:
            return err
        return JSONResponse({"host": c["name"], "private": sorted(index.private),
                             "hub": os.environ.get("BRAIN_HUB_PROJECT", "")})

    @mcp.custom_route("/collect/known", methods=["GET"])
    async def collect_known(request: Request):
        c, err = _caller(request, "collect")
        if err:
            return err
        from . import archive
        con = archive.db(data)
        try:
            return JSONResponse({"known": archive.known(con, c["name"])})
        finally:
            con.close()

    @mcp.custom_route("/collect/threads", methods=["POST"])
    async def collect_threads(request: Request):
        """JSON lines from `brain-collect` ({thread, file, size, mtime}), optionally gzip. Stored under THIS key's machine name;
        a thread id that already belongs to another machine is refused (a collector can only write its own history)."""
        c, err = _caller(request, "collect")
        if err:
            return err
        try:
            path = await _spool(request)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=413)

        def work():
            from . import archive
            con = archive.db(data)
            stored = msgs = refused = 0
            try:
                with open(path, encoding="utf-8") as f:
                    for ln in f:
                        if not ln.strip():
                            continue
                        rec = json.loads(ln)
                        th = rec["thread"]
                        if not isinstance(th.get("id"), str) or not isinstance(th.get("messages"), list):
                            refused += 1
                            continue
                        th["host"] = c["name"]
                        owner_host = con.execute("SELECT host FROM threads WHERE id=?", (th["id"],)).fetchone()
                        if owner_host and owner_host[0] != c["name"]:
                            refused += 1
                            continue
                        con.execute("BEGIN")
                        try:
                            archive.store(con, th, str(rec["file"]), int(rec["size"]), float(rec["mtime"]))
                            con.commit()
                        except BaseException:
                            con.rollback()
                            raise
                        stored += 1
                        msgs += len(th["messages"])
            finally:
                con.close()
                path.unlink(missing_ok=True)
            return {"stored": stored, "messages": msgs, "refused": refused}

        try:
            return JSONResponse(await asyncio.to_thread(work))
        except (ValueError, KeyError, TypeError) as e:
            return JSONResponse({"error": f"bad upload: {e}"}, status_code=400)

    @mcp.custom_route("/collect/mirror", methods=["POST"])
    async def collect_mirror(request: Request):
        """A mirror tar from `brain-collect` (projects + agent memories) → this machine's root `sources-<name>`, swapped in
        atomically; a bad or incomplete tar changes nothing."""
        c, err = _caller(request, "collect")
        if err:
            return err
        try:
            path = await _spool(request, limit=1 << 30)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=413)

        def work():
            from .receive import receive
            try:
                with open(path, "rb") as f:
                    return {"files": receive(f, data, c["name"])}
            except SystemExit as e:
                return {"error": str(e)}
            finally:
                path.unlink(missing_ok=True)

        out = await asyncio.to_thread(work)
        return JSONResponse(out, status_code=400 if "error" in out else 200)

    @mcp.custom_route("/collect/images/known", methods=["GET"])
    async def collect_images_known(request: Request):
        c, err = _caller(request, "collect")
        if err:
            return err
        from . import archive_images
        return JSONResponse({"shas": sorted(await asyncio.to_thread(archive_images.known_shas, data))})

    @mcp.custom_route("/collect/images", methods=["POST"])
    async def collect_images(request: Request):
        """Screenshots from a collector: a tar of img/<sha256>.<ext> + refs.jsonl (only that naming is ever written)."""
        c, err = _caller(request, "collect")
        if err:
            return err
        try:
            path = await _spool(request, limit=2 << 30)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=413)

        def work():
            import tarfile
            from . import archive_images
            try:
                with open(path, "rb") as f:
                    return {"result": archive_images.receive(f, data)}
            except (tarfile.TarError, ValueError, KeyError) as e:
                return {"error": f"bad upload: {e}"}
            finally:
                path.unlink(missing_ok=True)

        out = await asyncio.to_thread(work)
        return JSONResponse(out, status_code=400 if "error" in out else 200)

    @mcp.custom_route("/check", methods=["GET"])
    async def check_route(request: Request):
        """For a harness hook (Claude Code SessionStart): ?project=<name>[&format=text]. Needs a key with `read`."""
        c, err = _caller(request, "read")
        if err:
            return err
        from starlette.responses import PlainTextResponse
        from . import check as check_mod
        project = request.query_params.get("project", "").strip()
        if not project:
            return JSONResponse({"error": "?project=<name>"}, status_code=400)
        r = await asyncio.to_thread(check_mod.check, data, recs, project, ai_settings, jobs, conns, embedder, proposals)
        if request.query_params.get("format") == "text":
            return PlainTextResponse(check_mod.as_text(r, project))
        return JSONResponse(r)

    @mcp.custom_route("/skills/cutover.md", methods=["GET"])
    async def cutover_skill(request: Request):              # v0.26.0: the universal cutover skill, for any agent
        from starlette.responses import PlainTextResponse
        text = (Path(__file__).parent / "skills" / "cutover.md").read_text(encoding="utf-8")
        return PlainTextResponse(text.replace("{brain}", viewer_url or public_url).replace("{owner}", owner),
                                 media_type="text/markdown; charset=utf-8")

    @mcp.custom_route("/agents.md", methods=["GET"])
    async def agents_md(request: Request):
        from starlette.responses import PlainTextResponse
        return PlainTextResponse(agent_manual(viewer_url or public_url, owner), media_type="text/markdown; charset=utf-8")

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request):
        emb = embedder.status if embedder is not None else {"off": "BRAIN_EMBED_URL / BRAIN_EMBED_MODEL not set"}
        return JSONResponse({"ok": True, "version": __version__, **index.stats(), "embeddings": emb})

    app = mcp.streamable_http_app(
        stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[hostport, "127.0.0.1:*", "localhost:*"] + ([urlparse(viewer_url).netloc] if viewer_url else []),
            allowed_origins=[public_url, "http://127.0.0.1:*", "http://localhost:*"] + ([viewer_url] if viewer_url else [])),
    )
    return note_last_used(app, conns)


AGENT_MANUAL = """# Connecting to {owner}'s brain — for AI agents

You were asked to connect this machine (or a harness on it: Claude Code, Codex, T3, …) to {owner}'s brain at **{base}**.
The brain is {owner}'s team memory (decisions, rules, preferences, open items, past conversations). Nothing talks to it
without its OWN key, and only {owner} can approve one. Never print a key, paste it in chat, or put it in a record.

## 1. Pair (get a key)
    POST {base}/pair/start   {{"name": "<this-machine-or-harness, lowercase-dashes>", "kind": "harness|collector|agent|cli"}}
→ `code` (e.g. K7QF-M2XD) + `device_code`. Tell {owner}: *"Approve `<name>` with code <code> in the console:
{base}/console#/connections"*. Then poll every 3 s (≤ 15 min):
    POST {base}/pair/poll    {{"device_code": "..."}}
→ `pending` | `denied` | `expired` | `approved` + `token` (given ONCE). Write the token straight to a file only this user can
read (mode 600, e.g. `~/.config/brain/<name>.json`) without echoing it. Or run `brain-connect {base} --name <name> --kind <kind>`
(ships with the brain package) — it does all of this and never shows the key. **Keep the poller running in the
foreground until {owner} approves:** a poller started in the background of a remote session dies when that session ends,
and the approval is then wasted (it expires unused).

Kinds and default access ({owner} may grant more or less): harness/agent = read + write · collector = collect · cli = read.
`jobs` ("Run jobs": start or stop the brain's background jobs — a curator run also needs {owner}'s quoted words) and
`admin` (run the brain: health, jobs, connections) are only ever granted by {owner}, in the console.

## 2. Use it
- **MCP (harnesses):** Streamable HTTP at `{base}/mcp`, header `Authorization: Bearer <key>`. Add it to the harness's MCP
  settings reading the key from the file (e.g. an env var the harness expands, or the harness's own secret store).
  Then call `brief(<project>)` at the start of every session — the server's instructions explain the rest.
- **Collector (a machine whose conversations and projects the brain should learn from):** run
  `brain-collect --credentials <file> --projects <projects folder>` every 10 minutes with the OS scheduler (launchd / Task
  Scheduler / systemd timer). Nothing to install: `uvx --from git+https://github.com/roydufek/Combmind brain-collect …`
  (and the same for `brain-connect`).
  It sends only what changed: Claude Code + Codex sessions, project instruction files and docs, Claude's memories.
- **Rotate a key:** `POST {base}/pair/rotate` with the current key → a new key (the old one stops working). Revoking is
  {owner}'s, in the console.

## 3. Cutting a project over
To move a project's notes (STATUS, decisions, lessons, the harness's memories) into the brain, follow the cutover skill:
`{base}/skills/cutover.md` (fetch it and follow it step by step).

## 4. Moving to a different harness
Pair the new harness under its own name, move the MCP settings, and ask {owner} to revoke the old connection.
"""


def agent_manual(base: str, owner: str) -> str:
    return AGENT_MANUAL.format(base=base.rstrip("/"), owner=owner)


def note_last_used(app, conns: Connections):
    """Note where/when each key was last used (the console's Connections page). v0.26.0: the v0.7.0 guard against the
    old argument names (T-0030) is gone before the public release."""

    async def wrapped(scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "") == "/mcp":
            hdrs = dict(scope.get("headers") or [])
            a = hdrs.get(b"authorization", b"").decode("latin-1")
            if a.lower().startswith("bearer "):
                fwd = hdrs.get(b"x-forwarded-for", b"").decode("latin-1")
                conns.verify(a[7:].strip(), fwd.split(",")[0].strip() if fwd else ((scope.get("client") or ("",))[0] or ""))
        return await app(scope, receive, send)

    return wrapped


AGENT_PATHS = ("/mcp", "/pair/", "/collect/", "/agents.md", "/skills/", "/.well-known/oauth")


def one_address(viewer_app, mcp_app):
    """v0.17.0 (D-0067): ONE address for people and agents. The viewer's port (behind the user's proxy, or a published port)
    also serves the agent endpoints by handing those paths to the MCP app — it runs in this same process, whose lifespan the
    MCP listener already started."""
    async def app(scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "").startswith(AGENT_PATHS):
            return await mcp_app(scope, receive, send)
        return await viewer_app(scope, receive, send)
    return app


def refresher(index: Index, every: float, stop: threading.Event):
    """Re-index when the mirror's manifest changes (the pusher swaps it in atomically)."""
    last = None
    while not stop.is_set():
        try:
            cur = index.manifests_signature()             # every mirror root (sources-<host> + the legacy root)
            if any(m is not None for _, m in cur) and cur != last:   # v0.11.0: any host's mirror — the legacy root isn't needed
                changed, removed = index.refresh()
                if changed or removed:
                    log.info("index refreshed: %d changed, %d removed", changed, removed)
                last = cur
        except Exception:                      # never let a bad mirror kill the server; next tick retries
            log.exception("refresh failed")
        stop.wait(every)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # v0.17.5: the shared key is optional — every harness/collector pairs for its own key (Connections). Set, it must be strong.
    token = os.environ.get("BRAIN_TOKEN", "").strip()
    if token and len(token) < 32:
        raise SystemExit("BRAIN_TOKEN is shorter than 32 chars — use a long random key, or remove it (pair each harness instead)")
    if not token:
        log.info("no shared key (BRAIN_TOKEN unset) — only paired connections can reach the brain")
    data = Path(os.environ.get("BRAIN_DATA", "/data"))
    from . import upgrade                                   # v0.26.4: back up the databases before a new version opens them
    upgrade.prepare(data, __version__)
    port = int(os.environ.get("BRAIN_PORT", "8790"))
    public_url = os.environ.get("BRAIN_PUBLIC_URL", f"http://127.0.0.1:{port}")
    index = Index(data / "brain.db", data / "sources")
    index.refresh()
    stop = threading.Event()
    threading.Thread(target=refresher, args=(index, float(os.environ.get("BRAIN_REFRESH_SECONDS", "30")), stop),
                     daemon=True).start()
    log.info("brain %s on :%d (%s files indexed)", __version__, port, index.stats()["files"])
    owner = os.environ.get("BRAIN_OWNER_NAME", "").strip() or "the owner"
    recs = Records(data / "records.db", data / "dump", owner)
    for name in filter(None, (x.strip() for x in os.environ.get("BRAIN_PRIVATE_PROJECTS", "").split(","))):
        if recs.project_settings(name)["version"] == 0:       # seed only: never overrides a setting the owner already made
            recs.set_project(name, visibility="private", actor="BRAIN_PRIVATE_PROJECTS", note="seeded from the environment")
    # Private projects are embedded like the rest (v0.10.2, 2026-12-12); a project set to embed=no never is (v0.11.0).
    embedder = embed.start(data, recs.no_embed_projects)
    # v0.16.0: the old host cron jobs (session import, project mirror, backups) run in here — each only if its folder is mounted.
    from .ai import AISettings
    from .curator import Curator
    ai_settings = AISettings(data)                          # v0.19.0: which AI the brain's own jobs use (console → AI model)
    recs.tagger = tools.make_tagger(index, recs, ai_settings)   # v0.25.0: safe inventory tags at write time (D-0226)
    from .proposals import Proposals
    proposals = Proposals(data)                             # v0.25.2: the curator's proposed fixes (console → Needs you)
    curator = Curator(data, recs, ai_settings, lambda: index.private, owner, index=index, proposals=proposals)
    from . import garden
    jobs = jobs_mod.start(data, lambda: index.private, curator=curator,
                          gardener=lambda: garden.run(data, recs, index,
                                                      dupes=dupes_mod.shared(recs) if embed.settings()[0] else None,
                                                      autofix=ai_settings.get("autofix") != "off"))
    conns = Connections(data, token)                        # v0.17.0: one key per harness/collector (+ the legacy shared key)
    # Two listeners in one process: 8790 = MCP (published on 127.0.0.1 for the agents), 8791 = the chat viewer (NOT published —
    # only the reverse proxy + its sign-in reach it). Only the MCP server handles signals; the viewer follows it down.
    mcp_app = build(index, token, public_url, recs, owner, embedder, conns=conns, jobs=jobs, curator=curator,
                    ai_settings=ai_settings, warm_dupes=stop, proposals=proposals)
    mcp_srv = uvicorn.Server(uvicorn.Config(mcp_app, host="0.0.0.0", port=port,
                                            log_level="info", timeout_graceful_shutdown=5, proxy_headers=False))
    view_srv = uvicorn.Server(uvicorn.Config(one_address(build_viewer(data, owner, recs, index, embedder, jobs=jobs, conns=conns, ai_settings=ai_settings, proposals=proposals),
                                                         mcp_app), host="0.0.0.0",
                                             port=int(os.environ.get("BRAIN_VIEWER_PORT", "8791")), log_level="warning",
                                             timeout_graceful_shutdown=5, proxy_headers=False))
    view_srv.capture_signals = contextlib.nullcontext

    async def run_both():
        viewer_task = asyncio.create_task(view_srv.serve())
        await mcp_srv.serve()
        view_srv.should_exit = True
        await viewer_task

    asyncio.run(run_both())
    stop.set()


if __name__ == "__main__":
    main()
