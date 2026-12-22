"""Sign in with ChatGPT for the curator (v0.19.0, brain D-0069; OpenAI's open-source / self-hosted program, F-0098).

The owner's ChatGPT plan pays for the curator's model calls — no API key. OpenAI's flow, exactly as documented
(developers.openai.com/siwc/token-sharing-open-source):
  1. authorize: browser → https://auth.openai.com/api/accounts/authorize with client_id=dynamic_agent_client (first time)
     or the issued oaiapp_… id, a loopback redirect http://127.0.0.1:1455/auth/callback, PKCE S256, state, nonce,
     ext_agent_host_id (stable per brain), scope "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct",
     resource https://api.openai.com/v1.
  2. The brain runs on a server, so nothing listens on the owner's 127.0.0.1: the browser lands on a "can't connect" page
     whose ADDRESS holds code + state (+ client_id). The owner pastes that address into the console; the brain — which holds
     the PKCE verifier — exchanges it. The code alone is useless to anyone else.
  3. token: POST form grant_type=authorization_code (client_id, code, code_verifier, redirect_uri, resource) → id/access/
     refresh tokens. The ID token is verified (JWKS signature, issuer, audience = client_id, expiry, nonce) and the
     chatgpt.tokens.use.direct scope must be granted.
  4. Access tokens last an hour; the brain refreshes (grant_type=refresh_token, client_id, refresh_token, resource; the refresh
     token rotates, 30-day life, renewed on every refresh) — serialised, newest token always saved.
  5. Inference: POST https://api.openai.com/v1/responses, Bearer access token, store:false, stream:true, `instructions`
     (no system items), no temperature/max_output_tokens. Models: GET /v1/models, keep visibility == "list".
The brain never sees the owner's ChatGPT conversations — OpenAI's program doesn't grant that.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

AUTH = "https://auth.openai.com/api/accounts/authorize"
TOKEN = "https://auth.openai.com/api/accounts/oauth/token"
ISSUER_DISCOVERY = "https://auth.openai.com/.well-known/openid-configuration"
API = "https://api.openai.com/v1"
REDIRECT = "http://127.0.0.1:1455/auth/callback"
SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
APP_NAME = "brain"
UA = "brain-curator/1"


class ChatGPTError(RuntimeError):
    def __init__(self, msg: str, code: str = ""):
        super().__init__(msg)
        self.code = code


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64u_dec(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def start(host_id: str, client_id: str = "", id_token_hint: str = "") -> tuple[str, dict]:
    """→ (the URL to open, the pending state to keep server-side until the owner pastes the address back)."""
    verifier = _b64u(secrets.token_bytes(48))
    pending = {"state": _b64u(secrets.token_bytes(24)), "nonce": _b64u(secrets.token_bytes(24)), "verifier": verifier,
               "client_id": client_id, "created": int(time.time())}
    q = {"client_id": client_id or "dynamic_agent_client", "ext_agent_host_id": host_id, "response_type": "code",
         "redirect_uri": REDIRECT, "scope": SCOPE, "resource": API, "state": pending["state"], "nonce": pending["nonce"],
         "code_challenge_method": "S256", "code_challenge": _b64u(hashlib.sha256(verifier.encode()).digest())}
    if client_id and id_token_hint:
        q["id_token_hint"] = id_token_hint
    elif not client_id:
        q["agent_name_hint"] = APP_NAME
    return AUTH + "?" + urllib.parse.urlencode(q), pending


def parse_callback(pasted: str) -> dict:
    """The address the browser landed on → its query (code, state, client_id, error…)."""
    s = (pasted or "").strip()
    if "?" not in s:
        raise ChatGPTError("paste the whole address from the browser's address bar (it starts with http://127.0.0.1:1455/…)")
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(s).query))
    if not q.get("state"):
        raise ChatGPTError("that address has no sign-in result in it — paste the address of the page you landed on")
    return q


def _post_form(url: str, form: dict, timeout=30) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA,
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            body = json.load(e)
        except ValueError:
            body = {}
        raise ChatGPTError(f"OpenAI refused ({e.code}): {body.get('error_description') or body.get('error') or ''}".strip(),
                           body.get("error", "")) from None


def _verify_id_token(id_token: str, client_id: str, nonce: str) -> dict:
    """Signature (RS256 against OpenAI's published keys), issuer, audience, expiry, nonce."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    h64, p64, s64 = id_token.split(".")
    header, claims = json.loads(_b64u_dec(h64)), json.loads(_b64u_dec(p64))
    disc = json.load(urllib.request.urlopen(urllib.request.Request(ISSUER_DISCOVERY, headers={"User-Agent": UA}), timeout=20))
    keys = json.load(urllib.request.urlopen(urllib.request.Request(disc["jwks_uri"], headers={"User-Agent": UA}), timeout=20))
    jwk = next((k for k in keys.get("keys", []) if k.get("kid") == header.get("kid")), None)
    if not jwk or header.get("alg") != "RS256":
        raise ChatGPTError("the sign-in token isn't signed with a key OpenAI publishes")
    pub = rsa.RSAPublicNumbers(int.from_bytes(_b64u_dec(jwk["e"]), "big"), int.from_bytes(_b64u_dec(jwk["n"]), "big")).public_key()
    try:
        pub.verify(_b64u_dec(s64), f"{h64}.{p64}".encode(), padding.PKCS1v15(), hashes.SHA256())
    except Exception:
        raise ChatGPTError("the sign-in token's signature doesn't check out") from None
    aud = claims.get("aud")
    if claims.get("iss") != disc.get("issuer") or client_id not in (aud if isinstance(aud, list) else [aud]):
        raise ChatGPTError("the sign-in token was issued for someone else")
    if claims.get("exp", 0) < time.time() - 60 or claims.get("nonce") != nonce:
        raise ChatGPTError("the sign-in token is expired or doesn't belong to this sign-in — start again")
    return claims


def finish(pending: dict, pasted: str, verify=True) -> dict:
    """Exchange the pasted callback for credentials (the dict the brain stores, encrypted)."""
    q = parse_callback(pasted)
    if q.get("state") != pending["state"]:
        raise ChatGPTError("this address belongs to a different sign-in — click Connect again")
    if q.get("error"):
        raise ChatGPTError("sign-in was cancelled" if q["error"] == "access_denied" else f"sign-in failed: {q['error']}")
    client_id = pending.get("client_id") or q.get("client_id", "")
    if pending.get("client_id") and q.get("client_id") and q["client_id"] != pending["client_id"]:
        raise ChatGPTError("the sign-in came back for a different app registration — start again")
    if not client_id.startswith("oaiapp_") or not q.get("code"):
        raise ChatGPTError("the address is missing the sign-in code — paste the full address")
    tok = _post_form(TOKEN, {"grant_type": "authorization_code", "client_id": client_id, "code": q["code"],
                             "code_verifier": pending["verifier"], "redirect_uri": REDIRECT, "resource": API})
    scopes = (tok.get("scope") or "").split()
    if "chatgpt.tokens.use.direct" not in scopes:
        raise ChatGPTError("ChatGPT didn't grant plan usage (chatgpt.tokens.use.direct) — try again, and allow it")
    claims = _verify_id_token(tok["id_token"], client_id, pending["nonce"]) if verify else {}
    return {"client_id": client_id, "access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
            "id_token": tok.get("id_token", ""), "expires_at": int(time.time()) + int(tok.get("expires_in", 3600)),
            "scopes": scopes, "account": claims.get("email", ""), "sub": claims.get("sub", ""),
            "connected": int(time.time())}


class Session:
    """A connected ChatGPT plan: refreshes itself (serialised; the rotating refresh token is saved every time)."""

    def __init__(self, creds: dict, save):
        self.creds, self._save, self._lock = dict(creds), save, threading.Lock()

    def token(self) -> str:
        with self._lock:
            if self.creds["expires_at"] - time.time() < 300:
                tok = _post_form(TOKEN, {"grant_type": "refresh_token", "client_id": self.creds["client_id"],
                                         "refresh_token": self.creds["refresh_token"], "resource": API})
                self.creds.update(access_token=tok["access_token"],
                                  refresh_token=tok.get("refresh_token", self.creds["refresh_token"]),
                                  expires_at=int(time.time()) + int(tok.get("expires_in", 3600)),
                                  scopes=(tok.get("scope") or " ".join(self.creds.get("scopes", []))).split())
                self._save(self.creds)
            return self.creds["access_token"]

    def _get(self, path: str) -> dict:
        req = urllib.request.Request(API + path, headers={"Authorization": f"Bearer {self.token()}", "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def models(self) -> list[dict]:
        d = self._get("/models")
        rows = d.get("models") or d.get("data") or []
        return [{"slug": m.get("slug") or m.get("id"), "name": m.get("display_name") or m.get("slug") or m.get("id")}
                for m in rows if m.get("visibility", "list") == "list"]

    def respond(self, model: str, instructions: str, text: str, timeout=600, effort: str = "") -> tuple[str, dict]:
        """One Responses call (store:false, stream:true) → (output text, usage). effort = how hard a reasoning model thinks
        (low / medium / high) — its thinking counts toward the plan's usage too."""
        body = {"model": model, "instructions": instructions, "store": False, "stream": True,
                "input": [{"role": "user", "content": text}]}
        if effort:
            body["reasoning"] = {"effort": effort}
        req = urllib.request.Request(API + "/responses", data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {self.token()}", "Content-Type": "application/json",
                                              "Accept": "text/event-stream", "User-Agent": UA})
        out, usage = [], {}
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                for raw in r:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    ev = json.loads(data)
                    t = ev.get("type", "")
                    if t == "response.output_text.delta":
                        out.append(ev.get("delta", ""))
                    elif t == "response.completed":
                        usage = (ev.get("response") or {}).get("usage") or {}
                    elif t in ("response.failed", "error"):
                        err = (ev.get("response") or {}).get("error") or ev.get("error") or {}
                        raise ChatGPTError(err.get("message", "the model call failed"), err.get("code", ""))
        except urllib.error.HTTPError as e:
            try:
                err = json.load(e).get("error") or {}
            except ValueError:
                err = {}
            raise ChatGPTError(f"OpenAI refused ({e.code}): {err.get('message', '')}", err.get("code", "")) from None
        return "".join(out), usage
