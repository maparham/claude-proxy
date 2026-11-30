from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import re
import sys
import threading
import time

import httpx

from . import db, estimates, limits, orders, payments, placement, telegram
from .config import Config, ConfigError
from .credentials import CredentialKeyMissing, OAuthBackend, check_key, generate_key

logger = logging.getLogger("claude_proxy")


def _conn(cfg: Config):
    return db.init_db(cfg.db.path)


def _user(conn, ref):
    u = db.find_user(conn, ref)
    if u is None:
        sys.exit(f"No user {ref!r}.")
    return u


def cmd_keygen(args, cfg):
    print(generate_key())


def cmd_init(args, cfg):
    check_key()
    conn = _conn(cfg)
    if conn.execute("SELECT 1 FROM users WHERE name=?", (args.admin_name,)).fetchone():
        sys.exit(f"User {args.admin_name!r} already exists.")
    password = os.environ.get("CLAUDE_PROXY_ADMIN_PASSWORD") or getpass.getpass("Admin dashboard password: ")
    if len(password) < 10:
        sys.exit("Use a password of at least 10 characters.")
    if not os.environ.get("CLAUDE_PROXY_ADMIN_PASSWORD") and getpass.getpass("Repeat: ") != password:
        sys.exit("Passwords differ.")
    from argon2 import PasswordHasher
    uid, key = db.create_user(conn, args.admin_name, role="admin", password_hash=PasswordHasher().hash(password))
    db.audit(conn, None, "init", args.admin_name)
    print(f"Admin {args.admin_name!r} created. Database: {cfg.db.path}")
    print(f"Admin's own gateway key (shown once): {key}")
    from .credentials import list_accounts
    if not list_accounts(conn):
        print("Next: `claude-proxy login` to link the Claude subscription.")


def cmd_login(args, cfg):
    """The gateway's OAuth grants, one per subscription account (spec 2026-10-13). Never reads Claude Code's stored credentials.

    Interactive by default; `--print-url` then `--code` splits it across two commands. Repeat with a different
    `--account` (and a browser signed into the other Claude account) for each extra subscription.
    """
    from . import login
    from .credentials import validate_account
    try:
        account = validate_account(getattr(args, "account", None) or "default")
    except ValueError as e:
        sys.exit(str(e))
    check_key()
    conn = _conn(cfg)
    if not args.code:
        url = login.start(conn, cfg, account)
        print(f"Linking subscription account {account!r}: open this URL in a browser signed in to the Claude account "
              "that owns the subscription:\n")
        print(f"   {url}\n")
        print("2. Approve access, then copy the code the page shows (or the whole URL you land on).")
        if args.print_url:
            print(f"3. Run: claude-proxy login --account {account} --code '<code>'   (within 15 minutes)")
            return
        pasted = input("\nPaste code: ")
    else:
        pasted = args.code

    async def run():
        async with httpx.AsyncClient() as http:
            return await login.finish(conn, cfg, http, pasted, account)
    try:
        record = asyncio.run(run())
    except login.LoginError as e:
        sys.exit(str(e))
    print(f"Linked account {account!r}{' ' + record['account'] if record.get('account') else ''}. Access token valid until "
          f"{time.ctime(record['expires_at'])}; the gateway refreshes it from now on.")
    print("Do not reuse this grant anywhere else: refresh tokens are single-use.")


