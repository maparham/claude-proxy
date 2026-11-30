"""Site chatbots (design 2026-11-29), Task 5: the bot gate in passkeys.evaluate, the bot cap, the daily cap and visitor limits."""
import datetime
import zoneinfo

from claude_proxy import limits, passkeys, tickets
from claude_proxy.chatbots import gate, store
from claude_proxy.config import LimitsConfig
from tests.test_pass_keys import MSG, SONNET, env, pk_row  # noqa: F401  (env is a fixture)
from tests.test_tickets_limits import NOW as TNOW, fresh
from tests.tickets_helpers import seeded

SITE = {"name": "Blog", "site_url": "https://example.com"}


def _bot(conn, cfg, uid, **kw):
    return store.create(conn, cfg, uid, {**SITE, **kw})


def test_inflight_invariant():
    assert passkeys.BOT_MAX_INFLIGHT + passkeys.PASS_KEY_MAX_INFLIGHT < LimitsConfig().max_inflight


def test_bot_inflight_cap(env):
    conn, cfg, ids, t = env
    d = passkeys.evaluate(conn, cfg, ids["alice"], SONNET, MSG, inflight=2, bot=True, bot_inflight=2, now=TNOW)
    assert (d.status, d.kind, d.retry_after) == (429, "chatbot_inflight", 1) == (429, passkeys.REJECT_BOT_INFLIGHT, 1)
    assert d.body["error"]["type"] == "rate_limit_error"
    assert passkeys.evaluate(conn, cfg, ids["alice"], SONNET, MSG, inflight=1, bot=True, bot_inflight=1, now=TNOW) is None


def test_bot_rpm_own_budget(env):
    conn, cfg, ids, t = env
    uid = ids["alice"]
    app_kid, _ = passkeys.create_key(conn, uid, "Desktop")
    bot = _bot(conn, cfg, uid)
    for _ in range(60):
        pk_row(conn, uid, app_kid, TNOW - 5, t["id"])
    # The apps are at their rpm, and at their in-flight cap: a bot is still served.
    assert passkeys.evaluate(conn, cfg, uid, SONNET, MSG, now=TNOW).kind == passkeys.REJECT_RPM
    assert passkeys.evaluate(conn, cfg, uid, SONNET, MSG, pass_inflight=4, pass_metered_inflight=4, bot=True, now=TNOW) is None
    for _ in range(29):
        pk_row(conn, uid, bot["pass_key_id"], TNOW - 5, t["id"])
    pk_row(conn, uid, bot["pass_key_id"], TNOW - 5, t["id"], rejected_by="chatbot_inflight")   # a refused one does not count
    pk_row(conn, uid, bot["pass_key_id"], TNOW - 120, t["id"])                                 # nor one older than a minute
    assert passkeys.evaluate(conn, cfg, uid, SONNET, MSG, bot=True, now=TNOW) is None
    d = passkeys.evaluate(conn, cfg, uid, SONNET, MSG, inflight=1, bot=True, bot_inflight=1, now=TNOW)
    assert (d.status, d.kind, d.retry_after) == (429, "chatbot_rpm", 60) == (429, passkeys.REJECT_BOT_RPM, 60)


def test_app_rpm_ignores_bot_rows(env):
    conn, cfg, ids, t = env
    uid = ids["alice"]
    bot = _bot(conn, cfg, uid)
    for _ in range(30):
        pk_row(conn, uid, bot["pass_key_id"], TNOW - 5, t["id"])
    assert passkeys.evaluate(conn, cfg, uid, SONNET, MSG, bot=True, now=TNOW).kind == passkeys.REJECT_BOT_RPM
    assert passkeys.evaluate(conn, cfg, uid, SONNET, MSG, now=TNOW) is None
    app_kid, _ = passkeys.create_key(conn, uid, "Desktop")
    for _ in range(30):   # app rows still count against the apps
        pk_row(conn, uid, app_kid, TNOW - 5, t["id"])
    assert passkeys.evaluate(conn, cfg, uid, SONNET, MSG, pass_inflight=30, now=TNOW).kind == passkeys.REJECT_RPM


def test_bot_no_pass(db):
    conn, cfg, ids = seeded(db)
    d = passkeys.evaluate(conn, cfg, ids["alice"], SONNET, MSG, bot=True, now=TNOW)
    assert d.status == 403 and d.kind == passkeys.NO_PASS


def test_bot_route_refused(env):
    from claude_proxy.config import Route
    conn, cfg, ids, t = env
    cfg.routes.append(Route(name="meta", base_url="http://m", api_key_env="M", models=["muse-*"]))
    d = passkeys.evaluate(conn, cfg, ids["alice"], "muse-spark", MSG, bot=True, now=TNOW)
    assert d.status == 403 and d.kind == passkeys.REJECT_ROUTE


