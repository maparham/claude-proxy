"""The proxy listener (spec section 4). Serves only /health and /v1/*; the dashboard is a separate app."""
from __future__ import annotations

import asyncio
import json
import logging
import time

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import api_credit, contents, geo, limits, mail, passkeys, prompts, quota, routing, titles
from .auth import AuthError, authenticate, client_status
from .config import Config, Route
from .credentials import NeedsLogin, RefreshUnavailable
from .db import insert_request, note_ip, set_session_title
from .forwarder import (COUNT_TOKENS_PATH, filter_request_headers, filter_response_headers, merge_beta, session_id,
                        should_forward, strip_account_headers, with_claude_code_identity, with_gateway_device)
from .gateway import Gateway
from .meter import BodyMeter, SSEMeter

logger = logging.getLogger("claude_proxy")


def route_model_entries(cfg: Config) -> list[dict]:
    """The third-party models /v1/models lists, in Anthropic's shape (spec 3.2)."""
    out = []
    for route in cfg.routes:
        for name in route.listed_models():
            info = route.model_info.get(name, {})
            m = {"type": "model", "id": name, "display_name": info.get("display_name") or f"{name} (via {route.name})",
                 "created_at": "2026-01-01T00:00:00Z"}
            if "context" in info:
                m["max_input_tokens"], m["max_tokens"] = info["context"], info["output"]
            out.append(m)
    return out


def scope_allows(key_scope: str, method: str, path: str, route: Route | None, admin: bool = False) -> bool:
    """Whether a key of this scope may make this request (spec 2.3). A routes-only key (OpenCode) gets exactly two
    things: messages and token counts for a routed model, and the model list, which the gateway answers itself.
    Everything else is refused, so it can never reach the subscription credential. A pass app key (2026-11-18 spec) gets
    messages and token counts for a Claude model, and the model list. A user's Claude Code key gets messages, token
    counts and the model list too: the rest of /v1/ (Files, Skills, MCP servers...) is the account's own storage,
    shared by every user, so only an admin's key reaches it."""
    if key_scope == "full":
        return admin or (method == "POST" and path in ROUTED_PATHS) or (method == "GET" and path == "/v1/models")
    if key_scope == "pass":
        # An app served by the user's pass: messages and token counts on the subscription, and the model list. No routes.
        return (method == "POST" and path in ROUTED_PATHS and route is None) or (method == "GET" and path == "/v1/models")
    if method == "GET" and path == "/v1/models":
        return True
    return method == "POST" and path in ROUTED_PATHS and route is not None


def _route_patterns(cfg: Config) -> str:
    return ", ".join(p for r in cfg.routes for p in r.models) or "none configured"


ROUTED_PATHS = ("/v1/messages", "/v1/messages/count_tokens")
METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
# The Batches API nests each request's model in requests[].params and reports usage out of band: the gateway can't
# check its models against an allow-list or meter it, so it never forwards it.
BATCHES_PREFIX = "/v1/messages/batches"
MAX_BODY_BYTES = 32 * 1024 * 1024   # Anthropic's documented request limit


class Inflight:
    """How many metered requests each user has in flight: passed limits, not yet recorded. Process-local, like the
    gateway; a request is counted from the moment its limits pass until the record that ends it."""

    def __init__(self):
        self.counts: dict[int, int] = {}

    def get(self, user_id: int) -> int:
        return self.counts.get(user_id, 0)

    def acquire(self, user_id: int) -> None:
        self.counts[user_id] = self.get(user_id) + 1

    def release(self, user_id: int) -> None:
        n = self.get(user_id) - 1
        if n > 0:
            self.counts[user_id] = n
        else:
            self.counts.pop(user_id, None)


def inflight_of(gw: Gateway, attr: str = "inflight") -> Inflight:
    """The gateway's registry, made on first use so every Gateway (and every test's) has its own. Pass app keys
    count in the shared one and also in "pass_inflight", the apps' share (passkeys.PASS_KEY_MAX_INFLIGHT); a chatbot's
    request in "bot_inflight" instead (passkeys.BOT_MAX_INFLIGHT)."""
    reg = getattr(gw, attr, None)
    if reg is None:
        reg = Inflight()
        setattr(gw, attr, reg)
    return reg


