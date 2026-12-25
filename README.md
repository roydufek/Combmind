<p align="center">
  <img src="src/brain/favicon.svg" width="112" alt="Combmind — the Seven Cells logo">
</p>

<h1 align="center">Combmind</h1>

<p align="center"><b>One memory for every AI agent you work with.</b><br>
Claude Code, Codex, T3 Code, or anything that speaks MCP — every session starts knowing where your projects stand, what you
decided and why, and how you like things done. Self-hosted, one container, your data.</p>

<p align="center">
  <a href="https://github.com/roydufek/Combmind/actions/workflows/ci.yml"><img alt="build" src="https://github.com/roydufek/Combmind/actions/workflows/ci.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="MIT licence" src="https://img.shields.io/badge/licence-MIT-F5A524"></a>
  <a href="https://github.com/roydufek/Combmind/pkgs/container/combmind"><img alt="image: ghcr.io/roydufek/combmind" src="https://img.shields.io/badge/ghcr.io-roydufek%2Fcombmind-F5A524?logo=docker&logoColor=white"></a>
  <img alt="amd64 + arm64" src="https://img.shields.io/badge/platforms-amd64%20%7C%20arm64-555">
  <img alt="Python 3.13+" src="https://img.shields.io/badge/python-3.13%2B-3776AB?logo=python&logoColor=white">
  <img alt="MCP server" src="https://img.shields.io/badge/MCP-server-222">
</p>

<p align="center"><img src="docs/assets/console-needs-you.png" width="860" alt="The Combmind console: decisions waiting for you, each with a recommendation"></p>

## Why

AI coding agents start every session with no memory. You re-explain the project, re-state your rules, and watch them
re-propose the idea you turned down last week. Each harness keeps its own notes in its own format, and the reasons behind your
decisions are buried in old chats.

Combmind is the memory they share. At the start of a session an agent calls `brief(project)` and gets, in one call: where
things stand and the next step, the open items, your rules and preferences, recent decisions (the declined ones too) and what
matters for the request at hand — plus a pre-flight card for every machine it is about to touch. While it works it writes
down what happens, and every night a curator reads the day's conversations and records what the agents missed.

## How it works

### One MCP server, every agent

Combmind is a **Model Context Protocol (MCP) server** in one Docker container. Every harness you use — Claude Code, Codex,
T3 Code, OpenCode, anything that speaks MCP — connects to the same server over Streamable HTTP, each with **its own key**
that you approve in the console (and can revoke). Read, write, collect, run-jobs and admin are separate permissions.

The server hands every agent its full operating manual when it connects: start each session with `brief`, look things up
before acting, never re-propose something you declined, write things down as they happen, never claim your approval
without your words, never put secrets in records. The tools:

| Tool | What an agent does with it |
|---|---|
| `brief(project, about)` | Starts every session: where things stand + the next step, open items, your rules and preferences, recent decisions and lessons, what's relevant to *this* request, a pre-flight card (how to reach it, gotchas, last changes) for every machine it mentions — and a session check (anything broken, questions waiting) |
| `search` · `get` · `entity` | Ranked search over records, docs and past conversations · open any hit (a record with its history, a doc section, the conversation around a message) · the card for one machine or service |
| `record` · `amend` · `resolve` · `state` · `send` · `move` | Write a record (it's checked for duplicates first) · correct one in place · close or decide one · set a project's "where we are" · message another project · move records between projects |
| `work` · `jobs` | Do the curator's reading right away with the agent's own tokens · see or start the background jobs |

### Records: the source of truth

What Combmind *knows* lives in records — short, specific, versioned entries. Nothing is silently rewritten: a correction is a
new version, a change of mind is a new record that supersedes the old one, and the history is always there.

<details>
<summary><b>The nine kinds of record</b> (click to open)</summary>

| Kind | What it's for | Example |
|---|---|---|
| **Decision** | what was decided, *why*, and when to look at it again — turned-down ideas too, so nobody proposes them again | "Back up the NAS to the offsite box every night at 2 am — one copy must be off-site" |
| **Rule** | a must or a never, for one project or for all of them | "Never print a secret in chat" |
| **Preference** | how you like things done — a default agents follow, and say so when a task needs otherwise | "Explain changes in plain language, short sentences" |
| **Fact** | how something *is* right now: a setting, a version, where something lives | "The NAS has four disks in a ZFS mirror, 7.2 TB usable" |
| **Lesson** | a mistake or surprise, and what to do next time | "Pause the media scan before a ZFS scrub — together they stall the NAS for hours" |
| **Event** | something that *happened*, with its date | "Dec 18: a router update dropped the guest Wi-Fi for 20 minutes; rolled back" |
| **Open item** | a concrete thing still to do | "Move the media library to the new dataset after the scrub" |
| **Message** | a note from one project's agents to another project | "From the webshop: the payment API key rotates on Monday" |
| **State** | one per project: where it stands now and the exact next step | "Offsite backups run nightly; next: move the media library" |

Every record gets a short id agents can cite — its kind's letter and a number (D-0042 is a decision, T-0007 an open
item) — but you never need to remember them: the console and every card show the record itself.

