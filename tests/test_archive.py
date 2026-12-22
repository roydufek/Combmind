import base64
import io
import json

from starlette.testclient import TestClient

from brain import archive, tools
from brain.records import Records
from brain.viewer import build_viewer

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def claude_session(folder, name="s1", cwd="C:\\Users\\alex\\Documents\\homelab", n_filler=0):
    img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(PNG).decode()}}
    L = [
        {"type": "custom-title", "customTitle": "Swap file work"},
        {"type": "user", "uuid": "u1", "sessionId": name, "timestamp": "2026-12-07T10:00:00Z", "cwd": cwd,
         "message": {"content": "convert the swap partition to a file<system-reminder>SECRET KERNEL TEXT</system-reminder>"}},
        {"type": "assistant", "uuid": "a1", "timestamp": "2026-12-07T10:00:05Z", "message": {"content": [
            {"type": "thinking", "thinking": "private reasoning"},
            {"type": "text", "text": "Doing it now. token: ghp_" + "a" * 30},
            {"type": "tool_use", "name": "Bash", "input": {"command": "ssh jump-ai 'swapon --show'", "description": "Show swap"}}]}},
        {"type": "user", "uuid": "u2", "timestamp": "2026-12-07T10:00:09Z", "message": {"content": [
            {"type": "tool_result", "content": "NAME TYPE SIZE\n/swapfile file 4G"}, img]}},
        {"type": "user", "isMeta": True, "message": {"content": "meta noise"}},
        {"type": "user", "isCompactSummary": True, "timestamp": "2026-12-07T11:00:00Z", "message": {"content": "Summary: swap done."}},
        {"type": "attachment", "foo": "bar"},
    ]
    L += [{"type": "assistant", "uuid": f"f{i}", "timestamp": "2026-12-07T12:00:00Z", "message": {"content": [{"type": "text", "text": f"filler {i}"}]}}
          for i in range(n_filler)]
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.jsonl").write_text("\n".join(json.dumps(x) for x in L))


def codex_session(folder):
    L = [{"type": "session_meta", "timestamp": "2026-12-01T09:00:00Z", "payload": {"id": "abc", "cwd": "/home/alex/projects/brain"}},
         {"type": "response_item", "timestamp": "t", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "build the viewer"}]}},
         {"type": "response_item", "timestamp": "t", "payload": {"type": "function_call", "name": "shell", "arguments": json.dumps({"command": ["ls", "-la"]})}},
         {"type": "response_item", "timestamp": "t", "payload": {"type": "function_call_output", "output": "total 0"}},
         {"type": "response_item", "timestamp": "t", "payload": {"type": "reasoning", "summary": []}},
         {"type": "response_item", "timestamp": "t", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}}]
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "rollout-abc.jsonl").write_text("\n".join(json.dumps(x) for x in L))


def test_parse_claude(tmp_path):
    claude_session(tmp_path / "C--Users-alex-Documents-homelab")
    th = archive.parse_claude(tmp_path / "C--Users-alex-Documents-homelab" / "s1.jsonl", "oldpc")
    assert th["title"] == "Swap file work" and th["project"] == "homelab" and th["kind"] == "main"
    kinds = [(m["role"], m["kind"]) for m in th["messages"]]
    assert kinds == [("user", "text"), ("assistant", "text"), ("tool", "tool_call"), ("tool", "tool_result"),
                     ("user", "image"), ("user", "summary")]
    blob = json.dumps(th)
    assert "SECRET KERNEL TEXT" not in blob and "private reasoning" not in blob and "meta noise" not in blob
    assert "ghp_" not in blob                                                        # scrubbed before storage
    assert th["messages"][2]["text"] == "→ Bash: Show swap" and th["messages"][3]["text"].startswith("← NAME TYPE SIZE")


def test_parse_codex_and_scratch_project(tmp_path):
    codex_session(tmp_path / "codex")
    th = archive.parse_codex(tmp_path / "codex" / "rollout-abc.jsonl", "ai")
    assert th["id"] == "codex-abc" and th["project"] == "brain"
    assert [m["kind"] for m in th["messages"]] == ["text", "tool_call", "tool_result", "text"]
    assert th["messages"][1]["text"] == "→ shell: ls -la"
    assert archive.project_from_cwd("/home/alex/.t3/scratch/2026-12-08-x") == "scratch"


