---
name: cutover
description: Cut a project over to Combmind — its decisions, lessons, open items, state and the coding agent's own memories become brain records, and its STATUS/decisions files freeze. Use when the owner says to cut over, move or migrate a project (or its notes, or an agent's memories) into Combmind. Works from any MCP-capable agent; no shell on Combmind's machine needed.
---

# Cut a project over to Combmind

**What it means.** Until a project is cut over, Combmind reads its notes FILES (STATUS.md, decisions/, lessons, the agent's
memory files) and its records side by side. After: the records are the truth, the files are frozen history, and every agent
gets the project's state from `brief`. Nothing is deleted.

**What you need.** Combmind's MCP tools with `read` + `write` access. Optional: "Run jobs" access (only the owner grants it,
in the console → Connections → Change access) if the owner wants Combmind's own curator to do the reading in the background.

**Rules for you.** Never apply anything the owner hasn't seen. Anything that says "the owner approves" needs their exact words
(`owner_quote`), copied verbatim from this conversation. Never put secrets in records. Ask before anything destructive.

## 1. Look first (nothing changes yet)
1. `brief(<project>, about=<the owner's request>)` — is it already cut over? anything mid-flight (open items, a change half
   done)? Don't cut over in the middle of a change.
2. `cutover(action="plan", project=<project>)` — the dry run: how many decisions / lessons / loose ends / facts / rules would be
   imported, which rules are too long and need a short version, the size of STATUS.md and the instruction files, rules that
   only repeat a global one (`rules_like_global`), STATUS bullets to triage, and `processing` = what's waiting for the curator
   in this project.

## 2. Find the agent memories (they are easy to lose)
Coding agents keep their OWN memories outside the project's notes. Find every one this project has and make sure each lands in
Combmind — say so to the owner when you can't read one; never drop them silently.

| Agent | Where its memories / standing instructions live |
|---|---|
| Claude Code | Auto memory: `~/.claude/projects/<project path with / and . turned into ->/memory/` (`MEMORY.md` + topic files). Instructions: `CLAUDE.md`, `CLAUDE.local.md`, `.claude/rules/*.md` in the project; `~/.claude/CLAUDE.md` (all projects). |
| Codex | Memories (when turned on): `~/.codex/memories/` (`MEMORY.md`, `memory_summary.md`, `rollout_summaries/`) or, on newer installs, `~/.codex/memories_v2/` — `$CODEX_HOME` moves both. Instructions: `AGENTS.md` (project, nested folders), `~/.codex/AGENTS.md`. |
| Gemini CLI | `~/.gemini/GEMINI.md` (the "Gemini Added Memories" section holds what it saved), project `GEMINI.md` files. |
| Windsurf / Devin Desktop | Auto memories `~/.codeium/windsurf/memories/` (per workspace; `global_rules.md` = all workspaces); rules `.windsurf/rules/` or `.devin/rules/`. |
| Cursor | Rules `.cursor/rules/*.mdc` (legacy `.cursorrules`); its "Memories" live in Cursor's settings (Rules → Memories) — ask the owner to copy them out. |
| Others (Copilot, Cline, Aider, OpenCode, Amp, …) | Look up that agent's current docs for "memory" and "rules/instructions" files (e.g. `.github/copilot-instructions.md`, `memory-bank/`, `.clinerules`, `CONVENTIONS.md`, `AGENTS.md`). |

- Claude Code memory folders on a machine whose conversations Combmind collects are read by Combmind itself: they show up
  in the plan as rules (feedback) and facts. If the project MOVED to another folder or machine, copy its memory folder to the
  new path first, or Combmind stops seeing it.
- Everything else: read it, show the owner a short list, and with their OK `record` each item as what it really is — a
  `rule` (must/never), a `preference` (how they like things done), a `fact`, a `lesson` — rules and preferences with the
  owner's words in `owner_quote`. Then the agent's own memory can be switched off or left alone; ask the owner.

## 3. The rules review (the owner decides the wording)
`cutover(action="template", project=…)` → one entry per imported rule that is too long to be a rule. For each, draft `title`
(≤ 200 chars) and `text` (≤ 400 chars, the directive; put `{detail}` where the link to the full original goes) and `detail`
(`fact` or `lesson` — the record that keeps the original word for word). Show the owner old vs new side by side. Also point
out rules that only repeat a global rule (retire them after the import) and items that aren't must/never at all.

## 4. Apply
`cutover(action="apply", project=…, date=<today, YYYY-MM-DD>, review=<the approved JSON>, owner_quote=<the owner's words
approving the cutover>)`. A re-run skips what's already imported; a newer project state is never replaced
(`state kept (newer)`). Then, in the project's repo (with the owner's OK on the diff):
- put a banner at the top of STATUS.md, decisions/ and the lessons file: `> FROZEN <date> — history only; Combmind is the
  source of truth (brief("<project>")).`
- slim the instruction files (CLAUDE.md / AGENTS.md / …): keep only what must be there before any tool call — "call
  `brief(<project>, about=<the request>)` first", how to reach Combmind, build/test commands, safety rails. The rest now
  comes from Combmind; loading it twice wastes every prompt.

## 5. Read the project's history — offer ONE choice
Imported files are only part of what a project knows; the rest is in its past conversations. Get the numbers:
`work(action="list", project=…)` (and `jobs(action="estimate", project=…)`). Then make ONE recommendation, with the
estimate, and name the alternatives in a line — for example:

> **Recommended: I process it now — about 6 min, ~300k tokens of my own usage.** Or: Combmind's curator does it in the
> background now (its AI budget; needs "Run jobs"), or it simply happens over the next nights (~3 nights at your budget).

- Recommend processing now when the owner wants the project complete today; tonight's run when the backlog fits one night
  and nobody is waiting; the background curator when you can't spend the tokens yourself.
- **Process now:** loop `work(action="take", kind="summaries", project=…)` → follow the batch's `instructions` for EACH item
  (each item has its own `known` list) → `work(action="submit", lease=…, results=…)` until it says nothing is left. Then
  `kind="questions"` the same way. If you can start helper agents, give each its own `take`/`submit` loop — leases keep
  them apart. Keep the owner posted every few batches (what was recorded, what's left).
- **Background curator:** `jobs(action="run", name="curate", owner_quote=<their words asking for it>)`.
- `tags` / `pairs` are judgment calls: whatever you or the curator conclude becomes a proposal the owner accepts or
  declines in the console → Needs you. Never apply those yourself.

**Watching progress:** console → Health → Jobs (the curator's phase and tokens, live), console → Needs you (proposals and
questions), or ask any agent: `jobs(action="status")`, `work(action="list")`.

## 6. After
- `brief(<project>)`: the mode says cut over; rules are short and complete; open items and messages came across.
- Walk the imported loose ends with the owner: real task → keep (reword if it reads like a log line); work already done →
  `resolve` with one line; a fact → make sure a fact record holds it, then resolve; a duplicate → resolve as merged.
- Look for pairs of records that say the same thing (the curator may have recorded some of it earlier in its own words):
  propose which to keep; `resolve(<other>, "supersede", superseded_by=<kept>)` with the owner's OK.
- `project(<project>, description=…)` — a one-line card; `visibility: private` if it holds anything personal (ask).
- Record the cutover as a decision with the owner's words, and `state(<project>, where we are + the exact next step)`.
