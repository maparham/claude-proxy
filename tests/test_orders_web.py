import asyncio
import threading
import time

import pytest

from claude_proxy import cli, mail, orders, tickets, turnstile, web
from claude_proxy.config import EmailConfig
from claude_proxy.web import create_dashboard_app
from tests.conftest import asgi_client
from tests.test_tickets_web import env as _tickets_env, grant  # noqa: F401  (the fixture)
from tests.test_web import admin_client, bearer
from tests.tickets_helpers import live, user

ORDER = {"tier": "lite", "length": "week", "currency": "EUR", "terms_version": "v1"}
VISITOR = ORDER | {"name": "Vera Visitor", "email": "vera@example.com", "message": "Hello", "turnstile_token": "tok"}
HIDDEN = ("ip", "admin_note", "admin_mail", "buyer_mail", "ticket_id")


@pytest.fixture
def env(_tickets_env):
    """tickets_web's env, plus a fresh weekly report: an order needs one to go through (2026-11-04 spec)."""
    live(_tickets_env[1], time.time())
    return _tickets_env


@pytest.fixture
def ts(env, monkeypatch):
    """Turnstile on, with a stubbed verifier: set `ts.answer` to True, False or an exception."""
    gw, conn, cfg, ids, keys = env
    cfg.tickets.turnstile_site_key = "0xSITE"
    monkeypatch.setenv("TURNSTILE_SECRET", "sec")

    class Stub:
        def __init__(self):
            self.answer, self.calls = True, []

        async def verify(self, secret, token, ip):
            self.calls.append((secret, token, ip))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
    stub = Stub()
    monkeypatch.setattr(turnstile, "verify", stub.verify)
    return stub


@pytest.fixture
def sent(env, monkeypatch):
    """[email] configured and mail.send faked: the list of (to, subject) sent."""
    gw, conn, cfg, ids, keys = env
    cfg.email = EmailConfig("smtp.example.com", "gw@example.com", "admin@example.com")
    out = []
    monkeypatch.setattr(mail, "send", lambda email, to, subject, body, html=None: out.append((to, subject)))
    return out


def client(gw):
    return asgi_client(create_dashboard_app(gw))


async def drain():
    """Wait for the mail tasks the endpoints scheduled."""
    await asyncio.gather(*list(web._mail_tasks))


def only_order(conn):
    rows = conn.execute("SELECT * FROM orders").fetchall()
    assert len(rows) == 1
    return dict(rows[0])


# ---------- the public order ----------

async def test_public_order_needs_turnstile_config(env, monkeypatch):
    gw, conn, cfg, ids, keys = env
    monkeypatch.delenv("TURNSTILE_SECRET", raising=False)
    async with client(gw) as c:
        assert (await c.post("/api/orders", json=VISITOR)).status_code == 404
        cfg.tickets.turnstile_site_key = "0xSITE"   # a site key without the secret is still off
        assert (await c.post("/api/orders", json=VISITOR)).status_code == 404
        assert "turnstile_site_key" not in (await c.get("/api/pricing")).json()


async def test_public_order_is_stored_with_the_ip(env, ts):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        r = await c.post("/api/orders", json=VISITOR)
        assert r.status_code == 200 and r.json() == {"ok": True, "confirmation": False}   # no [email]
        assert (await c.get("/api/pricing")).json()["turnstile_site_key"] == "0xSITE"
    o = only_order(conn)
    assert (o["name"], o["email"], o["message"], o["user_id"], o["ip"], o["quoted_amount"]) == (
        "Vera Visitor", "vera@example.com", "Hello", None, "127.0.0.1", 7.5)
    assert (o["admin_mail"], o["buyer_mail"]) == ("off", "off")
    assert ts.calls == [("sec", "tok", "127.0.0.1")]


async def test_failed_verification_is_400_and_stores_nothing(env, ts):
    gw, conn, cfg, ids, keys = env
    ts.answer = False
    async with client(gw) as c:
        r = await c.post("/api/orders", json=VISITOR)
        assert r.status_code == 400 and r.json()["error"] == "The verification failed; please try again."
        r = await c.post("/api/orders", json=VISITOR | {"turnstile_token": ""})
        assert r.status_code == 400 and r.json()["error"] == "The verification failed; please try again."
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


async def test_unreachable_cloudflare_is_503_with_retry_after(env, ts):
    gw, conn, cfg, ids, keys = env
    ts.answer = turnstile.TurnstileUnavailable("timeout")
    async with client(gw) as c:
        r = await c.post("/api/orders", json=VISITOR)
    assert r.status_code == 503 and r.headers["retry-after"] == "30"
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


async def test_public_order_input_errors(env, ts):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        assert (await c.post("/api/orders", json=VISITOR | {"email": "nope"})).status_code == 400
        assert (await c.post("/api/orders", json=VISITOR | {"tier": "gold"})).status_code == 400
        assert (await c.post("/api/orders", content=b"[1]", headers={"content-type": "application/json"})).status_code == 400


async def test_double_submit_never_500(env, ts):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        rs = await asyncio.gather(*[c.post("/api/orders", json=VISITOR) for _ in range(orders.VISITOR_PER_IP + 2)])
    assert {r.status_code for r in rs} <= {200, 429} and [r.status_code for r in rs].count(200) == orders.VISITOR_PER_IP
    assert all(r.json()["error"] == "Too many orders today; try again tomorrow or sign in." for r in rs if r.status_code == 429)


async def test_the_response_does_not_wait_for_the_mail(env, ts, monkeypatch):
    gw, conn, cfg, ids, keys = env
    cfg.email = EmailConfig("smtp.example.com", "gw@example.com", "admin@example.com")
    release, sent = threading.Event(), []

    def slow_send(email, to, subject, body, html=None):
        assert release.wait(10)
        sent.append(to)
    monkeypatch.setattr(mail, "send", slow_send)
    async with client(gw) as c:
        r = await asyncio.wait_for(c.post("/api/orders", json=VISITOR), 5)
    assert r.status_code == 200
    o = only_order(conn)
    assert (o["admin_mail"], o["buyer_mail"]) == ("pending", "pending") and sent == []
    release.set()
    await drain()
    o = only_order(conn)
    assert (o["admin_mail"], o["buyer_mail"]) == ("sent", "sent") and sent == ["admin@example.com", "vera@example.com"]


async def test_a_failing_mail_server_records_failed(env, ts, monkeypatch):
    gw, conn, cfg, ids, keys = env
    cfg.email = EmailConfig("smtp.example.com", "gw@example.com", "admin@example.com")

    def down(*a):
        raise OSError("connection refused")
    monkeypatch.setattr(mail, "send", down)
    async with client(gw) as c:
        assert (await c.post("/api/orders", json=VISITOR)).status_code == 200
    await drain()
    o = only_order(conn)
    assert (o["status"], o["admin_mail"], o["buyer_mail"]) == ("new", "failed", "failed")


