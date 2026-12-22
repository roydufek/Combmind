"""v0.13.0 — entities: the inventory is the entity list, tags are comma lists checked on write, the brief carries a map,
the card resolves aliases and shows what merely MENTIONS it (brain D-0063)."""
from types import SimpleNamespace

from brain import entities, tools
from brain.records import Records

INV = """boxes:
  atlas:  {kind: proxmox-host, role: "PVE node", access: fleet, vms: {105: ai, 108: oldpc}}
  ai:     {kind: vm, runs_on: atlas/105, role: "AI OS box", access: "fleet (Bastion target `ai`)"}
  edgegw:    {kind: router, role: "gen-1 Dream Machine, 2 GB", access: "ssh wg-edgegw", aliases: [dream machine, gateway router]}
  edge:   {kind: vm, role: "public edge"}
ups:
  ups1:   {model: "CyberPower 1500", protects: [atlas]}
"""


class FakeIdx:
    private: set = set()

    def files(self, kind=None, project=None):
        rows = [("s/inv.yaml", "hub", "inventory", "shared/fleet-inventory.yaml", 0.0)]
        return [r for r in rows if kind in (None, r[2])]

    def read(self, src):
        return INV

    def search(self, *a, **k):
        return []

    def projects(self):
        return ["homelab", "storefront"]

    def file_row(self, *a):
        return None


def test_tags_are_normalised_lists(tmp_path):
    recs = Records(tmp_path / "r.db")
    r = recs.record("fact", "homelab", "x", entity="EDGEGW, nasbox ,edgegw;  ")
    assert r["entity"] == "edgegw, nasbox"
    assert [x["id"] for x in recs.list(entity="nasbox")] == [r["id"]] and not recs.list(entity="no")
    recs.amend(r["id"], "retag", entity="edgegw , ai")
    assert recs.get(r["id"])["entity"] == "edgegw, ai" and recs.entity_tags() == {"edgegw", "ai"}
    assert recs.entity_counts("homelab") == {"edgegw": 1, "ai": 1}


def test_inventory_parse_aliases_relations_mentions():
    ents = entities.Entities(entities._parse(INV), {"traefik"})
    assert set(ents.items) == {"atlas", "ai", "edgegw", "edge", "ups1"} and ents.items["ups1"]["section"] == "ups"
    assert ents.canonical("Dream Machine") == "edgegw"
    assert ents.related("atlas") == {"hosts": ["ai", "oldpc"]} and ents.related("ai")["runs_on"] == "atlas/105"
    assert ents.related("ups1")["protects"] == ["atlas"]
    hook = ents.hook("ai")
    assert hook.startswith("ai — vm — AI OS box — on atlas/105 — access: fleet") and len(hook) < 200
    m = ents.mentions("The dream machine and atlas rebooted; the new box and the edge were fine; traefik too")
    assert m == {"edgegw", "atlas", "traefik"}            # alias resolved; `ai` too short, `edge` a common word → not suggested
    assert entities._parse("not: [valid yaml\n  nasbox: {kind: vm}\n")["nasbox"]["section"] == "?"   # fallback parser


def test_entity_card_alias_mentions_and_note(tmp_path):
    recs = Records(tmp_path / "r.db")
    recs.record("fact", "homelab", "Alex's router is a gen-1 EDGEGW with 2 GB", body="ssh root@edgegw")    # NOT tagged
    card = tools.entity(FakeIdx(), "dream machine", recs=recs)
    assert card["name"] == "edgegw" and "alias" in card["alias_of"] and card["access"] == "ssh wg-edgegw"
    assert card["records"] == [] and "Nothing is TAGGED" in card["note"]
    assert card["mentioned_in"]["records"][0]["title"].startswith("Alex's router")
    t = recs.record("fact", "homelab", "edgegw crashed", entity="edgegw")
    card = tools.entity(FakeIdx(), "edgegw", recs=recs)
    assert [r["id"] for r in card["records"]] == [t["id"]] and "note" not in card
    assert tools.entity(FakeIdx(), "atlas", recs=recs)["hosts"] == ["ai", "oldpc"]


def test_record_check_flags_typos_and_suggests(tmp_path):
    recs = Records(tmp_path / "r.db")
    idx = FakeIdx()
    r = recs.record("fact", "homelab", "atlas fan noise; the dream machine was fine", body="also atlas", entity="nexsu")
    chk = tools.entity_check(idx, recs, r)["entity_check"]
    assert chk["unknown_tags"] == ["nexsu"] and chk["suggested_tags"] == ["atlas", "edgegw"]     # title only: not `atlas`
    own = recs.record("fact", "atlas", "atlas notes")                                          # own project never suggested
    assert tools.entity_check(idx, recs, own) == {}
    r2 = recs.record("fact", "homelab", "traefik certs", entity="traefik")       # first use of a non-inventory tag …
    assert tools.entity_check(idx, recs, r2)["entity_check"]["unknown_tags"] == ["traefik"]
    r3 = recs.record("fact", "homelab", "traefik again", entity="traefik")        # … a second record makes it known
    assert tools.entity_check(idx, recs, r3) == {}


