"""Bots, their hidden pass keys, and their conversations. Each bot answers on its own pass app key (a `pass_keys` row
with `chatbot_id`), whose raw value is never kept: the gateway builds the bot's principal from the row (`principal`)."""
from __future__ import annotations

import ipaddress
import json
import re
import secrets
import time
import zoneinfo
from urllib.parse import urlsplit

from .. import db
from . import CAP_PCT_DEFAULT, DAILY_CAP_DEFAULT, MAX_BOTS, ChatbotError

_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_MODEL = re.compile(r"^claude-[A-Za-z0-9._-]+$")
_FIELDS = ("name", "site_url", "origins", "instructions", "greeting", "color", "model", "cap_pct", "daily_cap", "tz")


def _origin(url: str, what: str, *, bare: bool) -> str:
    try:
        p = urlsplit((url or "").strip())
        port = p.port
    except ValueError:
        raise ChatbotError(f"{what} is not a valid https address.") from None
    if p.scheme != "https" or not p.hostname or p.username or p.password:
        raise ChatbotError(f"{what} must be an https address with a host.")
    if bare and (p.path or p.query or p.fragment):
        raise ChatbotError(f"{what} must be just https://host, without a path.")
    host = p.hostname.lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ChatbotError(f"{what} must be a domain name, not an IP address.")
    return f"https://{host}" + (f":{port}" if port and port != 443 else "")   # browsers send Origin without :443


def _clean(cfg, f: dict, base: dict | None) -> dict:
    """The validated values for the fields present in `f` (all of them, with defaults, when `base` is None)."""
    out: dict = {}
    if base is None or "name" in f:
        name = str(f.get("name") or "").strip()
        if not 1 <= len(name) <= 64:
            raise ChatbotError("Name the bot in 1-64 characters.")
        out["name"] = name
    if base is None or "site_url" in f:
        site = str(f.get("site_url") or "").strip()
        _origin(site, "The site address", bare=False)
        out["site_url"] = site
    if "origins" in f or base is None:
        origins = f.get("origins")
        if not origins:
            o = _origin(out.get("site_url") or base["site_url"], "The site address", bare=False)
            host = o[len("https://"):]
            twin = host[4:] if host.startswith("www.") else "www." + host
            origins = [o, "https://" + twin]
        if not isinstance(origins, (list, tuple)) or not 1 <= len(origins) <= 5:
            raise ChatbotError("Allow 1-5 site origins.")
        seen: list[str] = []
        for o in origins:
            o = _origin(str(o), "An allowed origin", bare=True)
            if o not in seen:
                seen.append(o)
        out["origins"] = seen
    for key, limit, label in (("instructions", 2000, "Instructions"), ("greeting", 300, "The greeting")):
        if key in f or base is None:
            v = str(f.get(key) or "")
            if len(v) > limit:
                raise ChatbotError(f"{label} may be at most {limit} characters.")
            out[key] = v
    if "color" in f or base is None:
        v = str(f.get("color") or "")
        if v and not _COLOR.match(v):
            raise ChatbotError("The color must look like #1a2b3c.")
        out["color"] = v
    if "model" in f or base is None:
        v = str(f.get("model") or "").strip()
        if v and (not _MODEL.match(v) or cfg.route_for(v) is not None):
            raise ChatbotError("The model must be a Claude model (claude-...), not a route.")
        out["model"] = v
    if "cap_pct" in f or base is None:
        try:
            v = float(f.get("cap_pct", CAP_PCT_DEFAULT))
        except (TypeError, ValueError):
            raise ChatbotError("The pass share must be a number from 5 to 100.") from None
        if not 5 <= v <= 100:
            raise ChatbotError("The pass share must be from 5 to 100 percent.")
        out["cap_pct"] = v
    if "daily_cap" in f or base is None:
        try:
            v = int(f.get("daily_cap", DAILY_CAP_DEFAULT))
        except (TypeError, ValueError):
            raise ChatbotError("The daily message cap must be a whole number from 1 to 10000.") from None
        if not 1 <= v <= 10000:
            raise ChatbotError("The daily message cap must be from 1 to 10000.")
        out["daily_cap"] = v
    if "tz" in f or base is None:
        v = str(f.get("tz") or "UTC")
        try:
            zoneinfo.ZoneInfo(v)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
            raise ChatbotError("Unknown time zone.") from None
        out["tz"] = v
    return out


def _row(r) -> dict:
    d = dict(r)
    d["origins"] = json.loads(d.pop("origins_json") or "[]")
    d["verified"] = json.loads(d.pop("verified_json") or "[]")
    return d


def get(conn, bot_id: int) -> dict | None:
    r = conn.execute("SELECT * FROM chatbots WHERE id=?", (bot_id,)).fetchone()
    return _row(r) if r else None


