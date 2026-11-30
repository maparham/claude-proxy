"""Site chatbots (design 2026-11-29), Task 10: the dashboard's API for owners and admins."""
import asyncio
import time

import pytest

from claude_proxy.chatbots import fetch as fetchmod, store
from claude_proxy.chatbots.fetch import FetchError
from claude_proxy.db import add_machine_key
from claude_proxy.web import create_dashboard_app
from tests.conftest import asgi_client
from tests.test_web import admin_client, bearer, env  # noqa: F401  (fixture)

SITE = "https://shop.example.com"
NEW = {"name": "Shop bot", "site_url": SITE + "/", "origins": [SITE]}


@pytest.fixture
def on(env):  # noqa: F811
    gw = env[0]
    gw.cfg.chatbots.enabled = True
    gw.cfg.chatbots.public_url = "https://bot.example.com"
    return env


def fake_site(monkeypatch, conn, *, gate: asyncio.Event | None = None, token_ok: bool = True):
    """The site behind every fetch: the owner's meta tag on the home page, a sitemap with two pages."""
    async def fetcher(url, allowed):
        if gate is not None:
            await gate.wait()
        if url == SITE + "/":
            tok = conn.execute("SELECT owner_token FROM chatbots ORDER BY id DESC").fetchone()[0] if token_ok else "x"
            return url, "text/html", f'<html><head><meta name="rahkar-chatbot" content="{tok}"></head></html>'.encode()
        if url == SITE + "/sitemap.xml":
            return url, "application/xml", (f"<urlset><url><loc>{SITE}/a</loc></url><url><loc>{SITE}/b</loc></url></urlset>").encode()
        if url in (SITE + "/a", SITE + "/b"):
            return url, "text/html", f"<html lang='en'><title>{url[-1]}</title><main>About {url[-1]}.</main></html>".encode()
        raise FetchError("status", "404")
    monkeypatch.setattr(fetchmod, "fetch", fetcher)


async def _settle(app):
    tasks = list(app.state.chatbot_crawls.values())
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_crud_roundtrip(on):
    gw, conn, ids, keys = on
    h = bearer(keys["alice"])
    async with asgi_client(create_dashboard_app(gw)) as c:
        r = await c.post("/api/me/chatbots", json=NEW, headers=h)
        assert r.status_code == 200, r.text
        bot = r.json()["bot"]
        listed = (await c.get("/api/me/chatbots", headers=h)).json()
        assert listed["max"] == 3 and listed["public_url"] == "https://bot.example.com"
        (b,) = listed["bots"]
        assert b["snippet"] == f'<script src="https://bot.example.com/w/{bot["public_id"]}.js" async></script>'
        assert b["owner_token"] and b["verified"] == [] and b["enabled"] is False
        assert b["messages_today"] == 0 and b["active_crawl"] is None and b["latest_crawl"] is None
        assert b["pass_use"] == {"pct_5h": None, "pct_7d": None} and "pass_key_id" not in b
        r = await c.post(f"/api/me/chatbots/{bot['id']}", json={"name": "Renamed", "cap_pct": 50}, headers=h)
        assert r.status_code == 200 and r.json()["bot"]["name"] == "Renamed" and r.json()["bot"]["cap_pct"] == 50
        r = await c.post(f"/api/me/chatbots/{bot['id']}", json={"color": "red"}, headers=h)
        assert r.status_code == 400 and r.json()["error"] == "The color must look like #1a2b3c."
        assert (await c.post(f"/api/me/chatbots/{bot['id']}/delete", headers=h)).status_code == 200
        assert (await c.get("/api/me/chatbots", headers=h)).json()["bots"] == []
        assert (await c.post(f"/api/me/chatbots/{bot['id']}/delete", headers=h)).status_code == 404
        s = (await c.get("/api/session", headers=h)).json()
        assert s["chatbots"] == {"enabled": True}


async def test_other_users_bot_404(on):
    gw, conn, ids, keys = on
    bot = store.create(conn, gw.cfg, ids["alice"], NEW)
    conn.execute("INSERT INTO chatbot_conversations(id, bot_id, started_at, last_at) VALUES('c1', ?, 0, 0)", (bot["id"],))
    h = bearer(keys["bob"])
    async with asgi_client(create_dashboard_app(gw)) as c:
        base = f"/api/me/chatbots/{bot['id']}"
        for r in (await c.post(base, json={"name": "x"}, headers=h), await c.post(base + "/delete", headers=h),
                  await c.post(base + "/enabled", json={"on": False}, headers=h), await c.post(base + "/verify", headers=h),
                  await c.post(base + "/refresh", headers=h), await c.get(base + "/pages", headers=h),
                  await c.get(base + "/transcripts", headers=h), await c.get(base + "/transcripts/c1", headers=h),
                  await c.get(base + "/privacy", headers=h)):
            assert r.status_code == 404 and r.json()["error"] == "No such bot.", r.request.url
        assert (await c.get("/api/me/chatbots", headers=h)).json()["bots"] == []
        assert (await c.get("/api/admin/users/1/chatbots", headers=h)).status_code == 403
    assert store.get(conn, bot["id"])["name"] == "Shop bot"


