"""Sign-up with Clerk, browser authorization for `claude-gateway on`, and machine keys."""
import asyncio
import base64
import io
import json
import tarfile
import time
import zipfile
from pathlib import Path

import httpx
import pytest
from argon2 import PasswordHasher
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from claude_proxy import clerk, client_dist, limits, referrals
from claude_proxy.auth import AuthError, authenticate
from claude_proxy.db import create_user
from claude_proxy.gateway import Gateway
from claude_proxy.web import create_dashboard_app
from tests.conftest import asgi_client

ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse battery"
FAPI = "clerk.test.dev"
PK = "pk_test_" + base64.b64encode(f"{FAPI}$".encode()).decode().rstrip("=")
DASH = "https://dash.test"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwt(claims: dict, kid="k1", key=KEY) -> str:
    head = b64(json.dumps({"alg": "RS256", "kid": kid, "typ": "JWT"}).encode())
    body = b64(json.dumps(claims).encode())
    sig = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{b64(sig)}"


def claims(sub="user_1", **kw) -> dict:
    now = int(time.time())
    return {"sub": sub, "sid": "sess_1", "iss": f"https://{FAPI}", "azp": DASH, "exp": now + 60, "nbf": now - 5, "iat": now - 5, **kw}


class Clerk:
    """Clerk's JWKS and Backend API, as far as the gateway uses them."""

    def __init__(self):
        n = KEY.public_key().public_numbers()
        self.jwks = {"keys": [{"kty": "RSA", "kid": "k1", "alg": "RS256", "use": "sig",
                               "n": b64(n.n.to_bytes(256, "big")), "e": b64(n.e.to_bytes(3, "big"))}]}
        self.users = {"user_1": ("new@example.com", "verified")}
        self.calls = []
        self.deleted = []
        self.delete_status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(str(request.url))
        if request.method == "DELETE" and request.url.host == "api.clerk.com":
            assert request.headers["authorization"] == "Bearer sk_test_secret"
            self.deleted.append(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(self.delete_status, json={"deleted": True})
        if request.url.host == FAPI and request.url.path == "/.well-known/jwks.json":
            return httpx.Response(200, json=self.jwks)
        if request.url.host == "api.clerk.com" and request.url.path.startswith("/v1/users/"):
            assert request.headers["authorization"] == "Bearer sk_test_secret"
            uid = request.url.path.rsplit("/", 1)[1]
            if uid not in self.users:
                return httpx.Response(404, json={})
            email, status = self.users[uid]
            return httpx.Response(200, json={"id": uid, "primary_email_address_id": "e1", "email_addresses": [
                {"id": "e0", "email_address": "other@example.com", "verification": {"status": "verified"}},
                {"id": "e1", "email_address": email, "verification": {"status": status}}]})
        return httpx.Response(404)


@pytest.fixture
def env(cfg, db, monkeypatch):
    monkeypatch.setenv("CLERK_SECRET_KEY", "sk_test_secret")
    cfg.listener.public_url, cfg.listener.dashboard_url = "https://gw.test", DASH
    cfg.signup.clerk_publishable_key, cfg.signup.enabled = PK, True
    conn = db[1]
    create_user(conn, "admin", role="admin", password_hash=PasswordHasher().hash(PW))
    fake = Clerk()
    gw = Gateway(cfg, conn, http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))
    return gw, conn, fake


def app(gw):
    return asgi_client(create_dashboard_app(gw))


async def signed_in(c, sub="user_1"):
    r = await c.post("/api/login/clerk", json={"token": jwt(claims(sub))})
    assert r.status_code == 200, r.text
    c.headers["x-csrf-token"] = r.json()["csrf"]
    return r.json()["user"]


def test_frontend_api_comes_from_the_publishable_key():
    assert clerk.frontend_api(PK) == FAPI
    assert clerk.frontend_api("pk_live_" + base64.b64encode(b"clerk.rahkar.pro$").decode()) == "clerk.rahkar.pro"
    assert clerk.frontend_api("sk_live_abc") is None
    assert clerk.frontend_api("pk_live_!!!") is None


@pytest.mark.parametrize("bad, why", [
    # Time-based claims are callables, evaluated when the test runs rather than at collection (which can be
    # minutes earlier and would eat into clerk.LEEWAY_S).
    (lambda: {"exp": int(time.time()) - 60}, "expired"),
    (lambda: {"nbf": int(time.time()) + 120}, "not valid yet"),
    ({"iss": "https://clerk.other.dev"}, "another Clerk instance"),
    ({"azp": "https://evil.test"}, "another site"),
    ({"azp": None}, "another site"),
    ({"azp": ["x"]}, "another site"),
    ({"sub": "org_1"}, "not a user's session token"),
    ({"sid": None}, "not a user's session token"),   # e.g. another kind of token the instance signs
])
async def test_clerk_tokens_are_checked(env, bad, why):
    gw, *_ = env
    if callable(bad):
        bad = bad()
    v = clerk.Verifier(PK, "sk_test_secret", DASH, gw.http)
    with pytest.raises(clerk.ClerkError, match=why):
        await v.verify(jwt(claims(**bad)))