def cmd_status(args, cfg):
    from .credentials import list_accounts
    conn = _conn(cfg)
    rows = list_accounts(conn)
    bad = []
    if not rows:
        print("No subscription accounts linked — run `claude-proxy login --account <name>`")
    for r in rows:
        st = OAuthBackend(cfg, conn, None, r["account"]).describe()
        if not st.healthy:
            bad.append(r["account"])
        print(f"credential [{r['account']}]: {'OK' if st.healthy else 'NOT OK'} — {st.detail}")
        if st.expires_at:
            print(f"  access token expires: {time.ctime(st.expires_at)}")
    # Every account serves its own passes and users, so all must work. The deploy script installed on the box greps
    # '^credential: OK'.
    if rows and not bad:
        print("credential: OK")
    else:
        print(f"credential: NOT OK — {'not OK: ' + ', '.join(bad) + ' (see above)' if bad else 'no account linked'}")
    # Each account's newest figure per bucket.
    for r in conn.execute("SELECT account, bucket, utilization_pct, resets_at, observed_at, source FROM quota_snapshots q "
                          "WHERE observed_at = (SELECT MAX(observed_at) FROM quota_snapshots WHERE account=q.account AND bucket=q.bucket) "
                          "ORDER BY account, bucket"):
        age = int(time.time() - r["observed_at"])
        print(f"account {r['account']} {r['bucket']}: {r['utilization_pct']:.0f}% "
              f"(resets {time.ctime(r['resets_at']) if r['resets_at'] else '?'}; {r['source']} {age}s ago)")
    for route in cfg.routes:
        print(f"route {route.name}: models {', '.join(route.models)} -> {route.base_url} "
              f"({route.api_key_env} {'set' if route.api_key() else 'NOT SET'})")
    n = conn.execute("SELECT COUNT(*) FROM users WHERE enabled=1 AND revoked_at IS NULL").fetchone()[0]
    print(f"active users: {n}")


def cmd_account_list(args, cfg):
    from .credentials import list_accounts
    conn = _conn(cfg)
    rows = list_accounts(conn)
    if not rows:
        print("No subscription accounts linked. Run `claude-proxy login`.")
        return
    for r in rows:
        be = OAuthBackend(cfg, conn, None, r["account"])
        st = be.describe()
        print(f"{r['account']:<16} {'OK' if st.healthy else 'NOT OK':<7} "
              f"{r['email'] or '-':<32} {st.detail}")


def cmd_account_remove(args, cfg):
    from . import login
    try:
        login.remove_account(_conn(cfg), args.account)
    except login.LoginError as e:
        sys.exit(str(e))
    print(f"Removed subscription account {args.account.strip()!r}.")


def cmd_user_add(args, cfg):
    conn = _conn(cfg)
    if conn.execute("SELECT 1 FROM users WHERE name=?", (args.name,)).fetchone():
        sys.exit(f"User {args.name!r} already exists.")
    uid, key = db.create_user(conn, args.name, role=args.role)
    if cfg.tickets.enabled:   # served from the account with the most free room (spec §3)
        placement.assign(conn, cfg, uid, time.time())
    db.audit(conn, None, "user_add", args.name, {"role": args.role})
    print(f"User {args.name!r} (id {uid}). Gateway key, shown once:\n{key}")


def cmd_user_list(args, cfg):
    conn = _conn(cfg)
    for r in conn.execute("SELECT * FROM users ORDER BY id"):
        state = "revoked" if r["revoked_at"] else ("enabled" if r["enabled"] else "disabled")
        opencode = f"  opencode {r['routes_key_prefix']}…" if r["routes_key_prefix"] else ""
        print(f"{r['id']:>3}  {r['name']:<16} {r['role']:<5} {r['key_prefix']}…  {state}{opencode}")


def cmd_user_rotate(args, cfg):
    conn = _conn(cfg)
    u = _user(conn, args.user)
    key = db.rotate_key(conn, u['id'])
    print(f"New gateway key for {u['name']}, shown once (the old key and every computer authorized under it are signed out):\n{key}")


def cmd_user_routes_key(args, cfg):
    conn = _conn(cfg)
    u = _user(conn, args.user)
    if args.remove:
        removed = db.remove_routes_key(conn, u["id"])
        print(f"{u['name']}: OpenCode key removed" if removed else f"{u['name']} has no OpenCode key.")
        return
    try:
        key = db.set_routes_key(conn, u["id"])
    except ValueError as e:
        sys.exit(str(e))
    print(f"OpenCode key for {u['name']} (third-party models only, never Claude), shown once:\n{key}")


