"""An https-only page fetch for the crawler. Every hop (the first request and each redirect) must be https, on one of
the bot's allowed origins, and resolve only to public addresses; the request then goes to the address that was
checked (Host and SNI keep the hostname), so a DNS answer that changes between check and connect cannot matter."""
from __future__ import annotations

import asyncio
import ipaddress
from urllib.parse import urljoin, urlsplit

import httpx

USER_AGENT = "RahkarChatbotCrawler/1.0"
_TYPES = {"text/html", "application/xhtml+xml", "application/xml", "text/xml", "text/plain"}
_REDIRECTS = {301, 302, 303, 307, 308}


class FetchError(Exception):
    """`reason`: not_https | blocked_address | dns | too_large | timeout | bad_type | status | too_many_redirects |
    off_origin."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


async def _resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=0)
    return [i[4][0] for i in infos]


def _public(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _origin_of(p) -> str:
    port = p.port
    return f"https://{p.hostname}" + (f":{port}" if port not in (None, 443) else "")


async def _hop(client: httpx.AsyncClient, url: str, allowed: set[str], resolver, max_bytes: int):
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        raise FetchError("not_https", "bad address") from None
    if p.scheme != "https" or not p.hostname:
        raise FetchError("not_https", url)
    host = p.hostname.lower()
    if _origin_of(p) not in allowed:
        raise FetchError("off_origin", host)
    try:
        addrs = [host] if _is_ip(host) else list(await resolver(host))
    except FetchError:
        raise
    except Exception as e:
        raise FetchError("dns", host) from e
    if not addrs:
        raise FetchError("dns", host)
    if not all(_public(a) for a in addrs):
        raise FetchError("blocked_address", host)
    ip = addrs[0].split("%", 1)[0]
    netloc = f"[{ip}]" if ":" in ip else ip
    if port not in (None, 443):
        netloc += f":{port}"
    target = f"https://{netloc}{p.path or '/'}" + (f"?{p.query}" if p.query else "")
    host_hdr = host + (f":{port}" if port not in (None, 443) else "")
    req = client.build_request(
        "GET", target, headers={"Host": host_hdr, "User-Agent": USER_AGENT, "Accept": "*/*"},
        extensions={"sni_hostname": host})
    resp = await client.send(req, stream=True)
    try:
        if resp.status_code in _REDIRECTS:
            loc = resp.headers.get("location")
            if not loc:
                raise FetchError("status", str(resp.status_code))
            return urljoin(url, loc), None, None
        if resp.status_code != 200:
            raise FetchError("status", str(resp.status_code))
        ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctype not in _TYPES:
            raise FetchError("bad_type", ctype)
        body = bytearray()
        async for chunk in resp.aiter_bytes():
            body += chunk
            if len(body) > max_bytes:
                raise FetchError("too_large", str(max_bytes))
        return url, ctype, bytes(body)
    finally:
        await resp.aclose()


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


async def fetch(url: str, allowed_origins: set[str], *, resolver=None, transport=None, max_bytes: int = 2_000_000,
                timeout_s: float = 10.0, max_redirects: int = 3) -> tuple[str, str, bytes]:
    """Return (final_url, content_type, body). `resolver` is `async resolver(host) -> list[str]` of IP strings.
    `timeout_s` bounds the whole fetch, redirects included."""
    resolver = resolver or _resolve

    async def run():
        async with httpx.AsyncClient(transport=transport, timeout=timeout_s, follow_redirects=False) as client:
            cur = url
            for _ in range(max_redirects + 1):
                nxt, ctype, body = await _hop(client, cur, allowed_origins, resolver, max_bytes)
                if body is not None:
                    return nxt, ctype, body
                cur = nxt
            raise FetchError("too_many_redirects", url)

    try:
        return await asyncio.wait_for(run(), timeout_s)
    except (asyncio.TimeoutError, httpx.TimeoutException) as e:
        raise FetchError("timeout", url) from e
    except httpx.HTTPError as e:
        raise FetchError("dns", f"{type(e).__name__}") from e
