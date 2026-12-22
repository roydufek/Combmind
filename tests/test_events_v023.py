"""v0.23.0 — the `event` record type (brain D-0123): something that HAPPENED, dated, tagged with what it happened to."""
import pytest

from brain import tools
from brain.dupes import DupeCheck
from brain.entities import Entities
from brain.records import RecordError, Records

from test_dupes_v021 import bow


@pytest.fixture
def recs(tmp_path):
    return Records(tmp_path / "data" / "records.db", tmp_path / "data" / "dump")


def test_event_needs_its_date_first(recs):
    e = recs.record("event", "homelab", "2026-12-16 01:21 home internet out 5 min; the router did not reboot", entity="edgegw")
    assert e["id"] == "E-0001" and e["status"] == "current"
    with pytest.raises(RecordError, match="date it happened"):
        recs.record("event", "homelab", "the router crashed again", entity="edgegw")
    assert recs.resolve(e["id"], "supersede", superseded_by="E-0002")["status"] == "superseded"


def test_duplicate_check_compares_events_of_the_same_day_only(recs):
    recs.record("event", "homelab", "2026-12-13 08:53 the router crashed and rebooted itself", entity="edgegw")
    dc = DupeCheck(recs, url="http://x/v1", model="m", call=bow)
    assert dc.check("event", "homelab", "2026-12-16 01:21 the router crashed and rebooted itself") == {}   # another day
    same = dc.check("event", "homelab", "2026-12-13 08:53 the router crashed and rebooted itself!")
    assert same["similar"][0]["id"] == "E-0001"


def test_entity_card_and_preflight_show_history(index):
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    old = r.record("event", "homelab", "2026-11-01 nasbox restarted after a kernel update", entity="nasbox")
    new = r.record("event", "homelab", "2026-12-10 nasbox lost its tailnet for 4 minutes", entity="nasbox")
    r.record("fact", "homelab", "nasbox runs Traefik 3.6", entity="nasbox")
    card = tools.entity(index, "nasbox", recs=r)
    assert card["history"][0].startswith(new["id"]) and card["history"][1].startswith(old["id"])
    pre = tools.preflight(Entities.load(index, r), r, "nasbox")
    assert pre["recent_events"][0].startswith(new["id"])


def test_search_can_filter_events(index):
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    e = r.record("event", "homelab", "2026-12-10 nasbox lost its tailnet for 4 minutes", entity="nasbox")
    r.record("fact", "homelab", "nasbox tailnet address is stable", entity="nasbox")
    hits = tools.search(index, r, "nasbox tailnet", 5, kinds=["event"])
    assert [h["id"] for h in hits] == [e["id"]]


def test_a_thread_outside_any_project_gets_a_general_brief(index):
    """v0.24.4: a home-folder / scratch thread — global rules + preferences, the project cards, nothing private."""
    r = Records(index.db_path.parent / "records.db", index.db_path.parent / "dump")
    r.record("rule", "global", "Never print secrets", owner_quote="never print secrets")
    r.set_project("homelab", description="Ops workspace for the fleet")
    r.set_project("health", visibility="private")
    index.private = {"health"}
    b = tools.brief(index, "home-ai", r)
    assert b["project"] is None and "general" in b["mode"] and "error" not in b
    names = [p["name"] for p in b["projects"]]
    assert "homelab" in names and "health" not in names and b["private"] == ["health"]
    assert any(": Never print secrets" in ln for lines in b["rules"].values() for ln in lines)
    assert {"name": "homelab", "card": "Ops workspace for the fleet"} in b["projects"]


def test_general_brief_points_at_a_named_project(index):
    """v0.24.5: "where are we on Storefront?" asked outside any project → go to storefront's own brief."""
    import json
    from starlette.testclient import TestClient
    from brain.server import build
    token, url = "t" * 40, "http://127.0.0.1:8790"
    h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", "Authorization": "Bearer " + token}
    with TestClient(build(index, token, url), base_url=url) as c:
        init = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).json()
        h["mcp-protocol-version"] = init["result"]["protocolVersion"]
        out = json.dumps(c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "brief", "arguments": {"project": "scratch", "about": "Where are we on Labapp, what's next?"}}}).json())
        assert "brief('labapp'" in out


def test_get_opens_an_event_and_every_record_type(recs, tmp_path):
    """v0.25.4: `get("E-0007")` was refused as a file id — the id pattern never learned E."""
    from brain.index import Index
    from brain.records import TYPES
    idx = Index(tmp_path / "brain.db", tmp_path / "sources")
    e = recs.record("event", "homelab", "2026-12-16 01:21 home internet out 5 min", entity="edgegw")
    got = tools.get(idx, e["id"], recs)
    assert got["id"] == e["id"] and got["type"] == "event"
    for t, p in TYPES.items():
        assert tools.RECORD_ID.match("S-brain" if t == "state" else f"{p}-0042"), t
    assert "error" in tools.get(idx, "E-9999", recs)
