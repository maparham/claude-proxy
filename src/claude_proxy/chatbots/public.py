"""Site chatbots (design 2026-11-29, 4.5-4.6 and 6): the public chat app on bot.rahkar.pro. It serves only /w/...: the
loader a site embeds, the panel the loader frames, a Turnstile-checked conversation token, and replies streamed from
the owner's pass through app.serve, the gate every pass app key request goes through. Everything else is 404."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import pathlib
import re
import time
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse

from .. import passkeys, turnstile
from ..app import REJECTED_BY_HEADER, internal_request, read_body, serve
from . import crawl, gate, prompt, store

STATIC = pathlib.Path(__file__).resolve().parent / "static"
BOT_SLOT = "/*BOT*/null"   # in loader.js: replaced by {"id", "panel"}
CFG_SLOT = "/*CFG*/"       # in panel.html, inside <script type="application/json" id="cfg">
ASSETS = {"panel.js": "text/javascript; charset=utf-8", "panel.css": "text/css; charset=utf-8"}
LANGS = ("en", "de", "fa")
MAX_MESSAGE = 1000
MAX_BODY = 16 * 1024
TOKEN_TTL = 24 * 3600
_CID = re.compile(r"^[0-9a-f]{32}$")
_SIG = re.compile(r"^[0-9a-f]{64}$")
BUSY = (passkeys.REJECT_BOT_INFLIGHT, passkeys.REJECT_BOT_RPM)
CSP = ("frame-ancestors {ancestors}; default-src 'self'; script-src 'self' https://challenges.cloudflare.com; "
       "frame-src https://challenges.cloudflare.com; style-src 'self'; connect-src 'self'")


def _b64e(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).rstrip(b"=").decode()


def _b64d(s: str) -> str:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


def _sign(secret: bytes, payload: str) -> str:
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()


def make_token(secret: bytes, bot_id: int, conversation_id: str, expires_at: int) -> str:
    payload = f"{bot_id}|{conversation_id}|{expires_at}"
    return _b64e(payload) + "." + _sign(secret, payload)


def read_token(secret: bytes, token, now: float) -> tuple[int, str] | None:
    """(bot id, conversation id) of a token this gateway signed and that has not expired, else None."""
    if not isinstance(token, str) or token.count(".") != 1:
        return None
    body, sig = token.split(".")
    if not _SIG.match(sig):   # compare_digest takes ASCII strings only
        return None
    try:
        payload = _b64d(body)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    if not hmac.compare_digest(_sign(secret, payload), sig):
        return None
    parts = payload.split("|")
    if len(parts) != 3 or not parts[0].isdigit() or not parts[2].isdigit() or not _CID.match(parts[1]):
        return None
    if int(parts[2]) <= now:
        return None
    return int(parts[0]), parts[1]


async def translate(body_iter) -> AsyncIterator[tuple[str, dict]]:
    """Anthropic's SSE bytes as the panel's events: ("delta", {"t"}) per text delta, then ("done", {"cut"}). An `error`
    event, or a stream that ends without `message_stop`, is a cut reply. Stops reading at an error; after
    `message_stop`, reads the stream to its end, so serve records the request as complete."""
    buf = b""
    stopped = False
    async for chunk in body_iter:
        if stopped:
            continue
        buf = (buf + chunk).replace(b"\r\n", b"\n")
        while (i := buf.find(b"\n\n")) >= 0:
            block, buf = buf[:i], buf[i + 2:]
            name, data = None, None
            for line in block.decode("utf-8", "replace").split("\n"):
                if line.startswith("event:"):
                    name = line[6:].strip()
                elif line.startswith("data:"):
                    try:
                        data = json.loads(line[5:])
                    except ValueError:
                        data = None
            kind = data.get("type") if isinstance(data, dict) else name
            if kind == "error" or name == "error":
                yield "done", {"cut": True}
                return
            if kind == "message_stop":
                stopped = True
                break
            if kind == "content_block_delta":
                delta = data.get("delta") or {}
                if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str) and delta["text"]:
                    yield "delta", {"t": delta["text"]}
    yield "done", {"cut": not stopped}


def _sse(name: str, data: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def _event(name: str, lang: str) -> Response:
    return Response(_sse(name, {"lang": lang}), media_type="text/event-stream", headers={"cache-control": "no-store"})


def _error(status: int, msg: str) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=status)


def _lang(v) -> str:
    return v if v in LANGS else "en"


def _client_ip(request: Request) -> str:
    # This app is reached only through cloudflared's bot.rahkar.pro ingress on its own port (design 6), so the
    # visitor's address is Cloudflare's header; without it (a direct local call), the connection's.
    ip = (request.headers.get("cf-connecting-ip") or "").strip()[:64]
    return ip or (request.client.host if request.client else "") or "unknown"


def _origin(url: str) -> str | None:
    p = urlsplit(url or "")
    return f"{p.scheme}://{p.netloc}" if p.scheme in ("http", "https") and p.netloc else None


async def _drain(r: Response) -> None:
    """Read a refused reply to its end, so serve's relay records it and gives its slots back."""
    it = getattr(r, "body_iterator", None)
    if it is not None:
        try:
            async for _ in it:
                pass
        finally:
            await it.aclose()