async def test_proxy_issuer_accepted(env):
    gw, _, _ = env
    v = clerk.Verifier(PK, "sk_test_secret", DASH, gw.http, proxy_url=f"{DASH}/__clerk/")
    assert (await v.verify(jwt(claims(iss=f"{DASH}/__clerk"))))["sub"] == "user_1"
    assert (await v.verify(jwt(claims())))["sub"] == "user_1"
    with pytest.raises(clerk.ClerkError, match="another Clerk instance"):
        await v.verify(jwt(claims(iss="https://clerk.other.dev")))


async def test_clerk_token_signature_and_key_id(env):
    gw, _, fake = env
    v = clerk.Verifier(PK, "sk_test_secret", DASH, gw.http)
    assert (await v.verify(jwt(claims())))["sub"] == "user_1"
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(clerk.ClerkError, match="bad signature"):
        await v.verify(jwt(claims(), key=other))
    with pytest.raises(clerk.ClerkError, match="unknown key"):
        await v.verify(jwt(claims(), kid="k9"))
    with pytest.raises(clerk.ClerkError, match="not a JWT"):
        await v.verify("abc")
    head, body, _ = jwt(claims()).split(".")
    with pytest.raises(clerk.ClerkError, match="bad signature"):
        await v.verify(f"{head}.{body}.!!!")
    assert sum("jwks" in u for u in fake.calls) == 1   # cached; an unknown kid refetches at most every 30 s


async def test_sign_up_creates_an_account_with_no_credit(env):
    gw, conn, _ = env
    async with app(gw) as c:
        user = await signed_in(c)
        assert user["name"] == "new@example.com" and user["role"] == "user" and user["email"] == "new@example.com"
        st = (await c.get("/api/me/status?format=text")).text
    assert st.strip() == "new@example.com · credit $0.00/$0.00"
    row = conn.execute("SELECT kind, value, unit FROM limits WHERE user_id=?", (user["id"],)).fetchone()
    assert tuple(row) == ("cost_total", "0", "usd")
    assert conn.execute("SELECT action FROM audit_log WHERE action='signup'").fetchone()
    async with app(gw) as c:   # the next sign-in finds the same account by its Clerk id
        assert (await signed_in(c))["id"] == user["id"]
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2


@pytest.mark.parametrize("lang, subject, words", [("en", "Your account is ready", "get a pass on the dashboard"),
                                                  ("fa", "حساب شما ساخته شد", "یک بسته بگیرید")])
async def test_sign_up_sends_the_welcome_mail_with_the_setup_guide(env, monkeypatch, lang, subject, words):
    gw, conn, _ = env
    from claude_proxy import mail, web
    from claude_proxy.config import EmailConfig
    gw.cfg.email = EmailConfig("smtp.example.com", "gw@example.com", "admin@example.com")
    gw.cfg.tickets.enabled = True
    sent = []
    monkeypatch.setattr(mail, "send", lambda email, to, subj, body, html=None: sent.append((to, subj, body)))
    async with app(gw) as c:
        r = await c.post("/api/login/clerk", json={"token": jwt(claims("user_1")), "lang": lang})
        assert r.status_code == 200, r.text
        await asyncio.gather(*list(web._mail_tasks))
        assert (await c.post("/api/login/clerk", json={"token": jwt(claims("user_1"))})).status_code == 200
        await asyncio.gather(*list(web._mail_tasks))
    [(to, subj, body)] = sent   # the second sign-in sends nothing
    assert to == "new@example.com" and subj == subject and words in body and f"{DASH}/dashboard" in body
    assert f"{DASH}/blog/install-claude-code-windows-mac" in body


async def test_no_welcome_mail_with_passes_off(env, monkeypatch):
    gw, conn, _ = env
    from claude_proxy import mail, web
    from claude_proxy.config import EmailConfig
    gw.cfg.email = EmailConfig("smtp.example.com", "gw@example.com", "admin@example.com")
    gw.cfg.tickets.enabled = False
    sent = []
    monkeypatch.setattr(mail, "send", lambda *a, **k: sent.append(a))
    async with app(gw) as c:
        await signed_in(c)
        await asyncio.gather(*list(web._mail_tasks))
    assert sent == []