# ---------- the signed-in order ----------

async def test_signed_in_order_uses_the_account_email(env, sent):
    gw, conn, cfg, ids, keys = env
    conn.execute("UPDATE users SET email='alice@example.com' WHERE id=?", (ids["alice"],))
    async with client(gw) as c:
        r = await c.post("/api/me/orders", headers=bearer(keys["alice"]), json=ORDER | {"email": "other@example.com", "message": "hi"})
        assert r.status_code == 200, r.text
        m = r.json()["order"]
        assert (m["status"], m["label"], m["quoted_amount"]) == ("new", "Lite", 7.5)
        assert not set(HIDDEN) & set(m) and not {"name", "email", "message"} & set(m)   # the buyer's own details stay admin-side
        r = await c.post("/api/me/orders", headers=bearer(keys["alice"]), json=ORDER)
        assert r.status_code == 409 and r.json()["error"] == "You already have an open order."
    await drain()
    assert sent == [("admin@example.com", "New order: Lite week"), ("alice@example.com", "Your order: Lite week")]
    o = only_order(conn)
    assert (o["user_id"], o["name"], o["ip"]) == (ids["alice"], "alice", None)


async def test_a_typed_email_is_stored_on_the_order_only(env):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        assert (await c.post("/api/me/orders", headers=bearer(keys["alice"]), json=ORDER)).status_code == 400   # no email at all
        r = await c.post("/api/me/orders", headers=bearer(keys["alice"]), json=ORDER | {"email": "typed@example.com"})
        assert r.status_code == 200
    assert only_order(conn)["email"] == "typed@example.com"
    assert user(conn, ids["alice"])["email"] is None


async def test_signed_in_order_needs_csrf_and_a_full_key(env):
    gw, conn, cfg, ids, keys = env
    from claude_proxy import db as dbm
    routes_key = dbm.set_routes_key(conn, ids["alice"])
    async with client(gw) as c:
        assert (await c.post("/api/me/orders", json=ORDER)).status_code == 401
        assert (await c.post("/api/me/orders", headers=bearer(routes_key), json=ORDER | {"email": "a@b.cd"})).status_code == 403
        r = await c.post("/api/login/key", json={"key": keys["alice"]})
        assert (await c.post("/api/me/orders", json=ORDER | {"email": "a@b.cd"})).status_code == 403   # cookie without CSRF
        c.headers["x-csrf-token"] = r.json()["csrf"]
        assert (await c.post("/api/me/orders", json=ORDER | {"email": "a@b.cd"})).status_code == 200


async def test_order_endpoints_refuse_missing_or_stale_terms(env, ts):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        bare = {k: v for k, v in VISITOR.items() if k != "terms_version"}
        r = await c.post("/api/orders", json=bare)
        assert r.status_code == 400 and r.json()["error"] == "Pass terms have changed; reload and accept the current terms."
        r = await c.post("/api/orders", json=VISITOR | {"terms_version": "v0"})
        assert r.status_code == 400 and r.json()["error"] == "Pass terms have changed; reload and accept the current terms."
        h = bearer(keys["alice"])
        r = await c.post("/api/me/orders", headers=h, json={k: v for k, v in ORDER.items() if k != "terms_version"} | {"email": "a@b.cd"})
        assert r.status_code == 400 and r.json()["error"] == "Pass terms have changed; reload and accept the current terms."
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


async def test_sold_out_is_409(env):
    gw, conn, cfg, ids, keys = env
    cfg.tickets.max_sold_pct = 5
    cfg.tickets.sell_margin_pct = 0   # the margin would otherwise eat the whole tiny ceiling
    tickets.grant(conn, cfg, ids["admin"], user(conn, ids["admin"]), "lite", "week", "EUR", now=time.time(), terms_version="v1")
    async with client(gw) as c:
        r = await c.post("/api/me/orders", headers=bearer(keys["alice"]), json=ORDER | {"email": "a@b.cd"})
    assert r.status_code == 409 and "sold out" in r.json()["error"]


async def test_me_orders_withdraw_and_dismiss(env):
    gw, conn, cfg, ids, keys = env
    h = bearer(keys["alice"])
    async with client(gw) as c:
        assert (await c.get("/api/me/orders", headers=h)).json() == {"order": None}
        oid = (await c.post("/api/me/orders", headers=h, json=ORDER | {"email": "a@b.cd"})).json()["order"]["id"]
        orders.set_note(conn, ids["admin"], oid, "secret note")
        m = (await c.get("/api/me/orders", headers=h)).json()["order"]
        assert m["id"] == oid and not set(HIDDEN) & set(m) and "secret note" not in str(m)
        assert (await c.post(f"/api/me/orders/{oid}/dismiss", headers=h)).status_code == 409   # still open
        r = await c.post(f"/api/me/orders/{oid}/withdraw", headers=h)
        assert r.status_code == 200 and r.json()["order"] is None   # withdrawn: no notice
        assert (await c.post(f"/api/me/orders/{oid}/withdraw", headers=h)).status_code == 409
        oid = (await c.post("/api/me/orders", headers=h, json=ORDER | {"email": "a@b.cd"})).json()["order"]["id"]
        orders.set_status(conn, ids["admin"], oid, "declined", note="no reason for you")
        m = (await c.get("/api/me/orders", headers=h)).json()["order"]
        assert m["status"] == "declined" and "no reason" not in str(m)
        r = await c.post(f"/api/me/orders/{oid}/dismiss", headers=h)
        assert r.status_code == 200 and r.json()["order"] is None
        assert (await c.get("/api/me/orders", headers=h)).json() == {"order": None}


async def test_users_never_see_or_touch_other_orders(env, ts):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        await c.post("/api/orders", json=VISITOR)
        vid = only_order(conn)["id"]
        assert (await c.get("/api/me/orders", headers=bearer(keys["alice"]))).json() == {"order": None}
        assert (await c.post(f"/api/me/orders/{vid}/withdraw", headers=bearer(keys["alice"]))).status_code == 404
        assert (await c.post(f"/api/me/orders/{vid}/dismiss", headers=bearer(keys["alice"]))).status_code == 404
        assert (await c.get("/api/admin/orders", headers=bearer(keys["alice"]))).status_code == 403
        assert (await c.post(f"/api/admin/orders/{vid}", headers=bearer(keys["alice"]), json={"action": "contacted"})).status_code == 403
        assert "vera" not in (await c.get("/api/pricing")).text.lower()
    assert only_order(conn)["status"] == "new"


# ---------- admin ----------

