import time

import pytest

from claude_proxy import db as dbm
from claude_proxy.config import Config, ConfigError

DAY = 86400


def _bot(conn, name="b", **kw):
    uid, _ = dbm.create_user(conn, f"u-{name}")
    now = int(time.time())
    return conn.execute(
        "INSERT INTO chatbots(user_id, public_id, name, site_url, created_at, updated_at, active_crawl_id) VALUES(?,?,?,?,?,?,?)",
        (uid, f"pub-{name}", name, "https://example.com", now, now, kw.get("active"))).lastrowid


def test_schema_has_chatbot_tables(db):
    _, conn = db
    for t in ("chatbots", "chatbot_crawls", "chatbot_pages", "chatbot_conversations", "chatbot_messages"):
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()
    assert "chatbot_id" in dbm._columns(conn, "pass_keys")


def test_cleanup_drops_old_conversations(db):
    _, conn = db
    bot = _bot(conn)
    now = int(time.time())
    for cid, age in (("old", 31), ("new", 29)):
        conn.execute("INSERT INTO chatbot_conversations(id, bot_id, started_at, last_at, messages) VALUES(?,?,?,?,1)",
                     (cid, bot, now - age * DAY, now - age * DAY))
        conn.execute("INSERT INTO chatbot_messages(conversation_id, role, text, at) VALUES(?, 'user', 'hi', ?)", (cid, now - age * DAY))
    out = dbm.cleanup(conn, 180)
    assert out["chatbot_conversations"] == 1
    assert conn.execute("SELECT COUNT(*) FROM chatbot_messages").fetchone()[0] == 1
    assert conn.execute("SELECT id FROM chatbot_conversations").fetchone()[0] == "new"


def test_cleanup_keeps_active_and_latest_crawl(db):
    _, conn = db
    bot = _bot(conn)
    ids = [conn.execute("INSERT INTO chatbot_crawls(bot_id, started_at, status) VALUES(?,?,'ok')", (bot, 1000 + i)).lastrowid
           for i in range(3)]
    for i in ids:
        conn.execute("INSERT INTO chatbot_pages(crawl_id, url) VALUES(?, 'https://example.com/')", (i,))
    conn.execute("UPDATE chatbots SET active_crawl_id=? WHERE id=?", (ids[0], bot))
    out = dbm.cleanup(conn, 180)
    assert out["chatbot_crawls"] == 1
    assert [r[0] for r in conn.execute("SELECT id FROM chatbot_crawls ORDER BY id")] == [ids[0], ids[2]]
    assert conn.execute("SELECT COUNT(*) FROM chatbot_pages WHERE crawl_id=?", (ids[1],)).fetchone()[0] == 0


def _load(tmp_path, body):
    p = tmp_path / "c.toml"
    p.write_text(body)
    return Config.load(str(p))


def test_config_chatbots_parsed(tmp_path):
    assert Config().chatbots.enabled is False and Config().chatbots.default_model == "claude-haiku-5-5"
    c = _load(tmp_path, '[chatbots]\nenabled = true\npublic_url = "https://bot.example.com"\nport = 18090\n').chatbots
    assert (c.enabled, c.public_url, c.port) == (True, "https://bot.example.com", 18090)
    with pytest.raises(ConfigError):
        _load(tmp_path, '[chatbots]\nenabled = true\npublic_url = "http://bot.example.com"\n')
    with pytest.raises(ConfigError):
        _load(tmp_path, '[chatbots]\nport = "x"\n')
    assert _load(tmp_path, '[chatbots]\npublic_url = "http://x"\n').chatbots.enabled is False


def test_config_chatbots_turnstile_site_key(tmp_path, caplog):
    assert Config().chatbots.turnstile_site_key == ""
    assert _load(tmp_path, '[chatbots]\nturnstile_site_key = "0xabc"\n').chatbots.turnstile_site_key == "0xabc"
    with pytest.raises(ConfigError):
        _load(tmp_path, '[chatbots]\nturnstile_site_key = 5\n')
    on = '[chatbots]\nenabled = true\npublic_url = "https://bot.example.com"\n'
    with caplog.at_level("WARNING"):
        _load(tmp_path, on)
    assert "turnstile_site_key" in caplog.text
    caplog.clear()
    with caplog.at_level("WARNING"):
        _load(tmp_path, on + 'turnstile_site_key = "0xabc"\n')
    assert "turnstile_site_key" not in caplog.text


# ---- the bot store (Task 2) ----
from claude_proxy import passkeys  # noqa: E402
from claude_proxy.chatbots import ChatbotError, MAX_BOTS, store  # noqa: E402

