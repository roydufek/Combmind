# Installing Combmind — instructions for the AI agent doing it

> Anything marked **NOT BUILT YET** is planned, not available — say so honestly if the user asks for it. Inside, Combmind is
> called `brain`: the container, the MCP server and its tools (`brief`, `record`, …), the `BRAIN_*` settings and the
> `brain-connect` / `brain-collect` commands.

You are an AI agent (Claude Code, Codex, OpenCode, …) and someone asked you: *"set up Combmind from this repo for me."*
This file tells you how. Read it all before you start. The person may not be technical — your job is to make this feel easy
and safe.

## What Combmind is (say this in your own words, briefly)

A memory for all of their AI agents, running on their own machine or server. Every agent — any harness, any model — starts
each session knowing where each project stands, what was decided and why, how they like things done, and what's still open.
It keeps their past conversations searchable, writes down what matters every night, and asks them only when something is
unclear. One Docker container. Their data never leaves their machines (except what they choose to send to an AI model).
For them to read: [docs/QUICKSTART.md](docs/QUICKSTART.md) (what to expect) and [docs/PRIVACY.md](docs/PRIVACY.md) (what it keeps,
what leaves the machine) — point them there when they ask.

## How you work with them (non-negotiable)

1. **Look first, ask second.** Detect what you can; only ask what you can't know.
2. **Follow their systems.** Their Docker setup, reverse proxy, Tailscale tags/ACLs, DNS, folder layout — use what exists. Never
   rework their infrastructure unasked. When something is needed, offer the options with the trade-offs and a recommendation,
   and let them choose.
3. **Secrets never pass through chat or your context.** Generate them straight into files (`openssl rand … > .env`), let the
   user read one-time codes themselves, pair machines with codes (the key goes straight into a private file). Never `cat` a
   secret, never echo it, never write it into a record.
4. **Ask before anything outward-facing or destructive** — publishing a port beyond localhost, changing a firewall/proxy,
   overwriting a file. Back up a file before you change it; delete the backup once they're happy.
5. **Plain language.** Short sentences. Say what you're about to do and why, then do it, then say what happened.

## 1. Look (detect — don't ask)

Run read-only checks and note the answers:

| What | How (pick per OS) |
|---|---|
| OS + this machine's name | `uname -a` / `hostname` · Windows: `$env:COMPUTERNAME`, `[Environment]::OSVersion` |
| Docker, and which kind | `docker version` → Docker Desktop (Mac/Windows), Docker Engine (Linux), or none |
| Their user id (Linux/macOS) | `id -u`, `id -g` (Combmind runs as them so it can read their agents' files) |
| Harnesses in use | `~/.claude/projects` (Claude Code), `~/.codex/sessions` (Codex), `~/.t3` (T3 Code), OpenCode config |
| Their projects folder | where their git repos live (`~/projects`, `~/code`, `~/Documents/…`); look for CLAUDE.md / AGENTS.md |
| Instruction files | global `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`; per project CLAUDE.md / AGENTS.md |
| Tool memories | Claude Code auto-memory (`~/.claude/projects/*/memory/`), Codex memories (`~/.codex/memories/` if present) |
| A reverse proxy | Traefik / Caddy / nginx / NPM containers or configs; a domain they already use |
| Tailscale | `tailscale ip -4`, `tailscale status` (note tags/ACLs if they use them — don't change them) |
| A GPU / local models | `nvidia-smi`, `/dev/dri`; an Ollama answering on `:11434` (`curl -s localhost:11434/api/tags`) |
| Free disk | Combmind needs ~2 GB plus its archive (roughly 1 GB per ~50k messages) |

## 2. Ask (only what you couldn't detect) — one or two questions at a time

1. **Where should Combmind live?** This machine, or a server they already have (which one, how do you reach it)? No Docker at
   all → explain the choice (Docker Desktop on this machine vs. a small always-on server) and help install Docker their way.
   An always-on machine is better: the nightly jobs run while they sleep.
2. **Which other machines do they work on** with AI agents? Each gets a small collector later (section 6).
3. **Who should reach it?** Recommend by what you found:
   - they have a reverse proxy + domain → their FQDN behind it (TLS, their existing access rules);
   - else they use Tailscale → publish on their Tailscale IP (only their devices reach it; no ACL changes needed);
   - else → this machine only (`127.0.0.1`), or the LAN IP if they insist (warn: plain HTTP on the LAN).
4. **Which AI should read their conversations each night (the curator)?** Explain why it matters (section 7) and the options.
5. **Anything private?** List the projects you found; ask which (if any) should be hidden from other projects' searches.

## 3. Install

1. Make a folder (e.g. `~/brain`) and get the example compose file into it:
   `curl -fsSL https://raw.githubusercontent.com/roydufek/Combmind/main/deploy/compose.example.yaml -o compose.yaml`.
   Fill it in from sections 1–2 **by editing compose.yaml itself** (replace the `${…:-default}` values; step 2 writes `.env`
   and would overwrite anything else you put there): `user` = their uid:gid · `TZ` = their time zone (e.g.
   `America/New_York` — the nightly jobs run on this clock) · `BRAIN_OWNER_NAME` · `BRAIN_HOST` = this machine's name
   (lowercase-dashes) · `BRAIN_PROJECTS_PATH` · `BRAIN_VIEWER_URL` = the address they'll open · the ONE `ports` line (or
   proxy labels/network) for the access they chose.
   Remove the volume lines for harnesses they don't use — and **create the folders that should exist first** (Docker creates a
   missing bind-mount folder as root, which then breaks that harness).
