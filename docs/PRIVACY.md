# Privacy — what Combmind keeps, and what leaves your machine

Combmind runs on a machine you control. It has no accounts with us, no telemetry, no analytics and no "phone home". This page
lists everything it stores and every connection it makes.

## What it stores (all in the folder you mount as `/data`)
- **Records** — decisions, rules, preferences, facts, events, lessons, open items, messages — with their full version history.
- **The conversation archive** — your agents' sessions (your words, the agents' replies, one-line summaries of tool calls,
  screenshot descriptions, compaction summaries). The agents' hidden "thinking" is not kept.
- **A search index** of your projects' notes and docs, and **meaning vectors** of the above (for search by meaning).
- **Console data** — your account, connection keys (only their SHA-256 hashes), settings, the AI sign-in (encrypted with
  `BRAIN_SECRET_KEY`, which lives outside the data folder).
- **Backups** — nightly copies of the records and console data, weekly of the archive, inside `/data/backups`.

**Secrets are scrubbed from conversations before they are stored:** API keys, tokens, passwords in common formats, private
keys and bearer headers are replaced in conversations and screenshot descriptions — on the machine they come from, before they
are sent. Records are written by agents and you, and agents are told never to put a secret in one. The scrubber can't
catch everything (a secret written in plain prose can slip through); `python -m brain.archive rescrub` re-applies an
improved scrubber to what is stored.

## What leaves your machine
| When | What | To |
|---|---|---|
| The curator runs (nightly, or when you start it) | stretches of your conversations, record titles/bodies, history summaries | **the AI model you chose** in Settings → AI model (your ChatGPT plan, a local model, or a provider API). Off = nothing is sent. |
| First start | nothing personal — a one-time download of the meaning-search model (~640 MB) | huggingface.co |
| You sign in with ChatGPT / your own identity provider | the sign-in itself | OpenAI / your provider |

That is all. Meaning search runs **inside the container** (the built-in model), so your text is not sent anywhere to be
searched. If you point `BRAIN_EMBED_URL` at another server, your text goes to that server instead — use one you trust.

**Private projects** (Projects page) are **hidden, not locked**:
- they never appear in other projects' briefs, searches, entity cards or lists, and the curator's AI never reads them unless
  you switch that on;
- an agent opens one only by asking for it by name (`include_private`, or naming the project) — agents are told to do that
  only when you ask for that project in the conversation;
- but any connection with "read" access CAN ask. Keys are per connection (a harness on a machine), not per project, so the
  brain can't stop an agent you've connected from looking if it tries. Per-project limits on connections are planned; even
  then, agents running as the same user on one machine can read each other's keys — true separation needs separate
  machines, users or containers.
A project can also be set to "never embed" — its text is then not even turned into meaning vectors.

## Who can reach it
- **Agents and machines:** each with its own key that you approve in the console (Connections); you can revoke one at once.
  An agent can never grant itself more access. Running Combmind's jobs ("Run jobs") is a separate permission you grant per
  connection, and each AI run still needs your own words.
- **The console and chat viewer:** your account (password or single sign-on). Keep it behind your usual private access
  (LAN, VPN, or a reverse proxy with sign-in) — Combmind listens on `127.0.0.1` unless you publish it.

## Removing things
- Records are never deleted by Combmind: a wrong one is corrected (`amend`) or closed (superseded, retired, resolved), and
  the history shows who changed what.
- To remove something for good — a record, text in a conversation, a whole conversation — use the purge command
  ([PURGE.md](PURGE.md)). To remove everything, stop the container and delete the `data/` folder.

## Folders that must never be read

Some folders shouldn't be indexed at all — patient notes, a client's confidential files. List them in the compose file:
`BRAIN_EXCLUDE_PATHS=clinic/notes,acme/contracts` (paths inside your projects folder). They are skipped when the projects are
read and never leave the machine they are on — a floor that holds even if every other setting is wrong.
