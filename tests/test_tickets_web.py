import sqlite3
import time

import pytest
from argon2 import PasswordHasher

from claude_proxy import capacity, db as dbm, tickets
from claude_proxy.web import create_dashboard_app
from tests.conftest import asgi_client, make_gateway
from tests.test_web import PW, admin_client, bearer
from tests.tickets_helpers import DAY, live, seeded, user


@pytest.fixture
def env(db, cfg):
    conn, tc, ids = seeded(db)
    conn.execute("UPDATE fx_rates SET set_at=?", (int(time.time()) - 3600,))   # web endpoints use the wall clock; seeded() stamps the rate at the fixture's future NOW
    cfg.tickets = tc.tickets
    conn.execute("UPDATE users SET password_hash=? WHERE id=?", (PasswordHasher().hash(PW), ids["admin"]))
    alice_key = dbm.rotate_key(conn, ids["alice"])                 # a key we know, for the user's own endpoints
    gw = make_gateway(cfg, conn)
    return gw, conn, cfg, ids, {"alice": alice_key}


async def grant(c, body):
    """Grant as the dashboard does: preview first, then send back the price and rate the preview showed."""
    p = await c.post("/api/admin/tickets/preview", json=body)
    quote = {k: p.json()[k] for k in ("usd", "rate")} if p.status_code == 200 else {}
    terms = {"terms_version": p.json().get("terms_version", "v1")} if p.status_code == 200 else {}
    return await c.post("/api/admin/tickets", json=quote | body | terms)


def last_audit(conn):
    return tuple(conn.execute("SELECT action, target FROM audit_log ORDER BY id DESC LIMIT 1").fetchone())


async def test_rates_panel_and_setting_a_rate(env):
    gw, conn, cfg, ids, keys = env
    async with admin_client(gw) as c:
        r = (await c.get("/api/admin/rates")).json()["rates"]
        assert r == [{"currency": "EUR", "round_to": 0.5, "rate": 0.92, "set_at": r[0]["set_at"], "set_by": "admin", "stale": False}]
        assert (await c.post("/api/admin/rates", json={"currency": "eur", "rate": 0.95})).status_code == 200
        assert (await c.get("/api/admin/rates")).json()["rates"][0]["rate"] == 0.95
        assert (await c.post("/api/admin/rates", json={"currency": "GBP", "rate": 0.8})).status_code == 400
        assert (await c.post("/api/admin/rates", json={"currency": "EUR", "rate": -1})).status_code == 400
    assert last_audit(conn) == ("rate_set", "EUR")
    assert conn.execute("SELECT COUNT(*) FROM fx_rates WHERE currency='GBP'").fetchone()[0] == 0


async def test_stale_rate_is_flagged(env):
    gw, conn, cfg, ids, keys = env
    conn.execute("UPDATE fx_rates SET set_at=?", (int(time.time()) - 40 * 3600,))
    async with admin_client(gw) as c:
        assert (await c.get("/api/admin/rates")).json()["rates"][0]["stale"] is True


async def test_sizes_endpoint_sets_weekly_and_5h_sizes(env):
    gw, conn, cfg, ids, keys = env
    async with admin_client(gw) as c:
        r = await c.post("/api/admin/sizes", json={"tier": "lite", "size": 0.1})
        assert r.status_code == 200 and r.json() == {"ok": True, "tier": "lite", "size": 0.1}
        assert last_audit(conn) == ("size_set", "lite")
        r = await c.post("/api/admin/sizes", json={"tier": "lite", "size_5h": 0.2})
        assert r.status_code == 200 and r.json() == {"ok": True, "tier": "lite", "size_5h": 0.2}
        assert last_audit(conn) == ("size_5h_set", "lite")
        assert (await c.get("/api/admin/prices")).json()["tiers"]["lite"] == {"label": "Lite", "size": 0.1, "size_5h": 0.2}
        assert (await c.post("/api/admin/sizes", json={"tier": "lite", "size": 0})).status_code == 400
        assert (await c.post("/api/admin/sizes", json={"tier": "lite", "size": "x"})).status_code == 400


async def test_recommended_plan_is_set_shown_and_cleared(env):
    gw, conn, cfg, ids, keys = env
    async with admin_client(gw) as c:
        assert (await c.get("/api/admin/prices")).json()["recommended"] is None
        r = await c.post("/api/admin/recommended", json={"tier": "standard", "length": "week"})
        assert r.status_code == 200 and r.json()["recommended"] == {"tier": "standard", "length": "week"}
        assert last_audit(conn) == ("recommended_set", "standard:week")
        assert (await c.get("/api/admin/prices")).json()["recommended"] == {"tier": "standard", "length": "week"}
        assert (await c.post("/api/admin/recommended", json={"tier": "gold", "length": "week"})).status_code == 400
        assert (await c.post("/api/admin/recommended", json={"tier": "lite", "length": "year"})).status_code == 400
    async with asgi_client(create_dashboard_app(gw)) as c:
        assert (await c.get("/api/pricing")).json()["recommended"] == {"tier": "standard", "length": "week"}
    async with admin_client(gw) as c:
        assert (await c.post("/api/admin/recommended", json={"tier": ""})).json()["recommended"] is None
    async with asgi_client(create_dashboard_app(gw)) as c:
        assert (await c.get("/api/pricing")).json()["recommended"] is None


async def test_an_empty_price_takes_the_plan_off_sale(env):
    gw, conn, cfg, ids, keys = env
    async with admin_client(gw) as c:
        assert (await c.post("/api/admin/recommended", json={"tier": "lite", "length": "month"})).status_code == 200
        assert (await c.post("/api/admin/prices", json={"tier": "lite", "length": "month", "usd": ""})).status_code == 200
        assert last_audit(conn) == ("price_cleared", "lite:month")
        assert not any(x["tier"] == "lite" and x["length"] == "month" for x in (await c.get("/api/admin/prices")).json()["prices"])
    async with asgi_client(create_dashboard_app(gw)) as c:
        p = (await c.get("/api/pricing")).json()
    lite = next(t for t in p["tiers"] if t["tier"] == "lite")
    assert lite["lengths"]["month"] is None and lite["lengths"]["week"] is not None
    assert p["recommended"] is None   # recommended but off sale: nothing put forward
    with pytest.raises(tickets.TicketError, match="not on sale"):
        tickets.preview(conn, cfg, user(conn, ids["alice"]), "lite", "month", "USD", time.time())


async def test_prices_grid_and_discounts(env):
    gw, conn, cfg, ids, keys = env
    now = int(time.time())
    async with admin_client(gw) as c:
        p = (await c.get("/api/admin/prices")).json()
        assert p["tiers"]["lite"] == {"label": "Lite", "size": 0.05, "size_5h": 0.05} and p["lengths"] == {"day": 1, "week": 7, "month": 30}
        assert {(x["tier"], x["length"]): x["usd"] for x in p["prices"]}[("standard", "month")] == 100
        assert (await c.post("/api/admin/prices", json={"tier": "lite", "length": "week", "usd": 9})).status_code == 200
        assert last_audit(conn) == ("price_set", "lite:week")
        assert (await c.post("/api/admin/prices", json={"tier": "lite", "length": "year", "usd": 9})).status_code == 400
        r = await c.post("/api/admin/discounts", json={"tier": "lite", "length": "week", "usd": 6, "starts_at": now, "ends_at": now + DAY})
        assert r.status_code == 200 and r.json()["discount"]["usd"] == 6
        did = r.json()["discount"]["id"]
        assert last_audit(conn) == ("discount_create", "lite:week")
        r = await c.post("/api/admin/discounts", json={"tier": "lite", "length": "week", "usd": 5, "starts_at": now + 10, "ends_at": now + 20})
        assert r.status_code == 400 and "already covers" in r.json()["error"]
        assert (await c.post("/api/admin/discounts", json={"tier": "lite", "length": "week", "usd": 9, "starts_at": now, "ends_at": "soon"})).status_code == 400
        assert (await c.post(f"/api/admin/discounts/{did}/cancel")).status_code == 200
        assert last_audit(conn) == ("discount_cancel", "lite:week")
        assert (await c.post(f"/api/admin/discounts/{did}/cancel")).status_code == 400
        assert [d["id"] for d in (await c.get("/api/admin/prices")).json()["discounts"]] == [did]