2. The secret key, without seeing it: `printf 'BRAIN_SECRET_KEY=%s\n' "$(openssl rand -hex 32)" > .env && chmod 600 .env`
   (Windows without openssl: `python -c "import secrets;print('BRAIN_SECRET_KEY='+secrets.token_hex(32))" > .env`).
3. `mkdir -p data && docker compose up -d`, wait for healthy (`docker compose ps`). The first start downloads the
   meaning-search model (~640 MB, once).
   **Keep the built-in meaning-search model (`BRAIN_EMBED_URL=builtin`, Qwen3-Embedding-0.6B) — it is the supported setup.**
   Combmind's duplicate check, gardener and brief relevance are calibrated to this model's scores; another
   embedding model (an Ollama or other OpenAI-style URL) still works for search but is unsupported and makes those checks
   unreliable. It runs on the CPU (`BRAIN_EMBED_THREADS`, default 2) — no GPU or Ollama needed. A GPU or local models found
   in section 1 matter only for the curator's "Model address" (section 7).
4. Reverse proxy chosen? Add the route their way (same style as their other routes), pointing at `brain:8791`.

## 4. First-time setup (the user does this — you guide)

1. They open `BRAIN_VIEWER_URL`. It asks for a **setup code**: tell them to open `data/setup-code.txt` themselves (or run
   `docker exec brain cat /data/setup-code.txt` in their own terminal). You don't read it.
2. They create the owner account: a username and a password (≥ 12 characters). Optional: single sign-on in Settings if they run an OIDC provider
   (Authentik, Pocket ID, Keycloak, …).
3. Settings → Session check: Normal is the default; Quiet if they want fewer interruptions, Thorough if they want everything.
   Private projects (question 5): the Projects page lists a project once its folder has been read (the mirror job runs every
   15 minutes — Health → mirror → Run now to do it at once) or once it has its first record. Mark them private there before
   the first import (section 8). A project folder is read when it has an `AGENTS.md`, `CLAUDE.md` or `STATUS.md`; Health →
   mirror names the folders it skipped.

## 5. Connect their harnesses (each gets its own key)

Every harness/machine connects with its OWN key, which the owner approves in the console (Connections). No shared passwords.

