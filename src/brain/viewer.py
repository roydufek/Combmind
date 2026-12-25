"""The chat viewer + console (brain v2.4 → v0.14.0): browse + search the conversation archive; records, preferences and
settings for the signed-in owner.

Sign-in is built in (v0.14.0, brain.auth): first-time setup with a one-time code, password and/or single sign-on (OIDC, set
up in Settings). BRAIN_VIEWER_AUTH=proxy instead trusts a reverse proxy that already signs people in (forward-auth): the
viewer is then read-only plus console writes from the same origin. Served on its own internal port (8791) — publish it only
behind TLS. Keyset pagination everywhere; the page renders a window of messages around an anchor and loads more on scroll.
"""
from __future__ import annotations

import html
import json
import os
import re
from pathlib import Path
from urllib.parse import quote, urlparse

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import archive, auth as authmod, connections as connmod, console
from .records import RecordError
from . import __version__ as _VERSION

SHA = re.compile(r"^[0-9a-f]{64}$")
HERE = Path(__file__).parent
PAGE = (HERE / "viewer.html").read_text(encoding="utf-8")
CONSOLE = (HERE / "console.html").read_text(encoding="utf-8")
ICONS = {"favicon.ico": ("image/x-icon", (HERE / "favicon.ico").read_bytes()),
         "favicon.svg": ("image/svg+xml", (HERE / "favicon.svg").read_bytes()),
         "ui.css": ("text/css; charset=utf-8", (HERE / "ui.css").read_bytes()),      # the shared design system (v0.15.0)
         "fonts/InterVariable.woff2": ("font/woff2", (HERE / "InterVariable.woff2").read_bytes()),  # Inter, SIL OFL 1.1
         # v0.29.0: installable app (PWA) — docs/ui-brand.md → Installable app
         **{n: ("image/png", (HERE / n).read_bytes()) for n in ("icon-192.png", "icon-512.png", "icon-maskable-512.png",
                                                                "apple-touch-icon.png")},
         "manifest.webmanifest": ("application/manifest+json", json.dumps({
             "name": "Combmind", "short_name": "Combmind", "description": "Your team's memory — every agent, one brain.",
             "start_url": "/console", "scope": "/", "display": "standalone",
             "background_color": "#1c1c1f", "theme_color": "#1c1c1f",
             "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                       {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                       {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}]},
             indent=1).encode())}
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
           "Referrer-Policy": "same-origin",
           "Content-Security-Policy": "default-src 'self'; img-src 'self'; style-src 'self' 'unsafe-inline'; "
                                      "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self' https:"}
PUBLIC = {"/manifest.webmanifest", "/icon-192.png", "/icon-512.png", "/icon-maskable-512.png", "/apple-touch-icon.png",
          "/favicon.ico", "/favicon.svg", "/ui.css", "/fonts/InterVariable.woff2", "/healthz", "/login", "/setup", "/logout", "/auth/oidc/start", "/auth/oidc/callback"}