async def test_ticket_endpoints_are_admin_only_and_off_without_config(env):
    gw, conn, cfg, ids, keys = env
    async with asgi_client(create_dashboard_app(gw)) as c:
        assert (await c.get("/api/admin/rates", headers=bearer(keys["alice"]))).status_code == 403
        assert (await c.post("/api/admin/prices", headers=bearer(keys["alice"]), json={})).status_code == 403
    cfg.tickets.enabled = False
    async with admin_client(gw) as c:
        assert (await c.get("/api/admin/rates")).status_code == 404
        assert (await c.get("/api/session")).json()["tickets"] == {"enabled": False}


async def test_session_carries_the_ticket_settings_for_admins_only(env):
    gw, conn, cfg, ids, keys = env
    async with admin_client(gw) as c:
        t = (await c.get("/api/session")).json()["tickets"]
    assert t["enabled"] and t["max_sold_pct"] == 80 and t["currencies"] == ["USD", "EUR"] and t["lengths"] == {"day": 1, "week": 7, "month": 30}
    assert t["tiers"]["standard"] == {"label": "Standard", "size": 0.25, "size_5h": 0.25} and t["how_to_buy"].startswith("Send")
    async with asgi_client(create_dashboard_app(gw)) as c:
        assert (await c.get("/api/session", headers=bearer(keys["alice"]))).json()["tickets"] == {"enabled": True}


async def test_preview_grant_list_and_users_state(env):
    gw, conn, cfg, ids, keys = env
    live(conn, time.time())
    conn.execute("INSERT INTO limits(user_id, kind, scope, value, unit, updated_at) VALUES(?,?,?,?,?,0)", (ids["alice"], "cost_total", "*", "5", "usd"))
    conn.execute("INSERT INTO limits(user_id, kind, scope, value, unit, updated_at) VALUES(?,?,?,?,?,0)", (ids["alice"], "tokens_daily", "*", "9", "weighted"))
    async with admin_client(gw) as c:
        p = (await c.post("/api/admin/tickets/preview", json={"user": "alice", "tier": "lite", "length": "week", "currency": "EUR"})).json()
        assert (p["usd"], p["amount"], p["available"], p["queued"], p["credit"], p["first_ticket"]) == (8, 7.5, True, False, True, True)
        assert [r["kind"] for r in p["limit_rows"]] == ["tokens_daily"]
        r = await grant(c, {"user": "alice", "tier": "lite", "length": "week", "currency": "EUR", "note": "paid 7.50",
                                                      "remove_limits": [{"kind": "tokens_daily", "scope": "*"}]})
        assert r.status_code == 200, r.text
        t = r.json()["ticket"]
        assert (t["user_name"], t["amount"], t["note"]) == ("alice", 7.5, "paid 7.50")
        assert conn.execute("SELECT COUNT(*) FROM limits WHERE user_id=?", (ids["alice"],)).fetchone()[0] == 0
        lst = (await c.get(f"/api/admin/tickets?user_id={ids['alice']}")).json()["tickets"]
        assert lst[0]["id"] == t["id"] and lst[0]["state"] == "active" and lst[0]["granted_by_name"] == "admin" and lst[0]["bonuses"] == []
        users = {u["name"]: u for u in (await c.get("/api/users")).json()["users"]}
        assert users["alice"]["ticket"]["gated"] and users["alice"]["ticket"]["live"] and users["alice"]["ticket"]["current"]["id"] == t["id"]
        assert users["admin"]["ticket"] == {"gated": False, "live": False, "current": None, "queued": None, "has_tickets": False, "paused": False}
        assert users["alice"]["ticket"]["has_tickets"] is True
        # A second grant queues after the first; the preview says so.
        p = (await c.post("/api/admin/tickets/preview", json={"user": "alice", "tier": "lite", "length": "day", "currency": "USD"})).json()
        assert p["queued"] is True and p["starts_at"] == t["ends_at"]
    actions = [r[0] for r in conn.execute("SELECT action FROM audit_log ORDER BY id")]
    assert actions[-3:] == ["credit_removed", "limit_clear", "ticket_grant"]


async def test_grant_refusals_map_to_400_and_409(env):
    gw, conn, cfg, ids, keys = env
    live(conn, time.time())
    cfg.tickets.max_sold_pct = 100   # the week has room wherever today falls in it: only the 5-hour ceiling refuses
    cfg.tickets.sell_margin_pct = 0
    cfg.tickets.max_sold_5h_pct = 5
    async with admin_client(gw) as c:
        assert (await grant(c, {"user": "alice", "tier": "lite", "length": "week", "currency": "EUR"})).status_code == 200
        bob = (await c.post("/api/admin/users", json={"name": "bob"})).json()["id"]
        r = await grant(c, {"user": bob, "tier": "lite", "length": "day", "currency": "USD"})
        assert r.status_code == 409 and "5-hour shares would reach" in r.json()["error"]
        assert (await grant(c, {"user": "nobody", "tier": "lite", "length": "day", "currency": "USD"})).status_code == 404
        assert (await grant(c, {"user": bob, "tier": "gold", "length": "day", "currency": "USD"})).status_code == 400
        conn.execute("UPDATE fx_rates SET set_at=?", (int(time.time()) - 40 * 3600,))
        cfg.tickets.max_sold_pct = cfg.tickets.max_sold_5h_pct = 80
        r = await grant(c, {"user": bob, "tier": "lite", "length": "day", "currency": "EUR"})
        assert r.status_code == 400 and "hours old" in r.json()["error"]
        r = await grant(c, {"user": bob, "tier": "lite", "length": "day", "currency": "EUR", "confirm_stale_rate": True})
        assert r.status_code == 200


async def test_cancel_bonus_capacity_and_ungate(env):
    gw, conn, cfg, ids, keys = env
    live(conn, time.time())
    async with admin_client(gw) as c:
        t = (await grant(c, {"user": "alice", "tier": "standard", "length": "week", "currency": "USD"})).json()["ticket"]
        r = await c.post(f"/api/admin/tickets/{t['id']}/bonus", json={"share_pct": 5, "extra_days": 1, "note": "welcome"})
        assert r.status_code == 200 and r.json()["bonus"]["note"] == "welcome" and r.json()["ticket"]["effective_end"] == t["ends_at"] + DAY
        assert (await c.post(f"/api/admin/tickets/{t['id']}/bonus", json={"share_pct": 0, "extra_days": 0})).status_code == 400
        assert (await c.post(f"/api/admin/tickets/{t['id']}/bonus", json={"share_pct": "five"})).status_code == 400
        cap = (await c.get("/api/admin/capacity")).json()
        assert set(cap) == {"week", "peak_week", "five_hour", "hand_set_7d_pct", "utilization", "used_by", "reserved_by", "subscription_end"}
        row = (await c.get("/api/admin/tickets")).json()["tickets"][0]
        assert row["week"] is None or set(row["week"]) == {"sold", "used", "reserved"}   # its points of this week, when known
        assert (await c.post(f"/api/admin/users/{ids['alice']}/ungate")).status_code == 400          # live ticket
        r = await c.post(f"/api/admin/tickets/{t['id']}/cancel")
        assert r.status_code == 200 and r.json()["moved"] == 0 and r.json()["dates_kept"] is False
        assert (await c.get("/api/admin/capacity")).json()["five_hour"]["now"] == 0
        assert (await c.post(f"/api/admin/tickets/{t['id']}/cancel")).status_code == 400
        assert (await c.post(f"/api/admin/users/{ids['alice']}/ungate")).status_code == 200
        users = {u["name"]: u for u in (await c.get("/api/users")).json()["users"]}
        assert users["alice"]["ticket"]["gated"] is False
        assert (await c.get("/api/admin/tickets")).json()["tickets"][0]["state"] == "cancelled"
    assert [r[0] for r in conn.execute("SELECT action FROM audit_log WHERE action IN ('ticket_bonus','ticket_cancel','ungate') ORDER BY id")] == ["ticket_bonus", "ticket_cancel", "ungate"]


