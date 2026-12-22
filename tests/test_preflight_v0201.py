"""v0.20.1 — a pre-flight card for a box, and a brief that reads the owner's first request (`about`)."""
from brain import tools
from brain.records import Records


def test_preflight_and_for_task(index, tmp_path):
    recs = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump", "Alex")
    recs.record("lesson", "homelab", "nasbox's CrowdSec bans the office IP after a scan", entity="nasbox")
    recs.record("fact", "homelab", "nasbox runs Traefik 3.6", entity="nasbox")
    recs.record("decision", "homelab", "nasbox keeps a 4 GB swap file", because="memory", entity="nasbox")
    card = tools.entity(index, "nasbox", recs=recs)["preflight"]
    assert card["box"].startswith("nasbox") and any("CrowdSec" in g for g in card["gotchas"])
    assert len(card["last_done"]) == 2 and all("nasbox" in x for x in card["last_done"])
    t = tools.for_task(index, recs, "can you check why nasbox is slow today?", "homelab")
    assert "nasbox" in t["preflight"] and t["relevant"] and t["about"].startswith("can you check")
    assert "preflight" not in tools.for_task(index, recs, "write a poem", "homelab")