def _admit(conn, cfg, public_id: str, bot_id: int, cid: str, message: str, ip: str, secret: bytes, now: float):
    """One visitor message past its token: ("bad",) when the token's bot or conversation is not this bot's; ("refuse",
    event) after noting the reason; else ("go", principal, body) with the user message saved."""
    bot = store.by_public_id(conn, public_id)
    if bot is None or bot["id"] != bot_id or conn.execute(
            "SELECT 1 FROM chatbot_conversations WHERE id=? AND bot_id=?", (cid, bot_id)).fetchone() is None:
        return ("bad",)
    ip_h = gate.ip_hash(secret, ip, now)

    def refuse(event: str, reason: str):
        store.note_refusal(conn, bot_id, reason, now)
        return ("refuse", event)

    if not bot["enabled"]:
        return refuse("unavailable", "off")
    if reason := gate.visitor_reason(conn, cid, ip_h, now):
        return refuse("limit", reason)
    if reason := gate.daily_reason(conn, bot, now) or gate.bot_cap_reason(conn, cfg, bot, now):
        return refuse("unavailable", reason)
    user = store.principal(conn, bot)
    if user is None:
        return refuse("unavailable", "no_key")
    history = store.history(conn, cid, prompt.TURNS)   # before the new message is saved, so it is sent once
    body = prompt.build({**bot, "model": bot["model"] or cfg.chatbots.default_model}, crawl.active_pages(conn, bot),
                        history, message)
    store.add_message(conn, cid, "user", message, now, ip_h)
    return ("go", user, body)


