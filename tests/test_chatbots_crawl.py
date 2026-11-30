import json
import time

import pytest

from claude_proxy import db as dbm
from claude_proxy.chatbots import CONTENT_CAP_TOKENS, crawl, store
from claude_proxy.chatbots.fetch import FetchError

ORIGIN = "https://example.com"
TOKEN = "tok123"
META = f'<html><head><meta name="rahkar-chatbot" content="{TOKEN}"></head><body>hi</body></html>'


class Pool:
    def __init__(self, conn):
        self.conn = conn

    async def run(self, fn, *a, **kw):
        return fn(self.conn, *a, **kw)


class Site:
    """A fake fetcher: url -> body bytes (or FetchError reason string)."""
    def __init__(self, files):
        self.files = files
        self.calls = []

    async def __call__(self, url, allowed, **kw):
        self.calls.append(url)
        v = self.files.get(url)
        if v is None:
            raise FetchError("status", "404")
        if isinstance(v, Exception):
            raise v
        return url, "text/html", v if isinstance(v, bytes) else v.encode()


def urlset(urls):
    return "<?xml version='1.0'?><urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>" + \
        "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"


def page(text, lang="en"):
    return f"<html lang='{lang}'><head><title>T</title></head><body><main>{text}</main></body></html>"


def mkbot(conn, origins=(ORIGIN,), active=None, enabled=1):
    uid, _ = dbm.create_user(conn, f"u{conn.execute('SELECT COUNT(*) FROM users').fetchone()[0]}")
    now = int(time.time())
    return conn.execute(
        "INSERT INTO chatbots(user_id, public_id, name, site_url, origins_json, owner_token, enabled, active_crawl_id, "
        "verified_json, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (uid, "pub", "b", ORIGIN, json.dumps(list(origins)), TOKEN, enabled, active, json.dumps(list(origins)), now, now)).lastrowid


def good_crawl(conn, bot):
    cid = conn.execute("INSERT INTO chatbot_crawls(bot_id, started_at, status) VALUES(?,1,'ok')", (bot,)).lastrowid
    conn.execute("UPDATE chatbots SET active_crawl_id=? WHERE id=?", (cid, bot))
    return cid


def site(pages, **extra):
    files = {ORIGIN + "/": META, ORIGIN + "/sitemap.xml": urlset(list(pages))}
    files.update(pages)
    files.update(extra)
    return Site(files)


def test_extract_main_only():
    html = ("<html lang='fa'><head><title> My  Title </title><link rel='canonical' href='/c'></head><body>"
            "<nav>MENU</nav><header>HEAD</header><main><h1>Hello</h1><p>World  here</p><script>x()</script></main>"
            "<footer>FOOT</footer></body></html>")
    r = crawl.extract(html, "https://example.com/a")
    assert r == {"title": "My Title", "lang": "fa", "canonical": "https://example.com/c", "text": "Hello World here"}


def test_extract_body_fallback_and_drops():
    r = crawl.extract("<body><nav>N</nav><p>A</p><form>F</form><svg>S</svg><noscript>Z</noscript><p>B</p></body>", "https://e.com/")
    assert r["text"] == "A B" and r["lang"] == "" and r["canonical"] == ""


def test_estimate_tokens():
    assert crawl.estimate_tokens("a" * 7) == 2
    assert crawl.estimate_tokens("a" * 8) == 3


async def test_verify_meta_and_well_known():
    f = Site({ORIGIN + "/": META})
    assert await crawl.verify_origin(ORIGIN, TOKEN, fetcher=f)
    assert not await crawl.verify_origin(ORIGIN, "other", fetcher=f)
    f = Site({ORIGIN + "/": "<html></html>", ORIGIN + "/.well-known/rahkar-chatbot.txt": f"  {TOKEN}\n"})
    assert await crawl.verify_origin(ORIGIN, TOKEN, fetcher=f)
    assert not await crawl.verify_origin(ORIGIN, "", fetcher=f)
    assert not await crawl.verify_origin(ORIGIN, TOKEN, fetcher=Site({}))


async def test_unverified_turns_off(db):
    _, conn = db
    bot = mkbot(conn, origins=(ORIGIN, "https://other.com"))
    f = site({})   # other.com has nothing
    r = await crawl.run(Pool(conn), bot, fetcher=f)
    assert r["status"] == "unverified" and "https://other.com" in r["reason"]
    b = store.get(conn, bot)
    assert b["enabled"] == 0 and b["verified"] == [ORIGIN] and b["active_crawl_id"] is None


async def test_sitemap_index_followed(db):
    _, conn = db
    bot = mkbot(conn)
    urls = [f"{ORIGIN}/p{i}" for i in range(38)]
    idx = f"<sitemapindex xmlns='x'><sitemap><loc>{ORIGIN}/sitemap-0.xml</loc></sitemap></sitemapindex>"
    files = {ORIGIN + "/": META, ORIGIN + "/robots.txt": "User-agent: *\n", ORIGIN + "/sitemap-index.xml": idx,
             ORIGIN + "/sitemap-0.xml": urlset(urls)}
    files.update({u: page("text " + u) for u in urls})
    r = await crawl.run(Pool(conn), bot, fetcher=Site(files), now=1000)
    assert r["status"] == "ok" and r["pages_ok"] == 38 and r["pages_failed"] == 0
    assert store.get(conn, bot)["active_crawl_id"] == r["id"]
    assert len(crawl.active_pages(conn, store.get(conn, bot))) == 38


async def test_robots_sitemap_line(db):
    _, conn = db
    bot = mkbot(conn)
    files = {ORIGIN + "/": META, ORIGIN + "/robots.txt": f"Sitemap: {ORIGIN}/map.xml\n",
             ORIGIN + "/map.xml": urlset([ORIGIN + "/a"]), ORIGIN + "/a": page("x")}
    r = await crawl.run(Pool(conn), bot, fetcher=Site(files))
    assert r["status"] == "ok" and r["pages_ok"] == 1


async def test_no_sitemap_fails(db):
    _, conn = db
    bot = mkbot(conn)
    r = await crawl.run(Pool(conn), bot, fetcher=Site({ORIGIN + "/": META}))
    assert r["status"] == "failed" and r["reason"] == "no sitemap found"


async def test_xml_doctype_refused(db):
    _, conn = db
    bot = mkbot(conn)
    evil = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]>' + urlset([ORIGIN + "/a"])
    f = Site({ORIGIN + "/": META, ORIGIN + "/sitemap.xml": evil, ORIGIN + "/a": page("x")})
    r = await crawl.run(Pool(conn), bot, fetcher=f)
    assert r["status"] == "failed"
    assert ORIGIN + "/a" not in f.calls


