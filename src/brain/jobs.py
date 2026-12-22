"""The brain's own scheduler (v0.16.0, brain decision 0003 / D-0066): the jobs that used to be host cron scripts run INSIDE
the container, so an install is one compose file — no cron, no host scripts, no throwaway containers.

Jobs (each switches itself on only when its input is mounted):
  collect   every BRAIN_COLLECT_SECONDS (600)  — this machine's Claude Code / Codex sessions (/src/claude, /src/codex,
                                                 read-only) → the archive. Only changed files are parsed (size + mtime).
  mirror    every BRAIN_MIRROR_SECONDS (900)   — this machine's projects (/src/projects, read-only) + Claude's memories →
                                                 the mirror root `sources-<host>` (atomic swap; the refresher indexes it).
  backup    nightly at BRAIN_BACKUP_AT (03:30)  — consistent SQLite copies of records/console (keep 14 nights) and the
                                                 archive (Sundays, keep 2) into /data/backups. Replaces the hourly git
                                                 commit of the dump: records keep their own version history.

The container must run as the user who owns those files (compose `user: "${UID}:${GID}"`) — session files are mode 600.
Every run's outcome lands in /data/jobs.json (the console's Health page and, later, the session-start check read it).
"""
from __future__ import annotations

import datetime as dt
import io
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger("brain.jobs")
SRC_CLAUDE, SRC_CODEX, SRC_PROJECTS = Path("/src/claude"), Path("/src/codex"), Path("/src/projects")
KEEP_NIGHTS, KEEP_ARCHIVE = 14, 2
JOB_NAMES = ("mirror", "collect", "backup", "curate", "garden")
LONG_JOBS = {"curate", "garden"}     # v0.24.12: run in their own thread