def by_public_id(conn, public_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM chatbots WHERE public_id=?", (public_id,)).fetchone()
    return _row(r) if r else None


def for_user(conn, user_id: int) -> list[dict]:
    return [_row(r) for r in conn.execute("SELECT * FROM chatbots WHERE user_id=? ORDER BY id", (user_id,))]


def _owned(conn, bot_id: int, user_id: int) -> dict:
    bot = get(conn, bot_id)
    if bot is None or bot["user_id"] != user_id:
        raise ChatbotError("No such bot.", 404)
    return bot


def create(conn, cfg, user_id: int, fields: dict, actor: int | None = None) -> dict:
    v = _clean(cfg, fields, None)
    n = conn.execute("SELECT COUNT(*) FROM chatbots WHERE user_id=?", (user_id,)).fetchone()[0]
    if n >= MAX_BOTS:
        raise ChatbotError(f"You have {MAX_BOTS} bots already; delete one first.")
    now = int(time.time())
    _raw, h, prefix = db.generate_virtual_key(db.PASS_KEY_PREFIX)   # the raw key is discarded: never shown, never used
    key_id = conn.execute("INSERT INTO pass_keys(user_id, key_hash, key_prefix, label, created_at) VALUES(?,?,?,?,?)",
                          (user_id, h, prefix, f"Chatbot: {v['name']}", now)).lastrowid
    bot_id = conn.execute(
        "INSERT INTO chatbots(user_id, public_id, name, site_url, origins_json, instructions, greeting, color, model, cap_pct, "
        "daily_cap, tz, enabled, owner_token, verified_json, pass_key_id, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,?,'[]',?,?,?)",
        (user_id, "cb_" + secrets.token_urlsafe(12), v["name"], v["site_url"], json.dumps(v["origins"]), v["instructions"],
         v["greeting"], v["color"], v["model"], v["cap_pct"], v["daily_cap"], v["tz"], secrets.token_hex(16), key_id,
         now, now)).lastrowid
    conn.execute("UPDATE pass_keys SET chatbot_id=? WHERE id=?", (bot_id, key_id))
    db.audit(conn, actor if actor is not None else user_id, "chatbot_add", db._user_name(conn, user_id),
             {"bot_id": bot_id, "name": v["name"]})
    return get(conn, bot_id)


def update(conn, cfg, bot_id: int, user_id: int, fields: dict, actor: int | None = None) -> dict:
    bot = _owned(conn, bot_id, user_id)
    v = _clean(cfg, {k: x for k, x in fields.items() if k in _FIELDS}, bot)
    if not v:
        return bot
    sets, args = [], []
    for k, x in v.items():
        if k == "origins":
            sets.append("origins_json=?")
            args.append(json.dumps(x))
            # An origin dropped from the list loses its verification.
            sets.append("verified_json=?")
            args.append(json.dumps([o for o in bot["verified"] if o in x]))
        else:
            sets.append(f"{k}=?")
            args.append(x)
    conn.execute(f"UPDATE chatbots SET {', '.join(sets)}, updated_at=? WHERE id=?", (*args, int(time.time()), bot_id))
    if "name" in v:
        conn.execute("UPDATE pass_keys SET label=? WHERE id=?", (f"Chatbot: {v['name']}", bot["pass_key_id"]))
    db.audit(conn, actor if actor is not None else user_id, "chatbot_edit", db._user_name(conn, user_id),
             {"bot_id": bot_id, "fields": sorted(v)})
    return get(conn, bot_id)


def delete(conn, bot_id: int, user_id: int, actor: int | None = None) -> bool:
    bot = get(conn, bot_id)
    if bot is None or bot["user_id"] != user_id:
        return False
    conn.execute("UPDATE pass_keys SET revoked_at=? WHERE chatbot_id=? AND revoked_at IS NULL", (int(time.time()), bot_id))
    conn.execute("DELETE FROM chatbots WHERE id=?", (bot_id,))   # crawls, pages, conversations and messages cascade
    db.audit(conn, actor if actor is not None else user_id, "chatbot_delete", db._user_name(conn, user_id),
             {"bot_id": bot_id, "name": bot["name"]})
    return True


def principal(conn, bot: dict) -> dict | None:
    """The owner as the gateway sees a pass-key request: never admin powers. None when the key is revoked or the owner is off."""
    k = conn.execute("SELECT id FROM pass_keys WHERE id=? AND chatbot_id=? AND revoked_at IS NULL",
                     (bot["pass_key_id"], bot["id"])).fetchone()
    u = conn.execute("SELECT * FROM users WHERE id=?", (bot["user_id"],)).fetchone()
    if k is None or u is None or not u["enabled"] or u["revoked_at"] is not None:
        return None
    return {**dict(u), "key_scope": "pass", "role": "user", "pass_key_id": k["id"], "chatbot_id": bot["id"]}


def set_enabled(conn, bot_id: int, user_id: int, on: bool, actor: int | None = None) -> dict:
    bot = _owned(conn, bot_id, user_id)
    if on:
        missing = [o for o in bot["origins"] if o not in bot["verified"]]
        if missing:
            raise ChatbotError("Verify every allowed origin first: " + ", ".join(missing) + ".")
        if bot["active_crawl_id"] is None:
            raise ChatbotError("The site has not been read yet; wait for a crawl to finish.")
    conn.execute("UPDATE chatbots SET enabled=?, updated_at=? WHERE id=?", (1 if on else 0, int(time.time()), bot_id))
    db.audit(conn, actor if actor is not None else user_id, "chatbot_on" if on else "chatbot_off",
             db._user_name(conn, user_id), {"bot_id": bot_id})
    return get(conn, bot_id)


def set_verified(conn, bot_id: int, user_id: int, passed: list[str], actor: int | None = None) -> dict:
    """Keep `passed` (the origins whose ownership token was found) as the bot's verified set. A bot that is on while an
    origin of its fails is turned off, as a crawl does."""
    bot = _owned(conn, bot_id, user_id)
    passed = [o for o in bot["origins"] if o in passed]
    conn.execute("UPDATE chatbots SET verified_json=?, updated_at=? WHERE id=?", (json.dumps(passed), int(time.time()), bot_id))
    db.audit(conn, actor if actor is not None else user_id, "chatbot_verify", db._user_name(conn, user_id),
             {"bot_id": bot_id, "verified": passed})
    if bot["enabled"] and len(passed) < len(bot["origins"]):
        note_refusal(conn, bot_id, "unverified", time.time())   # the owner sees why it went off
        return set_enabled(conn, bot_id, user_id, False, actor)
    return get(conn, bot_id)


def note_refusal(conn, bot_id: int, reason: str, now: float) -> None:
    conn.execute("UPDATE chatbots SET last_refusal=?, last_refusal_at=? WHERE id=?", (reason, int(now), bot_id))


def start_conversation(conn, bot_id: int, page_url: str, ip_hash: str, now: float) -> str:
    cid = secrets.token_hex(16)
    conn.execute("INSERT INTO chatbot_conversations(id, bot_id, started_at, last_at, page_url, ip_hash) VALUES(?,?,?,?,?,?)",
                 (cid, bot_id, int(now), int(now), page_url, ip_hash))
    return cid


def add_message(conn, conversation_id: str, role: str, text: str, now: float, ip_hash: str | None, cut: bool = False) -> bool:
    """False, saving nothing, when the conversation is gone (its bot deleted mid-reply). One statement checks and
    inserts, so a delete cannot fall between them."""
    if not conn.execute("INSERT INTO chatbot_messages(conversation_id, role, text, at, cut, ip_hash) "
                        "SELECT ?,?,?,?,?,? WHERE EXISTS (SELECT 1 FROM chatbot_conversations WHERE id=?)",
                        (conversation_id, role, text, int(now), 1 if cut else 0, ip_hash, conversation_id)).rowcount:
        return False
    conn.execute("UPDATE chatbot_conversations SET messages=messages+1, last_at=? WHERE id=?", (int(now), conversation_id))
    return True


def history(conn, conversation_id: str, turns: int = 20) -> list[dict]:
    """The last `turns` messages with text, oldest first, as {role, text, cut}: a reply cut off before any text is
    left out, as the model was never shown it."""
    rows = conn.execute("SELECT role, text, cut FROM chatbot_messages WHERE conversation_id=? AND text!='' "
                        "ORDER BY id DESC LIMIT ?", (conversation_id, turns)).fetchall()
    return [{"role": r["role"], "text": r["text"], "cut": bool(r["cut"])} for r in reversed(rows)]


def transcripts(conn, bot_id: int, since: float) -> list[dict]:
    rows = conn.execute("SELECT id, started_at, last_at, page_url, messages FROM chatbot_conversations "
                        "WHERE bot_id=? AND last_at>=? ORDER BY last_at DESC, id", (bot_id, int(since)))
    return [dict(r) for r in rows]


def transcript(conn, conversation_id: str) -> list[dict]:
    rows = conn.execute("SELECT role, text, at, cut FROM chatbot_messages WHERE conversation_id=? ORDER BY id", (conversation_id,))
    return [{"role": r["role"], "text": r["text"], "at": r["at"], "cut": bool(r["cut"])} for r in rows]