async def test_sign_in_links_an_existing_account_named_by_email(env):
    gw, conn, fake = env
    uid, _ = create_user(conn, "New@Example.com")
    fake.users["user_2"] = ("new@example.com", "verified")
    async with app(gw) as c:
        assert (await signed_in(c, "user_2"))["id"] == uid
    assert conn.execute("SELECT clerk_id FROM users WHERE id=?", (uid,)).fetchone()[0] == "user_2"
    assert not conn.execute("SELECT 1 FROM limits WHERE user_id=?", (uid,)).fetchone()   # no credit for an existing account


# ---------- referrals (design 2026-11-07), task 2: the ref cookie attaches a friend at sign-up ----------

def _admin_id(conn) -> int:
    return conn.execute("SELECT id FROM users WHERE name='admin'").fetchone()[0]


async def test_ref_cookie_attaches_new_clerk_account(env):
    gw, conn, fake = env
    alice, _ = create_user(conn, "alice")
    referrals.set_settings(conn, _admin_id(conn), {"enabled": True})
    code = referrals.code_for(conn, alice)
    async with app(gw) as c:
        r = await c.get(f"/r/{code}")
        assert r.status_code == 302 and r.headers["location"] == "/"
        user = await signed_in(c)
    assert conn.execute("SELECT referred_by FROM users WHERE id=?", (user["id"],)).fetchone()[0] == alice


async def test_ref_cookie_first_wins(env):
    gw, conn, fake = env
    alice, _ = create_user(conn, "alice")
    bob, _ = create_user(conn, "bob")
    referrals.set_settings(conn, _admin_id(conn), {"enabled": True})
    code_a, code_b = referrals.code_for(conn, alice), referrals.code_for(conn, bob)
    async with app(gw) as c:
        await c.get(f"/r/{code_a}")
        await c.get(f"/r/{code_b}")   # the first code wins; this one is ignored
        user = await signed_in(c)
    assert conn.execute("SELECT referred_by FROM users WHERE id=?", (user["id"],)).fetchone()[0] == alice


async def test_ref_cookie_unknown_code_sets_nothing(env):
    gw, conn, fake = env
    async with app(gw) as c:
        r = await c.get("/r/zzzzzzzz")
        assert r.status_code == 302 and r.headers["location"] == "/" and "ref" not in r.cookies
        user = await signed_in(c)
    assert conn.execute("SELECT referred_by FROM users WHERE id=?", (user["id"],)).fetchone()[0] is None


async def test_existing_account_not_attached(env):
    gw, conn, fake = env
    alice, _ = create_user(conn, "alice")
    referrals.set_settings(conn, _admin_id(conn), {"enabled": True})
    code = referrals.code_for(conn, alice)
    uid, _ = create_user(conn, "new@example.com")   # the account Clerk sign-in will link, by email
    async with app(gw) as c:
        await c.get(f"/r/{code}")
        user = await signed_in(c)
    assert user["id"] == uid
    assert conn.execute("SELECT referred_by FROM users WHERE id=?", (uid,)).fetchone()[0] is None


async def test_sign_in_refuses_removed_admin_unverified_and_closed(env):
    gw, conn, fake = env
    uid, _ = create_user(conn, "gone@example.com")
    conn.execute("UPDATE users SET revoked_at=1, enabled=0 WHERE id=?", (uid,))
    fake.users.update({"user_gone": ("gone@example.com", "verified"), "user_unv": ("x@example.com", "unverified"),
                       "user_admin": ("admin", "verified")})
    async with app(gw) as c:
        r = await c.post("/api/login/clerk", json={"token": jwt(claims("user_gone"))})
        assert r.status_code == 403 and "removed" in r.json()["error"]
        r = await c.post("/api/login/clerk", json={"token": jwt(claims("user_unv"))})
        assert r.status_code == 401 and "verified email" in r.json()["error"]
        r = await c.post("/api/login/clerk", json={"token": jwt(claims("user_admin"))})
        assert r.status_code == 409   # never the admin account, and no second user named "admin"
        gw.cfg.signup.enabled = False
        r = await c.post("/api/login/clerk", json={"token": jwt(claims("user_1"))})
        assert r.status_code == 403 and "closed" in r.json()["error"]


async def test_auth_config_and_csp_with_proxy(env):
    gw, *_ = env
    gw.cfg.signup.clerk_proxy_url = f"{DASH}/__clerk"
    async with app(gw) as c:
        r = await c.get("/api/auth-config")
    assert r.json()["clerk"]["proxy_url"] == f"{DASH}/__clerk"
    csp = dict(d.strip().split(" ", 1) for d in r.headers["content-security-policy"].split(";"))
    assert FAPI not in csp["script-src"] and FAPI not in csp["connect-src"]
    assert "https://challenges.cloudflare.com" in csp["script-src"] and "https://challenges.cloudflare.com" in csp["frame-src"]
    assert "https://img.clerk.com" in csp["img-src"]