def cmd_user_state(args, cfg):
    conn = _conn(cfg)
    u = _user(conn, args.user)
    if args.action == "revoke":
        db.revoke(conn, u["id"])
    else:
        db.set_enabled(conn, u["id"], args.action == "enable")
    print(f"{u['name']}: {args.action}d")


def cmd_user_passwd(args, cfg):
    from argon2 import PasswordHasher
    conn = _conn(cfg)
    u = _user(conn, args.user)
    if u["role"] != "admin":
        sys.exit("Only admins have a dashboard password; users sign in with their gateway key.")
    password = getpass.getpass(f"New dashboard password for {u['name']}: ")
    if len(password) < 10:
        sys.exit("Use a password of at least 10 characters.")
    if getpass.getpass("Repeat: ") != password:
        sys.exit("Passwords differ.")
    conn.execute("UPDATE users SET password_hash=? WHERE id=?", (PasswordHasher().hash(password), u["id"]))
    conn.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],))
    db.audit(conn, None, "passwd", u["name"])
    print(f"Password changed for {u['name']}; existing dashboard sessions signed out.")


def cmd_user_delete(args, cfg):
    conn = _conn(cfg)
    u = _user(conn, args.user)
    if not args.yes:
        try:
            answer = input("Type the user's name to confirm deletion: ")
        except EOFError:
            sys.exit("No confirmation (not a terminal); pass --yes to delete without the prompt.")
        if answer != u["name"]:
            sys.exit("Names differ; nothing deleted.")
    try:
        n = db.delete_user(conn, u["id"])
    except ValueError as e:
        sys.exit(str(e))
    print(f"Deleted {u['name']}; their {n} recorded requests are kept, anonymized.")


def cmd_user_rename(args, cfg):
    conn = _conn(cfg)
    u = _user(conn, args.user)
    try:
        new = db.rename_user(conn, u["id"], args.new, None)
    except (ValueError, LookupError) as e:
        sys.exit(str(e))
    print(f"Renamed {u['name']} -> {new}")


def cmd_limit_set(args, cfg):
    conn = _conn(cfg)
    u = _user(conn, args.user)
    try:
        scope, value, unit = limits.validate(args.kind, args.scope, args.value, args.unit)
    except ValueError as e:
        sys.exit(str(e))
    conn.execute("INSERT OR REPLACE INTO limits(user_id, kind, scope, value, unit, updated_at) VALUES(?,?,?,?,?,?)",
                 (u["id"], args.kind, scope, value, unit, int(time.time())))
    db.audit(conn, None, "limit_set", f"{u['name']}:{args.kind}:{scope}", {"value": value, "unit": unit})
    print(f"{u['name']}: {args.kind}{'' if scope == '*' else ' [' + scope + ']'} = {value} {unit}")


def cmd_limit_clear(args, cfg):
    conn = _conn(cfg)
    u = _user(conn, args.user)
    n = conn.execute("DELETE FROM limits WHERE user_id=? AND kind=? AND scope=?", (u["id"], args.kind, args.scope)).rowcount
    db.audit(conn, None, "limit_clear", f"{u['name']}:{args.kind}:{args.scope}")
    print("cleared" if n else "no such limit")


def cmd_limit_list(args, cfg):
    conn = _conn(cfg)
    users = [_user(conn, args.user)] if args.user else conn.execute("SELECT * FROM users ORDER BY name").fetchall()
    for u in users:
        for s in limits.states(conn, cfg, u["id"]):
            cur = "skipped: " + s.skipped if s.skipped else ("" if s.current is None else f"{s.current:,.1f} used")
            scope = "" if s.scope == "*" else f" [{s.scope}]"
            print(f"{u['name']:<16} {s.kind}{scope:<18} {s.value:>12} {s.unit:<8} {cur}")