def create_chat_app(gw) -> FastAPI:
    cfg = gw.cfg
    app = FastAPI(title="claude-proxy chatbots", docs_url=None, redoc_url=None, openapi_url=None)
    loader = (STATIC / "loader.js").read_text()
    panel = (STATIC / "panel.html").read_text()
    if BOT_SLOT not in loader or CFG_SLOT not in panel:
        raise RuntimeError("chatbots/static: loader.js needs the /*BOT*/null slot and panel.html the /*CFG*/ slot")
    assets = {name: (STATIC / name).read_bytes() for name in ASSETS}
    dashboard = _origin(cfg.listener.dashboard_url)
    secret_box: list[bytes] = []

    async def secret() -> bytes:
        if not secret_box:
            secret_box.append(await gw.db.run(gate.secret))
        return secret_box[0]

    async def live_bot(public_id: str) -> dict | None:
        bot = await gw.db.run(store.by_public_id, public_id)
        return bot if bot is not None and bot["enabled"] else None

    async def json_body(request: Request) -> dict | None:
        raw = await read_body(request, MAX_BODY)
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def base(request: Request) -> str:
        return (cfg.chatbots.public_url or str(request.base_url)).rstrip("/")

    @app.get("/w/static/{name}")
    async def static(name: str):
        if name not in assets:
            return PlainTextResponse("Not found.", status_code=404)
        return Response(assets[name], media_type=ASSETS[name], headers={"cache-control": "public, max-age=300"})

    @app.get("/w/{public_id}.js")
    async def loader_js(public_id: str, request: Request):
        bot = await live_bot(public_id)
        if bot is None:
            return PlainTextResponse("Not found.", status_code=404)
        spec = json.dumps({"id": bot["public_id"], "panel": f"{base(request)}/w/{bot['public_id']}/panel"})
        return Response(loader.replace(BOT_SLOT, spec, 1), media_type="text/javascript; charset=utf-8",
                        headers={"cache-control": "public, max-age=300"})

    @app.get("/w/{public_id}/panel")
    async def panel_html(public_id: str, request: Request):
        bot = await live_bot(public_id)
        if bot is None:
            return PlainTextResponse("Not found.", status_code=404)
        pages = await gw.db.run(crawl.active_pages, bot)
        conf = {"id": bot["public_id"], "name": bot["name"], "greeting": bot["greeting"], "color": bot["color"],
                "lang": _lang(request.query_params.get("lang")), "page_urls": prompt.page_urls(pages),
                "site_key": cfg.tickets.turnstile_site_key}
        # Inside a <script>: no "<", ">" or "&" in it, so the greeting can never close the tag.
        raw = json.dumps(conf, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        ancestors = " ".join([*bot["verified"], *([dashboard] if dashboard else [])]) or "'none'"
        return Response(panel.replace(CFG_SLOT, raw, 1), media_type="text/html; charset=utf-8",
                        headers={"content-security-policy": CSP.format(ancestors=ancestors), "cache-control": "no-store",
                                 "x-content-type-options": "nosniff", "referrer-policy": "no-referrer"})

    @app.post("/w/{public_id}/start")
    async def start(public_id: str, request: Request):
        bot = await live_bot(public_id)
        if bot is None:
            return _error(404, "No such bot.")
        body = await json_body(request)
        if body is None or not isinstance(body.get("turnstile_token"), str) or not body["turnstile_token"]:
            return _error(400, "Send the challenge's token.")
        ts_secret = cfg.tickets.turnstile_secret()
        if not ts_secret:
            return _error(503, "The challenge is not set up.")
        ip = _client_ip(request)
        try:
            ok = await turnstile.verify(ts_secret, body["turnstile_token"], ip)
        except turnstile.TurnstileUnavailable:
            return _error(503, "The challenge could not be checked; try again.")
        if not ok:
            return _error(403, "The challenge failed.")
        page = body.get("page_url")
        page = page[:2000] if isinstance(page, str) and page.startswith(("https://", "http://")) else None
        now = time.time()
        key = await secret()

        def begin(conn):
            return store.start_conversation(conn, bot["id"], page, gate.ip_hash(key, ip, now), now)

        cid = await gw.db.run(begin)
        return {"conversation_token": make_token(key, bot["id"], cid, int(now) + TOKEN_TTL)}

    @app.post("/w/{public_id}/chat")
    async def chat(public_id: str, request: Request):
        body = await json_body(request)
        if body is None:
            return _error(400, "Send JSON.")
        lang = _lang(body.get("lang"))
        now = time.time()
        key = await secret()
        claim = read_token(key, body.get("conversation_token"), now)
        if claim is None:
            return _error(400, "This conversation has ended; start a new one.")
        message = body.get("message")
        if not isinstance(message, str) or not message.strip() or len(message) > MAX_MESSAGE:
            return _error(400, f"Write a message of 1-{MAX_MESSAGE} characters.")
        bot_id, cid = claim
        verdict = await gw.db.run(_admit, cfg, public_id, bot_id, cid, message, _client_ip(request), key, now)
        if verdict[0] == "bad":
            return _error(400, "This conversation has ended; start a new one.")
        if verdict[0] == "refuse":
            return _event(verdict[1], lang)
        _, user, payload = verdict

        r = await serve(gw, internal_request(json.dumps(payload, ensure_ascii=False).encode()), "/v1/messages", user,
                        keep_contents=False, client_ip=None)

        async def refused(reason: str, event: str) -> Response:
            await gw.db.run(store.note_refusal, bot_id, reason, time.time())
            return _event(event, lang)

        if r.status_code != 200 or "text/event-stream" not in r.headers.get("content-type", ""):
            await _drain(r)
            kind = r.headers.get(REJECTED_BY_HEADER) or f"upstream_{r.status_code}"
            return await refused(kind, "busy" if r.status_code == 429 and kind in BUSY else "unavailable")
        upstream = r.body_iterator
        events = translate(upstream)
        try:
            first = await events.__anext__()
        except BaseException:
            await upstream.aclose()
            raise
        if first == ("done", {"cut": True}):   # refused or failed before any text: nothing to keep
            await upstream.aclose()
            return await refused("upstream_error", "unavailable")

        async def stream():
            text: list[str] = []
            cut = True
            try:
                ev = first
                while True:
                    name, data = ev
                    if name == "delta":
                        text.append(data["t"])
                    else:
                        cut = data["cut"]
                    yield _sse(name, data)
                    if name == "done":
                        break
                    ev = await events.__anext__()
            finally:
                try:
                    await upstream.aclose()
                finally:
                    # Shielded: a visitor closing the panel mid-reply still leaves the turn in the history, as cut.
                    await asyncio.shield(gw.db.run(store.add_message, cid, "assistant", "".join(text), time.time(),
                                                   None, cut))

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"cache-control": "no-store", "x-accel-buffering": "no"})

    @app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   include_in_schema=False)
    async def not_found(path: str):
        return PlainTextResponse("Not found.", status_code=404)

    return app
