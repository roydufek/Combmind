"""Entities — the things a project's work is ABOUT: boxes, VMs, devices, services (v0.13.0, brain D-0063).

Design (brain docs/design-principles.md):
- The owner's INVENTORY file (any `kind: inventory` file in the mirror, e.g. a fleet-inventory.yaml) is the entity list:
  each top-level section (`boxes:`, `ups:` …) maps a name to its card (kind, role, access, runs_on, vms, docs, aliases …).
  No inventory? The names already used as record tags are the entity list.
- Records point at entities with TAGS (`entity`, a comma list). A tag is a link to the card, not more content.
- The brief carries a MAP: one line per entity (recognition), `entity(name)` gives the card (recall).
- Writing a record checks its tags: an unknown tag is flagged (typo?), an entity the text names but doesn't tag is suggested.
  Suggestions only — names like `edge` or `media` are also ordinary words, so nothing is tagged silently.

    python -m brain.entities suggest [--apply]    catch-up: tag suggestions for existing records (dry run by default)
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import re
from pathlib import Path

MAP_MAX = 60                 # lines in a brief's map
HOOK_ROLE = 90               # role characters in a map line
MIN_MENTION = 3              # shorter names (e.g. `ai`) are never SUGGESTED from text — tag them explicitly
COMMON_WORDS = {"relay", "arc", "edge", "admin", "apps", "media", "nas", "gateway", "traveler", "daily", "driver", "gamer", "spare",
                "labels", "dev", "llm", "tools", "router", "switch", "server", "desktop", "laptop", "phone", "backup",
                "storage", "web", "mail", "home", "office", "garage", "kitchen", "test", "staging", "prod", "main"}


def split_tags(s: str | None) -> list[str]:
    out = []
    for p in re.split(r"[,;]", s or ""):
        p = p.strip().lower()
        if p and p not in out:
            out.append(p)
    return out


def norm_tags(s: str | None) -> str:
    return ", ".join(split_tags(s))


def _parse(text: str) -> dict[str, dict]:
    """Inventory text → {name: card}. YAML first; a file that doesn't parse falls back to the `  name: {` lines."""
    items: dict[str, dict] = {}
    try:
        import yaml
        data = yaml.safe_load(text) or {}
        for section, entries in (data.items() if isinstance(data, dict) else []):
            if not isinstance(entries, dict):
                continue
            for name, card in entries.items():
                if isinstance(card, dict):
                    key = str(name).lower()
                    if key in items:                      # e.g. `ups: {atlas: …}` next to `boxes: {atlas: …}` → atlas-ups
                        key = f"{key}-{str(section).lower()}"
                    items[key] = {"section": section, **{str(k): v for k, v in card.items()}}
        if items:
            return items
    except Exception:
        pass
    for m in re.finditer(r"^\s{2}([A-Za-z0-9][A-Za-z0-9._-]*):\s*\{", text, re.M):
        items.setdefault(m.group(1).lower(), {"section": "?"})
    return items


@functools.lru_cache(maxsize=8192)
def _word(name: str) -> "re.Pattern":
    """v0.26.0: a name as a whole word, compiled once (~620 names recompiled per title made a pass over 1,600 records 45 s)."""
    return re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])")