async def test_computer_key_cannot_write(on):
    gw, conn, ids, keys = on
    laptop = add_machine_key(conn, ids["alice"], "laptop")
    bot = store.create(conn, gw.cfg, ids["alice"], NEW)
    h = bearer(laptop)
    async with asgi_client(create_dashboard_app(gw)) as c:
        assert (await c.get("/api/me/chatbots", headers=h)).status_code == 200
        for r in (await c.post("/api/me/chatbots", json=NEW, headers=h),
                  await c.post(f"/api/me/chatbots/{bot['id']}", json={"name": "x"}, headers=h),
                  await c.post(f"/api/me/chatbots/{bot['id']}/delete", headers=h),
                  await c.post(f"/api/me/chatbots/{bot['id']}/refresh", headers=h)):
            assert r.status_code == 403 and "computer" in r.json()["error"]
    assert len(store.for_user(conn, ids["alice"])) == 1


async def test_refresh_single_flight(on, monkeypatch):
    gw, conn, ids, keys = on
    gate = asyncio.Event()
    fake_site(monkeypatch, conn, gate=gate)
    bot = store.create(conn, gw.cfg, ids["alice"], NEW)
    h = bearer(keys["alice"])
    app = create_dashboard_app(gw)
    async with asgi_client(app) as c:
        url = f"/api/me/chatbots/{bot['id']}/refresh"
        assert (await c.post(url, headers=h)).status_code == 200
        r = await c.post(url, headers=h)
        assert r.status_code == 409 and r.json()["error"] == "A crawl is already running for this bot."
        gate.set()
        await _settle(app)
        b = (await c.get("/api/me/chatbots", headers=h)).json()["bots"][0]
        assert b["active_crawl"]["status"] == "ok" and b["latest_crawl"]["pages_ok"] == 2 and b["verified"] == [SITE]
        pages = (await c.get(f"/api/me/chatbots/{bot['id']}/pages", headers=h)).json()
        assert [p["url"] for p in pages["active"]["pages"]] == [SITE + "/a", SITE + "/b"] and pages["cap"] == 50_000
        assert "text" not in pages["active"]["pages"][0] and pages["active"]["pages"][0]["title"] == "a"
        # A running crawl from elsewhere blocks for an hour; an older one is a crashed crawl and does not.
        now = int(time.time())
        cid = conn.execute("INSERT INTO chatbot_crawls(bot_id, started_at, status) VALUES(?, ?, 'running')",
                           (bot["id"], now - 600)).lastrowid
        assert (await c.post(url, headers=h)).status_code == 409
        conn.execute("UPDATE chatbot_crawls SET started_at=? WHERE id=?", (now - 3700, cid))
        assert (await c.post(url, headers=h)).status_code == 200
        await _settle(app)
    assert app.state.chatbot_crawls == {}


async def test_enable_requires_verify_and_crawl(on, monkeypatch):
    gw, conn, ids, keys = on
    fake_site(monkeypatch, conn)
    bot = store.create(conn, gw.cfg, ids["alice"], NEW)
    h = bearer(keys["alice"])
    app = create_dashboard_app(gw)
    async with asgi_client(app) as c:
        base = f"/api/me/chatbots/{bot['id']}"
        r = await c.post(base + "/enabled", json={"on": True}, headers=h)
        assert r.status_code == 400 and r.json()["error"].startswith("Verify every allowed origin first")
        r = await c.post(base + "/verify", headers=h)
        assert r.status_code == 200 and r.json()["origins"] == [{"origin": SITE, "ok": True}]
        assert store.get(conn, bot["id"])["verified"] == [SITE]
        r = await c.post(base + "/enabled", json={"on": True}, headers=h)
        assert r.status_code == 400 and "crawl" in r.json()["error"]
        await c.post(base + "/refresh", headers=h)
        await _settle(app)
        r = await c.post(base + "/enabled", json={"on": True}, headers=h)
        assert r.status_code == 200 and r.json()["bot"]["enabled"] is True
    # The token gone from the site: verifying again drops the origin and turns the bot off.
    fake_site(monkeypatch, conn, token_ok=False)
    async with asgi_client(create_dashboard_app(gw)) as c:
        r = await c.post(f"/api/me/chatbots/{bot['id']}/verify", headers=h)
        assert r.json()["origins"] == [{"origin": SITE, "ok": False}]
    after = store.get(conn, bot["id"])
    assert after["verified"] == [] and after["enabled"] == 0


