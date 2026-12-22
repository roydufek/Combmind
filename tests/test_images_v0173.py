"""v0.17.3 — screenshots ride with the collectors (HTTP) and the brain's own collect job (with a one-time catch-up)."""
import io
import sqlite3

from starlette.testclient import TestClient

from brain import archive_images
from brain.connections import Connections
from brain.jobs import Jobs
from brain.server import build

from test_archive_images import _session
from test_connections_v017 import TOKEN, URL, paired


def test_collector_images_over_http(index, tmp_path):
    data = index.db_path.parent
    conns = Connections(data, TOKEN)
    tok = paired(conns, "laptop", "collector")
    root = _session(tmp_path)
    files = sorted(root.rglob("*.jsonl"))
    with TestClient(build(index, TOKEN, URL, conns=conns), base_url=URL) as c:
        auth = {"Authorization": "Bearer " + tok}
        assert c.get("/collect/images/known", headers={"Authorization": "Bearer " + TOKEN}).status_code == 403
        assert c.get("/collect/images/known", headers=auth).json()["shas"] == []
        buf = io.BytesIO()
        sent, refs = archive_images.build_tar(root, set(), buf, files)
        assert (sent, refs) == (1, 2)                                     # one PNG, pasted + in a tool result
        r = c.post("/collect/images", content=buf.getvalue(), headers=auth)
        assert r.status_code == 200 and "1 new images" in r.json()["result"]
        assert len(c.get("/collect/images/known", headers=auth).json()["shas"]) == 1
        assert c.post("/collect/images", content=b"not a tar", headers=auth).status_code == 400
    assert archive_images.build_tar(root, set(), io.BytesIO(), files=[]) == (0, 0)   # nothing changed → nothing scanned


def test_jobs_collect_catches_up_screenshots_once(tmp_path):
    root = _session(tmp_path)                                           # tmp_path/projects/<slug>/s1.jsonl
    data = tmp_path / "data"
    data.mkdir()
    j = Jobs(data, host="ai", claude=root, codex=tmp_path / "nocodex", projects=tmp_path / "noprojects")
    r = j.run("collect")
    assert r["ok"] and "catch-up" in r["result"], r
    con = sqlite3.connect(data / "archive" / "archive.db")
    assert con.execute("SELECT count(*) FROM images").fetchone()[0] == 1
    assert j.state["images_catchup_done"] is True
    assert "no new screenshots" in j.run("collect")["result"]            # nothing changed → no rescan
