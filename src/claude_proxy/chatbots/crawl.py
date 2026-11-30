"""Crawl a verified site into a page set. A new set replaces the bot's active one only when it fits the content cap
and few pages failed; every other outcome is recorded and leaves the last good set in place."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from . import CONTENT_CAP_TOKENS, ChatbotError, fetch as fetchmod, store

logger = logging.getLogger("claude_proxy")

MAX_URLS = 200
MAX_TEXT_CHARS = 60_000
CONCURRENCY = 4
MAX_SITEMAP_DEPTH = 2
MAX_SITEMAP_FILES = 20
FAILED_SHARE = 0.25
STALE_S = 3600   # a crawl still "running" this long after its start crashed: it blocks no new one and is marked failed
PARSE_CHUNK = 65_536
PARSE_DEADLINE_S = 3.0

_SKIP = {"script", "style", "nav", "header", "footer", "noscript", "svg", "form", "title"}
_MAIN = {"main", "article"}
_INLINE = {"a", "b", "i", "em", "strong", "span", "code", "small", "sup", "sub", "u", "mark", "abbr", "cite", "s"}
_VOID = {"meta", "link", "br", "img", "hr", "input", "source", "area", "base", "col", "embed", "wbr", "track", "param"}


class _Extractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.lang = ""
        self.canonical = ""
        self.skip = 0
        self.main = 0
        self.in_title = False
        self.main_text: list[str] = []
        self.all_text: list[str] = []

    def _break(self, tag):
        if tag not in _INLINE and not self.skip:   # block boundaries separate words; inline tags do not
            self.all_text.append(" ")
            if self.main:
                self.main_text.append(" ")

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self._break(tag)
        if tag == "html" and a.get("lang"):
            self.lang = a["lang"].strip()
        elif tag == "link" and "canonical" in (a.get("rel") or "").lower().split() and a.get("href"):
            self.canonical = a["href"].strip()
        if tag in _VOID:
            return
        if tag == "title":
            self.in_title = True
        if tag in _SKIP:
            self.skip += 1
        elif tag in _MAIN:
            self.main += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        self._break(tag)
        if tag == "title":
            self.in_title = False
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in _MAIN:
            self.main = max(0, self.main - 1)

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)
        if self.skip:
            return
        self.all_text.append(data)
        if self.main:
            self.main_text.append(data)


def _collapse(parts: list[str]) -> str:
    return " ".join("".join(parts).split())


class ParseTimeout(Exception):
    pass


# A "<" that does not open a tag closed before the next "<" becomes "&lt;": the stdlib parser rescans from every such
# opener, which is quadratic ("a<b" * n, "<a " * n), and its text is the same "<" either way. One linear pass.
_TAG_OR_LT = re.compile(r"(<[A-Za-z/!?][^<>]*>)|<")


def _strip_comments(html: str) -> str:
    # Comments (IE conditional ones too) go first, in one forward pass: neutralising would turn a "<!--" that holds
    # markup into text. An unclosed "<!--" runs to the end of the input. A lazy regex would be quadratic here.
    if "<!--" not in html:
        return html
    out, i = [], 0
    while True:
        j = html.find("<!--", i)
        if j < 0:
            out.append(html[i:])
            return "".join(out)
        out.append(html[i:j])
        k = html.find("-->", j + 4)
        if k < 0:
            return "".join(out)
        i = k + 3


def _neutralise(html: str) -> str:
    html = _strip_comments(html)
    return _TAG_OR_LT.sub(lambda m: m.group(1) or "&lt;", html)


def _parse(parser: HTMLParser, html: str) -> None:
    """Feed in chunks against a wall-clock deadline (ParseTimeout past it). Synchronous: callers off the event loop
    run it in a thread."""
    deadline = time.monotonic() + PARSE_DEADLINE_S
    html = _neutralise(html)
    for i in range(0, len(html), PARSE_CHUNK):
        if time.monotonic() > deadline:
            raise ParseTimeout()
        parser.feed(html[i:i + PARSE_CHUNK])
    parser.close()


def extract(html: str, url: str) -> dict:
    p = _Extractor()
    _parse(p, html)
    text = _collapse(p.main_text) or _collapse(p.all_text)
    canonical = urljoin(url, p.canonical) if p.canonical else ""
    return {"title": _collapse(p.title_parts), "lang": p.lang, "canonical": canonical, "text": text[:MAX_TEXT_CHARS]}


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / 3.5)


class _Meta(HTMLParser):
    def __init__(self):
        super().__init__()
        self.contents: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and (a.get("name") or "").lower() == "rahkar-chatbot":
            self.contents.append((a.get("content") or "").strip())


async def verify_origin(origin: str, token: str, *, fetcher=fetchmod.fetch) -> bool:
    if not token:
        return False
    allowed = {origin}
    try:
        _u, _t, body = await fetcher(origin + "/", allowed)
        m = _Meta()
        await asyncio.to_thread(_parse, m, body.decode("utf-8", "replace"))
        if token in m.contents:
            return True
    except Exception:
        pass
    try:
        _u, _t, body = await fetcher(origin + "/.well-known/rahkar-chatbot.txt", allowed)
        return body.decode("utf-8", "replace").strip() == token
    except Exception:
        return False


def _origin_of(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not host:
        return None
    return f"https://{host.lower()}" + (f":{port}" if port and port != 443 else "")


def _parse_sitemap(body: bytes) -> tuple[str, list[str]]:
    """("index"|"urlset"|"", locs). DOCTYPE and entity declarations are refused outright (no XXE, no entity bombs)."""
    head = body.upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        return "", []
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return "", []
    kind = {"sitemapindex": "index", "urlset": "urlset"}.get(root.tag.rsplit("}", 1)[-1], "")
    locs = [(e.text or "").strip() for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "loc"]
    return kind, [u for u in locs if u]


async def _sitemap_urls(fetcher, allowed: set[str], start: list[str]) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    queue = [(u, 0) for u in start]
    fetched = 0
    while queue and fetched < MAX_SITEMAP_FILES:
        sm, depth = queue.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        fetched += 1
        try:
            _u, _t, body = await fetcher(sm, allowed)
        except Exception:
            continue
        kind, locs = _parse_sitemap(body)
        if kind == "index":
            if depth < MAX_SITEMAP_DEPTH:
                queue.extend((u, depth + 1) for u in locs)
        elif kind == "urlset":
            urls.extend(locs)
    return urls


async def _discover(fetcher, allowed: set[str]) -> list[str]:
    listed: list[str] = []
    for o in sorted(allowed):
        try:
            _u, _t, body = await fetcher(o + "/robots.txt", allowed)
        except Exception:
            continue
        for line in body.decode("utf-8", "replace").splitlines():
            m = re.match(r"\s*sitemap\s*:\s*(\S+)", line, re.I)
            if m:
                listed.append(m.group(1))
    if not listed:
        listed = [o + p for o in sorted(allowed) for p in ("/sitemap.xml", "/sitemap-index.xml")]
    raw = await _sitemap_urls(fetcher, allowed, listed)
    out: list[str] = []
    seen: set[str] = set()
    for u in raw:
        u = u.split("#", 1)[0]
        if u in seen or _origin_of(u) not in allowed:
            continue
        seen.add(u)
        out.append(u)
        if len(out) >= MAX_URLS:
            break
    return out


async def _fetch_page(fetcher, allowed: set[str], url: str, sem: asyncio.Semaphore) -> dict:
    async with sem:
        try:
            final, _t, body = await fetcher(url, allowed)
        except fetchmod.FetchError as e:
            return {"url": url, "error": e.reason}
        except Exception:
            return {"url": url, "error": "error"}
    try:
        x = await asyncio.to_thread(extract, body.decode("utf-8", "replace"), final)
    except ParseTimeout:
        return {"url": url, "error": "parse"}
    return {"url": url, "title": x["title"], "lang": x["lang"], "text": x["text"], "tokens": estimate_tokens(x["text"])}


def _start(conn, bot_id: int, now: float) -> int:
    conn.execute("UPDATE chatbot_crawls SET status='failed', reason='interrupted', ended_at=? "
                 "WHERE bot_id=? AND status='running' AND started_at<=?", (int(now), bot_id, int(now - STALE_S)))
    return conn.execute("INSERT INTO chatbot_crawls(bot_id, started_at, status) VALUES(?,?, 'running')",
                        (bot_id, int(now))).lastrowid


def _crawl_row(conn, crawl_id: int) -> dict:
    return dict(conn.execute("SELECT * FROM chatbot_crawls WHERE id=?", (crawl_id,)).fetchone())


def _finish(conn, crawl_id: int, bot_id: int, status: str, ended: float, reason: str | None = None,
            pages: list[dict] | None = None, tokens: int = 0, ok: int = 0, failed: int = 0) -> dict:
    """The crawl's row once recorded; {"id", "bot_id", "status": "deleted"} when the bot was deleted mid-crawl (its
    crawl row cascaded away), checked in the same transaction as the writes."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM chatbot_crawls WHERE id=?", (crawl_id,)).fetchone() is None:
            conn.execute("COMMIT")
            logger.info("chatbot %d: deleted mid-crawl; crawl %d not recorded", bot_id, crawl_id)
            return {"id": crawl_id, "bot_id": bot_id, "status": "deleted"}
        for p in pages or []:
            conn.execute("INSERT INTO chatbot_pages(crawl_id, url, title, lang, text, tokens, error) VALUES(?,?,?,?,?,?,?)",
                         (crawl_id, p["url"], p.get("title"), p.get("lang"), p.get("text"), p.get("tokens", 0), p.get("error")))
        conn.execute("UPDATE chatbot_crawls SET status=?, ended_at=?, tokens=?, pages_ok=?, pages_failed=?, reason=? WHERE id=?",
                     (status, int(ended), tokens, ok, failed, reason, crawl_id))
        if status == "ok":
            conn.execute("UPDATE chatbots SET active_crawl_id=? WHERE id=?", (crawl_id, bot_id))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return _crawl_row(conn, crawl_id)


