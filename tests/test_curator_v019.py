"""v0.19.0 — the AI model settings, Sign in with ChatGPT (mocked OpenAI), and the nightly curator (fake model)."""
import io
import json
import time
import urllib.parse

import pytest
from starlette.testclient import TestClient

from brain import ai, archive, chatgpt
from brain.ai import AISettings
from brain.curator import Curator, parse_items, similar
from brain.jobs import Jobs
from brain.records import Records
from brain.viewer import build_viewer


# ── Sign in with ChatGPT ─────────────────────────────────────────────────────────────────────────────
def test_authorize_url_has_the_documented_parameters():
    url, pending = chatgpt.start("brain-abc")
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert url.startswith("https://auth.openai.com/api/accounts/authorize?")
    assert q["client_id"] == "dynamic_agent_client" and q["agent_name_hint"] == "brain"
    assert q["redirect_uri"] == "http://127.0.0.1:1455/auth/callback" and q["code_challenge_method"] == "S256"
    assert "chatgpt.tokens.use.direct" in q["scope"] and q["resource"] == "https://api.openai.com/v1"
    assert q["ext_agent_host_id"] == "brain-abc" and q["state"] == pending["state"] and q["nonce"] == pending["nonce"]
    url2, _ = chatgpt.start("brain-abc", client_id="oaiapp_1", id_token_hint="tok")
    q2 = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url2).query))
    assert q2["client_id"] == "oaiapp_1" and q2["id_token_hint"] == "tok" and "agent_name_hint" not in q2


def test_finish_checks_state_and_exchanges(monkeypatch):
    _, pending = chatgpt.start("h")
    with pytest.raises(chatgpt.ChatGPTError, match="whole address"):
        chatgpt.finish(pending, "not a url")
    with pytest.raises(chatgpt.ChatGPTError, match="different sign-in"):
        chatgpt.finish(pending, "http://127.0.0.1:1455/auth/callback?code=c&state=WRONG&client_id=oaiapp_x")
    with pytest.raises(chatgpt.ChatGPTError, match="cancelled"):
        chatgpt.finish(pending, f"http://127.0.0.1:1455/auth/callback?error=access_denied&state={pending['state']}")
    seen = {}

    def fake_post(url, form, timeout=30):
        seen.update(form)
        return {"access_token": "at", "refresh_token": "rt", "id_token": "x.y.z", "expires_in": 3600,
                "scope": "openid offline_access chatgpt.tokens.use.direct"}
    monkeypatch.setattr(chatgpt, "_post_form", fake_post)
    creds = chatgpt.finish(pending, f"http://127.0.0.1:1455/auth/callback?code=CODE&state={pending['state']}&client_id=oaiapp_9",
                           verify=False)
    assert seen["grant_type"] == "authorization_code" and seen["client_id"] == "oaiapp_9"
    assert seen["code_verifier"] == pending["verifier"] and seen["redirect_uri"] == chatgpt.REDIRECT
    assert creds["client_id"] == "oaiapp_9" and creds["refresh_token"] == "rt"


def test_session_refreshes_and_streams(monkeypatch):
    saved = []
    s = chatgpt.Session({"client_id": "oaiapp_9", "access_token": "old", "refresh_token": "r1", "expires_at": 0}, saved.append)
    monkeypatch.setattr(chatgpt, "_post_form", lambda url, form, timeout=30: {"access_token": "new", "refresh_token": "r2",
                                                                              "expires_in": 3600})
    assert s.token() == "new" and saved[-1]["refresh_token"] == "r2"            # rotated token saved
    events = [{"type": "response.output_text.delta", "delta": "Hel"}, {"type": "response.output_text.delta", "delta": "lo"},
              {"type": "response.completed", "response": {"usage": {"input_tokens": 12, "output_tokens": 2}}}]
    body = "".join(f"event: x\ndata: {json.dumps(e)}\n\n" for e in events).encode()

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    sent = {}

    def fake_open(req, timeout=0):
        sent["body"] = json.loads(req.data)
        return Resp(body)
    monkeypatch.setattr(chatgpt.urllib.request, "urlopen", fake_open)
    out, usage = s.respond("gpt-x", "be brief", "hi")
    assert out == "Hello" and usage["input_tokens"] == 12
    assert sent["body"]["store"] is False and sent["body"]["stream"] is True and sent["body"]["instructions"] == "be brief"
    fail = f"data: {json.dumps({'type': 'response.failed', 'response': {'error': {'code': 'subscription_sharing_usage_limit_exceeded', 'message': 'limit'}}})}\n".encode()
    monkeypatch.setattr(chatgpt.urllib.request, "urlopen", lambda req, timeout=0: Resp(fail))
    with pytest.raises(chatgpt.ChatGPTError) as e:
        s.respond("gpt-x", "i", "t")
    assert e.value.code == "subscription_sharing_usage_limit_exceeded"


