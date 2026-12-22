"""The session-start check (v0.20.0, brain decision 0003): what an agent should know before it starts, in one quick call —
SILENT when all is well. It rides on top of `brief` (every agent calls that first) and is also served at GET /check for a
harness hook (Claude Code SessionStart).

  broken      something needs fixing: a job failing or stale, the curator not running, ChatGPT disconnected, a collector
              silent for a day, meaning search erroring → "fix it in the console → Health"
  questions   the curator's open questions for THIS project — how many depends on the owner's attention setting
  aging       loose ends untouched for 90+ days in this project (once a month in quiet/normal; always in thorough)

Attention (console → Settings → Session check): quiet = only broken things · normal (default) = plus at most 2 questions ·
thorough = everything, every session.
"""
from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path

ATTENTION = ("quiet", "normal", "thorough")
QUESTION_LIMIT = {"quiet": 0, "normal": 2, "thorough": 50}
AGING_DAYS, AGING_EVERY_DAYS = 90, 30
NUDGE_EVERY_HOURS = 20       # v0.25.1: normal = about once a day, or sooner when something new arrives


def _age_hours(iso: str) -> float | None:
    try:
        return (time.time() - dt.datetime.fromisoformat(iso).timestamp()) / 3600
    except (TypeError, ValueError):
        return None


PAUSE_GRACE_S = 300


def broken(data: Path, settings=None, jobs=None, conns=None, embedder=None) -> list[str]:
    out = []
    if jobs is not None:
        for name, j in jobs.status().items():
            if not j.get("enabled"):
                continue
            if j.get("ok") is False:
                out.append(f"job `{name}` failed ({(j.get('last_run') or '')[:16]}): {str(j.get('result'))[:160]}")
            age = _age_hours(j.get("last_ok", ""))
            if name == "collect" and j.get("last_run") and (age is None or age > 2):
                out.append(f"conversations haven't been collected for {'a while' if age is None else f'{age:.0f} h'}")
    if settings is not None and settings.get("provider") != "off":
        if settings.get("provider") == "chatgpt" and not settings.creds():
            out.append("the curator is set to ChatGPT but ChatGPT isn't connected (Settings → AI model)")
        try:
            runs = json.loads((Path(data) / "curator.json").read_text(encoding="utf-8")).get("runs", [])
        except (OSError, ValueError):
            runs = []
        if runs:
            age = _age_hours(runs[0]["at"])
            if age is not None and age > 30:
                out.append(f"the nightly curator last ran {age / 24:.1f} days ago")
            if (runs[0].get("note") or "").startswith("stopped"):
                out.append(f"the curator's last run {runs[0]['note']}")
            elif "budget" in (runs[0].get("note") or "") and age is not None and age < 30:
                used = (runs[0].get("usage") or {}).get("input_tokens", 0)
                out.append(f"the curator hit its nightly budget last night ({used:,} tokens read) — the rest waits for tonight; "
                           "if this keeps happening, raise it in the console → Settings → AI model")
    if conns is not None:
        for c in conns.list():
            if c.get("kind") == "collector" and c.get("last_used") and time.time() - c["last_used"] > 86400:
                out.append(f"collector `{c['name']}` has been silent for {(time.time() - c['last_used']) / 86400:.1f} days")
    st = (embedder.status or {}) if embedder is not None else {}
    # v0.22.2: the model answers 503 for a few seconds after every start — only a pause that LASTS is broken
    if st.get("last_error") and time.time() - (st.get("paused_since") or 0) > PAUSE_GRACE_S:
        out.append(f"meaning search is paused: {str(st['last_error'])[:160]}")
    from .dupes import _SHARED                    # v0.24.3: records' meaning search failing silently (keyword-only results)
    for dc in list(_SHARED.values()):
        if dc.failures >= 3:
            out.append(f"meaning search over records keeps failing ({dc.failures} in a row: {dc.last_error}) — results "
                       "are keyword-only until it recovers")
    return out