_F = {"name": "Shop bot", "site_url": "https://shop.example.com/"}


def _user(conn, name="owner", role="user"):
    uid, _ = dbm.create_user(conn, name, role=role)
    return uid


def test_create_makes_hidden_pass_key(db, cfg):
    _, conn = db
    uid = _user(conn)
    bot = store.create(conn, cfg, uid, _F)
    assert bot["public_id"].startswith("cb_") and len(bot["owner_token"]) == 32 and bot["enabled"] == 0
    assert bot["origins"] == ["https://shop.example.com", "https://www.shop.example.com"] and bot["verified"] == []
    k = conn.execute("SELECT * FROM pass_keys WHERE chatbot_id=?", (bot["id"],)).fetchone()
    assert k["id"] == bot["pass_key_id"] and k["label"] == "Chatbot: Shop bot" and k["user_id"] == uid
    assert passkeys.keys(conn, uid) == []
    for i in range(passkeys.MAX_KEYS):
        passkeys.create_key(conn, uid, f"k{i}")   # the hidden key does not count toward the limit
    assert conn.execute("SELECT 1 FROM audit_log WHERE action='chatbot_add'").fetchone()
    assert passkeys.revoke_key(conn, uid, k["id"], uid) is False


def test_max_three_bots(db, cfg):
    _, conn = db
    uid = _user(conn)
    for i in range(MAX_BOTS):
        store.create(conn, cfg, uid, {**_F, "name": f"b{i}"})
    with pytest.raises(ChatbotError):
        store.create(conn, cfg, uid, _F)
    assert len(store.for_user(conn, uid)) == MAX_BOTS


@pytest.mark.parametrize("bad", [
    {"site_url": "http://shop.example.com"}, {"color": "red"}, {"cap_pct": 4}, {"cap_pct": 101}, {"daily_cap": 0},
    {"daily_cap": 10001}, {"origins": ["https://shop.example.com/path"]}, {"origins": ["https://a.example.com"] * 5 + ["https://b.example.com"]},
    {"name": ""}, {"name": "x" * 65}, {"instructions": "x" * 2001}, {"greeting": "x" * 301}, {"model": "gpt-4"},
    {"model": "sonnet"}, {"tz": "Mars/Base"}, {"site_url": "https:///x"},
])
def test_validation(db, cfg, bad):
    _, conn = db
    with pytest.raises(ChatbotError):
        store.create(conn, cfg, _user(conn), {**_F, **bad})
    assert conn.execute("SELECT COUNT(*) FROM pass_keys WHERE chatbot_id IS NOT NULL").fetchone()[0] == 0


def test_validation_accepts_good_values_and_refuses_route_model(db, cfg):
    _, conn = db
    uid = _user(conn)
    ok = store.create(conn, cfg, uid, {**_F, "color": "#a1B2c3", "cap_pct": 5, "daily_cap": 10000, "tz": "Asia/Tehran",
                                       "model": "claude-haiku-5-5", "origins": ["https://a.example.com:8443"]})
    assert ok["origins"] == ["https://a.example.com:8443"] and ok["tz"] == "Asia/Tehran"
    cfg.routes[0].models.append("claude-routed*")
    with pytest.raises(ChatbotError):
        store.create(conn, cfg, uid, {**_F, "model": "claude-routed"})


def test_update_and_origin_change_drops_verification(db, cfg):
    _, conn = db
    uid = _user(conn)
    bot = store.create(conn, cfg, uid, _F)
    conn.execute("UPDATE chatbots SET verified_json=? WHERE id=?", ('["https://shop.example.com"]', bot["id"]))
    out = store.update(conn, cfg, bot["id"], uid, {"greeting": "Hi", "origins": ["https://other.example.com"]})
    assert out["greeting"] == "Hi" and out["verified"] == [] and out["name"] == "Shop bot"
    with pytest.raises(ChatbotError):
        store.update(conn, cfg, bot["id"], uid + 1, {"greeting": "x"})


def test_delete_revokes_key(db, cfg):
    _, conn = db
    uid = _user(conn)
    bot = store.create(conn, cfg, uid, _F)
    assert store.principal(conn, bot) is not None
    assert store.delete(conn, bot["id"], uid) is True
    assert store.get(conn, bot["id"]) is None
    assert conn.execute("SELECT revoked_at FROM pass_keys WHERE id=?", (bot["pass_key_id"],)).fetchone()[0] is not None
    assert store.principal(conn, bot) is None
    assert store.delete(conn, bot["id"], uid) is False


