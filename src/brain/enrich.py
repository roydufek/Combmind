"""Write-time enrichment (v0.24.0, brain D-0124, lever 3): for each live record, the AI model writes the everyday questions
it answers — in words a person would actually use, not the record's own. Search indexes them (keyword) and compares a request
with them (meaning), so "did my router reboot?" finds a record titled "Gateway hung after 6.5 days — memory pressure".

The sealed test (brain F-0133) showed the misses tuning can't fix: right records ranked #87–#100 because they were written
from another angle than the question. This is the standard remedy (doc2query). It runs after the nightly curator, on what is
left of the same budget; new or edited records first, then the backlog, a batch at a time. Private projects are skipped
unless the owner allowed the curator to read them; no-embed projects are skipped always. Nothing here changes a record's
meaning: `asks` is derived, kept out of version history and cleared whenever the title or body changes.
"""
from __future__ import annotations

import json
import re

from .dupes import CHECKED, LIVE

BATCH = 20
BODY_CHARS = 500

PROMPT = """For each note below (a team memory: decisions, facts, events, lessons, to-dos), write 3-5 short questions or
phrases a person might type or say later when they need that note — in everyday words, NOT the note's own wording: synonyms,
the plain name of the thing, the symptom someone would notice, how they'd ask casually. No secrets, no invented facts.

Reply with ONLY JSON: {"<id>": ["question 1", "question 2", ...], ...}"""


def _text(r: dict) -> str:
    bits = [r["title"]]
    if r.get("body"):
        bits.append(re.sub(r"\s+", " ", r["body"])[:BODY_CHARS])
    if r.get("entity"):
        bits.append(f"(about: {r['entity']})")
    return " — ".join(bits)


def backlog(recs, skip: set[str], exclude=frozenset()) -> list[dict]:
    """Live records without questions yet, newest first (what was just written matters most)."""
    hidden = lambda p: any(p == x or p.startswith(x + "-") for x in skip)
    with recs._con() as con:
        rows = [dict(r) for r in con.execute(
            f"SELECT * FROM records WHERE (asks IS NULL OR asks = '') AND type IN ({','.join('?' * len(CHECKED))}) "
            f"AND status IN ({','.join('?' * len(LIVE))}) ORDER BY updated DESC", (*sorted(CHECKED), *sorted(LIVE)))]
    return [r for r in rows if not hidden(r["project"]) and r["id"] not in exclude]   # v0.26.0: held by a work item


def parse(reply: str) -> dict[str, list[str]]:
    m = re.search(r"\{.*\}", reply or "", re.S)
    try:
        d = json.loads(m.group(0)) if m else {}
    except ValueError:
        return {}
    return {str(k): [str(q).strip() for q in v if str(q).strip()][:5] for k, v in d.items() if isinstance(v, list)}


def text(batch: list[dict]) -> str:
    return "\n".join(f"[{r['id']}] {_text(r)}" for r in batch)


def apply(recs, batch: list[dict], got: dict[str, list[str]]) -> int:
    """Questions for the records in `batch` only (a reply naming another id is ignored); each question ≤ 200 chars."""
    n = 0
    for r in batch:
        qs = [q[:200] for q in got.get(r["id"], []) if q][:5]
        if qs:
            recs.set_asks(r["id"], " · ".join(qs))
            n += 1
    return n


def run(recs, model, budget: int, skip: set[str], exclude=frozenset()) -> dict:
    """Enrich as many records as `budget` input tokens allow → {"enriched": n, "usage": {...}, "left": backlog size}."""
    todo = backlog(recs, skip, exclude)
    used = {"input_tokens": 0, "output_tokens": 0}
    done = 0
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        body = text(batch)
        if used["input_tokens"] + (len(PROMPT) + len(body)) // 4 > budget:
            break
        reply, usage = model.ask(PROMPT, body)
        for k in used:
            used[k] += int(usage.get(k) or 0) or ((len(PROMPT) + len(body)) // 4 if k == "input_tokens" else 0)
        done += apply(recs, batch, parse(reply))
    return {"enriched": done, "usage": used, "left": len(todo) - done}