# A non-admin never hears about the subscription behind the gateway; these replace what would tell them.
UNAVAILABLE = "The gateway can't serve Claude requests right now. Try again later, or ask the gateway admin."


def api_error(status: int, error_type: str, message: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"type": "error", "error": {"type": error_type, "message": message}},
                        headers=headers)


# What Claude Code's retry line names a limit 429 by (anthropic-ratelimit-unified-representative-claim): without one it
# reads "API error · Retrying in 2h", as if the gateway were down; with one, "5-hour limit reached (resets 3:47 PM)".
# five_hour and seven_day are Claude Code's own names; any other text it shows as is, capitalized.
LIMIT_CLAIMS = {"share_5h": "five_hour", "tokens_5h": "five_hour", "share_7d": "seven_day", "tokens_weekly": "seven_day",
                "requests_daily": "daily limit", "tokens_daily": "daily limit", "cost_daily": "daily limit",
                "requests_monthly": "monthly limit", "tokens_monthly": "monthly limit", "cost_monthly": "monthly limit"}
UPSTREAM_CLAIM = "gateway usage limit"   # the account's own limit: not the user's pass, so not "5-hour limit"


def usage_limit_headers(retry_after: int | str | None, reset_at: str | None = None,
                        claim: str | None = None) -> dict[str, str]:
    """The headers of a 429 that is a usage limit with a known end: `retry-after`, and the pair Claude Code's retry
    watchdog (CLAUDE_CODE_RETRY_WATCHDOG=1, set by gclaude) reads to wait it out in the same turn rather than give
    up — without it, Claude Code drops any retry-after over 60 s. `reset_at` is Anthropic's own epoch when it sent
    one; otherwise the end is now + retry_after. `claim` names the limit on Claude Code's retry line (LIMIT_CLAIMS)."""
    if retry_after is None or retry_after == "":
        return {}
    h = {"retry-after": str(retry_after)}
    if reset_at is None and str(retry_after).isdigit():
        reset_at = str(int(time.time()) + int(retry_after))
    if reset_at is not None:
        h["anthropic-ratelimit-unified-status"] = "rejected"
        h["anthropic-ratelimit-unified-reset"] = reset_at
        if claim:
            h["anthropic-ratelimit-unified-representative-claim"] = claim
    return h


def _model_of(body: bytes) -> tuple[str | None, dict | None]:
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    model = data.get("model")
    return (model if isinstance(model, str) else None), data


class Upstream:
    """Where one request goes and with which credential: a third-party route's key, else the subscription account's
    (`account`, routing.account_for; None until it is known)."""

    def __init__(self, gw: Gateway, route: Route | None, account: str | None = None):
        self.gw = gw
        self.route = route
        self.account = account
        self.backend = gw.backends[account] if route is None and account is not None else None
        self.provider = route.name if route else "anthropic"
        self.token: str | None = None

    async def headers(self, client_headers: dict[str, str]) -> dict[str, str]:
        h = filter_request_headers(client_headers)
        h["accept-encoding"] = "gzip"   # a coding httpx always decodes; the body is re-framed downstream
        if self.route is None:
            creds = await self.backend.upstream_headers()
            self.token = creds["authorization"].split(" ", 1)[1]
            h["authorization"] = creds["authorization"]
            h["anthropic-beta"] = merge_beta(h.get("anthropic-beta"), creds["anthropic-beta"])
            return h
        for name in self.route.strip_headers:
            h.pop(name.lower(), None)
        key = self.route.api_key()
        if self.route.auth_header == "x-api-key":
            h["x-api-key"] = key
        else:
            h["authorization"] = f"Bearer {key}"
        return h

    def url(self, path: str, query: str) -> str:
        base = (self.route.base_url if self.route else self.gw.cfg.upstream.base_url).rstrip("/")
        return f"{base}{path}{'?' + query if query else ''}"