async def test_pricing_api_is_public_and_says_only_prices_and_sold_out(env):
    gw, conn, cfg, ids, keys = env
    now = int(time.time())
    tickets.create_discount(conn, cfg, "lite", "month", 15, now - 10, now + DAY, ids["admin"], now=now)
    cfg.tickets.max_sold_pct = 25
    # A running ticket, inserted directly: tickets.grant needs a fresh usage report (2026-11-04 spec), which this test
    # has none of on purpose (so week_split below stays position-independent); the page must still not leak its buyer.
    conn.execute("INSERT INTO tickets(user_id, user_name, account_id, tier, share_pct, length, days, starts_at, ends_at, "
                 "list_usd, usd, currency, rate, amount, granted_at, granted_by) VALUES(?,'alice',1,'standard',25,'day',1,?,?,"
                 "12,11,'USD',1,11,?,?)", (ids["alice"], now, now + DAY, now, ids["admin"]))
    async with asgi_client(create_dashboard_app(gw)) as c:
        r = await c.get("/api/pricing")
        assert r.status_code == 200
        p = r.json()
    assert p["currency"] == "EUR" and p["rate_set_at"] is not None and p["how_to_buy"].startswith("Send")
    lite = next(t for t in p["tiers"] if t["tier"] == "lite")
    assert (lite["compare"], lite["compare_pct"]) == ("Claude Pro", 5) and lite["lengths"]["month"] == {
        "days": 30, "list_usd": 20, "usd": 15, "discount_ends_at": now + DAY, "amount": 14.0, "list_amount": 18.5,
        "usd_total": 15.0, "list_usd_total": 20.0, "sold_out": False, "available_at": None, "unavailable": True}   # no fresh report: nothing sells
    assert lite["lengths"]["week"]["sold_out"] is False and lite["lengths"]["week"]["unavailable"] is True \
        and lite["lengths"]["week"]["discount_ends_at"] is None
    standard = next(t for t in p["tiers"] if t["tier"] == "standard")
    assert (standard["compare"], standard["compare_pct"]) == ("Claude Pro", 25)   # its size, 0.25 Claude Pro weeks
    assert p["week_split"] is None   # no quota data: the terms keep their general line
    text = r.text
    for leaked in ("utilization", "alice", "sold_now", "shares", "share_pct", "share_5h_pct", "compare_ratio"):
        assert leaked not in text


async def test_pricing_falls_back_to_usd_without_a_rate(env):
    gw, conn, cfg, ids, keys = env
    conn.execute("DELETE FROM fx_rates")
    async with asgi_client(create_dashboard_app(gw)) as c:
        p = (await c.get("/api/pricing")).json()
        page = await c.get("/")
    assert p["currency"] == "USD" and p["rate_set_at"] is None
    assert next(t for t in p["tiers"] if t["tier"] == "lite")["lengths"]["day"]["amount"] == 3.0
    assert page.status_code == 200 and "home.js?v=" in page.text and "home.css?v=" in page.text and "app.css?v=" in page.text
    assert page.headers["content-security-policy"].startswith("default-src 'self'")


async def test_pricing_is_404_when_tickets_are_off(env):
    gw, conn, cfg, ids, keys = env
    cfg.tickets.enabled = False
    async with asgi_client(create_dashboard_app(gw)) as c:
        assert (await c.get("/api/pricing")).status_code == 404
        assert (await c.get("/pricing")).status_code == 404
        for path in ("/", "/?home"):
            r = await c.get(path)
            assert (r.status_code, r.headers["location"]) == (307, "/dashboard")


async def test_pricing_moved_to_the_home_page(env):
    gw, conn, cfg, ids, keys = env
    async with asgi_client(create_dashboard_app(gw)) as c:
        r = await c.get("/pricing")
    assert (r.status_code, r.headers["location"]) == (308, "/#pricing")


async def test_home_is_for_visitors_and_signed_in_browsers_go_to_the_dashboard(env):
    gw, conn, cfg, ids, keys = env
    async with asgi_client(create_dashboard_app(gw)) as c:
        page = await c.get("/")
        assert page.status_code == 200 and 'id="pricing"' in page.text and "noindex" not in page.text
        assert 'href="/dashboard"' in page.text
    async with admin_client(gw) as c:
        r = await c.get("/")
        assert (r.status_code, r.headers["location"]) == (307, "/dashboard")
        assert (await c.get("/?home")).status_code == 200            # the admin previews the public page


async def test_home_ignores_a_stale_session_cookie(env):
    gw, conn, cfg, ids, keys = env
    async with asgi_client(create_dashboard_app(gw)) as c:
        c.cookies.set("cp_session", "expired-or-junk")
        r = await c.get("/")
    assert r.status_code == 200 and 'id="pricing"' in r.text


async def test_me_tickets_prices_in_the_gateways_currency_not_the_running_pass(env, monkeypatch):
    # A pass granted in another currency (USD here; EUR on the live gateway) no longer turns the price list into it.
    gw, conn, cfg, ids, keys = env
    now = int(time.time())
    monkeypatch.setattr(tickets, "week_bounds", lambda conn, cfg, now, account: (now - DAY, now + 6 * DAY))
    monkeypatch.setattr(capacity, "fresh", lambda att, now: True)
    monkeypatch.setattr(capacity, "_att", lambda conn, cfg, now, account: {
        "utilization_pct": 0.0, "stale": False, "resets_at": now + 6 * DAY, "ticket_shares": {}, "unattributed": 0.0})
    tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "week", "USD", now=now, terms_version="v1")
    monkeypatch.undo()
    async with asgi_client(create_dashboard_app(gw)) as c:
        me = (await c.get("/api/me/tickets", headers=bearer(keys["alice"]))).json()
    assert me["current"] and me["prices"]["currency"] == "EUR"