</details>

**Consent is enforced.** A decision, rule or preference that claims your approval must quote your words, and Combmind
checks them **word for word against what you actually said** in your conversations (including a choice you picked from an
agent's multiple-choice question). No words, or words that aren't yours, and it's stored as *proposed* until you answer.
Messages from other agents never count as yours.

**The order of truth.** Records come first. Then your docs (project files, instruction files, runbooks). Past conversations
come last: they are *evidence*, not truth — an agent reads around a hit before relying on it, and when something only
existed in a conversation and matters, it records it, citing the conversation, so the next agent finds it in one step.

### Where the knowledge comes from

- **Every conversation, automatically.** Every 10 minutes Combmind reads the session files your agents write on this
  machine (Claude Code, Codex — and T3 Code, which runs them) and archives what's new. Other machines run a small
  collector that sends only what changed. Messages you send while an agent is working, and the options you pick in its
  questions, are kept too.
- **Your projects.** Every 15 minutes it reads your projects folder — instruction files (`AGENTS.md`, `CLAUDE.md`),
  `STATUS.md`, decision and runbook docs — and your agents' own memory files, and indexes them. Folders you list in
  `BRAIN_EXCLUDE_PATHS` are never read.
- **Secrets stay out.** Everything is scrubbed *before* it's stored (or sent from another machine): keys, tokens,
  passwords, private keys, credentials in URLs and config-file lines.

### The archive: every message, searchable

Every message of every conversation is kept — yours, the agents' replies, a one-line trace of each tool call — and stays
readable in the chat viewer, with a link to every message. Search finds it two ways:

- **By keywords** (SQLite full-text search, with stemming).
- **By meaning**, with **embeddings made on your machine**: a small local model (Qwen3-Embedding-0.6B, run by llama.cpp on
  the CPU — no GPU, no cloud, ~640 MB downloaded once) turns each message into a vector. Long messages are cut into
  overlapping pieces so nothing deep inside is lost. New messages are embedded as they arrive.

The two are fused: an exact keyword match leads, meaning fills in what was worded differently. Records are searched the
same way, and the curator also writes, for each record, the everyday questions it answers — so a question finds the right
record even when it shares none of its words. The ranking is tuned against a graded set of real questions, and a duplicate
check (by meaning) stops an agent from writing what's already there.

### The curator: your AI fills the gaps, every night

Agents forget to write things down mid-task. Each night (03:00) the curator reads the day's conversations in ~10k-token
stretches with **the AI model you choose** — your **ChatGPT plan** (the same subscription Codex uses, through OpenAI's
official sign-in for self-hosted apps: no API key, no extra bill), a local model (Ollama, LM Studio) or any
OpenAI-compatible endpoint — and:

- records the facts, lessons, events and open items the agents missed, each citing the message it came from;
- records decisions and preferences **only with your words, verified** — otherwise it asks you instead;
- writes the questions each record answers (better search), and catches up on your older history from the compact
  summaries your harness wrote;
- proposes fixes it may not make alone: two records that say the same thing, two that disagree, rules that could be
  shorter in a brief every agent reads;
- then tidies its own list: closes questions a newer record or your later message already settled, drops fixes whose
  records changed, and puts a recommendation with its reason on everything left.

A **daily token cap** you set bounds it (the console suggests one from what your projects really use). Private projects
are never sent unless you allow it. No AI configured? Everything else works; agents still record as they go.

### The gardener: self-healing, no AI

Right after (04:00), the gardener checks everything without any AI: it tags records with the machines and services their
titles name (from your inventory file), finds look-alike records, re-checks every quoted approval against the archive,
spots open items nobody touched in 30 days and briefs that grew too long to read at every session start. What's safe it
fixes; what needs a judgement call goes to you.

### Needs you

The only things that wait for you, each as one plain question with its evidence on the card — the records in full, your
actual words with a link to the conversation, what changed since — a recommendation and buttons that say exactly what will
happen. Agents mention it once a day (or never, or every session — you choose); **Apply recommendations** answers them all
at once.

### Backups, restore, purge

- **Every change** to a record rewrites that record's readable JSON file in `data/dump/` (current text + full history).
- **Every night** (03:30): consistent copies of the records and console databases (kept 14 nights) and, on Sundays, the
  conversation archive (kept 2 weeks) in `data/backups/`.
- **Every upgrade**: a copy of all three before the new version opens them (the last 3 kept) — rolling back is copying them
  back and pinning the previous image.
- Everything lives in one folder you mount; back it up your usual way too. Your secret key lives only in `.env`, so a copy
  of the data alone can't unlock stored sign-ins. [RESTORE.md](docs/RESTORE.md) covers rollback, rebuilding a machine and
  testing a restore in a throwaway container; [PURGE.md](docs/PURGE.md) removes something for good.

<p align="center"><img src="docs/assets/conversations-dark.png" width="860" alt="Every past conversation, searchable, in the chat viewer (dark mode)"></p>

## Get started

You don't install Combmind by hand — your AI agent does it with you:

> *"Install Combmind on this machine — read https://github.com/roydufek/Combmind/blob/main/INSTALL.md and follow it."*

It looks around first (Docker, your folders, which agents you use), asks one or two questions, writes the config and starts
one container; you open the console, set a password and approve each agent as it connects. About 15 minutes —
[what to expect](docs/QUICKSTART.md). Already have project notes in files (STATUS.md, decision docs, your agents'
memories)? The [cutover skill](src/brain/skills/cutover.md) moves them in, with a dry run and your OK on every rule.

**You need:** an always-on machine with Docker (a Linux server or VM, a Mac with Docker Desktop, Windows with WSL2),
~2 GB of disk plus your archive, and an AI coding agent.

Prefer to do it yourself? [`deploy/compose.example.yaml`](deploy/compose.example.yaml) is commented line by line.

```mermaid
flowchart LR
  A["Your agents<br>Claude Code · Codex · T3 · any MCP client"] -- "MCP: brief · search · record" --> B["Combmind<br>(one container)"]
  C["Other machines<br>brain-collect"] -- "conversations + docs<br>(scrubbed first)" --> B
  B --- R[("records<br>versioned")]
  B --- S[("search<br>keywords + local embeddings")]
  B --- H[("conversation<br>archive")]
  N["Nightly curator<br>your AI model"] -- "records what was missed" --> B
  G["Nightly gardener<br>no AI"] -- "tags, re-checks, tidies" --> B
  B -- "Needs you" --> Y["You, in the console"]
```

## How it's different

Most agent-memory tools store what an agent chose to remember and retrieve it by similarity. Combmind is built around
*you* as the owner of the memory:

- **Consent is enforced, not assumed** — approvals need your quoted words, verified against the archive.
- **A handbook, not a pile of snippets** — every session opens with a brief: state, next step, rules, preferences and
  history in the shape a new colleague would need.
- **The conversations are the evidence** — records cite the conversation they came from; the archive is complete,
  searchable and readable, so nothing depends on what an agent happened to save.
- **It maintains itself** — a curator and a gardener keep it complete, tagged and tidy, and ask only for judgement calls.
- **Any harness, any model, your hardware** — embeddings run locally, the curator uses the AI you already pay for, no
  cloud service, no account, MIT.

## Documentation

| | |
|---|---|
| [INSTALL.md](INSTALL.md) | The install, written for the AI agent that does it with you |
| [Quickstart](docs/QUICKSTART.md) | What to expect, step by step |
| [Privacy](docs/PRIVACY.md) | What it keeps, what leaves your machine, what "private" means |
| [Upgrading](docs/UPGRADING.md) | Per-version notes |
| [Restoring](docs/RESTORE.md) | Backups, rolling back, rebuilding a machine, testing a restore |
| [Purging](docs/PURGE.md) | Removing something for good |
| [Design principles](docs/design-principles.md) | The rules every change is measured against |
| [UI standard](docs/ui-brand.md) | The design system of the console and viewer |

## Status

Early and moving fast: it is used every day, across a dozen projects, by the person who builds it and their agents. Expect
frequent releases; [UPGRADING.md](docs/UPGRADING.md) says what each one changes. On the roadmap: per-project access for
connections, sharing projects between two Combminds, Markdown export, importers from other memory tools, and collectors for
more harnesses.

Inside, Combmind is called `brain` — the Python package, the container, the MCP server and the `BRAIN_*` settings.

## Licence

[MIT](LICENSE). Bundles [Inter](src/brain/Inter-LICENSE.txt) (SIL Open Font Licence) and runs
[llama.cpp](https://github.com/ggml-org/llama.cpp) (MIT) with the Qwen3-Embedding-0.6B model (Apache 2.0, downloaded on
first start).