def check(data: Path, recs, project: str, settings=None, jobs=None, conns=None, embedder=None, proposals=None) -> dict:
    data = Path(data)
    attention = (settings.get("attention") if settings is not None else "") or "normal"
    if attention not in ATTENTION:
        attention = "normal"
    out: dict = {}
    b = broken(data, settings, jobs, conns, embedder)
    if b:
        out["broken"] = b
        out["fix"] = "Tell the owner in one line; they fix it in the console → Health / Settings (or an admin agent can)."
    try:                                       # v0.26.6 (T-0081 #1): memories a move left on the old machine
        from .index import memories_left_behind
        lost = memories_left_behind(data, imported=recs.sources()).get(project)
    except Exception:                          # noqa: BLE001 — the check must never break a brief
        lost = None
    if lost:
        out["memories_left_behind"] = {**lost, "note": (
            f"{lost['count']} of this project's agent memories exist only on the machine it moved from, so the brain no "
            "longer reads them (e.g. " + ", ".join(lost["examples"]) + "). Tell the owner once; the fix is to copy that "
            "machine's memory folder for this project to this machine's (cutover skill §2) — the next mirror run picks "
            "them up.")}
    qs = [r for r in recs.list(project=project, type="message", status={"open"}, limit=200)
          if r["title"].startswith("Curator question")]
    limit = QUESTION_LIMIT[attention]
    if qs and limit:
        out["questions"] = [{"id": r["id"], "question": r["title"]} for r in qs[:limit]]
        out["questions_note"] = ("The curator's open questions for this project. Ask the owner only if it fits what they're "
                                 "doing now (one at a time, briefly); record the answer properly, then `resolve` the message."
                                 + (f" {len(qs) - limit} more wait in the console." if len(qs) > limit else ""))
    state_file = data / "check.json"
    try:
        st = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    cutoff = (dt.datetime.now().astimezone() - dt.timedelta(days=AGING_DAYS)).isoformat()
    old = [r for r in recs.list(project=project, type="loose_end", status={"open"}, limit=500) if (r["updated"] or "") < cutoff]
    last_shown = st.get("aging_shown", {}).get(project, 0)
    if old and (attention == "thorough" or time.time() - last_shown > AGING_EVERY_DAYS * 86400):
        out["aging"] = [{"id": r["id"], "title": r["title"], "since": r["updated"][:10]} for r in old[:10]]
        out["aging_note"] = (f"Open for {AGING_DAYS}+ days. Mention them once, briefly: still wanted, done, or drop? "
                             "(shown about once a month)")
        st.setdefault("aging_shown", {})[project] = time.time()
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(st), encoding="utf-8")
        tmp.replace(state_file)
    # v0.25.1 (brain D-0226): ONE global line about the owner's queue — every project's sessions surface it, so items in a
    # project the owner rarely opens don't go stale. quiet = never (console only); normal = about once a day or when
    # something new arrived; thorough = every session.
    if attention != "quiet":
        try:
            from . import queue
            sm = queue.summary(recs, data, project, proposals=proposals)
        except Exception:                                           # noqa: BLE001 — the nudge must never break a brief
            sm = {"total": 0}
        if sm["total"]:
            last = st.get("nudge", {})
            fresh = set(sm["ids"]) - set(last.get("ids", []))
            if attention == "thorough" or fresh or time.time() - last.get("at", 0) > NUDGE_EVERY_HOURS * 3600:
                out["waiting"] = {"total": sm["total"], "this_project": sm["this_project"],
                                  "elsewhere": sm["total"] - sm["this_project"], "where": "console → Needs you"}
                out["waiting_note"] = ("Decisions only the owner can make wait in the brain console (Needs you). Say it in ONE "
                                       "line when you start, e.g. \"3 items wait for you in the brain console → Needs you (1 for "
                                       "this project)\". Don't walk through them unless the owner asks.")
                st["nudge"] = {"at": time.time(), "ids": sm["ids"]}
                tmp = state_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(st), encoding="utf-8")
                tmp.replace(state_file)
    if attention == "thorough":                 # v0.28.0 (D-0416): this owner wants cleanups offered, not just done
        out["upkeep_note"] = ("While you work, point out records that look outdated or duplicated (with their ids) and offer "
                              "to fix them — facts, lessons and finished loose ends you may fix; decisions, rules and "
                              "preferences only with the owner's words.")
        from . import garden
        hk = garden.for_project(data, project)
        if hk:
            out["housekeeping"] = hk
            out["housekeeping_note"] = "The gardener's findings for this project (nothing was changed). Fix what's clearly wrong."
    return {"attention": attention, **out} if out else {}


def as_text(result: dict, project: str) -> str:
    """For a harness hook: short plain text, empty when there's nothing to say."""
    if not result or set(result) == {"attention"}:
        return ""
    lines = [f"brain — session check for {project}:"]
    lines += [f"  ⚠ {b}" for b in result.get("broken", [])]
    if result.get("memories_left_behind"):
        lines.append(f"  ⚠ {result['memories_left_behind']['count']} agent memories were left on the old machine — "
                     "copy them over (cutover skill §2)")
    lines += [f"  ? {q['id']}: {q['question']}" for q in result.get("questions", [])]
    lines += [f"  ⏳ {a['id']}: {a['title']} (since {a['since']})" for a in result.get("aging", [])]
    w = result.get("waiting")
    if w:
        lines.append(f"  ☐ {w['total']} item(s) wait for you in the brain console → Needs you ({w['this_project']} for this project)")
    return "\n".join(lines) if len(lines) > 1 else ""