async def test_me_tickets_shows_the_users_own_ticket_and_nothing_about_the_account(env, monkeypatch):
    gw, conn, cfg, ids, keys = env
    now = int(time.time())
    # This test wants no quota snapshot at all, to exercise the no-data display fallback below; a sale still needs a
    # fresh report to go through (2026-11-04 spec), so the capacity gate (context() and Guard both read these two
    # functions) is stubbed for these three calls only.
    monkeypatch.setattr(tickets, "week_bounds", lambda conn, cfg, now, account: (now - DAY, now + 6 * DAY))
    monkeypatch.setattr(capacity, "fresh", lambda att, now: True)
    monkeypatch.setattr(capacity, "_att", lambda conn, cfg, now, account: {
        "utilization_pct": 0.0, "stale": False, "resets_at": now + 6 * DAY, "ticket_shares": {}, "unattributed": 0.0})
    t = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "week", "EUR", now=now - 3600, terms_version="v1")
    tickets.add_bonus(conn, cfg, ids["admin"], t["id"], share_pct=2, extra_days=1, note="welcome", now=now)
    q = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "day", "EUR", now=now, terms_version="v1")
    monkeypatch.undo()
    async with asgi_client(create_dashboard_app(gw)) as c:
        me = (await c.get("/api/me/tickets", headers=bearer(keys["alice"]))).json()
    assert me["enabled"] and me["gated"]
    cur = me["current"]
    assert (cur["label"], cur["bonus_days"], cur["bonus_pct"]) == ("Lite", 1, 40)   # +2 points on a 5% ticket
    assert "id" not in cur and "id" not in me["queued"]          # a ticket id counts the account's sales
    assert cur["effective_end"] == t["ends_at"] + DAY and cur["week_end"] == t["starts_at"] + DAY   # no quota data: display-only fallback to the ticket-day end
    assert cur["bonuses"] == [{"pct": 40, "note": "welcome", "ends_at": t["ends_at"] + DAY}] and not cur["week_known"]
    assert cur["day_bonuses"] == [] and abs(me["now"] - time.time()) < 5   # that bonus's days show with its share
    assert (me["queued"]["label"], me["queued"]["starts_at"]) == ("Lite", t["ends_at"] + DAY)
    assert me["prices"]["currency"] == "EUR" and me["manual"] is True and "how_to_buy" not in me   # no ZarinPal here: unpaid orders open
    for leaked in ("utilization", "sold_now", "shares", "granted_by"):
        assert leaked not in str(me)
    for leaked in ("share_pct", "share_5h_pct", "week_piece", "bonus_share"):   # the subscription's percents
        assert leaked not in str(me["current"])
    async with asgi_client(create_dashboard_app(gw)) as c:
        assert (await c.get("/api/me/tickets")).status_code == 401


async def test_me_tickets_lists_past_tickets_newest_first(env):
    gw, conn, cfg, ids, keys = env
    now = int(time.time())
    live(conn, now)   # one fresh report covers every grant below: the older ones' pieces fall outside its week, so they need no room
    alice = user(conn, ids["alice"])
    ran = tickets.grant(conn, cfg, ids["admin"], alice, "lite", "day", "EUR", now=now - 20 * DAY, terms_version="v1")
    tickets.cancel(conn, cfg, ids["admin"], ran["id"], now=now - 18 * DAY)   # cancelled after its end: it still ran its course
    used = tickets.grant(conn, cfg, ids["admin"], alice, "lite", "week", "EUR", now=now - 15 * DAY, terms_version="v1")
    conn.execute("UPDATE tickets SET used_up_at=? WHERE id=?", (used["starts_at"] + 2 * DAY, used["id"]))
    gone = tickets.grant(conn, cfg, ids["admin"], alice, "lite", "week", "EUR", now=now - 3 * DAY, terms_version="v1")
    tickets.cancel(conn, cfg, ids["admin"], gone["id"], now=now - DAY)
    never = tickets.grant(conn, cfg, ids["admin"], alice, "lite", "day", "EUR", now=now, terms_version="v1")
    tickets.cancel(conn, cfg, ids["admin"], never["id"], now=never["starts_at"] - 60)   # cancelled before it ran: not a past pass
    tickets.grant(conn, cfg, ids["admin"], alice, "lite", "day", "EUR", now=now - 3600, terms_version="v1")   # running: not past
    async with asgi_client(create_dashboard_app(gw)) as c:
        past = (await c.get("/api/me/tickets", headers=bearer(keys["alice"]))).json()["past"]
    assert [(p["how"], p["starts_at"], p["ended_at"]) for p in past] == [
        ("cancelled", gone["starts_at"], now - DAY),
        ("used_up", used["starts_at"], used["starts_at"] + 2 * DAY),
        ("ended", ran["starts_at"], ran["ends_at"])]
    assert past[0] == {"tier": "lite", "label": "Lite", "trial": False, "how": "cancelled", "starts_at": gone["starts_at"], "ended_at": now - DAY,
                       "amount": gone["amount"], "currency": "EUR", "tokens": {"weighted": 0.0, "raw": 0}}   # no ids, no shares


async def test_order_terms_split_from_the_pricing_payloads(env):
    """The order terms: a pass is one allowance, so one part for every length; from now on the public page, from the end
    of the queue when signed in. `resets` stays, for where the account's week turns."""
    gw, conn, cfg, ids, keys = env
    now = int(time.time())
    conn.execute("INSERT INTO quota_snapshots(observed_at, source, bucket, utilization_pct, resets_at) VALUES(?,?,?,?,?)",
                 (now - 60, "header", "7d", 10, now + DAY))
    t = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "week", "EUR", now=now, terms_version="v1")
    async with asgi_client(create_dashboard_app(gw)) as c:
        public = (await c.get("/api/pricing")).json()["week_split"]
        mine = (await c.get("/api/me/tickets", headers=bearer(keys["alice"]))).json()["prices"]["week_split"]
    assert public["week"] == [1.0] and public["month"] == [1.0]
    assert public["resets"][:2] == [now + DAY, now + 8 * DAY]   # where the parts split
    assert mine["starts_at"] == t["effective_end"] and mine["resets"][0] == now + 8 * DAY   # queued past one reset
    assert mine["week"] == [1.0]


async def test_pricing_api_says_the_servers_time(env):
    gw, conn, cfg, ids, keys = env
    async with asgi_client(create_dashboard_app(gw)) as c:
        p = (await c.get("/api/pricing")).json()
    assert abs(p["now"] - time.time()) < 5          # the page counts down on the server's clock, not the visitor's


async def test_money_inputs_are_rounded_to_cents_and_bounded(env):
    gw, conn, cfg, ids, keys = env
    live(conn, time.time())
    now = int(time.time())
    async with admin_client(gw) as c:
        assert (await c.post("/api/admin/prices", json={"tier": "lite", "length": "week", "usd": 9.999})).status_code == 200
        assert {(x["tier"], x["length"]): x["usd"] for x in (await c.get("/api/admin/prices")).json()["prices"]}[("lite", "week")] == 10
        r = await c.post("/api/admin/discounts", json={"tier": "lite", "length": "week", "usd": 6.004, "starts_at": now, "ends_at": now + DAY})
        assert r.status_code == 200 and r.json()["discount"]["usd"] == 6
        assert (await c.post("/api/admin/prices", json={"tier": "lite", "length": "day", "usd": 0.001})).status_code == 400
        for raw in ('{"tier": "lite", "length": "day", "usd": NaN}', '{"tier": "lite", "length": "day", "usd": Infinity}',
                    '{"tier": "lite", "length": "day", "usd": 1e300}', '{"tier": "lite", "length": "day", "usd": 1e6}'):
            r = await c.post("/api/admin/prices", content=raw, headers={"content-type": "application/json"})
            assert r.status_code == 400, raw
        for rate in ("NaN", "1e300", "0", "1e10"):
            r = await c.post("/api/admin/rates", content=f'{{"currency": "EUR", "rate": {rate}}}', headers={"content-type": "application/json"})
            assert r.status_code == 400, rate
        r = await c.post("/api/admin/discounts", content=f'{{"tier": "lite", "length": "day", "usd": 1, "starts_at": {now}, "ends_at": 1e300}}',
                         headers={"content-type": "application/json"})
        assert r.status_code == 400
        t = (await grant(c, {"user": "alice", "tier": "lite", "length": "week", "currency": "USD"})).json()["ticket"]
        for body in ({"extra_days": 1.5}, {"share_pct": 1e300}, {"share_pct": 101}, {"extra_days": 1e300}):
            r = await c.post(f"/api/admin/tickets/{t['id']}/bonus", json=body)
            assert r.status_code == 400, body
        r = await c.post(f"/api/admin/tickets/{t['id']}/bonus", content='{"share_pct": NaN, "extra_days": 1}', headers={"content-type": "application/json"})
        assert r.status_code == 400
    assert conn.execute("SELECT COUNT(*) FROM ticket_bonuses").fetchone()[0] == 0


