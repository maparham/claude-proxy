"""The checks a visitor's message passes before it reaches passkeys.evaluate (design 2026-11-29, 4.4): the bot's cap on
its share of the pass, its daily message cap, and the per-conversation and per-IP visitor limits. Each returns a reason
(for the owner's dashboard; visitors only ever see the fixed unavailable or busy line) or None."""
from __future__ import annotations

import datetime
import hashlib
import hmac
import ipaddress
import secrets
import zoneinfo

from .. import limits, tickets
from ..capacity import _weighted_since

HOUR = 3600
DAY = 86400
VISITOR_PER_MINUTE = 6
VISITOR_PER_DAY = 60
CONVERSATION_MAX = 40
SECRET_KEY = "chatbot_secret"


def _bot_points(conn, cfg, bot: dict, now: float):
    """(reason, the bot's points or None when the pass used nothing in the window, the window's limit) for each of the
    serving pass's 5-hour and weekly limits. The bot's points are the pass's measured use times the bot's part of the
    pass's weighted tokens in the same window. Nothing without a serving pass."""
    t, sts = limits.serving(conn, cfg, bot["user_id"], now)
    if t is None:
        return
    for st in sts:
        if st.current is None or st.limit is None or st.kind not in ("share_5h", "share_7d"):
            continue
        if st.kind == "share_5h":
            since, reason = (st.resets_at or now) - 5 * HOUR, "cap_5h"
        else:
            week = tickets.week_bounds(conn, cfg, now, account=t["account"])
            if week is None:
                continue
            since, reason = week[0], "cap_7d"
        whole = _weighted_since(conn, cfg, bot["user_id"], since, now, ticket_id=t["id"])
        if whole <= 0:
            yield reason, None, st.limit
            continue
        mine = _weighted_since(conn, cfg, bot["user_id"], since, now, ticket_id=t["id"], pass_key_id=bot["pass_key_id"])
        yield reason, st.current * mine / whole, st.limit


def bot_cap_reason(conn, cfg, bot: dict, now: float) -> str | None:
    """"cap_5h" / "cap_7d" when the bot's key has used cap_pct % of the serving pass's 5-hour or weekly limit. None
    without a serving pass (the gate refuses it then)."""
    for reason, used, limit in _bot_points(conn, cfg, bot, now):
        if used is not None and used >= bot["cap_pct"] / 100 * limit:
            return reason
    return None


def pass_use(conn, cfg, bot: dict, now: float) -> dict:
    """The bot's use of the serving pass, {pct_5h, pct_7d}: percent of each limit (None without a serving pass or that
    limit), for the owner to read against the bot's cap_pct."""
    out = {"pct_5h": None, "pct_7d": None}
    for reason, used, limit in _bot_points(conn, cfg, bot, now):
        out["pct_" + reason[len("cap_"):]] = round(100 * (used or 0) / limit, 1) if limit > 0 else None
    return out


def _zone(tz: str | None) -> datetime.tzinfo:
    try:
        return zoneinfo.ZoneInfo(tz) if tz else datetime.timezone.utc
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        return datetime.timezone.utc


def daily_reason(conn, bot: dict, now: float) -> str | None:
    """"daily" when the bot's visitors sent `daily_cap` messages since midnight in the owner's time zone."""
    return "daily" if messages_today(conn, bot, now) >= bot["daily_cap"] else None


def messages_today(conn, bot: dict, now: float) -> int:
    """The visitors' messages to the bot since midnight in the owner's time zone."""
    zone = _zone(bot.get("tz"))
    local = datetime.datetime.fromtimestamp(now, zone)
    midnight = datetime.datetime(local.year, local.month, local.day, tzinfo=zone).timestamp()
    return conn.execute("SELECT COUNT(*) FROM chatbot_messages m JOIN chatbot_conversations c ON c.id=m.conversation_id "
                        "WHERE c.bot_id=? AND m.role='user' AND m.at>=?", (bot["id"], midnight)).fetchone()[0]


def ip_key(ip: str) -> str:
    """The address visitor limits count by: an IPv4 address as it is, an IPv6 one as its /64 (one subscriber's)."""
    try:
        a = ipaddress.ip_address(ip.strip())
    except ValueError:
        return ip.strip()
    if isinstance(a, ipaddress.IPv6Address):
        if a.ipv4_mapped is not None:
            return str(a.ipv4_mapped)
        return str(ipaddress.IPv6Network(f"{a}/64", strict=False))
    return str(a)


def ip_hash(secret: bytes, ip: str, now: float) -> str:
    """The visitor's address as kept: keyed and salted with the UTC day, so it links a day's messages and nothing more."""
    day = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%d")
    return hmac.new(secret, (day + ip_key(ip)).encode(), hashlib.sha256).hexdigest()[:32]


def visitor_reason(conn, conversation_id: str, ip_h: str, now: float) -> str | None:
    """"conversation_full" at CONVERSATION_MAX visitor messages, else "minute" / "day" when the conversation or the
    address sent VISITOR_PER_MINUTE in the last minute / VISITOR_PER_DAY in the last day."""
    full = conn.execute("SELECT COUNT(*) FROM chatbot_messages WHERE conversation_id=? AND role='user'",
                        (conversation_id,)).fetchone()[0]
    if full >= CONVERSATION_MAX:
        return "conversation_full"
    for window, cap, reason in ((60, VISITOR_PER_MINUTE, "minute"), (DAY, VISITOR_PER_DAY, "day")):
        for col, val in (("conversation_id", conversation_id), ("ip_hash", ip_h)):
            n = conn.execute(f"SELECT COUNT(*) FROM chatbot_messages WHERE {col}=? AND role='user' AND at>?",
                             (val, now - window)).fetchone()[0]
            if n >= cap:
                return reason
    return None


def secret(conn) -> bytes:
    """The chatbots' root key, 32 random bytes made once and kept in settings. The chat app derives its conversation
    token and visitor address keys from it (chatbots.public.derive_keys)."""
    conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (SECRET_KEY, secrets.token_hex(32)))
    return bytes.fromhex(conn.execute("SELECT value FROM settings WHERE key=?", (SECRET_KEY,)).fetchone()[0])