def test_bot_pass_limits_apply(env):
    conn, cfg, ids, t = env
    uid = ids["alice"]
    bot = _bot(conn, cfg, uid)
    pk_row(conn, uid, bot["pass_key_id"], TNOW - 200, t["id"], i=1000)
    fresh(conn, TNOW - 100, util5=6)
    assert limits.evaluate(conn, cfg, uid, SONNET, MSG, now=TNOW).kind == "share_5h"   # bot use stops Claude Code too
    assert passkeys.evaluate(conn, cfg, uid, SONNET, MSG, bot=True, now=TNOW).kind == "share_5h"


def test_bot_rows_count_on_pass(env):
    conn, cfg, ids, t = env
    uid = ids["alice"]
    bot = _bot(conn, cfg, uid)
    tk = next(r for r in tickets.running(conn, uid, TNOW) if r["id"] == t["id"])
    before = {s.kind: s.current for s in limits.pass_states(conn, cfg, tk, TNOW)}
    # The row a served bot request writes (as app.record does for a pass-key request): no API key, the bot's pass key,
    # the running pass.
    conn.execute("INSERT INTO requests(user_id, started_at, ended_at, method, path, provider, model, input_tokens, output_tokens, "
                 "ticket_id, pass_key_id, api_key_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)",
                 (uid, TNOW - 61, TNOW - 60, "POST", MSG, "anthropic", SONNET, 5000, 100, t["id"], bot["pass_key_id"]))
    fresh(conn, TNOW - 30, util5=6)   # Anthropic reports the rise the row moved
    after = {s.kind: s.current for s in limits.pass_states(conn, cfg, tk, TNOW)}
    assert after["share_5h"] > before["share_5h"] == 0


class _St:
    def __init__(self, kind, current, limit, resets_at=None):
        self.kind, self.current, self.limit, self.resets_at = kind, current, limit, resets_at


def test_bot_cap_5h(env, monkeypatch):
    conn, cfg, ids, t = env
    uid = ids["alice"]
    bot = _bot(conn, cfg, uid, cap_pct=30)
    other = _bot(conn, cfg, uid, name="Other")
    tk = {"id": t["id"], "account": "default", "user_id": uid}
    monkeypatch.setattr(limits, "serving", lambda *a, **k: (tk, [_St("share_5h", 10.0, 10.0, TNOW + 3500),
                                                                 _St("share_7d", 10.0, 100.0)]))
    pk_row(conn, uid, bot["pass_key_id"], TNOW - 100, t["id"], i=310)
    pk_row(conn, uid, other["pass_key_id"], TNOW - 100, t["id"], i=290)   # another bot's use is not this bot's
    pk_row(conn, uid, None, TNOW - 100, t["id"], i=400)
    pk_row(conn, uid, bot["pass_key_id"], TNOW - 6 * 3600, t["id"], i=5000)  # before the 5-hour window
    # 5 h: 10 x 310/1000 = 3.1 >= 3.0. 7 d: 10 x 5310/6000 = 8.85, under 30 of 100.
    assert gate.bot_cap_reason(conn, cfg, bot, TNOW) == "cap_5h"
    assert gate.pass_use(conn, cfg, bot, TNOW) == {"pct_5h": 31.0, "pct_7d": 8.8}   # the dashboard's numbers, same math
    conn.execute("UPDATE requests SET input_tokens=290 WHERE pass_key_id=? AND input_tokens=310", (bot["pass_key_id"],))
    conn.execute("UPDATE requests SET input_tokens=310 WHERE pass_key_id=? AND input_tokens=290", (other["pass_key_id"],))
    assert gate.bot_cap_reason(conn, cfg, bot, TNOW) is None
    # 7 d: the old row counts in the week.
    monkeypatch.setattr(limits, "serving", lambda *a, **k: (tk, [_St("share_5h", 10.0, 10.0, TNOW + 3500),
                                                                 _St("share_7d", 10.0, 20.0)]))
    assert gate.bot_cap_reason(conn, cfg, bot, TNOW) == "cap_7d"
    monkeypatch.setattr(limits, "serving", lambda *a, **k: (None, []))
    assert gate.bot_cap_reason(conn, cfg, bot, TNOW) is None
    assert gate.pass_use(conn, cfg, bot, TNOW) == {"pct_5h": None, "pct_7d": None}


def test_bot_cap_real_pass(env):
    conn, cfg, ids, t = env
    bot = _bot(conn, cfg, ids["alice"])
    assert gate.bot_cap_reason(conn, cfg, bot, TNOW) is None   # nothing used yet


def _conv(conn, bot_id, cid, ip_h="h"):
    conn.execute("INSERT INTO chatbot_conversations(id, bot_id, started_at, last_at, ip_hash) VALUES(?,?,0,0,?)", (cid, bot_id, ip_h))


