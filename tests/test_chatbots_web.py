"""Site chatbots (design 2026-11-29), Task 10: the dashboard's API for owners and admins."""
import asyncio
import time

import pytest

from claude_proxy import web
from claude_proxy.chatbots import fetch as fetchmod, store
from claude_proxy.chatbots.fetch import FetchError
from claude_proxy.db import add_machine_key
from claude_proxy.web import create_dashboard_app
from tests.conftest import asgi_client
from tests.test_web import admin_client, bearer, env  # noqa: F401  (fixture)

SITE = "https://shop.example.com"
NEW = {"name": "Shop bot", "site_url": SITE + "/", "origins": [SITE]}


def give_pass(conn, uid):
    """A pass account (tickets.is_gated): one ticket row of the user's."""
    conn.execute("INSERT INTO tickets(user_id, user_name, tier, share_pct, length, days, starts_at, ends_at, list_usd, usd, "
                 "currency, rate, amount, granted_at) VALUES(?, 'u', 'lite', 5, 'week', 7, 0, 1, 1, 1, 'EUR', 1, 1, 0)", (uid,))


@pytest.fixture
def on(env):  # noqa: F811
    gw, conn, ids, _ = env
    gw.cfg.chatbots.enabled = True
    gw.cfg.chatbots.public_url = "https://bot.example.com/"   # a trailing slash, dropped in what the API returns
    gw.cfg.tickets.enabled = True
    give_pass(conn, ids["alice"])
    give_pass(conn, ids["bob"])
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
        assert listed["max"] == 3 and listed["public_url"] == "https://bot.example.com" and listed["has_pass"] is True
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
                  await c.post(f"/api/me/chatbots/{bot['id']}/refresh", headers=h),
                  await c.post(f"/api/me/chatbots/{bot['id']}/enabled", json={"on": False}, headers=h),
                  await c.post(f"/api/me/chatbots/{bot['id']}/verify", headers=h)):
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
        assert r.json()["bot"]["last_refusal"] == "unverified" and r.json()["bot"]["last_refusal_at"]
    after = store.get(conn, bot["id"])
    assert after["verified"] == [] and after["enabled"] == 0


async def test_verify_cooldown(on, monkeypatch):
    gw, conn, ids, keys = on
    fake_site(monkeypatch, conn)
    bot = store.create(conn, gw.cfg, ids["alice"], NEW)
    h = bearer(keys["alice"])
    async with asgi_client(create_dashboard_app(gw)) as c:
        url = f"/api/me/chatbots/{bot['id']}/verify"
        assert (await c.post(url, headers=h)).status_code == 200
        r = await c.post(url, headers=h)
        assert r.status_code == 429 and r.json()["error"].startswith("The site was just checked")
        monkeypatch.setattr(web, "VERIFY_COOLDOWN_S", 0)
        assert (await c.post(url, headers=h)).status_code == 200