async def test_notes_are_capped_at_200_characters(env):
    gw, conn, cfg, ids, keys = env
    live(conn, time.time())
    async with admin_client(gw) as c:
        r = await grant(c, {"user": "alice", "tier": "lite", "length": "week", "currency": "USD", "note": "x" * 201})
        assert r.status_code == 400 and "200" in r.json()["error"]
        t = (await grant(c, {"user": "alice", "tier": "lite", "length": "week", "currency": "USD", "note": "x" * 200})).json()["ticket"]
        r = await c.post(f"/api/admin/tickets/{t['id']}/bonus", json={"extra_days": 1, "note": "y" * 201})
        assert r.status_code == 400 and "200" in r.json()["error"]


async def test_grant_refused_when_the_price_or_rate_changed_since_the_preview(env):
    gw, conn, cfg, ids, keys = env
    live(conn, time.time())
    async with admin_client(gw) as c:
        p = (await c.post("/api/admin/tickets/preview", json={"user": "alice", "tier": "lite", "length": "week", "currency": "EUR"})).json()
        assert (await c.post("/api/admin/prices", json={"tier": "lite", "length": "week", "usd": 9})).status_code == 200
        body = {"user": "alice", "tier": "lite", "length": "week", "currency": "EUR", "usd": p["usd"], "rate": p["rate"],
                "terms_version": p["terms_version"]}
        r = await c.post("/api/admin/tickets", json=body)
        assert r.status_code == 409 and "price" in r.json()["error"]
        assert (await c.post("/api/admin/rates", json={"currency": "EUR", "rate": 0.95})).status_code == 200
        r = await c.post("/api/admin/tickets", json=body | {"usd": 9})
        assert r.status_code == 409 and "rate" in r.json()["error"]
        r = await c.post("/api/admin/tickets", json=body | {"usd": 9, "rate": 0.95})
        assert r.status_code == 200 and r.json()["ticket"]["usd"] == 9
    assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 1


async def test_a_locked_database_is_a_503_not_a_500(env, monkeypatch):
    gw, conn, cfg, ids, keys = env

    def locked(*a, **kw):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(tickets, "grant", locked)
    async with admin_client(gw) as c:
        r = await grant(c, {"user": "alice", "tier": "lite", "length": "week", "currency": "USD"})
        assert r.status_code == 503 and "try again" in r.json()["error"] and r.headers["retry-after"]


async def test_dashboard_links_the_pricing_page_only_while_tickets_are_on(env):
    gw, conn, cfg, ids, keys = env
    async with asgi_client(create_dashboard_app(gw)) as c:
        page = (await c.get("/dashboard")).text
        assert page.count('href="/?home#pricing"') == 1           # the header: admins preview it, users get their own list
        assert "pricing-link hidden" not in page
        cfg.tickets.enabled = False
        page = (await c.get("/dashboard")).text
        assert page.count("pricing-link hidden") == 1


async def test_me_tickets_shows_the_note_of_an_extra_days_bonus(env):
    gw, conn, cfg, ids, keys = env
    now = int(time.time())
    live(conn, now - 3600)
    t = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "week", "USD", now=now - 3600, terms_version="v1")
    live(conn, now)
    tickets.add_bonus(conn, cfg, ids["admin"], t["id"], extra_days=2, note="sorry for Tuesday", now=now)
    async with asgi_client(create_dashboard_app(gw)) as c:
        cur = (await c.get("/api/me/tickets", headers=bearer(keys["alice"]))).json()["current"]
    assert cur["bonus_days"] == 2 and cur["day_bonuses"] == [{"extra_days": 2, "note": "sorry for Tuesday"}]


async def test_users_with_ungated_tickets_still_have_tickets(env):
    gw, conn, cfg, ids, keys = env
    live(conn, time.time() - 2 * DAY)
    t = tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "day", "USD", now=int(time.time()) - 2 * DAY,
                      terms_version="v1")
    tickets.ungate(conn, ids["admin"], ids["alice"])
    async with admin_client(gw) as c:
        users = {u["name"]: u for u in (await c.get("/api/users")).json()["users"]}
    assert users["alice"]["ticket"]["gated"] is False and users["alice"]["ticket"]["has_tickets"] is True   # still in the ticket filter


async def test_a_grant_needs_the_quote_its_preview_showed(env):
    gw, conn, cfg, ids, keys = env
    async with admin_client(gw) as c:
        r = await c.post("/api/admin/tickets", json={"user": "alice", "tier": "lite", "length": "week", "currency": "USD"})
        assert r.status_code == 400 and "Preview the pass first" in r.json()["error"]
    assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0


async def test_a_grant_needs_the_terms_tick_unless_from_an_order(env):
    from claude_proxy import orders
    gw, conn, cfg, ids, keys = env
    live(conn, time.time())
    async with admin_client(gw) as c:
        p = (await c.post("/api/admin/tickets/preview", json={"user": "alice", "tier": "lite", "length": "week", "currency": "USD"})).json()
        quote = {"user": "alice", "tier": "lite", "length": "week", "currency": "USD", "usd": p["usd"], "rate": p["rate"]}
        r = await c.post("/api/admin/tickets", json=quote)
        assert r.status_code == 400 and r.json()["error"] == "Pass terms have changed; reload and accept the current terms."
        r = await c.post("/api/admin/tickets", json=quote | {"terms_version": "v0"})
        assert r.status_code == 400 and r.json()["error"] == "Pass terms have changed; reload and accept the current terms."
        o = orders.create(conn, cfg, tier="lite", length="week", currency="USD", name="alice", email="a@b.cd",
                          user_id=ids["alice"], now=int(time.time()), terms_version="v1")
        r = await c.post("/api/admin/tickets", json=quote | {"order_id": o["id"]})   # the order's tick governs: none needed
        assert r.status_code == 200, r.text
    assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 1


async def test_with_tickets_off_a_paused_user_is_shown_and_can_be_ungated(env):
    gw, conn, cfg, ids, keys = env
    live(conn, time.time())
    async with admin_client(gw) as c:
        assert (await grant(c, {"user": "alice", "tier": "lite", "length": "week", "currency": "USD"})).status_code == 200
    cfg.tickets.enabled = False
    async with admin_client(gw) as c:
        users = {u["name"]: u for u in (await c.get("/api/users")).json()["users"]}
        assert users["alice"]["ticket"]["paused"] and users["alice"]["ticket"]["live"]
        assert users["admin"]["ticket"] is None                       # never gated: nothing to show while tickets are off
        me = (await c.get("/api/me/status", headers=bearer(keys["alice"]))).json()
        assert me["paused"] is True
        assert (await c.post(f"/api/admin/users/{ids['alice']}/ungate", json={})).status_code == 200
        me = (await c.get("/api/me/status", headers=bearer(keys["alice"]))).json()
        assert me["paused"] is False
    assert conn.execute("SELECT cancelled_at IS NOT NULL FROM tickets").fetchone()[0] == 1
    assert last_audit(conn) == ("ungate", "alice")


async def test_my_status_gives_the_weekly_limits_week_breakdown(env):
    """The dashboard shows a pass's weekly limit as the statusline does: one meter and the pass's whole use."""
    gw, conn, cfg, ids, keys = env
    now = time.time()
    for bucket in ("5h", "7d"):
        conn.execute("INSERT INTO quota_snapshots(observed_at, source, bucket, utilization_pct, resets_at) VALUES(?,?,?,?,?)",
                     (now - 60, "header", bucket, 0, now + (3600 if bucket == "5h" else 3 * 86400)))
    async with admin_client(gw) as c:
        assert (await grant(c, {"user": "alice", "tier": "lite", "length": "week", "currency": "USD"})).status_code == 200
        me = (await c.get("/api/me/status", headers=bearer(keys["alice"]))).json()
    weekly = next(v for v in me["limits"] if v["kind"] == "weekly_limit")
    assert [w["state"] for w in weekly["weeks"]["weeks"]] == ["current"] and weekly["weeks"]["ticket_pct"] == 0
    assert "0% used (expires in 6d:23h:59m)" in me["line"] and "part" not in me["line"]
    assert me["line"].startswith("alice · Lite week pass · ")   # the statusline names the ticket it runs on