class Entities:
    def __init__(self, items: dict[str, dict], tags: set[str] | None = None, source: str = ""):
        self.items, self.source = items, source
        self.aliases: dict[str, str] = {}
        for name, card in items.items():
            al = card.get("aliases") or []
            for a in (al if isinstance(al, list) else [al]):
                if str(a).strip():
                    self.aliases[str(a).strip().lower()] = name
        self.tags = set(tags or set())

    @classmethod
    def load(cls, idx, recs=None) -> "Entities":
        items, source = {}, ""
        inv = inventory_file(idx)
        if inv:
            items, source = _parse(idx.read(inv[0])), f"{inv[1]}:{inv[3]}"
        return cls(items, recs.entity_tags() if recs is not None else set(), source)

    @property
    def known(self) -> set[str]:
        return set(self.items) | set(self.aliases) | self.tags

    def canonical(self, name: str) -> str:
        n = name.strip().lower()
        return self.aliases.get(n, n)

    def tagged(self, recs, name: str, limit: int = 50, **kw) -> list[dict]:
        """v0.28.1: records tagged with the entity OR one of its aliases, newest first. A renamed box keeps its old name as
        an alias, and the records written before the rename keep the old tag (oldbox → dev, 2026-12-19)."""
        names = [name] + sorted(a for a, n in self.aliases.items() if n == name and a != name)
        if len(names) == 1:
            return recs.list(entity=name, limit=limit, **kw)
        seen: dict[str, dict] = {}
        for n in names:
            for r in recs.list(entity=n, limit=limit, **kw):
                seen.setdefault(r["id"], r)
        return sorted(seen.values(), key=lambda r: r.get("updated") or "", reverse=True)[:limit]

    def related(self, name: str) -> dict:
        """runs_on (`host/vmid` → host) and what this one hosts (its `vms` + everything that runs_on it)."""
        card = self.items.get(name) or {}
        out = {}
        ro = card.get("runs_on")
        if ro:
            out["runs_on"] = str(ro)
        hosts = set()
        vms = card.get("vms")
        if isinstance(vms, dict):
            hosts |= {str(v).split(" ")[0].lower() for v in vms.values() if v}
        for other, c in self.items.items():
            if other != name and str(c.get("runs_on") or "").split("/")[0].strip().lower() == name:
                hosts.add(other)
        if hosts:
            out["hosts"] = sorted(hosts)
        for k in ("protects", "clients", "usb_to"):
            if card.get(k):
                out[k] = card[k]
        return out

    def hook(self, name: str, tagged: int | None = None) -> str:
        """One map line: name — kind — role — access [— n records]."""
        c = self.items.get(name)
        if not c:
            return f"{name} — (not in the inventory)" + (f" — {tagged} records" if tagged else "")
        role = re.sub(r"\s+", " ", str(c.get("role") or c.get("model") or "")).strip()
        role = role[:HOOK_ROLE] + ("…" if len(role) > HOOK_ROLE else "")
        bits = [name, str(c.get("kind") or c.get("section") or "")]
        st = re.sub(r"\s+", " ", str(c.get("status") or "")).strip()
        if st and not st.lower().startswith("active"):        # v0.22.0: a deleted/retired box must not look live
            bits.append(f"⚠ {st[:60]}")
        if role:
            bits.append(role)
        if c.get("runs_on"):
            bits.append(f"on {c['runs_on']}")
        if c.get("access"):
            bits.append(f"access: {c['access']}")
        if tagged:
            bits.append(f"{tagged} records")
        return " — ".join(b for b in bits if b)

    def mentions(self, text: str, inventory_only: bool = False) -> set[str]:
        """Entities a text names (whole words; aliases always; short or common-word names never) → canonical names. A match
        inside a longer one loses: "Sam's buildbox" (an alias of sam-buildbox) is not also `buildbox`. inventory_only (v0.25.0):
        only the owner's inventory names + aliases — not free tags other records use (those can be ambiguous: "hub")."""
        t = (text or "").lower()
        hits = []                                     # (start, end, canonical)
        cache = self.__dict__.setdefault("_names", {})                 # v0.26.3: the name list once, not per title
        if inventory_only not in cache:
            cache[inventory_only] = [n for n in list(self.items) + ([] if inventory_only else sorted(self.tags))
                                     if len(n) >= MIN_MENTION and n not in COMMON_WORDS]
        for name in cache[inventory_only]:
            if name not in t:                                                      # v0.26.0: substring first —
                continue                                                           # the regex only where it can match
            hits += [(m.start(), m.end(), name) for m in _word(name).finditer(t)]
        for alias, name in self.aliases.items():
            if alias in t:
                hits += [(m.start(), m.end(), name) for m in _word(alias).finditer(t)]
        return {c for s, e, c in hits
                if not any(s2 <= s and e <= e2 and (e2 - s2) > (e - s) for s2, e2, _ in hits)}

    def autotags(self, title: str, entity: str = "", project: str = "", allowed: set[str] | None = None) -> list[str]:
        """v0.25.0 (brain D-0226): the tags that are SAFE to add without asking — inventory entities (or their aliases) the
        TITLE names as a whole word, minus what the record already has and its own project. Deterministic and additive; the
        ambiguous kind (free tags, short or common words) stays a suggestion. `allowed` (see safe_for) narrows it further:
        a name a project has never used as a tag may mean something else there ("Phoenix" the web framework vs the phoenix server)."""
        have = {self.canonical(t) for t in split_tags(entity)}
        out = self.mentions(title, inventory_only=True) - have - {(project or "").lower()}
        return sorted(out if allowed is None else out & allowed)

    def safe_for(self, recs, project: str) -> set[str] | None:
        """v0.25.0: which inventory names are safe to auto-tag in `project`: all of them in the project that owns the
        inventory (BRAIN_FLEET_PROJECT, or the inventory file's own project); elsewhere only names that project already
        uses as tags (its own records said "this is that box"). The dry run on real data (12-18) showed why: a model name (an
        image model) in a marketing lesson, "Ollama" (the software) in a design decision."""
        fleet = os.environ.get("BRAIN_FLEET_PROJECT", "").strip() or (self.source.split(":", 1)[0] if self.source else "")
        if project and project == fleet:
            return None
        used = {self.canonical(t) for t in (recs.entity_counts(project) if recs is not None else {})}
        return used

    def check(self, entity: str, title: str, other_tags: set[str] | None = None, project: str = "") -> dict:
        """For a record being written: tags nobody knows (typo?) and entities its TITLE names without tagging them (the title
        says what a record is about; names in the body are only mentions — the card lists those). Never the record's own
        project (redundant)."""
        tags = split_tags(entity)
        known = set(self.items) | set(self.aliases) | (other_tags if other_tags is not None else self.tags)
        unknown = [t for t in tags if t not in known]
        suggested = sorted(self.mentions(title) - {self.canonical(t) for t in tags} - {project.lower()})
        out = {}
        if unknown:
            out["unknown_tags"] = unknown
        if suggested:
            out["suggested_tags"] = suggested
        if out:
            out["hint"] = ("unknown tag = not in the inventory and used by no other record (typo, or a new entity — add it to "
                           "the inventory); suggested = entities the title names — `amend` the record's entity to add them if "
                           "the record is about them")
        return out


