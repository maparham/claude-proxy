"""Site chatbots (design 2026-11-29). Task 6: app.serve, the request path after authentication, serves a bot through the
same gate, in-flight registries and request rows as a pass app key. Task 8: the public chat app on bot.rahkar.pro."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from claude_proxy import app as appm
from claude_proxy import passkeys
from claude_proxy.app import inflight_of, internal_request, serve
from claude_proxy.auth import authenticate
from claude_proxy import db as dbm
from claude_proxy.chatbots import gate, public, store
from claude_proxy.forwarder import CLAUDE_CODE_IDENTITY
from tests.conftest import asgi_client, sse_response
from tests.test_pass_keys_proxy import MSG, last, penv  # noqa: F401  (penv is a fixture)
from tests.test_tickets_web import env  # noqa: F401  (penv's fixture)

SITE = {"name": "Blog", "site_url": "https://example.com"}
REGS = ("inflight", "pass_inflight", "pass_metered_inflight", "bot_inflight")
BODY = json.dumps({**MSG, "stream": True}).encode()


@pytest.fixture
def bot_env(penv, anthropic, monkeypatch):
    gw, conn, cfg, ids, keys, t, kid, h = penv
    bot = store.create(conn, cfg, ids["alice"], SITE)
    located = []

    async def locate(gw, ip):
        located.append(ip)

    monkeypatch.setattr(appm.geo, "locate", locate)
    anthropic.queue.append(lambda req: sse_response(model="claude-sonnet-5", input_tokens=100, output_tokens=40))
    return gw, conn, t, ids["alice"], bot, store.principal(conn, bot), located


def counts(gw, uid):
    return {r: inflight_of(gw, r).get(uid) for r in REGS}


ZERO = dict.fromkeys(REGS, 0)


def contents_rows(conn):
    return conn.execute("SELECT COUNT(*) FROM request_contents").fetchone()[0]


async def test_serve_bot_request_records_on_pass(bot_env):
    gw, conn, t, uid, bot, user, located = bot_env
    r = await serve(gw, internal_request(BODY), "/v1/messages", user)
    assert r.status_code == 200 and "text/event-stream" in r.headers["content-type"]
    raw = b"".join([c async for c in r.body_iterator])
    assert b"message_stop" in raw
    row = last(conn)
    assert (row["pass_key_id"], row["api_key_id"], row["ticket_id"], row["ip"], row["rejected_by"], row["complete"]) == (
        bot["pass_key_id"], None, t["id"], None, None, 1)
    assert row["output_tokens"] == 40 and row["user_id"] == uid
    assert contents_rows(conn) == 0 and located == []
    assert counts(gw, uid) == ZERO


async def test_serve_bot_uses_bot_registry(bot_env):
    gw, conn, t, uid, bot, user, located = bot_env
    r = await serve(gw, internal_request(BODY), "/v1/messages", user)
    it = r.body_iterator
    await it.__anext__()
    # Metered, so in the shared registry (the user's max_inflight); never in the apps' ones.
    assert counts(gw, uid) == {"inflight": 1, "pass_inflight": 0, "pass_metered_inflight": 0, "bot_inflight": 1}
    async for _ in it:
        pass
    assert counts(gw, uid) == ZERO


async def test_serve_bot_inflight_cap(bot_env, anthropic):
    gw, conn, t, uid, bot, user, located = bot_env
    reg = inflight_of(gw, "bot_inflight")
    for _ in range(passkeys.BOT_MAX_INFLIGHT):
        reg.acquire(uid)
    r = await serve(gw, internal_request(BODY), "/v1/messages", user)
    assert r.status_code == 429 and last(conn)["rejected_by"] == passkeys.REJECT_BOT_INFLIGHT
    assert anthropic.calls == [] and reg.get(uid) == passkeys.BOT_MAX_INFLIGHT
    assert counts(gw, uid) == {**ZERO, "bot_inflight": passkeys.BOT_MAX_INFLIGHT}


async def test_disconnect_frees_slots(bot_env):
    gw, conn, t, uid, bot, user, located = bot_env
    r = await serve(gw, internal_request(BODY), "/v1/messages", user)
    it = r.body_iterator
    await it.__anext__()
    await it.aclose()
    row = last(conn)
    assert row["complete"] == 0 and row["pass_key_id"] == bot["pass_key_id"] and row["ticket_id"] == t["id"]
    assert counts(gw, uid) == ZERO


async def test_serve_pass_key_options(penv, anthropic):
    """keep_contents=False keeps no contents for a pass app key; client_ip replaces the request's address."""
    gw, conn, cfg, ids, keys, t, kid, h = penv
    user = await gw.db.run(authenticate, h)
    r = await serve(gw, internal_request(json.dumps(MSG).encode()), "/v1/messages", user, keep_contents=False,
                    client_ip="203.0.113.9")
    assert r.status_code == 200
    _ = [c async for c in r.body_iterator]
    row = last(conn)
    assert (row["pass_key_id"], row["ip"]) == (kid, "203.0.113.9") and contents_rows(conn) == 0
    r = await serve(gw, internal_request(json.dumps(MSG).encode()), "/v1/messages", user)
    _ = [c async for c in r.body_iterator]
    assert last(conn)["ip"] is None and contents_rows(conn) == 1   # the default: the request's (none) and contents kept