# The older of an account's 5-hour and weekly buckets' newest snapshots (NULL while either has none): tickets need
# both. Each MAX is one lookup on idx_quota_account_bucket_time; other buckets (the per-model weekly ones) don't count.
# Parameters: the account, twice.
USAGE_FRESH_SQL = ("SELECT MIN((SELECT MAX(observed_at) FROM quota_snapshots WHERE account=? AND bucket='5h'), "
                   "(SELECT MAX(observed_at) FROM quota_snapshots WHERE account=? AND bucket='7d'))")


def _usage_fresh(conn, account: str) -> float | None:
    return conn.execute(USAGE_FRESH_SQL, (account, account)).fetchone()[0]


def _save(conn, row: dict, title: str | None, content: tuple | None = None, prompt: tuple | None = None) -> bool:
    """One request's log row, its session title, its content and the prompt typed in it, on a db worker
    thread; and the address it came from, in the user's IP history (db.note_ip). True when that address is new for the user."""
    ip = row.get("ip")
    rid = None
    try:
        rid = insert_request(conn, **row)
        if content:
            contents.save(conn, rid, *content)
    except Exception:
        logger.exception("could not record request")
    if prompt and row.get("user_id") and row.get("session_id"):
        try:
            prompts.save(conn, row["user_id"], row["session_id"], rid, row["started_at"], *prompt)
        except Exception:
            logger.exception("could not record prompt")
    if title:
        try:
            set_session_title(conn, row["user_id"], row["session_id"], title)
        except Exception:
            logger.exception("could not record session title")
    try:
        return note_ip(conn, row.get("user_id"), ip, "gateway")
    except Exception:
        logger.exception("could not record the request's address")
        return False


def _record_quota(conn, headers, account: str) -> None:
    try:
        quota.record(conn, quota.parse_headers(headers), account=account)
    except Exception:
        logger.exception("could not record quota headers")


def usage_fresh_s(qc) -> int:
    """How old the figures may be before /health says stale. An idle gateway gets figures only from the usage poll,
    which backs off up to poll_max_backoff_s after 429s; that alone is no reason to email the admin."""
    return max(qc.stale_after_s, qc.poll_max_backoff_s) + 600


def create_app(gw: Gateway) -> FastAPI:
    app = FastAPI(title="claude-proxy", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.gw = gw
    # Any web page may call the API: the key travels in a header, never a cookie, so no page can borrow a user's
    # session. The middleware answers preflights itself; they never reach a provider.
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=METHODS, allow_headers=["*"],
                       expose_headers=["*"], max_age=86400)

    @app.get("/health")
    async def health():
        # Unauthenticated, so only yes/no answers: whether every subscription login works, and whether every account's
        # usage figures are fresh (share limits and tickets depend on them). The detail stays on the dashboard.
        accounts = list(gw.backends)
        newest = [await gw.db.run(_usage_fresh, a) for a in accounts]
        now = time.time()
        fresh = bool(newest) and all(n is not None and now - n <= usage_fresh_s(gw.cfg.quota) for n in newest)
        return {"ok": True, "credential": gw.healthy(), "usage_fresh": fresh}

    @app.post("/health")
    async def health_upload(request: Request):
        # gclaude's start check: from Iran, Cloudflare passes a small request but stalls once some tens of KB are
        # uploaded, so it sends 64 KB here. The answer comes only after the whole body arrived (at most 256 KB read).
        n = 0
        async for chunk in request.stream():
            n += len(chunk)
            if n > 256 * 1024:
                return JSONResponse({"ok": False, "error": "too large"}, status_code=413)
        return {"ok": True, "received": n}

    @app.api_route("/{path:path}", methods=METHODS)
    async def proxy(request: Request, path: str):
        return await handle(gw, request, "/" + path)

    return app


def _refusal(status: int, raw: bytes) -> str:
    try:
        err = json.loads(raw).get("error") or {}
        return f"{status} {err.get('type')}: {err.get('message')}"
    except (ValueError, AttributeError):
        return f"{status} {raw[:200]!r}"


