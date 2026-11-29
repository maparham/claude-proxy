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
    off_origin | connect (transport failure other than name resolution)."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


async def _resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=0)
    return [i[4][0] for i in infos]


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_COMPAT = ipaddress.ip_network("::/96")
_SIX_TO_FOUR = ipaddress.ip_network("2002::/16")


def _public(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64 or ip in _COMPAT:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip in _SIX_TO_FOUR:
            ip = ipaddress.IPv4Address((int(ip) >> 80) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


def _origin_of(p) -> str:
    port = p.port
    return f"https://{p.hostname}" + (f":{port}" if port not in (None, 443) else "")


async def _get(url: str, p, host: str, ip: str, transport, timeout_s: float, max_bytes: int):
    """One request to `ip` on a fresh client (no pooling, so a connection checked for one name is never reused)."""
    port = p.port
    netloc = f"[{ip}]" if ":" in ip else ip
    if port not in (None, 443):
        netloc += f":{port}"
    target = f"https://{netloc}{p.path or '/'}" + (f"?{p.query}" if p.query else "")
    host_hdr = host + (f":{port}" if port not in (None, 443) else "")
    async with httpx.AsyncClient(transport=transport, timeout=timeout_s, follow_redirects=False,
                                 trust_env=False) as client:
        req = client.build_request(
            "GET", target, extensions={"sni_hostname": host},
            headers={"Host": host_hdr, "User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"})
        resp = await client.send(req, stream=True)
        try:
            if resp.status_code in _REDIRECTS:
                loc = resp.headers.get("location")
                if not loc:
                    raise FetchError("status", str(resp.status_code))
                try:
                    return urljoin(url, loc), None, None
                except ValueError:
                    raise FetchError("not_https", "bad redirect") from None
            if resp.status_code != 200:
                raise FetchError("status", str(resp.status_code))
            ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if ctype not in _TYPES:
                raise FetchError("bad_type", ctype)
            try:
                declared = int(resp.headers.get("content-length", "0"))
            except ValueError:
                declared = 0
            if declared > max_bytes:
                raise FetchError("too_large", str(max_bytes))
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > max_bytes:
                    raise FetchError("too_large", str(max_bytes))
            return url, ctype, bytes(body)
        finally:
            await resp.aclose()


async def _hop(url: str, allowed: set[str], resolver, transport, timeout_s: float, max_bytes: int):
    try:
        httpx.URL(url)
        p = urlsplit(url)
        port = p.port
        host = (p.hostname or "").lower()
    except (httpx.InvalidURL, ValueError, UnicodeError):
        raise FetchError("not_https", "bad address") from None
    if p.scheme != "https" or not host:
        raise FetchError("not_https", url)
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
    addrs = [a.split("%", 1)[0] for a in addrs]
    addrs.sort(key=lambda a: ":" in a)  # IPv4 first, order otherwise kept
    last: Exception | None = None
    for ip in addrs:
        try:
            return await _get(url, p, host, ip, transport, timeout_s, max_bytes)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            last = e
        except (httpx.InvalidURL, UnicodeError):
            raise FetchError("not_https", "bad address") from None
        except httpx.RemoteProtocolError as e:
            if "Invalid URL in location" in str(e):  # httpx rejects an unusable Location itself
                raise FetchError("not_https", "bad redirect") from None
            raise FetchError("connect", "RemoteProtocolError") from e
    raise FetchError("connect", type(last).__name__) from last


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


async def fetch(url: str, allowed_origins: set[str], *, resolver=None, transport=None, max_bytes: int = 2_000_000,
                timeout_s: float = 10.0, max_redirects: int = 3) -> tuple[str, str, bytes]:
    """Return (final_url, content_type, body). `resolver` is `async resolver(host) -> list[str]` of IP strings.
    `timeout_s` bounds the whole fetch, redirects included. Addresses are tried IPv4 first."""
    resolver = resolver or _resolve

    async def run():
        cur = url
        for _ in range(max_redirects + 1):
            nxt, ctype, body = await _hop(cur, allowed_origins, resolver, transport, timeout_s, max_bytes)
            if body is not None:
                return nxt, ctype, body
            cur = nxt
        raise FetchError("too_many_redirects", url)

    try:
        return await asyncio.wait_for(run(), timeout_s)
    except (asyncio.TimeoutError, httpx.TimeoutException) as e:
        raise FetchError("timeout", url) from e
    except httpx.HTTPError as e:
        raise FetchError("connect", type(e).__name__) from e
