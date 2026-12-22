import io
import json

import pytest
from starlette.testclient import TestClient

from brain import tools
from brain.corpus import CorpusConfig, discover
from brain.index import split_sections
from brain.mirror import build_tar
from brain.receive import receive
from brain.server import build

TOKEN = "t" * 40
URL = "http://127.0.0.1:8790"


# ── corpus discovery (ported rules) ─────────────────────────────────────────────────────────────────
def test_discovery_rules(corpus):
    docs, cp = corpus
    found = {(p, k, r) for p, k, r in discover(CorpusConfig.from_hub_settings(docs, cp, "teamhub")).values()}
    assert ("homelab", "infra", "infra/nasbox.md") in found
    assert ("homelab", "lesson", "decisions/lessons-learned.md") in found
    assert ("homelab", "status", "STATUS.md") in found
    assert ("homelab", "appdoc", "handle-social/CLAUDE.md") in found
    assert ("homelab", "appdoc", "handle-social/docs/deploy.md") in found
    assert ("homelab", "memory", "memory/vm-disk-standard.md") in found
    assert ("homelab", "memindex", "memory/MEMORY.md") in found
    assert ("teamhub", "inventory", "shared/fleet-inventory.yaml") in found
    rels = {r for _, _, r in found}
    assert "handle-social/README.md" not in rels                       # app README stays out
    assert not any("discussions" in r for r in rels)                   # PHI floor exclusion
    assert not any(p == "notaproject" for p, _, _ in found)


def test_settings_fail_closed(tmp_path):
    with pytest.raises(Exception):
        CorpusConfig.from_hub_settings(tmp_path, tmp_path)


def test_split_sections_frontmatter_and_fences():
    secs = split_sections("---\nname: n\ndescription: d\n---\n# A\n```\n# not a heading\n```\nbody\n## B\nb2\n")
    assert [h for _, h, _ in secs] == ["n — d › A", "n — d › A › B"]
    assert "# not a heading" in secs[0][2]


# ── mirror + receive ────────────────────────────────────────────────────────────────────────────────
def test_receive_rejects_incomplete_tar_and_keeps_current(index, tmp_path):
    data = index.sources.parent
    before = (data / "sources" / "manifest.json").read_text()
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w|") as tar:
        ti = tarfile.TarInfo("f/x/a.md"); ti.size = 1; tar.addfile(ti, io.BytesIO(b"x"))
    buf.seek(0)
    with pytest.raises(SystemExit):
        receive(buf, data)
    assert (data / "sources" / "manifest.json").read_text() == before


def test_refresh_is_incremental(index):
    assert index.refresh() == (0, 0)
    assert index.stats()["files"] > 10


# ── search (ported ranking) ─────────────────────────────────────────────────────────────────────────
def test_search_finds_canonical_doc(index):
    hits = index.search("what runs on nasbox")
    assert hits and hits[0].rel == "infra/nasbox.md"
    assert hits[0].id == "homelab:infra/nasbox.md#L2"


def test_private_project_hidden_unless_asked(index):
    assert not index.search("ferritin")
    assert index.search("ferritin", projects=["health"])
    assert index.search("ferritin", include_private=True)


def test_unsearched_kinds_not_ranked(index):
    assert all(h.kind not in ("memindex", "inventory") for h in index.search("vm 240 thin swap", n=10))


def test_acceptance_runner(index):
    p, t, report = index.acceptance(["# c", "swap file runbook | runbooks/swap-file.md", "nasbox edge | infra/nasbox.md"])
    assert (p, t) == (2, 2), report


# ── tools ───────────────────────────────────────────────────────────────────────────────────────────
def test_get_section_and_file(index):
    sec = tools.get(index, "homelab:infra/nasbox.md#L2")
    assert "CrowdSec" in sec["text"]
    whole = tools.get(index, "homelab:infra/nasbox.md")
    assert whole["text"].startswith("# nasbox")
    assert "error" in tools.get(index, "homelab:nope.md")
    with pytest.raises(ValueError):
        tools.get(index, "no-colon")


def test_entity(index):
    e = tools.entity(index, "nasbox")
    assert "lan_ip: 10.0.0.1" in e["inventory"] and e["inventory"].rstrip().endswith('"edge"}')
    assert any(f["id"] == "homelab:infra/nasbox.md" for f in e["files_named_after_it"])
    assert e["top_hits"]


def test_brief(index):
    b = tools.brief(index, "homelab")
    assert "Brain v1 is being built" in b["where_we_are"]
    assert "delete the key file" in b["loose_ends"]
    assert "240 GB" in b["memory_hooks"]
    assert b["card"].startswith("| **homelab**")
    titles = [d["title"] for d in b["recent_decisions"]]
    assert titles[0] == "AI OS direction" and "Lessons" not in titles
    assert b["recent_lessons"][-1] == "- **gate reboots on success**"
    nope = tools.brief(index, "nope")                       # v0.24.4: unknown project → a general brief, not an error
    assert nope["project"] is None and "general" in nope["mode"] and nope["projects"]


# ── HTTP server: auth, host check, health ───────────────────────────────────────────────────────────
RPC_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


@pytest.fixture
def client(index):
    with TestClient(build(index, TOKEN, URL), base_url=URL) as c:
        yield c


def test_healthz_open(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_mcp_requires_token(client):
    assert client.post("/mcp", json=INIT, headers=RPC_HEADERS).status_code == 401
    bad = {**RPC_HEADERS, "Authorization": "Bearer " + "x" * 40}
    assert client.post("/mcp", json=INIT, headers=bad).status_code == 401


def test_mcp_initialize_and_list_tools(client):
    h = {**RPC_HEADERS, "Authorization": "Bearer " + TOKEN}
    r = client.post("/mcp", json=INIT, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["serverInfo"]["name"] == "brain"
    h["mcp-protocol-version"] = r.json()["result"]["protocolVersion"]
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=h)
    names = sorted(t["name"] for t in r.json()["result"]["tools"])
    assert names == ["admin", "amend", "brief", "cutover", "entity", "get", "jobs", "move", "project", "record", "resolve", "search", "send",
                     "state", "work"]   # v0.26.0: jobs, cutover, work
    r = client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                            "params": {"name": "search", "arguments": {"query": "what runs on nasbox"}}})
    body = json.dumps(r.json())
    assert "infra/nasbox.md" in body


def test_foreign_host_rejected(index):
    with TestClient(build(index, TOKEN, URL), base_url="http://evil.example") as c:
        r = c.post("/mcp", json=INIT, headers={**RPC_HEADERS, "Authorization": "Bearer " + TOKEN})
        assert r.status_code in (403, 421)