async def test_the_ticket_filter_reaches_a_deleted_users_tickets(env):
    gw, conn, cfg, ids, keys = env
    live(conn, time.time())
    async with admin_client(gw) as c:
        t = (await grant(c, {"user": "alice", "tier": "lite", "length": "day", "currency": "USD"})).json()["ticket"]
        assert (await c.post(f"/api/admin/tickets/{t['id']}/cancel", json={})).status_code == 200
        conn.execute("UPDATE tickets SET ungated_at=1")
        dbm.revoke(conn, ids["alice"], ids["admin"])
        dbm.delete_user(conn, ids["alice"], ids["admin"])
        r = (await c.get("/api/admin/tickets")).json()
        assert r["deleted_users"] == ["alice"]
        assert [x["id"] for x in (await c.get("/api/admin/tickets?deleted=alice")).json()["tickets"]] == [t["id"]]
        assert (await c.get("/api/admin/tickets?deleted=bob")).json()["tickets"] == []


HOME_HARNESS = r"""
const fs = require("fs"), vm = require("vm"), path = require("path");
const [src, serverNow, clientNow, endsAt, already, dataJson, fail] = [fs.readFileSync(process.argv[2], "utf8"), +process.argv[3], +process.argv[4],
  +process.argv[5], process.argv[6], process.argv[7], process.argv[8] === "1"];
const i18n = fs.readFileSync(path.join(path.dirname(process.argv[2]), "i18n.js"), "utf8");
const data = JSON.parse(dataJson); data.now = serverNow;
let reloads = 0, tickFn = null, onToggle = null;
const store = {}; if (already) store[already] = "1";
const countdownEl = { dataset: { ends: String(endsAt) }, textContent: "" };
const els = {};
const el = (id) => (els[id] ||= { id, innerHTML: "", textContent: "", classList: { add() {} }, addEventListener: (ev, fn) => { if (id === "length-toggle") onToggle = fn; } });
const ctx = {
  console, Intl, Math, String, Object, Number, JSON, URLSearchParams, encodeURIComponent,
  Date: { now: () => clientNow * 1000 },
  document: { documentElement: { dataset: {} }, getElementById: el, querySelectorAll: (sel) => sel === ".countdown" ? [countdownEl] : [] },
  location: { reload: () => { reloads++; } },
  localStorage: { getItem: (k) => (k === "cp-lang" ? "en" : null) },
  sessionStorage: { getItem: (k) => store[k] ?? null, setItem: (k, v) => { store[k] = v; } },
  setInterval: (fn) => { tickFn = fn; },
  fetch: () => fail ? Promise.reject(new Error("down")) : Promise.resolve({ ok: true, json: () => Promise.resolve(data) }),
};
vm.runInNewContext(i18n + "\n" + src, ctx);
setTimeout(() => {
  const out = { pricing: el("cards").innerHTML };
  if (!fail) {
    out.cards = Object.fromEntries(["day", "week", "month"].map((k) => [k, ctx.cardsHtml(data, k)]));
    out.save = Object.fromEntries(["day", "week", "month"].map((k) => [k, ctx.savePct(data.tiers[0], k)]));
    onToggle({ target: { closest: () => ({ dataset: { length: "month" } }) } });
    out.afterToggle = el("cards").innerHTML;
    for (let i = 0; i < 3; i++) tickFn();
  }
  out.reloads = reloads; out.text = countdownEl.textContent;
  console.log(JSON.stringify(out));
}, 10);
"""


def _tier(tier="lite", label="Lite", compare="Claude Pro", **lengths):
    base = {k: {"days": d, "usd": u, "list_usd": u, "usd_total": u, "list_usd_total": u, "amount": u, "list_amount": u,
                "discount_ends_at": None, "sold_out": False}
            for k, d, u in (("day", 1, 3), ("week", 7, 8), ("month", 30, 20))}
    for k, v in lengths.items():
        base[k] = None if v is None else {**base[k], **v}   # None: no price, off sale
    return {"tier": tier, "label": label, "share_pct": 5, "compare": compare, "lengths": base}


def _prices(*tiers, how_to_buy=""):
    return {"currency": "USD", "rate_set_at": None, "how_to_buy": how_to_buy, "tiers": list(tiers) or [_tier()]}


def _run_home(tmp_path, data=None, server_now=1_000_000, client_now=1_000_000, ends_at=0, already="", fail=False):
    import json
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("no node here")
    harness = tmp_path / "home_harness.js"
    harness.write_text(HOME_HARNESS)
    js = Path(__file__).resolve().parent.parent / "src" / "claude_proxy" / "static" / "home.js"
    out = subprocess.run(["node", str(harness), str(js), str(server_now), str(client_now), str(ends_at), already,
                          json.dumps(data or _prices()), "1" if fail else "0"], capture_output=True, text=True, timeout=30, check=True).stdout
    return json.loads(out)


def test_home_counts_down_on_the_servers_clock(tmp_path):
    ends = 1_001_800
    disc = {"usd": 6, "amount": 6, "discount_ends_at": ends}
    data = _prices(_tier(week=disc, month=disc))
    # The visitor's clock is an hour ahead: the offer still has 30 minutes on the server's clock.
    r = _run_home(tmp_path, data, server_now=1_000_000, client_now=1_003_600, ends_at=ends)
    assert r["reloads"] == 0 and r["text"] == "Offer ends in 00h 30m"
    r = _run_home(tmp_path, data, server_now=1_002_000, client_now=1_002_000, ends_at=ends)   # ended: one reload
    assert r["reloads"] == 1
    r = _run_home(tmp_path, data, server_now=1_002_000, client_now=1_002_000, ends_at=ends, already="pricing-reloaded-1001800")
    assert r["reloads"] == 0 and r["text"] == "Offer ended"


def test_home_shows_week_first_and_the_toggle_switches_length(tmp_path):
    r = _run_home(tmp_path)
    assert "for a week" in r["pricing"] and "for a month" not in r["pricing"]
    assert "for a month" in r["afterToggle"] and "for a week" not in r["afterToggle"]


def test_home_sold_out_is_per_length(tmp_path):
    r = _run_home(tmp_path, _prices(_tier(week={"sold_out": True})))
    assert "sold-out" in r["cards"]["week"] and "Sold out" in r["cards"]["week"] and "Get it" not in r["cards"]["week"]
    assert "sold-out" not in r["cards"]["month"] and 'data-order="lite:month"' in r["cards"]["month"]


def test_home_saving_is_against_the_charged_day_price(tmp_path):
    r = _run_home(tmp_path)
    assert r["save"] == {"day": 0, "week": 61, "month": 77}            # 1 - 8/21, 1 - 20/90, rounded down
    assert "Save 61% vs daily" in r["cards"]["week"] and "Save" not in r["cards"]["day"]


def test_home_saving_is_hidden_when_nothing_is_saved(tmp_path):
    r = _run_home(tmp_path, _prices(_tier(week={"usd": 30, "amount": 30})))
    assert "Save" not in r["cards"]["week"]
    r = _run_home(tmp_path, _prices(_tier(day={"usd": 0, "amount": 0, "list_usd": 0, "list_amount": 0})))   # a free day: no division by zero
    assert r["save"]["month"] == 0 and "Save" not in r["cards"]["month"]


def test_home_shows_a_discount_ribbon(tmp_path):
    r = _run_home(tmp_path, _prices(_tier(week={"usd": 6, "amount": 6, "discount_ends_at": 2_000_000})))
    assert "25% off" in r["cards"]["week"] and "25% off for " in r["cards"]["week"] and "<s>" in r["cards"]["week"]
    assert "% off" not in r["cards"]["month"]


