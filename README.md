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

## What it does

- **Records that stay true.** Decisions (with *why*), rules, preferences, facts, lessons, events, open items and messages
  between projects. Every change is versioned; nothing is silently rewritten.
- **Your consent, checked.** A record that says "the owner approved this" must quote your words — and Combmind checks them
  word for word against what you actually said. Without them it is stored as *proposed* and waits for you.
- **Every conversation, searchable.** It collects your agents' sessions (Claude Code, Codex, T3 Code) from every machine,
  secret-scrubbed on the way in, and searches them by keywords and by meaning — a built-in CPU embedding model, no GPU needed.
- **Your docs too.** Project files, instruction files (CLAUDE.md / AGENTS.md) and the agents' own memories are indexed and
  searched together with the records.
- **A nightly curator** (your ChatGPT plan, a local model, or any OpenAI-compatible endpoint — with a daily token cap)
  records what the agents didn't, asks when unsure, and tidies up after itself.
- **Needs you.** The only decisions that wait for you — each with a recommendation and what every answer does. Everything
  it can fix safely (tags, duplicates, answered questions) it fixes by itself.
- **A console and chat viewer** to read, correct and approve everything — installable as an app on your phone or desktop.
- **One container.** MCP server, web console, search, embeddings, collectors, backups and jobs — `docker compose up -d`.
  Per-agent keys you approve in the console, private projects, nightly backups and a purge for what must go.

<p align="center"><img src="docs/assets/conversations-dark.png" width="860" alt="Every past conversation, searchable, in the chat viewer (dark mode)"></p>

## Get started

You don't install Combmind by hand — your AI agent does it with you:

> *"Install Combmind on this machine — read https://github.com/roydufek/Combmind/blob/main/INSTALL.md and follow it."*

It looks around first (Docker, your folders, which agents you use), asks one or two questions, writes the config and starts
one container; you open the console, set a password and approve each agent as it connects. About 15 minutes —
[what to expect](docs/QUICKSTART.md).

**You need:** an always-on machine with Docker (a Linux server or VM, a Mac with Docker Desktop, Windows with WSL2),
~2 GB of disk plus your archive, and an AI coding agent.

Prefer to do it yourself? [`deploy/compose.example.yaml`](deploy/compose.example.yaml) is commented line by line, and
[INSTALL.md](INSTALL.md) is plain steps either way.

## How it works

```mermaid
flowchart LR
  A["Your agents<br>Claude Code · Codex · T3 · any MCP client"] -- "MCP: brief · search · record" --> B["Combmind<br>(one container)"]
  C["Other machines<br>brain-collect"] -- "conversations + docs<br>(scrubbed first)" --> B
  B --- R[("records<br>versioned")]
  B --- S[("search<br>keywords + meaning")]
  B --- H[("conversation<br>archive")]
  N["Nightly curator<br>your AI model"] -- "records what was missed" --> B
  B -- "Needs you" --> Y["You, in the console"]
```

Agents talk to it over MCP (Streamable HTTP) with their own key. The tools: `brief`, `search`, `get`, `entity`, `record`,
`amend`, `resolve`, `state`, `send`, `project`, `move`, plus `work` and `jobs` for doing the curator's reading right away.
Its own manual for agents is served at `/agents.md`; moving an existing project's notes in follows the
[cutover skill](src/brain/skills/cutover.md).

## How it's different

Most agent-memory tools store what an agent chose to remember and retrieve it by similarity. Combmind is built around
*you* as the owner of the memory:

- **Consent is enforced, not assumed** — approvals need your quoted words, verified against the archive.
- **A handbook, not a pile of snippets** — every session opens with a brief: state, next step, rules, preferences and
  history in the shape a new colleague would need.
- **The conversations are the evidence** — records cite the conversation they came from; the archive is searchable and
  readable, so nothing depends on what an agent happened to save.
- **It maintains itself** — a gardener and a curator keep tags, duplicates and stale items in check and ask only when it
  takes a judgement call.
- **Any harness, any model, your hardware** — no cloud service, no account, MIT.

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
