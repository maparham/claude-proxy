"""Site chatbots (design 2026-11-29), Task 6: app.serve, the request path after authentication, serves a bot through the
same gate, in-flight registries and request rows as a pass app key."""
import json

import pytest

from claude_proxy import app as appm
from claude_proxy import passkeys
from claude_proxy.app import inflight_of, internal_request, serve
from claude_proxy.auth import authenticate
from claude_proxy.chatbots import store
from tests.conftest import sse_response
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