async def test_admin_list_actions_and_audit(env, ts):
    gw, conn, cfg, ids, keys = env
    conn.execute("UPDATE users SET email='Vera@Example.com' WHERE id=?", (ids["alice"],))
    async with client(gw) as c:
        await c.post("/api/orders", json=VISITOR | {"name": "<img src=x onerror=alert(1)>"})
    oid = only_order(conn)["id"]
    async with admin_client(gw) as c:
        r = (await c.get("/api/admin/orders")).json()
        assert r["new"] == 1 and len(r["orders"]) == 1
        o = r["orders"][0]
        assert (o["id"], o["name"], o["ip"], o["admin_mail"], o["label"], o["user_name"]) == (oid, "<img src=x onerror=alert(1)>", "127.0.0.1", "off", "Lite", None)
        assert o["suggested_user"] == {"id": ids["alice"], "name": "alice", "email": "Vera@Example.com"}
        assert (await c.get("/api/session")).json()["tickets"]["orders_new"] == 1
        r = await c.post(f"/api/admin/orders/{oid}", json={"action": "contacted"})
        assert r.status_code == 200 and r.json()["order"]["status"] == "contacted"
        assert (await c.post(f"/api/admin/orders/{oid}", json={"action": "contacted"})).status_code == 409
        r = await c.post(f"/api/admin/orders/{oid}", json={"action": "note", "note": "called her"})
        assert r.json()["order"]["admin_note"] == "called her"
        r = await c.post(f"/api/admin/orders/{oid}", json={"action": "decline"})   # no note: the earlier one stays
        o = r.json()["order"]
        assert (o["status"], o["ip"], o["admin_note"]) == ("declined", None, "called her")
        assert (await c.post(f"/api/admin/orders/{oid}", json={"action": "bogus"})).status_code == 400
        assert (await c.post("/api/admin/orders/999", json={"action": "contacted"})).status_code == 404
        assert (await c.get("/api/admin/orders")).json() == {"orders": [], "new": 0, "pay_mode": None, "zarinpal_down": True, "mail_servers": None}
        assert len((await c.get("/api/admin/orders?status=all")).json()["orders"]) == 1
        assert len((await c.get("/api/admin/orders?status=declined")).json()["orders"]) == 1
        assert (await c.get("/api/admin/orders?status=nope")).status_code == 400
    assert [r[0] for r in conn.execute("SELECT action FROM audit_log WHERE action LIKE 'order_%' ORDER BY id")] == [
        "order_new", "order_contacted", "order_note", "order_declined"]


async def test_link_and_grant_from_a_visitor_order(env, ts):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        await c.post("/api/orders", json=VISITOR)
    oid = only_order(conn)["id"]
    async with admin_client(gw) as c:
        r = await c.post(f"/api/admin/orders/{oid}", json={"action": "link", "user_id": 999})
        assert r.status_code == 404
        r = await c.post(f"/api/admin/orders/{oid}", json={"action": "link", "create": True})
        assert r.status_code == 200
        uid = r.json()["order"]["user_id"]
        assert user(conn, uid)["name"] == "vera@example.com" and user(conn, uid)["email"] is None
        # Granting to someone else than the linked user is refused, and nothing is granted.
        r = await grant(c, ORDER | {"user": "alice", "order_id": oid})
        assert r.status_code == 409 and r.json()["error"] == "This order was withdrawn or changed; reload."
        assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0
        r = await grant(c, ORDER | {"user": uid, "order_id": oid})
        assert r.status_code == 200, r.text
        o = (await c.get("/api/admin/orders?status=done")).json()["orders"][0]
        assert (o["id"], o["ticket_id"], o["user_name"]) == (oid, r.json()["ticket"]["id"], "vera@example.com")
        assert (await c.post("/api/admin/tickets", json=ORDER | {"user": uid, "usd": 8, "rate": 0.92, "order_id": "x"})).status_code == 400


async def test_granting_an_order_emails_the_buyer(env, ts, sent):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        await c.post("/api/orders", json=VISITOR)
        await drain()
    oid = only_order(conn)["id"]
    sent.clear()
    async with admin_client(gw) as c:
        uid = (await c.post(f"/api/admin/orders/{oid}", json={"action": "link", "create": True})).json()["order"]["user_id"]
        assert (await grant(c, ORDER | {"user": uid})).status_code == 200   # a direct grant: no order, no mail
        await drain()
        assert sent == []
        assert (await grant(c, ORDER | {"user": uid, "order_id": oid})).status_code == 200
        await drain()
    assert sent == [("vera@example.com", "Your pass is granted: Lite week")]


async def test_withdrawing_an_order_emails_the_buyer(env, sent):
    gw, conn, cfg, ids, keys = env
    h = bearer(keys["alice"])
    async with client(gw) as c:
        oid = (await c.post("/api/me/orders", headers=h, json=ORDER | {"email": "a@b.cd", "lang": "fa"})).json()["order"]["id"]
        await drain()
        sent.clear()
        assert (await c.post(f"/api/me/orders/{oid}/withdraw", headers=h)).status_code == 200
        await drain()
        assert sent == [("a@b.cd", "سفارش شما کنسل شد: اقتصادی، ۱ هفته"), ("admin@example.com", "Order withdrawn: Lite week")]
        oid = (await c.post("/api/me/orders", headers=h, json=ORDER | {"email": "a@b.cd"})).json()["order"]["id"]
        await drain()
        conn.execute("UPDATE orders SET buyer_mail='skipped' WHERE id=?", (oid,))   # over the buyer cap: no confirmation either
        sent.clear()
        assert (await c.post(f"/api/me/orders/{oid}/withdraw", headers=h)).status_code == 200
        await drain()
        assert sent == [("admin@example.com", "Order withdrawn: Lite week")]
        oid = (await c.post("/api/me/orders", headers=h, json=ORDER | {"email": "a@b.cd"})).json()["order"]["id"]
        await drain()
        conn.execute("UPDATE orders SET buyer_mail='off', admin_mail='off' WHERE id=?", (oid,))   # an unpaid payment order
        sent.clear()
        assert (await c.post(f"/api/me/orders/{oid}/withdraw", headers=h)).status_code == 200
        await drain()
        assert sent == []
    assert orders.closed_mail_text(cfg, {"tier": "lite", "length": "week", "lang": "en", "status": "withdrawn"})[0] == "Your order is withdrawn: Lite week"