# ── settings ─────────────────────────────────────────────────────────────────────────────────────────
def test_settings_keep_secrets_encrypted_and_out_of_the_view(tmp_path):
    a = AISettings(tmp_path)
    a.update({"provider": "address", "url": "http://ollama:11434/v1", "model": "gpt-oss:20b", "ai_key": "sk-supersecret-123"})
    a.set("chatgpt_creds", json.dumps({"access_token": "AT-very-secret", "refresh_token": "RT", "client_id": "oaiapp_1",
                                       "expires_at": 0, "account": "alex@example"}))
    raw = (tmp_path / "console.db").read_bytes()
    assert b"supersecret" not in raw and b"AT-very-secret" not in raw
    v = a.view()
    assert v["has_key"] and "ai_key" not in v and v["chatgpt"] == {"connected": True, "account": "alex@example", "since": None}
    with pytest.raises(ai.AIError):
        a.update({"provider": "nope"})
    with pytest.raises(ai.AIError):
        a.update({"budget_tokens": 10})
    a.chatgpt_disconnect()
    assert not a.view()["chatgpt"]["connected"]
    with pytest.raises(ai.AIError, match="connect ChatGPT first"):
        a.update({"provider": "chatgpt"})
    assert a.host_id() == a.host_id() and a.host_id().startswith("urn:uuid:")
    a.set("host_id", "brain-old")                                         # an id from v0.19.0/1 is replaced
    assert a.host_id().startswith("urn:uuid:")


# ── the curator ──────────────────────────────────────────────────────────────────────────────────────
def _thread(con, tid, project, msgs, ts="2099-01-01T00:00:{:02d}Z"):
    th = {"id": tid, "source": "claude", "host": "ai", "project": project, "title": "t", "started": "t", "ended": "t",
          "kind": "main", "parent": None,
          "messages": [{"role": r, "kind": "text", "text": t, "ts": ts.format(i)} for i, (r, t) in enumerate(msgs)]}
    con.execute("BEGIN"); archive.store(con, th, f"claude:/{tid}", 1, 1.0); con.commit()