async def test_off_origin_urls_skipped(db):
    _, conn = db
    bot = mkbot(conn)
    f = site({ORIGIN + "/a": page("x")}, **{ORIGIN + "/sitemap.xml": urlset([ORIGIN + "/a", "https://evil.com/b", "http://example.com/c", ORIGIN + "/a#frag"])})
    r = await crawl.run(Pool(conn), bot, fetcher=f)
    assert r["status"] == "ok" and r["pages_ok"] == 1
    assert not any("evil.com/b" in c or "http://example.com/c" in c for c in f.calls)


async def test_over_cap_keeps_last_good(db):
    _, conn = db
    bot = mkbot(conn)
    old = good_crawl(conn, bot)
    urls = [f"{ORIGIN}/p{i}" for i in range(5)]
    f = site({u: page("w" * 59_000) for u in urls})
    r = await crawl.run(Pool(conn), bot, fetcher=f)
    assert r["status"] == "over_cap"
    assert store.get(conn, bot)["active_crawl_id"] == old


async def test_first_crawl_over_cap_stays_off(db):
    _, conn = db
    bot = mkbot(conn, enabled=0)
    urls = [f"{ORIGIN}/p{i}" for i in range(5)]
    r = await crawl.run(Pool(conn), bot, fetcher=site({u: page("w" * 59_000) for u in urls}))
    b = store.get(conn, bot)
    assert r["status"] == "over_cap" and b["active_crawl_id"] is None and b["enabled"] == 0


async def test_too_many_failed_keeps_last_good(db):
    _, conn = db
    bot = mkbot(conn)
    old = good_crawl(conn, bot)
    urls = [f"{ORIGIN}/p{i}" for i in range(10)]
    files = {u: page("x") for u in urls[:7]}   # 3 of 10 missing
    r = await crawl.run(Pool(conn), bot, fetcher=site(files, **{ORIGIN + "/sitemap.xml": urlset(urls)}))
    assert r["status"] == "too_many_failed" and r["pages_failed"] == 3
    assert store.get(conn, bot)["active_crawl_id"] == old
    errs = conn.execute("SELECT error FROM chatbot_pages WHERE crawl_id=? AND error IS NOT NULL", (r["id"],)).fetchall()
    assert [e[0] for e in errs] == ["status"] * 3


async def test_some_failures_tolerated(db):
    _, conn = db
    bot = mkbot(conn)
    urls = [f"{ORIGIN}/p{i}" for i in range(10)]
    files = {u: page("x") for u in urls[:8]}   # 20% failed
    r = await crawl.run(Pool(conn), bot, fetcher=site(files, **{ORIGIN + "/sitemap.xml": urlset(urls)}))
    assert r["status"] == "ok" and r["pages_failed"] == 2
    assert len(crawl.active_pages(conn, store.get(conn, bot))) == 8