1. Read `<BRAIN_VIEWER_URL>/agents.md` — Combmind's own manual for agents; it is the source of truth for pairing.
2. Pair (per harness, e.g. `laptop-claude`, `laptop-codex`): `brain-connect <BRAIN_VIEWER_URL> --name <name> --kind harness`
   — or the two HTTP calls in agents.md. **Keep it running in the foreground** until they click Approve in the console
   (Connections shows the code; it must match). The key lands in `~/.config/brain/<name>.json` (mode 600), never on screen.
   No install needed for it: `uvx --from git+https://github.com/roydufek/Combmind brain-connect …` (or `pipx run --spec
   git+https://github.com/roydufek/Combmind brain-connect …`; both need Python 3.13+ and uv or pipx). No uv yet? `curl -LsSf https://astral.sh/uv/install.sh | sh && source $HOME/.local/bin/env` (Linux/macOS; the
   second part puts `uvx` on the PATH of this shell. Windows: `powershell -c "irm https://astral.sh/uv/install.ps1 | iex"`,
   then open a new terminal) — it brings its own Python if needed.
3. Add Combmind to the harness's MCP settings: Streamable HTTP, URL `<BRAIN_VIEWER_URL>/mcp`, header
   `Authorization: Bearer <key>` — read the key from the file/an environment variable in the harness's own way (check the
   harness's docs for its current syntax). Claude Code, with the key read from the file by the shell so it never shows:
   `claude mcp add --scope user --transport http brain <BRAIN_VIEWER_URL>/mcp --header "Authorization: Bearer $(python3 -c
   'import json,os;print(json.load(open(os.path.expanduser("~/.config/brain/<name>.json")))["token"])')"` — Claude Code
   then keeps the key in its own settings (`~/.claude.json`, private to the user). Codex: `[mcp_servers.brain]` with
   `bearer_token_env_var`; T3 Code: Settings → MCP servers, header `Bearer ${VAR}`. Never paste the key into chat.
4. Test: a new session → the agent calls `brief(<project>)` and gets an answer.
5. **No hooks needed.** The session check (anything broken, the curator's questions) arrives inside `brief`, which every agent
   is told to call first — it works the same in every harness, so don't add per-harness hooks (keep the install small).

## 6. Other machines (collectors)

On each other machine where they use AI agents: pair a collector there (`--kind collector`, name = that machine), then run
`brain-collect --credentials <file> --projects <their projects folder>` (no install: `uvx --from
git+https://github.com/roydufek/Combmind brain-collect …`) every ~10 minutes with that OS's scheduler (launchd /
Task Scheduler / a systemd user timer — set it up for them, hidden, no console window). It sends only what changed:
conversations (secret-scrubbed on that machine before sending), screenshots, project instruction files and docs. A machine
with Docker can run the same thing as a small container instead.

## 7. The curator (Settings → AI model)

Every night it reads the day's conversations and writes down what the agents didn't — facts, lessons, open items; decisions and
preferences only with the user's own words, checked word for word; anything unclear becomes a question in that project's
brief. Without it, memory depends on agents remembering to write things down mid-task. Options:

- **ChatGPT plan** (recommended if they have one): **Connect ChatGPT** in the console — OpenAI's official Sign in with
  ChatGPT for self-hosted open-source apps; no API key, no extra bill; counts toward the same usage as Codex. They sign in,
  the tab ends on "can't connect" (expected), they paste that address back into the console. Pick a model + Thinking
  (Medium), keep the nightly budget modest; Health shows what each night used.
- **Model address**: any OpenAI-compatible endpoint — their Ollama, LM Studio, OpenRouter, or a provider API key.
- **Off**: agents still record as they work.
- **Claude subscriptions can't be used** for this (Anthropic's terms allow only an API key for apps like this — don't offer a
  workaround). Google: only through its own Antigravity CLI — **NOT BUILT YET**.
Private projects are never sent to the AI unless they switch that on.

## 8. First import (make it know them from day one)

In this order — the order is the trust order:

1. **Their instruction files** (global and per project CLAUDE.md / AGENTS.md): read them, and with the user, turn the rules
   ("must / never") and preferences ("I like …") into records — `record(type=rule|preference, owner_quote=<the line from the
   file>)`. Don't invent; propose, they confirm. (**NOT BUILT YET:** automatic import + quote checks against files.)
   **Global once, projects only add:** a rule or preference that holds everywhere (how they like to be talked to, how to
   notify them, a profile of them) is recorded ONCE in `global` — every project's brief already carries it. A project keeps
   only what is specific to it; the same rule repeated per project is noise in every brief. The duplicate check refuses
   a project rule that repeats a global one — when it does, don't force it with `new=true`.