async def test_transcripts_owner_and_admin(on):
    gw, conn, ids, keys = on
    bot = store.create(conn, gw.cfg, ids["alice"], NEW)
    other = store.create(conn, gw.cfg, ids["bob"], NEW)
    now = time.time()
    cid = store.start_conversation(conn, bot["id"], SITE + "/a", "h", now - 100)
    store.add_message(conn, cid, "user", "hi", now - 100, "h")
    store.add_message(conn, cid, "assistant", "hello", now - 99, None)
    old = store.start_conversation(conn, bot["id"], SITE + "/", "h", now - 10 * 86400)
    bobs = store.start_conversation(conn, other["id"], SITE + "/", "h", now)
    h = bearer(keys["alice"])
    async with asgi_client(create_dashboard_app(gw)) as c:
        base = f"/api/me/chatbots/{bot['id']}/transcripts"
        r = (await c.get(base, headers=h)).json()
        assert [x["id"] for x in r["conversations"]] == [cid, old]
        assert [x["id"] for x in (await c.get(base + "?days=7", headers=h)).json()["conversations"]] == [cid]
        r = (await c.get(f"{base}/{cid}", headers=h)).json()
        assert [m["text"] for m in r["messages"]] == ["hi", "hello"] and r["conversation"]["page_url"] == SITE + "/a"
        assert (await c.get(f"{base}/{bobs}", headers=h)).status_code == 404   # another bot's conversation
        assert (await c.get(f"{base}/nope", headers=h)).status_code == 404
        for lang, word in (("en", "Anthropic"), ("de", "Anthropic"), ("fa", "Anthropic")):
            t = (await c.get(f"/api/me/chatbots/{bot['id']}/privacy?lang={lang}", headers=h)).json()["text"]
            assert word in t and "Cloudflare" in t and "shop.example.com" in t and "bot.example.com" in t
            assert ("30" in t or "۳۰" in t) and "Claude Code" not in t
        assert (await c.get(f"/api/me/chatbots/{bot['id']}/privacy?lang=xx", headers=h)).status_code == 400
    async with admin_client(gw) as c:
        r = (await c.get(f"/api/admin/users/{ids['alice']}/chatbots")).json()
        assert [b["id"] for b in r["bots"]] == [bot["id"]]
        r = (await c.get(f"/api/admin/chatbots/{bot['id']}/transcripts")).json()
        assert [x["id"] for x in r["conversations"]] == [cid, old]
        assert [m["text"] for m in (await c.get(f"/api/admin/chatbots/{bot['id']}/transcripts/{cid}")).json()["messages"]] == ["hi", "hello"]
        assert (await c.get(f"/api/admin/chatbots/{bot['id']}/transcripts/{bobs}")).status_code == 404
        assert (await c.post(f"/api/admin/chatbots/{other['id']}/enabled", json={"on": False})).status_code == 200
        assert (await c.post(f"/api/admin/chatbots/{other['id']}/delete")).status_code == 200
        assert (await c.post(f"/api/admin/chatbots/{other['id']}/delete")).status_code == 404
    assert store.get(conn, other["id"]) is None
    assert conn.execute("SELECT action FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()[0] == "chatbot_delete"
    async with asgi_client(create_dashboard_app(gw)) as c:
        assert (await c.get(f"/api/admin/chatbots/{bot['id']}/transcripts", headers=h)).status_code == 403


async def test_off_when_disabled(env):  # noqa: F811
    gw, conn, ids, keys = env
    gw.cfg.chatbots.enabled = False
    h = bearer(keys["alice"])
    async with asgi_client(create_dashboard_app(gw)) as c:
        for r in (await c.get("/api/me/chatbots", headers=h), await c.post("/api/me/chatbots", json=NEW, headers=h),
                  await c.post("/api/me/chatbots/1/refresh", headers=h), await c.get("/api/me/chatbots/1/privacy", headers=h)):
            assert r.status_code == 404 and r.json()["error"] == "Chatbots are not enabled on this gateway."
        assert (await c.get("/api/session", headers=h)).json()["chatbots"] == {"enabled": False}
    async with admin_client(gw) as c:
        assert (await c.get(f"/api/admin/users/{ids['alice']}/chatbots")).status_code == 404
        assert (await c.post("/api/admin/chatbots/1/delete")).status_code == 404