def test_principal_none_for_revoked_key_or_disabled_user(db, cfg):
    _, conn = db
    uid = _user(conn)
    bot = store.create(conn, cfg, uid, _F)
    conn.execute("UPDATE users SET enabled=0 WHERE id=?", (uid,))
    assert store.principal(conn, bot) is None
    conn.execute("UPDATE users SET enabled=1 WHERE id=?", (uid,))
    assert store.principal(conn, bot)["id"] == uid
    conn.execute("UPDATE pass_keys SET revoked_at=1 WHERE id=?", (bot["pass_key_id"],))
    assert store.principal(conn, bot) is None


def test_update_refuses_route_model(db, cfg):
    _, conn = db
    uid = _user(conn)
    bot = store.create(conn, cfg, uid, _F)
    cfg.routes[0].models.append("claude-routed*")
    with pytest.raises(ChatbotError):
        store.update(conn, cfg, bot["id"], uid, {"model": "claude-routed-1"})
    assert store.get(conn, bot["id"])["model"] == ""


def test_origin_drops_default_port_and_refuses_ip(db, cfg):
    _, conn = db
    uid = _user(conn)
    bot = store.create(conn, cfg, uid, {**_F, "origins": ["https://A.example.com:443"]})
    assert bot["origins"] == ["https://a.example.com"]
    for bad in ("https://127.0.0.1", "https://[::1]:8443"):
        with pytest.raises(ChatbotError):
            store.create(conn, cfg, uid, {**_F, "origins": [bad]})


def test_enable_needs_verified_and_crawl(db, cfg):
    _, conn = db
    uid = _user(conn)
    bot = store.create(conn, cfg, uid, {**_F, "origins": ["https://shop.example.com"]})
    with pytest.raises(ChatbotError, match="shop.example.com"):
        store.set_enabled(conn, bot["id"], uid, True)
    conn.execute("UPDATE chatbots SET verified_json=? WHERE id=?", ('["https://shop.example.com"]', bot["id"]))
    with pytest.raises(ChatbotError, match="crawl"):
        store.set_enabled(conn, bot["id"], uid, True)
    crawl = conn.execute("INSERT INTO chatbot_crawls(bot_id, started_at, status) VALUES(?,?,'ok')", (bot["id"], 1)).lastrowid
    conn.execute("UPDATE chatbots SET active_crawl_id=? WHERE id=?", (crawl, bot["id"]))
    assert store.set_enabled(conn, bot["id"], uid, True)["enabled"] == 1
    conn.execute("UPDATE chatbots SET verified_json='[]' WHERE id=?", (bot["id"],))
    assert store.set_enabled(conn, bot["id"], uid, False)["enabled"] == 0   # off always works


def test_principal_is_pass_scope(db, cfg):
    _, conn = db
    uid = _user(conn, "boss", role="admin")
    bot = store.create(conn, cfg, uid, _F)
    p = store.principal(conn, bot)
    assert (p["key_scope"], p["role"], p["chatbot_id"], p["pass_key_id"], p["id"]) == ("pass", "user", bot["id"], bot["pass_key_id"], uid)


def test_conversations(db, cfg):
    _, conn = db
    uid = _user(conn)
    bot = store.create(conn, cfg, uid, _F)
    cid = store.start_conversation(conn, bot["id"], "https://shop.example.com/a", "iph", 1000)
    assert len(cid) == 32 and int(cid, 16) >= 0
    for i in range(5):
        store.add_message(conn, cid, "user" if i % 2 == 0 else "assistant", f"m{i}", 1000 + i, "iph", cut=(i == 4))
    assert [m["text"] for m in store.history(conn, cid, 3)] == ["m2", "m3", "m4"]
    assert [m["cut"] for m in store.history(conn, cid, 3)] == [False, False, True]
    store.add_message(conn, cid, "assistant", "", 1006, None, cut=True)   # cut before any text: never shown to the model
    assert [m["text"] for m in store.history(conn, cid, 3)] == ["m2", "m3", "m4"]
    t = store.transcript(conn, cid)
    assert [m["text"] for m in t] == [f"m{i}" for i in range(5)] + [""] and t[4]["cut"] and not t[0]["cut"]
    assert store.transcripts(conn, bot["id"], 500)[0]["messages"] == 6
    assert store.transcripts(conn, bot["id"], 5000) == []
    store.note_refusal(conn, bot["id"], "over cap", 1234)
    assert store.get(conn, bot["id"])["last_refusal"] == "over cap"