def cmd_telegram_set_webhook(args, cfg):
    if not telegram.on(cfg):
        sys.exit("The bot is off: it needs [telegram], TELEGRAM_BOT_TOKEN, TELEGRAM_WEBHOOK_SECRET and [listener] dashboard_url.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", cfg.telegram.webhook_secret()):
        sys.exit("TELEGRAM_WEBHOOK_SECRET may use only A-Z, a-z, 0-9, _ and -, at most 256 characters.")

    async def run():
        async with httpx.AsyncClient() as http:
            return await telegram.set_webhook(cfg, http)
    if not asyncio.run(run()):
        sys.exit("Telegram refused the webhook; see the log above.")
    print(f"Webhook set: {telegram.webhook_url(cfg)}")


def cmd_serve(args, cfg):
    try:
        check_key()
    except CredentialKeyMissing as e:
        sys.exit(str(e))
    asyncio.run(_serve(cfg))


def chat_config(cfg: Config, app):
    """The chat app's listener. No access log and no X-Forwarded-For: visitors' addresses are never written anywhere
    (they are kept only hashed, chatbots.gate.ip_hash), and the app reads Cloudflare's header itself."""
    import uvicorn
    return uvicorn.Config(app, host=cfg.listener.host, port=cfg.chatbots.port, log_level="info", access_log=False,
                          proxy_headers=False)


async def _serve(cfg: Config):
    import uvicorn
    from .app import create_app
    from .gateway import Gateway
    from .web import create_dashboard_app

    conn = _conn(cfg)
    gw = Gateway(cfg, conn)
    proxy = uvicorn.Server(uvicorn.Config(create_app(gw), host=cfg.listener.host, port=cfg.listener.port, log_level="info"))
    # The site chatbots' public app (bot.rahkar.pro, design 2026-11-29): on the proxy's loop, as its replies go through
    # app.serve and the proxy's in-flight registries; on its own port, the only one cloudflared sends that host to.
    chat = None
    if cfg.chatbots.enabled and cfg.chatbots.port:
        from .chatbots.public import create_chat_app
        chat = uvicorn.Server(chat_config(cfg, create_chat_app(gw)))
    # The dashboard runs on its own thread and event loop, with its own connection and HTTP client: its pages run
    # long synchronous aggregates, and on the proxy's loop they would stall every request and stream in flight.
    dash_conn = db.get_conn(cfg.db.path)
    dash_gw = gw.view(dash_conn, httpx.AsyncClient(timeout=httpx.Timeout(cfg.upstream.timeout_s, connect=15.0)))
    dashboard = uvicorn.Server(uvicorn.Config(create_dashboard_app(dash_gw), host=cfg.listener.dashboard_host,
                                              port=cfg.listener.dashboard_port, log_level="info"))
    loop = asyncio.get_running_loop()
    dash_done = loop.create_future()

    def run_dashboard():
        async def serve():
            # Reconciling payments runs here, beside the dashboard's payment callback: both settle a payment on a
            # "no await between check and grant" guard, which holds only on one loop and one connection.
            reconcile = asyncio.create_task(_reconcile_payments(dash_conn, cfg, dash_gw.http))
            if telegram.on(cfg):
                await telegram.check_webhook(cfg, dash_gw.http)
            try:
                await dashboard.serve()
            finally:
                reconcile.cancel()
                await dash_gw.http.aclose()
        try:
            # asyncio.run cancels what is left on exit: a pending mail stays "pending" (spec section 5); a send
            # already in smtplib finishes in its thread.
            asyncio.run(serve())
        finally:
            loop.call_soon_threadsafe(lambda: dash_done.done() or dash_done.set_result(None))

    print(f"proxy:     http://{cfg.listener.host}:{cfg.listener.port}   (ANTHROPIC_BASE_URL)")
    print(f"dashboard: http://{cfg.listener.dashboard_host}:{cfg.listener.dashboard_port}/dashboard")
    if chat is not None:
        print(f"chatbots:  http://{cfg.listener.host}:{cfg.chatbots.port}/w/   ({cfg.chatbots.public_url})")
    payments.warn_if_off(cfg)
    background = [asyncio.create_task(gw.run_pollers()), asyncio.create_task(gw.status_page.run()),
                  asyncio.create_task(_maintenance(db.get_conn(cfg.db.path), cfg, gw.db))]
    dash_thread = threading.Thread(target=run_dashboard, name="dashboard", daemon=True)
    dash_thread.start()
    running = asyncio.create_task(proxy.serve())
    # Started after the proxy, so its signal handlers are the ones installed: a signal stops it, and so the rest.
    chatting = asyncio.create_task(chat.serve()) if chat is not None else None
    try:
        await asyncio.wait([running, dash_done, *([chatting] if chatting else [])], return_when=asyncio.FIRST_COMPLETED)
    finally:
        # Signals reach the main thread only (uvicorn installs no handlers elsewhere): stop the dashboard from here.
        proxy.should_exit = dashboard.should_exit = True
        if chat is not None:
            chat.should_exit = True
        await asyncio.gather(running, *([chatting] if chatting else []), return_exceptions=True)
        await asyncio.to_thread(dash_thread.join, 30)
        for t in background:
            t.cancel()
        await gw.aclose()