async def test_auth_config_and_csp(env):
    gw, *_ = env
    async with app(gw) as c:
        r = await c.get("/api/auth-config")
        assert r.json() == {"clerk": {"publishable_key": PK, "frontend_api": FAPI, "proxy_url": ""}, "signup": True,
                            "install": f"curl -fsSL {DASH}/install | sh", "install_windows": f"irm {DASH}/install.ps1 | iex",
                            "install_windows_file": f"{DASH}/install.cmd"}
        csp = r.headers["content-security-policy"]
    assert f"https://{FAPI}" in csp and "https://challenges.cloudflare.com" in csp
    gw.cfg.signup.clerk_publishable_key = ""
    gw.cfg.listener.public_url = ""
    async with app(gw) as c:
        r = await c.get("/api/auth-config")
    assert r.json() == {"clerk": None, "signup": False, "install": None, "install_windows": None, "install_windows_file": None}
    assert "clerk" not in r.headers["content-security-policy"] and "frame-src 'none'" in r.headers["content-security-policy"]


async def test_install_script(env):
    gw, *_ = env
    async with app(gw) as c:
        s = (await c.get("/install")).text
        assert (await c.get("/api/session")).status_code == 401
        await signed_in(c)
        assert (await c.get("/api/session")).json()["install"] == f"curl -fsSL {DASH}/install | sh"
    assert s.startswith("#!/bin/sh\n")
    assert f"curl -fsSL --connect-timeout 15 --max-time 60 {DASH}/client/install.sh | CLAUDE_GATEWAY_TARBALL={DASH}/client/claude-gateway.tar.gz " \
           f"sh -s -- on --url https://gw.test --dashboard {DASH} \"$@\"" in s
    gw.cfg.listener.public_url = ""
    async with app(gw) as c:
        assert (await c.get("/install")).status_code == 503


async def test_install_script_for_windows(env):
    gw, *_ = env
    async with app(gw) as c:
        r = await c.get("/install.ps1")
        await signed_in(c)
        assert (await c.get("/api/session")).json()["install_windows"] == f"irm {DASH}/install.ps1 | iex"
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert r.headers["cache-control"] == "no-cache"
    s = r.text
    assert "[Net.SecurityProtocolType]::Tls12" in s
    assert f"(Invoke-RestMethod '{DASH}/client/install.ps1')" in s           # this gateway's own: the repo is private
    assert f"$env:CLAUDE_GATEWAY_ZIP = '{DASH}/client/claude-gateway.zip'" in s
    assert f"on --url 'https://gw.test' --dashboard '{DASH}'" in s
    assert gw.cfg.signup.installer_ps1_url.endswith("/install.ps1")
    gw.cfg.listener.public_url = "https://o'brien.test/"   # a quote is doubled, as PowerShell reads it
    async with app(gw) as c:
        assert "--url 'https://o''brien.test' " in (await c.get("/install.ps1")).text
    gw.cfg.listener.public_url = ""
    async with app(gw) as c:
        assert (await c.get("/install.ps1")).status_code == 503
        await signed_in(c)
        assert (await c.get("/api/session")).json()["install_windows"] is None