async def test_no_pass_account_cannot_set_up_bots(on):
    gw, conn, ids, keys = on
    bot = store.create(conn, gw.cfg, ids["alice"], NEW)
    conn.execute("DELETE FROM tickets WHERE user_id=?", (ids["alice"],))
    h = bearer(keys["alice"])
    msg = "Chatbots run on a pass; get a pass to set one up."
    async with asgi_client(create_dashboard_app(gw)) as c:
        base = f"/api/me/chatbots/{bot['id']}"
        for r in (await c.post("/api/me/chatbots", json=NEW, headers=h), await c.post(base, json={"name": "x"}, headers=h),
                  await c.post(base + "/verify", headers=h), await c.post(base + "/refresh", headers=h),
                  await c.post(base + "/enabled", json={"on": True}, headers=h)):
            assert r.status_code == 403 and r.json()["error"] == msg, r.request.url
        listed = await c.get("/api/me/chatbots", headers=h)
        assert listed.status_code == 200 and listed.json()["has_pass"] is False   # the tab explains, not a bare error
        # Turning a bot off never needs a pass either (a former pass holder can still stop theirs).
        conn.execute("UPDATE chatbots SET enabled=1 WHERE id=?", (bot["id"],))
        r = await c.post(base + "/enabled", json={"on": False}, headers=h)
        assert r.status_code == 200 and r.json()["bot"]["enabled"] is False and store.get(conn, bot["id"])["enabled"] == 0
        assert (await c.post(base + "/delete", headers=h)).status_code == 200   # removing one never needs a pass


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
        assert (await c.get(base + "?days=0", headers=h)).json()["days"] == 1
        r = (await c.get(base + "?days=999", headers=h)).json()
        assert r["days"] == 30 and len(r["conversations"]) == 2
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
        conn.execute("UPDATE chatbots SET enabled=1 WHERE id=?", (other["id"],))
        r = await c.post(f"/api/admin/chatbots/{other['id']}/enabled", json={"on": True})
        assert r.status_code == 400 and r.json()["error"] == "Admins can only turn a bot off."
        r = await c.post(f"/api/admin/chatbots/{other['id']}/enabled", json={"on": False})
        assert r.status_code == 200 and r.json()["bot"]["enabled"] is False and store.get(conn, other["id"])["enabled"] == 0
        a = conn.execute("SELECT actor_user_id, action FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
        assert (a["actor_user_id"], a["action"]) == (ids["admin"], "chatbot_off")
        assert (await c.post(f"/api/admin/chatbots/{other['id']}/delete")).status_code == 200
        assert (await c.post(f"/api/admin/chatbots/{other['id']}/delete")).status_code == 404
    assert store.get(conn, other["id"]) is None
    a = conn.execute("SELECT actor_user_id, action FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    assert (a["actor_user_id"], a["action"]) == (ids["admin"], "chatbot_delete")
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


def test_store_errors_read_in_persian(tmp_path):
    """Every message chatbots.store raises reaches a Persian dashboard translated (exact or by pattern)."""
    from tests.test_i18n import node
    msgs = [f"{w} {m}" for w in ("The site address", "An allowed origin")
            for m in ("is not a valid https address.", "must be an https address with a host.",
                      "must be just https://host, without a path.", "must be a domain name, not an IP address.")]
    msgs += ["Name the bot in 1-64 characters.", "Allow 1-5 site origins.", "Instructions may be at most 2000 characters.",
             "The greeting may be at most 300 characters.", "The color must look like #1a2b3c.",
             "The model must be a Claude model (claude-...), not a route.", "The pass share must be a number from 5 to 100.",
             "The pass share must be from 5 to 100 percent.", "The daily message cap must be a whole number from 1 to 10000.",
             "The daily message cap must be from 1 to 10000.", "Unknown time zone.", "You have 3 bots already; delete one first.",
             "Verify every allowed origin first: https://a.example, https://b.example.",
             "The site has not been read yet; wait for a crawl to finish.", "No such bot."]
    import json as _json
    out = node(tmp_path, "fa", f"this.out = {_json.dumps(msgs)}.map(errMsg);")
    assert [m for m, fa in zip(msgs, out) if fa == m] == []
    assert "Claude Code" not in " ".join(out)


async def test_dashboard_may_frame_the_panel_only_when_on(env):  # noqa: F811
    """The Try it panel (4.8): the dashboard's frame-src names the bot host while chatbots are on, and nothing else new."""
    gw, conn, ids, keys = env
    csp = lambda r: dict(d.strip().split(" ", 1) for d in r.headers["content-security-policy"].split(";"))
    async with asgi_client(create_dashboard_app(gw)) as c:
        assert csp(await c.get("/"))["frame-src"] == "'none'"
    gw.cfg.chatbots.enabled = True
    gw.cfg.chatbots.public_url = "https://bot.example.com/"
    async with asgi_client(create_dashboard_app(gw)) as c:
        got = csp(await c.get("/"))
    assert got["frame-src"] == "https://bot.example.com" and "bot.example.com" not in got["connect-src"] + got["script-src"]


def test_every_page_error_has_a_label():
    """CB_FETCH names every reason a crawled page can fail with: fetch's, "error" (anything else) and "parse"."""
    import re
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent / "src" / "claude_proxy"
    reasons = set(re.findall(r'FetchError\("(\w+)"', (src / "chatbots" / "fetch.py").read_text())) | {"error", "parse"}
    js = (src / "static" / "app.js").read_text()
    block = js[js.index("const CB_FETCH = {"):]
    block = block[:block.index("};")]
    assert reasons - set(re.findall(r"(\w+): t\(", block)) == set()


def test_crawl_watch_retries_a_failed_poll(tmp_path):
    """A failed poll is tried again, at most 5 times in a row, instead of leaving the page stale."""
    from tests.test_tickets_web import _app_fn
    stubs = """
    var n = 0, CB = {}, S = { tab: "chatbots" }, location = { hash: "#chatbots/7" };
    var setTimeout = (f) => { n++; if (n < 50) f(); }, clearTimeout = () => {};
    var api = () => { throw new Error("down"); };
    """
    assert _app_fn(tmp_path, ["cbWatch"], stubs + "cbWatch({}, 7); var out = n;") == 6