async def test_declining_an_order_emails_the_buyer_without_the_note(env, monkeypatch):
    gw, conn, cfg, ids, keys = env
    cfg.email = EmailConfig("smtp.example.com", "gw@example.com", "admin@example.com")
    out = []
    monkeypatch.setattr(mail, "send", lambda email, to, subject, body, html=None: out.append((to, subject, body)))
    async with client(gw) as c:
        oid = (await c.post("/api/me/orders", headers=bearer(keys["alice"]), json=ORDER | {"email": "a@b.cd", "lang": "fa"})).json()["order"]["id"]
        await drain()
    out.clear()
    async with admin_client(gw) as c:
        assert (await c.post(f"/api/admin/orders/{oid}", json={"action": "decline", "note": "secret note"})).status_code == 200
        await drain()
    assert [(to, subject) for to, subject, _ in out] == [("a@b.cd", "سفارش شما رد شد: اقتصادی، ۱ هفته")]   # the admin acted: no admin mail
    assert "secret note" not in out[0][2]
    assert orders.closed_mail_text(cfg, {"tier": "lite", "length": "week", "status": "declined"})[0] == "Your order is declined: Lite week"


def test_the_granted_mail_carries_the_dates_and_terms_in_the_order_language(env):
    gw, conn, cfg, ids, keys = env
    o = {"tier": "lite", "length": "week", "lang": "en"}
    t = {"starts_at": 1_800_000_000, "ends_at": 1_800_000_000 + 7 * 86400, "account": "default"}
    subject, body = orders.granted_mail_text(conn, cfg, o, t)
    assert tickets._date(t["starts_at"]) in body and tickets.terms_text(conn, cfg, "en", "week", t["starts_at"], account="default") in body
    subject, body = orders.granted_mail_text(conn, cfg, o | {"lang": "fa"}, t)
    assert subject.startswith("بسته شما فعال شد") and tickets.terms_date(t["ends_at"], "fa") in body


async def test_the_admin_picks_which_mail_server_goes_first(env, sent):
    gw, conn, cfg, ids, keys = env
    async with admin_client(gw) as c:
        assert (await c.get("/api/admin/orders")).json()["mail_servers"] is None   # one server: nothing to pick
        assert (await c.post("/api/admin/orders/mail_server", json={"server": "alt"})).status_code == 404
        cfg.email.label, cfg.email.alt = "Gmail", EmailConfig("ses.example.com", "gw@example.com", "admin@example.com", label="SES")
        assert (await c.get("/api/admin/orders")).json()["mail_servers"] == [
            {"id": "main", "label": "Gmail", "first": True}, {"id": "alt", "label": "SES", "first": False}]
        assert (await c.post("/api/admin/orders/mail_server", json={"server": "nope"})).status_code == 400
        assert (await c.post("/api/admin/orders/mail_server", json={"server": "alt"})).json() == {"ok": True, "server": "alt"}
        assert [m["first"] for m in (await c.get("/api/admin/orders")).json()["mail_servers"]] == [False, True]
    assert mail.servers(conn, cfg.email) == [cfg.email.alt, cfg.email]
    assert conn.execute("SELECT target FROM audit_log WHERE action='mail_server'").fetchone()[0] == "alt"


async def test_link_409_carries_the_existing_user(env, ts):
    gw, conn, cfg, ids, keys = env
    conn.execute("UPDATE users SET email='vera@example.com' WHERE id=?", (ids["alice"],))
    async with client(gw) as c:
        await c.post("/api/orders", json=VISITOR)
    oid = only_order(conn)["id"]
    async with admin_client(gw) as c:
        r = await c.post(f"/api/admin/orders/{oid}", json={"action": "link", "create": True})
        assert r.status_code == 409 and r.json()["existing_user_id"] == ids["alice"] and r.json()["error"]
        r = await c.post(f"/api/admin/orders/{oid}", json={"action": "link", "user_id": ids["alice"]})
        assert r.status_code == 200 and r.json()["order"]["user_id"] == ids["alice"]


async def test_withdrawn_then_granted_is_409(env):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        oid = (await c.post("/api/me/orders", headers=bearer(keys["alice"]), json=ORDER | {"email": "a@b.cd"})).json()["order"]["id"]
    async with admin_client(gw) as c:
        p = (await c.post("/api/admin/tickets/preview", json=ORDER | {"user": "alice"})).json()   # the dialog opens
        orders.withdraw(conn, ids["alice"], oid)                                                   # the buyer withdraws
        r = await c.post("/api/admin/tickets", json=ORDER | {"user": "alice", "usd": p["usd"], "rate": p["rate"], "order_id": oid})
        assert r.status_code == 409 and r.json()["error"] == "This order was withdrawn or changed; reload."
    assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0
    assert orders.get(conn, oid)["status"] == "withdrawn"


async def test_grant_dialog_preview_with_order_id_keeps_its_referral_discount(env):
    """Referrals: the preview sent with the order's id shows the discounted price, and the grant at it goes through."""
    gw, conn, cfg, ids, keys = env
    now = int(time.time())
    unit = conn.execute("INSERT INTO referral_units(user_id, pct, earned_at, expires_at, state, updated_at) "
                        "VALUES(?,10,?,?,'saved',?)", (ids["alice"], now - 60, now + 86400, now - 60)).lastrowid
    async with client(gw) as c:
        oid = (await c.post("/api/me/orders", headers=bearer(keys["alice"]), json=ORDER | {"email": "a@b.cd"})).json()["order"]["id"]
    async with admin_client(gw) as c:
        plain = (await c.post("/api/admin/tickets/preview", json=ORDER | {"user": "alice"})).json()
        p = (await c.post("/api/admin/tickets/preview", json=ORDER | {"user": "alice", "order_id": oid})).json()
        assert p["usd"] < plain["usd"] and p["list_usd"] == plain["list_usd"] and p["ref_pct_applied"] > 0
        r = await c.post("/api/admin/tickets", json=ORDER | {"user": "alice", "usd": p["usd"], "rate": p["rate"], "order_id": oid})
        assert r.status_code == 200, r.text
    assert conn.execute("SELECT state FROM referral_units WHERE id=?", (unit,)).fetchone()[0] == "used"

# ---------- tickets off ----------

async def test_every_order_endpoint_is_404_while_tickets_are_off(env, ts):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        await c.post("/api/orders", json=VISITOR)
    oid = only_order(conn)["id"]
    cfg.tickets.enabled = False
    async with client(gw) as c:
        assert (await c.post("/api/orders", json=VISITOR)).status_code == 404
        h = bearer(keys["alice"])
        assert (await c.get("/api/me/orders", headers=h)).status_code == 404
        assert (await c.post("/api/me/orders", headers=h, json=ORDER)).status_code == 404
        assert (await c.post(f"/api/me/orders/{oid}/withdraw", headers=h)).status_code == 404
        assert (await c.post(f"/api/me/orders/{oid}/dismiss", headers=h)).status_code == 404
    async with admin_client(gw) as c:
        assert (await c.get("/api/admin/orders")).status_code == 404
        assert (await c.post(f"/api/admin/orders/{oid}", json={"action": "contacted"})).status_code == 404
        assert "orders_new" not in (await c.get("/api/session")).json()["tickets"]
    assert ts.calls == [("sec", "tok", "127.0.0.1")]   # the second POST never reached Turnstile


