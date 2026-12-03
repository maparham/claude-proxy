"""Dashboard listener: static page plus a JSON API (spec section 10).

Access (spec 10.1):
- admin: username + password (argon2id) -> session cookie (HttpOnly, SameSite=Strict, Secure behind TLS);
- user: their virtual key, either exchanged for a session cookie or sent as a Bearer token (statusline), or a Clerk
  sign-in (Google, GitHub, email code) exchanged for a session cookie, which can also create the account (sign-up design);
  there is deliberately no password sign-up form: Clerk's email code already covers users without Google or GitHub, and
  a password form would mean owning reset flows, breach checks and rate limiting ourselves. Revisit only if the gateway
  must run without Clerk at all (self-hosted installs);
- cookie sessions must send the session's CSRF token in `x-csrf-token` on every state change;
- no loopback or IP-based exemptions; failed logins are rate limited per client address.
Non-admins only ever see their own usage, their own limits and their own estimated share.
"""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import shlex
import sqlite3
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlsplit

import segno
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware

import httpx

from . import passkeys, blog, clerk, clerk_proxy, geo, client_dist, contents, db, limits, mail, orders, passcard, payments, placement, plans, prompts, quota, referrals, refunds, routing, telegram, tickets, trials, turnstile, upstream, usage
from . import login as oauth_login   # `login` is the dashboard's sign-in endpoint below
from .auth import AuthError, authenticate
from . import capacity as capacity_mod   # `capacity` is the admin endpoint below
from .capacity import NO_REPORT
from .credentials import BackendStatus, OAuthBackend, list_accounts
from .config import LENGTHS
from .gateway import Gateway
from .chatbots import CONTENT_CAP_TOKENS, MAX_BOTS, RETENTION_DAYS, ChatbotError
from .chatbots import crawl as cb_crawl, fetch as cb_fetch, gate as cb_gate, store as cb_store

logger = logging.getLogger("claude_proxy")

STATIC = Path(__file__).parent / "static"

_I18N_LINE = re.compile(r'^\s*("[^"]+"): ("(?:[^"\\]|\\.)*")')
_FA_TEXT: dict[str, str] = {}


def fa_text() -> dict[str, str]:
    """The Persian strings of static/i18n.js (its `fa:` table, one JSON string per line)."""
    if not _FA_TEXT:
        lines = (STATIC / "i18n.js").read_text(encoding="utf-8").splitlines()
        start = lines.index("  fa: {") + 1
        for line in lines[start:lines.index("  },", start)]:
            if m := _I18N_LINE.match(line):
                _FA_TEXT[json.loads(m[1])] = json.loads(m[2])
    return _FA_TEXT


_I18N_EL = re.compile(r'(<(\w+)\b[^>]*\bdata-i18n="([^"]+)"[^>]*>)(.*?)(</\2>)', re.S)
_FAQ_KEYS = ("vpn", "models", "tiers", "used", "setup")


def prerender_fa(html: str) -> str:
    """Fill each data-i18n element with its Persian text and add the FAQ as structured data, so a crawler that does
    not run i18n.js still reads the page as it shows (i18n.js redoes the same, or switches it to English)."""
    fa = fa_text()
    html = _I18N_EL.sub(lambda m: m[1] + fa.get(m[3], m[4]) + m[5] if m[3] in fa else m[0], html)
    faq = {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": fa[f"home.faq_{k}_q"],
         "acceptedAnswer": {"@type": "Answer", "text": fa[f"home.faq_{k}_a"]}} for k in _FAQ_KEYS]}
    ld = json.dumps(faq, ensure_ascii=False, indent=1).replace("</", "<\\/")
    return html.replace("</head>", f'<script type="application/ld+json">\n{ld}\n</script>\n</head>', 1)
COOKIE = "cp_session"
RANGES = {"1d": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400, "365d": 365 * 86400}
GRANULARITY = {"hour": 3600, "day": 86400, "week": 7 * 86400}
PASS_KEY_REFUSAL = "Pass app keys work only in apps (/v1/messages); sign in to the dashboard instead."
# "apps": pass app keys, and the credit API keys they replaced (2026-11-19 spec), whose old rows keep api_key_id.
SOURCES = {"all": "1=1", "cli": "api_key_id IS NULL AND pass_key_id IS NULL",
           "apps": "(pass_key_id IS NOT NULL OR api_key_id IS NOT NULL)"}
BUCKETS = ("5h", "7d")
IS_ERROR = "(rejected_by IS NOT NULL OR status >= 400 OR error_type IS NOT NULL)"
ERROR_KIND = ("CASE WHEN rejected_by = 'auth' THEN 'gateway_auth' WHEN rejected_by = 'request' THEN 'gateway_bad_request' "
              "WHEN rejected_by = 'key_scope' THEN 'gateway_key_scope' "
              "WHEN rejected_by IS NOT NULL THEN 'gateway_limit' ELSE COALESCE(error_type, 'http_' || status) END")
_ph = PasswordHasher()
# Verified against when the user does not exist, so timing does not reveal valid usernames.
_DUMMY_HASH = _ph.hash("not-a-real-password")


# no-transform: Cloudflare leaves the page alone, so it doesn't inject its analytics script, which the CSP would block.
PAGE_HEADERS = {"Cache-Control": "no-cache, no-transform"}
USER_CODE_LETTERS = "BCDFGHJKLMNPQRSTVWXZ"   # no vowels (no words), no look-alikes of digits
DEVICE_TTL_S, DEVICE_INTERVAL_S = 600, 3
IPS_SHOWN = 200   # addresses listed on a user's page, latest first
# Order emails go out after the response (mail.spawn), held there until done.
_mail_tasks = mail.tasks


def fail(status: int, message: str):
    raise HTTPException(status_code=status, detail=message)


class LoginLimiter:
    def __init__(self, max_failures: int = 5, window_s: int = 300, what: str = "failed logins"):
        self.max_failures = max_failures
        self.window_s = window_s
        self.what = what
        self.failures: dict[str, deque] = defaultdict(deque)

    def check(self, ip: str) -> None:
        now = time.time()
        q = self.failures.get(ip)
        while q and now - q[0] > self.window_s:
            q.popleft()
        if q is not None and not q:
            del self.failures[ip]   # keep the table to addresses with recent failures
        elif q and len(q) >= self.max_failures:
            fail(429, f"Too many {self.what}. Try again in {int(self.window_s - (now - q[0])) + 1}s.")

    def failed(self, ip: str) -> None:
        now = time.time()
        if len(self.failures) > 10_000:
            for k in [k for k, q in self.failures.items() if not q or now - q[-1] > self.window_s]:
                del self.failures[k]
        self.failures[ip].append(now)