MAINTENANCE_EVERY_S = 6 * 3600
RECRAWL_CHECK_S = 3600


async def _maintenance(conn, cfg: Config, gw_db=None):
    """`conn` is this task's own: each step runs on a worker thread, as a big retention delete would stall the loop.
    The loop wakes hourly for the chatbots' daily recrawl; the other steps keep their 6 h cadence."""
    last = None
    while True:
        if last is None or time.monotonic() - last >= MAINTENANCE_EVERY_S:
            last = time.monotonic()
            # Each task on its own, so one failing does not skip the other.
            try:
                removed = await asyncio.to_thread(db.cleanup, conn, cfg.retention_days, cfg.keep_usage)
                if any(removed.values()):
                    logger.info("retention cleanup: %s", removed)
            except Exception:
                logger.exception("retention cleanup failed")
            try:
                done = await asyncio.to_thread(estimates.refresh_if_due, conn, cfg)
                if done:
                    logger.info("usage estimates refreshed: %s", done)
            except Exception:
                logger.exception("usage estimates refresh failed")
            try:
                cleared = await asyncio.to_thread(orders.clear_old_ips, conn)
                if cleared:
                    logger.info("cleared the IP of %d orders older than 30 days", cleared)
            except Exception:
                logger.exception("clearing old order IPs failed")
        if gw_db is not None and cfg.chatbots.enabled:
            await _recrawl_due(gw_db)
        await asyncio.sleep(RECRAWL_CHECK_S)


async def _recrawl_due(gw_db):
    """Chatbots design: a bot that is on is crawled again each day, one at a time, each in its own try."""
    from .chatbots import crawl
    try:
        ids = await gw_db.run(crawl.due, time.time())
    except Exception:
        logger.exception("listing the chatbots due for a recrawl failed")
        return
    for bot_id in ids:
        try:
            # Checked again right before: a crawl started from the dashboard meanwhile must not be duplicated.
            if bot_id not in await gw_db.run(crawl.due, time.time()):
                continue
            r = await crawl.run(gw_db, bot_id)
            logger.info("recrawled chatbot %d: %s", bot_id, r["status"])
        except Exception:
            logger.exception("recrawling chatbot %d failed", bot_id)


RECONCILE_EVERY_S = 300


async def _reconcile_payments(conn, cfg: Config, http=None):
    """Payments design, section 4 (Expiry): settle payments left `started`, every few minutes."""
    while True:
        await _reconcile_once(conn, cfg, http)
        await asyncio.sleep(RECONCILE_EVERY_S)


async def _reconcile_once(conn, cfg: Config, http=None):
    try:
        out = await payments.reconcile(conn, cfg)
    except Exception:
        logger.exception("reconciling payments failed")
        return
    if any(v for k, v in out.items() if k != "changed"):
        logger.info("reconciled unfinished payments: %s", out)
    if cfg.email is not None:
        for pid in out["changed"]:   # each moved to paid/paid_unfulfilled by this run only: mail once
            await payments.send_mails(conn, cfg, pid)
    if http is not None:
        for pid in out["changed"]:   # a bot order's buyer hears it in Telegram too (Telegram bot design, 6.6)
            await telegram.after_payment(conn, cfg, http, pid)