def _unverify(conn, bot: dict, passed: list[str]) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        if store.get(conn, bot["id"]) is not None:   # else deleted mid-crawl: _finish reports it
            conn.execute("UPDATE chatbots SET verified_json=? WHERE id=?", (json.dumps(passed), bot["id"]))
            store.set_enabled(conn, bot["id"], bot["user_id"], False)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


RECRAWL_S = 24 * 3600


def due(conn, now: float) -> list[int]:
    """Ids of bots that are on, whose latest crawl started over a day ago, and none running. A "running" row older
    than STALE_S crashed: it neither blocks nor counts as a crawl."""
    live = "NOT (status='running' AND started_at<=?)"
    stale = int(now - STALE_S)
    return [r["id"] for r in conn.execute(
        "SELECT b.id FROM chatbots b WHERE b.enabled=1 "
        f"AND NOT EXISTS (SELECT 1 FROM chatbot_crawls c WHERE c.bot_id=b.id AND c.status='running' AND c.started_at>?) "
        f"AND COALESCE((SELECT MAX(started_at) FROM chatbot_crawls c WHERE c.bot_id=b.id AND {live}), 0)<=? "
        "ORDER BY b.id", (stale, stale, int(now - RECRAWL_S)))]


async def run(gw_db, bot_id: int, *, fetcher=fetchmod.fetch, now: float | None = None) -> dict:
    started = time.time() if now is None else now
    bot = await gw_db.run(store.get, bot_id)
    if bot is None:
        raise ChatbotError("No such bot.", 404)
    crawl_id = await gw_db.run(_start, bot_id, started)

    def ended() -> float:
        return time.time() if now is None else now

    try:
        checks = await asyncio.gather(*(verify_origin(o, bot["owner_token"], fetcher=fetcher) for o in bot["origins"]))
        passed = [o for o, ok in zip(bot["origins"], checks) if ok]
        failed_origins = [o for o in bot["origins"] if o not in passed]
        if failed_origins or not passed:
            await gw_db.run(_unverify, bot, passed)
            reason = "not verified: " + ", ".join(failed_origins) if failed_origins else "no origins"
            return await gw_db.run(_finish, crawl_id, bot_id, "unverified", ended(), reason)
        if sorted(passed) != sorted(bot["verified"]):
            await gw_db.run(lambda c: c.execute("UPDATE chatbots SET verified_json=? WHERE id=?", (json.dumps(passed), bot_id)))
        allowed = set(passed)
        urls = await _discover(fetcher, allowed)
        if not urls:
            return await gw_db.run(_finish, crawl_id, bot_id, "failed", ended(), "no sitemap found")
        sem = asyncio.Semaphore(CONCURRENCY)
        pages = await asyncio.gather(*(_fetch_page(fetcher, allowed, u, sem) for u in urls))
    except BaseException as e:
        await asyncio.shield(gw_db.run(_finish, crawl_id, bot_id, "failed", ended(), f"crawl error: {type(e).__name__}"))
        raise
    bad = [p for p in pages if "error" in p]
    tokens = sum(p["tokens"] for p in pages if "error" not in p)
    ok = len(pages) - len(bad)
    if tokens > CONTENT_CAP_TOKENS:
        status, reason = "over_cap", f"{tokens} tokens, cap {CONTENT_CAP_TOKENS}"
    elif len(bad) > FAILED_SHARE * len(pages):
        status, reason = "too_many_failed", f"{len(bad)} of {len(pages)} pages failed"
    else:
        status, reason = "ok", None
    return await gw_db.run(_finish, crawl_id, bot_id, status, ended(), reason, pages, tokens, ok, len(bad))


def active_pages(conn, bot: dict) -> list[dict]:
    if bot.get("active_crawl_id") is None:
        return []
    return [dict(r) for r in conn.execute(
        "SELECT url, title, lang, text, tokens FROM chatbot_pages WHERE crawl_id=? AND error IS NULL ORDER BY url",
        (bot["active_crawl_id"],))]