def _auth_page(title: str, body: str) -> HTMLResponse:
    """Setup / sign-in pages — the same design system as the app (ui.css)."""
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{html.escape(title if "Combmind" in title else f"{title} · Combmind")}</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml"><link rel="stylesheet" href="/ui.css?v={_VERSION}">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta name="apple-mobile-web-app-title" content="Combmind"><meta name="mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#f7f7f5" media="(prefers-color-scheme: light)"><meta name="theme-color" content="#1c1c1f" media="(prefers-color-scheme: dark)">
</head>
<body><div class="auth">{body}</div></body></html>""", headers=HEADERS)


def _field(label: str, name: str, kind: str = "text", auto: str = "", value: str = "") -> str:
    return (f'<label class="field"><span>{html.escape(label)}</span><input name="{name}" type="{kind}" '
            f'autocomplete="{auto or "off"}" value="{html.escape(value)}" required></label>')


def build_viewer(data: Path, owner: str = "", recs=None, index=None, embedder=None, auth=None, jobs=None,
                 conns=None, ai_settings=None, proposals=None) -> Starlette:
    owner = owner.strip()
    mode = os.environ.get("BRAIN_VIEWER_AUTH", "builtin").strip().lower()
    if mode not in ("builtin", "proxy"):
        raise SystemExit("BRAIN_VIEWER_AUTH must be builtin or proxy")
    auth = auth or (authmod.Auth(data) if mode == "builtin" else None)
    base_url = os.environ.get("BRAIN_VIEWER_URL", "").strip().rstrip("/")
    secure_cookie = base_url.startswith("https://")
    title = f"Combmind — {owner}'s conversations" if owner else "Combmind — conversations"
    owner_json = json.dumps(owner or "you").replace("<", "\\u003c")
    from . import __version__
    v = f'href="/ui.css?v={__version__}"'                       # a new release always loads its own styles (no stale cache)
    page_html = PAGE.replace("{{TITLE}}", html.escape(title)).replace("{{OWNER_JSON}}", owner_json).replace('href="/ui.css"', v)
    console_html = CONSOLE.replace("{{TITLE}}", html.escape(f"Combmind — {owner}" if owner else "Combmind")).replace(
        "{{OWNER_JSON}}", owner_json).replace('href="/ui.css"', v)

    def con():
        return archive.db(data)

    def private() -> set[str]:
        if index is not None:
            return set(index.private)                            # v0.14.0: the brain's settings ∪ legacy lists
        m = data / "sources" / "manifest.json"
        try:
            return set(json.loads(m.read_text(encoding="utf-8")).get("private", []))
        except (OSError, ValueError):
            return {"health"}                                    # fail closed: hide the known private project

    def flag(request, name):
        return request.query_params.get(name, "") in ("1", "true", "yes")

    def num(request, name):
        v = request.query_params.get(name)
        return int(v) if v and v.lstrip("-").isdigit() else None

    def ip(request) -> str:
        return (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                or (request.client.host if request.client else ""))

    def base(request) -> str:
        return base_url or str(request.base_url).rstrip("/")

    def set_cookie(resp: Response, token: str):
        resp.set_cookie(authmod.COOKIE, token, max_age=authmod.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                        secure=secure_cookie, path="/")
        return resp

    # ── the guard ───────────────────────────────────────────────────────────────────────────────────
    def who(request):
        """The signed-in user (dict) or None. Proxy mode: whoever the proxy let through."""
        if mode == "proxy":
            name = request.headers.get("remote-user") or request.headers.get("x-forwarded-user") or "owner"
            return {"username": name, "role": "owner", "csrf": None, "via": "proxy"}
        return auth.session(request.cookies.get(authmod.COOKIE))

    def guard(handler, write=False):
        async def wrapped(request: Request):
            if mode == "builtin" and auth.needs_setup():
                return (JSONResponse({"error": "setup needed"}, 401) if request.url.path.startswith("/api/")
                        else RedirectResponse("/setup", 303))
            user = who(request)
            if not user:
                return (JSONResponse({"error": "signed out"}, 401) if request.url.path.startswith("/api/")
                        else RedirectResponse("/login?next=" + quote(request.url.path), 303))
            if write:
                if mode == "builtin":
                    if request.headers.get("x-csrf-token", "") != user["csrf"]:
                        return JSONResponse({"error": "bad CSRF token — reload the page"}, 403)
                else:
                    origin = request.headers.get("origin") or request.headers.get("referer") or ""
                    if urlparse(origin).netloc != request.url.netloc:
                        return JSONResponse({"error": "cross-site write refused"}, 403)
            request.state.user = user
            try:
                return await handler(request)
            except (RecordError, authmod.AuthError) as e:
                return JSONResponse({"error": str(e)}, 400)
        return wrapped

    # ── pages ───────────────────────────────────────────────────────────────────────────────────────
    async def page(request: Request):
        return HTMLResponse(page_html, headers=HEADERS)

    async def console_page(request: Request):
        return HTMLResponse(console_html, headers=HEADERS)

    def safe_next(n: str | None) -> str:
        return n if n and n.startswith("/") and not n.startswith("//") else "/"

    async def setup(request: Request):
        if mode != "builtin" or not auth.needs_setup():
            return RedirectResponse("/login", 303)
        err = ""
        if request.method == "POST":
            f = await request.form()
            if f.get("password") != f.get("password2"):
                err = "the passwords differ"
            else:
                try:
                    user = auth.setup(str(f.get("code", "")), str(f.get("username", "")), str(f.get("password", "")))
                    token = auth.new_session(user, ip(request), request.headers.get("user-agent", ""), "setup")
                    return set_cookie(RedirectResponse("/console#/settings", 303), token)
                except authmod.AuthError as e:
                    err = str(e)
        return _auth_page("Set up Combmind", f"""<form method="post" class="card"><img class="logo" src="/favicon.svg" alt="">