async def test_crawl_caps_urls_and_bytes(db):
    _, conn = db
    bot = mkbot(conn)
    urls = [f"{ORIGIN}/p{i}" for i in range(10_000)]
    f = site({}, **{ORIGIN + "/sitemap.xml": urlset(urls)})
    for u in urls[:200]:
        f.files[u] = page("x")
    f.files[urls[0]] = "<html><body>" + "a " * 1_000_000 + "</body></html>"
    r = await crawl.run(Pool(conn), bot, fetcher=f)
    assert r["status"] == "ok" and r["pages_ok"] == 200
    assert sum(1 for c in f.calls if c.startswith(ORIGIN + "/p")) == 200
    assert conn.execute("SELECT MAX(LENGTH(text)) FROM chatbot_pages").fetchone()[0] <= 60_000


def test_active_pages_sorted(db):
    _, conn = db
    bot = mkbot(conn)
    cid = good_crawl(conn, bot)
    for u, err in (("https://example.com/b", None), ("https://example.com/a", None), ("https://example.com/c", "status")):
        conn.execute("INSERT INTO chatbot_pages(crawl_id, url, text, error) VALUES(?,?,?,?)", (cid, u, "t", err))
    assert [p["url"] for p in crawl.active_pages(conn, store.get(conn, bot))] == ["https://example.com/a", "https://example.com/b"]
    assert crawl.active_pages(conn, {"active_crawl_id": None}) == []


async def test_new_crawl_marks_stale_running_ones_interrupted(db):
    _, conn = db
    bot = mkbot(conn)
    stale = conn.execute("INSERT INTO chatbot_crawls(bot_id, started_at, status) VALUES(?, ?, 'running')",
                         (bot, 10_000 - crawl.STALE_S)).lastrowid
    recent = conn.execute("INSERT INTO chatbot_crawls(bot_id, started_at, status) VALUES(?, ?, 'running')",
                          (bot, 10_000 - crawl.STALE_S + 1)).lastrowid
    await crawl.run(Pool(conn), bot, fetcher=Site({ORIGIN + "/": META}), now=10_000)
    rows = {r["id"]: (r["status"], r["reason"], r["ended_at"]) for r in conn.execute("SELECT * FROM chatbot_crawls")}
    assert rows[stale] == ("failed", "interrupted", 10_000)
    assert rows[recent] == ("running", None, None)   # under an hour old: maybe still at work elsewhere


def test_due_picks_stale_on_bots(db):
    _, conn = db
    now = 1_000_000.0

    def crawl_at(bot, age_h, status="ok"):
        conn.execute("INSERT INTO chatbot_crawls(bot_id, started_at, status) VALUES(?,?,?)",
                     (bot, int(now - age_h * 3600), status))

    def bot(n, enabled=1):
        b = mkbot(conn, enabled=enabled)
        conn.execute("UPDATE chatbots SET public_id=? WHERE id=?", (f"pub{n}", b))
        return b

    stale, fresh, off, running, crashed, never = (bot(i, e) for i, e in enumerate((1, 1, 0, 1, 1, 1)))
    crawl_at(stale, 25)
    crawl_at(fresh, 23)
    crawl_at(off, 25)
    crawl_at(running, 25)
    crawl_at(running, 0.5, "running")      # a crawl in flight: not due
    crawl_at(crashed, 25)
    crawl_at(crashed, 2, "running")        # a crash left it running, past STALE_S: blocks nothing, counts as no crawl
    assert crawl.due(conn, now) == sorted([stale, crashed, never])


async def test_recrawl_due_runs_each_bot_and_skips_one_claimed_meanwhile(db, monkeypatch):
    from claude_proxy import cli
    _, conn = db
    a = mkbot(conn)
    conn.execute("UPDATE chatbots SET public_id='pubb' WHERE id=?", (a,))
    b = mkbot(conn)
    ran = []

    async def fake_run(gw_db, bot_id, **kw):
        ran.append(bot_id)
        # the dashboard starts a crawl of the other bot while this one runs
        conn.execute("INSERT INTO chatbot_crawls(bot_id, started_at, status) VALUES(?,?,'running')", (b, int(time.time())))
        return {"status": "ok"}
    monkeypatch.setattr(crawl, "run", fake_run)
    await cli._recrawl_due(Pool(conn))
    assert ran == [a]