def test_home_highlights_the_second_tier_only(tmp_path):
    r = _run_home(tmp_path, _prices(_tier(), _tier(tier="standard", label="Standard")))
    first, second = r["cards"]["week"].split("</article>")[:2]
    assert "featured" not in first and "featured" in second
    assert "featured" not in _run_home(tmp_path)["cards"]["week"]   # one tier: nothing highlighted


def test_home_opens_on_and_marks_the_recommended_plan(tmp_path):
    data = _prices(_tier(), _tier(tier="standard", label="Standard")) | {"recommended": {"tier": "lite", "length": "month"}}
    r = _run_home(tmp_path, data)
    assert "for a month" in r["pricing"]   # the page opens on the recommended length
    first, second = r["cards"]["month"].split("</article>")[:2]
    assert "featured" in first and "Recommended" in first and "featured" not in second
    assert "featured" not in r["cards"]["week"] and "Recommended" not in r["cards"]["week"]   # other lengths: nothing marked


def test_home_leaves_out_plans_without_a_price(tmp_path):
    r = _run_home(tmp_path, _prices(_tier(month=None), _tier(tier="standard", label="Standard")))
    assert r["cards"]["month"].count("<article") == 1 and "Standard" in r["cards"]["month"]
    assert r["cards"]["week"].count("<article") == 2


def test_home_escapes_tier_text(tmp_path):
    r = _run_home(tmp_path, _prices(_tier(label="<b>Lite</b>", compare="<i>Pro</i>")))
    assert "&lt;b&gt;Lite&lt;/b&gt;" in r["cards"]["week"] and "<i>" not in r["cards"]["week"]


def test_home_says_when_prices_are_unavailable(tmp_path):
    assert _run_home(tmp_path, fail=True)["pricing"] == '<p class="muted">Prices are not available right now.</p>'


PICK_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");
const i18n = fs.readFileSync(require("path").join(require("path").dirname(process.argv[2]), "i18n.js"), "utf8");
const grab = (re) => { const m = re.exec(src); if (!m) throw new Error("not found: " + re); return m[0]; };
const code = grab(/^const esc = .*$/m) + "\n" + grab(/^function tierNameText\([\s\S]*?^}/m) + "\n" + grab(/^function pickedLine\([\s\S]*?^}/m);
const ctx = { String, console, localStorage: { getItem: () => "en" } };
vm.runInNewContext(i18n + "\n" + code, ctx);
const L = { day: {}, week: {}, month: {} };
const prices = { tiers: [{ tier: "lite", label: "Lite", lengths: L }, { tier: "pro", label: "<Pro>", lengths: L }] };
console.log(JSON.stringify(JSON.parse(process.argv[3]).map((pick) => ctx.pickedLine(prices, pick))));
"""


def test_dashboard_names_only_a_valid_pick(tmp_path):
    import json
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("no node here")
    harness = tmp_path / "pick.js"
    harness.write_text(PICK_HARNESS)
    js = Path(__file__).resolve().parent.parent / "src" / "claude_proxy" / "static" / "app.js"
    picks = [{"tier": "lite", "length": "week"}, {"tier": "pro", "length": "month"}, {"tier": "gone", "length": "week"},
             {"tier": "lite", "length": "year"}, None, 7]
    out = json.loads(subprocess.run(["node", str(harness), str(js), json.dumps(picks)], capture_output=True, text=True,
                                    timeout=30, check=True).stdout)
    assert out == ["You picked <b>Lite</b> for <b>a week</b>. ", "You picked <b>&lt;Pro&gt;</b> for <b>a month</b>. ", "", "", "", ""]


async def test_home_promises_no_sign_in_method(env):
    # Google, GitHub and email codes come from Clerk, which a gateway may not have; keys always work.
    gw, conn, cfg, ids, keys = env
    async with asgi_client(create_dashboard_app(gw)) as c:
        page = (await c.get("/")).text
    assert "Google" not in page and "GitHub" not in page


APP_FN_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");
const names = JSON.parse(process.argv[3]);
const code = names.map((n) => { const m = new RegExp(`^function ${n}\\([\\s\\S]*?^}`, "m").exec(src); if (!m) throw new Error("not found: " + n); return m[0]; }).join("\n");
const calls = [];
const i18n = fs.readFileSync(require("path").join(require("path").dirname(process.argv[2]), "i18n.js"), "utf8");
const ctx = { JSON, console, calls, localStorage: { getItem: () => "en" }, URLSearchParams: class extends URLSearchParams { get size() { return undefined; } } };   // an old browser: no .size
vm.runInNewContext(i18n + "\n" + code + "\n" + process.argv[4], ctx);
console.log(JSON.stringify(ctx.out));
"""


def _app_fn(tmp_path, names, script):
    import json
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("no node here")
    harness = tmp_path / "app_fn.js"
    harness.write_text(APP_FN_HARNESS)
    js = Path(__file__).resolve().parent.parent / "src" / "claude_proxy" / "static" / "app.js"
    out = subprocess.run(["node", str(harness), str(js), json.dumps(names), script], capture_output=True, text=True, timeout=30, check=True).stdout
    return json.loads(out)


ROUTE_STUBS = """
var replaced = null, admin = false;
var S = {}, VIEWS = { overview: {}, pricing: { admin: true } };
var isAdmin = () => admin;
var location = { hash: "#pricing" };
var history = { replaceState: (a, b, u) => { replaced = u; } };
"""


def test_an_old_pricing_link_opens_a_users_own_price_list(tmp_path):
    out = _app_fn(tmp_path, ["route"], ROUTE_STUBS + "route(); var out = { tab: S.tab, toPrices: S.toPrices, replaced };")
    assert out == {"tab": "overview", "toPrices": True, "replaced": "#overview"}
    out = _app_fn(tmp_path, ["route"], ROUTE_STUBS + "admin = true; route(); var out = { tab: S.tab, toPrices: S.toPrices ?? null };")
    assert out == {"tab": "pricing", "toPrices": None}            # the admin's own Pricing tab


def test_the_price_list_falls_back_to_the_home_page_when_it_did_not_load(tmp_path):
    stubs = "var scrolled = false, location = { href: '/dashboard' };"
    out = _app_fn(tmp_path, ["scrollToPrices"], stubs + "var document = { getElementById: () => null }; scrollToPrices(); var out = location.href;")
    assert out == "/?home#pricing"
    out = _app_fn(tmp_path, ["scrollToPrices"], stubs + "var document = { getElementById: () => ({ scrollIntoView: () => { scrolled = true; } }) }; scrollToPrices(); var out = [scrolled, location.href];")
    assert out == [True, "/dashboard"]


def test_a_pick_keeps_the_other_query_parameters_in_an_old_browser(tmp_path):
    stubs = """var store = {}, replaced = null, PICK_KEY = "cp-picked";
var sessionStorage = { setItem: (k, v) => { store[k] = v; } };
var location = { search: "?tier=lite&length=week&ref=mail", pathname: "/dashboard", hash: "" };
var history = { replaceState: (a, b, u) => { replaced = u; } };"""
    out = _app_fn(tmp_path, ["rememberPick"], stubs + "rememberPick(); var out = [replaced, JSON.parse(store['cp-picked'])];")
    assert out == ["/dashboard?ref=mail", {"tier": "lite", "length": "week", "open": False}]
    out = _app_fn(tmp_path, ["rememberPick"], stubs.replace("&ref=mail", "&order=1&ref=mail") + "rememberPick(); var out = [replaced, JSON.parse(store['cp-picked'])];")
    assert out == ["/dashboard?ref=mail", {"tier": "lite", "length": "week", "open": True}]   # from the home page's dialog