async def test_device_flow_gives_the_cli_a_key_of_its_own(env):
    gw, conn, _ = env
    async with app(gw) as cli, app(gw) as browser:
        start = (await cli.post("/api/device/start", json={"label": "  maya's\nlaptop "})).json()
        code, dc = start["user_code"], start["device_code"]
        assert start["verification_uri_complete"] == f"{DASH}/dashboard#authorize/{code}"
        assert start["interval"] == 3 and start["expires_in"] == 600
        qr = start["qr"]   # the link as a QR code: square, finder patterns in three corners inside a 2-module quiet zone
        assert len(qr) == len(qr[0]) >= 25 and all(len(r) == len(qr) and set(r) <= {"0", "1"} for r in qr)
        assert qr[2][2:9] == qr[2][-9:-2] == qr[-3][2:9] == "1111111" and qr[0] == "0" * len(qr)
        assert len(qr) == 25 + 4   # version 2: the short link in alphanumeric mode
        r = await cli.get(f"/D/{code}", follow_redirects=False)   # where the QR code leads
        assert r.status_code == 307 and r.headers["location"] == start["verification_uri_complete"]
        assert (await cli.get("/d/nope", follow_redirects=False)).headers["location"] == f"{DASH}/dashboard#authorize"
        assert len(code) == 9 and code[4] == "-" and not set(code) & set("AEIOUY0123456789")
        r = await cli.post("/api/device/token", json={"device_code": dc})
        assert r.status_code == 400 and r.json()["error"] == "authorization_pending"
        assert (await cli.post("/api/device/token", json={"device_code": dc})).json()["error"] == "slow_down"
        assert (await browser.get(f"/api/device/{code}")).status_code == 401   # signing in comes first
        user = await signed_in(browser)
        view = (await browser.get(f"/api/device/{code.lower().replace('-', '')}")).json()
        assert view["label"] == "maya's laptop" and view["user_code"] == code
        del browser.headers["x-csrf-token"]
        assert (await browser.post(f"/api/device/{code}/approve", json={})).status_code == 403
        browser.headers["x-csrf-token"] = (await browser.get("/api/session")).json()["csrf"]
        assert (await browser.post(f"/api/device/{code}/approve", json={})).status_code == 200
        assert (await browser.get(f"/api/device/{code}")).status_code == 404   # answered
        r = await cli.post("/api/device/token", json={"device_code": dc})
        assert r.status_code == 200, r.text
        got = r.json()
        assert got["user"] == "new@example.com" and got["url"] == "https://gw.test" and got["dashboard"] == DASH
        assert (await cli.post("/api/device/token", json={"device_code": dc})).json()["error"] == "invalid_grant"
        keys = (await browser.get("/api/keys")).json()["keys"]
        assert [k["label"] for k in keys] == ["maya's laptop"] and got["key"].startswith(keys[0]["key_prefix"])
    assert authenticate(conn, {"authorization": f"Bearer {got['key']}"})["id"] == user["id"]
    assert conn.execute("SELECT COUNT(*) FROM device_requests").fetchone()[0] == 0
    assert got["key"] not in json.dumps([dict(r) for r in conn.execute("SELECT * FROM keys")])


async def test_device_flow_denied_and_expired(env):
    gw, conn, _ = env
    async with app(gw) as cli, app(gw) as browser:
        await signed_in(browser)
        a = (await cli.post("/api/device/start", json={})).json()
        assert (await browser.get(f"/api/device/{a['user_code']}")).json()["label"] == "a computer"
        await browser.post(f"/api/device/{a['user_code']}/deny", json={})
        assert (await cli.post("/api/device/token", json={"device_code": a["device_code"]})).json()["error"] == "access_denied"
        b = (await cli.post("/api/device/start", json={})).json()
        conn.execute("UPDATE device_requests SET expires_at=?", (int(time.time()) - 1,))
        assert (await browser.post(f"/api/device/{b['user_code']}/approve", json={})).status_code == 404
        assert (await cli.post("/api/device/token", json={"device_code": b["device_code"]})).json()["error"] == "expired_token"
        assert (await cli.post("/api/device/token", json={"device_code": "nope"})).json()["error"] == "invalid_grant"
    assert not db_count(conn, "keys")


async def test_device_start_is_rate_limited(env):
    gw, *_ = env
    async with app(gw) as c:
        codes = [(await c.post("/api/device/start", json={})).status_code for _ in range(11)]
    assert codes == [200] * 10 + [429]


async def test_a_disabled_user_approval_yields_no_key(env):
    gw, conn, _ = env
    async with app(gw) as cli, app(gw) as browser:
        user = await signed_in(browser)
        s = (await cli.post("/api/device/start", json={})).json()
        await browser.post(f"/api/device/{s['user_code']}/approve", json={})
        conn.execute("UPDATE users SET enabled=0 WHERE id=?", (user["id"],))
        assert (await cli.post("/api/device/token", json={"device_code": s["device_code"]})).json()["error"] == "access_denied"
    assert not db_count(conn, "keys")


async def test_machines_can_be_removed_by_their_owner_or_the_admin(env):
    gw, conn, _ = env
    from claude_proxy.db import add_machine_key
    async with app(gw) as c:
        user = await signed_in(c)
        k1, k2 = add_machine_key(conn, user["id"], "one"), add_machine_key(conn, user["id"], "two")
        other, _ = create_user(conn, "carol")
        k3 = add_machine_key(conn, other, "carol's")
        ids = {k["label"]: k["id"] for k in (await c.get("/api/keys")).json()["keys"]}
        assert set(ids) == {"one", "two"}
        carol_id = conn.execute("SELECT id FROM keys WHERE label=?", ("carol's",)).fetchone()[0]
        assert (await c.post(f"/api/keys/{carol_id}/remove", json={})).status_code == 404
        assert [k["label"] for k in (await c.get(f"/api/keys?user_id={other}")).json()["keys"]] == ["two", "one"]   # own only
        assert (await c.post(f"/api/keys/{ids['one']}/remove", json={})).json()["removed"] is True
    with pytest.raises(AuthError):
        authenticate(conn, {"authorization": f"Bearer {k1}"})
    assert authenticate(conn, {"authorization": f"Bearer {k2}"})["id"] == user["id"]
    async with app(gw) as c:
        r = await c.post("/api/login", json={"username": "admin", "password": PW})
        c.headers["x-csrf-token"] = r.json()["csrf"]
        assert [k["label"] for k in (await c.get(f"/api/keys?user_id={other}")).json()["keys"]] == ["carol's"]
        assert (await c.post(f"/api/keys/{carol_id}/remove", json={})).json()["removed"] is True
    with pytest.raises(AuthError):
        authenticate(conn, {"authorization": f"Bearer {k3}"})