def test_internal_request():
    req = internal_request(b"{}", {"x-a": "1"})
    assert (req.method, req.url.path, req.client) == ("POST", "/v1/messages", None)
    assert req.headers["content-type"] == "application/json" and req.headers["anthropic-version"] == "2023-06-01"
    assert req.headers["x-a"] == "1"


# ---- Task 8: the chat app ----

REPLY = "See https://example.com/a for more."
PAGES = [("https://example.com/a", "About", "We make good things."), ("https://example.com/b", "Shop", "Buy them here.")]


def ready_bot(conn, cfg, uid, name="Blog", site="https://example.com"):
    """A bot that is on: its origins verified and a crawl with pages active."""
    bot = store.create(conn, cfg, uid, {"name": name, "site_url": site, "greeting": "Hi there", "color": "#123abc",
                                        "model": "claude-sonnet-5"})
    crawl = conn.execute("INSERT INTO chatbot_crawls(bot_id, started_at, status) VALUES(?,1,'ok')", (bot["id"],)).lastrowid
    for url, title, text in PAGES:
        conn.execute("INSERT INTO chatbot_pages(crawl_id, url, title, lang, text, tokens) VALUES(?,?,?,?,?,5)",
                     (crawl, url.replace("https://example.com", site), title, "en", text))
    conn.execute("UPDATE chatbots SET active_crawl_id=?, verified_json=origins_json WHERE id=?", (crawl, bot["id"]))
    return store.set_enabled(conn, bot["id"], uid, True)


@pytest.fixture
def chat_env(penv, anthropic, monkeypatch):
    gw, conn, cfg, ids, keys, t, kid, h = penv
    cfg.listener.dashboard_url = "https://dash.example.org/"
    cfg.chatbots.public_url = "https://bot.example.org"
    cfg.tickets.turnstile_site_key = "site-key"
    monkeypatch.setenv("TURNSTILE_SECRET", "ts-secret")
    verified = []

    async def verify(secret, token, ip, action=None):
        verified.append((secret, token, ip, action))
        return token == "ok"

    monkeypatch.setattr(public.turnstile, "verify", verify)
    anthropic.default = lambda req: sse_response(model="claude-sonnet-5", text=REPLY)
    bot = ready_bot(conn, cfg, ids["alice"])
    return SimpleNamespace(gw=gw, conn=conn, cfg=cfg, ids=ids, t=t, bot=bot, up=anthropic, verified=verified,
                           app=public.create_chat_app(gw))