def test_brief_map_fleet_vs_other_project(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_FLEET_PROJECT", "homelab")
    recs = Records(tmp_path / "r.db")
    recs.record("fact", "storefront", "prod box", entity="atlas")
    recs.record("loose_end", "homelab", "x")
    b = tools.brief(FakeIdx(), "homelab", recs)
    assert len(b["map"]["entities"]) == 5 and any(l.startswith("edgegw — router") for l in b["map"]["entities"])
    s = tools.brief(FakeIdx(), "storefront", recs)
    assert s["map"]["entities"] == ["atlas — proxmox-host — PVE node — access: fleet — 1 records"]


def test_catch_up_suggestions(tmp_path):
    recs = Records(tmp_path / "r.db")
    a = recs.record("fact", "homelab", "the Dream Machine thrashes at 2 GB")
    recs.record("fact", "homelab", "already tagged atlas", entity="atlas")
    recs.record("fact", "homelab", "body-only mention", body="the edgegw is mentioned only in the body")
    old = recs.record("fact", "homelab", "old edgegw note")
    recs.resolve(old["id"], "supersede")
    rows = entities.suggest(FakeIdx(), recs)
    assert rows == [{"id": a["id"], "title": a["title"], "has": "", "add": ["edgegw"]}]


def test_v0132_collisions_overlaps_and_inventory_choice(monkeypatch):
    ents = entities.Entities(entities._parse(INV + "sam:\n  sam-devbox: {kind: vm, aliases: [\"sam's oldbox\"]}\n"
                                                   "ups2:\n  atlas: {model: Back-UPS}\n"))
    assert "atlas-ups2" in ents.items and ents.items["atlas"]["kind"] == "proxmox-host"      # a UPS never overwrites a box
    assert ents.mentions("delete the backup on Sam's oldbox and on atlas") == {"sam-devbox", "atlas"}
    rows = [("a", "teamhub", "inventory", "shared/fleet-inventory.yaml", 0.0),
            ("b", "homelab", "inventory", "infra/fleet-inventory.yaml", 0.0)]
    idx = SimpleNamespace(files=lambda kind=None: rows)
    monkeypatch.setenv("BRAIN_FLEET_PROJECT", "homelab")
    assert entities.inventory_file(idx)[1] == "homelab"
    monkeypatch.setenv("BRAIN_INVENTORY", "teamhub:shared/fleet-inventory.yaml")
    assert entities.inventory_file(idx)[1] == "teamhub"


def test_v0281_card_and_preflight_include_records_tagged_with_an_alias(tmp_path):
    """A renamed box keeps its old name as an alias; records tagged with the old name stay on its card (oldbox → dev)."""
    recs = Records(tmp_path / "r.db")
    old = recs.record("lesson", "homelab", "edgegw needs a reboot after firmware updates", entity="gateway router")
    new = recs.record("fact", "homelab", "edgegw runs firmware 4.1", entity="edgegw")
    ev = recs.record("event", "homelab", "2026-12-01 gateway router outage", entity="gateway router")
    card = tools.entity(FakeIdx(), "edgegw", recs=recs)
    assert {r["id"] for r in card["records"]} == {old["id"], new["id"], ev["id"]}
    assert card["history"] == [f"{ev['id']}: {ev['title']}"]
    assert card["preflight"]["gotchas"] == [f"{old['id']}: {old['title']}"]
    ents = entities.Entities.load(FakeIdx(), recs)
    assert len(ents.tagged(recs, "edgegw", limit=2)) == 2 and ents.tagged(recs, "atlas") == []


def test_v0281_console_count_list_and_stray_tags_agree_on_aliases(tmp_path):
    from brain import console
    recs = Records(tmp_path / "r.db")
    recs.record("fact", "homelab", "old note", entity="gateway router")
    recs.record("fact", "homelab", "new note", entity="edgegw")
    inv = console.inventory(FakeIdx(), recs)
    assert next(e for e in inv["entities"] if e["name"] == "edgegw")["records"] == 2
    assert all(t["name"] != "gateway router" for t in inv["tags_not_in_inventory"])
    assert console.list_records(recs, {"entity": "edgegw"}, FakeIdx())["total"] == 2
    assert console.list_records(recs, {"entity": "edgegw"})["total"] == 1          # no index → exact tag, as before
