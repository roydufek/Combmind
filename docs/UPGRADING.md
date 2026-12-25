# Upgrading Combmind

**For the agent doing an upgrade:** read the sections for every version between the running one (console → Health, or
`GET /healthz`) and the new one, oldest first. Do each **Prepare** step before you pull the new image, then pull and restart
(`docker compose pull && docker compose up -d`), then do each **After** step. Tell the owner what you did in plain words.

**Safety net (since v0.26.4):** when a new version starts for the first time it copies the records, the console data and the
conversation archive to `data/backups/before-<version>-<time>/` before anything opens them (the last 3 are kept; the
archive copy needs about as much free disk as the archive itself). To roll back: stop Combmind, copy those files back over
`data/records.db`, `data/console.db` and `data/archive/archive.db`, start the previous image. Nightly backups are in
`data/backups/<date>/` as before.

---

## v0.31.0 (2026-12)

**Prepare:** nothing.

**After** — Needs you cards explain themselves (docs/ui-brand.md → Decision cards):
- Each card asks ONE plain question ("Did you decide this?", "These two say the same thing. Keep one?", "Keep this as a
  note?"), shows the records in full (two side by side), the owner's actual words from the conversation with a link to
  that spot, what changed since, and buttons that say what will happen.
- New answers: "Yes, but it's changed since…" (stays decided, with a note of what's different), "Keep the other one" for a
  pair, and "Keep it as a note" now saves a real record (it used to only close the question).
- The curator's recommendations follow the same rules (answer only the card's question; quote words, never a bare
  `[201]`). Existing recommendations are recomputed on the next curator run — until then the cards show none.

## v0.30.1 (2026-12)

**Prepare:** nothing. **After** (from the first fresh-install test):
- A project folder with only a `CLAUDE.md` is read now (before: only `AGENTS.md` / `STATUS.md`); Health → mirror names the
  folders it skipped and why.
- The first `brief` for a project with no records yet tells the agent to record under that name (it creates the project),
  instead of a dead end.
- The console opens on Needs you; the chat viewer opens on a tab that has conversations; small fixes (Health's wording for
  a curator that is off, a stray "null" on the Inventory page). INSTALL.md: how to get the compose file, `TZ`, edit the
  compose file not `.env`, uv on the PATH, the full Claude Code command, what the meaning-search count shows.

## v0.30.0 (2026-12) — the first public release

**Prepare:** if your install relied on the one folder that used to be excluded from indexing by a hard-coded rule (a
project's `app/docs/discussions`), add it to `BRAIN_EXCLUDE_PATHS` in your compose file BEFORE upgrading — the rule is now
this setting (comma-separated paths relative to your projects folder, e.g. `BRAIN_EXCLUDE_PATHS=myproject/app/docs/discussions`).

**After**
- **Secrets in config-file form** (`client-key Ab3…`, `password hunter2…`) are now filtered out of conversations as they are
  collected, like `key=value` ones always were.
- **Reports from delegated sub-tasks** (T3's "Delegated task … [completed]") no longer count as the owner's words — they show
  as "Another agent (relayed)", like other relayed messages; existing ones are marked on the first start.
- **Purge** (`python -m brain.purge`, [PURGE.md](PURGE.md)): remove a record, text in a conversation or a whole
  conversation for good; purged text stays purged when the conversation is collected again.
- New guides: [RESTORE.md](RESTORE.md) and [PURGE.md](PURGE.md). Licence: MIT. Images for amd64 and arm64 at
  `ghcr.io/roydufek/combmind`.

## v0.29.0 (2026-12)

**Prepare:** nothing.

**After** — the Combmind look (D-0415, D-0417; docs/ui-brand.md):
- The console, the chat viewer, sign-in and setup say **Combmind** and show the **Seven Cells** logo; the accent is honey
  amber. Everything internal stays "brain" (package, `BRAIN_*` settings, container and MCP server name, tool names).
- **Installable app (PWA):** open the console in a browser and use "Install app" / "Add to Home Screen" — Combmind gets its
  own window and icon. The manifest and icons are public; nothing is cached for offline use.
- A browser may keep showing the old tab icon for a while (icon cache); a hard reload fixes it.

## v0.28.4 (2026-12)

**Prepare:** nothing. **After:** an approval given in the console (signed in) is never searched for in the conversations
again — its quote status shows "signed in the console", and it no longer comes back as an approval to confirm a day later.

## v0.28.3 (2026-12)

**Prepare:** nothing.

**After**
- A quote's parts count in **any order** as long as all of them are in one owner message (D-0471); parts from different
  messages still never count. The gardener's next run confirms the approvals this affects.
- When a quote isn't found, the record reply lists where each part is; if every part is the owner's words but from
  different messages, it tells the agent to split the record.

## v0.28.2 (2026-12)

**Prepare:** nothing.

**After** — Needs you tuned after a few days of heavy use (79 items, two thirds noise or collector bugs):
- **Messages the owner sends while an agent is working** (queued / mid-turn) are collected now. From the first run of this
  version on they are ordinary messages in the conversation; earlier ones are kept beside the conversations, for the quote
  check only (adding them in would renumber the messages records cite). The first collect after the upgrade reads them from
  every session file once (seconds).
- **Picked answers** in the harness's newer wording ("Your questions have been answered: …") count as the owner's words.
- **Messages another agent sent** (T3's relay, "[T3 Code: the agent in T3 thread …]") are no longer the owner's words: they
  are kind `relay` — shown as "Another agent (relayed)", read by the curator as such, never verifying a quote, never
  embedded. Existing ones are marked on the first start.
- **Tags:** the curator only ever considers the owner's machines (inventory names and their aliases) and settles them
  itself. Open tag fixes close on the next curator run: free tags as "not one of your machines"; machine names tagged with
  the current name, unless the curator's second look said the record isn't about it.
- **Brief budget** 32 → 48 KB (~12k tokens, D-0469); trims for briefs now under it close on the next curator run.
- A quote must still come from one owner message (D-0469).

## v0.28.0 (2026-12)

**Prepare:** nothing.

**After** — Combmind clears most of "Needs you" by itself:
- **The curator's tidy pass** runs at the end of every curator run, with what's left of the day's cap: fixes whose records
  changed meanwhile close themselves; a curator question that a record already answers — or that the owner answered or
  dropped later in the same conversation — is closed with what settled it; every other card gets a recommendation and one
  plain sentence why. The console shows it on the card and offers **Apply recommendations** (one confirm, all answered).
- **Tags:** when the curator judges that a record's title is about one of your machines (the inventory) or a name the
  project already uses as a tag, it tags it — only a name new to that project is asked. Accepting a tag for a project also
  applies the same tag's other open suggestions in that project.
- **Quotes:** an `owner_quote` shorter than 3 words ("Agreed", "yes") is refused with what to do instead; the option the
  owner picked in an agent's multiple-choice question (Claude Code's question tool) counts as their words — the collector
  now keeps those answers in full (new conversations only); a quote that isn't found tells the agent at once how to fix it.
- **Agents fix stale records as they work** (MCP instructions, rule 4): facts, lessons and finished loose ends directly;
  decisions, rules and preferences only as a new proposed record. With attention "thorough" the session check also asks
  them to point out outdated records.

## v0.27.0 (2026-12)

**Prepare:** nothing.

**After**
- Private projects are now kept out of other projects' briefs, entity cards and `get` (opening one of a private project's
  records by id needs `include_private=true`, like its conversations). PRIVACY.md says plainly what "private" does and
  doesn't do.
- Every record hit carries its quote status (`quote`: verified / not found / not checkable / not checked yet); a quote that
  isn't found is re-checked right away after reading this machine's newest conversations. The gardener fills in the status
  for older records on its next nightly run.
- The daily cap now counts tokens sent AND received.
- `admin` no longer runs jobs — use `jobs` (it needs "Run jobs", and a curator run needs the owner's words).

## v0.26.x (2026-12)

**Prepare**
- *Only for an install from before v0.5 that still has a machine pushing projects into the original mirror root
  (`data/sources`):* set `BRAIN_LEGACY_MIRROR_HOST=<that machine's connection name>` in the compose file. Without it that
  machine's next push lands in its own root (`data/sources-<name>`), and the old root goes stale.
- *Only if you used a file-era "hub" project:* `BRAIN_HUB_PROJECT` no longer has a default — set it to the hub's folder name.
- *Only if you describe screenshots with a local vision model:* `brain.archive_images describe` now defaults to
  `http://localhost:11434` and `qwen2.5vl:7b` — set `BRAIN_OLLAMA_URL` / `BRAIN_VISION_MODEL` if yours differ.
- *Only if you build your own image on Forgejo and the CI runner reaches Forgejo by an internal name:* add a repository
  variable `REGISTRY` = the registry's public host (the workflow names the image `<REGISTRY>/<owner>/<repo>`).

**After**
- Console → Connections → **Change access**: give "Run jobs" to the agents that may start or stop the curator (each AI
  run still needs the owner's words). Nothing has it by default.
- New MCP tools every agent sees: `jobs`, `cutover`, `work`, `move` (records to another project — needs the owner's words). The cutover skill is served at `<brain>/skills/cutover.md`.
- The brief now lists rules and preferences as compact lines grouped by project (same words, smaller) — agents need
  nothing.
- The curator's budget is now a **daily cap** shared by every run that day (the nightly one and any you start), default
  1M tokens; the history catch-up default is 100 records a night. Settings you already saved are kept. Settings → AI
  model shows what was used today and suggests a cap from the last week.
- Needs you may show **Big briefs** the morning after the gardener's next run — "Fine as is" if the size is right for that
  project, or accept the curator's suggested trims.