def _msg(conn, cid, at, role="user", ip_h="h"):
    conn.execute("INSERT INTO chatbot_messages(conversation_id, role, text, at, ip_hash) VALUES(?,?,?,?,?)", (cid, role, "hi", int(at), ip_h))


def test_daily_reason_owner_tz(env):
    conn, cfg, ids, t = env
    bot = _bot(conn, cfg, ids["alice"], tz="Europe/Vienna", daily_cap=3)
    vienna = zoneinfo.ZoneInfo("Europe/Vienna")
    local = datetime.datetime.fromtimestamp(TNOW, vienna)
    midnight = datetime.datetime(local.year, local.month, local.day, tzinfo=vienna).timestamp()
    _conv(conn, bot["id"], "c1")
    _msg(conn, "c1", midnight - 1)          # yesterday, Vienna time (today in UTC up to 1 h earlier)
    _msg(conn, "c1", midnight + 10)
    _msg(conn, "c1", midnight + 20)
    _msg(conn, "c1", midnight + 30, role="assistant")
    assert gate.daily_reason(conn, bot, TNOW) is None
    _msg(conn, "c1", midnight + 40)
    assert gate.daily_reason(conn, bot, TNOW) == "daily"
    # UTC midnight is an hour after Vienna's: in UTC (also the fallback for a bad zone) these came yesterday.
    assert gate.daily_reason(conn, {**bot, "tz": "UTC"}, TNOW) is None
    assert gate.daily_reason(conn, {**bot, "tz": "Nowhere/Bad"}, TNOW) is None


def test_ip_key_v6_slash64():
    assert gate.ip_key("2001:db8::1") == gate.ip_key("2001:db8::ffff") == gate.ip_key("2001:db8:0:0:abcd::1")
    assert gate.ip_key("2001:db8:0:1::1") != gate.ip_key("2001:db8::1")
    assert gate.ip_key("203.0.113.7") == "203.0.113.7"
    s = b"k" * 32
    assert gate.ip_hash(s, "2001:db8::1", TNOW) == gate.ip_hash(s, "2001:db8::2", TNOW)
    assert len(gate.ip_hash(s, "203.0.113.7", TNOW)) == 32
    assert gate.ip_hash(s, "203.0.113.7", TNOW) != gate.ip_hash(s, "203.0.113.7", TNOW + 86400)   # salted per UTC day


def test_visitor_limits(env):
    conn, cfg, ids, t = env
    bot = _bot(conn, cfg, ids["alice"])
    _conv(conn, bot["id"], "c1", "ipA")
    for k in range(6):
        _msg(conn, "c1", TNOW - 50 + k, ip_h="ipA")
    assert gate.visitor_reason(conn, "c1", "ipA", TNOW) == "minute"
    _conv(conn, bot["id"], "c2", "ipA")
    assert gate.visitor_reason(conn, "c2", "ipA", TNOW) == "minute"     # the same IP in another conversation
    assert gate.visitor_reason(conn, "c2", "ipB", TNOW) is None
    assert gate.visitor_reason(conn, "c1", "ipA", TNOW + 61) is None
    # A day: 60 from one IP across conversations.
    for k in range(54):
        _msg(conn, "c2", TNOW - 3600 - k * 60, ip_h="ipA")
    assert gate.visitor_reason(conn, "c3", "ipA", TNOW + 61) == "day"
    assert gate.visitor_reason(conn, "c3", "ipA", TNOW + 86400) is None
    # A full conversation: 40 user messages, whenever they came; checked first.
    _conv(conn, bot["id"], "c4", "ipC")
    for k in range(40):
        _msg(conn, "c4", TNOW - 2 * 86400 - k * 600, ip_h="ipC")
    _msg(conn, "c4", TNOW - 10, role="assistant", ip_h=None)
    assert gate.visitor_reason(conn, "c4", "ipC", TNOW) == "conversation_full"
    conn.execute("DELETE FROM chatbot_messages WHERE id=(SELECT MAX(id) FROM chatbot_messages WHERE conversation_id='c4' AND role='user')")
    assert gate.visitor_reason(conn, "c4", "ipC", TNOW) is None
    for k in range(6):
        _msg(conn, "c1", TNOW - 30, ip_h="ipA")
    assert gate.visitor_reason(conn, "c1", "ipA", TNOW) == "minute"


def test_secret_made_once(db):
    conn = db[1]
    s = gate.secret(conn)
    assert isinstance(s, bytes) and len(s) == 32
    assert gate.secret(conn) == s
    assert conn.execute("SELECT COUNT(*) FROM settings WHERE key='chatbot_secret'").fetchone()[0] == 1
