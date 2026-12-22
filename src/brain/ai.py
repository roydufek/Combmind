"""Which AI the brain's own jobs use (v0.19.0, brain D-0069) — set in the console (Settings → AI model) or by an admin agent.

Providers:
  chatgpt   the owner's ChatGPT plan via OpenAI's Sign in with ChatGPT (open-source / self-hosted program) — no API key
  address   any OpenAI-compatible chat endpoint: your Ollama, CLIProxyAPI, LM Studio, OpenRouter, an API key, …
  off       no AI: the curator doesn't run (agents still record as they work)
Stored in console.db, secrets (the API key, the ChatGPT session) AES-GCM-encrypted with the same key as the sign-in secrets.
Private projects are NOT sent to a remote AI unless the owner switches `include_private` on.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from . import chatgpt
from .auth import _master_key, decrypt, encrypt

SECRET = {"ai_key", "chatgpt_creds", "chatgpt_pending"}
DEFAULTS = {"provider": "off", "model": "", "url": "", "budget_tokens": "1000000", "backfill_records": "100", "include_private": "off",
            "curate_at": "03:00", "effort": "medium", "attention": "normal",
            "autofix": "on"}            # v0.25.0 (D-0226): safe automatic fixes (write-time + nightly tags)
EFFORTS = ("low", "medium", "high")
PROVIDERS = ("chatgpt", "address", "off")


class AIError(RuntimeError):
    pass


class AISettings:
    def __init__(self, data: Path):
        self.data = Path(data)
        self.db = self.data / "console.db"
        self.key = _master_key(self.data)
        self._lock = threading.Lock()
        self._models_cache: tuple[float, list] = (0.0, [])
        with self._con() as con:
            con.execute("CREATE TABLE IF NOT EXISTS ai_settings(key TEXT PRIMARY KEY, value TEXT, encrypted INTEGER, updated INTEGER)")
            con.commit()

    @contextmanager
    def _con(self):
        con = sqlite3.connect(self.db, timeout=10)
        try:
            yield con
        finally:
            con.close()

    def get(self, key: str) -> str:
        with self._con() as con:
            r = con.execute("SELECT value, encrypted FROM ai_settings WHERE key=?", (key,)).fetchone()
        if not r:
            return DEFAULTS.get(key, "")
        return decrypt(self.key, r[0]) if r[1] else r[0]

    def set(self, key: str, value: str):
        enc = key in SECRET
        with self._lock, self._con() as con:
            if value == "" and enc:
                con.execute("DELETE FROM ai_settings WHERE key=?", (key,))
            else:
                con.execute("INSERT OR REPLACE INTO ai_settings VALUES(?,?,?,?)",
                            (key, encrypt(self.key, value) if enc else value, int(enc), int(time.time())))
            con.commit()

    def host_id(self) -> str:
        """ext_agent_host_id: one stable id for this brain (OpenAI: distinct per host, reused for the same host)."""
        h = self.get("host_id")
        if not h.startswith("urn:uuid:"):                    # v0.19.2: OpenAI wants a URN UUID (a "brain-<hex>" id is refused)
            import uuid
            h = f"urn:uuid:{uuid.uuid4()}"
            self.set("host_id", h)
        return h

    # ── ChatGPT ──────────────────────────────────────────────────────────────────────────────────────────
    def creds(self) -> dict | None:
        raw = self.get("chatgpt_creds")
        return json.loads(raw) if raw else None

    def chatgpt_start(self) -> str:
        c = self.creds() or {}
        url, pending = chatgpt.start(self.host_id(), c.get("client_id", ""), c.get("id_token", ""))
        self.set("chatgpt_pending", json.dumps(pending))
        return url

    def chatgpt_finish(self, pasted: str, verify=True) -> dict:
        raw = self.get("chatgpt_pending")
        if not raw:
            raise AIError("no sign-in in progress — click Connect ChatGPT first")
        pending = json.loads(raw)
        if time.time() - pending["created"] > 900:
            self.set("chatgpt_pending", "")
            raise AIError("that sign-in is older than 15 minutes — click Connect ChatGPT again")
        try:
            creds = chatgpt.finish(pending, pasted, verify=verify)
        except chatgpt.ChatGPTError as e:
            raise AIError(str(e)) from None
        self.set("chatgpt_creds", json.dumps(creds))
        self.set("chatgpt_pending", "")
        self._models_cache = (0.0, [])
        return creds

    def chatgpt_disconnect(self):
        self.set("chatgpt_creds", "")
        self.set("chatgpt_pending", "")
        if self.get("provider") == "chatgpt":
            self.set("provider", "off")

    def session(self) -> chatgpt.Session | None:
        c = self.creds()
        return chatgpt.Session(c, lambda new: self.set("chatgpt_creds", json.dumps(new))) if c else None

    def chatgpt_models(self) -> list[dict]:
        if time.time() - self._models_cache[0] < 3600:
            return self._models_cache[1]
        s = self.session()
        models = s.models() if s else []
        self._models_cache = (time.time(), models)
        return models

    # ── the public view (never secrets) ──────────────────────────────────────────────────────────────────
    def view(self) -> dict:
        c = self.creds()
        return {"provider": self.get("provider"), "model": self.get("model"), "url": self.get("url"),
                "has_key": bool(self.get("ai_key")), "budget_tokens": int(self.get("budget_tokens") or 0),
                "include_private": self.get("include_private") == "on", "curate_at": self.get("curate_at"),
                "effort": self.get("effort"), "attention": self.get("attention"), "autofix": self.get("autofix") != "off",
                "chatgpt": ({"connected": True, "account": c.get("account", ""), "since": c.get("connected")}
                            if c else {"connected": False})}

    def update(self, body: dict):
        if "provider" in body:
            if body["provider"] not in PROVIDERS:
                raise AIError(f"provider: one of {', '.join(PROVIDERS)}")
            if body["provider"] == "chatgpt" and not self.creds():
                raise AIError("connect ChatGPT first")
            self.set("provider", body["provider"])
        for k in ("model", "url", "curate_at"):
            if k in body:
                self.set(k, str(body[k]).strip())
        if "budget_tokens" in body:
            n = int(body["budget_tokens"])
            if not 5000 <= n <= 5_000_000:
                raise AIError("daily cap: between 5,000 and 5,000,000 tokens")
            self.set("budget_tokens", str(n))
        if "attention" in body:
            if body["attention"] not in ("quiet", "normal", "thorough"):
                raise AIError("attention: quiet, normal or thorough")
            self.set("attention", body["attention"])
        if "autofix" in body:                      # v0.25.0: safe automatic fixes on/off
            self.set("autofix", "on" if body["autofix"] in (True, "on", "true", 1) else "off")
        if "effort" in body:
            if body["effort"] not in EFFORTS:
                raise AIError(f"thinking: one of {', '.join(EFFORTS)}")
            self.set("effort", body["effort"])
        if "include_private" in body:
            self.set("include_private", "on" if body["include_private"] else "off")
        if body.get("ai_key") is not None and body.get("ai_key") != "":
            self.set("ai_key", str(body["ai_key"]).strip())
        if body.get("clear_key"):
            self.set("ai_key", "")


class Model:
    """What the curator talks to: ask(instructions, text) → (reply, usage {input_tokens, output_tokens})."""

    def __init__(self, settings: AISettings):
        self.s = settings
        self.provider, self.name = settings.get("provider"), settings.get("model")
        if self.provider == "off":
            raise AIError("no AI model is set (console → Settings → AI model)")
        if not self.name:
            raise AIError("pick a model (console → Settings → AI model)")

    def ask(self, instructions: str, text: str) -> tuple[str, dict]:
        if self.provider == "chatgpt":
            sess = self.s.session()
            if not sess:
                raise AIError("ChatGPT isn't connected")
            try:
                out, usage = sess.respond(self.name, instructions, text, effort=self.s.get("effort"))
            except chatgpt.ChatGPTError as e:
                raise AIError(str(e) + (f" [{e.code}]" if e.code else "")) from None
            return out, {"input_tokens": usage.get("input_tokens", 0), "output_tokens": usage.get("output_tokens", 0)}
        url = self.s.get("url").rstrip("/")
        if not url:
            raise AIError("set the model address (console → Settings → AI model)")
        body = {"model": self.name, "messages": [{"role": "system", "content": instructions},
                                                 {"role": "user", "content": text}], "stream": False}
        key = self.s.get("ai_key")
        req = urllib.request.Request(url + "/chat/completions", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": "brain-curator/1",
                                              **({"Authorization": f"Bearer {key}"} if key else {})})
        try:
            with urllib.request.urlopen(req, timeout=900) as r:
                d = json.load(r)
        except urllib.error.HTTPError as e:
            raise AIError(f"the model address refused ({e.code})") from None
        except (urllib.error.URLError, OSError) as e:
            raise AIError(f"can't reach the model address ({e})") from None
        u = d.get("usage") or {}
        return (d["choices"][0]["message"]["content"] or "",
                {"input_tokens": u.get("prompt_tokens", 0), "output_tokens": u.get("completion_tokens", 0)})


def test(settings: AISettings) -> dict:
    t0 = time.time()
    try:
        out, usage = Model(settings).ask("Reply with exactly one word.", "Say OK.")
        return {"ok": True, "reply": out.strip()[:80], "usage": usage, "seconds": round(time.time() - t0, 1)}
    except AIError as e:
        return {"ok": False, "error": str(e)}
