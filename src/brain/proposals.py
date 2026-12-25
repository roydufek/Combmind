"""The curator's proposed fixes (v0.25.2, brain D-0226) — judgment calls the brain must NOT make by itself: a tag whose name
is ambiguous in that project ("Phoenix" the web framework vs the phoenix server), two records that say the same thing, two facts that
contradict each other. The nightly curator drafts them; the owner accepts or declines each in the console (Needs you).

Stored in /data/proposals.json. A declined proposal keeps its signature, so the same fix is never proposed again; an
accepted one is applied as the owner's change (actor console:<user>, the proposal's reason in the history).
"""
from __future__ import annotations

import datetime as dt
import json
import threading
from pathlib import Path

KINDS = ("tag", "duplicate", "contradiction", "shorten", "retire")   # v0.26.2: shorten/retire a rule (big briefs)
MAX_OPEN = 60                      # never a wall: new proposals wait while this many are open
KEEP_CLOSED = 2000                 # closed ones are kept (signatures stop re-proposals), oldest dropped beyond this


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


class Proposals:
    def __init__(self, data: Path):
        self.file = Path(data) / "proposals.json"
        self._lock = threading.Lock()

    # ── storage ────────────────────────────────────────────────────────────────────────────────────────────
    def _load(self) -> dict:
        try:
            return json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"n": 0, "items": []}

    def _write(self, d: dict):
        closed = [i for i in d["items"] if i["status"] != "open"]
        if len(closed) > KEEP_CLOSED:
            drop = {i["id"] for i in sorted(closed, key=lambda i: i.get("decided") or "")[:len(closed) - KEEP_CLOSED]}
            d["items"] = [i for i in d["items"] if i["id"] not in drop]
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
        tmp.replace(self.file)

    @staticmethod
    def signature(kind: str, targets: list[str], payload: dict) -> str:
        if kind == "tag":
            return f"tag:{targets[0]}:{','.join(sorted(payload.get('add', [])))}"
        if kind in ("shorten", "retire"):
            return f"{kind}:{targets[0]}"
        return f"{kind}:{','.join(sorted(targets))}"

    # ── the curator's side ─────────────────────────────────────────────────────────────────────────────────
    def known(self) -> set[str]:
        """Signatures already proposed (open, accepted or declined) — never propose them again."""
        return {i["sig"] for i in self._load()["items"]}

    def room(self) -> int:
        return max(0, MAX_OPEN - len(self.open()))

    def add(self, kind: str, project: str, targets: list[str], payload: dict, title: str, change: str, why: str,
            by: str = "curator") -> dict | None:
        if kind not in KINDS or not targets:
            return None
        sig = self.signature(kind, targets, payload)
        with self._lock:
            d = self._load()
            if any(i["sig"] == sig for i in d["items"]) or sum(i["status"] == "open" for i in d["items"]) >= MAX_OPEN:
                return None
            d["n"] += 1
            item = {"id": f"fix-{d['n']}", "kind_of_fix": kind, "project": project, "targets": targets, "payload": payload,
                    "title": title.strip()[:200], "change": change.strip()[:400], "why": why.strip()[:400], "sig": sig,
                    "status": "open", "since": _now(), "proposed_by": by}
            d["items"].append(item)
            self._write(d)
            return item

    # ── the owner's side (console → Needs you) ─────────────────────────────────────────────────────────────
    def open(self) -> list[dict]:
        return [{"id": i["id"], "project": i["project"], "type": i["kind_of_fix"], "title": i["title"],
                 "change": i["change"], "why": i["why"], "since": i["since"], "targets": i["targets"]}
                for i in self._load()["items"] if i["status"] == "open"]

    def _close(self, rid: str, status: str, actor: str, result: str = "") -> dict:
        with self._lock:
            d = self._load()
            item = next((i for i in d["items"] if i["id"] == rid), None)
            if item is None or item["status"] != "open":
                from .records import RecordError
                raise RecordError(f"no open proposal {rid}")
            item.update({"status": status, "decided": _now(), "by": actor, **({"result": result} if result else {})})
            self._write(d)
            return item

    def close_moot(self, rid: str, why: str) -> dict:
        """v0.28.0 (D-0416): the records changed meanwhile — nothing left to decide (the curator's tidy pass)."""
        return self._close(rid, "moot", "curator", why)

    def decline(self, rid: str, actor: str) -> dict:
        return self._close(rid, "declined", actor)

    def accept(self, rid: str, recs, actor: str, swap: bool = False) -> dict:
        """Apply the fix as the owner's change. A target that changed meanwhile (superseded, retired) makes it a no-op that
        says so — never a surprise edit."""
        from .records import RecordError
        item = next((i for i in self._load()["items"] if i["id"] == rid and i["status"] == "open"), None)
        if item is None:
            raise RecordError(f"no open proposal {rid}")
        kind, t, p = item["kind_of_fix"], item["targets"], item["payload"]
        reason = f"accepted fix {rid}: {item['why'] or item['change']}"[:300]
        if kind == "tag":
            r = recs.get(t[0])
            if not r or r["status"] in ("superseded", "retired"):
                return self._close(rid, "accepted", actor, "target no longer live — nothing changed")
            add = [x for x in p.get("add", []) if x not in [y.strip() for y in (r["entity"] or "").split(",")]]
            if add:
                recs.amend(t[0], reason, entity=", ".join([e for e in [r["entity"]] if e] + add), actor=actor)
            out = self._close(rid, "accepted", actor, f"tagged {t[0]}: {', '.join(add) or 'already there'}")
            # v0.28.0 (D-0416): the owner said this name means that thing in this project — its other open uses follow
            names = set(p.get("add", []))
            same = [i["id"] for i in self._load()["items"] if i["status"] == "open" and i["kind_of_fix"] == "tag"
                    and i["project"] == item["project"] and set(i["payload"].get("add", [])) <= names]
            out["also_tagged"] = []
            for other in same:
                try:
                    self.accept(other, recs, f"{actor} (follows {rid})")
                    out["also_tagged"].append(other)
                except RecordError:
                    pass
            return out
        if kind in ("shorten", "retire"):
            r = recs.get(t[0])
            if not r or r["status"] not in ("active", "proposed"):
                return self._close(rid, "accepted", actor, "target no longer live — nothing changed")
            if kind == "retire":
                recs.resolve(t[0], "retire", actor=actor)
                return self._close(rid, "accepted", actor, f"{t[0]} retired")
            recs.amend(t[0], reason, title=p.get("title") or "", body=p.get("text") or "", actor=actor)
            return self._close(rid, "accepted", actor, f"{t[0]} shortened")
        keep, drop = p.get("keep"), p.get("drop")
        if swap:                                               # v0.31.0: the owner keeps the other one
            keep, drop = drop, keep
        rk, rd = recs.get(keep or ""), recs.get(drop or "")
        if not rk or not rd or rd["status"] in ("superseded", "retired", "resolved", "declined"):
            return self._close(rid, "accepted", actor, "records changed meanwhile — nothing changed")
        if rd["type"] in ("rule", "preference"):
            recs.resolve(drop, "retire", actor=actor)
        elif rd["type"] in ("loose_end", "message"):
            recs.resolve(drop, f"merged into {keep} ({reason})", actor=actor)
        else:
            recs.resolve(drop, "supersede", superseded_by=keep, actor=actor)
        return self._close(rid, "accepted", actor, f"{drop} → {keep}")