async def test_a_non_admin_sees_only_their_own_machines(env):
    gw, conn, _ = env
    from claude_proxy.db import add_machine_key
    other, _ = create_user(conn, "carol")
    add_machine_key(conn, other, "carol's")
    async with app(gw) as c:
        await signed_in(c)
        assert (await c.get(f"/api/keys?user_id={other}")).json()["keys"] == []


def db_count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def spend(conn, uid, dollars):
    # claude-sonnet-5 output is $10 per million tokens
    conn.execute("INSERT INTO requests(user_id, started_at, ended_at, method, path, provider, model, status, input_tokens, output_tokens) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?)", (uid, time.time() - 10, time.time(), "POST", "/v1/messages",
                                                 "anthropic", "claude-sonnet-5", 200, 0, int(dollars * 100_000)))


async def test_credit_runs_out_and_upgrade_replaces_it(env):
    gw, conn, _ = env
    async with app(gw) as c:
        user = await signed_in(c)
    uid = user["id"]
    conn.execute("UPDATE limits SET value='5' WHERE user_id=? AND kind='cost_total'", (uid,))   # a credit the admin gave
    spend(conn, uid, 4.0)
    assert limits.evaluate(conn, gw.cfg, uid, "claude-sonnet-5", "/v1/messages") is None
    conn.execute("UPDATE requests SET started_at=started_at-40*86400")   # a credit has no window: old spending counts
    spend(conn, uid, 1.5)
    d = limits.evaluate(conn, gw.cfg, uid, "claude-sonnet-5", "/v1/messages")
    assert d.status == 402 and d.kind == "cost_total"   # it never frees up: nothing to retry; not 403, which Claude Code reads as a login failure
    assert d.body["error"]["type"] == "billing_error"
    assert d.body["error"]["message"] == "Your gateway credit is used up ($5.50 of $5.00). Ask the gateway admin for more."
    st = limits.states(conn, gw.cfg, uid)[0]
    assert st.reset_in is None and st.exceeded
    assert limits.evaluate(conn, gw.cfg, uid, "claude-sonnet-5", "/v1/messages/count_tokens") is None
    async with app(gw) as c:
        r = await c.post("/api/login", json={"username": "admin", "password": PW})
        c.headers["x-csrf-token"] = r.json()["csrf"]
        assert (await c.post(f"/api/admin/users/{uid}/upgrade", json={"cost_daily": 0})).status_code == 400
        assert (await c.post(f"/api/admin/users/{uid}/upgrade", content=b'{"cost_daily": Infinity}',
                             headers={"content-type": "application/json"})).status_code == 400
        assert (await c.post(f"/api/admin/users/{uid}/upgrade", json={"cost_daily": 50})).status_code == 200
    rows = conn.execute("SELECT kind, value FROM limits WHERE user_id=?", (uid,)).fetchall()
    assert [tuple(r) for r in rows] == [("cost_daily", "50")]
    assert limits.evaluate(conn, gw.cfg, uid, "claude-sonnet-5", "/v1/messages") is None


def test_cost_total_is_a_valid_admin_limit():
    assert limits.validate("cost_total", "*", "5", None) == ("*", "5", "usd")
    with pytest.raises(ValueError):
        limits.validate("cost_total", "*", "5", "count")