async def test_session_orders_new_is_admin_only(env):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        assert (await c.get("/api/session", headers=bearer(keys["alice"]))).json()["tickets"] == {"enabled": True}


# ---------- maintenance ----------

async def test_maintenance_clears_old_ips_even_when_the_others_fail(monkeypatch, caplog):
    from claude_proxy import db, estimates
    from claude_proxy.config import Config
    calls = []

    def boom(*a):
        calls.append("boom")
        raise RuntimeError("disk full")

    async def stop(_):
        raise asyncio.CancelledError
    monkeypatch.setattr(db, "cleanup", boom)
    monkeypatch.setattr(estimates, "refresh_if_due", boom)
    monkeypatch.setattr(orders, "clear_old_ips", lambda conn: calls.append("ips") or 0)
    monkeypatch.setattr(cli.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await cli._maintenance(None, Config())
    assert calls == ["boom", "boom", "ips"]


# ---------- the dashboard (static checks and node harnesses) ----------

def _node_check(path):
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("no node here")
    subprocess.run(["node", "--check", str(path)], check=True, capture_output=True, timeout=30)


STATIC = __import__("pathlib").Path(__file__).resolve().parent.parent / "src" / "claude_proxy" / "static"


async def test_dashboard_serves_the_orders_tab_and_the_buyer_view(env):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        js = (await c.get("/static/app.js")).text
    assert "renderOrders" in js and "/api/admin/orders" in js and '"/api/me/orders"' in js and "order_id: pre.order_id" in js
    assert 'orders: { render: renderOrders, admin: true, feature: "tickets" }' in js
    _node_check(STATIC / "app.js")


# Pure helpers out of app.js, run with stand-ins for the page-wide ones they use.
APP_STUBS = r"""
var esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
var money = (a, c) => `${c} ${a}`;
var fmtShare = (v) => `${v}%`;
var fmtDate = (t) => `D${t}`;
var fmtAgo = (t) => `A${t}`;
var bdi = (v) => `<bdi>${esc(v)}</bdi>`;
var nfFix = (d) => new Intl.NumberFormat("en-US", { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false });
var nf0 = nfFix(0), nf2 = nfFix(2), nfFull = new Intl.NumberFormat("en-US");
var lengthName = (l) => ({ day: "1 day", week: "1 week", month: "1 month" }[l] || esc(l));
var stateBadge = (s) => `<span class="badge state-${s}">${esc(s)}</span>`;
var tipAttr = (html) => (html ? ` data-tip-html="${esc(html)}"` : "");
var tipH = (html, tip) => (tip ? `${html}<span class="tip-i"${tipAttr(tip)}>?</span>` : html);
var S = { tkSkew: 0, pick: null, user: { email: null } };
var Date = { now: () => 0 };
"""
BAD = '<img src=x onerror="alert(1)">'


def _order_row(**kw):
    base = {"id": 7, "created_at": 100, "updated_at": 100, "user_id": None, "user_name": None, "name": "Vera", "email": "vera@example.com",
            "tier": "lite", "label": "Lite", "length": "week", "currency": "EUR", "quoted_usd": 8, "quoted_rate": 0.92, "quoted_amount": 7.5,
            "message": "Hello", "status": "new", "admin_note": "", "admin_mail": "sent", "buyer_mail": "sent", "ip": "1.2.3.4",
            "ticket_id": None, "suggested_user": None}
    return base | kw


def test_order_rows_escape_every_buyer_field(tmp_path):
    import json
    from tests.test_tickets_web import _app_fn
    o = _order_row(name=BAD, email=BAD, message=BAD, admin_note=BAD, label=BAD, user_name=BAD, user_id=3)
    html = _app_fn(tmp_path, ["orderRow", "mailState", "orderActions", "tierName"], APP_STUBS + f"var out = orderRow({json.dumps(o)});")
    assert "<img" not in html and html.count("&lt;img") >= 5


def test_order_actions_follow_the_status_table(tmp_path):
    import json
    from tests.test_tickets_web import _app_fn
    rows = [_order_row(status=s) for s in ("new", "contacted", "done", "declined", "withdrawn")]
    out = _app_fn(tmp_path, ["orderActions"], APP_STUBS + f"var out = {json.dumps(rows)}.map(orderActions);")
    acts = [[a for a in ("contacted", "decline", "note", "grant") if f'data-oact="{a}"' in h] for h in out]
    assert acts == [["contacted", "decline", "note", "grant"], ["decline", "note", "grant"], ["note"], ["note"], ["note"]]


def test_order_mail_state_names_failures(tmp_path):
    import json
    from tests.test_tickets_web import _app_fn
    rows = [_order_row(admin_mail="failed", buyer_mail="sent"), _order_row(admin_mail="pending", buyer_mail="skipped"),
            _order_row(admin_mail="off", buyer_mail="off")]
    out = _app_fn(tmp_path, ["mailState"], APP_STUBS + f"var out = {json.dumps(rows)}.map(mailState);")
    assert "admin email failed" in out[0] and "buyer email sent" in out[0]
    assert "admin email pending" in out[1] and "buyer email skipped" in out[1]
    assert "email off" in out[2] and "admin" not in out[2]


def test_the_buyer_sees_their_order_and_never_the_admin_note(tmp_path):
    import json
    from tests.test_tickets_web import _app_fn
    mine = {"id": 4, "label": "<b>Lite</b>", "tier": "lite", "length": "week", "currency": "EUR", "quoted_amount": 7.5}
    orders_ = [mine | {"status": "new"}, mine | {"status": "contacted"}, mine | {"status": "done"}, mine | {"status": "declined"}, None]
    out = _app_fn(tmp_path, ["myOrderCard", "tierName"], APP_STUBS + f"var out = {json.dumps(orders_)}.map(myOrderCard);")
    assert "Order received: <bdi>&lt;b&gt;Lite&lt;/b&gt;</bdi>, 1 week. It is not paid yet; the admin will contact you about the next step." in out[0] and 'data-my-order="withdraw"' in out[0]
    assert 'data-my-order="withdraw"' in out[1]
    assert "Your order is done." in out[2] and 'data-my-order="dismiss"' in out[2] and "withdraw" not in out[2]
    assert "Your order was declined." in out[3] and 'data-my-order="dismiss"' in out[3]
    assert out[4] == ""


def test_an_open_toman_order_can_be_paid_online(tmp_path):
    import json
    from tests.test_tickets_web import _app_fn
    mine = {"id": 4, "label": "Lite", "tier": "lite", "length": "week", "currency": "IRT", "quoted_amount": 545000, "status": "new"}
    pay = {"currency": "IRT"}
    cases = [[mine, pay], [mine, None], [mine | {"currency": "EUR"}, pay], [mine | {"status": "done"}, pay]]
    out = _app_fn(tmp_path, ["myOrderCard", "tierName"], APP_STUBS + f"var out = {json.dumps(cases)}.map(([o, p]) => myOrderCard(o, p));")
    assert 'data-my-order="pay" data-id="4"' in out[0] and ">Pay " in out[0] and "ZarinPal" not in out[0] and 'data-my-order="withdraw"' in out[0]
    assert all('data-my-order="pay"' not in o for o in out[1:])
    assert "pay for it here" in out[0] and "waiting for payment" in out[0] and "You pay here" in out[0]
    assert "the admin will contact you about the next step." in out[1] and "pay for it here" not in out[1]


PRICE_LIST_FNS = ["priceListCard", "pricesIn", "curSelect", "priceCell", "refNote", "pickedLine", "takePick", "tierName", "tierNameText"]


def _price_list(tmp_path, order=None, pick=None, sold_out_week=False, current=None):
    import json
    from tests.test_tickets_web import _tier
    from tests.test_tickets_web import _app_fn
    tk = {"how_to_buy": "", "current": current, "prices": {"currency": "EUR", "rate_set_at": None, "tiers": [_tier(week={"sold_out": sold_out_week})]}}
    script = APP_STUBS + f"S.pick = {json.dumps(pick)}; var out = priceListCard({json.dumps(tk)}, {json.dumps(order)});"
    return _app_fn(tmp_path, PRICE_LIST_FNS, script)


def test_the_price_list_offers_a_row_per_tier_under_a_length_toggle(tmp_path):
    html = _price_list(tmp_path)
    assert html.count('data-order="lite:') == 3 and html.count('data-len="') == 6 and "disabled" not in html   # 3 toggles, 3 lists
    assert html.count('aria-pressed="true"') == 1 and 'data-len="day" aria-pressed="true"' in html                 # the first length shown
    assert html.count(" hidden") == 2 and 'data-len="day">' in html                                                # the others folded
    assert html.count('id="order-go"') == 1 and ">Continue<" in html
    sold = _price_list(tmp_path, sold_out_week=True)
    row = next(r for r in sold.split("<label")[1:] if 'data-order="lite:week"' in r)
    assert "disabled" in row and "sold out" in row and "checked" not in row                                        # a sold-out row can't be picked


def test_a_longer_length_shows_its_price_a_day(tmp_path):
    html = _price_list(tmp_path)
    rows = {k: next(r for r in html.split("<label")[1:] if f'data-order="lite:{k}"' in r) for k in ("day", "week", "month")}
    assert " a day" not in rows["day"]
    assert "EUR 1.1428571428571428 a day" in rows["week"] and "EUR 0.6666666666666666 a day" in rows["month"]   # the stub's money() doesn't round


def test_the_running_pass_tier_is_tagged_and_checked(tmp_path):
    import json
    from tests.test_tickets_web import _tier
    from tests.test_tickets_web import _app_fn
    tk = {"how_to_buy": "", "current": {"tier": "big"}, "prices": {"currency": "EUR", "rate_set_at": None, "tiers": [_tier(), _tier() | {"tier": "big", "label": "Big"}]}}
    html = _app_fn(tmp_path, PRICE_LIST_FNS, APP_STUBS + f"var out = priceListCard({json.dumps(tk)}, null);")
    rows = [r for r in html.split("<label")[1:] if 'data-order="big:day"' in r or 'data-order="lite:day"' in r]
    assert len(rows) == 2 and "checked" in rows[1] and "current pass" in rows[1] and "checked" not in rows[0] and "current pass" not in rows[0]
    assert "current pass" not in _price_list(tmp_path)                                                        # no running pass: no tag


def test_the_terms_sit_behind_a_tip_and_the_vat_note_stays(tmp_path):
    import json
    from tests.test_tickets_web import _tier
    from tests.test_tickets_web import _app_fn
    tk = {"how_to_buy": "", "prices": {"currency": "EUR", "rate_set_at": None, "vat_percent": 10, "tiers": [_tier()]}}
    html = _app_fn(tmp_path, PRICE_LIST_FNS, APP_STUBS + f"var fmtNum = (v) => String(v); var out = priceListCard({json.dumps(tk)}, null);")
    assert "data-tip-html=" in html and "split across weekly windows" not in html.split("data-tip-html=")[0]
    assert "Prices include 10% VAT." in html


def test_continue_is_disabled_while_an_order_is_open(tmp_path):
    assert _price_list(tmp_path, order={"status": "new"}).count("disabled") == 1
    assert _price_list(tmp_path, order={"status": "contacted"}).count("disabled") == 1
    assert "disabled" not in _price_list(tmp_path, order={"status": "done"})


def test_the_home_page_pick_is_preselected(tmp_path):
    html = _price_list(tmp_path, pick={"tier": "lite", "length": "month"})
    assert 'data-len="month" aria-pressed="true"' in html and html.count('aria-pressed="true"') == 1
    assert 'data-len="month">' in html and 'data-len="day" hidden' in html
    row = next(r for r in html.split("<label")[1:] if 'data-order="lite:month"' in r)
    assert "checked" in row


def test_the_order_dialog_asks_for_an_email_only_without_one(tmp_path):
    import json
    from tests.test_tickets_web import _tier
    from tests.test_tickets_web import _app_fn
    p = {"currency": "EUR", "tiers": [_tier(label=BAD)]}
    script = APP_STUBS + f"var p = {json.dumps(p)}; var out = [orderFormHtml(p, p.tiers[0], 'week', null), orderFormHtml(p, p.tiers[0], 'week', 'a@b.cd')];"
    without, with_ = _app_fn(tmp_path, ["orderFormHtml", "orderButtons", "orderTerms", "tierName"], script)
    assert 'name="email"' in without and 'name="email"' not in with_
    assert "<img" not in without and 'name="currency"' not in with_ and "EUR 8" in with_   # the price list's currency, no picker


def test_the_order_dialog_says_the_vat_is_in_without_online_payment(tmp_path):
    # The price list's VAT, not the online-payment block's: a manual-only order's price includes it just the same.
    import json
    from tests.test_tickets_web import _tier
    from tests.test_tickets_web import _app_fn
    p = {"currency": "EUR", "vat_percent": 10, "tiers": [_tier()]}
    script = APP_STUBS + f"var fmtNum = (v) => String(v); var p = {json.dumps(p)}; var out = orderFormHtml(p, p.tiers[0], 'week', 'a@b.cd', null, null, true);"
    html = _app_fn(tmp_path, ["orderFormHtml", "orderButtons", "orderTerms", "tierName"], script)
    assert "Prices include 10% VAT." in html


# ---------- the home page's order dialog ----------

async def test_home_csp_allows_turnstile_only_when_it_is_on(env, monkeypatch):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        csp = (await c.get("/")).headers["content-security-policy"]
    assert "challenges.cloudflare.com" not in csp and "frame-src 'none'" in csp
    cfg.tickets.turnstile_site_key = "0xSITE"
    monkeypatch.setenv("TURNSTILE_SECRET", "sec")
    async with client(gw) as c:
        r = await c.get("/")
    csp = dict(d.strip().split(" ", 1) for d in r.headers["content-security-policy"].split(";"))
    assert "https://challenges.cloudflare.com" in csp["script-src"] and "https://challenges.cloudflare.com" in csp["frame-src"]
    assert "challenges.cloudflare.com" not in csp["connect-src"] and "challenges.cloudflare.com" not in csp["default-src"]
    assert 'id="order-dialog"' in r.text


async def test_home_js_places_no_order_itself(env):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        js = (await c.get("/static/home.js")).text
    assert '"/api/orders"' not in js and "turnstile" not in js   # the buyer signs in and orders from the dashboard
    _node_check(STATIC / "home.js")


HOME_ORDER_HARNESS = r"""
const fs = require("fs"), vm = require("vm"), path = require("path");
const src = fs.readFileSync(process.argv[2], "utf8");
const i18n = fs.readFileSync(path.join(path.dirname(process.argv[2]), "i18n.js"), "utf8");
const data = JSON.parse(process.argv[3]);
const created = [];
const els = {};
const el = (id) => (els[id] ||= { id, innerHTML: "", textContent: "", addEventListener: () => {} });
const ctx = {
  console, Intl, Math, String, Object, Number, JSON, encodeURIComponent, Promise, Date,
  document: { documentElement: { dataset: {} }, getElementById: el, querySelectorAll: () => [],
              head: { appendChild: (s) => created.push(s.src) }, createElement: () => ({}) },
  location: { reload: () => {} }, localStorage: { getItem: (k) => (k === "cp-lang" ? "en" : null) }, sessionStorage: { getItem: () => null, setItem: () => {} },
  setInterval: () => {},
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve(data) }),
};
ctx.window = ctx;
vm.runInNewContext(i18n + "\n" + src, ctx);
setTimeout(() => {
  const out = { atLoad: created.length };
  out.cards = Object.fromEntries(["day", "week", "month"].map((k) => [k, ctx.cardsHtml(data, k)]));
  out.form = ctx.orderFormHtml(data, data.tiers[0], "week");
  out.scripts = created;
  console.log(JSON.stringify(out));
}, 10);
"""


def _run_home_order(tmp_path, data):
    import json
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("no node here")
    harness = tmp_path / "home_order.js"
    harness.write_text(HOME_ORDER_HARNESS)
    out = subprocess.run(["node", str(harness), str(STATIC / "home.js"), json.dumps(data)], capture_output=True, text=True, timeout=30, check=True).stdout
    return json.loads(out)


def test_get_it_opens_the_order_dialog(tmp_path):
    from tests.test_tickets_web import _prices, _tier
    r = _run_home_order(tmp_path, _prices(_tier(week={"sold_out": True})))
    assert 'data-order="lite:month"' in r["cards"]["month"] and "href=" not in r["cards"]["month"]
    assert "Sold out" in r["cards"]["week"] and "data-order" not in r["cards"]["week"]          # sold out still can't be ordered
    assert r["scripts"] == []                                                                    # no Turnstile


def test_the_order_dialog_goes_on_to_signing_in_and_escapes(tmp_path):
    from tests.test_tickets_web import _prices, _tier
    form = _run_home_order(tmp_path, _prices(_tier(label=BAD)) | {"currency": "EUR"})["form"]
    assert 'href="/dashboard?tier=lite&amp;length=week&amp;order=1">Continue: sign in</a>' in form
    for field in ('name="name"', 'name="email"', "<form", 'class="turnstile'):
        assert field not in form
    assert "<img" not in form


async def test_over_the_ip_limit_no_cloudflare_call_is_made(env, ts):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        for n in range(orders.VISITOR_PER_IP):
            assert (await c.post("/api/orders", json=VISITOR | {"email": f"v{n}@example.com"})).status_code == 200
        calls = len(ts.calls)
        r = await c.post("/api/orders", json=VISITOR | {"email": "v9@example.com"})
        assert r.status_code == 429 and len(ts.calls) == calls
    await drain()


async def test_link_with_an_absurd_user_id_is_404_not_500(env, ts):
    gw, conn, cfg, ids, keys = env
    async with client(gw) as c:
        assert (await c.post("/api/orders", json=VISITOR)).status_code == 200
    oid = only_order(conn)["id"]
    async with admin_client(gw) as c:
        for ref in ("99999999999999999999999", 10 ** 30):
            r = await c.post(f"/api/admin/orders/{oid}", json={"action": "link", "user_id": ref})
            assert r.status_code == 404, ref
    await drain()


async def test_a_failing_dispatch_is_logged_at_once(env, ts, monkeypatch, caplog):
    gw, conn, cfg, ids, keys = env
    cfg.email = EmailConfig("smtp.example.com", "gw@example.com", "admin@example.com")

    async def boom(*a):
        raise RuntimeError("dispatch broke")
    monkeypatch.setattr(orders, "dispatch", boom)
    async with client(gw) as c:
        assert (await c.post("/api/orders", json=VISITOR)).status_code == 200
    await asyncio.gather(*list(web._mail_tasks), return_exceptions=True)
    await asyncio.sleep(0)
    assert "order mail dispatch failed" in caplog.text


# ---------- review follow-ups (2026-10-05) ----------

async def test_a_signed_in_user_is_capped_per_day_even_after_withdrawing(env, sent):
    """Withdraw-and-reorder in a loop must not mail the admin without end: sign-up is open."""
    gw, conn, cfg, ids, keys = env
    h = bearer(keys["alice"])
    async with client(gw) as c:
        for _ in range(orders.USER_PER_DAY):
            r = await c.post("/api/me/orders", headers=h, json=ORDER | {"email": "a@b.cd"})
            assert r.status_code == 200, r.text
            assert (await c.post(f"/api/me/orders/{r.json()['order']['id']}/withdraw", headers=h)).status_code == 200
        r = await c.post("/api/me/orders", headers=h, json=ORDER | {"email": "a@b.cd"})
        assert (r.status_code, r.json()["error"]) == (429, "Too many orders today; try again tomorrow.")
        await drain()
    admin = [s for t, s in sent if t == "admin@example.com"]   # each order: its own mail and its withdrawal's, no more
    assert len(admin) == 2 * orders.USER_PER_DAY and sum(s.startswith("Order withdrawn") for s in admin) == orders.USER_PER_DAY


async def test_the_public_response_says_whether_a_confirmation_was_queued(env, ts, monkeypatch):
    gw, conn, cfg, ids, keys = env
    body = ORDER | {"name": "Vi", "email": "v@x.yz", "turnstile_token": "t"}
    async with client(gw) as c:
        assert (await c.post("/api/orders", json=body)).json() == {"ok": True, "confirmation": False}   # no [email]: nothing is sent
        cfg.email = EmailConfig("smtp.example.com", "gw@example.com", "admin@example.com")
        monkeypatch.setattr(mail, "send", lambda *a: None)
        assert (await c.post("/api/orders", json=body)).json() == {"ok": True, "confirmation": True}
        await drain()


HOME_TICK_HARNESS = r"""
const fs = require("fs"), vm = require("vm"), path = require("path");
const src = fs.readFileSync(process.argv[2], "utf8");
const i18n = fs.readFileSync(path.join(path.dirname(process.argv[2]), "i18n.js"), "utf8");
const data = JSON.parse(process.argv[3]);
let reloads = 0, tickFn = null; const closeFns = [];
const countdownEl = { dataset: { ends: "1000" }, textContent: "" };
const price = { textContent: "" };
const dialog = { id: "order-dialog", open: true, innerHTML: "", addEventListener: (ev, fn) => { if (ev === "close") closeFns.push(fn); },
  querySelector: (s) => s === "#order-price" ? price : null };
const els = { "order-dialog": dialog };
const el = (id) => (els[id] ||= { id, innerHTML: "", textContent: "", classList: { add() {} }, addEventListener: () => {} });
const ctx = {
  console, Intl, Math, String, Object, Number, JSON, encodeURIComponent, Promise, Date: { now: () => 2000 * 1000 },
  document: { documentElement: { dataset: {} }, getElementById: el, querySelectorAll: (s) => s === ".countdown" ? [countdownEl] : [] },
  location: { reload: () => { reloads++; } }, localStorage: { getItem: (k) => (k === "cp-lang" ? "en" : null) }, sessionStorage: { getItem: () => null, setItem: () => {} },
  setInterval: (fn) => { tickFn = fn; },
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve(data) }),
};
ctx.window = ctx;
const context = vm.createContext(ctx);
vm.runInContext(i18n + "\n" + src, context);
setTimeout(() => {
  vm.runInContext('ordering = { t: data.tiers[0], len: "week", currency: "USD" }', context);   // as openOrder() would have set it
  tickFn(); tickFn();
  const out = { whileOpen: reloads, text: countdownEl.textContent, price: price.textContent };
  dialog.open = false; closeFns.forEach((f) => f());
  out.afterClose = reloads;
  console.log(JSON.stringify(out));
}, 10);
"""


def test_a_discount_ending_waits_for_the_order_dialog_to_close(tmp_path):
    import json
    import shutil
    import subprocess
    from tests.test_tickets_web import _prices, _tier
    if not shutil.which("node"):
        pytest.skip("no node here")
    harness = tmp_path / "home_tick.js"
    harness.write_text(HOME_TICK_HARNESS)
    data = _prices(_tier(week={"usd": 6, "usd_total": 6, "amount": 6, "discount_ends_at": 1000})) | {"now": 2000}
    out = subprocess.run(["node", str(harness), str(STATIC / "home.js"), json.dumps(data)], capture_output=True, text=True, timeout=30, check=True).stdout
    r = json.loads(out)
    assert r["whileOpen"] == 0 and r["text"] == "Offer ended"           # the dialog stays open
    assert r["price"] == "$8.00"                                         # at the regular price, which the server now charges
    assert r["afterClose"] == 1                                          # the regular price returns on the cards afterwards


def test_a_price_cell_shows_the_referral_discount_and_keeps_a_sales_regular_price(tmp_path):
    """Referrals final review #3/#7: with a quote the cell strikes the price before the referral and shows the
    final one with a note; during a live sale the regular price stays struck and the note names both."""
    import json
    from tests.test_tickets_web import _app_fn
    week = {"days": 7, "usd": 8, "list_usd": 10, "amount": 8, "list_amount": 10, "discount_ends_at": None, "sold_out": False}
    q = {"off_usd": 0.8, "pct_applied": 10, "currency": "EUR", "amount": 7.2, "list_amount": 8}
    fns = ["priceCell", "refNote", "fmtPct"]
    stubs = APP_STUBS + 'var PCT = "%";'
    plain = _app_fn(tmp_path, fns, stubs + f"var out = priceCell({json.dumps(week)}, 'EUR', {json.dumps(q)});")
    assert '<s class="muted">EUR 8</s> <b>EUR 7.2</b>' in plain and "10% referral discount" in plain
    sale = _app_fn(tmp_path, fns, stubs + f"var out = priceCell({json.dumps(week | {'discount_ends_at': 99})}, 'EUR', {json.dumps(q)});")
    assert '<s class="muted">EUR 10</s> <b>EUR 7.2</b>' in sale and "20% offer discount + 10% referral discount" in sale
    none = _app_fn(tmp_path, fns, stubs + f"var out = priceCell({json.dumps(week)}, 'EUR', null);")
    assert "<s" not in none and "<b>EUR 8</b>" in none and "referral" not in none


# ---------- the admin's delete: the reason, by email ----------

async def test_admin_delete_needs_a_reason_and_mails_it(env, sent):
    gw, conn, cfg, ids, keys = env
    conn.execute("UPDATE users SET email='alice@example.com' WHERE id=?", (ids["alice"],))
    from claude_proxy import db as dbm
    bob = dbm.create_user(conn, "bob")[0]
    conn.execute("UPDATE users SET email='bob@example.com' WHERE id=?", (bob,))
    orders.create(conn, cfg, tier="lite", length="week", currency="USD", name="alice", email="alice@example.com",
                  user_id=ids["alice"], lang="fa", terms_version="v1")
    async with admin_client(gw) as c:
        for reason in (None, "", "abuse"):
            body = {"confirm": "alice"} | ({} if reason is None else {"reason": reason})
            r = await c.post(f"/api/admin/users/{ids['alice']}/delete", json=body)
            assert r.status_code == 400 and "reason" in r.json()["error"]
        assert (await c.post(f"/api/admin/users/{ids['alice']}/delete", json={"confirm": "alice", "reason": "inactivity"})).status_code == 200
        assert (await c.post(f"/api/admin/users/{bob}/delete", json={"confirm": "bob", "reason": "none"})).status_code == 200
    await drain()
    assert sent == [("alice@example.com", "حساب شما حذف شد")]   # her last order was in Persian; bob: no email


def test_deleted_mail_text_names_the_reason():
    for key, (en, fa) in orders.DELETE_REASONS.items():
        assert en in orders.deleted_mail_text(key, "en")[1] and fa in orders.deleted_mail_text(key, "fa")[1]
