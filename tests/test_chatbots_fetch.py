import asyncio

import httpx
import pytest

from claude_proxy.chatbots.fetch import FetchError, fetch

ORIGINS = {"https://example.com", "https://internal.example"}


def resolver_for(mapping):
    async def r(host):
        return mapping[host]
    return r


def ok(body=b"<html>hi</html>", ctype="text/html; charset=utf-8"):
    return httpx.MockTransport(lambda req: httpx.Response(200, content=body, headers={"content-type": ctype}))


PUBLIC = resolver_for({"example.com": ["93.184.216.34"]})


async def test_ok():
    url, ctype, body = await fetch("https://example.com/a", ORIGINS, resolver=PUBLIC, transport=ok())
    assert (url, ctype, body) == ("https://example.com/a", "text/html", b"<html>hi</html>")


async def test_http_refused():
    with pytest.raises(FetchError) as e:
        await fetch("http://example.com/", ORIGINS, resolver=PUBLIC, transport=ok())
    assert e.value.reason == "not_https"


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "100.64.1.1", "::1", "fd00::1",
                                "::ffff:127.0.0.1", "224.0.0.1", "64:ff9b::a9fe:a9fe", "::a9fe:a9fe",
                                "2002:a9fe:a9fe::1"])
async def test_private_addresses_refused(ip):
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=resolver_for({"example.com": [ip]}), transport=ok())
    assert e.value.reason == "blocked_address"


async def test_any_private_address_refuses():
    r = resolver_for({"example.com": ["93.184.216.34", "10.0.0.1"]})
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=r, transport=ok())
    assert e.value.reason == "blocked_address"


async def test_redirect_to_private_refused():
    t = httpx.MockTransport(lambda req: httpx.Response(302, headers={"location": "https://internal.example/x"}))
    r = resolver_for({"example.com": ["93.184.216.34"], "internal.example": ["10.0.0.1"]})
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=r, transport=t)
    assert e.value.reason == "blocked_address"


async def test_redirect_off_origin_refused():
    t = httpx.MockTransport(lambda req: httpx.Response(302, headers={"location": "https://evil.test/"}))
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=t)
    assert e.value.reason == "off_origin"


async def test_relative_redirect_followed():
    def h(req):
        if req.url.path == "/a":
            return httpx.Response(301, headers={"location": "/b"})
        return httpx.Response(200, content=b"x", headers={"content-type": "text/plain"})
    url, _, body = await fetch("https://example.com/a", ORIGINS, resolver=PUBLIC, transport=httpx.MockTransport(h))
    assert url == "https://example.com/b" and body == b"x"


async def test_too_many_redirects():
    t = httpx.MockTransport(lambda req: httpx.Response(302, headers={"location": "https://example.com/again"}))
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=t)
    assert e.value.reason == "too_many_redirects"


async def test_body_cap():
    chunks = []

    async def gen():
        for _ in range(10):
            chunks.append(1)
            yield b"a" * 1_000_000

    t = httpx.MockTransport(lambda req: httpx.Response(200, content=gen(), headers={"content-type": "text/html"}))
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=t)
    assert e.value.reason == "too_large"
    assert len(chunks) == 3  # 2 MB crossed on the third 1 MB chunk; nothing past it is read


async def test_bad_content_type():
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=ok(b"\x89PNG", "image/png"))
    assert e.value.reason == "bad_type"


async def test_status_and_dns():
    t = httpx.MockTransport(lambda req: httpx.Response(404))
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=t)
    assert e.value.reason == "status"

    async def boom(host):
        raise OSError("nxdomain")
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=boom, transport=ok())
    assert e.value.reason == "dns"


async def test_timeout():
    def h(req):
        raise httpx.ReadTimeout("slow")
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=httpx.MockTransport(h))
    assert e.value.reason == "timeout"


async def test_connects_to_checked_ip():
    seen = []

    def h(req):
        seen.append((req.url.host, req.headers["host"], req.extensions.get("sni_hostname"), req.headers["user-agent"]))
        return httpx.Response(200, content=b"x", headers={"content-type": "text/plain"})
    await fetch("https://example.com/p?q=1", ORIGINS, resolver=PUBLIC, transport=httpx.MockTransport(h))
    assert seen == [("93.184.216.34", "example.com", "example.com", "RahkarChatbotCrawler/1.0")]


async def test_nondefault_port_origin():
    t = ok()
    await fetch("https://example.com:8443/", {"https://example.com:8443"}, resolver=PUBLIC, transport=t)
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com:8443/", ORIGINS, resolver=PUBLIC, transport=t)
    assert e.value.reason == "off_origin"


@pytest.mark.parametrize("url", ["https://example.com/a\x7fb", "https://example.com/a\x00b"])
async def test_invalid_url_is_fetch_error(url):
    with pytest.raises(FetchError) as e:
        await fetch(url, ORIGINS, resolver=PUBLIC, transport=ok())
    assert e.value.reason == "not_https"


async def test_invalid_location_is_fetch_error():
    t = httpx.MockTransport(lambda req: httpx.Response(302, headers={"location": "https://example.com/a\x7fb"}))
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=t)
    assert e.value.reason == "not_https"


async def test_redirect_without_location():
    t = httpx.MockTransport(lambda req: httpx.Response(302))
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=t)
    assert e.value.reason == "status"


async def test_connect_error_reason():
    def h(req):
        raise httpx.ConnectError("refused")
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=httpx.MockTransport(h))
    assert e.value.reason == "connect"


async def test_other_transport_error_is_connect():
    def h(req):
        raise httpx.RemoteProtocolError("bad")
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=httpx.MockTransport(h))
    assert e.value.reason == "connect"


async def test_content_length_over_cap_refused_early():
    t = httpx.MockTransport(lambda req: httpx.Response(200, headers={"content-type": "text/html",
                                                                     "content-length": "5000000"}))
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=t)
    assert e.value.reason == "too_large"


async def test_identity_encoding_requested():
    seen = []

    def h(req):
        seen.append(req.headers["accept-encoding"])
        return httpx.Response(200, content=b"x", headers={"content-type": "text/plain"})
    await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=httpx.MockTransport(h))
    assert seen == ["identity"]


async def test_tries_next_address_ipv4_first():
    seen = []

    def h(req):
        seen.append(req.url.host)
        if req.url.host == "93.184.216.34":
            raise httpx.ConnectError("down")
        return httpx.Response(200, content=b"x", headers={"content-type": "text/plain"})
    r = resolver_for({"example.com": ["2606:2800:220:1::1", "93.184.216.34", "93.184.216.35"]})
    await fetch("https://example.com/", ORIGINS, resolver=r, transport=httpx.MockTransport(h))
    assert seen == ["93.184.216.34", "93.184.216.35"]


async def test_whole_fetch_bound():
    async def h(req):
        await asyncio.sleep(5)
        return httpx.Response(200, content=b"x", headers={"content-type": "text/plain"})
    with pytest.raises(FetchError) as e:
        await fetch("https://example.com/", ORIGINS, resolver=PUBLIC, transport=httpx.MockTransport(h), timeout_s=0.1)
    assert e.value.reason == "timeout"


async def test_ip_literal_url():
    with pytest.raises(FetchError) as e:
        await fetch("https://127.0.0.1/", {"https://127.0.0.1"}, resolver=PUBLIC, transport=ok())
    assert e.value.reason == "blocked_address"
    with pytest.raises(FetchError) as e:
        await fetch("https://[::1]/", {"https://::1"}, resolver=PUBLIC, transport=ok())
    assert e.value.reason in ("blocked_address", "off_origin")