class FakeModel:
    def __init__(self, items):
        self.items, self.calls = items, []

    def ask(self, instructions, text):
        self.calls.append((instructions, text))
        return json.dumps({"items": self.items}), {"input_tokens": len(text) // 4, "output_tokens": 50}


def _setup(tmp_path):
    con = archive.db(tmp_path)
    _thread(con, "t1", "homelab", [("user", "Let's give the new box six cores, that is plenty for the voice typing."),
                                     ("assistant", "Done: VM 105 now has 6 vCPUs; atlas has 12 threads."),
                                     ("user", "Thanks!")])
    _thread(con, "t2", "health", [("user", "my blood pressure notes")])
    con.close()
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    recs.record("fact", "homelab", "atlas is an i7-8700 with 12 threads")
    s = AISettings(tmp_path)
    s.set("provider", "address"); s.set("model", "m"); s.set("url", "http://x")
    return recs, s


def test_curator_records_asks_skips(tmp_path):
    recs, s = _setup(tmp_path)
    model = FakeModel([
        {"kind": "fact", "title": "The ai VM (105) has 6 vCPUs", "body": "Raised from 4.", "seq": 2, "confidence": "high", "entity": "ai"},
        {"kind": "decision", "title": "Give the new box six cores for voice typing", "because": "voice lagged on 4",
         "owner_quote": "give the new box six cores", "quote_seq": 1, "seq": 1, "confidence": "high"},
        {"kind": "decision", "title": "Use eight cores", "because": "x", "owner_quote": "use eight cores please", "seq": 1,
         "confidence": "high"},                                                              # quote not in the conversation
        {"kind": "lesson", "title": "Maybe restart nightly", "seq": 1, "confidence": "low", "question": "Restart nightly?"},
        {"kind": "fact", "title": "atlas is an i7-8700 with 12 threads", "seq": 2, "confidence": "high"},   # already known
        {"kind": "rule", "title": "never do x", "seq": 1, "confidence": "high"}])            # rules are never written
    c = Curator(tmp_path, recs, s, private_source=lambda: {"health"}, owner="Alex")
    r = c.run(model=model)
    made = [recs.get(i) for i in r["recorded"]]
    assert [m["type"] for m in made] == ["fact", "decision"]
    assert made[1]["owner_quote"] == "give the new box six cores" and made[1]["status"] == "accepted"
    assert "Found by the curator in archive:t1#2" in made[0]["body"]
    assert any(h["actor"] == "curator" for h in recs.get(made[0]["id"])["history"])
    qs = [recs.get(i) for i in r["questions"]]
    assert len(qs) == 2 and all(q["type"] == "message" and q["project"] == "homelab" for q in qs)
    assert all("health" not in t for _, t in model.calls)                                   # private project never sent
    assert len([c for c in model.calls if not c[0].startswith("For each note")]) == 1       # (+ v0.24 enrichment calls)
    assert "Alex: Let's give the new box six cores" in model.calls[0][1] and "[1] Alex:" in model.calls[0][1]
    assert c.run(model=FakeModel([]))["recorded"] == []                                    # nothing new → nothing read
    last = c.last_for("homelab")
    assert last is not None and r["usage"]["input_tokens"] > 0


def test_curator_first_run_skips_old_history_and_respects_budget(tmp_path):
    recs, s = _setup(tmp_path)
    con = archive.db(tmp_path)
    _thread(con, "old", "homelab", [("user", "something from last year")], ts="2020-01-01T00:00:{:02d}Z")
    con.close()
    model = FakeModel([])
    Curator(tmp_path, recs, s, owner="Alex").run(model=model)
    assert all("last year" not in t for _, t in model.calls)
    s.set("budget_tokens", "5000")
    con = archive.db(tmp_path)
    _thread(con, "big", "homelab", [("user", "x" * 1900)] * 40)
    con.close()
    c = Curator(tmp_path, recs, s, owner="Alex")
    c._update(lambda st: st.pop("spent", None))            # a new day: nothing spent yet
    r = c.run(model=FakeModel([]))
    assert "budget" in r["note"]
    # v0.26.5 (D-0306): the cap is per DAY — what that run used counts against the next run today
    import datetime as _dt
    spent = c.spent_today()
    c._update(lambda st: st.__setitem__("spent", {"day": _dt.date.today().isoformat(), "input_tokens": 1000}))
    assert "today's cap is used up" in c.run(model=FakeModel([]))["skipped"]          # 4,000 left < 5,000
    s.set("budget_tokens", "1000000")
    r2 = c.run(model=FakeModel([]))
    assert c.spent_today() >= 1000 + r2["usage"]["input_tokens"] - 1 and spent >= 0
    info = c.cap_info()
    assert info["cap"] == 1_000_000 and info["spent_today"] == c.spent_today() and "a day" in info["plain"]


def test_helpers():
    assert similar("The ai VM has 6 vCPUs", "the AI vm has 6 vcpus now")
    assert not similar("ai has 6 vCPUs", "nasbox runs Traefik")
    assert parse_items('```json\n{"items":[{"kind":"fact","title":"x"},{"kind":"bad","title":"y"}]}\n```') == [{"kind": "fact", "title": "x"}]
    assert parse_items("no json here") == []


def test_curate_job_and_console_api(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_VIEWER_AUTH", "proxy")
    recs, s = _setup(tmp_path)
    cur = Curator(tmp_path, recs, s, owner="Alex")
    j = Jobs(tmp_path, curator=cur, claude=tmp_path / "x", codex=tmp_path / "y", projects=tmp_path / "z")
    assert j.enabled()["curate"]
    monkeypatch.setattr("brain.curator.Model", lambda settings: FakeModel([]))
    assert j.run("curate")["ok"]
    s.set("provider", "off")
    assert not j.enabled()["curate"]
    c = TestClient(build_viewer(tmp_path, "Alex", recs, None, None, ai_settings=s))
    h = {"Remote-User": "alex", "Origin": "http://testserver"}
    v = c.get("/api/ai", headers=h).json()
    assert v["provider"] == "off" and v["runs"]
    url = c.post("/api/ai/chatgpt/start", headers=h, json={}).json()["url"]
    assert "dynamic_agent_client" in url
    bad = c.post("/api/ai/chatgpt/finish", headers=h, json={"address": "http://127.0.0.1:1455/auth/callback?code=x&state=nope"})
    assert bad.status_code == 400 and "different sign-in" in bad.json()["error"]
    assert c.post("/api/ai", headers=h, json={"provider": "address", "url": "http://o/v1", "model": "q"}).json()["provider"] == "address"


def test_thinking_setting(tmp_path):
    a = AISettings(tmp_path)
    assert a.view()["effort"] == "medium"
    a.update({"effort": "low"})
    assert a.get("effort") == "low"
    with pytest.raises(ai.AIError):
        a.update({"effort": "max"})


def test_old_active_thread_is_read_from_24h_back_only(tmp_path):
    """v0.20.2 (found on the first real run): an old thread with a recent message isn't replayed from its start."""
    import datetime as dt
    recs, s = _setup(tmp_path)
    con = archive.db(tmp_path)
    recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    th = {"id": "long", "source": "claude", "host": "oldpc", "project": "webshop", "title": "t", "started": "t",
          "ended": "t", "kind": "main", "parent": None,
          "messages": [{"role": "user", "kind": "text", "text": "july history about the course", "ts": "2026-07-01T00:00:00Z"},
                       {"role": "user", "kind": "text", "text": "today we changed the ad budget", "ts": recent}]}
    con.execute("BEGIN"); archive.store(con, th, "claude:/long", 1, 1.0); con.commit(); con.close()
    model = FakeModel([])
    Curator(tmp_path, recs, s, owner="Alex").run(model=model)
    sent = "\n".join(t for _, t in model.calls)
    assert "today we changed the ad budget" in sent and "july history" not in sent


def test_no_overlapping_runs_and_no_surprise_first_run(tmp_path):
    """v0.20.5: a second run while one holds the lock is skipped; enabling the curator waits for the next slot."""
    import fcntl
    recs, s = _setup(tmp_path)
    c = Curator(tmp_path, recs, s, owner="Alex")
    held = open(tmp_path / "curator.lock", "w")
    fcntl.flock(held, fcntl.LOCK_EX)
    assert c.run(model=FakeModel([]))["skipped"].startswith("another curator run")
    fcntl.flock(held, fcntl.LOCK_UN); held.close()
    assert "skipped" not in c.run(model=FakeModel([]))
    j = Jobs(tmp_path / "j", curator=c, claude=tmp_path / "x", codex=tmp_path / "y", projects=tmp_path / "z")
    (tmp_path / "j").mkdir(exist_ok=True)
    import time as _t
    assert j.due("curate", _t.time()) is False and "next scheduled" in j.state["curate"]["result"]


def test_known_covers_other_projects_and_done_items(tmp_path):
    """v0.20.7: the model sees the last week from EVERY project; a title already recorded elsewhere is skipped."""
    recs, s = _setup(tmp_path)
    recs.record("decision", "brain", "Use the ChatGPT plan for the nightly curator", because="no API bill")
    t = recs.record("loose_end", "brain", "Pair T3 with its own key")
    recs.resolve(t["id"], "done")
    c = Curator(tmp_path, recs, s, owner="Alex")
    known = "\n".join(c._known("homelab"))
    assert "(brain): Use the ChatGPT plan" in known and "Pair T3 with its own key [done]" in known
    model = FakeModel([{"kind": "decision", "title": "use the ChatGPT plan for the nightly curator now", "because": "x",
                        "owner_quote": "give the new box six cores", "seq": 1, "confidence": "high"}])
    assert c.run(model=model)["recorded"] == []                          # already recorded under another project


def test_a_duplicate_lesson_can_be_superseded(tmp_path):
    recs = Records(tmp_path / "records.db", tmp_path / "dump", "Alex")
    a = recs.record("lesson", "brain", "keep the pairing poller in the foreground")
    b = recs.record("lesson", "homelab", "keep brain pairing in the foreground until the key is collected")
    out = recs.resolve(b["id"], "supersede", superseded_by=a["id"])
    assert out["status"] == "superseded"


def test_curator_skips_what_the_project_files_already_say(index, tmp_path):
    """v0.20.9: a project not cut over keeps decisions in FILES — the curator checks them too (no cutover duplicates)."""
    data = index.db_path.parent
    recs = Records(data / "records.db", data / "dump", "Alex")
    s = AISettings(data)
    s.set("provider", "address"); s.set("model", "m"); s.set("url", "http://x")
    con = archive.db(data)
    _thread(con, "t9", "homelab", [("user", "We chose PBS for the old backups decision."), ("assistant", "Noted.")])
    con.close()
    c = Curator(data, recs, s, owner="Alex", index=index)
    assert any(k.startswith("file: ") for k in c._known("homelab"))
    # the fixture's decisions/2026-11-01-old.md is titled "Old decision about backups"
    model = FakeModel([{"kind": "fact", "title": "Old decision about backups", "body": "PBS", "seq": 1, "confidence": "high"},
                       {"kind": "fact", "title": "The archive runs on a brand new quantum disk", "seq": 1, "confidence": "high"}])
    r = c.run(model=model)
    titles = [recs.get(i)["title"] for i in r["recorded"]]
    assert titles == ["The archive runs on a brand new quantum disk"]