2. **Tool memories** (Claude/Codex/Gemini/Windsurf/Cursor …): where each agent keeps them is in the cutover skill
   (`<brain>/skills/cutover.md`, section 2). Facts and lessons → records (agent-written, so no owner quotes); rules and
   preferences only with their words.
3. **Conversations**: Combmind collects them by itself (this machine) and via collectors (others) — nothing to do.
4. **Their history**: the curator catches up by itself — each night, after reading the new day, it uses what is left of the
   budget to read the compaction SUMMARIES of their past conversations (dense digests the harness wrote, roughly a ninth of
   the raw chat), newest first, and records the decisions (only with their quoted words), events, facts and lessons. It
   also writes, for every record, the everyday questions it answers (so a question finds a record worded differently).
   Tell them: at the default cap (1M tokens a day on their AI plan, shared by every curator run that day) a big history
   takes a few days; Settings → AI model suggests a cap from what their projects really use; the console
   shows the progress. **They don't have to wait:** `work(action="list")` estimates it in plain words, and you can do the
   reading NOW with your own tokens (`work` take → follow the instructions → submit; helper agents in parallel) — offer that
   as ONE recommended choice with the estimate, next to "the curator in the background now" (`jobs` run — needs the
   "Run jobs" access they grant in Connections, and their words) and "over the next nights". Meanwhile, where each project stands + its next step: do it with them from the brief and
   `search(archive=only)`, and `state` it.
5. **A welcome conversation**: "here's what I learned — N projects, N preferences, N open items — and a few questions."
6. **Slim the instruction files.** Their CLAUDE.md / AGENTS.md now repeat what Combmind gives in `brief` — on every prompt.
   Propose a slim version per file (keep: "call `brief(<project>, about=<the request>)` first", how to reach Combmind,
   build/test commands and repo layout a tool needs, safety rails their harness enforces). Show the diff; write it only with
   their OK; keep the old file until they're happy.
7. **Turn off the tools' own memories** (with their OK) so there's one source of truth.

## 9. Check before you say "done"

- `<BRAIN_VIEWER_URL>/healthz` → ok; console Health: jobs ok (collect, mirror, backup). The meaning-search count on Health counts pieces of *conversations*
  (records and docs are searched by meaning too, but don't show in it) — it stays at 0 until the first conversations are
  collected, which is fine.
- Connections: every harness and collector listed, nothing pending, no shared key.
- A fresh session in each harness gets a brief; `search` finds something only Combmind could know.
- Settings → AI model: Test works (if they chose one).
- Tell them, in a few lines: where it runs, the console address, what happens each night, how to approve/revoke a
  connection, where backups are (`data/backups/`), and that their agents will now start every session with a brief.
- And one habit: **work inside a project when the work is about that project** — the brief then brings its state, open
  items and rules. A quick general question in a thread outside any project is fine too: it gets a general brief (their
  global rules + every project's card) and is still saved and searchable.

## Keeping it running

- **Updates:** follow [docs/UPGRADING.md](docs/UPGRADING.md) — its Prepare steps first, then `docker compose pull && docker
  compose up -d` (Combmind backs up its databases before a new version opens them), then its After steps.
- **Backups:** Combmind copies its records and settings nightly into `data/backups/` (archive weekly) — also back up the whole
  `data/` folder their usual way.
- **New harness / new machine:** pair it (section 5/6); revoke the old one in Connections. An admin-scoped agent can do most
  of the running (health, jobs, connections) through Combmind's `admin` tool — approving keys stays the owner's.
- **Moving a project's notes into Combmind (cutover):** any agent follows `<brain>/skills/cutover.md` — dry run, rules
  review, apply (the `cutover` tool), then the history. No shell on Combmind's machine needed.
- **Watching the curator:** console → Health → Jobs, or ask any agent (`jobs(action="status")`). "Run jobs" (Connections →
  Change access) lets an agent start or stop a run — a curator run still needs the owner's quoted words each time.
- **Something wrong?** The session check tells agents (and so the user) when a job fails, the curator stops, a collector goes
  quiet or a sign-in expires; the console's Health page shows the details.