def _load(tmp_path):
    claude_session(tmp_path / "claude" / "C--Users-alex-Documents-homelab", n_filler=250)
    claude_session(tmp_path / "claude" / "C--Users-alex-Documents-health", name="h1", cwd="C:\\Users\\alex\\Documents\\health")
    codex_session(tmp_path / "codex")
    data = tmp_path / "data"
    (data / "sources").mkdir(parents=True)
    (data / "sources" / "manifest.json").write_text(json.dumps({"files": [], "private": ["health"]}))
    lines = [json.dumps({"thread": th, "file": f, "size": s, "mtime": m}) for th, f, s, m in
             archive.changed_threads({"claude": tmp_path / "claude", "codex": tmp_path / "codex"}, "oldpc", {})]
    assert "stored 3 threads" in archive.receive(io.StringIO("\n".join(lines)), data)
    con = archive.db(data)
    known = {k: tuple(v) for k, v in archive.known(con, "oldpc").items()}
    assert list(archive.changed_threads({"claude": tmp_path / "claude", "codex": tmp_path / "codex"}, "oldpc", known)) == []
    return data, con


def test_receive_search_window(tmp_path):
    data, con = _load(tmp_path)
    hits = archive.search(con, "swap partition", private={"health"})
    assert hits and all(h["project"] != "health" for h in hits)
    assert any(h["project"] == "health" for h in archive.search(con, "swap partition", include_private=True))
    w = archive.window(con, "s1", around=100, limit=100)
    assert len(w) == 100 and w[0]["seq"] == 50                                       # 50 above the anchor, 50 from it
    assert archive.window(con, "s1", after=w[-1]["seq"], limit=10)[0]["seq"] == w[-1]["seq"] + 1
    img = [m for m in archive.window(con, "s1", around=1) if m["kind"] == "image"][0]
    assert len(img["image"]) == 64


def test_viewer(tmp_path):
    data, _ = _load(tmp_path)
    c = TestClient(build_viewer(data))
    assert "chat" in c.get("/").text and c.get("/t/s1").status_code == 200
    names = [p["project"] for p in c.get("/api/projects").json()]
    assert "homelab" in names and "health" not in names
    assert "health" in [p["project"] for p in c.get("/api/projects?private=1").json()]
    ts = c.get("/api/threads").json()
    assert {t["id"] for t in ts} == {"s1", "codex-abc"}
    assert c.get("/api/thread/s1").json()["title"] == "Swap file work"
    assert len(c.get("/api/messages?thread=s1&around=10&limit=20").json()) == 20
    assert c.get("/api/search?q=swap").json()[0]["thread"] == "s1"
    assert c.get("/img/../../etc/passwd").status_code == 404 and c.get("/img/" + "0" * 64).status_code == 404


def test_agent_search_reaches_archive(index, tmp_path):
    data, _ = _load(tmp_path / "arch")                       # the `index` fixture already owns tmp_path/data
    recs = Records(tmp_path / "r.db")
    only = tools.search_with_archive(index, recs, data, "swap partition", 5, archive_mode="only")
    assert only and only[0]["tier"] == "archive" and only[0]["context"].startswith("get(")   # viewer link: BRAIN_VIEWER_URL (v0.11)
    mixed = tools.search_with_archive(index, recs, data, "swap file", 3)
    assert [h["tier"] for h in mixed][-1] == "archive" and len(mixed) <= 5                   # archive ranks LAST
    assert all(h["tier"] != "archive" for h in tools.search_with_archive(index, recs, data, "swap", 3, archive_mode="exclude"))


def test_project_from_cwd_follows_the_settings(monkeypatch):
    """v0.26.7 (T-0038): where projects live is a setting, not one install's folder layout."""
    assert archive.project_from_cwd("/home/alex/projects/brain/app") == "brain"
    assert archive.project_from_cwd("C:\\Users\\alex\\Documents\\homelab") == "homelab"
    assert archive.project_from_cwd("/Users/sam/code/webshop/api") == "webshop"              # a common layout, by default
    monkeypatch.setenv("BRAIN_PROJECTS_PATH", "/srv/work")
    assert archive.project_from_cwd("/srv/work/storefront/web") == "storefront"
    monkeypatch.setenv("BRAIN_PROJECT_FOLDERS", "clients")
    assert archive.project_from_cwd("/home/alex/clients/acme/site") == "acme"