<h1>Set up Combmind</h1><p>Create the owner account. The one-time setup code is in its data folder:
<code>setup-code.txt</code> — e.g. <code>docker exec brain cat /data/setup-code.txt</code>.</p>
{_field("Setup code", "code")}{_field("Username", "username", auto="username")}
{_field(f"Password — at least {authmod.MIN_PASSWORD} characters", "password", "password", "new-password")}
{_field("Password again", "password2", "password", "new-password")}
<button>Create the owner account</button>{f'<div class="err">{html.escape(err)}</div>' if err else ''}</form>""")

    async def login(request: Request):
        if mode != "builtin":
            return RedirectResponse("/", 303)
        if auth.needs_setup():
            return RedirectResponse("/setup", 303)
        nxt = safe_next(request.query_params.get("next"))
        err = request.query_params.get("error", "")
        if request.method == "POST":
            f = await request.form()
            nxt = safe_next(str(f.get("next", "/")))
            try:
                user = auth.login(str(f.get("username", "")), str(f.get("password", "")), ip(request))
                token = auth.new_session(user, ip(request), request.headers.get("user-agent", ""), "password")
                return set_cookie(RedirectResponse(nxt, 303), token)
            except authmod.AuthError as e:
                err = str(e)
        s = auth.oidc_settings()
        sso = (f'<a class="btn" href="/auth/oidc/start?next={quote(nxt)}">{html.escape(s["oidc_label"] or "Sign in with single sign-on")}</a>'
               if s["oidc_enabled"] == "on" else "")
        pw = "" if s["password_login"] == "off" else f"""{_field("Username", "username", auto="username")}
{_field("Password", "password", "password", "current-password")}
<input type="hidden" name="next" value="{html.escape(nxt)}"><button{' class="ghost"' if sso else ''}>Sign in</button>"""
        between = '<div class="or">or with a password</div>' if sso and pw else ""
        return _auth_page("Sign in", f"""<form method="post" class="card"><img class="logo" src="/favicon.svg" alt="">
