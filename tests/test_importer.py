from brain import importer
from brain.records import Records


def test_plan_and_apply_idempotent(index, tmp_path):
    items = importer.plan(index, "homelab")
    by = {}
    for it in items:
        by.setdefault(it["type"], []).append(it)
    assert {d["title"] for d in by["decision"]} == {"Old decision about backups", "AI OS direction"}
    ai_os = next(d for d in by["decision"] if d["title"] == "AI OS direction")
    assert ai_os["status"] == "accepted"                        # it MENTIONS "Declined: mem0" — still accepted
    assert ai_os["created"].startswith("2026-12-07") and ai_os["source"] == "homelab:decisions/2026-12-07-ai-os.md"
    assert [l["title"] for l in by["lesson"]] == ["lesson one", "gate reboots on success"]
    assert by["loose_end"][0]["title"] == "delete the key file"
    assert "Brain v1 is being built" in by["state"][0]["body"]
    assert by["fact"] and {f["entity"] for f in by["fact"] if f["source"].startswith("teamhub:shared")} == {"nasbox", "ai"}
    assert any(f["source"] == "homelab:memory/vm-disk-standard.md" for f in by["fact"])   # project memory → fact

    recs = Records(tmp_path / "r.db", tmp_path / "dump")
    first = importer.apply(recs, items)
    assert first["created"]["decision"] == 2 and first["skipped_already_imported"] == 0
    again = importer.apply(recs, items)
    assert "decision" not in again["created"] and again["skipped_already_imported"] == len(items) - 1   # all but state
    assert "state" not in again["created"] and again["state"] == "state kept (newer): S-homelab"   # v0.25.4
    d = next(r for r in recs.list(type="decision", limit=10) if r["title"] == "AI OS direction")
    assert d["source"] == "homelab:decisions/2026-12-07-ai-os.md" and d["created"].startswith("2026-12-07")
    assert recs.get(d["id"])["history"][0]["note"].startswith("imported from")


def test_status_heuristics():
    d = importer.decision_from("# Use mem0 — DECLINED\nWe declined it.", "p", "decisions/x.md")
    assert d["status"] == "declined"
    d = importer.decision_from("# Brain system direction\n**SUPERSEDED 2026-12-07**\n## Why\nbecause scale", "p", "decisions/y.md")
    assert d["status"] == "superseded" and d["because"] == "because scale"
    d = importer.decision_from("# Thing\nStatus: declined\n", "p", "decisions/z.md")
    assert d["status"] == "declined"


def test_bullets_and_titles():
    b = importer.bullets("intro\n- **first** item.\n  continues here\n- second\nnot a bullet\n- third", 10)
    assert [(ln, t.splitlines()[0]) for ln, t in b] == [(11, "**first** item."), (13, "second"), (15, "third")]
    assert importer.short_title("**Gate reboots on success** — never chain a reboot test after a script unconditionally") == \
        "Gate reboots on success — never chain a reboot test after a script unconditionally"     # no colon/dash cuts
    assert importer.short_title("MEASURE BEFORE TUNING. Then change one thing at a time.") == "MEASURE BEFORE TUNING."


def test_numbered_bullets_v02410():
    """v0.24.10: numbered open items (`1. ` / `2) `) are bullets too — tvproxy's STATUS lost all six before."""
    b = importer.bullets("## Open\n1. **Next upstream release** — rebaseline\n   when tagged\n2) PIA dedicated IP\n10. Profile race\n"
                         "not a bullet\n- dash still works", 50)
    assert [t for _, t in b] == ["**Next upstream release** — rebaseline\nwhen tagged", "PIA dedicated IP", "Profile race",
                                 "dash still works"]
    assert b[0][0] == 51 and b[2][0] == 54
    assert importer.bullets("2026. was a year\n1.5 is a number") == []     # no space after the marker → not a bullet


def test_apply_never_replaces_a_newer_state(index, tmp_path):
    """v0.25.4: a cutover (or a re-run) must not put STATUS.md's old RESUME HERE over a live, newer S-<project>."""
    items = [it for it in importer.plan(index, "homelab") if it["type"] == "state"]
    assert items and items[0]["created"]
    recs = Records(tmp_path / "r.db", tmp_path / "dump")
    recs.state("homelab", "live note written today")              # newer than the fixture's STATUS.md
    out = importer.apply(recs, items)
    assert recs.get("S-homelab")["body"] == "live note written today" and "state" not in out["created"]
    assert out["state"] == "state kept (newer): S-homelab"
    old = [{**items[0], "created": "2999-01-01T00:00:00"}]          # STATUS.md newer than the state → imported
    assert importer.apply(recs, old)["created"]["state"] == 1
    assert "Brain v1 is being built" in recs.get("S-homelab")["body"]
    fresh = Records(tmp_path / "f.db", tmp_path / "dump2")          # no state yet → imported
    assert importer.apply(fresh, items)["created"]["state"] == 1
