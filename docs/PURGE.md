# Removing something for good

Combmind keeps history on purpose: a record's every version, every conversation. So everywhere else "delete" means retire,
supersede or resolve — the record stays readable as history. This page is for the exception: something that must not be
kept at all, like a password that slipped into a conversation or something private said in the wrong place.

## First: secrets are filtered on the way in

Before a conversation is stored (on every machine, before anything is sent), Combmind replaces what looks like a credential
with `[redacted]`: private keys, JWTs, well-known token formats (OpenAI, GitHub, GitLab, Slack, AWS, Tailscale, …),
`password=…` / `token: …` style values, a random-looking value right after words like key/token/password/secret — also in
config-file form (`client-key Ab3…`) — bearer headers, `user:password@host` URLs and long hex or base64 runs. Purge is for
what slips through.

## The purge command

Run it on the machine where Combmind runs. It shows what it would change and asks before doing anything.

```sh
# a record and every one of its versions (and its search entry and dump file)
docker exec -it brain python -m brain.purge record D-0042

# text inside one conversation: every match of a pattern becomes [removed] …
docker exec -it brain python -m brain.purge text <conversation-id> --pattern 'hunter2'
# … or one whole message
docker exec -it brain python -m brain.purge text <conversation-id> --seq 41

# a whole conversation
docker exec -it brain python -m brain.purge thread <conversation-id>
```

The conversation id is the part after `/t/` in the chat viewer's address; `--seq` is the message number shown next to it
(`#41`). Patterns are regular expressions — test them on the first run: it lists every message that would change.

Add `--backups` to clean the nightly copies in `data/backups/` too. Without it they age out on their own (records after 14
nights, the archive after 2 Sundays).

**What it covers:** the record or the message text, the search index, the meaning vectors (re-made from the new text), and
the words kept beside the conversation for the quote check. A purged conversation or pattern is remembered, so the collector
never brings it back when it re-reads that session file.

## What it can't reach

- **The session files themselves.** Claude Code, Codex and other harnesses keep their own transcripts on each machine
  (e.g. `~/.claude/projects/…`). Delete or edit the file there if it must be gone everywhere.
- **Your own backups** of the `data/` folder (snapshots, NAS copies) — they hold the old version until they expire.
- **What already left the machine:** if the curator's AI model read that conversation, it was sent to the provider you chose
  (see [PRIVACY.md](PRIVACY.md)); an agent may also have copied it into a file or a commit.
- **Other records that quote it** — search for the text and amend or purge those too.

If it was a secret: **change it** (rotate the password or key). Removing every copy is good hygiene; a rotated secret is
the only thing that makes a leaked one harmless.