@pytest.mark.parametrize("enabled,has_pool,recrawls", [(True, True, 8), (False, True, 0), (True, False, 0)])
async def test_maintenance_cadence(monkeypatch, enabled, has_pool, recrawls):
    import asyncio
    from claude_proxy import cli, estimates, orders
    from claude_proxy.config import Config
    cfg = Config()
    cfg.chatbots.enabled = enabled
    clock = [0.0]
    sleeps, cleanups, recrawl_calls = [], [], []

    async def fake_sleep(s):
        sleeps.append(s)
        clock[0] += s
        if len(sleeps) == 8:   # eight hourly wakes
            raise asyncio.CancelledError

    async def fake_recrawl(gw_db):
        recrawl_calls.append(gw_db)

    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cli.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(cli.db, "cleanup", lambda *a: cleanups.append(clock[0]) or {})
    monkeypatch.setattr(estimates, "refresh_if_due", lambda *a: None)
    monkeypatch.setattr(orders, "clear_old_ips", lambda c: 0)
    monkeypatch.setattr(cli, "_recrawl_due", fake_recrawl)
    with pytest.raises(asyncio.CancelledError):
        await cli._maintenance(None, cfg, object() if has_pool else None)
    assert sleeps == [3600] * 8
    assert cleanups == [0.0, 6 * 3600.0]          # at the start and 6 h later, not hourly
    assert len(recrawl_calls) == recrawls


@pytest.mark.parametrize("hostile", ["a<b" * 100_000, "<a " * 100_000, '<b x="' * 50_000, "a<" * 150_000],
                         ids=["a<b", "<a ", "<b x=", "a<"])
def test_extract_hostile_markup_is_fast(hostile):
    # The stdlib parser is quadratic on unclosed tag openers; stray "<" are neutralised before it sees them.
    t = time.monotonic()
    try:
        r = crawl.extract(hostile, "https://e.com/")
        assert r["text"]
    except crawl.ParseTimeout:
        pass
    assert time.monotonic() - t < 10     # guards against hours, not seconds


def test_extract_drops_comments_holding_markup():
    html = "<main><p>keep</p><!-- <div>old hidden</div> --></main>"
    assert crawl.extract(html, "https://e.com/")["text"] == "keep"


def test_extract_drops_several_comments_and_conditional_comments():
    html = "<p>a</p><!-- <b>x</b> --><p>b</p><!--[if IE]><p>ie</p><![endif]--><!-- y --><p>c</p>"
    assert crawl.extract(html, "https://e.com/")["text"] == "a b c"


def test_extract_unclosed_comment_drops_the_rest():
    assert crawl.extract("<p>keep</p><!-- <p>gone</p> <p>also gone</p>", "https://e.com/")["text"] == "keep"


def test_extract_many_unclosed_comment_openers_is_fast():
    t = time.monotonic()
    try:
        crawl.extract("<p>keep</p>" + "<!--" * 500_000, "https://e.com/")
    except crawl.ParseTimeout:
        pass
    assert time.monotonic() - t < 10


def test_extract_keeps_a_stray_lt_as_text():
    assert crawl.extract("<p>1 < 2 and a<b</p>", "https://e.com/")["text"] == "1 < 2 and a<b"


def test_extract_gives_up_past_its_deadline(monkeypatch):
    monkeypatch.setattr(crawl, "PARSE_DEADLINE_S", 0.0)
    with pytest.raises(crawl.ParseTimeout):
        crawl.extract("<p>x</p>" * 20_000, "https://e.com/")


async def test_page_failing_to_parse_is_a_parse_error(monkeypatch):
    def slow(html, url):
        raise crawl.ParseTimeout()
    monkeypatch.setattr(crawl, "extract", slow)
    import asyncio
    r = await crawl._fetch_page(Site({ORIGIN + "/a": "x"}), {ORIGIN}, ORIGIN + "/a", asyncio.Semaphore(1))
    assert r == {"url": ORIGIN + "/a", "error": "parse"}


class Deleting(Site):
    """Deletes the bot when `at` is fetched, as its owner might mid-crawl."""
    def __init__(self, files, conn, bot, at):
        super().__init__(files)
        self.conn, self.bot, self.at = conn, bot, at

    async def __call__(self, url, allowed, **kw):
        if url == self.at:
            uid = store.get(self.conn, self.bot)["user_id"]
            assert store.delete(self.conn, self.bot, uid)
        return await super().__call__(url, allowed, **kw)


async def test_bot_deleted_mid_crawl(db):
    _, conn = db
    bot = mkbot(conn)
    pages = {ORIGIN + "/a": page("A"), ORIGIN + "/b": page("B")}
    f = Deleting(site(pages).files, conn, bot, ORIGIN + "/b")
    r = await crawl.run(Pool(conn), bot, fetcher=f)
    assert r["status"] == "deleted"
    assert conn.execute("SELECT COUNT(*) FROM chatbot_pages").fetchone()[0] == 0


async def test_bot_deleted_while_checking_ownership(db):
    _, conn = db
    bot = mkbot(conn, origins=(ORIGIN, "https://other.com"))
    f = Deleting(site({}).files, conn, bot, ORIGIN + "/")
    r = await crawl.run(Pool(conn), bot, fetcher=f)
    assert r["status"] == "deleted"
