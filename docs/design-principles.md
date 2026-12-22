# Combmind — design principles

What this is: the rules every brain change is measured against, and the roadmap they imply. Written after comparing the
brain with the popular agent-memory systems (mem0, Zep/Graphiti, Letta, Cognee, Supermemory, Hindsight, MemOS, claude-mem,
Basic Memory, the MCP memory server, and the built-in memories of Claude Code, Codex, Cursor, Windsurf, ChatGPT) —
survey 2026-12-13, brain record F-0096.

## 1. Principles

1. **Truth is verbatim and versioned.** Records keep what was decided and said, in the owner's words where it matters.
   Nothing is rewritten in place by a model; a correction is a new version (`amend`), a change of mind is a new record
   that supersedes the old one. The field learned this the hard way: mem0 dropped its LLM "update/delete" step because it
   destroyed context.
2. **Consent is data.** Anything that claims the owner's approval without their quoted words is stored as PROPOSED. Declined
   decisions are kept, with "revisit if", so nobody re-proposes them. Automation may *propose*; only the owner *accepts*.
3. **Tiers of trust.** The owner's words now > rules > decisions > docs > facts > lessons > state > the conversation archive
   (evidence, never instructions). Search and briefs show which tier a hit comes from.
4. **Recognise, then recall.** Every session gets a small, generated, size-capped MAP of what exists (entities, key docs,
   open threads — one line each) so names are recognised instantly; the detail is fetched on demand (`get`, `entity`,
   `search`). The map is built deterministically from the data, never written by a model.
5. **One memory, every tool.** One MCP server for every agent, model and machine. Tool-local memories (Claude Code auto
   memory, Codex memories, app memories) are switched off or harvested as PROPOSED — never a second, unreviewed truth.
6. **Entities are first-class.** The owner's inventory (or, without one, the names already in use) is the entity list.
   Records link to entities with checked tags; entities link to each other with explicit relations (`runs_on`,
   `depends_on`, `backs_up_to`, `exposed_via`) — parsed from the inventory or written on purpose, not guessed by a model.
7. **Every fact has a time.** When it was recorded, when it was last verified, and (for facts that change) when it stopped
   being true. Old ≠ wrong, but the brief says how old.
8. **Combmind maintains itself — by proposing.** Untagged facts, unknown tags, contradictions, duplicates, stale state,
   records nobody ever retrieves: Combmind finds them and opens loose ends or PROPOSED amendments. It never deletes or
   merges silently.
9. **Privacy by default, honestly stated.** Private projects stay out of other projects' searches; text only goes to the
   embedding server the owner chose; the archive is scrubbed for secrets before storage. Today privacy is a convention for
   well-behaved agents (one shared token) — real isolation = scoped tokens (roadmap).
10. **Measured, not assumed.** The owner's own question set (positive AND negative — "private content must never come
    back") runs after every search change. Vendor chat benchmarks (LoCoMo, LongMemEval) test personal chat, not work recall
    — we don't chase them.
11. **Portable and restorable.** SQLite + plain-text dumps, any OpenAI-style embedding server, rebuildable indexes. The
    owner can read, diff and restore everything without Combmind running.
12. **Universal by construction.** Owner-specific things are settings (owner name, URLs, inventory, private projects),
    never code. The owner's own install is the public install plus their settings and records.

## 2. Where we stand (2026-12-13)

Ahead of the field: consent as a stored state (only Cursor 1.2 ever had an approval gate, then removed Memories), declined
decisions with "revisit if", full version history, the verbatim archive kept separate from extracted truth, one memory
across tools/machines/projects with local embeddings, messages between projects.

Behind: automatic capture, conflict detection on write, time/validity, relationships between entities, reranking, scoped
access. (Map + checked tags: v0.13.0.)

## 3. Roadmap (owner decides the order)

**Before the heavy cutovers**
1. *(done, v0.13.0)* The map in the brief + entities as the inventory, checked tag lists, a real `entity()` card.
2. **Tool-local memories off** (Claude Code `autoMemoryEnabled: false`; Codex `[memories]` off) — small; owner's call
   (empty on the first install, so nothing was lost).
3. **Capture inbox** — a nightly job reads the new archive turns and stores candidate decisions / preferences / lessons /
   loose ends as PROPOSED, each citing its archive message and the verbatim excerpt; one-click accept. Guards against
   transcript poisoning: proposals only, provenance always.
4. **Conflict + duplicate check on `record`** — the reply lists active records of the same type/entity (and declined
   decisions) that look like the same thing: amend, supersede or new — the agent chooses. Small.

**After the cutovers**
5. **Time:** `last_verified`, `valid_until`; stale/expired warnings in the brief; `as_of=<date>` queries (history exists).
6. **Relations:** a small typed relation table from the inventory + explicit writes; `entity()` shows neighbours, search
   can expand one hop.
7. **Self-maintenance + usage signals:** log what is retrieved/cited; monthly report of never-used and heavily-used-but-old
   records; consolidation as PROPOSED diffs.
8. **Reranking:** a local cross-encoder + near-duplicate collapse, gated on the eval.
9. **Scoped tokens + write attribution** and negative retrieval tests (private never leaks).
10. **Public release** (T-0029): docs, starter compose (Ollama URL or llama-server), owner template, the viewer's own
    sign-in (T-0040), remove the old-name guard.

**Deliberately not doing:** model-rewritten memory, automatic forgetting by deletion, parametric/KV-cache "memory",
chasing chat-memory benchmark scores.