def main(argv=None):
    p = argparse.ArgumentParser(prog="claude-proxy", description="Shared-subscription gateway for Claude Code")
    p.add_argument("--config", help="TOML config file (or CLAUDE_PROXY_CONFIG)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("keygen", help="print a new credential encryption key").set_defaults(func=cmd_keygen)
    s = sub.add_parser("init", help="create the database and the admin account")
    s.add_argument("--admin-name", default="admin")
    s.set_defaults(func=cmd_init)
    s = sub.add_parser("login", help="link a Claude subscription (OAuth, PKCE); repeat per --account")
    s.add_argument("--account", default="default", help="subscription account label, e.g. 'default' or 'second'")
    s.add_argument("--print-url", action="store_true", help="print the URL and exit; finish with --code")
    s.add_argument("--code", help="finish a login started with --print-url")
    s.set_defaults(func=cmd_login)
    sub.add_parser("status", help="credential, quota and route health").set_defaults(func=cmd_status)
    ac = sub.add_parser("account", help="manage linked subscription accounts").add_subparsers(dest="sub", required=True)
    ac.add_parser("list", help="list linked subscription accounts").set_defaults(func=cmd_account_list)
    s = ac.add_parser("remove", help="remove a linked subscription account (refuses the last one)")
    s.add_argument("account"); s.set_defaults(func=cmd_account_remove)
    sub.add_parser("serve", help="run the proxy and dashboard listeners").set_defaults(func=cmd_serve)

    u = sub.add_parser("user").add_subparsers(dest="sub", required=True)
    s = u.add_parser("add"); s.add_argument("name"); s.add_argument("--role", choices=["user", "admin"], default="user"); s.set_defaults(func=cmd_user_add)
    u.add_parser("list").set_defaults(func=cmd_user_list)
    s = u.add_parser("rotate"); s.add_argument("user"); s.set_defaults(func=cmd_user_rotate)
    s = u.add_parser("routes-key", help="issue, replace or --remove a user's OpenCode key (third-party models only)")
    s.add_argument("user"); s.add_argument("--remove", action="store_true"); s.set_defaults(func=cmd_user_routes_key)
    for action in ("enable", "disable", "revoke"):
        s = u.add_parser(action); s.add_argument("user"); s.set_defaults(func=cmd_user_state, action=action)
    s = u.add_parser("rename"); s.add_argument("user"); s.add_argument("new"); s.set_defaults(func=cmd_user_rename)
    s = u.add_parser("delete", help="remove a revoked user and their usage history"); s.add_argument("user"); s.add_argument("--yes", action="store_true", help="skip the typed confirmation"); s.set_defaults(func=cmd_user_delete)
    s = u.add_parser("passwd", help="change an admin's dashboard password"); s.add_argument("user"); s.set_defaults(func=cmd_user_passwd)

    lm = sub.add_parser("limit").add_subparsers(dest="sub", required=True)
    s = lm.add_parser("set")
    s.add_argument("user"); s.add_argument("kind", choices=limits.KINDS); s.add_argument("value")
    s.add_argument("--unit"); s.add_argument("--scope", default="*", help="model glob, e.g. 'claude-opus-*'")
    s.set_defaults(func=cmd_limit_set)
    s = lm.add_parser("clear"); s.add_argument("user"); s.add_argument("kind"); s.add_argument("--scope", default="*"); s.set_defaults(func=cmd_limit_clear)
    s = lm.add_parser("list"); s.add_argument("user", nargs="?"); s.set_defaults(func=cmd_limit_list)

    tgp = sub.add_parser("telegram", help="the Telegram bot").add_subparsers(dest="sub", required=True)
    tgp.add_parser("set-webhook", help="point the bot at this gateway's dashboard_url (the live gateway only)").set_defaults(func=cmd_telegram_set_webhook)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        cfg = Config.load(args.config)
    except ConfigError as e:
        sys.exit(str(e))
    try:
        args.func(args, cfg)
    except CredentialKeyMissing as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