def inventory_file(idx):
    """Which inventory file is the entity list: BRAIN_INVENTORY (`project:path`) if set, else the fleet project's
    (BRAIN_FLEET_PROJECT), else the first one found. → (src, project, kind, rel, mtime) or None."""
    try:
        inv = list(idx.files(kind="inventory"))
    except Exception:
        return None
    if not inv:
        return None
    want = os.environ.get("BRAIN_INVENTORY", "").strip()
    if ":" in want:
        p, rel = want.split(":", 1)
        hit = [f for f in inv if f[1] == p and f[3] == rel]
        if hit:
            return hit[0]
    fleet = os.environ.get("BRAIN_FLEET_PROJECT", "").strip()
    return next((f for f in inv if fleet and f[1] == fleet), inv[0])


def project_map(idx, recs, project: str, fleet_project: str | None = None) -> dict | None:
    """The brief's map: the fleet-owning project gets every inventory entity; any other project the entities its own records
    are tagged with (most-tagged first). One line each; `entity(name)` for the card."""
    ents = Entities.load(idx, recs)
    counts = recs.entity_counts(project) if recs is not None else {}
    fleet = fleet_project if fleet_project is not None else os.environ.get("BRAIN_FLEET_PROJECT", "")
    if project == fleet and ents.items:
        names = list(ents.items)
    else:
        names = [n for n, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    if not names:
        return None
    lines = [ents.hook(n, counts.get(n)) for n in names[:MAP_MAX]]
    return {"note": "what exists (one line each) — `entity(name)` for its card: access, runs on/hosts, records, mentions"
                    + (f"; {len(names) - MAP_MAX} more: `entity` / `search`" if len(names) > MAP_MAX else ""),
            **({"inventory": ents.source} if ents.source else {}), "entities": lines}


# ── catch-up: tag suggestions for existing records ────────────────────────────────────────────────────
TAG_TYPES = ("fact", "lesson", "decision", "rule", "preference", "loose_end", "event")


def suggest(idx, recs) -> list[dict]:
    ents = Entities.load(idx, recs)
    out = []
    for r in recs.list(limit=100000):
        if r["type"] not in TAG_TYPES or r["status"] in ("superseded", "retired", "declined"):
            continue
        add = sorted(ents.mentions(r["title"]) - {ents.canonical(t) for t in split_tags(r["entity"])} - {r["project"].lower()})
        if add:
            out.append({"id": r["id"], "title": r["title"][:100], "has": r["entity"], "add": add})
    return out


def main():
    ap = argparse.ArgumentParser(description="entity tag catch-up")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("suggest")
    s.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    from .index import Index
    from .records import Records
    data = Path(os.environ.get("BRAIN_DATA", "/data"))
    idx = Index(data / "brain.db", data / "sources")
    recs = Records(data / "records.db", data / "dump", os.environ.get("BRAIN_OWNER_NAME", "") or "the owner")
    rows = suggest(idx, recs)
    by_tag: dict[str, int] = {}
    for r in rows:
        for t in r["add"]:
            by_tag[t] = by_tag.get(t, 0) + 1
    print(json.dumps({"records_to_tag": len(rows), "tags_added": by_tag, "sample": rows[:15]}, indent=1, ensure_ascii=False))
    if a.apply:
        n = 0
        for r in rows:
            recs.amend(r["id"], "entity tags added by the v0.13.0 catch-up (the text names these entities)",
                       entity=norm_tags(", ".join(split_tags(r["has"]) + r["add"])), actor="entities-catch-up")
            n += 1
        print(f"tagged {n} records")


if __name__ == "__main__":
    main()