class Jobs:
    def __init__(self, data: Path, private_source=lambda: set(), host: str | None = None,
                 claude: Path = SRC_CLAUDE, codex: Path = SRC_CODEX, projects: Path = SRC_PROJECTS, curator=None,
                 gardener=None):
        self.data, self.private_source, self.curator, self.gardener = data, private_source, curator, gardener
        self.host = (host or os.environ.get("BRAIN_HOST", "") or "local").strip()
        self.claude, self.codex, self.projects = claude, codex, projects
        self.slug_root = os.environ.get("BRAIN_PROJECTS_PATH", "")   # the projects folder's REAL path on the host
        self.state_file = data / "jobs.json"
        self._lock = threading.Lock()                 # v0.24.12: guards jobs.json only — each job has its own run lock
        self._run_locks = {n: threading.Lock() for n in JOB_NAMES}
        self.running: dict[str, str] = {}              # name → when it started (ISO), while it runs
        self.started_by: dict[str, str] = {}           # v0.26.0: who asked for the run in progress (console user / connection)
        self.state: dict = self._load()

    # ── state ────────────────────────────────────────────────────────────────────────────────────────
    def _load(self) -> dict:
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self):
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def enabled(self) -> dict[str, bool]:
        return {"collect": self.claude.is_dir() or self.codex.is_dir(),
                "mirror": self.projects.is_dir(),
                "backup": True,
                "curate": self.curator is not None and self.curator.enabled(),
                "garden": self.gardener is not None}

    def status(self) -> dict:
        on = self.enabled()
        out = {}
        for name in on:
            out[name] = {"enabled": on[name], **self.state.get(name, {})}
            if name in self.running:                   # v0.24.12: the console shows "running since …" (+ live progress)
                out[name]["running_since"] = self.running[name]
                if self.started_by.get(name):
                    out[name]["started_by"] = self.started_by[name]
                live = getattr(self.curator, "live", None) if name == "curate" else None
                if live:
                    out[name]["progress"] = dict(live)
        return out

    def run(self, name: str) -> dict:
        """Run one job now (in this thread), record its outcome. Never raises (a failed run is recorded, the scheduler
        carries on). v0.24.12: one lock PER JOB — a long curator run no longer holds up collect/mirror; the same job
        twice at once is refused (returns its state with `already_running`)."""
        fn = {"collect": self.collect, "mirror": self.mirror, "backup": self.backup, "curate": self.curate,
              "garden": self.garden}[name]
        lock = self._run_locks[name]
        if not lock.acquire(blocking=False):
            return {**self.state.get(name, {}), "already_running": self.running.get(name, "")}
        try:
            self.running[name] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
            t0 = time.time()
            try:
                result, ok = fn(), True
            except Exception as e:                                   # noqa: BLE001 — recorded, shown on Health
                log.exception("job %s failed", name)
                result, ok = f"{type(e).__name__}: {e}", False
            with self._lock:
                prev = self.state.get(name, {})
                self.state[name] = {"last_run": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                                    "seconds": round(time.time() - t0, 1), "ok": ok, "result": result,
                                    "last_ok": dt.datetime.now().astimezone().isoformat(timespec="seconds") if ok
                                    else prev.get("last_ok", ""),
                                    **({"started_by": self.started_by[name]} if self.started_by.get(name) else {})}
                self._save()
                return self.state[name]
        finally:
            self.running.pop(name, None)
            self.started_by.pop(name, None)
            lock.release()

    def start(self, name: str, by: str = "") -> dict:
        """v0.24.12: run a job in the background and return at once (the console's Run now; the scheduler for the long
        jobs). {"started": iso} or {"already_running": iso}. v0.26.0: `by` = who asked (shown while it runs)."""
        if name in self.running:
            return {"already_running": self.running[name]}
        if by:
            self.started_by[name] = by
        threading.Thread(target=self._run_logged, args=(name,), daemon=True, name=f"brain-job-{name}").start()
        for _ in range(20):                            # wait briefly so the reply can say when it started
            if name in self.running:
                break
            time.sleep(0.05)
        return {"started": self.running.get(name) or dt.datetime.now().astimezone().isoformat(timespec="seconds")}

    def stop(self, name: str) -> dict:
        """v0.24.12: ask a running job to stop gracefully. Only the curator can (it saves what it has read and stops at
        its next model call); the other jobs are quick. {"stopping": True} / {"error": …}."""
        if name not in self.running:
            return {"error": f"{name} isn't running"}
        if name != "curate" or not self.curator or not self.curator.request_stop():
            return {"error": f"{name} can't be stopped — it finishes on its own"}
        return {"stopping": True}

    def _run_logged(self, name: str):
        r = self.run(name)
        if "already_running" not in r:
            log.info("job %s: %s (%ss)", name, r.get("result"), r.get("seconds"))

    # ── jobs ─────────────────────────────────────────────────────────────────────────────────────────
    def collect(self) -> str:
        from . import archive
        con = archive.db(self.data)
        try:
            already = archive.known(con, self.host)
            n = m = 0
            changed_claude = []
            since = archive.queued_since(con)                       # v0.28.2: mid-turn owner messages from now on
            if archive.meta_get(con, "extra_backfill") != "1" and self.claude.is_dir():
                extra = archive.backfill_extra(con, {"claude": self.claude}, self.host)
                archive.meta_set(con, "extra_backfill", "1")
                log.info("collect: %s earlier mid-turn messages and picked answers kept for the quote check", extra)
            for th, f, size, mtime in archive.changed_threads({"claude": self.claude, "codex": self.codex}, self.host,
                                                              already, since):
                if f.startswith("claude:"):
                    changed_claude.append(Path(f[len("claude:"):]))
                con.execute("BEGIN")
                try:
                    archive.store(con, th, f, size, mtime)
                    con.commit()
                except BaseException:
                    con.rollback()
                    raise
                n += 1
                m += len(th["messages"])
        finally:
            con.close()
        return f"{n} changed threads ({m} messages); {self._images(changed_claude)}"

    def _images(self, changed: list) -> str:
        """v0.17.3: screenshots in this machine's Claude sessions (the brain host's were never collected before) — once over
        every session (catch-up), then only the sessions that changed."""
        import tempfile
        from . import archive_images
        if not self.claude.is_dir():
            return "no screenshots (Claude folder not mounted)"
        full = not self.state.get("images_catchup_done")
        files = None if full else changed
        if files == []:
            return "no new screenshots"
        with tempfile.TemporaryFile() as f:
            sent, refs = archive_images.build_tar(self.claude, archive_images.known_shas(self.data), f, files)
            f.seek(0)
            if refs:
                archive_images.receive(f, self.data)
        if full:
            self.state["images_catchup_done"] = True
        return f"{sent} new screenshots ({refs} refs){' — catch-up over every session' if full else ''}"

    def mirror(self) -> str:
        from .corpus import CorpusConfig
        from .mirror import build_tar
        from .receive import receive
        cfg = CorpusConfig(self.projects, self.claude, os.environ.get("BRAIN_HUB_PROJECT", ""),
                           set(self.private_source()), slug_root=self.slug_root)
        buf = io.BytesIO()
        man = build_tar(cfg, buf)
        buf.seek(0)
        n = receive(buf, self.data, self.host)
        from .corpus import skipped_folders
        skip = skipped_folders(cfg)
        note = (f"; not read: {', '.join(skip[:6])}{' …' if len(skip) > 6 else ''} (a project needs an AGENTS.md, CLAUDE.md or "
                "STATUS.md)") if skip else ""
        return f"{n} files ({len(man['files'])} found){note}"

    def curate(self) -> str:
        r = self.curator.run()
        if r.get("skipped"):
            return r["skipped"]                                # (no AI set / another run in progress)
        u = r["usage"]
        return (f"recorded {len(r['recorded'])}, asked {len(r['questions'])}"
                + (f", gave {r['enriched']} records their questions ({r['enrich_left']} to go)" if "enriched" in r else "")
                + (f", history catch-up read {r['backfill_read']} summaries → {len(r['backfill_recorded'])} records"
                   + (f" ({r['backfill_left']} summaries to go)" if r.get("backfill_left") else "")
                   if r.get("backfill_read") else "")
                + (f", history catch-up {r['backfill_note']}" if r.get("backfill_note") else "")
                + f"; {u['input_tokens']:,} tokens in / {u['output_tokens']:,} out" + (f" — {r['note']}" if r["note"] else ""))

    def garden(self) -> str:
        c = self.gardener()["counts"]
        return ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in c.items()) or "all tidy"

    def backup(self, today: dt.date | None = None) -> str:
        today = today or dt.date.today()
        root = self.data / "backups"
        night = root / today.isoformat()
        night.mkdir(parents=True, exist_ok=True)
        done = []
        for name in ("records.db", "console.db"):
            if (self.data / name).is_file():
                _sqlite_copy(self.data / name, night / name)
                done.append(name)
        if today.weekday() == 6 and (self.data / "archive" / "archive.db").is_file():     # Sunday
            _sqlite_copy(self.data / "archive" / "archive.db", night / "archive.db")
            done.append("archive.db")
        # keep: the newest KEEP_NIGHTS nights; archive copies only in the newest KEEP_ARCHIVE nights that have one
        nights = sorted((p for p in root.iterdir() if p.is_dir() and _is_date(p.name)), reverse=True)
        for p in nights[KEEP_NIGHTS:]:
            shutil.rmtree(p, ignore_errors=True)
        with_archive = [p for p in nights[:KEEP_NIGHTS] if (p / "archive.db").is_file()]
        for p in with_archive[KEEP_ARCHIVE:]:
            (p / "archive.db").unlink(missing_ok=True)
        return f"{today.isoformat()}: {', '.join(done) or 'nothing'}"

    # ── scheduler ────────────────────────────────────────────────────────────────────────────────────
    def due(self, name: str, now: float) -> bool:
        last = self.state.get(name, {}).get("last_run", "")
        if name == "curate" and not last:
            # v0.20.5: switching the curator on doesn't start a run that minute — it waits for the next scheduled time
            # (Run now is there for an immediate one). Baseline = now.
            self.state["curate"] = {"last_run": dt.datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
                                    "ok": True, "result": "switched on — first run at the next scheduled time"}
            self._save()
            return False
        last_t = dt.datetime.fromisoformat(last).timestamp() if last else 0.0
        if name in ("backup", "curate", "garden"):
            at = (self.curator.settings.get("curate_at") if name == "curate" and self.curator
                  else "04:00" if name == "garden" else os.environ.get("BRAIN_BACKUP_AT", "03:30")) or "03:00"
            hh, mm = (int(x) for x in at.split(":"))
            local = dt.datetime.fromtimestamp(now).astimezone()
            slot = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if local < slot:
                slot -= dt.timedelta(days=1)
            return last_t < slot.timestamp()          # missed while down → runs once on start (catch-up)
        every = float(os.environ.get(f"BRAIN_{name.upper()}_SECONDS", "600" if name == "collect" else "900"))
        return now - last_t >= every

    def loop(self, stop: threading.Event, tick: float = 30.0, first_delay: float = 20.0):
        if stop.wait(first_delay):                    # let the server come up first
            return
        while not stop.is_set():
            on = self.enabled()
            for name in JOB_NAMES:
                if on[name] and name not in self.running and self.due(name, time.time()) and not stop.is_set():
                    if name in LONG_JOBS:                  # v0.24.12: own thread — the quick jobs keep their schedule
                        self.start(name)
                    else:
                        self._run_logged(name)
            stop.wait(tick)


def _is_date(s: str) -> bool:
    try:
        dt.date.fromisoformat(s)
        return True
    except ValueError:
        return False


def _sqlite_copy(src: Path, dst: Path):
    """A consistent copy of a live WAL database (SQLite's online backup), written to a temp name then renamed."""
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    tmp.unlink(missing_ok=True)
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    d = sqlite3.connect(tmp)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    os.replace(tmp, dst)


def start(data: Path, private_source, curator=None, gardener=None) -> Jobs:
    jobs = Jobs(data, private_source, curator=curator, gardener=gardener)
    stop = threading.Event()
    threading.Thread(target=jobs.loop, args=(stop,), daemon=True, name="brain-jobs").start()
    log.info("jobs: host=%s enabled=%s", jobs.host, {k: v for k, v in jobs.enabled().items() if v})
    return jobs