class SecurityHeaders(BaseHTTPMiddleware):
    def __init__(self, app, clerk_host: str | None = None, turnstile: bool = False, clerk_proxied: bool = False,
                 chatbot_host: str | None = None):
        super().__init__(app)
        # Proxied (design 2026-11-14-iran-hosting), Clerk's scripts and API come from this dashboard ('self'); its
        # bot check and avatar images still come from Cloudflare and img.clerk.com.
        # Clerk's sign-in runs from its Frontend API host, with Cloudflare's bot check in a frame; the home page's order
        # dialog loads that same check (Turnstile) as a script and a frame, and needs nothing else from Cloudflare.
        # The home page shows the eNamad trust seal, an image from trustseal.enamad.ir, and ZarinPal's trust logo, a script
        # from www.zarinpal.com that loads cdn.zarinpal.com's, which writes in its image.
        clerk = f" https://{clerk_host}" if clerk_host and not clerk_proxied else ""
        bot = " https://challenges.cloudflare.com" if clerk_host or turnstile else ""
        # The Chatbots tab's "Try it" frames a bot's real panel from the chat app's host (site chatbots design, 4.8).
        frames = bot + (f" {chatbot_host}" if chatbot_host else "")
        self.csp = (f"default-src 'self'; script-src 'self' https://cdn.jsdelivr.net/npm/echarts@5.6.0/ https://www.zarinpal.com https://cdn.zarinpal.com{clerk}{bot}; "
                    f"style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; img-src 'self' data: https://trustseal.enamad.ir https://zarinpal.com https://*.zarinpal.com{clerk}{' https://img.clerk.com' if clerk_host else ''}; "
                    "font-src 'self' https://fonts.gstatic.com; "
                    f"connect-src 'self'{clerk}; frame-src{frames or ' ' + repr('none')}; worker-src 'self' blob:; "
                    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")

    async def dispatch(self, request, call_next):
        resp = await call_next(request)
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = self.csp
        if request.url.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp


# IndexNow (Bing, Yandex, …): the key the home host serves at /<key>.txt to prove it owns the URLs that
# scripts/indexnow.py submits. It is public by design; it only lets someone ask for the site's own pages to be recrawled.
INDEXNOW_KEY = "9bb774de40ed6862678aae690397f67f"


class HomeHost(BaseHTTPMiddleware):
    """On [listener] home_url's host only the home page and what it uses are served; the rest is the dashboard's."""
    PUBLIC = ("/", "/privacy", "/video", "/robots.txt", "/sitemap.xml", f"/{INDEXNOW_KEY}.txt", "/api/pricing", "/api/orders", "/pay/callback")

    def __init__(self, app, home_host: str, dashboard: str):
        super().__init__(app)
        self.home_host, self.dashboard = home_host, dashboard

    async def dispatch(self, request, call_next):
        path = request.url.path
        if request.url.hostname == self.home_host and path not in self.PUBLIC and not path.startswith(("/static/", "/blog")):
            query = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse(f"{self.dashboard}{path}{query}", status_code=302)
        resp = await call_next(request)
        if request.url.hostname != self.home_host:
            # Search engines may crawl the dashboard's host (its robots.txt allows it) only to learn it is not to be
            # indexed: a Disallow kept them from seeing this, and Google indexed /dashboard from links alone.
            resp.headers["X-Robots-Tag"] = "noindex"
        return resp


class HookHost(BaseHTTPMiddleware):
    """Telegram's webhook host ([telegram] webhook_url, on Cloudflare while the dashboard is served from Iran) answers
    only the webhook, not the whole dashboard."""

    def __init__(self, app, host: str, path: str):
        super().__init__(app)
        self.host, self.path = host, path

    async def dispatch(self, request, call_next):
        if request.url.hostname == self.host and request.url.path != self.path:
            return PlainTextResponse("Not found.", status_code=404)
        return await call_next(request)


def who(names: dict, user_id: int | None) -> str:
    """A user's name for a chart; NULL is deleted users' anonymized requests."""
    return "(deleted users)" if user_id is None else names.get(user_id, f"#{user_id}")


def create_dashboard_app(gw: Gateway) -> FastAPI:
    app = FastAPI(title="claude-proxy dashboard", docs_url=None, redoc_url=None, openapi_url=None)
    conn, cfg = gw.conn, gw.cfg
    verifier = None
    proxied = False   # Clerk's Frontend API through /__clerk (design 2026-11-14-iran-hosting)
    if cfg.signup.clerk_publishable_key:
        if not cfg.listener.dashboard_url:
            logger.error("Clerk sign-in is off: it needs [listener] dashboard_url, the origin its tokens are made for.")
        else:
            verifier = clerk.Verifier(cfg.signup.clerk_publishable_key, cfg.signup.clerk_secret(), cfg.listener.dashboard_url, gw.http,
                                      proxy_url=cfg.signup.clerk_proxy_url)
            if cfg.signup.clerk_proxy_url and cfg.signup.clerk_secret():
                clerk_proxy.mount(app, cfg.signup.clerk_proxy_url, cfg.signup.clerk_secret(), gw.http)
                proxied = True
            elif cfg.signup.clerk_proxy_url:
                logger.error("Clerk's proxy is off: [signup] clerk_proxy_url needs CLERK_SECRET_KEY; the browser talks to Clerk directly.")
    app.add_middleware(SecurityHeaders, clerk_host=verifier.fapi if verifier else None, clerk_proxied=proxied,
                       turnstile=cfg.tickets.enabled and cfg.tickets.turnstile_on(), chatbot_host=chatbot_origin(cfg))
    hook = urlsplit(cfg.telegram.webhook_url) if cfg.telegram and cfg.telegram.webhook_url else None
    if hook and hook.hostname != urlsplit(cfg.listener.dashboard_url).hostname:
        app.add_middleware(HookHost, host=hook.hostname, path=hook.path)
    if cfg.listener.home_url and cfg.listener.dashboard_url:
        app.add_middleware(HomeHost, home_host=urlsplit(cfg.listener.home_url).hostname,
                           dashboard=cfg.listener.dashboard_url.rstrip("/"))
    app.state.gw = gw
    app.state.clerk = verifier
    limiter = LoginLimiter()
    starts = LoginLimiter(max_failures=10, what="authorization requests from this address")

    @app.exception_handler(HTTPException)
    async def _http_error(request, exc: HTTPException):
        return JSONResponse(status_code=exc.status_code, content={"error": exc.detail}, headers=exc.headers)

    @app.exception_handler(orders.OrderError)
    async def _order_error(request, exc: orders.OrderError):
        # A refused link carries the existing user's id, so the dialog can offer that account instead.
        return JSONResponse(status_code=exc.status, content={"error": str(exc), **exc.extra})

    @app.exception_handler(trials.TrialError)
    async def _trial_error(request, exc: trials.TrialError):
        return JSONResponse(status_code=exc.status, content={"error": exc.message})

    @app.exception_handler(ChatbotError)
    async def _chatbot_error(request, exc: ChatbotError):
        return JSONResponse(status_code=exc.status, content={"error": str(exc)})

    @app.exception_handler(referrals.ReferralError)
    async def _referral_error(request, exc: referrals.ReferralError):
        return JSONResponse(status_code=exc.status, content={"error": exc.message})

    # ---------- auth ----------

    def principal(request: Request, write: bool = False, routes_ok: bool = False):
        if request.headers.get("authorization") or request.headers.get("x-api-key"):
            try:
                user = authenticate(conn, request.headers)
            except AuthError as e:
                fail(e.status, e.body["error"]["message"])
            if user["key_scope"] == "pass":
                fail(403, PASS_KEY_REFUSAL)
            # A routes-only key (OpenCode) may read its own status and nothing else, and never acts as an admin.
            if user["key_scope"] != "full" and not (routes_ok and user["key_scope"] == "routes"):
                fail(403, "This key only works for third-party models; use your Claude Code key for the dashboard.")
            return user
        user = db.find_session(conn, request.cookies.get(COOKIE, ""))
        if user is None:
            fail(401, "Not signed in.")
        if write and not hmac.compare_digest(request.headers.get("x-csrf-token", ""), user["csrf_token"]):
            fail(403, "Missing or wrong CSRF token.")
        return user

    def admin(request: Request, write: bool = False):
        user = principal(request, write)
        if user["role"] != "admin":
            fail(403, "Admin only.")
        return user

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def start_session(user, ip: str, key_id: int | None = None) -> JSONResponse:
        raw, csrf = db.create_session(conn, user["id"], key_id=key_id)
        try:   # bookkeeping: never fails the sign-in
            if db.note_ip(conn, user["id"], ip, "dashboard"):
                mail.spawn(geo.locate(gw, ip))
        except sqlite3.Error:
            logger.exception("could not record the sign-in's address")
        resp = JSONResponse({"ok": True, "csrf": csrf, "user": _public_user(user)})
        resp.set_cookie(COOKIE, raw, max_age=7 * 86400, httponly=True, samesite="strict",
                        secure=cfg.listener.secure_cookies, path="/")
        return resp

    @app.post("/api/login")
    async def login(request: Request):
        ip = client_ip(request)
        limiter.check(ip)
        body = await _json(request)
        user = conn.execute("SELECT * FROM users WHERE name=? AND role='admin' AND enabled=1 AND revoked_at IS NULL",
                            (str(body.get("username", "")),)).fetchone()
        try:
            # argon2 takes tens of milliseconds; off the event loop, which also carries every proxied stream.
            await asyncio.to_thread(_ph.verify, user["password_hash"] if user and user["password_hash"] else _DUMMY_HASH,
                                    str(body.get("password", "")))
            ok = user is not None and bool(user["password_hash"])
        except (VerificationError, InvalidHashError):
            ok = False
        if not ok:
            limiter.failed(ip)
            fail(401, "Wrong username or password.")
        db.audit(conn, user["id"], "login", user["name"])
        return start_session(user, ip)

    @app.post("/api/login/key")
    async def login_key(request: Request):
        ip = client_ip(request)
        limiter.check(ip)
        body = await _json(request)
        try:
            user = authenticate(conn, {"authorization": f"Bearer {body.get('key', '')}"})
        except AuthError:
            limiter.failed(ip)
            fail(401, "Unknown, disabled or revoked key.")
        if user["key_scope"] == "pass":   # a valid key, so not counted as a failed attempt
            fail(403, PASS_KEY_REFUSAL)
        if user["key_scope"] != "full":   # a valid key, so not counted as a failed attempt
            fail(403, "This key only works for third-party models; sign in with your Claude Code key.")
        return start_session(user, ip, key_id=user.get("machine_key_id"))

    @app.get("/api/auth-config")
    async def auth_config():
        # Before sign-in: whether to offer Clerk's sign-in, and with which (public) key; the install commands, for the how-to-join steps.
        return {"clerk": {"publishable_key": cfg.signup.clerk_publishable_key, "frontend_api": verifier.fapi,
                          "proxy_url": cfg.signup.clerk_proxy_url.rstrip("/") if proxied else ""} if verifier else None,
                "signup": bool(verifier and cfg.signup.enabled),
                "install": install_command(), "install_windows": install_command(windows=True), "install_windows_file": install_file()}

    @app.post("/api/login/clerk")
    async def login_clerk(request: Request):
        ip = client_ip(request)
        limiter.check(ip)
        if verifier is None:
            fail(404, "Sign-in with Clerk is not set up on this gateway.")
        body = await _json(request)
        try:
            claims = await verifier.verify(str(body.get("token", "")))
            user = conn.execute("SELECT * FROM users WHERE clerk_id=?", (claims["sub"],)).fetchone()
            email = None if user else await verifier.email(claims["sub"])
            if user is None:   # another sign-in of the same person may have linked it meanwhile
                user = conn.execute("SELECT * FROM users WHERE clerk_id=?", (claims["sub"],)).fetchone()
        except clerk.ClerkError as e:
            limiter.failed(ip)
            fail(401, f"Sign-in failed: {e}.")
        except httpx.HTTPError:
            fail(503, "Could not reach Clerk to check the sign-in; try again.")
        if user is None:
            user = clerk_account(claims["sub"], email, request.cookies.get("ref"), body.get("lang"))
        if user["revoked_at"] is not None or not user["enabled"]:
            fail(403, "This account is disabled. Ask the gateway admin.")
        db.audit(conn, user["id"], "login", user["name"], {"via": "clerk"})
        return start_session(user, ip)

    def clerk_account(clerk_id: str, email: str, ref: str | None = None, lang: str | None = None):
        """The gateway user for a first Clerk sign-in: an account named by (or holding) that email, else a new one.
        `ref`: the `ref` cookie, attached as the new account's referrer (referrals design); linking an existing
        account below never attaches one - the referrer is fixed only when the account is created. A new account
        gets the welcome mail in `lang`, the sign-in page's language."""
        # Admins keep signing in with their password; only a user account can be taken over by an email.
        user = conn.execute("SELECT * FROM users WHERE role='user' AND (lower(email)=? OR lower(name)=?) ORDER BY id LIMIT 1",
                            (email, email)).fetchone()
        if user is not None:
            if user["clerk_id"]:
                fail(409, f"{email} is linked to another sign-in. Ask the gateway admin.")
            if user["revoked_at"] is not None:
                fail(403, "This account was removed. Ask the gateway admin.")
            conn.execute("UPDATE users SET clerk_id=?, email=? WHERE id=?", (clerk_id, email, user["id"]))
            db.audit(conn, user["id"], "clerk_link", user["name"], {"email": email})
            return conn.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
        if not cfg.signup.enabled:
            fail(403, "Sign-ups are closed. Ask the gateway admin for an account.")
        # A deleted account's email stays in the audit log. Someone who deleted their own account (their latest entry)
        # may come back; one the admin removed may not.
        last = conn.execute("SELECT action FROM audit_log WHERE action IN ('signup', 'delete_self') AND lower(target)=? "
                            "ORDER BY id DESC LIMIT 1", (email,)).fetchone()
        if last is not None and last["action"] == "signup":
            fail(403, "This account was removed. Ask the gateway admin.")
        if conn.execute("SELECT 1 FROM users WHERE lower(name)=?", (email,)).fetchone():
            fail(409, f"The name {email} is taken. Ask the gateway admin.")
        conn.execute("BEGIN IMMEDIATE")
        try:
            uid, _ = db.create_user(conn, email)   # its own key is never shown; machines get theirs in the browser
            if cfg.tickets.enabled:   # served from the account with the most free room (spec §3)
                placement.assign(conn, cfg, uid, time.time())
            conn.execute("UPDATE users SET clerk_id=?, email=? WHERE id=?", (clerk_id, email, uid))
            # No credit until a ticket is granted: the first ticket removes this zero credit.
            conn.execute("INSERT INTO limits(user_id, kind, scope, value, unit, updated_at) VALUES(?,?,?,?,?,?)",
                         (uid, "cost_total", "*", "0", "usd", int(time.time())))
            db.audit(conn, uid, "signup", email, {"credit_usd": 0})
            referrals.attach(conn, uid, ref)
            conn.execute("COMMIT")
        except BaseException as e:
            conn.execute("ROLLBACK")
            if isinstance(e, sqlite3.IntegrityError):   # the same person signing in twice at once
                fail(409, "That account was just created; sign in again.")
            raise
        mail.spawn(orders.send_welcome(conn, cfg, email, lang))
        return conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

    @app.post("/api/logout")
    async def logout(request: Request):
        db.delete_session(conn, request.cookies.get(COOKIE, ""))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @app.get("/api/session")
    async def session(request: Request, account: str | None = None):
        user = principal(request)
        out = {"user": _public_user(user), "csrf": user["csrf_token"] if "csrf_token" in user.keys() else None,
               # Configurable values the dashboard's explanations quote.
               "settings": {"reference_model": cfg.pricing.reference_model, "family_cost": cfg.pricing.family_costs()},
               "install": install_command(), "install_windows": install_command(windows=True), "install_windows_file": install_file()}
        if is_admin(user):
            acct = view_account(account)
            # The header's account picker: every linked account, its plan and whether it serves and sells.
            linked = list_accounts(conn)
            states = {r["account"]: credential(r["account"]) for r in linked}
            out["accounts"] = [{"account": r["account"], "label": r["label"] or r["account"], "plan": plans.plan(conn, r["account"]),
                                "healthy": states[r["account"]].healthy, "sells": plans.sells(conn, r["account"])} for r in linked]
            # The credential pill: healthy only when every account is (as /health), each account's detail beside it.
            out["credential"] = {"healthy": gw.healthy(),
                                 "detail": "\n".join(f"{a}: {st.detail}" for a, st in states.items()) if states else credential(None).detail,
                                 "accounts": {a: {"healthy": st.healthy, "detail": st.detail} for a, st in states.items()}}
            out["settings"]["stale_after_s"] = cfg.quota.stale_after_s
            # The header's utilization pill, on every tab: what Anthropic last reported for the account.
            now = time.time()
            out["account"] = {}
            for b in (*BUCKETS, "7d_oi"):   # 7d_oi: the weekly Fable limit, reported only on Fable replies
                att = quota.attribution(conn, cfg.pricing, b, now=now, stale_after_s=cfg.quota.stale_after_s, account=acct) \
                    if acct is not None else {"utilization_pct": None, "resets_at": None, "stale": True}
                out["account"][b] = {k: att[k] for k in ("utilization_pct", "resets_at", "stale")}
        out["tickets"] = {"enabled": cfg.tickets.enabled}
        out["chatbots"] = {"enabled": cfg.chatbots.enabled}
        if is_admin(user) and cfg.tickets.enabled:
            out["tickets"] |= {"tiers": tickets.effective_tiers(conn, cfg),
                               "currencies": list(tickets.currencies(cfg)), "lengths": LENGTHS,
                               "max_sold_pct": cfg.tickets.max_sold_pct, "how_to_buy": cfg.tickets.how_to_buy,
                               "orders_new": orders.new_count(conn)}   # the Orders tab's badge
        return out

    # ---------- helpers ----------

    names = lambda: {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM users")}  # noqa: E731

    def view_account(account: str | None) -> str | None:
        """The subscription account a per-account view shows: `account` when it is linked (404 otherwise), else the
        first linked one; None with none linked, and the view's per-account parts are then empty."""
        linked = [r["account"] for r in list_accounts(conn)]
        if account is not None:
            if account not in linked:
                fail(404, f"No subscription account '{account}'.")
            return account
        return linked[0] if linked else None

    def credential(account: str | None) -> BackendStatus:
        """An account's credential state: its live backend's (which knows its last refresh error), else read from the
        row (linked from another process since the last poll interval)."""
        if account is None:
            return BackendStatus("oauth", False, "not linked — run `claude-proxy login`")
        be = gw.backends.get(account) or OAuthBackend(cfg, conn, None, account)
        return be.describe()

    def named(n: dict, q: str) -> list[str]:
        """The ids, as strings, of users whose name contains q."""
        return [str(i) for i, name in n.items() if q.lower() in (name or "").lower()]

    # Non-admins never learn about the subscription behind the gateway: no account quota, credential state
    # or Anthropic rate-limit detail. Their own limits are all they have.
    is_admin = lambda user: user["role"] == "admin"  # noqa: E731

    def limit_views(user, states) -> list[dict]:
        return [s.to_dict() if is_admin(user) else limits.user_view(s) for s in states]

    def scope_where(user, user_id: int | None = None) -> tuple[str, tuple]:
        """Non-admins always see only themselves; an admin sees everyone, or one user when `user_id` is given."""
        if user["role"] != "admin":
            return "user_id=?", (user["id"],)
        if user_id is None:
            return "1=1", ()
        if conn.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone() is None:
            fail(404, "No such user.")
        return "user_id=?", (user_id,)

    def account_where(user, account: str | None, user_id: int | None = None) -> tuple[str, tuple]:
        """An admin's token views show one subscription account (view_account's); a request refused before it was
        routed names none (account NULL), so it shows under every account. A user's own views are never split, and
        neither is the admin's page of one user (users are global) unless it names an account."""
        if user["role"] != "admin" or (user_id is not None and account is None):
            return "1=1", ()
        acct = view_account(account)
        if acct is None:
            return "1=1", ()
        return "(requests.account=? OR requests.account IS NULL)", (acct,)

    def token_where(user, user_id: int | None, account: str | None) -> tuple[str, tuple]:
        """scope_where and account_where together, for queries on the requests table alone."""
        where, params = scope_where(user, user_id)
        aw, ap = account_where(user, account, user_id)
        return f"{where} AND {aw}", (*params, *ap)

    def by_source(source: str) -> str:
        """Requests sent from Claude Code with a gateway key ("cli"), from an app with an app key ("apps"), or all."""
        if source not in SOURCES:
            fail(400, "source must be all, cli or apps")
        return SOURCES[source]

    def quota_view(now: float, account: str | None) -> list[dict]:
        out = []
        if account is None:
            return out
        n = names()
        for b in sorted(set(BUCKETS) | set(quota.buckets(conn, now - 8 * 86400, account=account))):
            att = quota.attribution(conn, cfg.pricing, b, now=now, stale_after_s=cfg.quota.stale_after_s, account=account)
            if att["utilization_pct"] is None and b not in BUCKETS:
                continue
            shares = {who(n, uid): v for uid, v in att["shares"].items()}
            out.append({k: att[k] for k in ("bucket", "utilization_pct", "resets_at", "observed_at", "stale", "unattributed")}
                       | {"shares": shares})
        return out

    # ---------- read API ----------

    @app.get("/api/overview")
    async def overview(request: Request, user_id: int | None = None, source: str = "all", account: str | None = None):
        user = principal(request)
        now = time.time()
        where, params = token_where(user, user_id, account)
        where = f"{where} AND {by_source(source)}"
        totals = {k: usage.total(conn, cfg.pricing, f"{where} AND started_at>=?", (*params, now - s)).to_dict()
                  for k, s in (("24h", 86400), ("7d", 7 * 86400), ("30d", 30 * 86400))}
        if user_id is not None:  # one user's page also offers the longer spans, back to the retention limit
            totals.update({k: usage.total(conn, cfg.pricing, f"{where} AND started_at>=?", (*params, now - RANGES[k])).to_dict()
                           for k in ("90d", "365d")})
        recent = usage.total(conn, cfg.pricing, f"{where} AND started_at>=? AND provider='anthropic'", (*params, now - 900))
        active = conn.execute(f"SELECT COUNT(DISTINCT user_id) FROM requests WHERE {where} AND started_at>=? AND rejected_by IS NULL",
                              (*params, now - 86400)).fetchone()[0]
        out = {"scope": "self" if not is_admin(user) else "account" if user_id is None else "user",
               "totals": totals, "burn_rate_weighted_per_min": recent.weighted / 15.0}
        if not is_admin(user):
            return out
        acct = view_account(account)
        be = credential(acct)
        return out | {
            "active_users_24h": active,
            "quota": quota_view(now, acct),
            "exhaustion": _exhaustion(conn, now, acct) if acct is not None else None,
            "credential": {"healthy": be.healthy, "detail": be.detail, "expires_at": be.expires_at},
            "poll": {"last_status": gw.pollers[acct].last_status if acct in gw.pollers else None},
            "upstream": upstream.overload(conn, now) | {"status_page": gw.status_page.view(now)},
        }

    @app.get("/api/series")
    async def series(request: Request, range: str = "7d", granularity: str = "day", split: str = "user",
                     tz_offset: int = 0, provider: str | None = None, user_id: int | None = None, source: str = "all",
                     account: str | None = None):
        user = principal(request)
        if range not in RANGES or granularity not in GRANULARITY or split not in ("user", "model", "provider", "none"):
            fail(400, "bad range, granularity or split")
        where, params = token_where(user, user_id, account)
        where = f"{where} AND {by_source(source)}"
        if provider:
            where, params = f"{where} AND provider=?", (*params, provider)
        pts = usage.series(conn, cfg.pricing, time.time() - RANGES[range], GRANULARITY[granularity],
                           None if split == "none" else split, where, params, tz_offset_s=tz_offset)
        if split == "user":
            n = names()
            for p in pts:
                p["key"] = who(n, p["key"])
        return {"range": range, "granularity": granularity, "split": split, "points": pts}

    @app.get("/api/models")
    async def models(request: Request, range: str = "30d", tz_offset: int = 0, user_id: int | None = None, source: str = "all",
                     account: str | None = None):
        user = principal(request)
        where, params = token_where(user, user_id, account)
        where = f"{where} AND {by_source(source)}"
        since = time.time() - RANGES.get(range, RANGES["30d"])
        by_model = usage.grouped(conn, cfg.pricing, f"{where} AND started_at>=?", (*params, since), group="model")
        by_provider = usage.grouped(conn, cfg.pricing, f"{where} AND started_at>=?", (*params, since), group="provider")
        cache = usage.series(conn, cfg.pricing, since, 86400, None, where, params, tz_offset_s=tz_offset)
        return {
            "models": sorted(({"model": m, **t.to_dict()} for m, t in by_model.items()), key=lambda r: -r["cost_usd"]),
            "providers": {p: t.to_dict() for p, t in by_provider.items()},
            "cache_ratio": [{"t": p["t"], "ratio": p["cache_hit_ratio"]} for p in cache],
            "formula": "cache_read / (input + cache_creation + cache_read)",
        }

    @app.get("/api/heatmap")
    async def heatmap(request: Request, range: str = "30d", tz_offset: int = 0, user_id: int | None = None, source: str = "all",
                      account: str | None = None):
        user = principal(request)
        where, params = token_where(user, user_id, account)
        where = f"{where} AND {by_source(source)}"
        off = int(tz_offset)
        rows = conn.execute(
            f"SELECT CAST(strftime('%w', started_at + {off}, 'unixepoch') AS INTEGER) AS dow, "
            f"CAST(strftime('%H', started_at + {off}, 'unixepoch') AS INTEGER) AS hour, COUNT(*) AS n "
            f"FROM requests WHERE rejected_by IS NULL AND {where} AND started_at>=? GROUP BY dow, hour",
            (*params, time.time() - RANGES.get(range, RANGES["30d"]))).fetchall()
        return {"cells": [[r["hour"], r["dow"], r["n"]] for r in rows]}

    @app.get("/api/sessions")
    async def sessions(request: Request, range: str = "7d", user_id: int | None = None, offset: int = 0, limit: int = 200,
                       q: str = "", source: str = "all", account: str | None = None):
        user = principal(request)
        limit, offset = min(max(limit, 1), 200), max(offset, 0)
        where, params = scope_where(user, user_id)
        aw, ap = account_where(user, account, user_id)   # on the requests queries only: session_titles has no account
        src = f"{by_source(source)} AND {aw}"
        since = time.time() - RANGES.get(range, RANGES["7d"])
        match, mparams = "", ()
        if q := q.strip():   # a title, a session id prefix, or a user's name; for the admin, the text of a prompt too
            ids = named(names(), q)
            in_prompts = ("OR EXISTS (SELECT 1 FROM prompts p WHERE p.user_id=requests.user_id AND p.session_id=requests.session_id "
                          "AND p.text LIKE ? ESCAPE '\\')") if is_admin(user) else ""
            match = (f"AND (session_id LIKE ? ESCAPE '\\' OR user_id IN ({','.join('?' * len(ids)) or 'NULL'}) OR EXISTS "
                     f"(SELECT 1 FROM session_titles st WHERE st.user_id=requests.user_id AND st.session_id=requests.session_id "
                     f"AND st.title LIKE ? ESCAPE '\\') {in_prompts}) ")
            mparams = (_like(q, prefix=True), *ids, _like(q), *((_like(q),) if is_admin(user) else ()))
        meta = conn.execute(
            f"SELECT session_id, user_id, MIN(started_at) AS first, MAX(COALESCE(ended_at, started_at)) AS last, "
            f"COUNT(*) AS n, GROUP_CONCAT(DISTINCT model) AS models FROM requests WHERE session_id IS NOT NULL "
            f"AND rejected_by IS NULL AND {where} AND {src} AND started_at>=? {match}GROUP BY user_id, session_id ORDER BY last DESC LIMIT ? OFFSET ?",
            (*params, *ap, since, *mparams, limit + 1, offset)).fetchall()
        more, meta = len(meta) > limit, meta[:limit]   # one extra row says whether another page exists
        # Session ids come from clients, so two users' sessions may share one; each stays its own row.
        tot = usage.grouped(conn, cfg.pricing, f"session_id IS NOT NULL AND {where} AND {src} AND started_at>=?", (*params, *ap, since),
                            group="user_id || '|' || session_id")
        n = names()
        ids = [r["session_id"] for r in meta]
        titled = {(t["user_id"], t["session_id"]): t["title"] for t in conn.execute(
            f"SELECT user_id, session_id, title FROM session_titles WHERE {where} "
            f"AND session_id IN ({','.join('?' * len(ids))})", (*params, *ids))}
        # How many prompts each holds, and whose it is, so the admin can open them (prompts.py); no one else is told.
        pairs = [v for r in meta for v in (r["user_id"], r["session_id"])]
        kept = {(p["user_id"], p["session_id"]): p["n"] for p in conn.execute(
            f"SELECT user_id, session_id, COUNT(*) AS n FROM prompts WHERE (user_id, session_id) IN (VALUES {','.join(['(?,?)'] * len(meta))}) "
            f"GROUP BY user_id, session_id", pairs)} if is_admin(user) and meta else {}
        return {"sessions": [{"session_id": r["session_id"], "title": titled.get((r["user_id"], r["session_id"])),
                              **({"user_id": r["user_id"], "prompts": kept.get((r["user_id"], r["session_id"]), 0)} if is_admin(user) else {}),
                              "user": n.get(r["user_id"]), "first": r["first"], "last": r["last"],
                              "duration_s": r["last"] - r["first"], "requests": r["n"], "models": (r["models"] or "").split(","),
                              **{k: v for k, v in tot.get(f"{r['user_id']}|{r['session_id']}", usage.Totals()).to_dict().items() if k in ("raw", "weighted", "cost_usd")}}
                             for r in meta], "more": more}

    @app.get("/api/sessions/{session_id:path}/prompts")   # the id is the client's own header: it may hold a slash
    async def session_prompts(request: Request, session_id: str, user_id: int):
        """What the person typed in one Claude Code session, in order: for the admin only."""
        admin(request)
        return {"prompts": prompts.of_session(conn, user_id, session_id)}

    @app.get("/api/errors")
    async def errors(request: Request, range: str = "7d", tz_offset: int = 0, user_id: int | None = None,
                     source: str = "all", account: str | None = None):
        user = principal(request)
        where, params = token_where(user, user_id, account)
        where = f"{where} AND {by_source(source)}"
        since = time.time() - RANGES.get(range, RANGES["7d"])
        b = 3600 if range in ("1d", "7d") else 86400
        off = int(tz_offset)
        kind = ERROR_KIND
        cond = f"{IS_ERROR} AND {where} AND started_at>=?"
        rows = conn.execute(f"SELECT (CAST((started_at + {off}) / {b} AS INTEGER) * {b} - {off}) AS t, {kind} AS k, COUNT(*) AS n "
                            f"FROM requests WHERE {cond} GROUP BY t, k ORDER BY t", (*params, since)).fetchall()
        recent = conn.execute(f"SELECT started_at, user_id, path, model, status, {kind} AS k, rejected_by FROM requests "
                              f"WHERE {cond} ORDER BY started_at DESC LIMIT 50", (*params, since)).fetchall()
        n = names()
        points = [dict(r) for r in rows]
        recent = [{**dict(r), "user": n.get(r["user_id"])} for r in recent]
        if not is_admin(user):
            merged: dict = {}
            for p in points:
                key = (p["t"], _user_error_kind(p["k"]))
                merged[key] = merged.get(key, 0) + p["n"]
            points = [{"t": t, "k": k, "n": v} for (t, k), v in merged.items()]
            recent = [r | {"k": _user_error_kind(r["k"]), "rejected_by": _user_rejected_by(r["rejected_by"])} for r in recent]
        return {"bucket_s": b, "points": points, "recent": recent}

    @app.get("/api/quota/timeline")
    async def quota_timeline(request: Request, bucket: str = "5h", range: str = "7d", account: str | None = None):
        admin(request)
        now = time.time()
        # With no account linked, every part below reads nothing: the queries match no account.
        acct = view_account(account) or ""
        snaps = conn.execute("SELECT observed_at, utilization_pct, resets_at, source FROM quota_snapshots WHERE account=? AND bucket=? "
                             "AND observed_at>=? ORDER BY observed_at", (acct, bucket, now - RANGES.get(range, RANGES["7d"]))).fetchall()
        att = quota.attribution(conn, cfg.pricing, bucket, now=now, stale_after_s=cfg.quota.stale_after_s, account=acct)
        n = names()
        history = []
        for h in att["history"]:
            shares = {who(n, uid): v for uid, v in h["shares"].items()}
            history.append({"t": h["t"], "utilization_pct": h["utilization_pct"], "shares": shares})
        # The rate walks every request of range + 7 days, so a year is slow but bounded.
        since = now - RANGES.get(range, RANGES["7d"])
        rate = quota.rate_history(conn, cfg.pricing, bucket, since, now, account=acct)
        plans = [c for c in quota.plan_changes(conn, account=acct) if c["t"] >= since]
        plan = conn.execute("SELECT organization_type, rate_limit_tier FROM account_plans WHERE account=? "
                            "ORDER BY observed_at DESC, id DESC LIMIT 1", (acct,)).fetchone()
        return {"bucket": bucket, "snapshots": [dict(r) for r in snaps], "window_history": history, "rate": rate, "plan_changes": plans,
                "plan": (plan["rate_limit_tier"] or plan["organization_type"]) if plan else None,
                "rate_now": quota.observed_rate(conn, cfg.pricing, bucket, now, account=acct), "now": now,
                "buckets": sorted(set(BUCKETS) | set(quota.buckets(conn, now - 8 * 86400, account=acct)))}

    @app.get("/api/requests")
    async def recent_requests(request: Request, user_id: int | None = None, limit: int = 100, source: str = "all",
                              q: str = "", account: str | None = None):
        user = principal(request)
        where, params = scope_where(user, user_id)
        aw, ap = account_where(user, account, user_id)   # on the requests query only: session_titles has no account
        src = f"{by_source(source)} AND {aw}"
        match, mparams = "", ()
        if q := q.strip():   # a user's name, an app key's label or prefix, or a model
            ids = named(names(), q)
            match = (f"AND (model LIKE ? ESCAPE '\\' OR user_id IN ({','.join('?' * len(ids)) or 'NULL'}) OR api_key_id IN "
                     f"(SELECT id FROM api_keys WHERE label LIKE ? ESCAPE '\\' OR key_prefix LIKE ? ESCAPE '\\') OR pass_key_id IN "
                     f"(SELECT id FROM pass_keys WHERE label LIKE ? ESCAPE '\\' OR key_prefix LIKE ? ESCAPE '\\')) ")
            mparams = (_like(q), *ids, _like(q), _like(q, prefix=True), _like(q), _like(q, prefix=True))
        # The address each came from, and its place: the admin's only, like the users' IP history.
        geo_cols, geo_join = ("requests.ip, g.city, g.region, g.country, ", "LEFT JOIN ip_geo g ON g.ip=requests.ip ") \
            if is_admin(user) else ("", "")
        rows = conn.execute(
            f"SELECT id, user_id, started_at, ended_at, provider, model, status, stream, session_id, rejected_by, api_key_id, pass_key_id, "
            f"requests.account, {geo_cols}"
            f"CASE WHEN {IS_ERROR} THEN {ERROR_KIND} END AS kind, EXISTS(SELECT 1 FROM request_contents rc WHERE rc.request_id=requests.id) "
            f"AS has_content FROM requests {geo_join}WHERE {where} AND {src} {match}"
            f"ORDER BY started_at DESC, id DESC LIMIT ?", (*params, *ap, *mparams, min(max(limit, 1), 500))).fetchall()
        kids = {r["api_key_id"] for r in rows if r["api_key_id"]}
        key_names = {k["id"]: k["label"] or f"{k['key_prefix']}…" for k in conn.execute(
            f"SELECT id, label, key_prefix FROM api_keys WHERE id IN ({','.join('?' * len(kids))})", tuple(kids))} if kids else {}
        pids = {r["pass_key_id"] for r in rows if r["pass_key_id"]}
        key_names.update({-k["id"]: k["label"] or f"{k['key_prefix']}…" for k in conn.execute(
            f"SELECT id, label, key_prefix FROM pass_keys WHERE id IN ({','.join('?' * len(pids))})", tuple(pids))} if pids else {})
        ids = [r["id"] for r in rows]
        marks = ",".join("?" * len(ids))
        tot = usage.grouped(conn, cfg.pricing, f"id IN ({marks})", tuple(ids), group="id") if ids else {}
        sessions = {(r["user_id"], r["session_id"]) for r in rows if r["session_id"]}
        titled = {(t["user_id"], t["session_id"]): t["title"] for t in conn.execute(
            f"SELECT user_id, session_id, title FROM session_titles WHERE {where} "
            f"AND session_id IN ({','.join('?' * len(sessions))})", (*params, *(s for _, s in sessions)))} if sessions else {}
        n = names()
        out = []
        for r in rows:
            t = tot.get(r["id"], usage.Totals()).to_dict()
            out.append({"id": r["id"], "user": n.get(r["user_id"]), "started_at": r["started_at"],
                        "duration_s": r["ended_at"] - r["started_at"] if r["ended_at"] else None,
                        "provider": r["provider"], "model": r["model"], "status": r["status"], "stream": bool(r["stream"]),
                        "kind": r["kind"] if is_admin(user) else _user_error_kind(r["kind"]),
                        "rejected_by": r["rejected_by"] if is_admin(user) else _user_rejected_by(r["rejected_by"]),
                        "session_id": r["session_id"], "key": key_names.get(r["api_key_id"] or -(r["pass_key_id"] or 0)),
                        "title": titled.get((r["user_id"], r["session_id"])), "has_content": bool(r["has_content"]),
                        **{k: t[k] for k in ("input", "output", "cache_read", "cache_write", "raw", "weighted", "cost_usd")},
                        **({k: r[k] for k in ("ip", "city", "region", "country", "account")} if is_admin(user) else {})})
        return {"requests": out}

    @app.get("/api/requests/{request_id}/content")
    async def request_content(request: Request, request_id: int):
        """An API client's request and reply in full: for the key's owner and the admin."""
        user = principal(request)
        where, params = scope_where(user)
        row = conn.execute(f"SELECT 1 FROM requests WHERE id=? AND {where}", (request_id, *params)).fetchone()
        content = contents.load(conn, request_id) if row else None
        if content is None:
            fail(404, "No content kept for this request.")
        return content

    @app.get("/api/users")
    async def users(request: Request, source: str = "all"):
        admin(request)
        now = time.time()
        periods = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
        src = by_source(source)
        tot = {k: usage.grouped(conn, cfg.pricing, f"started_at>=? AND {src}", (now - s,), group="user_id") for k, s in periods.items()}
        # Each user's share of every account's buckets, in Claude Pro weeks so accounts of different plans add up: one
        # point of a Max 20x is 20 times one of a Pro. An account with stale figures or no plan adds nothing; with
        # every account stale the share is unknown (None).
        share: dict[str, dict | None] = {b: None for b in BUCKETS}
        for a in (r["account"] for r in list_accounts(conn)):
            for b in BUCKETS:
                att = quota.attribution(conn, cfg.pricing, b, now=now, stale_after_s=cfg.quota.stale_after_s, account=a)
                if att["stale"]:
                    continue
                into = share[b] = share[b] or {}
                for uid, pts in att["shares"].items():
                    if (w := plans.pro_weeks(conn, a, pts, b)) is not None:
                        into[uid] = into.get(uid, 0.0) + w
        out = []
        # Shown under the last request, so the address of the latest request (SQLite's bare column goes with the MAX).
        last_ips = {r[0]: {"ip": r[1], "city": r[2], "country": r[3]} for r in conn.execute(
            "SELECT user_id, u.ip, city, country, MAX(last_seen) FROM user_ips u LEFT JOIN ip_geo g ON g.ip=u.ip "
            "WHERE source='gateway' GROUP BY user_id")}
        for u in conn.execute("SELECT * FROM users ORDER BY name").fetchall():
            last = conn.execute("SELECT MAX(started_at) FROM requests WHERE user_id=?", (u["id"],)).fetchone()[0]
            out.append({**_public_user(u), "enabled": bool(u["enabled"]), "revoked": u["revoked_at"] is not None,
                        "created_at": u["created_at"], "last_seen": last, "last_ip": last_ips.get(u["id"], {}).get("ip"),
                        "last_place": {k: v for k, v in last_ips.get(u["id"], {}).items() if k != "ip"} or None,
                        "usage": {k: tot[k].get(u["id"], usage.Totals()).to_dict() for k in periods},
                        "account": u["account"],
                        "share": {b: (None if share[b] is None else share[b].get(u["id"], 0.0)) for b in BUCKETS},
                        "limits": [s.to_dict() for s in limits.states(conn, cfg, u["id"], now=now)],
                        "passes": tickets.counts(conn, u["id"], now),
                        "ticket": (tickets.user_state(conn, u["id"], now) | {"paused": not cfg.tickets.enabled}
                                   if cfg.tickets.enabled or tickets.is_gated(conn, u["id"]) else None)})
        return {"users": out}

    @app.get("/api/limits")
    async def limits_view(request: Request):
        user = principal(request)
        ids = [r["id"] for r in conn.execute("SELECT id FROM users")] if is_admin(user) else [user["id"]]
        n = names()
        out = {"limits": [{"user": n[i], "user_id": i, **d} for i in ids for d in limit_views(user, limits.states(conn, cfg, i))]}
        return out | {"kinds": {k: list(v) for k, v in limits.UNITS.items()}} if is_admin(user) else out

    @app.get("/api/audit")
    async def audit(request: Request, limit: int = 200, q: str = "", action: str = ""):
        admin(request)
        n = names()
        # Older entries named the user by id for these actions; show the name, or say the user is gone.
        by_id = ("rotate_key", "enable", "disable", "revoke")
        cond, params = "1", []
        if action:
            cond, params = "action=?", [action]
        if q := q.strip():   # the actor's or target's name, the action, or anything in the detail
            ids = named(n, q)
            marks = ",".join("?" * len(ids)) or "NULL"
            cond += (f" AND (action LIKE ? ESCAPE '\\' OR target LIKE ? ESCAPE '\\' OR detail_json LIKE ? ESCAPE '\\' "
                     f"OR actor_user_id IN ({marks}) OR (action IN ({','.join('?' * len(by_id))}) AND target IN ({marks})))")
            params += [_like(q)] * 3 + ids + list(by_id) + ids
        rows = conn.execute(f"SELECT * FROM audit_log WHERE {cond} ORDER BY id DESC LIMIT ?", (*params, min(limit, 1000))).fetchall()
        actions = [r[0] for r in conn.execute("SELECT DISTINCT action FROM audit_log ORDER BY action")]
        target = lambda r: (n.get(int(r["target"]), f"user #{r['target']} (deleted)")  # noqa: E731
                            if r["action"] in by_id and (r["target"] or "").isdigit() else r["target"])
        return {"entries": [{**dict(r), "target": target(r),
                             "actor": n.get(r["actor_user_id"], "cli" if r["actor_user_id"] is None else None)} for r in rows],
                "actions": actions}

    @app.get("/api/me/status")
    async def me_status(request: Request, format: str = "json"):
        user = principal(request, routes_ok=True)
        if format == "models":
            # gclaude's launcher, at every start: the 1M forms of the newest models it makes the /model defaults.
            # Without a claude.ai login Claude Code gives the plain names a 200K window. One NAME=value line each.
            # GCLAUDE_UPDATE=1 when this dashboard serves a newer gclaude than the one asking: it updates, then starts.
            have = request.headers.get("x-gclaude-version", "")
            if user.get("machine_key_id"):
                db.set_client_version(conn, user["machine_key_id"], have)
            lines = [f"ANTHROPIC_DEFAULT_{family.upper()}_MODEL={model}[1m]" for family, model in cfg.pricing.newest_models().items()]
            d, mine = client_dist.dist(), client_dist.parse_version(have)
            if d is not None and d.version is not None and mine is not None and d.version > mine:
                lines.append("GCLAUDE_UPDATE=1")
            if cfg.listener.relay_url:   # where gclaude starts when public_url does not answer
                lines.append(f"GATEWAY_FALLBACK_URL={cfg.listener.relay_url.rstrip('/')}")
            return PlainTextResponse("".join(line + "\n" for line in lines))
        if user.get("machine_key_id"):   # gclaude's statusline says which version this computer runs
            db.set_client_version(conn, user["machine_key_id"], request.headers.get("x-gclaude-version", ""))
        now = time.time()
        picked = limits.pick(conn, cfg, user["id"], now)   # once: the line's limits, its pass's name and its weeks
        states = limits.states(conn, cfg, user["id"], now=now, picked=picked)
        # The account the user's next request goes to (routing.account_for). Only an admin is told its figures, and
        # even then not its name: the block is the same whichever account it is.
        acct, account = routing.account_for(conn, user["id"], now), None
        if is_admin(user):
            account = {}
            for b in BUCKETS:
                att = quota.attribution(conn, cfg.pricing, b, now=now, stale_after_s=cfg.quota.stale_after_s, account=acct) \
                    if acct is not None else {"utilization_pct": None, "resets_at": None, "stale": True, "shares": {}}
                account[b] = {"utilization_pct": att["utilization_pct"], "resets_at": att["resets_at"], "stale": att["stale"],
                              "your_estimated_share": att["shares"].get(user["id"], 0.0) if att["utilization_pct"] is not None else None}
        if format == "account":   # gclaude's /account (statusline.sh --warn)
            return PlainTextResponse(_account_line(conn, user) + "\n")
        weekly = next((s for s in states if s.kind == "share_7d" and s.tier is not None), None)
        weeks = limits.ticket_weeks(conn, cfg, user["id"], now, weekly, picked) if weekly is not None and account is None else None
        line = _status_line(user, states, account, weeks, _ticket_name(conn, cfg, picked[0]))
        if account is None and acct is not None and (note := _account_blocked(conn, now, acct)):
            # Their own figures can show room left while every request gets the 429; say why up front, after the name.
            n = len(user["name"])
            line = f"{line[:n]} · {note}{line[n:]}"
        if format == "text":
            return PlainTextResponse(line + "\n")
        views = [v | {"weeks": weeks} if weeks and v["kind"] == "weekly_limit" else v for v in limit_views(user, states)]
        out = {"user": _public_user(user), "limits": views, "line": line,
               "paused": not cfg.tickets.enabled and tickets.is_gated(conn, user["id"])}
        if account is not None:
            out |= {"account": account, "credential_healthy": credential(acct).healthy}
        return out

    def set_name(user_id: int, name, actor: int) -> str:
        try:
            return db.rename_user(conn, user_id, str(name or ""), actor)
        except ValueError as e:
            fail(400, str(e))
        except LookupError as e:
            fail(409, str(e))

    @app.post("/api/me/name")
    async def me_name(request: Request):
        """The name the dashboard and gclaude's status line show for this user."""
        user = principal(request, write=True)
        return {"ok": True, "name": set_name(user["id"], (await _json(request)).get("name"), user["id"])}

    @app.post("/api/me/logout")
    async def me_logout(request: Request):
        """gclaude's /logout: revokes the key that asked when it is one computer's own (authorized from the browser).
        The first key is left alone, since other computers may use it; the client drops its copy either way."""
        if not (request.headers.get("authorization") or request.headers.get("x-api-key")):
            fail(401, "Send the gateway key to sign it out.")
        user = principal(request)
        revoked = bool(user.get("machine_key_id")) and db.remove_machine_key(conn, user["id"], user["machine_key_id"], user["id"])
        return {"ok": True, "revoked": revoked}

    async def delete_account(user: dict, actor: int, action: str | None = None) -> int:
        """Delete an account outright, from any state: what's left of their passes is forfeited (no refund), the key
        is revoked, the user is deleted (usage kept anonymized) and so is their Clerk sign-in. Only after `delete_self`
        may the email sign up again (without the one-time credit); an admin's delete keeps it out. Each step commits on
        its own, so a delete cut short (e.g. a busy database) is finished by asking again. Returns how many requests were anonymized."""
        now = time.time()
        # Latest first, so cancelling one never moves another forward.
        for (tid,) in conn.execute(f"SELECT t.id FROM tickets t WHERE t.user_id=? AND t.cancelled_at IS NULL AND {db.TICKET_EFFECTIVE_END}>? "
                                   "ORDER BY t.starts_at DESC", (user["id"], now)).fetchall():
            ticket_call(tickets.cancel, conn, cfg, actor, tid)
        if user["revoked_at"] is None:
            db.revoke(conn, user["id"], actor)
        try:
            n = db.delete_user(conn, user["id"], actor)
        except ValueError as e:
            fail(400, str(e))
        if action:
            db.audit(conn, actor, action, user["email"] or user["name"])
        if user["clerk_id"] and verifier is not None:
            try:
                await verifier.delete_user(user["clerk_id"])
            except (clerk.ClerkError, httpx.HTTPError) as e:
                logger.warning("Clerk user %s not deleted: %s", user["clerk_id"], e)
                db.audit(conn, actor, "clerk_delete_failed", user["email"] or user["name"], {"clerk_id": user["clerk_id"], "error": str(e)})
        return n

    @app.post("/api/me/delete")
    async def me_delete(request: Request):
        """A user deletes their own account: what's left of their tickets is forfeited, then it goes as an admin's
        delete would, and so does their Clerk sign-in. The email may sign up again, without the one-time credit."""
        # The account's own row: a session made with an admin's computer key acts as a user, and is still the admin.
        user = conn.execute("SELECT * FROM users WHERE id=?", (principal(request, write=True)["id"],)).fetchone()
        if user["role"] != "user":
            fail(403, "An admin account cannot delete itself.")
        if str((await _json(request)).get("confirm", "")) != user["name"]:
            fail(400, "Type your name to confirm.")
        await delete_account(dict(user), user["id"], "delete_self")
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    # ---------- browser authorization for `claude-gateway on` (sign-up design section 4) ----------

    def install_command(windows: bool = False) -> str | None:
        if not (cfg.listener.public_url and cfg.listener.dashboard_url):
            return None
        dash = cfg.listener.dashboard_url.rstrip("/")
        return f"irm {dash}/install.ps1 | iex" if windows else f"curl -fsSL {dash}/install | sh"

    def install_file() -> str | None:   # /install.cmd, for the dashboard's download button
        return f"{cfg.listener.dashboard_url.rstrip('/')}/install.cmd" if install_command() else None

    def need_urls():
        if not (cfg.listener.public_url and cfg.listener.dashboard_url):
            fail(503, "This gateway has no [listener] public_url and dashboard_url set, so it can't authorize in the browser.")

    @app.get("/install")
    async def install():
        need_urls()
        return PlainTextResponse(install_sh(cfg), media_type="text/x-shellscript", headers={"Cache-Control": "no-cache"})

    @app.get("/install.ps1")
    async def install_ps1_():
        need_urls()
        return PlainTextResponse(install_ps1(cfg), headers={"Cache-Control": "no-cache"})

    @app.get("/install.cmd")
    async def install_cmd_():
        # The same install as /install.ps1, as a file a Windows user downloads and double-clicks: no terminal to open
        # and no command to paste.
        need_urls()
        return Response(install_cmd(cfg), media_type="application/octet-stream",
                        headers={"Cache-Control": "no-cache", "Content-Disposition": 'attachment; filename="claude-gateway-setup.cmd"'})

    # The client itself, which /install and /install.ps1 download (client_dist: the repository is private).
    def client_file(attr: str, media_type: str):
        d = client_dist.dist()
        if d is None:
            fail(404, "This gateway has no client files to serve.")
        return Response(getattr(d, attr), media_type=media_type, headers={"Cache-Control": "no-cache"})

    @app.get("/client/install.sh")
    async def client_install_sh():
        return client_file("install_sh", "text/x-shellscript; charset=utf-8")

    @app.get("/client/install.ps1")
    async def client_install_ps1():
        return client_file("install_ps1", "text/plain; charset=utf-8")

    @app.get("/client/claude-gateway.tar.gz")
    async def client_tarball():
        return client_file("tarball", "application/gzip")

    @app.get("/client/claude-gateway.zip")
    async def client_zip():
        return client_file("zip", "application/zip")

    def browser_user(request: Request, write: bool = False):
        """Someone signed in to this dashboard in the browser, the only one who may authorize a computer. Not a key
        sent as Bearer, and not a session made from a computer's own key: a leaked key must not mint more."""
        if request.headers.get("authorization") or request.headers.get("x-api-key"):
            fail(403, "Authorize computers in the browser, signed in to the dashboard.")
        user = principal(request, write)
        if user.get("session_key_id"):
            fail(403, "You signed in with a computer's key, which can't authorize another computer. Sign in with "
                      "Google, GitHub, your email or the gateway key the admin gave you.")
        return user

    @app.post("/api/device/start")
    async def device_start(request: Request):
        need_urls()
        ip = client_ip(request)
        starts.check(ip)
        starts.failed(ip)   # every start counts: anyone may make one
        label = " ".join(str((await _json(request)).get("label") or "").split())[:64] or "a computer"
        now = int(time.time())
        conn.execute("DELETE FROM device_requests WHERE expires_at<?", (now,))
        device_code = secrets.token_urlsafe(32)
        while True:
            code = "".join(secrets.choice(USER_CODE_LETTERS) for _ in range(8))
            code = f"{code[:4]}-{code[4:]}"
            try:
                conn.execute("INSERT INTO device_requests(device_hash, user_code, label, created_at, expires_at, ip) VALUES(?,?,?,?,?,?)",
                             (db.hash_key(device_code), code, label, now, now + DEVICE_TTL_S, ip))
                break
            except sqlite3.IntegrityError:
                continue
        page = f"{cfg.listener.dashboard_url.rstrip('/')}/dashboard"
        link = f"{page}#authorize/{code}"
        # For a phone, a QR code of a short link to it (/d/CODE below), all capitals where it can be: QR's
        # alphanumeric mode takes only those, and the code comes out a size or two smaller than the link's.
        # Its rows, "1" a dark module, quiet zone included. Plain ASCII, so the clients draw it in whatever
        # characters their terminal has, whatever the response is decoded as.
        u = urlsplit(cfg.listener.dashboard_url.rstrip("/"))
        short = f"{u.scheme.upper()}://{u.netloc.upper()}{u.path}/D/{code}"
        qr = ["".join("1" if m else "0" for m in row) for row in segno.make(short, error="l", micro=False).matrix_iter(border=2)]
        return {"device_code": device_code, "user_code": code, "verification_uri": f"{page}#authorize",
                "verification_uri_complete": link, "qr": qr, "interval": DEVICE_INTERVAL_S, "expires_in": DEVICE_TTL_S}

    def pending(user_code: str):
        code = "".join(c for c in user_code.upper() if c.isalpha())
        row = conn.execute("SELECT * FROM device_requests WHERE user_code=? AND expires_at>=? AND decision IS NULL",
                           (f"{code[:4]}-{code[4:]}", int(time.time()))).fetchone()
        if row is None:
            fail(404, "No such request waiting: it may have expired (after 10 minutes) or been answered already. "
                      "Run gclaude again for a new code (the first time, the install command).")
        return row

    @app.get("/api/device/{user_code}")
    async def device_view(request: Request, user_code: str):
        browser_user(request)
        row = pending(user_code)
        # The address lets someone spot a request that isn't theirs: the label is whatever the computer says.
        return {"user_code": row["user_code"], "label": row["label"], "created_at": row["created_at"],
                "expires_in": row["expires_at"] - int(time.time()), "ip": row["ip"], "your_ip": client_ip(request)}

    @app.post("/api/device/{user_code}/{decision}")
    async def device_decide(request: Request, user_code: str, decision: str):
        user = browser_user(request, write=True)
        if decision not in ("approve", "deny"):
            fail(404, "Unknown action.")
        row = pending(user_code)
        if conn.execute("UPDATE device_requests SET user_id=?, decision=? WHERE id=? AND decision IS NULL",
                        (user["id"], "approved" if decision == "approve" else "denied", row["id"])).rowcount != 1:
            fail(404, "That request was answered already.")
        db.audit(conn, user["id"], f"device_{decision}", user["name"], {"label": row["label"], "ip": row["ip"]})
        return {"ok": True}

    @app.post("/api/device/token")
    async def device_token(request: Request):
        need_urls()
        body = await _json(request)
        now = time.time()
        row = conn.execute("SELECT * FROM device_requests WHERE device_hash=?", (db.hash_key(str(body.get("device_code", ""))),)).fetchone()
        if row is None:
            fail(400, "invalid_grant")
        if row["expires_at"] < now:
            conn.execute("DELETE FROM device_requests WHERE id=?", (row["id"],))
            fail(400, "expired_token")
        if row["decision"] is None:
            too_soon = row["last_poll_at"] is not None and now - row["last_poll_at"] < DEVICE_INTERVAL_S - 0.5
            conn.execute("UPDATE device_requests SET last_poll_at=? WHERE id=?", (now, row["id"]))
            fail(400, "slow_down" if too_soon else "authorization_pending")
        # Only one poll may take the answer: the key is made now and never stored in plain text.
        if conn.execute("DELETE FROM device_requests WHERE id=? AND decision IS NOT NULL", (row["id"],)).rowcount != 1:
            fail(400, "invalid_grant")
        user = conn.execute("SELECT * FROM users WHERE id=?", (row["user_id"],)).fetchone()
        if row["decision"] != "approved" or user is None or user["revoked_at"] is not None or not user["enabled"]:
            fail(400, "access_denied")
        key = db.add_machine_key(conn, user["id"], row["label"])
        return {"key": key, "user": user["name"], "url": cfg.listener.public_url.rstrip("/"),
                "dashboard": cfg.listener.dashboard_url.rstrip("/")}

    # ---------- machines: the keys authorized from the browser ----------

    @app.get("/api/keys")
    async def keys_list(request: Request, user_id: int | None = None):
        user = principal(request)
        uid = user_id if is_admin(user) and user_id is not None else user["id"]
        return {"keys": db.machine_keys(conn, uid)}

    @app.post("/api/keys/{key_id}/remove")
    async def key_remove(request: Request, key_id: int):
        user = principal(request, write=True)
        row = conn.execute("SELECT user_id FROM keys WHERE id=?", (key_id,)).fetchone()
        if row is None or (row["user_id"] != user["id"] and not is_admin(user)):
            fail(404, "No such machine.")
        # A computer's own key (sent as Bearer, or the session made from it) may sign that computer out and
        # nothing more: a leaked laptop key must not sign the owner's other computers out.
        own = user.get("machine_key_id") or user.get("session_key_id")
        if own and own != key_id:
            fail(403, "A computer's key can only remove that computer. Sign in with your first key to manage "
                      "the others.")
        return {"ok": True, "removed": db.remove_machine_key(conn, row["user_id"], key_id, user["id"])}

    # ---------- admin actions ----------

    def target_user(ref) -> dict:
        u = db.find_user(conn, ref) if ref not in (None, "") else None
        if u is None:
            fail(404, f"No user {ref!r}.")
        return u

    # ---------- pass app keys (2026-11-18 spec) ----------

    def not_a_computer(user, bots: bool = False):
        # A leaked laptop key must not mint app keys that outlive the laptop's removal, nor revoke the owner's others
        # (nor make, change or delete the owner's chatbots).
        if user.get("machine_key_id") or user.get("session_key_id"):
            if bots:
                fail(403, "A computer's key cannot manage chatbots. Sign in with your first key to manage them.")
            fail(403, "A computer's key cannot manage app keys. Sign in with your first key to manage them.")

    def need_passes():
        if not cfg.tickets.enabled:
            fail(404, "Passes are not enabled on this gateway.")

    def pass_call(fn, *args):
        try:
            return fn(*args)
        except passkeys.PassKeyError as e:
            fail(400, str(e))

    @app.get("/api/me/passkeys")
    async def me_passkeys(request: Request, tz_offset_s: int = 0, tz: str = ""):
        user = principal(request)
        need_passes()
        tz_offset_s = max(-50400, min(50400, tz_offset_s))
        # has_pass: what passkeys.evaluate asks first, so the tab can say whether a key would be served now.
        has_pass = tickets.is_gated(conn, user["id"]) and bool(tickets.running(conn, user["id"], time.time()))
        return {"enabled": cfg.tickets.enabled, "has_pass": has_pass, "keys": passkeys.keys(conn, user["id"]),
                "usage": passkeys.usage(conn, user["id"], time.time() - 30 * 86400, tz_offset_s, tz[:64] or None),
                "base_url": cfg.listener.public_url}

    @app.post("/api/me/passkeys")
    async def me_passkey_add(request: Request):
        user = principal(request, write=True)
        need_passes()
        not_a_computer(user)
        body = await _json(request)
        kid, raw = pass_call(passkeys.create_key, conn, user["id"], str(body.get("label", "")))
        return {"ok": True, "id": kid, "key": raw}

    @app.post("/api/me/passkeys/{kid}/revoke")
    async def me_passkey_revoke(request: Request, kid: int):
        user = principal(request, write=True)
        need_passes()
        not_a_computer(user)
        if not passkeys.revoke_key(conn, user["id"], kid, user["id"]):
            fail(404, "No such app key.")
        return {"ok": True}

    @app.get("/api/admin/users/{uid}/passkeys")
    async def admin_user_passkeys(request: Request, uid: int):
        admin(request)
        need_passes()
        u = target_user(str(uid))
        return {"keys": passkeys.keys(conn, u["id"])}

    @app.post("/api/admin/passkeys")
    async def admin_passkey_add(request: Request):
        actor = admin(request, write=True)
        need_passes()
        body = await _json(request)
        u = target_user(body.get("user"))
        kid, raw = pass_call(passkeys.create_key, conn, u["id"], str(body.get("label", "")), actor["id"])
        return {"ok": True, "id": kid, "key": raw, "name": u["name"]}

    @app.post("/api/admin/passkeys/{kid}/revoke")
    async def admin_passkey_revoke(request: Request, kid: int):
        actor = admin(request, write=True)
        need_passes()
        owner = passkeys.key_owner(conn, kid)
        if owner is None or not passkeys.revoke_key(conn, owner, kid, actor["id"]):
            fail(404, "No such app key.")
        return {"ok": True}

    # ---------- site chatbots (2026-11-29 design, 4.1, 4.7, 4.8) ----------

    # Crawls started here, by bot id, held until done: asyncio keeps only weak references to tasks, and one bot crawls
    # at a time (a running row from elsewhere also blocks, for crawl.STALE_S).
    crawls: dict[int, asyncio.Task] = {}
    app.state.chatbot_crawls = crawls
    verified_at: dict[int, float] = {}   # bot id -> when its origins were last checked here (VERIFY_COOLDOWN_S)

    BOT_NEEDS_PASS = "Chatbots run on a pass; get a pass to set one up."

    def need_chatbots():
        if not cfg.chatbots.enabled:
            fail(404, "Chatbots are not enabled on this gateway.")

    def writer(request: Request, pass_needed: bool = True):
        user = principal(request, write=True)
        need_chatbots()
        not_a_computer(user, bots=True)
        # Bots answer on their owner's pass (4.1): only a pass account makes, changes, checks, crawls or turns one on.
        # Deleting stays open, so a former pass holder can still remove a bot.
        if pass_needed and not has_pass(user):
            fail(403, BOT_NEEDS_PASS)
        return user

    def has_pass(user) -> bool:
        return cfg.tickets.enabled and tickets.is_gated(conn, user["id"])

    def reader(request: Request):
        user = principal(request)
        need_chatbots()
        return user

    def own_bot(user, bot_id: int) -> dict:
        bot = cb_store.get(conn, bot_id)
        if bot is None or bot["user_id"] != user["id"]:
            fail(404, "No such bot.")   # never 403: another user's ids stay unknown
        return bot

    def any_bot(bot_id: int) -> dict:
        bot = cb_store.get(conn, bot_id)
        if bot is None:
            fail(404, "No such bot.")
        return bot

    def crawl_summary(crawl_id) -> dict | None:
        if crawl_id is None:
            return None
        r = conn.execute("SELECT id, started_at, ended_at, status, tokens, pages_ok, pages_failed, reason "
                         "FROM chatbot_crawls WHERE id=?", (crawl_id,)).fetchone()
        return dict(r) if r else None

    def latest_crawl_id(bot_id: int):
        return conn.execute("SELECT MAX(id) FROM chatbot_crawls WHERE bot_id=?", (bot_id,)).fetchone()[0]

    def bot_view(bot: dict, now: float) -> dict:
        public = cfg.chatbots.public_url.rstrip("/")
        out = {k: v for k, v in bot.items() if k != "pass_key_id"}
        out["enabled"] = bool(bot["enabled"])
        out["snippet"] = f'<script src="{public}/w/{bot["public_id"]}.js" async></script>'
        out["active_crawl"] = crawl_summary(bot["active_crawl_id"])
        out["latest_crawl"] = crawl_summary(latest_crawl_id(bot["id"]))
        out["crawling"] = bot["id"] in crawls or crawl_running(bot["id"], now)
        out["messages_today"] = cb_gate.messages_today(conn, bot, now)
        out["pass_use"] = cb_gate.pass_use(conn, cfg, bot, now)
        return out

    def crawl_running(bot_id: int, now: float) -> bool:
        return conn.execute("SELECT 1 FROM chatbot_crawls WHERE bot_id=? AND status='running' AND started_at>?",
                            (bot_id, int(now - cb_crawl.STALE_S))).fetchone() is not None

    def crawl_pages(crawl_id) -> dict | None:
        c = crawl_summary(crawl_id)
        if c is None:
            return None
        rows = conn.execute("SELECT url, title, lang, tokens, LENGTH(text) AS chars, error FROM chatbot_pages "
                            "WHERE crawl_id=? ORDER BY url", (crawl_id,))
        return {"crawl": c, "pages": [dict(r) for r in rows]}

    def conversations(bot: dict, days: int) -> dict:
        days = max(1, min(RETENTION_DAYS, days))
        return {"conversations": cb_store.transcripts(conn, bot["id"], time.time() - days * 86400), "days": days}

    def conversation(bot: dict, cid: str) -> dict:
        r = conn.execute("SELECT id, bot_id, started_at, last_at, page_url, messages FROM chatbot_conversations WHERE id=?",
                         (cid,)).fetchone()
        if r is None or r["bot_id"] != bot["id"]:
            fail(404, "No such conversation.")
        return {"conversation": {k: r[k] for k in ("id", "started_at", "last_at", "page_url", "messages")},
                "messages": cb_store.transcript(conn, cid)}

    def body_on(body: dict) -> bool:
        if not isinstance(body.get("on"), bool):
            fail(400, "Send on: true or false.")
        return body["on"]

    @app.get("/api/me/chatbots")
    async def me_chatbots(request: Request):
        user = reader(request)
        now = time.time()
        return {"bots": [bot_view(b, now) for b in cb_store.for_user(conn, user["id"])],
                "public_url": cfg.chatbots.public_url.rstrip("/"), "max": MAX_BOTS, "default_model": cfg.chatbots.default_model,
                "has_pass": has_pass(user)}

    @app.post("/api/me/chatbots")
    async def me_chatbot_add(request: Request):
        user = writer(request)
        bot = cb_store.create(conn, cfg, user["id"], await _json(request))
        return {"ok": True, "bot": bot_view(bot, time.time())}

    @app.post("/api/me/chatbots/{bot_id}")
    async def me_chatbot_edit(request: Request, bot_id: int):
        user = writer(request)
        own_bot(user, bot_id)
        bot = cb_store.update(conn, cfg, bot_id, user["id"], await _json(request))
        return {"ok": True, "bot": bot_view(bot, time.time())}

    @app.post("/api/me/chatbots/{bot_id}/delete")
    async def me_chatbot_delete(request: Request, bot_id: int):
        user = writer(request, pass_needed=False)
        own_bot(user, bot_id)
        cb_store.delete(conn, bot_id, user["id"])
        return {"ok": True}

    @app.post("/api/me/chatbots/{bot_id}/enabled")
    async def me_chatbot_enabled(request: Request, bot_id: int):
        user = writer(request, pass_needed=False)
        on = body_on(await _json(request))
        if on and not has_pass(user):   # turning one off never needs a pass, as deleting it doesn't
            fail(403, BOT_NEEDS_PASS)
        own_bot(user, bot_id)
        bot = cb_store.set_enabled(conn, bot_id, user["id"], on)
        return {"ok": True, "bot": bot_view(bot, time.time())}

    @app.post("/api/me/chatbots/{bot_id}/verify")
    async def me_chatbot_verify(request: Request, bot_id: int):
        user = writer(request)
        bot = own_bot(user, bot_id)
        now = time.time()
        # Each check fetches the site's pages: repeated clicks must not hammer it.
        if now - verified_at.get(bot_id, 0.0) < VERIFY_COOLDOWN_S:
            fail(429, "The site was just checked; wait half a minute before checking again.")
        verified_at[bot_id] = now
        checks = await asyncio.gather(*(cb_crawl.verify_origin(o, bot["owner_token"], fetcher=cb_fetch.fetch)
                                        for o in bot["origins"]))
        bot = cb_store.set_verified(conn, bot_id, user["id"], [o for o, ok in zip(bot["origins"], checks) if ok])
        return {"ok": True, "origins": [{"origin": o, "ok": ok} for o, ok in zip(bot["origins"], checks)],
                "bot": bot_view(bot, time.time())}

    @app.post("/api/me/chatbots/{bot_id}/refresh")
    async def me_chatbot_refresh(request: Request, bot_id: int):
        user = writer(request)
        own_bot(user, bot_id)
        # Checked and claimed with no await between, so two clicks cannot both start one.
        if bot_id in crawls or crawl_running(bot_id, time.time()):
            fail(409, "A crawl is already running for this bot.")
        # On the dashboard's loop, which outlives the request; its queries go through the gateway's pool (crawl.run).
        task = asyncio.create_task(cb_crawl.run(gw.db, bot_id, fetcher=cb_fetch.fetch))
        crawls[bot_id] = task

        def done(t: asyncio.Task):
            crawls.pop(bot_id, None)
            if not t.cancelled() and t.exception() is not None:
                logger.error("chatbot %d: crawl failed", bot_id, exc_info=t.exception())
        task.add_done_callback(done)
        return {"ok": True}

    @app.get("/api/me/chatbots/{bot_id}/pages")
    async def me_chatbot_pages(request: Request, bot_id: int):
        bot = own_bot(reader(request), bot_id)
        return {"active": crawl_pages(bot["active_crawl_id"]), "latest": crawl_pages(latest_crawl_id(bot_id)),
                "cap": CONTENT_CAP_TOKENS}

    @app.get("/api/me/chatbots/{bot_id}/transcripts")
    async def me_chatbot_transcripts(request: Request, bot_id: int, days: int = RETENTION_DAYS):
        return conversations(own_bot(reader(request), bot_id), days)

    @app.get("/api/me/chatbots/{bot_id}/transcripts/{cid}")
    async def me_chatbot_transcript(request: Request, bot_id: int, cid: str):
        return conversation(own_bot(reader(request), bot_id), cid)

    @app.get("/api/me/chatbots/{bot_id}/privacy")
    async def me_chatbot_privacy(request: Request, bot_id: int, lang: str = "en"):
        bot = own_bot(reader(request), bot_id)
        if lang not in CHATBOT_PRIVACY:
            fail(400, "The language must be en, de or fa.")
        return {"text": chatbot_privacy(bot, cfg.chatbots.public_url, lang)}

    @app.get("/api/admin/users/{uid}/chatbots")
    async def admin_user_chatbots(request: Request, uid: int):
        admin(request)
        need_chatbots()
        u = target_user(str(uid))
        now = time.time()
        return {"bots": [bot_view(b, now) for b in cb_store.for_user(conn, u["id"])]}

    @app.post("/api/admin/chatbots/{bot_id}/enabled")
    async def admin_chatbot_enabled(request: Request, bot_id: int):
        actor = admin(request, write=True)
        need_chatbots()
        bot = any_bot(bot_id)
        if body_on(await _json(request)):   # an admin only turns a bot off (4.8); its owner turns it on
            fail(400, "Admins can only turn a bot off.")
        bot = cb_store.set_enabled(conn, bot_id, bot["user_id"], False, actor["id"])
        return {"ok": True, "bot": bot_view(bot, time.time())}

    @app.post("/api/admin/chatbots/{bot_id}/delete")
    async def admin_chatbot_delete(request: Request, bot_id: int):
        actor = admin(request, write=True)
        need_chatbots()
        bot = any_bot(bot_id)
        cb_store.delete(conn, bot_id, bot["user_id"], actor["id"])
        return {"ok": True}

    @app.get("/api/admin/chatbots/{bot_id}/transcripts")
    async def admin_chatbot_transcripts(request: Request, bot_id: int, days: int = RETENTION_DAYS):
        admin(request)
        need_chatbots()
        return conversations(any_bot(bot_id), days)

    @app.get("/api/admin/chatbots/{bot_id}/transcripts/{cid}")
    async def admin_chatbot_transcript(request: Request, bot_id: int, cid: str):
        admin(request)
        need_chatbots()
        return conversation(any_bot(bot_id), cid)

    @app.post("/api/admin/users")
    async def create_user(request: Request):
        actor = admin(request, write=True)
        body = await _json(request)
        name = str(body.get("name", "")).strip()
        role = body.get("role", "user")
        if not name or len(name) > 64 or role not in ("user", "admin"):
            fail(400, "Need a name of 1-64 characters and role user or admin.")
        if conn.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
            fail(409, f"User {name!r} already exists.")
        uid, key = db.create_user(conn, name, role=role)
        if cfg.tickets.enabled:   # served from the account with the most free room (spec §3)
            placement.assign(conn, cfg, uid, time.time())
        db.audit(conn, actor["id"], "user_add", name, {"role": role})
        return {"ok": True, "id": uid, "name": name, "key": key}

    @app.get("/api/admin/users/{uid}/ips")
    async def admin_user_ips(request: Request, uid: int):
        admin(request)   # addresses are the admin's alone: never in a user's own views
        ips = db.user_ips(conn, uid, limit=IPS_SHOWN + 1)
        return {"ips": ips[:IPS_SHOWN], "more": len(ips) > IPS_SHOWN}

    # ---------- free trial (design 2026-11-14) ----------

    @app.post("/api/admin/users/{uid}/trial")
    async def admin_user_trial(request: Request, uid: int):
        """A trial claim for any user; `confirm` when they already had a trial or a pass (409 names which)."""
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        c = trials.admin_grant(conn, cfg, actor["id"], target_user(uid), time.time(), confirm=bool(body.get("confirm")))
        if cfg.email is not None:
            mail.spawn(trials.send_claim_mail(conn, cfg, c["id"], None))   # in the user's last order's language
        return {"ok": True, "expires_at": c["expires_at"]}

    @app.get("/api/admin/trial")
    async def admin_trial(request: Request):
        admin(request)
        return trials.admin_view(conn, cfg, time.time())

    @app.put("/api/admin/trial")
    async def admin_trial_settings(request: Request):
        actor = admin(request, write=True)
        trials.set_settings(conn, cfg, actor["id"], await _json(request))
        return trials.admin_view(conn, cfg, time.time())

    @app.get("/api/me/trial")
    async def my_trial(request: Request):
        user = principal(request)
        if not cfg.tickets.enabled:
            return {"can_claim": False, "reason": "off", "claim": None}
        return trials.offer(conn, cfg, user, time.time()) | {"turnstile_site_key": cfg.tickets.turnstile_site_key
                                                              if cfg.tickets.turnstile_on() else None}

    @app.post("/api/me/trial/claim")
    async def my_trial_claim(request: Request):
        """The user's own claim; Turnstile-checked when the gateway has it, before anything is stored."""
        user = principal(request, write=True)
        need_tickets()
        body = await _json(request)
        if cfg.tickets.turnstile_on():
            ip = client_ip(request)
            token = str(body.get("turnstile_token") or "")
            try:
                ok = bool(token) and await turnstile.verify(cfg.tickets.turnstile_secret(), token, None if ip == "unknown" else ip)
            except turnstile.TurnstileUnavailable as e:
                logger.warning("turnstile unavailable: %s", e)
                raise HTTPException(status_code=503, detail="The verification service is not answering; try again in a moment.",
                                    headers={"Retry-After": "30"}) from e
            if not ok:
                fail(400, "The verification failed; please try again.")
        c = trials.claim(conn, cfg, user, time.time())
        if cfg.email is not None:
            mail.spawn(trials.send_claim_mail(conn, cfg, c["id"], "fa" if body.get("lang") == "fa" else "en"))
        return trials.offer(conn, cfg, user, time.time())

    @app.post("/api/me/trial/start")
    async def my_trial_start(request: Request):
        user = principal(request, write=True)
        need_tickets()
        t = trials.start(conn, cfg, user["id"], time.time())
        return {"ok": True, "starts_at": t["starts_at"], "ends_at": t["ends_at"]}

    @app.put("/api/admin/users/{uid}/account")
    async def user_account(request: Request, uid: int):
        # The subscription the user's requests go to while no pass of theirs runs (their passes keep their own).
        actor = admin(request, write=True)
        u = target_user(uid)
        account = (await _json(request)).get("account")
        if not isinstance(account, str) or account not in {r["account"] for r in list_accounts(conn)}:
            fail(400, f"No subscription account '{account}'." if account else "Pick a linked subscription account.")
        conn.execute("UPDATE users SET account=? WHERE id=?", (account, u["id"]))
        db.audit(conn, actor["id"], "user_account_set", u["name"], {"account": account, "from": u["account"]})
        return {"ok": True, "account": account}

    @app.get("/api/admin/users/{uid}/passes")
    async def user_passes(request: Request, uid: int):
        """A user's passes and limits as their own dashboard reads them (/api/me/status's limits, /api/me/tickets)."""
        admin(request)
        u = target_user(uid)
        now = time.time()
        picked = limits.pick(conn, cfg, u["id"], now)
        states = limits.states(conn, cfg, u["id"], now=now, picked=picked)
        weekly = next((s for s in states if s.kind == "share_7d" and s.tier is not None), None)
        weeks = limits.ticket_weeks(conn, cfg, u["id"], now, weekly, picked) if weekly is not None else None
        views = [limits.user_view(s) for s in states]
        views = [v | {"weeks": weeks} if weeks and v["kind"] == "weekly_limit" else v for v in views]
        return {"limits": views, "paused": not cfg.tickets.enabled and tickets.is_gated(conn, u["id"]),
                "tickets": passcard.build(conn, cfg, u["id"], now) if cfg.tickets.enabled else {"enabled": False}}

    @app.post("/api/admin/users/{uid}/{action}")
    async def user_action(request: Request, uid: int, action: str):
        actor = admin(request, write=True)
        u = target_user(uid)
        if action in ("revoke", "disable") and u["id"] == actor["id"]:
            fail(400, "You cannot disable or revoke your own account.")
        if action == "rotate":
            return {"ok": True, "key": db.rotate_key(conn, u["id"], actor["id"])}
        if action == "routes_key":
            try:
                return {"ok": True, "key": db.set_routes_key(conn, u["id"], actor["id"])}
            except ValueError as e:
                fail(400, str(e))
        if action == "upgrade":
            # From the one-time credit to a daily allowance: limits apply together, so the credit has to go.
            try:
                daily = float((await _json(request)).get("cost_daily", 100))
            except (TypeError, ValueError):
                daily = -1.0
            if not (daily > 0 and math.isfinite(daily)):
                fail(400, "Need a daily amount in dollars above 0.")
            conn.execute("DELETE FROM limits WHERE user_id=? AND kind='cost_total'", (u["id"],))
            conn.execute("INSERT OR REPLACE INTO limits(user_id, kind, scope, value, unit, updated_at, updated_by) VALUES(?,?,?,?,?,?,?)",
                         (u["id"], "cost_daily", "*", f"{daily:g}", "usd", int(time.time()), actor["id"]))
            db.audit(conn, actor["id"], "upgrade", u["name"], {"cost_daily": daily})
            return {"ok": True}
        if action == "routes_key_remove":
            return {"ok": True, "removed": db.remove_routes_key(conn, u["id"], actor["id"])}
        if action == "delete":
            if str((await _json(request)).get("confirm", "")) != u["name"]:
                fail(400, "Type the user's name to confirm.")
            if u["id"] == actor["id"]:
                fail(400, "You cannot delete your own account.")
            return {"ok": True, "anonymized_requests": await delete_account(dict(u), actor["id"])}
        if action == "ungate":   # also while tickets are off: the way out of "Tickets are paused"
            ticket_call(tickets.ungate, conn, actor["id"], u["id"], end_live=not cfg.tickets.enabled)
            return {"ok": True}
        if action == "enable":
            if u["revoked_at"] is not None:
                fail(400, "A revoked user cannot be re-enabled; delete them and add them again for a new key.")
            db.set_enabled(conn, u["id"], True, actor["id"])
        elif action == "disable":
            db.set_enabled(conn, u["id"], False, actor["id"])
        elif action == "revoke":
            db.revoke(conn, u["id"], actor["id"])
        elif action == "rename":
            set_name(u["id"], (await _json(request)).get("name", ""), actor["id"])
        else:
            fail(404, f"Unknown action {action!r}.")
        return {"ok": True}

    @app.post("/api/admin/limits")
    async def set_limit(request: Request):
        actor = admin(request, write=True)
        body = await _json(request)
        u = target_user(body.get("user") or body.get("user_id"))
        try:
            scope, value, unit = limits.validate(str(body.get("kind", "")), body.get("scope") or "*", body.get("value", ""), body.get("unit"))
        except ValueError as e:
            fail(400, str(e))
        kind = body["kind"]
        conn.execute("INSERT OR REPLACE INTO limits(user_id, kind, scope, value, unit, updated_at, updated_by) VALUES(?,?,?,?,?,?,?)",
                     (u["id"], kind, scope, value, unit, int(time.time()), actor["id"]))
        db.audit(conn, actor["id"], "limit_set", f"{u['name']}:{kind}:{scope}", {"value": value, "unit": unit})
        return {"ok": True, "user": u["name"], "kind": kind, "scope": scope, "value": value, "unit": unit}

    @app.post("/api/admin/limits/delete")
    async def delete_limit(request: Request):
        actor = admin(request, write=True)
        body = await _json(request)
        u = target_user(body.get("user") or body.get("user_id"))
        kind, scope = str(body.get("kind", "")), body.get("scope") or "*"
        if conn.execute("DELETE FROM limits WHERE user_id=? AND kind=? AND scope=?", (u["id"], kind, scope)).rowcount == 0:
            fail(404, "No such limit.")
        db.audit(conn, actor["id"], "limit_clear", f"{u['name']}:{kind}:{scope}")
        return {"ok": True}

    # ---------- paid tickets (design 2026-10-03) ----------

    def ticket_call(fn, *args, **kw):
        try:
            return fn(*args, **kw)
        except (tickets.CapacityError, tickets.QuoteChanged) as e:
            fail(409, str(e))
        except tickets.TicketError as e:
            fail(400, str(e))
        except sqlite3.OperationalError as e:
            # BEGIN IMMEDIATE waits out busy_timeout, then gives up while another writer (e.g. the CLI) holds the lock.
            if "locked" not in str(e) and "busy" not in str(e):
                raise
            raise HTTPException(status_code=503, detail="The database is busy; try again in a few seconds.",
                                headers={"Retry-After": "5"}) from e

    def need_tickets():
        if not cfg.tickets.enabled:
            fail(404, "Passes are not enabled on this gateway.")

    # --- Subscription accounts (spec 2026-10-13): the same paste-the-code login as `claude-proxy login --account` ---

    def account_call(fn, *args):
        try:
            return fn(*args)
        except (oauth_login.LoginError, ValueError) as e:
            fail(400, str(e))

    @app.get("/api/admin/accounts")
    async def accounts(request: Request):
        admin(request)
        now, out = time.time(), []
        f = plans.factors(conn)
        for r in list_accounts(conn):
            a, st = r["account"], credential(r["account"])
            seen, plan = plans.detected(conn, a), plans.plan(conn, a)
            passes = conn.execute(f"SELECT COALESCE(SUM(starts_at<=?), 0), COALESCE(SUM(starts_at>?), 0) FROM tickets t WHERE "
                                  f"t.account=? AND t.cancelled_at IS NULL AND {db.TICKET_EFFECTIVE_END}>?", (now, now, a, now)).fetchone()
            out.append({"account": a, "label": r["label"] or a, "email": r["email"],
                        "state": r["state"], "healthy": st.healthy, "detail": st.detail,
                        "expires_at": st.expires_at, "updated_at": r["updated_at"],
                        # The plan it sells on: the admin's pick, else what Anthropic's latest profile names.
                        "plan": plan, "plan_detected": seen["plan"] if seen else None,
                        "rate_limit_tier": seen["rate_limit_tier"] if seen else None, "plan_override": plans.override(conn, a),
                        "pending_change": plans.pending_change(conn, a), "sells": plans.sells(conn, a),
                        "factor": f[plan] if plan else None, "running_passes": passes[0], "queued_passes": passes[1],
                        "assigned_users": conn.execute("SELECT COUNT(*) FROM users WHERE account=?", (a,)).fetchone()[0]})
        return {"accounts": out, "factors": f, "plans": plans.PLAN_LABELS, "sizes_pending": db.sizes_pending(conn)}

    @app.put("/api/admin/accounts/{account}/plan")
    async def account_plan(request: Request, account: str):
        # The admin's pick of the account's plan, over what Anthropic reports; null goes back to the detected one.
        actor = admin(request, write=True)
        acct = view_account(account)
        body = await _json(request)
        if "plan" not in body or (body["plan"] is not None and body["plan"] not in plans.PLANS):
            fail(400, "Pick the plan: pro, max_5x or max_20x, or null for the one Anthropic reports.")
        plan = plans.set_override(conn, acct, body["plan"], actor["id"])
        db.convert_pending_sizes(conn, actor["id"])   # the default account's plan finishes the pass-size conversion
        return {"ok": True, "plan": plan, "sells": plans.sells(conn, acct)}

    @app.post("/api/admin/accounts/{account}/plan/ack")
    async def account_plan_ack(request: Request, account: str):
        # The admin has seen the plan Anthropic now reports: the account may sell again.
        actor = admin(request, write=True)
        acct = view_account(account)
        plans.acknowledge(conn, acct, actor["id"])
        db.convert_pending_sizes(conn, actor["id"])
        return {"ok": True, "sells": plans.sells(conn, acct)}

    @app.put("/api/admin/plan_factors")
    async def plan_factors(request: Request):
        # How many Claude Pro weeks one plan holds, weekly and per 5 hours; a sold pass keeps the shares it was sold at.
        actor = admin(request, write=True)
        body = await _json(request)
        try:
            return {"ok": True, "factors": plans.set_factor(conn, str(body.get("plan", "")), body.get("f_7d"), body.get("f_5h"),
                                                            actor["id"])}
        except ValueError as e:
            fail(400, str(e))

    @app.post("/api/admin/accounts/{account}/refresh")
    async def account_refresh(request: Request, account: str):
        # Ask Anthropic for the plan now rather than at the next hourly check: a plan just bought or changed.
        admin(request, write=True)
        acct = view_account(account)
        if acct not in gw.pollers:
            gw.sync_accounts()   # linked from another process since the last poll interval
        if acct not in gw.pollers or not await gw.on_proxy_loop(gw.pollers[acct].check_plan(time.time())):
            fail(502, "Anthropic did not send the subscription's details; try again shortly.")
        return {"ok": True, "profile": quota.latest_profile(conn, account=acct)}

    @app.post("/api/admin/accounts/{account}/login/start")
    async def account_login_start(request: Request, account: str):
        actor = admin(request, write=True)
        url = account_call(oauth_login.start, conn, cfg, account)
        db.audit(conn, actor["id"], "login_start", f"oauth:{account}")
        return {"url": url}

    @app.post("/api/admin/accounts/{account}/login/finish")
    async def account_login_finish(request: Request, account: str):
        actor = admin(request, write=True)
        code = str((await _json(request)).get("code", "")).strip()
        if not code:
            fail(400, "Paste the code the sign-in page showed.")
        try:
            record = await oauth_login.finish(conn, cfg, gw.http, code, account, actor["id"])
        except (oauth_login.LoginError, ValueError) as e:
            fail(400, str(e))
        # Served from now on, without a restart; its plan read at once (a re-link may be another plan), so its passes
        # can be priced and sold. The read runs on the proxy's loop, which owns the backend's HTTP client and lock.
        gw.sync_accounts()
        if account in gw.pollers:
            gw.pollers[account].next_plan_check = 0.0
            gw.wake_pollers()
        return {"ok": True, "email": record.get("account"), "expires_at": record.get("expires_at")}

    @app.post("/api/admin/accounts/{account}/remove")
    async def account_remove(request: Request, account: str):
        actor = admin(request, write=True)
        account_call(oauth_login.remove_account, conn, account, actor["id"])
        gw.sync_accounts()
        return {"ok": True}

    @app.get("/api/admin/rates")
    async def rates(request: Request):
        admin(request)
        need_tickets()
        now, n, out = time.time(), names(), []
        for code, step in tickets.currencies(cfg).items():
            if code == "USD":
                continue
            r = tickets.current_rate(conn, code)
            out.append({"currency": code, "round_to": step, "rate": r["rate"] if r else None, "set_at": r["set_at"] if r else None,
                        "set_by": n.get(r["set_by"]) if r and r["set_by"] else None, "stale": bool(r and tickets.rate_is_stale(r, now))})
        return {"rates": out}

    @app.post("/api/admin/rates")
    async def set_rate(request: Request):
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        return {"ok": True, "rate": ticket_call(tickets.set_rate, conn, cfg, str(body.get("currency", "")).upper(),
                                                _number(body.get("rate"), "The rate"), actor["id"])}

    @app.get("/api/admin/prices")
    async def prices(request: Request):
        admin(request)
        need_tickets()
        return {"tiers": tickets.effective_tiers(conn, cfg), "recommended": tickets.recommended(conn, cfg),
                "lengths": LENGTHS, "prices": tickets.prices(conn), "discounts": tickets.discounts(conn, time.time(), include_ended=True),
                "vat_percent": cfg.zarinpal.vat_percent if cfg.zarinpal else 0}

    @app.post("/api/admin/prices")
    async def set_price(request: Request):
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        usd = body.get("usd")   # empty: off sale
        ticket_call(tickets.set_price, conn, cfg, str(body.get("tier", "")), str(body.get("length", "")),
                    None if usd in (None, "") else _number(usd, "The price"), actor["id"])
        return {"ok": True}

    @app.post("/api/admin/recommended")
    async def set_recommended(request: Request):
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        tier, length = body.get("tier") or "", str(body.get("length") or "")
        return {"ok": True, "recommended": ticket_call(tickets.set_recommended, conn, cfg, str(tier), length, actor["id"])}

    @app.post("/api/admin/sizes")
    async def set_size(request: Request):
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        tier = str(body.get("tier", ""))
        if "size_5h" in body:   # one size per call, like a price: the form posts each changed cell
            size = ticket_call(tickets.set_size_5h, conn, cfg, tier, _number(body.get("size_5h"), "The 5-hour size"), actor["id"])
            return {"ok": True, "tier": tier, "size_5h": size}
        size = ticket_call(tickets.set_size, conn, cfg, tier, _number(body.get("size"), "The size"), actor["id"])
        return {"ok": True, "tier": tier, "size": size}

    @app.post("/api/admin/discounts")
    async def create_discount(request: Request):
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        starts_at = _number(body.get("starts_at"), "starts_at (epoch seconds)", whole=True)
        ends_at = _number(body.get("ends_at"), "ends_at (epoch seconds)", whole=True)
        pct = None if body.get("pct") in (None, "") else _number(body["pct"], "The percentage off")
        usd = None if pct is not None else _number(body.get("usd"), "The discounted price")
        d = ticket_call(tickets.create_discount, conn, cfg, str(body.get("tier", "")), str(body.get("length", "")),
                        usd, starts_at, ends_at, actor["id"], pct=pct)
        return {"ok": True, "discount": d}

    @app.post("/api/admin/discounts/{did}/cancel")
    async def cancel_discount(request: Request, did: int):
        actor = admin(request, write=True)
        need_tickets()
        ticket_call(tickets.cancel_discount, conn, did, actor["id"])
        return {"ok": True}

    # ---------- referrals (design 2026-11-07): the admin tab ----------

    @app.get("/api/admin/referrals")
    async def admin_referrals(request: Request):
        admin(request)
        v = referrals.admin_view(conn, time.time())
        for r in v["waiting"]:   # the tier's display label, as orders_list gives every order (tier_label above)
            r["label"] = tier_label(r["tier"])
        return v

    @app.put("/api/admin/referrals/settings")
    async def admin_referrals_settings(request: Request):
        actor = admin(request, write=True)
        body = await _json(request)
        s = referrals.set_settings(conn, actor["id"], body)
        return {"ok": True, "settings": dataclasses.asdict(s)}

    @app.post("/api/admin/referrals/rewards/{rid}/approve")
    async def admin_referrals_approve(request: Request, rid: int):
        actor = admin(request, write=True)
        status = referrals.approve(conn, actor["id"], rid, time.time())
        return {"ok": True, "status": status}

    @app.post("/api/admin/referrals/rewards/{rid}/refuse")
    async def admin_referrals_refuse(request: Request, rid: int):
        actor = admin(request, write=True)
        referrals.refuse(conn, actor["id"], rid, time.time())
        return {"ok": True}

    @app.post("/api/admin/referrals/units/{uid}/cancel")
    async def admin_referrals_cancel_unit(request: Request, uid: int):
        actor = admin(request, write=True)
        referrals.cancel_unit(conn, actor["id"], uid, time.time())
        return {"ok": True}

    # ---------- referrals (design 2026-11-07): what the user sees (task 6) ----------

    @app.get("/api/referrals/me")
    async def referrals_me(request: Request):
        user = principal(request)
        return referrals.my_status(conn, cfg, user["id"], time.time())

    @app.get("/api/referrals/quote")
    async def referrals_quote_api(request: Request, tier: str = "", length: str = "", currency: str | None = None):
        """What a new order of this tier and length would get from referrals.quote(), priced like the price list (the
        same round_local), in `currency` when it is one of this gateway's, else the display currency, falling back to
        USD without a rate (referrals.local_quote): the order dialog's struck-through original price, discount and
        final price, and its Pay button's amount in Toman. Changes nothing but expire (quote()'s own): no unit is
        held, no order recorded."""
        user = principal(request)
        need_tickets()
        try:
            return referrals.local_quote(conn, cfg, user["id"], tier, length,
                                         currency if currency in tickets.currencies(cfg) else display_currency(), time.time())
        except tickets.TicketError as e:
            fail(400, str(e))

    @app.get("/api/referrals/quotes")
    async def referrals_quotes_api(request: Request, currency: str | None = None):
        """The batch form for the price list (final review #3): local_quote for every tier and length with a price,
        in one call per render. `quotes` is empty when no discount applies to this user (none would, on any pass)."""
        user = principal(request)
        need_tickets()
        now, cur = time.time(), currency if currency in tickets.currencies(cfg) else display_currency()
        out = []
        for tier in cfg.tickets.tiers:
            for length in LENGTHS:
                try:
                    q = referrals.local_quote(conn, cfg, user["id"], tier, length, cur, now)
                except tickets.TicketError:   # no price: not on sale, the price list leaves it out too
                    continue
                if q is None:   # no discount for this user at all: the same answer for every pass
                    return {"quotes": []}
                out.append({"tier": tier, "length": length, **q})
        return {"quotes": out}

    def ticket_state(t: dict, now: float) -> str:
        if t["cancelled_at"] is not None:
            return "cancelled"
        if t["effective_end"] <= now:
            return "ended"
        if t["starts_at"] > now:
            return "queued"
        # Running, but at a limit with nothing back before it ends: the user's dashboard calls it used up, so does this.
        return "used_up" if limits.gone(t, limits.pass_states(conn, cfg, t, now), now) else "active"

    @app.get("/api/admin/tickets")
    async def tickets_list(request: Request, user_id: int | None = None, deleted: str | None = None, account: str | None = None):
        admin(request)
        need_tickets()
        now, n = time.time(), names()
        where, params = ("WHERE t.user_id=?", (user_id,)) if user_id is not None else ("", ())
        if deleted is not None:   # a deleted user's tickets keep only the name stored at grant
            where, params = "WHERE t.user_id IS NULL AND t.user_name=?", (deleted,)
        if account is not None:   # one account's passes (the picker's); without it, every account's
            where, params = f"{where} {'AND' if where else 'WHERE'} t.account=?", (*params, view_account(account))
        rows = [dict(r) for r in conn.execute(f"SELECT {tickets.TICKET_COLS} FROM tickets t {where} ORDER BY t.starts_at DESC, t.id DESC LIMIT 500", params)]
        # Each pass's points of this week, from its own account's figures.
        linked = {r["account"] for r in list_accounts(conn)}
        week = {}
        for a in {t["account"] for t in rows} & linked:
            week |= capacity_mod.week_use(conn, cfg, a, now)["passes"]
        served = capacity_mod.pass_tokens(conn, cfg, rows, now)   # each pass's tokens over its life
        for t in rows:
            t |= {"state": ticket_state(t, now), "granted_by_name": n.get(t["granted_by"]), "bonuses": tickets.bonuses(conn, t["id"]),
                  "week": week.get(t["id"]), "tokens": served[t["id"]]}
            if t["user_id"] is not None:   # the user's current name, falling back to the name stored at grant for a deleted user
                t["user_name"] = n.get(t["user_id"], t["user_name"])
        gone = [r[0] for r in conn.execute("SELECT DISTINCT user_name FROM tickets WHERE user_id IS NULL ORDER BY user_name")]
        # Free trials claimed or granted but not started yet: no pass until they start, listed beside the passes.
        claims = [] if deleted is not None else trials.waiting_claims(conn, cfg, now, user_id)
        for c in claims:
            c["granted_by_name"] = n.get(c["granted_by"])
        return {"tickets": rows, "deleted_users": gone, "trial_claims": claims}

    def grant_args(body) -> tuple:
        return (target_user(body.get("user") or body.get("user_id")), str(body.get("tier", "")), str(body.get("length", "")),
                str(body.get("currency") or "USD").upper())

    @app.post("/api/admin/tickets/preview")
    async def ticket_preview(request: Request):
        admin(request)
        need_tickets()
        body = await _json(request)
        u, tier, length, currency = grant_args(body)
        # From an order: its referral discount is applied, as the grant will apply it (referrals design).
        order_id = None if body.get("order_id") in (None, "") else _number(body["order_id"], "order_id", whole=True)
        return ticket_call(tickets.preview, conn, cfg, u, tier, length, currency, time.time(), bool(body.get("start_now")),
                           order_id, bool(body.get("over_5h")), bool(body.get("over_end")), bool(body.get("over_week")),
                           account=str(body["account"]) if body.get("account") else None)   # absent: placement's pick

    @app.post("/api/admin/tickets")
    async def ticket_grant(request: Request):
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        u, tier, length, currency = grant_args(body)
        remove = [(str(r.get("kind", "")), str(r.get("scope") or "*")) for r in body.get("remove_limits") or [] if isinstance(r, dict)]
        # The price and rate the preview showed: required, and a grant at a price the admin did not see is refused (409).
        if body.get("usd") is None or body.get("rate") is None:
            fail(400, "Preview the pass first and send the usd and rate it showed.")
        quoted = {k: _number(body[k], k) for k in ("usd", "rate")}
        # Granted from an order: it is marked done in the same transaction, or the grant is refused (409, OrderError).
        # With order_id the order row's stored terms version governs (no new tick); a direct grant needs the tick.
        order_id = None if body.get("order_id") in (None, "") else _number(body["order_id"], "order_id", whole=True)
        terms_version = body.get("terms_version") if order_id is None else None
        t = ticket_call(tickets.grant, conn, cfg, actor["id"], u, tier, length, currency, note=str(body.get("note") or ""),
                        remove_limits=remove, confirm_stale_rate=bool(body.get("confirm_stale_rate")),
                        expect_usd=quoted["usd"], expect_rate=quoted["rate"], order_id=order_id, terms_version=terms_version,
                        start_now=bool(body.get("start_now")), over_5h=bool(body.get("over_5h")),
                        over_end=bool(body.get("over_end")), over_week=bool(body.get("over_week")),
                        account=str(body["account"]) if body.get("account") else None)
        if order_id is not None and cfg.email is not None:   # the buyer hears their order is done, after the response
            mail.spawn(orders.send_granted(conn, cfg, order_id))
        return {"ok": True, "ticket": t}

    @app.post("/api/admin/tickets/{tid}/move")
    async def ticket_move(request: Request, tid: int):
        # To another subscription account, keeping its size in Pro weeks and what it used; `dry_run`: the preview.
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        if not isinstance(body.get("account"), str) or not body["account"]:
            fail(400, "Pick the subscription account to move the pass to.")
        dry = bool(body.get("dry_run"))
        return {"ok": True, "dry_run": dry, **ticket_call(tickets.move, conn, cfg, actor["id"], tid, body["account"], dry_run=dry)}

    @app.post("/api/admin/tickets/{tid}/cancel")
    async def ticket_cancel(request: Request, tid: int):
        actor = admin(request, write=True)
        need_tickets()
        return {"ok": True, **ticket_call(tickets.cancel, conn, cfg, actor["id"], tid)}

    @app.post("/api/admin/trial-claims/{cid}/cancel")
    async def trial_claim_cancel(request: Request, cid: int):
        actor = admin(request, write=True)
        need_tickets()
        return {"ok": True, "claim": trials.cancel_claim(conn, actor["id"], cid, time.time())}

    @app.post("/api/admin/tickets/{tid}/bonus")
    async def ticket_bonus(request: Request, tid: int):
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        share = _number(body.get("share_pct") or 0, "share_pct")
        days = _number(body.get("extra_days") or 0, "extra_days", whole=True)
        starts_at = None if body.get("starts_at") in (None, "") else _number(body["starts_at"], "starts_at", whole=True)
        ends_at = None if body.get("ends_at") in (None, "") else _number(body["ends_at"], "ends_at", whole=True)
        r = ticket_call(tickets.add_bonus, conn, cfg, actor["id"], tid, share_pct=share, extra_days=days, starts_at=starts_at, ends_at=ends_at,
                        note=str(body.get("note") or ""))
        return {"ok": True, **r}

    @app.get("/api/admin/subscription")
    async def subscription(request: Request, account: str | None = None):
        # The subscription's latest profile from Anthropic, as sent: the header pill's details dialog shows it.
        admin(request)
        now = time.time()
        acct = view_account(account)
        if acct is None:
            return {"account": None, "profile": None, "ends_at_set": None, "ends_at": None, "weekly_reset": None}
        week = tickets.week_bounds(conn, cfg, now, account=acct)
        return {"account": acct, "profile": quota.latest_profile(conn, account=acct), "ends_at_set": tickets.subscription_end_set(conn, acct),
                "ends_at": tickets.subscription_end(conn, week, now, acct), "weekly_reset": week[1] if week else None}

    @app.post("/api/admin/subscription/end")
    async def set_subscription_end(request: Request, account: str | None = None):
        # The subscription's end: no pass is sold, granted or offered to run past it (capacity.check_sub_end).
        actor = admin(request, write=True)
        body = await _json(request)
        v = body.get("ends_at")
        end = None if v in (None, "") else _number(v, "ends_at", whole=True)
        acct = view_account(account)
        if acct is None:   # none linked: nothing to set an end for
            fail(404, f"No subscription account '{account or ''}'.")
        return {"ok": True, "ends_at_set": ticket_call(tickets.set_subscription_end, conn, end, actor["id"], acct)}

    @app.get("/api/admin/capacity")
    async def capacity(request: Request, account: str | None = None):
        admin(request)
        need_tickets()
        now = time.time()
        # With no account linked the panel reads nothing: its queries match no account.
        acct = view_account(account) or ""
        util = {}
        for b in BUCKETS:
            att = quota.attribution(conn, cfg.pricing, b, now=now, stale_after_s=cfg.quota.stale_after_s, account=acct)
            util[b] = {"utilization_pct": att["utilization_pct"], "stale": att["stale"]}
        end_set = tickets.subscription_end_set(conn, acct)
        return {**tickets.capacity(conn, cfg, now, acct), "utilization": util,
                "subscription_end": end_set if end_set is not None and end_set > now else None}

    def display_currency() -> str:
        return next(iter(cfg.tickets.currencies), "USD")

    @app.get("/api/pricing")
    async def pricing_api():
        # Public: prices, discounts, the rate date, the usage hints and whether a purchase is possible. Nothing else.
        need_tickets()
        now = time.time()
        # `now`: the page counts discounts down on the server's clock, so a visitor's clock ahead of it can't loop reloads.
        out = {**tickets.price_table(conn, cfg, now, display_currency()), "now": now, "terms_version": tickets.TERMS_VERSION}
        if cfg.tickets.turnstile_on():   # public by design: the home page's order dialog renders the widget with it
            out["turnstile_site_key"] = cfg.tickets.turnstile_site_key
        out["trial"] = trials.public_offer(conn, cfg, now)   # None: no trial offered now (off, or today's are taken)
        return out

    @app.get("/pricing")
    async def pricing_page():
        # The price list lives on the home page now; old links land on its pricing section.
        need_tickets()
        return RedirectResponse("/#pricing", status_code=308)

    @app.get("/api/me/tickets")
    async def me_tickets(request: Request):
        user = principal(request)
        if not cfg.tickets.enabled:
            return {"enabled": False}
        now = time.time()
        return passcard.build(conn, cfg, user["id"], now)

    @app.post("/api/me/payments/{pid}/refund")
    async def pass_refund(request: Request, pid: int):
        """Cancel the buyer's own unused pass paid by payment `pid` through ZarinPal at most 15 minutes ago, and
        reverse the payment. 409 when it can no longer be refunded; 502 when ZarinPal refused or did not answer."""
        user = principal(request, write=True)
        need_tickets()
        await refunds.refund(conn, cfg, user, pid)
        return {"ok": True}

    # ---------- order requests (design 2026-10-04) ----------
    # OrderError raised in here becomes its own status and message (_order_error above).

    def tier_label(tier: str) -> str:
        return cfg.tickets.tiers[tier].label if tier in cfg.tickets.tiers else tier

    def pay_url(o: dict) -> str | None:
        """A payment link's address (links spec, section 3): the dashboard host, which sends the buyer to sign in."""
        return f"{(cfg.listener.dashboard_url or cfg.listener.home_url).rstrip('/')}/pay/{o['pay_code']}" if o.get("pay_code") else None

    def my_order(user_id: int) -> dict | None:
        """What the buyer's dashboard shows: their open order, or their latest closed one until dismissed."""
        m = orders.mine(conn, user_id)
        return m | {"label": tier_label(m["tier"])} if m else None

    def place_order(body: dict, **kw) -> dict:
        # An unpaid order only while the admin's Payment selector allows it.
        if not payments.manual_orders(payments.pay_mode(conn, cfg)):
            fail(409, "Ordering without paying online is off; pay with ZarinPal.")
        o = ticket_call(orders.create, conn, cfg, tier=str(body.get("tier") or ""), length=str(body.get("length") or ""),
                        currency=str(body.get("currency") or "USD").upper(), message=str(body.get("message") or ""),
                        terms_version=body.get("terms_version"), lang=str(body.get("lang") or ""),
                        start_now=bool(body.get("start_now")), **kw)
        if cfg.email is not None:   # after the response: a slow mail server never delays it
            mail.spawn(orders.dispatch(conn, cfg, o["id"]))
        return o

    @app.post("/api/orders")
    async def order_public(request: Request):
        """A visitor's order from the home page. Only with Turnstile configured; the token is checked before anything is stored."""
        need_tickets()
        if not cfg.tickets.turnstile_on():
            fail(404, "Ordering without signing in is not set up on this gateway.")
        body = await _json(request)
        ip = client_ip(request)
        ticket_call(orders.visitor_limited, conn, None if ip == "unknown" else ip)   # no Cloudflare call once over a limit
        token = str(body.get("turnstile_token") or "")
        try:
            ok = bool(token) and await turnstile.verify(cfg.tickets.turnstile_secret(), token, None if ip == "unknown" else ip)
        except turnstile.TurnstileUnavailable as e:
            logger.warning("turnstile unavailable: %s", e)
            raise HTTPException(status_code=503, detail="The verification service is not answering; try again in a moment.",
                                headers={"Retry-After": "30"}) from e
        if not ok:
            fail(400, "The verification failed; please try again.")
        o = place_order(body, name=str(body.get("name") or ""), email=str(body.get("email") or ""), ip=ip)
        # Nothing about the order (the visitor has no view of it) but whether a confirmation was queued, so the page
        # promises an email only when one is on its way.
        return {"ok": True, "confirmation": o["buyer_mail"] == "pending"}

    @app.post("/api/me/orders")
    async def order_mine(request: Request):
        user = principal(request, write=True)
        need_tickets()
        body = await _json(request)
        # The account email (verified by Clerk), else one typed in the dialog: stored on the order only, never in
        # users.email, which Clerk sign-in matches against (spec section 2).
        place_order(body, name=user["name"], email=user["email"] or str(body.get("email") or ""), user_id=user["id"])
        return {"ok": True, "order": my_order(user["id"])}

    @app.get("/api/me/orders")
    async def orders_mine(request: Request):
        user = principal(request)
        need_tickets()
        return {"order": my_order(user["id"])}

    # ---------- online payment (payments design, 2026-10-05) ----------

    @app.post("/api/orders/pay")
    async def order_pay(request: Request):
        user = principal(request, write=True)
        need_tickets()
        body = await _json(request)
        # As for an order: the account email, else one typed in the dialog, stored on the order only.
        email = user["email"] or str(body.get("email") or "")
        return await payments.start(conn, cfg, user, str(body.get("tier") or ""), str(body.get("length") or ""), email,
                                    terms_version=body.get("terms_version"), lang=str(body.get("lang") or ""),
                                    start_now=bool(body.get("start_now")))

    @app.get("/pay/callback")
    async def pay_callback(Authority: str = "", Status: str = ""):
        # No session: the authority names the payment, and its ticket only ever goes to the payment's own user.
        try:
            p = await payments.callback(conn, cfg, Authority, Status)
        except payments.PaymentError:
            return HTMLResponse("<!doctype html><title>Payment not found</title><p>This payment link is not known.</p>",
                                status_code=404, headers=PAGE_HEADERS)
        # p["changed"] (set only on the call that actually moved the payment): two callbacks can race on the same
        # authority and both see it paid, so the status alone would send the mail twice.
        if p.get("changed") and p["status"] in ("paid", "paid_unfulfilled") and cfg.email is not None:
            mail.spawn(payments.send_mails(conn, cfg, p["id"]))
        if p.get("changed") and p["status"] in ("paid", "paid_unfulfilled") and tg is not None:
            mail.spawn(telegram.after_payment(conn, cfg, gw.http, p["id"]))
        return RedirectResponse(f"{cfg.listener.dashboard_url.rstrip('/')}/dashboard#payment/{p['id']}", status_code=302)

    @app.get("/pay/{code}")
    async def paylink_open(code: str):
        """A payment link: straight to the dashboard, which keeps #paylink/<code> through sign-in. No lookup here, so
        the address says nothing about the code."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", code):
            fail(404, "Not found.")
        return RedirectResponse(f"{(cfg.listener.dashboard_url or cfg.listener.home_url).rstrip('/')}/dashboard#paylink/{code}",
                                status_code=302)

    @app.get("/api/me/payments/{pid}")
    async def my_payment(request: Request, pid: int):
        user = principal(request)
        row = conn.execute("SELECT p.*, o.tier, o.length, o.upgrade_of FROM payments p JOIN orders o ON o.id=p.order_id WHERE p.id=? AND p.user_id=?",
                           (pid, user["id"])).fetchone()
        if row is None:
            fail(404, "No such payment.")
        # The buyer sees ZarinPal's message for a failed payment; never the card, the authority or an internal reason.
        return {"id": row["id"], "status": row["status"], "amount": row["amount"], "ref_id": row["ref_id"], "tier": row["tier"],
                "label": tier_label(row["tier"]), "length": row["length"], "upgrade": row["upgrade_of"] is not None,
                "error_shown": row["error"] if row["status"] == "failed" else None}

    @app.get("/api/me/paylinks/{code}")
    async def my_paylink(request: Request, code: str):
        """What a payment link is to the signed-in user (links spec, section 4); never the admin's note or the code."""
        user = principal(request)
        need_tickets()
        s = payments.link_state(conn, user, code)
        out = {k: s[k] for k in ("state", "message", "email", "unfulfilled") if k in s}
        if "order" in s:
            o = s["order"]
            out |= {"tier": o["tier"], "label": tier_label(o["tier"]), "length": o["length"], "amount": o["quoted_amount"],
                    "currency": o["currency"], "pay_by": o["pay_by"], "terms_version": tickets.TERMS_VERSION}
        return out

    @app.post("/api/me/paylinks/{code}/pay")
    async def pay_my_paylink(request: Request, code: str):
        user = principal(request, write=True)
        need_tickets()
        body = await _json(request)
        return await payments.pay_link(conn, cfg, user, code, body.get("terms_version"))

    @app.post("/api/me/tickets/pin")
    async def pass_pin(request: Request):
        """`{"pass": i, "starts_at": t}`: the i-th running pass (as /api/me/tickets lists them; it must still start at t)
        serves first; `{"pass": null}`: the oldest does again (2026-10-28)."""
        user = principal(request, write=True)
        need_tickets()
        body = await _json(request)
        i, pick = body.get("pass"), None
        if i is not None:
            run = tickets.running(conn, user["id"], time.time())
            if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(run) or run[i]["starts_at"] != body.get("starts_at"):
                fail(409, "That pass is not running.")
            pick = run[i]
        # Switched to while at a limit: requests wait for it from now on rather than use another pass (pass_pin_hold).
        # A pass used up for good never holds (limits.gone).
        now = time.time()
        sts = limits.pass_states(conn, cfg, pick, now) if pick is not None else []
        hold = int(now) if any(st.exceeded for st in sts) and not limits.gone(pick, sts, now) else 0   # the switch's time
        conn.execute("UPDATE users SET pass_pin=?, pass_pin_hold=? WHERE id=?", (pick and pick["id"], hold, user["id"]))
        db.audit(conn, user["id"], "pass_pin", user["name"], {"ticket_id": pick and pick["id"]})
        return {"ok": True}

    @app.post("/api/me/tickets/start")
    async def pass_start_now(request: Request):
        """`{"pass": i, "starts_at": t}`: the i-th pass as /api/me/tickets lists them (running ones, then queued), queued
        to start at t, starts now instead; 409 when there is no room for it now. Cannot be undone."""
        user = principal(request, write=True)
        need_tickets()
        body = await _json(request)
        now = time.time()
        i = body.get("pass")
        live = tickets.running(conn, user["id"], now) + [t for t in tickets.user_tickets(conn, user["id"])
                                                         if t["cancelled_at"] is None and t["starts_at"] > now]
        if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(live) or live[i]["starts_at"] <= now \
                or live[i]["starts_at"] != body.get("starts_at"):
            fail(409, "That pass is not queued.")
        try:
            ticket_call(tickets.start_now, conn, cfg, user["id"], live[i]["id"], now)
        except HTTPException as e:
            # The user never learns about the account behind the gateway: no points or percents.
            if e.status_code == 409 and e.detail == NO_REPORT:
                fail(409, "Passes are temporarily unavailable; try again in a few minutes.")
            if e.status_code == 409:
                fail(409, "There is no free capacity to start this pass now; it will start as scheduled.")
            raise
        return {"ok": True}

    @app.post("/api/me/orders/{oid}/{action}")
    async def order_mine_action(request: Request, oid: int, action: str):
        user = principal(request, write=True)
        need_tickets()
        if action == "pay":   # the open order paid online at its quote: the browser goes on to the address returned
            return await payments.pay_order(conn, cfg, user, oid)
        if action == "withdraw":
            ticket_call(orders.withdraw, conn, user["id"], oid)
            if cfg.email is not None:   # the buyer gets a confirmation, after the response
                mail.spawn(orders.send_closed(conn, cfg, oid))
        elif action == "dismiss":
            ticket_call(orders.dismiss, conn, user["id"], oid)
        else:
            fail(404, f"Unknown action {action!r}.")
        return {"ok": True, "order": my_order(user["id"])}

    # ---------- Telegram bot (design 2026-11-05) ----------

    tg = telegram.Telegram(conn, cfg, gw.http) if telegram.on(cfg) else None
    app.state.telegram = tg

    if tg is not None:
        @app.post("/telegram/webhook")
        async def telegram_webhook(request: Request):
            # No session: Telegram's secret-token header is the only credential (section 2). Compared as bytes: a
            # non-ASCII header must fail the comparison, not raise (hmac.compare_digest rejects mixed/non-ASCII str).
            header = request.headers.get("x-telegram-bot-api-secret-token", "").encode("utf-8", "surrogateescape")
            secret = (cfg.telegram.webhook_secret() or "").encode("utf-8")
            if not hmac.compare_digest(header, secret):
                fail(403, "Forbidden.")
            try:
                update = await request.json()
            except ValueError:
                return {"ok": True}   # nothing to handle, and a retry would not help
            await tg.handle(update)
            return {"ok": True}

    def need_telegram():
        if tg is None:
            fail(404, "The Telegram bot is not set up on this gateway.")

    @app.get("/api/telegram")
    async def telegram_status(request: Request):
        user = principal(request)
        if tg is None:
            return {"on": False}
        return {"on": True, "bot": cfg.telegram.bot_username, "connected": telegram.connected(conn, user["id"])}

    @app.post("/api/telegram/link")
    async def telegram_link(request: Request):
        user = principal(request, write=True)
        need_telegram()
        return {"url": f"https://t.me/{cfg.telegram.bot_username}?start={telegram.new_link_code(conn, user['id'])}"}

    @app.post("/api/telegram/unlink")
    async def telegram_unlink(request: Request):
        user = principal(request, write=True)
        need_telegram()
        telegram.unlink(conn, user["id"], user["id"])
        return {"ok": True}

    @app.get("/api/admin/orders")
    async def orders_list(request: Request, status: str = "open"):
        admin(request)
        need_tickets()
        rows = orders.admin_list(conn, status)
        for o in rows:
            o["label"] = tier_label(o["tier"])
            o["pay_url"] = pay_url(o)
            # Offered in the link dialog, never linked by itself (spec section 7).
            o["suggested_user"] = orders.suggest_user(conn, o) if o["user_id"] is None and o["status"] in orders.OPEN else None
            pay = conn.execute("SELECT status, amount, ref_id, card_pan, reverse_started_at, reversed_at FROM payments "
                               "WHERE order_id=? ORDER BY id DESC LIMIT 1", (o["id"],)).fetchone()
            # `refund`: "done" once ZarinPal reversed it (refunds.py), "unconfirmed" while a reverse went unanswered.
            o["payment"] = None if pay is None else {k: pay[k] for k in ("status", "amount", "ref_id", "card_pan")} | {
                "refund": "done" if pay["reversed_at"] else "unconfirmed" if pay["reverse_started_at"] else None}
        # `pay_mode`: the Payment selector itself, None without a [zarinpal] section (no selector then); `zarinpal_down`: ZarinPal can't take a payment now (not set up, or a stale Toman rate).
        # `mail_servers`: with [email.alt], the two SMTP servers, the one tried first marked.
        e = cfg.email
        servers = None if e is None or e.alt is None else [
            {"id": k, "label": s.name(), "first": (k == "alt") == mail.alt_first(conn)} for k, s in (("main", e), ("alt", e.alt))]
        return {"orders": rows, "new": orders.new_count(conn), "pay_mode": payments.pay_mode(conn, cfg),
                "zarinpal_down": not payments.ready(conn, cfg), "mail_servers": servers}

    @app.post("/api/admin/orders/mail_server")
    async def orders_mail_server(request: Request):
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        if cfg.email is None or cfg.email.alt is None:
            fail(404, "Only one mail server is set up ([email.alt] is not in the config).")
        if body.get("server") not in ("main", "alt"):
            fail(400, "server must be main or alt.")
        mail.set_alt_first(conn, actor["id"], body["server"] == "alt")
        return {"ok": True, "server": body["server"]}

    @app.post("/api/admin/orders/pay_mode")
    async def orders_pay_mode(request: Request):
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        if body.get("mode") not in payments.MODES:
            fail(400, "mode must be zarinpal, manual or both.")
        payments.set_pay_mode(conn, actor["id"], body["mode"])
        return {"ok": True, "pay_mode": body["mode"]}

    # ---------- payment links (spec 2026-11-04) ----------

    @app.get("/api/admin/orders/link_quote")
    async def paylink_quote(request: Request, tier: str = "", length: str = ""):
        """The list price in Toman the link dialog prefills."""
        admin(request)
        need_tickets()
        return {"amount": ticket_call(orders.link_price, conn, cfg, tier, length, payments.CURRENCY, time.time())[1]}

    @app.post("/api/admin/orders/link")
    async def paylink_create(request: Request):
        actor = admin(request, write=True)
        need_tickets()
        b = await _json(request)
        o = ticket_call(payments.create_link, conn, cfg, actor["id"], email=b.get("email"), tier=str(b.get("tier") or ""),
                        length=str(b.get("length") or ""), pay_by=b.get("pay_by"), amount=b.get("amount"), note=b.get("note"))
        return {"ok": True, "order": o, "url": pay_url(o)}

    @app.post("/api/admin/orders/{oid}")
    async def order_action(request: Request, oid: int):
        actor = admin(request, write=True)
        need_tickets()
        body = await _json(request)
        action = body.get("action")
        if action == "contacted":
            o = ticket_call(orders.set_status, conn, actor["id"], oid, "contacted")
        elif action == "decline":
            o = ticket_call(orders.set_status, conn, actor["id"], oid, "declined", note=body.get("note"))
            if cfg.email is not None:   # the buyer hears it, after the response; the note stays the admin's
                mail.spawn(orders.send_closed(conn, cfg, oid))
        elif action == "note":
            o = ticket_call(orders.set_note, conn, actor["id"], oid, body.get("note"))
        elif action == "link":
            create, ref = bool(body.get("create")), body.get("user_id") or body.get("user")
            if isinstance(ref, str) and ref.isdigit() and len(ref) > 18 or isinstance(ref, int) and not 0 < ref < 2 ** 63:
                fail(404, "No such user.")
            uid = target_user(ref)["id"] if not create and ref not in (None, "") else None   # neither: orders.link says so
            o = ticket_call(orders.link, conn, cfg, actor["id"], oid, user_id=uid, create=create)
        elif action == "upgrade":   # an upgrade order placed while they were sold; a ticket order through the grant dialog
            o = ticket_call(orders.get, conn, oid)
            if o["upgrade_of"] is None or o["user_id"] is None:
                fail(400, "This order is not an upgrade.")
            ticket_call(tickets.upgrade, conn, cfg, actor["id"], target_user(o["user_id"]), o["upgrade_of"], o["tier"], o["currency"],
                        note=f"Order #{oid}", order_id=oid)
            o = orders.get(conn, oid)
            if cfg.email is not None:
                mail.spawn(orders.send_granted(conn, cfg, oid))
        else:
            fail(400, "action must be contacted, decline, note, link or upgrade.")
        return {"ok": True, "order": o}

    # ---------- page ----------

    @app.get("/")
    async def root(request: Request, home: str | None = None):
        # Visitors get the home page; a signed-in browser goes on to its dashboard unless it asks for the page (?home,
        # the admin's preview). A stale cookie counts as signed out, or the visitor would land on a sign-in screen.
        signed_in = db.find_session(conn, request.cookies.get(COOKIE, "")) is not None
        if not cfg.tickets.enabled or (signed_in and home is None):
            return RedirectResponse("/dashboard")
        html = versioned("home.html", ("i18n.js", "home.js", "home.css", "app.css"))
        html = prerender_fa(html).replace("https://rahkar.pro/", f"{home_base(request)}/").replace("<!--latest-posts-->", blog.latest())
        # The dashboard's install commands, for the FAQ's setup answer (home.js draws them as the dashboard does).
        steps = json.dumps({"unix": install_command(), "windows": install_command(windows=True), "windows_file": install_file()}).replace("</", "<\\/")
        html = html.replace("<!--install-->", f'<script type="application/json" id="install-data">{steps}</script>')
        return HTMLResponse(html, headers=PAGE_HEADERS)

    def home_base(request: Request) -> str:
        """Where the public home page lives: [listener] home_url, else this host."""
        return (cfg.listener.home_url or str(request.base_url)).rstrip("/")

    def on_home_host(request: Request) -> bool:
        return not cfg.listener.home_url or request.url.hostname == urlsplit(cfg.listener.home_url).hostname

    # Search engines index the home page, blog and privacy page, on the home host only: the dashboard's copy of the home
    # page would be a duplicate, and the rest needs sign-in.
    @app.get("/robots.txt")
    async def robots(request: Request):
        if not cfg.tickets.enabled:
            return PlainTextResponse("User-agent: *\nDisallow: /\n")
        if not on_home_host(request):   # every response there says noindex (HomeHost), which crawlers must fetch to see
            return PlainTextResponse("User-agent: *\nAllow: /\n")
        return PlainTextResponse("User-agent: *\nAllow: /$\nAllow: /privacy\nAllow: /blog\nAllow: /video\nAllow: /static/\nAllow: /api/pricing\nAllow: /sitemap.xml\n"
                                 f"Allow: /{INDEXNOW_KEY}.txt\nDisallow: /\n\n"
                                 f"Sitemap: {home_base(request)}/sitemap.xml\n")

    @app.get(f"/{INDEXNOW_KEY}.txt")
    async def indexnow_key(request: Request):
        if not cfg.tickets.enabled or not on_home_host(request):
            fail(404, "Not found.")
        return PlainTextResponse(INDEXNOW_KEY)

    @app.get("/sitemap.xml")
    async def sitemap(request: Request):
        if not cfg.tickets.enabled or not on_home_host(request):
            fail(404, "Not found.")
        base = home_base(request)
        urls = "".join(f"<url><loc>{base}{path}</loc></url>" for path in ("/", "/privacy", "/video", "/blog"))
        urls += "".join(f"<url><loc>{base}/blog/{p.slug}</loc><lastmod>{p.date.isoformat()}</lastmod></url>" for p in blog.posts())
        return Response('<?xml version="1.0" encoding="UTF-8"?>\n'
                        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>\n',
                        media_type="application/xml")

    @app.get("/blog")
    async def blog_index(request: Request):
        if not cfg.tickets.enabled:
            fail(404, "Not found.")
        return HTMLResponse(blog.index_page(home_base(request)), headers=PAGE_HEADERS)

    @app.get("/blog/feed.xml")
    async def blog_feed(request: Request):
        if not cfg.tickets.enabled:
            fail(404, "Not found.")
        return Response(blog.feed(home_base(request)), media_type="application/rss+xml")

    @app.get("/video")
    async def video_page(request: Request):
        if not cfg.tickets.enabled:
            fail(404, "Not found.")
        return HTMLResponse(blog.video_page(home_base(request)), headers=PAGE_HEADERS)

    @app.get("/blog/{slug}")
    async def blog_post(request: Request, slug: str):
        post = blog.find(slug) if cfg.tickets.enabled else None
        if post is None:
            fail(404, "Not found.")
        prices = tickets.price_table(conn, cfg, time.time(), display_currency())
        return HTMLResponse(blog.post_page(home_base(request), post, prices), headers=PAGE_HEADERS)

    @app.get("/d/{code}")
    @app.get("/D/{code}")   # as the QR code spells it
    async def device_short_link(code: str):
        code = "".join(c for c in code.upper() if c in USER_CODE_LETTERS)
        page = f"{cfg.listener.dashboard_url.rstrip('/')}/dashboard#authorize"
        return RedirectResponse(f"{page}/{code[:4]}-{code[4:]}" if len(code) == 8 else page)

    @app.get("/r/{code}")
    async def ref_link(request: Request, code: str):
        """A user's personal referral link (home host; the home host's HomeHost middleware sends it on here). Stores
        the code in a cookie for 30 days, first one wins, then sends the visitor on to the home page. An unknown
        code still redirects, just with no cookie: nothing for `clerk_account`/`referrals.attach` to resolve later."""
        resp = RedirectResponse("/", status_code=302)
        if not request.cookies.get("ref") and referrals.user_by_code(conn, code) is not None:
            resp.set_cookie("ref", code, max_age=30 * 86400, httponly=True, samesite="lax",
                            secure=cfg.listener.secure_cookies, path="/")
        return resp

    def versioned(page: str, assets: tuple[str, ...]) -> str:
        """The page with each asset URL carrying its content hash, so a CDN or browser cache picks up a deploy."""
        html = (STATIC / page).read_text(encoding="utf-8")
        for name in assets:
            v = hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:12]
            html = html.replace(f'"/static/{name}"', f'"/static/{name}?v={v}"')
        return html

    # Asset URLs carry a content hash, so a CDN or browser that caches them still picks up a deploy.
    @app.get("/dashboard")
    @app.get("/admin")   # the same page, offering the admin's password sign-in instead of Clerk and keys
    async def page():
        html = versioned("index.html", ("i18n.js", "app.js", "app.css", "clerk-fa-IR.js"))
        if cfg.tickets.enabled:   # the header and the sign-in page link the public price list, signed in or not
            html = html.replace("pricing-link hidden", "pricing-link")
        return HTMLResponse(html, headers=PAGE_HEADERS)

    @app.get("/privacy")
    async def privacy():
        # Linked from the Google sign-in consent screen, which requires a privacy policy. The retention period is
        # configurable, so both the no-JS English fallback and the meta tag privacy.js reads get the real value.
        html = versioned("privacy.html", ("i18n.js", "privacy.js", "app.css"))
        html = html.replace("after 180 days", f"after {cfg.retention_days} days")
        html = html.replace('name="retention-days" content="180"', f'name="retention-days" content="{cfg.retention_days}"')
        return HTMLResponse(html, headers=PAGE_HEADERS)

    @app.get("/static/{name}")
    async def static(name: str, v: str | None = None):
        path = (STATIC / name).resolve()
        if path.parent != STATIC.resolve() or not path.is_file():
            fail(404, "Not found.")
        return FileResponse(path, headers={"Cache-Control": "public, max-age=31536000, immutable" if v else "no-cache"})

    return app


def _number(v, what: str, whole: bool = False):
    """A number from a request body: finite and of a sane size, so NaN, Infinity or 1e300 is a 400 here rather than a
    500 further on; with `whole`, a whole number (1.5 is refused, not truncated)."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        fail(400, f"{what} must be a number.")
    try:
        n = float(v)
    except ValueError:
        fail(400, f"{what} must be a number.")
    if not math.isfinite(n) or abs(n) > 1e12:
        fail(400, f"{what} must be a finite number of sensible size.")
    if whole:
        if not n.is_integer():
            fail(400, f"{what} must be a whole number.")
        return int(n)
    return n


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        fail(400, "Expected a JSON body.")
    if not isinstance(body, dict):
        fail(400, "Expected a JSON object.")
    return body


def install_sh(cfg) -> str:
    """What `curl -fsSL <dashboard>/install | sh` runs: install.sh, then `claude-gateway on` for this gateway."""
    q = shlex.quote
    dash = cfg.listener.dashboard_url.rstrip("/")
    # From this gateway when it has the client files (client_dist), else from the configured installer_url.
    url, env = ((f"{dash}/client/install.sh", f"CLAUDE_GATEWAY_TARBALL={q(dash + '/client/claude-gateway.tar.gz')} ")
                if client_dist.dist() else (cfg.signup.installer_url, ""))
    return ("#!/bin/sh\n"
            f"# Installs claude-gateway and connects this computer to {cfg.listener.dashboard_url}: it opens the\n"
            "# browser to authorize it, then sets up gclaude.\n"
            "set -eu\n"
            f"curl -fsSL --connect-timeout 15 --max-time 60 {q(url)} | {env}sh -s -- on --url {q(cfg.listener.public_url.rstrip('/'))} "
            f"--dashboard {q(dash)} \"$@\"\n")


def install_cmd(cfg) -> bytes:
    """/install.cmd: a batch file that runs `irm <dashboard>/install.ps1 | iex` in Windows PowerShell and keeps its
    window open at the end, so a double-click shows how it went. ASCII with CRLF line ends, as cmd.exe reads it."""
    dash = cfg.listener.dashboard_url.rstrip("/").replace("%", "%%").replace("'", "''")
    lines = ["@echo off",
             f"rem Installs claude-gateway and connects this computer to {dash}: a browser page opens to authorize it.",
             f"powershell -NoProfile -ExecutionPolicy Bypass -Command \"irm '{dash}/install.ps1' | iex\"",
             "echo.",
             "echo When it says it is done, open a new PowerShell window and type gclaude.",
             "pause"]
    return ("\r\n".join(lines) + "\r\n").encode("ascii")


def install_ps1(cfg) -> str:
    """What `irm <dashboard>/install.ps1 | iex` runs in Windows PowerShell 5.1 (Windows client design section 4)."""
    q = lambda s: "'" + s.replace("'", "''") + "'"
    dash = cfg.listener.dashboard_url.rstrip("/")
    served = client_dist.dist() is not None   # as in install_sh
    url = f"{dash}/client/install.ps1" if served else cfg.signup.installer_ps1_url
    run = (f"& ([scriptblock]::Create((Invoke-RestMethod {q(url)}))) on "
           f"--url {q(cfg.listener.public_url.rstrip('/'))} --dashboard {q(dash)}\n")
    if served:   # the archive install.ps1 unpacks, for this run only
        run = (f"$env:CLAUDE_GATEWAY_ZIP = {q(dash + '/client/claude-gateway.zip')}\n"
               f"try {{ {run.rstrip()} }} finally {{ Remove-Item Env:CLAUDE_GATEWAY_ZIP -ErrorAction SilentlyContinue }}\n")
    return (f"# Installs claude-gateway and connects this computer to {dash}: it opens the browser to authorize it,\n"
            "# then sets up gclaude.\n"
            "[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor "
            "[Net.SecurityProtocolType]::Tls12\n" + run)


VERIFY_COOLDOWN_S = 30   # between two ownership checks of one bot from the dashboard

# The paragraph an owner puts on the site's privacy page (design 2026-11-29, 4.7): what is sent, to whom (this chat
# service, Cloudflare for the challenge, Anthropic), kept 30 days, readable by the owner; no sensitive data.
CHATBOT_PRIVACY = {
    "en": ("Chat assistant. The chat box on {site} is an AI assistant that answers from this site's pages. When you use "
           "it, your messages, their times and the address of the page you started on are sent to the chat service at "
           "{service}, which runs the assistant for the owner of this site. To write the replies, your messages are "
           "passed to Anthropic, the company whose AI model answers them. Before a conversation starts, Cloudflare's "
           "Turnstile check confirms that you are a person; it processes technical data from your browser, such as your "
           "IP address. Your IP address is kept only in a scrambled (hashed) form that changes daily, to limit misuse. "
           "Conversations are kept for {days} days and then deleted; until then the owner of this site, and the "
           "administrator of the chat service, can read them. Please do not share sensitive personal data in the chat: "
           "what you write, for example about politics, may reveal your opinions."),
    "de": ("Chat-Assistent. Das Chatfenster auf {site} ist ein KI-Assistent, der aus den Seiten dieser Website antwortet. "
           "Wenn Sie ihn nutzen, werden Ihre Nachrichten, deren Zeitpunkt und die Adresse der Seite, auf der Sie den Chat "
           "begonnen haben, an den Chat-Dienst unter {service} übermittelt, der den Assistenten für den Betreiber dieser "
           "Website betreibt. Um die Antworten zu schreiben, werden Ihre Nachrichten an Anthropic weitergegeben, das "
           "Unternehmen, dessen KI-Modell sie beantwortet. Bevor ein Gespräch beginnt, prüft Cloudflare Turnstile, dass "
           "Sie ein Mensch sind; dabei werden technische Daten Ihres Browsers verarbeitet, etwa Ihre IP-Adresse. Ihre "
           "IP-Adresse wird nur in unkenntlich gemachter (gehashter), täglich wechselnder Form gespeichert, um Missbrauch "
           "zu begrenzen. Gespräche werden {days} Tage aufbewahrt und dann gelöscht; bis dahin können der Betreiber "
           "dieser Website und der Administrator des Chat-Dienstes sie lesen. Bitte teilen Sie im Chat keine sensiblen "
           "personenbezogenen Daten: Was Sie schreiben, etwa zu politischen Themen, kann Ihre Meinungen offenbaren."),
    "fa": ("دستیار گفتگو. پنجره‌ی گفتگوی {site} یک دستیار هوش مصنوعی است که از روی صفحه‌های همین سایت جواب می‌دهد. "
           "وقتی از آن استفاده می‌کنید، پیام‌هایتان، زمان آن‌ها و آدرس صفحه‌ای که گفتگو را از آن شروع کرده‌اید به سرویس "
           "گفتگو در {service} فرستاده می‌شود که این دستیار را برای صاحب این سایت اجرا می‌کند. برای نوشتن جواب‌ها، "
           "پیام‌های شما به Anthropic فرستاده می‌شود، شرکتی که مدل هوش مصنوعی‌اش به آن‌ها جواب می‌دهد. پیش از شروع "
           "گفتگو، بررسی Turnstile از Cloudflare تأیید می‌کند که شما انسان هستید؛ این بررسی اطلاعات فنی مرورگر شما، "
           "مثل آدرس IP، را پردازش می‌کند. آدرس IP شما فقط به شکل هش‌شده که هر روز عوض می‌شود، برای جلوگیری از "
           "سوءاستفاده نگه داشته می‌شود. گفتگوها {days} روز نگه داشته و بعد پاک می‌شوند؛ تا آن زمان صاحب این سایت و "
           "مدیر سرویس گفتگو می‌توانند آن‌ها را بخوانند. لطفاً اطلاعات شخصی حساس را در گفتگو ننویسید: آنچه می‌نویسید، "
           "مثلاً درباره‌ی سیاست، ممکن است نظرهای شما را نشان دهد."),
}
_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def chatbot_origin(cfg) -> str | None:
    """The chat app's origin (scheme://host[:port]) while chatbots are on, else None."""
    p = urlsplit(cfg.chatbots.public_url) if cfg.chatbots.enabled and cfg.chatbots.public_url else None
    return f"{p.scheme}://{p.netloc}" if p and p.scheme and p.netloc else None


def chatbot_privacy(bot: dict, public_url: str, lang: str) -> str:
    site = urlsplit(bot["site_url"]).hostname or bot["site_url"]
    service = urlsplit(public_url).hostname or public_url
    days = str(RETENTION_DAYS).translate(_FA_DIGITS) if lang == "fa" else str(RETENTION_DAYS)
    return CHATBOT_PRIVACY[lang].format(site=site, service=service, days=days)


def _public_user(u) -> dict:
    return {"id": u["id"], "name": u["name"], "role": u["role"], "prefix": u["key_prefix"],
            "routes_prefix": u["routes_key_prefix"], "email": u["email"]}


def _exhaustion(conn, now: float, account: str) -> dict | None:
    """Projected time until the account's 5h bucket reaches 100%, from its slope over the last 30 minutes."""
    rows = conn.execute("SELECT observed_at, utilization_pct, resets_at FROM quota_snapshots WHERE account=? AND bucket='5h' "
                        "AND observed_at>=? ORDER BY observed_at", (account, now - 1800)).fetchall()
    if len(rows) < 2:
        return None
    rows = quota._window(rows)
    if len(rows) < 2:
        return None
    dt = rows[-1]["observed_at"] - rows[0]["observed_at"]
    du = rows[-1]["utilization_pct"] - rows[0]["utilization_pct"]
    if dt <= 0 or du <= 0:
        return {"pct_per_hour": 0.0, "eta_s": None}
    rate = du / dt
    eta = (100 - rows[-1]["utilization_pct"]) / rate
    resets = rows[-1]["resets_at"]
    return {"pct_per_hour": rate * 3600, "eta_s": eta,
            "before_reset": bool(resets and now + eta < resets)}


def _account_blocked(conn, now: float, account: str) -> str | None:
    """`gateway limit reached (resets in 2.1 h)` while the subscription account's latest 5-hour or weekly figure says it
    is used up (100%, or Anthropic's `rejected`) and that window has not reset yet; else None. A used-up week gives no
    time: the account's weekly reset is not the user's to see."""
    blocked = {}
    for b in BUCKETS:
        r = conn.execute("SELECT utilization_pct, resets_at, status FROM quota_snapshots WHERE account=? AND bucket=? "
                         "ORDER BY observed_at DESC LIMIT 1", (account, b)).fetchone()
        if r and r["resets_at"] and r["resets_at"] > now and (r["utilization_pct"] >= 100 or r["status"] == "rejected"):
            blocked[b] = r["resets_at"] - now
    if not blocked:
        return None
    return "gateway limit reached" + ("" if "7d" in blocked else f" (resets in {limits.human(int(blocked['5h']))})")


def _fmt_pct(v) -> str:
    return "?" if v is None else f"{v:.0f}%"


_PERIOD = {"minute": "per min", "5h": "5h", "daily": "daily", "weekly": "weekly", "monthly": "monthly", "total": "credit"}
_SHARE_PERIOD = {"5h": "5h", "7d": "week"}


def _amount(v: float, unit: str) -> str:
    if unit == "usd":
        return f"${v:,.0f}" if v >= 10 else f"${v:.2f}"
    if unit == "count" or v < 1000:
        return f"{v:,.0f}"
    return f"{v / 1e6:.1f}M" if v >= 1e6 else f"{v / 1e3:.0f}K"


# What a non-admin sees instead of error kinds and limit names that describe the account.
def _like(q: str, prefix: bool = False) -> str:
    """A LIKE pattern (ESCAPE '\\') matching q literally: anywhere, or only at the start."""
    q = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{q}%" if prefix else f"%{q}%"


_USER_ERROR_KINDS = {"upstream_quota": "usage_limit", "upstream_throttle": "usage_limit",
                     "gateway_needs_login": "gateway_unavailable", "gateway_refresh_unavailable": "gateway_unavailable"}


def _user_error_kind(k):
    return _USER_ERROR_KINDS.get(k, k)


def _user_rejected_by(r):
    return limits.USER_KINDS.get(r, r)


def _resets(s) -> str:
    return f" (resets in {limits.human(s.reset_in)})" if s.reset_in else ""


def _account_line(conn, user) -> str:
    """e.g. `maya · maya@example.com · user · key sk-proxy-ab12… for MacBook, authorized 2026-09-20`: who the key
    that asked belongs to, and which key it is."""
    parts = [user["name"]] + ([user["email"]] if user["email"] and user["email"] != user["name"] else []) + [user["role"]]
    if "csrf_token" in user:   # a browser session, not a key
        pass
    elif user.get("machine_key_id"):
        k = conn.execute("SELECT key_prefix, label, created_at FROM keys WHERE id=?", (user["machine_key_id"],)).fetchone()
        parts.append(f"key {k['key_prefix']}… for {k['label']}, authorized {time.strftime('%Y-%m-%d', time.gmtime(k['created_at']))}")
    elif user.get("key_scope") == "routes":
        parts.append(f"routes-only key {user['routes_key_prefix']}…")
    elif user.get("key_scope") == "full":
        parts.append(f"key {user['key_prefix']}… (your first key)")
    return " · ".join(parts)


def _days_hours_minutes(s: int) -> str:
    """`3d:5h:12m`, whole minutes rounded down; no day part under a day (`5h:12m`)."""
    hm = f"{s % 86400 // 3600}h:{s % 3600 // 60}m"
    return f"{s // 86400}d:{hm}" if s >= 86400 else hm


def _ticket_weeks_text(weeks: dict, est: str) -> str:
    """`57% of first part · 0% of second part · 30% used (expires in 3d:5h:12m)`, one part per Anthropic week it spans
    (parts, never weeks: the holder bought a length, 2026-10-30); a part that is over reads `First part ended`, since
    gclaude warns on the highest percentage on the line and a used-up past part would read as a limit reached. A ticket within one week, a day pass across a reset, or a pass in its last part: the ticket's part only."""
    ticket = f"{min(weeks['ticket_pct'], 100):.0f}%{est} used (expires in {_days_hours_minutes(weeks['ends_in'])})"
    if len(weeks["weeks"]) == 1:
        return ticket
    nth = tickets.TERMS["en"]["nth"]
    name = lambda i: nth[i] if i < len(nth) else f"{i + 1}th"   # noqa: E731  (a month spans at most 5 weeks)
    if weeks["weeks"][-1]["state"] == "current":   # in its last part, the whole only: the parts before count as spent,
        return ticket                              # so it reads 100% as the pass stops
    if weeks.get("length") == "day":   # it borrows its next part as it needs it (2026-10-30): one allowance,
        stopped = any(w["state"] == "current" and w["pct"] >= 100 for w in weeks["weeks"])   # unless there is no room to
        return f"used up for now (100%) · {ticket}" if stopped else ticket                    # borrow: then gclaude warns
    parts = [f"{name(i)} part ended" if w["state"] == "past" else f"{min(w['pct'], 100):.0f}%{est} of {name(i).lower()} part"
             for i, w in enumerate(weeks["weeks"])]
    return " · ".join(parts + [ticket])


def _ticket_name(conn, cfg, t: dict | None) -> str | None:
    """`Lite week pass`: pass `t`'s tier as it runs now (an upgrade's) and its length, or `Lite free trial`; None without
    one. `t` is limits.pick's, as the line's figures (ticket_weeks) are: not the oldest running pass."""
    if t is None:
        return None
    tier = tickets.tier_now(conn, t)
    return f"{cfg.tickets.tiers[tier].label if tier in cfg.tickets.tiers else tier} {'free trial' if t.get('trial') else t['length'] + ' pass'}"


def _status_line(user, states, account, weeks: dict | None = None, ticket: str | None = None) -> str:
    """e.g. `maya · Lite week ticket · daily $61/$100 (resets in 3.2 h) · plan 5h 8% (yours 6%) · week 10%`: the user's limits as
    used/limit, each with when its window resets, then, for an admin (`account` given), the shared subscription's quota
    and the estimated part their requests used. A non-admin's share limits read as their own allowance: `5h 30% (resets in 2.1 h)`;
    with a ticket's `weeks` (limits.ticket_weeks), its weekly limit reads as each week's use and the whole ticket's.
    `ticket` (_ticket_name) follows the name, then the ticket's use."""
    parts = [user["name"]] + ([ticket] if ticket else [])
    head = len(parts)
    for s in states:
        if s.kind == "allowed_models":
            continue
        base, _, period = s.kind.partition("_")
        if base == "share" and account is None:
            label = _SHARE_PERIOD.get(period, period)
            est = ""   # an estimate is still the user's use as best known: no "est." for them
            if s.skipped or s.current is None:
                parts.append(f"{label} n/a")
            elif period == "7d" and s.tier is not None and weeks:   # a ticket's weekly piece
                parts.insert(head, _ticket_weeks_text(weeks, est))
            else:
                parts.append(f"{label} {min(s.pct, 100):.0f}%{est}{'' if period == '7d' else _resets(s)}")   # the request past it is served   # never the account's weekly reset
            continue
        if base == "share":
            label = f"{_SHARE_PERIOD.get(period, period)} share"
            used = lambda v: f"{v:.0f}"
        else:
            label, used = _PERIOD.get(period, period), lambda v, u=s.unit: _amount(v, u)
        if s.skipped or s.current is None:
            parts.append(f"{label} n/a")
            continue
        suffix = {"requests": " req", "tokens": " tok", "share": "%"}.get(base, "")
        parts.append(f"{label} {used(s.current)}/{used(s.limit)}{suffix}{_resets(s)}")
    if account is None:
        return " · ".join(parts)
    a5, a7 = account["5h"], account["7d"]
    plan = f"plan 5h {_fmt_pct(a5['utilization_pct'])}"
    if a5["your_estimated_share"]:
        plan += f" (yours {a5['your_estimated_share']:.0f}%)"
    plan += f" · week {_fmt_pct(a7['utilization_pct'])}"
    if a5["stale"] and a5["utilization_pct"] is not None:
        plan += " (stale)"
    parts.append(plan)
    return " · ".join(parts)
