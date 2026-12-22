# Quickstart — about 15 minutes

You don't install Combmind by hand: your AI agent does it with you, step by step, from [`INSTALL.md`](../INSTALL.md).
This page is what to expect.

**You need:** a machine that is on most of the time with Docker (a Linux box or VM, a Mac with Docker Desktop, Windows with
WSL2 + Docker), ~2 GB of free disk, and an AI coding agent you already use (Claude Code, Codex, T3 Code, OpenCode, …).

| Step | You do | Time |
|---|---|---|
| 1. Install | Tell your agent: *"Install Combmind on this machine — read `<this repo>/INSTALL.md` and follow it."* It looks around first (Docker, your folders, your agents), asks one or two questions (where to reach it, which projects are private), writes the config and starts one container. | ~5 min |
| 2. Your account | Open the address it gives you, enter the setup code it tells you where to find, choose a password. | ~2 min |
| 3. Connect your agents | The agent shows a short code; you click **Approve** in the console → Connections when the code matches. One per agent/machine. | ~2 min |
| 4. The curator | Console → Settings → AI model: pick the AI that reads your conversations each night (your ChatGPT plan, a local model, or an API key) and see the daily cap it explains. Or leave it off. | ~2 min |
| 5. Bring in a project | Tell your agent: *"Cut `<project>` over to Combmind."* It follows the cutover skill: a dry run, your OK on the rules it found, then it offers ONE recommended way to read the project's history with an estimate (e.g. *"I process it now — ~6 min, ~300k tokens"*). | ~5 min + reading |

**Every day after that:** nothing to do. Each agent session starts with `brief(<project>)` — where things stand, the next step,
your rules and preferences, what's relevant to the request — and agents write down decisions and lessons as they happen. Each
night the curator records what they missed. When something needs your call, the console's **Needs you** page has it (and the
agents mention it once a day).

**Watch what it does:** console → **Health** (jobs, what the curator spent, anything broken) · **Records** (everything it knows,
editable) · **Conversations** (every past chat, searchable).

**Privacy in one line:** everything stays on your machine; the only thing that leaves it is what the curator sends to the AI
you chose. Details: [PRIVACY.md](PRIVACY.md).