<h1>Welcome back</h1><p>{html.escape(f"{owner}'s Combmind" if owner else "Combmind")} — sign in to continue.</p>
{sso}{between}{pw}{f'<div class="err">{html.escape(err)}</div>' if err else ''}</form>""")

    async def logout(request: Request):
        if mode == "builtin":
            auth.end_session(request.cookies.get(authmod.COOKIE))
        resp = RedirectResponse("/login", 303)
        resp.delete_cookie(authmod.COOKIE, path="/")
        return resp

    async def oidc_start(request: Request):
        try:
            url = auth.oidc_start(base(request) + "/auth/oidc/callback", safe_next(request.query_params.get("next")))
        except Exception as e:
            return RedirectResponse("/login?error=" + quote(f"single sign-on: {e}"), 303)
        return RedirectResponse(url, 303)

    async def oidc_callback(request: Request):
        q = request.query_params
        if q.get("error"):
            return RedirectResponse("/login?error=" + quote(f"the provider said: {q.get('error_description') or q['error']}"), 303)
        try:
            user, nxt = auth.oidc_finish(q.get("state", ""), q.get("code", ""), base(request) + "/auth/oidc/callback")
        except Exception as e:
            return RedirectResponse("/login?error=" + quote(str(e)), 303)
        token = auth.new_session(user, ip(request), request.headers.get("user-agent", ""), "sso")
        return set_cookie(RedirectResponse(safe_next(nxt), 303), token)

    # ── archive API (read) ──────────────────────────────────────────────────────────────────────────
    async def projects(request: Request):
        c = con()
        try:
            rows = c.execute("SELECT project, count(*), max(ended) FROM threads WHERE kind='main' GROUP BY project "
                             "ORDER BY max(ended) DESC").fetchall()
        finally:
            c.close()
        priv = private()
        show = flag(request, "private")
        return JSONResponse([{"project": p, "threads": n, "last": e, "private": p in priv} for p, n, e in rows
                             if show or not (p in priv or any(p.startswith(x + "-") for x in priv))])

    async def threads(request: Request):
        q = request.query_params
        c = con()
        try:
            cat = q.get("category")
            out = archive.threads(c, q.get("q", ""), q.get("project") or None, private(), flag(request, "private"),
                                  q.get("before") or None, min(num(request, "limit") or 60, 200),
                                  None if flag(request, "all_kinds") else "main",
                                  cat if cat in archive.CATEGORIES else None)
        finally:
            c.close()
        return JSONResponse(out)

    async def counts(request: Request):
        q = request.query_params
        c = con()
        try:
            out = archive.category_counts(c, q.get("q", ""), q.get("project") or None, private(), flag(request, "private"))
        finally:
            c.close()
        return JSONResponse(out)

    async def thread(request: Request):
        c = con()
        try:
            r = c.execute("SELECT id, title, project, started, ended, n, source, kind, parent, host, category, task FROM threads "
                          "WHERE id=?", (request.path_params["tid"],)).fetchone()
        finally:
            c.close()
        if not r:
            return JSONResponse({"error": "no such thread"}, 404)
        keys = ("id", "title", "project", "started", "ended", "n", "source", "kind", "parent", "host", "category", "task")
        return JSONResponse(dict(zip(keys, r)))

    async def messages(request: Request):
        c = con()
        try:
            out = archive.window(c, request.query_params.get("thread", ""), num(request, "around"), num(request, "after"),
                                 num(request, "before"), min(num(request, "limit") or 100, 300))
        finally:
            c.close()
        return JSONResponse(out)

    async def search(request: Request):
        q = request.query_params
        if not q.get("q", "").strip():
            return JSONResponse([])
        c = con()
        try:                                                     # v0.14.0: keyword + meaning, like the agents get
            out = archive.hybrid_search(c, q["q"], min(num(request, "limit") or 50, 200), private(), flag(request, "private"),
                                        q.get("project") or None)
        finally:
            c.close()
        return JSONResponse(out)

    async def image(request: Request):
        sha = request.path_params["sha"]
        if not SHA.match(sha):
            return Response(status_code=404)
        folder = data / "archive" / "img" / sha[:2]
        for f in folder.glob(f"{sha}.*"):
            return FileResponse(f, headers={"Cache-Control": "private, max-age=31536000, immutable"})
        return Response(status_code=404)

    async def icon(request: Request):
        kind, body = ICONS[request.url.path.lstrip("/")]
        return Response(body, media_type=kind, headers={"Cache-Control": "public, max-age=86400"})

    async def healthz(request: Request):
        return JSONResponse({"ok": True})

    # ── console API ─────────────────────────────────────────────────────────────────────────────────
    def need(x, what):
        if x is None:
            raise RecordError(f"{what} isn't available in this viewer")
        return x

    async def me(request: Request):
        u = request.state.user
        return JSONResponse({"username": u["username"], "role": u.get("role"), "csrf": u.get("csrf"), "mode": mode,
                             "owner": owner, "via": u.get("via")})

    async def records_list(request: Request):
        return JSONResponse(console.list_records(need(recs, "records"), dict(request.query_params), index))

    async def records_facets(request: Request):
        return JSONResponse(console.facets(need(recs, "records")))

    async def record_get(request: Request):
        r = need(recs, "records").get(request.path_params["rid"])
        return JSONResponse(r or {"error": "no such record"}, 200 if r else 404)

    async def record_amend(request: Request):
        return JSONResponse(console.amend(need(recs, "records"), request.path_params["rid"], await request.json(),
                                          request.state.user))

    async def record_resolve(request: Request):
        return JSONResponse(console.resolve(need(recs, "records"), request.path_params["rid"], await request.json(),
                                            request.state.user, owner or "the owner"))

    async def record_create(request: Request):
        return JSONResponse(console.create(need(recs, "records"), await request.json(), request.state.user,
                                           owner or "the owner"))

    async def projects_settings(request: Request):
        return JSONResponse(console.projects(need(recs, "records"), need(index, "the index")))

    async def project_set(request: Request):
        return JSONResponse(console.set_project(need(recs, "records"), request.path_params["name"], await request.json(),
                                                request.state.user, owner or "the owner"))

    async def inventory(request: Request):
        return JSONResponse(console.inventory(need(index, "the index"), need(recs, "records")))

    async def health(request: Request):
        return JSONResponse(console.health(need(recs, "records"), need(index, "the index"), embedder, data, jobs))

    async def queue_get(request: Request):            # v0.25.1: "Needs you" — the owner's decisions (brain D-0226)
        from . import queue as q
        its = q.items(need(recs, "records"), data, proposals=proposals, with_cards=True)
        return JSONResponse({"items": its[:300], "total": len(its)})

    async def queue_act(request: Request):
        from . import queue as q
        return JSONResponse(q.act(need(recs, "records"), await request.json(), request.state.user, owner or "the owner",
                                  proposals=proposals))

    async def queue_apply(request: Request):          # v0.28.0 (D-0416): "Apply recommendations"
        from . import queue as q
        body = await request.json() if await request.body() else {}
        ids = set(body.get("ids") or []) or None
        return JSONResponse(q.apply_recommended(need(recs, "records"), data, request.state.user, owner or "the owner",
                                                proposals=proposals, ids=ids))

    async def jobs_status(request: Request):          # v0.24.13: just the jobs (the Health page polls this while one runs)
        return JSONResponse(jobs.status() if jobs is not None else {})

    # ── connections (v0.17.0): pairing requests are approved HERE, by a signed-in owner — never by an agent ──────────
    def _conns():
        if conns is None:
            raise authmod.AuthError("connections aren't available on this install")
        return conns

    async def connections_get(request: Request):
        c = _conns()
        b = base_url or str(request.base_url).rstrip("/")
        return JSONResponse({"connections": c.list(), "pending": c.pending(), "awaiting": c.awaiting(),
                             "audit": c.audit_log(12), "base_url": b,
                             "agents_md": b + "/agents.md", "scopes": list(connmod.SCOPES)})

    async def connection_pair(request: Request):
        body = await request.json()
        try:
            return JSONResponse(_conns().decide(request.path_params["code"], bool(body.get("approve")),
                                                request.state.user["username"], body.get("scopes")))
        except connmod.ConnError as e:
            return JSONResponse({"error": str(e)}, 400)

    async def connection_revoke(request: Request):
        try:
            return JSONResponse({"revoked": _conns().revoke(request.path_params["cid"], request.state.user["username"])})
        except connmod.ConnError as e:
            return JSONResponse({"error": str(e)}, 400)

    async def connection_scopes(request: Request):      # v0.26.0: change an existing connection's access
        body = await request.json()
        try:
            return JSONResponse(_conns().set_scopes(request.path_params["cid"], body.get("scopes") or [],
                                                    request.state.user["username"]))
        except connmod.ConnError as e:
            return JSONResponse({"error": str(e)}, 400)

    async def connection_rename(request: Request):
        body = await request.json()
        try:
            return JSONResponse(_conns().rename(request.path_params["cid"], str(body.get("name", "")),
                                                request.state.user["username"]))
        except connmod.ConnError as e:
            return JSONResponse({"error": str(e)}, 400)

    # ── AI model (v0.19.0, D-0069): which AI the curator uses; the ChatGPT sign-in happens here ─────────────────────
    def _ai():
        if ai_settings is None:
            raise authmod.AuthError("AI settings aren't available on this install")
        return ai_settings

    def _ai_call(fn):
        from .ai import AIError
        try:
            return JSONResponse(fn())
        except AIError as e:
            return JSONResponse({"error": str(e)}, 400)

    async def ai_get(request: Request):
        import asyncio
        a = _ai()
        v = a.view()
        if v["chatgpt"]["connected"]:
            try:
                v["chatgpt"]["models"] = await asyncio.to_thread(a.chatgpt_models)
            except Exception as e:                                  # noqa: BLE001 — shown, never fatal
                v["chatgpt"]["models_error"] = str(e)[:200]
        try:
            v["runs"] = json.loads((data / "curator.json").read_text(encoding="utf-8")).get("runs", [])[:7]
        except (OSError, ValueError):
            v["runs"] = []
        from .curator import Curator                       # v0.26.5 (D-0306): the daily cap, explained, with a suggestion
        v["cap"] = Curator(data, recs, a).cap_info()
        return JSONResponse(v)

    async def ai_set(request: Request):
        body = await request.json()
        return _ai_call(lambda: (_ai().update(body), _ai().view())[1])

    async def ai_chatgpt_start(request: Request):
        return _ai_call(lambda: {"url": _ai().chatgpt_start()})

    async def ai_chatgpt_finish(request: Request):
        import asyncio
        body = await request.json()
        a = _ai()

        def go():
            creds = a.chatgpt_finish(str(body.get("address", "")))
            return {"account": creds.get("account", ""), "connected": True}
        from .ai import AIError
        try:
            return JSONResponse(await asyncio.to_thread(go))
        except AIError as e:
            return JSONResponse({"error": str(e)}, 400)

    async def ai_chatgpt_disconnect(request: Request):
        return _ai_call(lambda: (_ai().chatgpt_disconnect(), {"disconnected": True})[1])

    async def ai_test(request: Request):
        import asyncio
        from . import ai as aimod
        return JSONResponse(await asyncio.to_thread(aimod.test, _ai()))

    async def job_run(request: Request):
        name = request.path_params["name"]
        if jobs is None or name not in jobs.enabled():
            return JSONResponse({"error": f"no job {name!r}"}, status_code=404)
        if not jobs.enabled()[name]:
            return JSONResponse({"error": f"{name} is off: its folder isn't mounted"}, status_code=400)
        return JSONResponse(jobs.start(name))          # v0.24.12: starts it and returns at once; Health shows it running

    async def job_stop(request: Request):              # v0.24.12: graceful stop (the curator)
        name = request.path_params["name"]
        if jobs is None or name not in jobs.enabled():
            return JSONResponse({"error": f"no job {name!r}"}, status_code=404)
        r = jobs.stop(name)
        return JSONResponse(r, status_code=400 if "error" in r else 200)

    async def security_get(request: Request):
        if mode != "builtin":
            return JSONResponse({"mode": mode})
        u = request.state.user
        user = auth.user(u["username"]) or {}
        return JSONResponse({"mode": mode, **auth.oidc_settings(), "redirect_uri": base(request) + "/auth/oidc/callback",
                             "user": {"username": u["username"], "source": user.get("source"), "email": user.get("email")},
                             "sessions": auth.sessions(u["id"]), "secret_key_from_env": bool(os.environ.get("BRAIN_SECRET_KEY")),
                             "viewer_url": base_url})

    async def security_set(request: Request):
        if mode != "builtin":
            return JSONResponse({"error": "sign-in is handled by your proxy"}, 400)
        b = await request.json()
        u = request.state.user
        for k in authmod.OIDC_KEYS:
            if k in b and k != "oidc_client_secret":
                auth.set_setting(k, str(b[k]).strip(), u["username"])
        if b.get("oidc_client_secret"):
            auth.set_setting("oidc_client_secret", str(b["oidc_client_secret"]).strip(), u["username"])
        if auth.setting("password_login", "on") == "off" and auth.setting("oidc_enabled") != "on":
            auth.set_setting("password_login", "on", u["username"])           # never lock everyone out
        return JSONResponse(auth.oidc_settings())

    async def security_test(request: Request):
        b = await request.json()
        try:
            d = auth.discovery(str(b.get("issuer", "")).strip(), fresh=True)
            return JSONResponse({"ok": True, "issuer": d["issuer"], "authorization_endpoint": d["authorization_endpoint"],
                                 "token_endpoint": d["token_endpoint"], "scopes": d.get("scopes_supported", []),
                                 "claims": d.get("claims_supported", [])})
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)})

    async def password_set(request: Request):
        b = await request.json()
        auth.set_password(request.state.user["username"], str(b.get("new", "")), str(b.get("current", "")))
        return JSONResponse({"ok": True})

    async def session_revoke(request: Request):
        u = request.state.user
        return JSONResponse({"revoked": auth.revoke(u["id"], request.path_params["sid"])})

    R = lambda path, fn, methods=("GET",), write=False: Route(path, guard(fn, write), methods=list(methods))
    return Starlette(routes=[
        R("/", page), R("/t/{tid}", page), R("/console", console_page),
        Route("/setup", setup, methods=["GET", "POST"]), Route("/login", login, methods=["GET", "POST"]),
        Route("/logout", logout, methods=["GET", "POST"]),
        Route("/auth/oidc/start", oidc_start), Route("/auth/oidc/callback", oidc_callback),
        R("/api/projects", projects), R("/api/threads", threads), R("/api/counts", counts), R("/api/thread/{tid}", thread),
        R("/api/messages", messages), R("/api/search", search), R("/img/{sha}", image),
        R("/api/me", me), R("/api/records", records_list), R("/api/records/facets", records_facets),
        R("/api/records/{rid}", record_get),
        R("/api/records", record_create, ["POST"], True), R("/api/records/{rid}/amend", record_amend, ["POST"], True),
        R("/api/records/{rid}/resolve", record_resolve, ["POST"], True),
        R("/api/settings/projects", projects_settings), R("/api/settings/projects/{name}", project_set, ["POST"], True),
        R("/api/inventory", inventory), R("/api/health", health), R("/api/jobs", jobs_status), R("/api/queue", queue_get), R("/api/queue/act", queue_act, ["POST"], True), R("/api/queue/apply-recommended", queue_apply, ["POST"], True), R("/api/jobs/{name}/run", job_run, ["POST"], True), R("/api/jobs/{name}/stop", job_stop, ["POST"], True),
        R("/api/ai", ai_get), R("/api/ai", ai_set, ["POST"], True), R("/api/ai/test", ai_test, ["POST"], True),
        R("/api/ai/chatgpt/start", ai_chatgpt_start, ["POST"], True),
        R("/api/ai/chatgpt/finish", ai_chatgpt_finish, ["POST"], True),
        R("/api/ai/chatgpt/disconnect", ai_chatgpt_disconnect, ["POST"], True),
        R("/api/connections", connections_get), R("/api/connections/pair/{code}", connection_pair, ["POST"], True),
        R("/api/connections/{cid}/revoke", connection_revoke, ["POST"], True),
        R("/api/connections/{cid}/rename", connection_rename, ["POST"], True),
        R("/api/connections/{cid}/scopes", connection_scopes, ["POST"], True),
        R("/api/settings/security", security_get), R("/api/settings/security", security_set, ["POST"], True),
        R("/api/settings/security/test", security_test, ["POST"], True), R("/api/settings/password", password_set, ["POST"], True),
        R("/api/settings/sessions/{sid}/revoke", session_revoke, ["POST"], True),
        Route("/healthz", healthz), Route("/favicon.ico", icon), Route("/favicon.svg", icon),
        *[Route("/" + n, icon) for n in ("manifest.webmanifest", "icon-192.png", "icon-512.png", "icon-maskable-512.png",
                                         "apple-touch-icon.png")], Route("/ui.css", icon), Route("/fonts/InterVariable.woff2", icon),
    ])