def events(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        out.append((lines["event"], json.loads(lines["data"])))
    return out


async def start(c, bot, ip="198.51.100.7", page="https://example.com/a"):
    r = await c.post(f"/w/{bot['public_id']}/start", json={"turnstile_token": "ok", "page_url": page},
                     headers={"cf-connecting-ip": ip} if ip else {})
    assert r.status_code == 200, r.text
    return r.json()["conversation_token"]


async def say(c, bot, token, message="What do you make?", ip="198.51.100.7", lang=None):
    body = {"conversation_token": token, "message": message} | ({"lang": lang} if lang else {})
    r = await c.post(f"/w/{bot['public_id']}/chat", json=body, headers={"cf-connecting-ip": ip} if ip else {})
    if r.status_code != 200:
        return r.status_code, r.json()
    assert r.headers["content-type"].startswith("text/event-stream")
    return 200, events(r.text)


def messages(conn, bot_id):
    return [dict(r) for r in conn.execute(
        "SELECT m.role, m.text, m.cut, m.ip_hash FROM chatbot_messages m JOIN chatbot_conversations c ON c.id=m.conversation_id "
        "WHERE c.bot_id=? ORDER BY m.id", (bot_id,))]


def refusal(conn, bot_id):
    return store.get(conn, bot_id)["last_refusal"]


async def test_loader_and_panel(chat_env):
    e = chat_env
    pid = e.bot["public_id"]
    async with asgi_client(e.app) as c:
        r = await c.get(f"/w/{pid}.js")
        assert r.status_code == 200 and "javascript" in r.headers["content-type"]
        assert r.headers["cache-control"] == "public, max-age=300"
        assert "/*BOT*/" not in r.text
        assert json.dumps({"id": pid, "panel": f"https://bot.example.org/w/{pid}/panel"}) in r.text
        r = await c.get(f"/w/{pid}/panel?lang=de")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
        csp = r.headers["content-security-policy"]
        assert csp.startswith("frame-ancestors https://example.com https://www.example.com https://dash.example.org; ")
        assert "script-src 'self' https://challenges.cloudflare.com;" in csp and "connect-src 'self'" in csp
        raw = r.text.split('<script type="application/json" id="cfg">', 1)[1].split("</script>", 1)[0]
        cfg = json.loads(raw)
        assert cfg == {"id": pid, "name": "Blog", "greeting": "Hi there", "color": "#123abc", "lang": "de",
                       "page_urls": ["https://example.com/a", "https://example.com/b"], "site_key": "site-key",
                       "off": False}
        assert (await c.get(f"/w/{pid}/panel?lang=xx")).text.count('"lang": "en"') == 1
        for name, kind in (("panel.js", "javascript"), ("panel.css", "text/css")):
            r = await c.get(f"/w/static/{name}")
            assert r.status_code == 200 and kind in r.headers["content-type"]
        assert (await c.get("/w/static/loader.js")).status_code == 404
        assert (await c.get("/w/static/panel.html")).status_code == 404
        assert (await c.get("/w/cb_nope.js")).status_code == 404
        assert (await c.get("/w/cb_nope/panel")).status_code == 404
        assert cfg["off"] is False
        # An off bot keeps its loader and panel: the panel shows the unavailable line, /start refuses.
        store.set_enabled(e.conn, e.bot["id"], e.ids["alice"], False)
        assert (await c.get(f"/w/{pid}.js")).status_code == 200
        r = await c.get(f"/w/{pid}/panel")
        assert r.status_code == 200 and '"off": true' in r.text
        r = await c.post(f"/w/{pid}/start", json={"turnstile_token": "ok", "page_url": "https://example.com/a"})
        assert r.status_code == 409 and r.json()["event"] == "unavailable"
        assert e.verified == [] and e.conn.execute("SELECT COUNT(*) FROM chatbot_conversations").fetchone()[0] == 0


async def test_panel_escapes_its_config(chat_env):
    e = chat_env
    store.update(e.conn, e.cfg, e.bot["id"], e.ids["alice"], {"greeting": "</script><script>alert(1)</script>"})
    async with asgi_client(e.app) as c:
        r = await c.get(f"/w/{e.bot['public_id']}/panel")
    assert "<script>alert(1)" not in r.text and "</script><script>" not in r.text
    raw = r.text.split('<script type="application/json" id="cfg">', 1)[1].split("</script>", 1)[0]
    assert json.loads(raw)["greeting"] == "</script><script>alert(1)</script>"


async def test_start_needs_turnstile(chat_env, monkeypatch):
    e = chat_env
    url = f"/w/{e.bot['public_id']}/start"
    async with asgi_client(e.app) as c:
        r = await c.post(url, json={"turnstile_token": "bad", "page_url": "https://example.com/a"},
                         headers={"cf-connecting-ip": "198.51.100.7"})
        assert r.status_code == 403
        assert e.verified == [("ts-secret", "bad", "198.51.100.7", "chatbot")]
        assert e.conn.execute("SELECT COUNT(*) FROM chatbot_conversations").fetchone()[0] == 0
        await start(c, e.bot)
        [conv] = e.conn.execute("SELECT * FROM chatbot_conversations").fetchall()
        assert conv["bot_id"] == e.bot["id"] and conv["page_url"] == "https://example.com/a" and len(conv["id"]) == 32
        assert "198.51.100.7" not in conv["ip_hash"]
        # The page is kept only when it is on a verified origin of the bot.
        for page, kept in (("https://www.example.com/b?x=1", "https://www.example.com/b?x=1"),
                           ("https://evil.example.net/a", ""), ("javascript:alert(1)", ""), (None, "")):
            await start(c, e.bot, page=page)
            assert e.conn.execute("SELECT page_url FROM chatbot_conversations ORDER BY rowid DESC LIMIT 1").fetchone()[0] == kept
        assert (await c.post(url, json={"page_url": "x"})).status_code == 400   # no token at all
        assert (await c.post(url, content=b"not json")).status_code == 400
        assert (await c.post("/w/cb_nope/start", json={"turnstile_token": "ok"})).status_code == 404

        async def down(secret, token, ip, action=None):
            raise public.turnstile.TurnstileUnavailable("down")

        monkeypatch.setattr(public.turnstile, "verify", down)
        assert (await c.post(url, json={"turnstile_token": "ok"})).status_code == 503
        monkeypatch.delenv("TURNSTILE_SECRET")
        assert (await c.post(url, json={"turnstile_token": "ok"})).status_code == 503


async def test_chatbots_site_key_wins_and_is_enough(chat_env):
    e = chat_env
    e.cfg.chatbots.turnstile_site_key = "bot-key"
    e.cfg.tickets.turnstile_site_key = ""
    async with asgi_client(e.app) as c:
        r = await c.get(f"/w/{e.bot['public_id']}/panel")
        assert '"site_key": "bot-key"' in r.text
        await start(c, e.bot)
        e.cfg.chatbots.turnstile_site_key = ""
        r = await c.post(f"/w/{e.bot['public_id']}/start", json={"turnstile_token": "ok"})
        assert r.status_code == 503


async def test_chat_streams_and_saves(chat_env):
    e = chat_env
    async with asgi_client(e.app) as c:
        token = await start(c, e.bot)
        status, evs = await say(c, e.bot, token)
        assert status == 200
        assert evs[-1] == ("done", {"cut": False})
        assert all(k == "delta" for k, _ in evs[:-1]) and "".join(d["t"] for _, d in evs[:-1]) == REPLY
        rows = messages(e.conn, e.bot["id"])
        assert [(m["role"], m["text"], m["cut"]) for m in rows] == [("user", "What do you make?", 0), ("assistant", REPLY, 0)]
        assert rows[0]["ip_hash"] and "198.51.100.7" not in rows[0]["ip_hash"]
        row = last(e.conn)
        assert (row["pass_key_id"], row["api_key_id"], row["ticket_id"], row["ip"], row["rejected_by"], row["complete"]) == (
            e.bot["pass_key_id"], None, e.t["id"], None, None, 1)
        assert contents_rows(e.conn) == 0
        # The second message goes with the history, the new message once and last.
        status, evs = await say(c, e.bot, token, "And the shop?")
        assert status == 200 and evs[-1] == ("done", {"cut": False})
    sent = e.up.calls[-1]["json"]["messages"]
    assert [(m["role"], m["content"][0]["text"]) for m in sent] == [
        ("user", "What do you make?"), ("assistant", REPLY), ("user", "And the shop?")]
    assert len(messages(e.conn, e.bot["id"])) == 4
    assert counts(e.gw, e.ids["alice"]) == ZERO


async def test_forged_or_expired_token(chat_env):
    e = chat_env
    other = ready_bot(e.conn, e.cfg, e.ids["alice"], name="Shop", site="https://shop.example.com")
    async with asgi_client(e.app) as c:
        token = await start(c, e.bot)
        theirs = await start(c, other, page="https://shop.example.com/")
        body, sig = token.rsplit(".", 1)
        tampered = body + "." + ("0" if sig[0] != "0" else "1") + sig[1:]
        bot_id, cid, exp = public._b64d(body).split("|")
        secret = await e.gw.db.run(gate.secret)
        token_key, ip_key = public.derive_keys(secret)
        assert token_key != ip_key and secret not in (token_key, ip_key)
        assert public.read_token(token_key, token, time.time()) == (e.bot["id"], cid)
        assert public.read_token(secret, token, time.time()) is None   # signed with the derived key, not the root one
        expired = public.make_token(token_key, int(bot_id), cid, int(time.time()) - 1)
        moved = public.make_token(token_key, other["id"], cid, int(exp))   # a validly signed token naming another bot
        for bad in (tampered, theirs, expired, "garbage", "", body + "." + sig[:-2], body + "." + "é" * 64, "é." + sig):
            assert (await say(c, e.bot, bad))[0] == 400, bad
        assert (await say(c, other, moved))[0] == 400   # the conversation is not that bot's
        assert (await say(c, e.bot, token))[0] == 200
    assert e.up.calls and len(e.up.calls) == 1


async def test_message_too_long(chat_env):
    e = chat_env
    async with asgi_client(e.app) as c:
        token = await start(c, e.bot)
        assert (await say(c, e.bot, token, "x" * 1001))[0] == 400
        assert (await say(c, e.bot, token, "   "))[0] == 400
        assert (await say(c, e.bot, token, "x" * 1000))[0] == 200
    assert e.up.calls and len(e.up.calls) == 1


async def test_no_pass_unavailable_and_noted(chat_env):
    e = chat_env
    bob, _ = dbm.create_user(e.conn, "bob")
    bot = ready_bot(e.conn, e.cfg, bob)
    async with asgi_client(e.app) as c:
        token = await start(c, bot)
        assert await say(c, bot, token, lang="fa") == (200, [("unavailable", {"lang": "fa"})])
    assert refusal(e.conn, bot["id"]) == passkeys.NO_PASS and store.get(e.conn, bot["id"])["last_refusal_at"]
    assert e.up.calls == [] and counts(e.gw, bob) == ZERO


async def test_off_bot_unavailable(chat_env):
    e = chat_env
    async with asgi_client(e.app) as c:
        token = await start(c, e.bot)
        store.set_enabled(e.conn, e.bot["id"], e.ids["alice"], False)
        assert await say(c, e.bot, token) == (200, [("unavailable", {"lang": "en"})])
    assert refusal(e.conn, e.bot["id"]) == "off" and messages(e.conn, e.bot["id"]) == []


async def test_busy_when_bot_inflight_full(chat_env):
    e = chat_env
    user = store.principal(e.conn, e.bot)
    body = json.dumps({**MSG, "stream": True}).encode()
    open_ = []
    for _ in range(passkeys.BOT_MAX_INFLIGHT):
        r = await serve(e.gw, internal_request(body), "/v1/messages", user, keep_contents=False, client_ip=None)
        await r.body_iterator.__anext__()
        open_.append(r.body_iterator)
    async with asgi_client(e.app) as c:
        token = await start(c, e.bot)
        assert await say(c, e.bot, token, lang="de") == (200, [("busy", {"lang": "de"})])
    assert refusal(e.conn, e.bot["id"]) == passkeys.REJECT_BOT_INFLIGHT
    for it in open_:
        await it.aclose()
    assert counts(e.gw, e.ids["alice"]) == ZERO


async def test_daily_cap(chat_env):
    e = chat_env
    store.update(e.conn, e.cfg, e.bot["id"], e.ids["alice"], {"daily_cap": 1})
    async with asgi_client(e.app) as c:
        token = await start(c, e.bot)
        assert (await say(c, e.bot, token))[1][-1] == ("done", {"cut": False})
        assert await say(c, e.bot, token) == (200, [("unavailable", {"lang": "en"})])
    assert refusal(e.conn, e.bot["id"]) == "daily"
    assert [m["role"] for m in messages(e.conn, e.bot["id"])] == ["user", "assistant"]   # a refused message is not saved


async def test_cut_reply_saved(chat_env):
    e = chat_env
    e.up.queue.append(lambda req: sse_response(model="claude-sonnet-5", text=REPLY, stop=False))
    async with asgi_client(e.app) as c:
        token = await start(c, e.bot)
        status, evs = await say(c, e.bot, token)
        assert evs[-1] == ("done", {"cut": True}) and "".join(d["t"] for _, d in evs[:-1]) == REPLY
        assert messages(e.conn, e.bot["id"])[-1] == {**messages(e.conn, e.bot["id"])[-1], "role": "assistant",
                                                     "text": REPLY, "cut": 1}
        await say(c, e.bot, token, "Go on")
    sent = e.up.calls[-1]["json"]["messages"]
    assert sent[1]["content"][0]["text"] == REPLY + " (reply cut off)"


async def test_upstream_error_before_text_unavailable(chat_env):
    e = chat_env
    e.up.queue.append(lambda req: appm.JSONResponse({"type": "error", "error": {"type": "api_error", "message": "x"}},
                                                    status_code=500))
    async with asgi_client(e.app) as c:
        token = await start(c, e.bot)
        assert await say(c, e.bot, token) == (200, [("unavailable", {"lang": "en"})])
    assert refusal(e.conn, e.bot["id"]) == "upstream_500"
    assert counts(e.gw, e.ids["alice"]) == ZERO and last(e.conn)["status"] == 500


async def test_translate():
    def chunks(*evs):
        async def it():
            for name, data in evs:
                raw = f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()
                yield raw[:5]
                yield raw[5:]
        return it()

    delta = ("content_block_delta", {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hi"}})
    other = ("content_block_delta", {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": "{"}})
    stop = ("message_stop", {"type": "message_stop"})
    error = ("error", {"type": "error", "error": {"type": "overloaded_error"}})
    assert [x async for x in public.translate(chunks(delta, other, delta, stop))] == [
        ("delta", {"t": "Hi"}), ("delta", {"t": "Hi"}), ("done", {"cut": False})]
    assert [x async for x in public.translate(chunks(delta, error, delta, stop))] == [("delta", {"t": "Hi"}), ("done", {"cut": True})]
    assert [x async for x in public.translate(chunks(delta))] == [("delta", {"t": "Hi"}), ("done", {"cut": True})]
    odd = ("content_block_delta", {"type": "content_block_delta", "delta": "Hi"})   # not a dict: skipped, never raised
    assert [x async for x in public.translate(chunks(odd, delta, stop))] == [("delta", {"t": "Hi"}), ("done", {"cut": False})]


async def test_cf_connecting_ip_used(chat_env):
    e = chat_env
    async with asgi_client(e.app) as c:
        a = await start(c, e.bot, ip="2001:db8:1:2::1")
        b = await start(c, e.bot, ip="2001:db8:1:2::99")
        for token, ip in ((a, "2001:db8:1:2::1"), (b, "2001:db8:1:2::99")):
            for _ in range(gate.VISITOR_PER_MINUTE // 2):
                assert (await say(c, e.bot, token, ip=ip))[1][-1] == ("done", {"cut": False})
        # Each conversation sent 3; the /64 sent 6.
        assert await say(c, e.bot, b, ip="2001:db8:1:2::5", lang="de") == (200, [("limit", {"lang": "de"})])
        assert refusal(e.conn, e.bot["id"]) == "minute"
        assert (await say(c, e.bot, b, ip="2001:db8:9:9::5"))[1][-1] == ("done", {"cut": False})   # another /64


async def test_other_paths_404(chat_env):
    e = chat_env
    async with asgi_client(e.app) as c:
        for method, path in (("POST", "/v1/messages"), ("GET", "/v1/messages"), ("GET", "/health"), ("GET", "/dashboard"),
                             ("GET", "/"), ("GET", f"/w/{e.bot['public_id']}/chat"), ("GET", "/docs"),
                             ("GET", "/openapi.json"), ("GET", "/w/static/../app.py")):
            assert (await c.request(method, path)).status_code == 404, path


async def test_reply_never_claims_claude_code(chat_env):
    e = chat_env
    async with asgi_client(e.app) as c:
        await say(c, e.bot, await start(c, e.bot))
    sent = e.up.calls[-1]["json"]
    assert sent["system"][0]["text"] == CLAUDE_CODE_IDENTITY
    assert sent["system"][1]["text"].startswith("You are Blog, the assistant of the website https://example.com.")
    assert "Never call yourself Claude Code or Claude" in sent["system"][1]["text"]
    assert sent["model"] == "claude-sonnet-5" and sent["max_tokens"] == 800


async def call_chat(app, path, body, fail_on):
    """POST to the app as a server would, the visitor gone at the `fail_on`-th message the app sends (0: the response
    start): the server's send raises, as uvicorn's does (ASGI 2.4)."""
    sent, got = [], False

    async def receive():
        nonlocal got
        if got:
            await asyncio.sleep(3600)
        got = True
        return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

    async def send(msg):
        if len(sent) == fail_on:
            raise OSError("gone")
        sent.append(msg)

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
             "headers": [(b"content-type", b"application/json"), (b"host", b"bot.test")], "client": ("192.0.2.1", 1),
             "server": ("bot.test", 80)}
    with pytest.raises(Exception):
        await app(scope, receive, send)
    return sent


@pytest.mark.parametrize("fail_on,text", [(2, REPLY[:8]), (0, "")])
async def test_disconnect_saves_cut_and_frees(chat_env, fail_on, text):
    """Gone after the first delta (2: the start and one delta went out), or before the response even started (0)."""
    e = chat_env
    async with asgi_client(e.app) as c:
        token = await start(c, e.bot)
    sent = await call_chat(e.app, f"/w/{e.bot['public_id']}/chat", {"conversation_token": token, "message": "Hi"}, fail_on)
    if fail_on:
        assert sent[1]["body"].startswith(b"event: delta")
    rows = messages(e.conn, e.bot["id"])
    assert [(m["role"], m["text"], m["cut"]) for m in rows] == [("user", "Hi", 0), ("assistant", text, 1)]
    assert counts(e.gw, e.ids["alice"]) == ZERO
    assert last(e.conn)["complete"] == 0 and last(e.conn)["pass_key_id"] == e.bot["pass_key_id"]


def test_chat_listener_keeps_no_addresses(cfg):
    from claude_proxy.cli import chat_config
    cfg.chatbots.port = 18082
    c = chat_config(cfg, object())
    assert (c.access_log, c.proxy_headers, c.port, c.host) == (False, False, 18082, cfg.listener.host)


async def test_bot_deleted_mid_reply(chat_env, caplog):
    """The owner deletes the bot while a reply streams: its conversation is gone, the reply is not saved, nothing raises."""
    e = chat_env
    caplog.set_level("INFO", logger="claude_proxy")

    def reply_after_delete(req):
        assert store.delete(e.conn, e.bot["id"], e.ids["alice"])
        return sse_response(model="claude-sonnet-5", text=REPLY)

    e.up.queue.append(reply_after_delete)
    async with asgi_client(e.app) as c:
        token = await start(c, e.bot)
        status, evs = await say(c, e.bot, token)
    assert status == 200 and evs[-1] == ("done", {"cut": False})
    assert e.conn.execute("SELECT COUNT(*) FROM chatbot_messages").fetchone()[0] == 0
    assert "deleted" in caplog.text