def test_payment_notice_escapes_apostrophes_and_ampersands_only_once(tmp_path):
    # infoInline() esc()s the message it's handed, so paymentNoticeMsg() must not esc() ref_id/label/error_shown
    # itself, or a ZarinPal message like "-51: Don't & retry" would show as "Don&amp;#39;t &amp;amp; retry".
    import json
    stubs = ('var shown = null; var openDialog = (html) => { shown = html; };\n'
             'const lengthName = (len) => (["day", "week", "month"].includes(len) ? t(`price.1_${len}`) : len);\n'
             + APP_ESC + '\n')
    payment = {"status": "failed", "error_shown": "-51: Don't & retry", "tier": "lite", "label": "Lite", "length": "month", "ref_id": "123"}
    out = _app_fn(tmp_path, ["paymentNoticeMsg", "infoInline", "showPaymentNotice", "tierNameText"],
                  stubs + f"showPaymentNotice({json.dumps(payment)}); var out = shown;")
    assert "Don&#39;t &amp; retry" in out                 # escaped exactly once
    assert "&amp;amp;" not in out and "&amp;#39;" not in out


def test_payment_notice_uses_the_payment_title(tmp_path):
    import json
    stubs = ('var shown = null; var openDialog = (html) => { shown = html; };\n'
             'const lengthName = (len) => len;\n' + APP_ESC + '\n')
    payment = {"status": "paid", "tier": "lite", "label": "Lite", "length": "week", "ref_id": "123"}
    out = _app_fn(tmp_path, ["paymentNoticeMsg", "infoInline", "showPaymentNotice", "tierNameText"],
                  stubs + f"showPaymentNotice({json.dumps(payment)}); var out = shown;")
    assert out.startswith("<h3>Payment</h3>") and "Could not" not in out and "123" in out
    out = _app_fn(tmp_path, ["paymentNoticeMsg", "infoInline", "showPaymentNotice", "tierNameText"],
                  stubs + f"showPaymentNotice({json.dumps(payment | {'status': 'weird'})}); var out = shown;")
    assert out is None


APP_ESC = """const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));"""


def test_admin_tips_no_longer_point_at_the_old_pricing_page():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "src" / "claude_proxy" / "static" / "app.js").read_text()
    assert "`/pricing asks" not in src and "/pricing shows" not in src   # the tips admins read


def test_price_and_rate_saves_fail_inline_without_resetting_the_grid():
    # A refused price/rate save used to open a modal dialog whose close re-rendered the grid, wiping what the
    # admin had typed; each card now has a single Save reporting into an inline error, keeping all inputs,
    # and unchanged values are skipped so one save doesn't spam the audit log.
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "src" / "claude_proxy" / "static" / "app.js").read_text()
    assert 'id="prices-err"' in src and 'id="rates-err"' in src
    assert 'id="f-prices"' in src and 'id="f-rates"' in src
    assert "price-form" not in src and "rate-row" not in src   # no per-cell Save buttons left
    assert '"/api/admin/prices", $("#prices-err")' in src
    assert '"/api/admin/rates", $("#rates-err")' in src
    assert "inputChanged" in src   # only changed cells are posted


def test_home_shows_toman_as_whole_numbers(tmp_path):
    data = _prices(_tier(week={"amount": 1250000.4, "list_amount": 1250000.4})) | {"currency": "IRT"}
    r = _run_home(tmp_path, data)
    assert "1,250,000 Toman" in r["cards"]["week"] and "IRT" not in r["cards"]["week"]


def test_other_pass_cards_never_read_above_100_percent(tmp_path):
    """The request that crosses a limit is still served, so use can pass 100%; the card says 100%, as the others do."""
    import json
    stubs = """
var esc = (v) => String(v ?? "");
var PCT = "%";
var nf0 = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
var passNo = (n) => `${n}. `;
var tierName = (tier, label) => label;
var tierNameText = (tier, label) => label;
var lengthName = (l) => l;
var passLen = (p) => lengthName(p.length);
var meter = (pct, at) => `<meter data-pct="${pct}" data-fill="${at ? at.fill : ""}"></meter>`;
var fmtDurLong = (s) => `${s}s`;
var fmtShort = (t_) => `T${t_}`;
var Date = { now: () => 0 };
"""
    c = {"week_known": True, "week_end": 1000, "passes": [
        {"tier": "lite", "label": "Lite", "length": "day", "starts_at": 0, "effective_end": 500, "serving": True, "bought_at": 1},
        {"tier": "lite", "label": "Lite", "length": "day", "starts_at": 0, "effective_end": 500, "serving": False, "pinned": False,
         "bought_at": 2, "pct_5h": 107.4, "pct_7d": 90, "pct_pass": 90, "back_at": 300, "reset_5h": 300, "used_up": False}]}
    out = _app_fn(tmp_path, ["passList", "othersGrid", "passTokens", "fmtHM", "pausedChip", "limitHit"], stubs + f"var out = passList({json.dumps(c)}, [1, 2]);")
    import re
    assert re.findall(r'class="muted num">([^<]*)<', out) == ["100%", "90%"]   # the real meter clamps its fill itself
    # a pass paused at a limit has an amber chip, and the limit holding it a red meter and a ! with its own reset
    assert 'class="badge state-paused">Back in 5m<' in out and out.count('pass-use held') == 1
    assert out.count('tip-i alert') == 1 and "usable again in 5m" in out   # the ! on the 5-hour row, its tip with the wait
    # a pass paused at a limit cannot be picked until it refills (the button shows, disabled); one used up has none
    assert re.search(r'data-pin="1"[^>]* disabled', out)
    c["passes"][1]["held"] = True   # held (pinned at a limit): it is the hero, not one of the other passes
    assert "pass-card" not in _app_fn(tmp_path, ["passList", "othersGrid", "passTokens", "fmtHM", "pausedChip", "limitHit"], stubs + f"var out = passList({json.dumps(c)}, [1, 2]);")
    c["passes"][1]["held"] = False
    c["passes"][1]["used_up"] = True
    assert "data-pin" not in _app_fn(tmp_path, ["passList", "othersGrid", "passTokens", "fmtHM", "pausedChip", "limitHit"], stubs + f"var out = passList({json.dumps(c)}, [1, 2]);")


async def test_admin_sees_a_users_passes_as_their_dashboard_does(env, monkeypatch):
    gw, conn, cfg, ids, keys = env
    now = int(time.time())
    monkeypatch.setattr(tickets, "week_bounds", lambda conn, cfg, now, account: (now - DAY, now + 6 * DAY))
    monkeypatch.setattr(capacity, "fresh", lambda att, now: True)
    monkeypatch.setattr(capacity, "_att", lambda conn, cfg, now, account: {
        "utilization_pct": 0.0, "stale": False, "resets_at": now + 6 * DAY, "ticket_shares": {}, "unattributed": 0.0})
    tickets.grant(conn, cfg, ids["admin"], user(conn, ids["alice"]), "lite", "week", "EUR", now=now - 3600, terms_version="v1")
    monkeypatch.undo()
    async with asgi_client(create_dashboard_app(gw)) as c:
        mine = (await c.get("/api/me/tickets", headers=bearer(keys["alice"]))).json()
        status = (await c.get("/api/me/status", headers=bearer(keys["alice"]))).json()
        assert (await c.get(f"/api/admin/users/{ids['alice']}/passes", headers=bearer(keys["alice"]))).status_code == 403
    async with admin_client(gw) as c:
        r = (await c.get(f"/api/admin/users/{ids['alice']}/passes")).json()
        assert (await c.get("/api/admin/users/99999/passes")).status_code == 404
    assert r["tickets"]["current"]["label"] == mine["current"]["label"] == "Lite"
    assert [x["kind"] for x in r["limits"]] == [x["kind"] for x in status["limits"]] and r["paused"] is status["paused"]