async def read_body(request: Request, cap: int) -> bytes | None:
    """The request body, or None once it is known to exceed `cap`: by its Content-Length before reading a byte, else
    as it streams in, so an unbounded upload never sits in memory."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > cap:
        return None
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > cap:
            return None
    return bytes(buf)


# serve's client_ip default: the address the request came from, as handle records it.
FROM_REQUEST = object()
# On a chatbot's request refused by the gate: the refusal's kind (requests.rejected_by), for the chat app.
REJECTED_BY_HEADER = "x-gateway-rejected-by"


def _client_ip(request: Request) -> str | None:
    # Behind a proxy on the same host (cloudflared, Caddy), uvicorn takes the client's address from X-Forwarded-For: it
    # trusts it only from 127.0.0.1. A proxy reaching the gateway from elsewhere (a Docker bridge) would be recorded instead.
    return request.client.host[:64] if request.client else None


def internal_request(body: bytes, headers: dict[str, str] | None = None) -> Request:
    """A request the gateway makes itself (a chatbot's reply), for serve: POST /v1/messages with `body`, from no client."""
    hdrs = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
    hdrs.update({k.lower(): v for k, v in (headers or {}).items()})
    sent = False

    async def receive() -> dict:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {"type": "http", "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/v1/messages",
             "raw_path": b"/v1/messages", "root_path": "", "query_string": b"", "client": None, "server": None,
             "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in hdrs.items()]}
    return Request(scope, receive)


async def handle(gw: Gateway, request: Request, path: str) -> Response:
    started = time.time()
    if not should_forward(path):
        return api_error(404, "not_found_error", f"Not found: {path}")
    try:
        user = await gw.db.run(authenticate, request.headers)
    except AuthError as e:
        row = {"started_at": started, "method": request.method, "path": path, "ip": _client_ip(request), "account": None,
               "ended_at": time.time(), "user_id": None, "status": e.status, "stream": 0, "complete": 1,
               "error_type": e.body["error"]["type"], "rejected_by": "auth"}
        if await asyncio.shield(gw.db.run(_save, row, None, None, None)):
            mail.spawn(geo.locate(gw, row["ip"]))
        return JSONResponse(status_code=e.status, content=e.body)
    return await serve(gw, request, path, user)


async def serve(gw: Gateway, request: Request, path: str, user: dict, *, keep_contents: bool = True,
                client_ip: str | None | object = FROM_REQUEST) -> Response:
    """An authenticated request, from limits to the relayed reply and its row. `user` may be a chatbot's principal
    (chatbots.store.principal, `chatbot_id` set): served by its owner's pass like a pass app key, but counted in the
    bots' in-flight registry instead of the apps' ones, with no contents, prompt or address kept. `keep_contents`
    False keeps no contents for any key; `client_ip` replaces the request's address in the row."""
    cfg = gw.cfg
    is_bot = user.get("chatbot_id") is not None
    inflight = inflight_of(gw)
    pass_reg = inflight_of(gw, "pass_inflight")
    pass_metered_reg = inflight_of(gw, "pass_metered_inflight")
    bot_reg = inflight_of(gw, "bot_inflight")
    started = time.time()
    ip = None if is_bot else _client_ip(request) if client_ip is FROM_REQUEST else client_ip
    base = {"started_at": started, "method": request.method, "path": path, "ip": ip}
    base["account"] = None   # the subscription account serving it, once known; refused before that, none
    holding: list[Inflight] = []   # the registries this request is counted in until it is recorded
    prompt = None  # what the person typed in this request (prompts.py), kept with its row however it ends

    async def record(title: str | None = None, content: tuple | None = None, **kw) -> None:
        # The slot is given back once the row is written, never before: between the two the request would count
        # nowhere, and a burst could pass limits it should not. Shielded, so a client disconnect (which cancels the
        # relay) still records and charges the request and frees its slot.
        fut = gw.db.run(_save, {**base, "ended_at": time.time(), **kw}, title, content, prompt)
        if holding:
            regs, uid = list(holding), base["user_id"]
            fut.add_done_callback(lambda _: [r.release(uid) for r in regs])
            holding.clear()
        if await asyncio.shield(fut):
            mail.spawn(geo.locate(gw, base["ip"]))

    base["user_id"] = user["id"]
    is_admin = user["role"] == "admin"   # a pass app key is never an admin's (db.find_user_by_key), so its replies are always scrubbed
    is_pass = user["key_scope"] == "pass"   # a pass app key (passkeys.py): served and counted by the user's running pass
    base["pass_key_id"] = user.get("pass_key_id")
    base["session_id"] = session_id(request.headers)
    base["client_version"] = (request.headers.get("user-agent") or "")[:128] or None

    body = await read_body(request, MAX_BODY_BYTES)
    if body is None:
        await record(status=413, stream=0, complete=1, error_type="request_too_large", rejected_by="body_size")
        return api_error(413, "request_too_large", f"Request body exceeds the gateway's limit of {MAX_BODY_BYTES // (1024 * 1024)} MiB.")
    model, data = _model_of(body) if body else (None, None)
    route = cfg.route_for(model) if request.method == "POST" and path in ROUTED_PATHS else None
    upstream = Upstream(gw, route)
    base["provider"] = upstream.provider
    base["model"] = model
    base["requested_model"] = model
    wants_title = bool(base["session_id"]) and path == "/v1/messages" and titles.is_title_request(data)
    keep = is_pass and keep_contents and not is_bot
    client_body = body if contents.wanted(keep, base["session_id"], request.method, path) else None
    if not is_bot and not wants_title and prompts.wanted(base["session_id"], request.method, path, request.headers, data):
        try:
            prompt = prompts.extract(data)
        except Exception:   # never affects forwarding
            logger.exception("could not read the request's prompt")

    if path == BATCHES_PREFIX or path.startswith(BATCHES_PREFIX + "/"):
        await record(status=403, stream=0, complete=1, error_type="permission_error", rejected_by="unmetered_path")
        return api_error(403, "permission_error", "The gateway cannot meter the Batches API (its models and usage are "
                         "not in the request), so it does not forward it. Use /v1/messages.")

    if not scope_allows(user["key_scope"], request.method, path, route, is_admin):
        # Before the model check and limits: this key never reaches Claude, whatever else is wrong with the request.
        await record(status=403, stream=0, complete=1, error_type="permission_error", rejected_by="key_scope")
        msg = ("Pass app keys reach Claude models only, through /v1/messages." if is_pass else
               "The gateway forwards only /v1/messages, /v1/messages/count_tokens and /v1/models."
               if user["key_scope"] == "full" else
               f"This key is for third-party models only ({_route_patterns(cfg)}). Claude models need your Claude Code key.")
        return api_error(403, "permission_error", msg)
    if user["key_scope"] == "routes" and path == "/v1/models":
        base["provider"] = "gateway"
        await record(status=200, stream=0, complete=1)
        entries = route_model_entries(cfg)
        return JSONResponse({"data": entries, "has_more": False, "first_id": entries[0]["id"] if entries else None,
                             "last_id": entries[-1]["id"] if entries else None})

    if request.method == "POST" and path in ROUTED_PATHS and model is None:
        # Model allow-lists, scoped limits and routing all need the model; never forward a body the gateway can't read.
        await record(status=400, stream=0, complete=1, error_type="gateway_bad_request", rejected_by="request")
        return api_error(400, "invalid_request_error", "The gateway could not read a string `model` from the JSON request body.")
    extra = (api_credit.refuse_extras(data, request.headers.get("anthropic-beta"), app=is_pass)
             if is_pass and path == "/v1/messages" else None)
    if extra:
        await record(status=extra.status, stream=0, complete=1, error_type=extra.body["error"]["type"], rejected_by=extra.kind)
        return JSONResponse(status_code=extra.status, content=extra.body)

    # What limits count: a forwarded request for a model (not count_tokens, not the model list). While one is being
    # served it is in `inflight`, so the next request sees it even though it is recorded only when it ends.
    metered = model is not None and path != COUNT_TOKENS_PATH
    held_now = inflight.get(user["id"]) if metered else 0
    # A pass app key holds an app slot for everything it forwards (its rpm counts token counts and the model list too),
    # and a shared slot only when metered, as Claude Code does: the apps share the user's cap with Claude Code.
    pass_held_now = pass_reg.get(user["id"]) if is_pass and not is_bot else 0
    # The apps' cap (PASS_KEY_MAX_INFLIGHT) counts metered requests only: token counts and model lists must not use it up.
    pass_metered_now = pass_metered_reg.get(user["id"]) if is_pass and not is_bot else 0
    # A chatbot holds a bot slot instead (all the owner's bots: passkeys.BOT_MAX_INFLIGHT), never an app one.
    bot_held_now = bot_reg.get(user["id"]) if is_bot else 0
    # Taken before the check, which yields to the loop: a request arriving meanwhile counts this one.
    take = [inflight] if metered else []
    if is_bot:
        take.append(bot_reg)
    elif is_pass:
        take += [pass_reg, pass_metered_reg] if metered else [pass_reg]
    for reg in take:
        reg.acquire(user["id"])
        holding.append(reg)

    def let_go() -> None:
        for reg in holding:
            reg.release(user["id"])
        holding.clear()

    served: dict = {}   # the pass serving the request (limits.evaluate): its row counts toward that pass alone
    try:
        if is_bot:
            decision = await gw.db.run(passkeys.evaluate, cfg, user["id"], model, path, inflight=held_now, served=served,
                                       bot=True, bot_inflight=bot_held_now)
        elif is_pass:
            decision = await gw.db.run(passkeys.evaluate, cfg, user["id"], model, path, inflight=held_now,
                                       pass_inflight=pass_held_now,
                                       pass_metered_inflight=pass_metered_now, served=served)
        else:
            decision = await gw.db.run(limits.evaluate, cfg, user["id"], model, path, inflight=held_now, served=served)
    except BaseException:
        let_go()
        raise
    base.update(served)
    if decision:
        # Refused: its slots go back now, not after the reject row is written (rejected rows count toward nothing).
        let_go()
        await record(status=decision.status, stream=0, complete=1, error_type=decision.body["error"]["type"], rejected_by=decision.kind)
        logger.info("limit reject user=%s kind=%s", user["name"], decision.kind)
        headers = usage_limit_headers(decision.retry_after, claim=LIMIT_CLAIMS.get(decision.kind)) if decision.status == 429 else (
            {"retry-after": str(decision.retry_after)} if decision.retry_after else {})
        if is_bot:   # never leaves the gateway: the chat app tells "busy" from "unavailable" and notes the reason by it
            headers[REJECTED_BY_HEADER] = decision.kind
        return JSONResponse(status_code=decision.status, content=decision.body, headers=headers or None)
    try:
        if route is None:
            # The serving pass's account (an admin without one: an automatic pick); never another, whatever state it is in.
            account = await gw.db.run(routing.account_for, cfg, user, time.time(), served)
            if account is None and routing.auto_served(cfg, user):   # nothing linked to pick from
                await record(status=503, stream=0, complete=1, error_type="gateway_needs_login")
                return api_error(503, "api_error", routing.NO_LINKED_MSG if is_admin else UNAVAILABLE)
            if account is None:
                await record(status=402, stream=0, complete=1, error_type="billing_error", rejected_by=routing.NO_PASS)
                return api_error(402, "billing_error", routing.NO_PASS_MSG)
            base["account"] = account
            if account not in gw.backends:   # its login was removed since the pass was sold
                await record(status=503, stream=0, complete=1, error_type="gateway_needs_login")
                return api_error(503, "api_error", f"Subscription account '{account}' is not linked." if is_admin else UNAVAILABLE)
            upstream = Upstream(gw, route, account)
        if route is not None:
            if not route.api_key():
                await record(status=503, stream=0, complete=1, error_type="gateway_route_unconfigured")
                return api_error(503, "api_error", f"Model {model!r} is routed to {route.name}, but {route.api_key_env} is not set on the gateway.")
            dropped = [f for f in route.drop_body_fields if f in data]
            if route.upstream_model(model) != model or dropped:
                data["model"] = route.upstream_model(model)
                for f in dropped:
                    del data[f]
                body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        elif request.method == "POST" and path == "/v1/messages":
            # Requests from outside Claude Code (app keys, scripts) get the identity line the subscription requires;
            # Claude Code's get the gateway's device id in place of the user's machine. `|`, so both always run.
            if with_claude_code_identity(data) | with_gateway_device(data, gw.device_id):
                body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()

        client_headers = dict(request.headers)
        query = request.url.query

        async def send() -> httpx.Response:
            headers = await upstream.headers(client_headers)
            req = gw.http.build_request(request.method, upstream.url(path, query), headers=headers, content=body)
            return await gw.http.send(req, stream=True)

        try:
            resp = await send()
            # Refresh-and-retry once on 401. Nothing has been sent to the client yet (spec 5.1).
            if resp.status_code == 401 and route is None and await upstream.backend.on_unauthorized(upstream.token):
                await resp.aclose()
                resp = await send()
        except RefreshUnavailable:
            await record(status=503, stream=0, complete=1, error_type="gateway_refresh_unavailable")
            if not is_admin:
                return api_error(503, "api_error", UNAVAILABLE)
            return api_error(503, "api_error", "The gateway could not renew its Claude subscription token just now "
                             "(a temporary error at Anthropic's sign-in service). It retries automatically; try again in a minute.")
        except NeedsLogin as e:
            await record(status=503, stream=0, complete=1, error_type="gateway_needs_login")
            if not is_admin:
                return api_error(503, "api_error", UNAVAILABLE)
            return api_error(503, "api_error", f"The gateway's Claude subscription login needs renewing: the admin must run `claude-proxy login` ({e}).")
        except httpx.HTTPError as e:
            logger.warning("upstream %s unreachable: %s", upstream.provider, e)
            await record(status=502, stream=0, complete=0, error_type="gateway_upstream_unreachable")
            return api_error(502, "api_error", f"The gateway could not reach {upstream.provider}.")

        if route is None:
            # Awaited, so the next request's checks see these figures; shielded, so a cancel never drops them.
            try:
                await asyncio.shield(gw.db.run(_record_quota, resp.headers, upstream.account))
            except BaseException:
                await resp.aclose()   # cancelled before the relay owns it: nothing else would close the upstream stream
                raise

        status = client_status(request.headers, resp.status_code)
        resp_headers = filter_response_headers(dict(resp.headers))
        error_type = quota.classify_429(resp.headers) if status == 429 else None

        if route is None and resp.status_code in (401, 403):
            # Users are told only that the gateway can't serve them; the log keeps Anthropic's reason.
            logger.warning("Anthropic refused %s %s: %s (%s)", request.method, path,
                           _refusal(resp.status_code, await resp.aread()), resp.headers.get("request-id"))
        if not is_admin:
            resp_headers = strip_account_headers(resp_headers)
            # Anthropic's own 429/401/403 bodies speak of the account and its login; say it the gateway's way.
            if route is None and resp.status_code in (401, 403, 429):
                await resp.aclose()
                await record(status=resp.status_code, stream=0, complete=1, upstream_request_id=resp.headers.get("request-id"),
                       error_type=error_type or f"upstream_{resp.status_code}")
                if resp.status_code != 429:
                    return api_error(503, "api_error", UNAVAILABLE)
                if error_type == "upstream_request_scoped":
                    # No rate-limit headers: Anthropic refused this request itself, not the account's usage.
                    return api_error(429, "rate_limit_error", "Claude refused this request (not a usage limit).")
                retry = resp.headers.get("retry-after")
                wait = f" Try again in {limits.human(int(retry))}." if retry and retry.isdigit() else " Try again later."
                headers = {"retry-after": retry} if retry else {}
                if error_type == "upstream_quota":   # the account's limit: Claude Code may wait it out
                    headers = usage_limit_headers(retry, resp.headers.get("anthropic-ratelimit-unified-reset"), UPSTREAM_CLAIM)
                return api_error(429, "rate_limit_error", "Usage limit reached." + wait, headers=headers or None)

        if request.method == "GET" and path == "/v1/models" and status == 200 and route is None:
            return await _models_with_routes(gw, resp, resp_headers, record, routes=not is_pass, priced_only=is_pass)

        is_stream = "text/event-stream" in resp.headers.get("content-type", "")

        async def relay():
            meter = SSEMeter(collect_text=wants_title) if is_stream else None
            body_meter = BodyMeter() if not is_stream else None
            capture = contents.Capture() if client_body is not None else None
            finished = False
            try:
                async for chunk in resp.aiter_bytes():
                    if meter is not None:
                        try:
                            meter.feed(chunk)
                        except Exception as e:   # metering never affects forwarding
                            meter.result.meter_error = True
                            meter.result.meter_error_detail = str(e)[:200]
                    else:
                        body_meter.feed(chunk)
                    if capture is not None:
                        capture.feed(chunk)
                    yield chunk
                finished = True
            finally:
                # Record first: on a client disconnect this is cancelled; record is shielded, so the request is still
                # recorded, charged and its inflight slot freed.
                mr = meter.finalize() if meter is not None else body_meter.result(path, collect_text=wants_title)
                title = titles.parse_title(mr.text) if wants_title and finished and resp.status_code == 200 else None
                try:
                    await record(
                        model=mr.model or base["model"], status=resp.status_code, stream=1 if is_stream else 0,
                        complete=1 if finished and (mr.complete or not is_stream) else 0,
                        input_tokens=mr.input_tokens, output_tokens=mr.output_tokens,
                        cache_creation_tokens=mr.cache_creation_tokens, cache_creation_5m=mr.cache_creation_5m,
                        cache_creation_1h=mr.cache_creation_1h, cache_read_tokens=mr.cache_read_tokens,
                        upstream_request_id=mr.upstream_request_id or resp.headers.get("request-id"),
                        error_type=error_type or mr.error_type or (f"upstream_{resp.status_code}" if resp.status_code >= 400 else None),
                        meter_error=1 if mr.meter_error else 0, title=title,
                        content=(client_body, bytes(capture.buf), is_stream, capture.truncated or not finished)
                        if capture is not None else None)
                finally:
                    await resp.aclose()

        return StreamingResponse(relay(), status_code=status, headers=resp_headers)
    except BaseException:
        # Anything unexpected before the response is handed to the client: give the slot back, or the user would
        # hit max_inflight for as long as the process lives.
        let_go()
        raise


async def _models_with_routes(gw: Gateway, resp: httpx.Response, headers: dict, record, routes: bool = True,
                              priced_only: bool = False) -> Response:
    """Anthropic's list, with the routed models added unless `routes` is off (a pass app key reaches Claude models only),
    and cut to the models with a [pricing] entry when `priced_only` (the ones a pass can serve)."""
    raw = await resp.aread()
    await resp.aclose()
    if priced_only:
        try:
            data = json.loads(raw)
            data["data"] = [m for m in data["data"] if gw.cfg.pricing.price_for(m.get("id")) is not None]
            ids = [m["id"] for m in data["data"]]
            data["first_id"], data["last_id"] = (ids[0], ids[-1]) if ids else (None, None)
            raw = json.dumps(data).encode()
        except (ValueError, AttributeError, TypeError, KeyError):
            raw = json.dumps({"data": [], "has_more": False, "first_id": None, "last_id": None}).encode()
    entries = route_model_entries(gw.cfg) if routes else []
    if entries:
        try:
            data = json.loads(raw)
            ids = {m.get("id") for m in data.get("data", [])}
            data["data"].extend(m for m in entries if m["id"] not in ids)
            raw = json.dumps(data).encode()
        except (ValueError, AttributeError, TypeError, KeyError):   # not the usual shape: pass it on as is
            pass
    await record(status=200, stream=0, complete=1)
    headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
    return Response(raw, status_code=200, headers=headers, media_type="application/json")