async def test_only_a_browser_sign_in_can_authorize_a_computer(env):
    gw, conn, _ = env
    async with app(gw) as cli, app(gw) as browser, app(gw) as thief:
        user = await signed_in(browser)
        a = (await cli.post("/api/device/start", json={"label": "one"})).json()
        await browser.post(f"/api/device/{a['user_code']}/approve", json={})
        key = (await cli.post("/api/device/token", json={"device_code": a["device_code"]})).json()["key"]
        b = (await cli.post("/api/device/start", json={"label": "two"})).json()
        r = await cli.post(f"/api/device/{b['user_code']}/approve", json={}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 403   # a key as Bearer never authorizes
        r = await thief.post("/api/login/key", json={"key": key})   # a session made from a computer's key
        assert r.status_code == 200 and r.json()["user"]["role"] == "user"
        thief.headers["x-csrf-token"] = r.json()["csrf"]
        r = await thief.post(f"/api/device/{b['user_code']}/approve", json={})
        assert r.status_code == 403 and "computer's key" in r.json()["error"]
        assert (await thief.get("/api/session")).status_code == 200
        key_id = (await browser.get("/api/keys")).json()["keys"][0]["id"]
        assert (await browser.post(f"/api/keys/{key_id}/remove", json={})).json()["removed"]
        assert (await thief.get("/api/session")).status_code == 401   # removing the key ends its sessions
    assert conn.execute("SELECT COUNT(*) FROM sessions WHERE key_id IS NOT NULL").fetchone()[0] == 0
    assert user


async def test_an_admins_computer_key_is_not_an_admin(env):
    gw, conn, _ = env
    from claude_proxy.db import add_machine_key
    admin_id = conn.execute("SELECT id FROM users WHERE name='admin'").fetchone()[0]
    key = add_machine_key(conn, admin_id, "phished")
    assert authenticate(conn, {"authorization": f"Bearer {key}"})["role"] == "user"
    async with app(gw) as c:
        assert (await c.get("/api/users", headers={"Authorization": f"Bearer {key}"})).status_code == 403
        r = await c.post("/api/login/key", json={"key": key})
        assert r.json()["user"]["role"] == "user"
        assert (await c.get("/api/users")).status_code == 403
        assert (await c.get("/api/session")).json()["user"]["role"] == "user"


async def test_a_revoked_account_cannot_sign_in_but_a_deleted_one_signs_up_again(env):
    gw, conn, _ = env
    from claude_proxy.db import delete_user, revoke
    async with app(gw) as c:
        uid = (await signed_in(c))["id"]
    revoke(conn, uid)
    async with app(gw) as c:   # revoked, not deleted: kept out
        r = await c.post("/api/login/clerk", json={"token": jwt(claims())})
    assert r.status_code == 403
    delete_user(conn, uid)
    async with app(gw) as c:
        new = (await signed_in(c))["id"]
    assert new != uid and conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2


async def test_a_user_deletes_their_own_account(env):
    gw, conn, fake = env
    async with app(gw) as c:
        uid = (await signed_in(c))["id"]
        r = await c.post("/api/me/delete", json={"confirm": "wrong"})
        assert r.status_code == 400 and "Type your name" in r.json()["error"]
        r = await c.post("/api/me/delete", json={"confirm": "new@example.com"})
        assert r.status_code == 200, r.text
        assert "cp_session=\"\"" in r.headers["set-cookie"]
        assert (await c.get("/api/session")).status_code == 401
    assert not conn.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone()
    assert conn.execute("SELECT actor_user_id FROM audit_log WHERE action='delete_self' AND target='new@example.com'").fetchone()[0] == uid
    async with app(gw) as c:   # the audit page shows the deleted user as no one, not as the CLI
        r = await c.post("/api/login", json={"username": "admin", "password": PW})
        c.headers["x-csrf-token"] = r.json()["csrf"]
        e = next(e for e in (await c.get("/api/audit")).json()["entries"] if e["action"] == "delete_self")
    assert e["actor"] is None
    assert fake.deleted == ["user_1"]


async def test_a_failed_clerk_delete_still_deletes_the_account(env):
    gw, conn, fake = env
    fake.delete_status = 500
    async with app(gw) as c:
        uid = (await signed_in(c))["id"]
        r = await c.post("/api/me/delete", json={"confirm": "new@example.com"})
    assert r.status_code == 200 and not conn.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone()
    assert conn.execute("SELECT 1 FROM audit_log WHERE action='clerk_delete_failed'").fetchone()


async def test_an_admin_delete_removes_the_clerk_user_too(env):
    gw, conn, fake = env
    async with app(gw) as c:
        uid = (await signed_in(c))["id"]
    async with app(gw) as c:
        r = await c.post("/api/login", json={"username": "admin", "password": PW})
        c.headers["x-csrf-token"] = r.json()["csrf"]
        name = conn.execute("SELECT name FROM users WHERE id=?", (uid,)).fetchone()[0]
        r = await c.post(f"/api/admin/users/{uid}/delete", json={"confirm": name, "reason": "none"})
    assert r.status_code == 200, r.text
    assert not conn.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone()
    assert fake.deleted == ["user_1"]


async def test_an_admin_cannot_delete_themselves(env):
    gw, conn, _ = env
    async with app(gw) as c:
        r = await c.post("/api/login", json={"username": "admin", "password": PW})
        c.headers["x-csrf-token"] = r.json()["csrf"]
        r = await c.post("/api/me/delete", json={"confirm": "admin"})
    assert r.status_code == 403
    assert conn.execute("SELECT 1 FROM users WHERE name='admin'").fetchone()


async def test_a_self_deleted_email_signs_up_again(env):
    gw, conn, fake = env
    async with app(gw) as c:
        await signed_in(c)
        assert (await c.post("/api/me/delete", json={"confirm": "new@example.com"})).status_code == 200
    fake.users["user_9"] = ("new@example.com", "verified")   # Clerk gives the new sign-in a new id
    async with app(gw) as c:
        uid = (await signed_in(c, "user_9"))["id"]
    row = conn.execute("SELECT kind, value FROM limits WHERE user_id=?", (uid,)).fetchone()
    assert tuple(row) == ("cost_total", "0")
    # removed by the admin this time: may sign up again all the same
    async with app(gw) as c:
        r = await c.post("/api/login", json={"username": "admin", "password": PW})
        c.headers["x-csrf-token"] = r.json()["csrf"]
        assert (await c.post(f"/api/admin/users/{uid}/delete", json={"confirm": "new@example.com", "reason": "none"})).status_code == 200
    fake.users["user_10"] = ("new@example.com", "verified")
    async with app(gw) as c:
        assert (await signed_in(c, "user_10"))["id"] != uid


async def test_the_authorize_page_shows_where_the_request_came_from(env):
    gw, *_ = env
    async with app(gw) as cli, app(gw) as browser:
        await signed_in(browser)
        s = (await cli.post("/api/device/start", json={})).json()
        v = (await browser.get(f"/api/device/{s['user_code']}")).json()
    assert v["ip"] == "127.0.0.1" and v["your_ip"] == "127.0.0.1"


async def test_privacy_page(env):
    gw, *_ = env
    gw.cfg.retention_days = 90
    async with app(gw) as c:
        r = await c.get("/privacy")
    assert r.status_code == 200 and "after 90 days" in r.text and "not stored" in r.text
    assert '<meta name="retention-days" content="90">' in r.text   # what privacy.js shows, in either language
    assert "no-transform" in r.headers["cache-control"]


async def test_the_gateway_serves_the_client_itself(env, monkeypatch):
    """The repository is private, so /install can't send people to GitHub: the gateway serves the files."""
    gw, *_ = env
    async with app(gw) as c:
        sh = await c.get("/client/install.sh")
        ps1 = await c.get("/client/install.ps1")
        tgz = await c.get("/client/claude-gateway.tar.gz")
        zp = await c.get("/client/claude-gateway.zip")
    assert sh.status_code == ps1.status_code == tgz.status_code == zp.status_code == 200
    assert sh.content == (ROOT / "install.sh").read_bytes() and ps1.content == (ROOT / "install.ps1").read_bytes()
    with tarfile.open(fileobj=io.BytesIO(tgz.content)) as t:
        names = t.getnames()
        assert t.getmember("claude-proxy/scripts/claude-gateway").mode == 0o755
        assert t.extractfile("claude-proxy/scripts/claude-gateway").read() == (ROOT / "scripts/claude-gateway").read_bytes()
    for f in ("scripts/statusline.sh", "scripts/gclaude-sync.py", "scripts/gclaude-forward.py", "scripts/VERSION", "examples/opencode/muse.md"):
        assert f"claude-proxy/{f}" in names
    with zipfile.ZipFile(io.BytesIO(zp.content)) as z:
        assert "claude-proxy/scripts/windows/claude-gateway.ps1" in z.namelist()
    monkeypatch.setattr(client_dist, "dist", lambda: None)   # no client files: GitHub, as configured
    async with app(gw) as c:
        assert (await c.get("/client/install.sh")).status_code == 404
        assert f"curl -fsSL --connect-timeout 15 --max-time 60 {gw.cfg.signup.installer_url} | sh -s -- on" in (await c.get("/install")).text


@pytest.mark.parametrize("proxy, ok", [("https://dash.rahkar.pro/__clerk", True), ("https://dash.rahkar.pro/__clerk/", True),
                                       ("https://dash.rahkar.pro/clerk", False), ("https://other.example/__clerk", False),
                                       ("http://dash.rahkar.pro/__clerk", False)])
def test_clerk_proxy_url_checked(tmp_path, proxy, ok):
    from claude_proxy.config import Config, ConfigError
    p = tmp_path / "c.toml"
    p.write_text(f'[listener]\ndashboard_url = "https://dash.rahkar.pro"\n[signup]\nclerk_proxy_url = "{proxy}"\n')
    if ok:
        assert Config.load(str(p)).signup.clerk_proxy_url == proxy
    else:
        with pytest.raises(ConfigError, match="clerk_proxy_url"):
            Config.load(str(p))
