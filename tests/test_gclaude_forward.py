"""scripts/gclaude-forward.py, the per-session 127.0.0.1 forwarder, driven as a real subprocess against fake upstreams."""
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "gclaude-forward.py"
SHORT = ["--connect-timeout", "1", "--stall-timeout", "1"]   # the real ones are 5 s: too slow for tests


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Upstream:
    """A fake gateway. Records (method, path, sha256 of the body, lower-cased headers) of each request."""

    def __init__(self, name="up", refuse=False, port=None, stall_upload=False):
        self.name = name
        self.status = 200
        self.server_header = None   # the `server:` header of every answer
        self.stall_upload = stall_upload   # accept the request, then never read its body
        self.chunks = None          # answer with these chunks, chunk_delay apart, instead of a plain body
        self.chunk_delay = 0.0
        self.truncate = False       # promise Content-Length 100, send 10 bytes, close
        self.delay = 0.0            # seconds before answering
        self.close_after = False    # answer with `Connection: close`, as an HTTP/1.0 server or an error reply does
        self.requests = []
        self.upload_sizes = []
        self.server = None
        self.port = port or free_port()
        if not refuse:
            self.listen()

    def listen(self):
        up = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def handle_any(self):
                if up.stall_upload:
                    up.requests.append((self.command, self.path, None, {}))
                    time.sleep(30)
                    return
                n = int(self.headers.get("Content-Length") or 0)
                h = hashlib.sha256()
                got = 0
                while got < n:
                    piece = self.rfile.read(min(1 << 20, n - got))
                    if not piece:
                        break
                    h.update(piece)
                    got += len(piece)
                up.upload_sizes.append(got)
                up.requests.append((self.command, self.path, h.hexdigest(), {k.lower(): v for k, v in self.headers.items()}))
                time.sleep(up.delay)
                self.send_response(up.status)
                if up.server_header:
                    self.send_header("Server", up.server_header)
                if up.chunks is not None:
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for i, c in enumerate(up.chunks):
                        if i:
                            time.sleep(up.chunk_delay)
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(c), c))
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    return
                if up.truncate:
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b"0123456789")
                    self.wfile.flush()
                    self.close_connection = True
                    return
                body = ("from " + up.name).encode()
                if up.close_after:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = handle_any

        class S(ThreadingHTTPServer):
            daemon_threads = True

            def server_bind(self):   # a tiny receive window, so a stalled upload really blocks the sender
                if up.stall_upload:
                    self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                super().server_bind()

        self.server = S(("127.0.0.1", self.port), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.port

    @property
    def netloc(self):
        return "127.0.0.1:%d" % self.port

    def paths(self):
        return [(m, p) for m, p, _, _ in self.requests]

    def close(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


_procs = []


PROXY_VARS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy")


@pytest.fixture(autouse=True)
def cleanup(tmp_path, monkeypatch):
    for name in PROXY_VARS:   # the forwarder honours them; each test sets its own
        monkeypatch.delenv(name, raising=False)
    ups = []
    yield ups
    for p in _procs:
        if p.poll() is None:
            p.kill()
        p.wait()
    _procs.clear()
    for u in ups:
        u.close()


@pytest.fixture
def upstream(cleanup):
    def make(*a, **kw):
        u = Upstream(*a, **kw)
        cleanup.append(u)
        return u
    return make


def start_forwarder(primary, secondary, start="primary", probe_interval=30, watch_pid=None, tmp=None, extra=()):
    tmp = tmp or Path(os.environ.get("TMPDIR", "/tmp"))
    pf = tmp / ("port-%d" % time.time_ns())
    cmd = [sys.executable, str(SCRIPT), "--primary", primary.url, "--secondary", secondary.url, "--start", start,
           "--watch-pid", str(watch_pid or os.getpid()), "--port-file", str(pf), "--probe-interval", str(probe_interval),
           *SHORT, *extra]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    _procs.append(proc)
    deadline = time.time() + 5
    while not pf.exists():
        assert proc.poll() is None and time.time() < deadline, "forwarder did not start"
        time.sleep(0.02)
    return proc, int(pf.read_text())


def call(port, method="GET", path="/v1/models", body=None, headers=None, timeout=15):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data, r


def test_forwards_to_the_primary_byte_for_byte(upstream, tmp_path):
    a, b = upstream("primary"), upstream("secondary")
    _, port = start_forwarder(a, b, tmp=tmp_path)
    body = os.urandom(2 * 1024 * 1024)
    status, data, resp = call(port, "POST", "/v1/messages", body, {"x-api-key": "sk-secret", "anthropic-version": "2023-06-01"})
    assert (status, data) == (200, b"from primary")
    assert resp.getheader("Content-Type") == "text/plain"
    [(method, path, sha, headers)] = a.requests
    assert (method, path, sha) == ("POST", "/v1/messages", hashlib.sha256(body).hexdigest())
    assert headers["x-api-key"] == "sk-secret" and headers["anthropic-version"] == "2023-06-01"
    assert headers["host"] == a.netloc and headers["content-length"] == str(len(body))
    assert b.requests == []


def test_fails_over_when_the_primary_refuses_and_stays_there(upstream, tmp_path):
    a, b = upstream("primary", refuse=True), upstream("secondary")
    _, port = start_forwarder(a, b, tmp=tmp_path)
    assert call(port, "POST", "/v1/messages", b"x")[:2] == (200, b"from secondary")
    revived = upstream("primary-back", port=a.port)   # the primary comes back: it is not tried until a probe passes
    assert call(port, "POST", "/v1/messages", b"y")[:2] == (200, b"from secondary")
    assert len(b.requests) == 2 and revived.requests == []


@pytest.mark.parametrize("status,server", [(521, None), (522, None), (523, None), (530, None), (502, "cloudflare")])
def test_fails_over_on_cloudflare_origin_errors(upstream, tmp_path, status, server):
    a, b = upstream("primary"), upstream("secondary")
    a.status, a.server_header = status, server
    _, port = start_forwarder(a, b, tmp=tmp_path)
    assert call(port, "POST", "/v1/messages", b"hello")[:2] == (200, b"from secondary")
    assert b.requests[0][2] == hashlib.sha256(b"hello").hexdigest()   # replayed with its body
    assert call(port, "GET")[:2] == (200, b"from secondary") and a.paths() == [("POST", "/v1/messages")]


def test_does_not_replay_a_gateway_502(upstream, tmp_path):
    a, b = upstream("primary"), upstream("secondary")
    a.status = 502
    _, port = start_forwarder(a, b, tmp=tmp_path)
    status, data, _ = call(port, "POST", "/v1/messages", b"hello")
    assert (status, data) == (502, b"from primary")
    assert b.requests == []


def test_fails_over_when_the_upload_stalls(upstream, tmp_path):
    a, b = upstream("primary", stall_upload=True), upstream("secondary")
    _, port = start_forwarder(a, b, tmp=tmp_path)
    t = time.time()
    status, data, _ = call(port, "POST", "/v1/messages", os.urandom(32 * 1024 * 1024))
    assert (status, data) == (200, b"from secondary") and time.time() - t < 8
    assert len(a.requests) == 1


def test_returns_to_the_primary_after_the_probe_passes(upstream, tmp_path):
    a, b = upstream("primary"), upstream("secondary")
    _, port = start_forwarder(a, b, start="secondary", probe_interval=1, tmp=tmp_path)
    assert call(port)[:2] == (200, b"from secondary") and a.requests == []
    time.sleep(2.5)
    assert ("POST", "/health") in a.paths() and 65536 in a.upload_sizes
    assert call(port)[:2] == (200, b"from primary")


def test_does_not_return_while_the_probe_fails(upstream, tmp_path):
    a, b = upstream("primary"), upstream("secondary")
    a.status = 521
    _, port = start_forwarder(a, b, start="secondary", probe_interval=1, tmp=tmp_path)
    time.sleep(1.8)
    assert ("POST", "/health") in a.paths()
    assert call(port)[:2] == (200, b"from secondary")


def test_streams_chunks_as_they_arrive(upstream, tmp_path):
    a, b = upstream("primary"), upstream("secondary")
    a.chunks, a.chunk_delay = [b"data: one\n\n", b"data: two\n\n"], 1.0
    _, port = start_forwarder(a, b, tmp=tmp_path)
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    t = time.time()
    c.request("POST", "/v1/messages", body=b"{}")
    r = c.getresponse()
    first = r.read1(65536)
    assert first == b"data: one\n\n" and time.time() - t < 0.8
    assert r.getheader("Transfer-Encoding") == "chunked"
    assert r.read() == b"data: two\n\n" and time.time() - t >= 1.0


def test_concurrent_requests(upstream, tmp_path):
    a, b = upstream("primary"), upstream("secondary")
    a.delay = 1.0
    _, port = start_forwarder(a, b, tmp=tmp_path)
    results = []
    threads = [threading.Thread(target=lambda: results.append(call(port, "POST", "/v1/messages", b"{}")[:2])) for _ in range(2)]
    t = time.time()
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert time.time() - t < 1.8
    assert results == [(200, b"from primary")] * 2


def test_both_down_gives_a_502_naming_both_hosts(upstream, tmp_path):
    a, b = upstream("primary", refuse=True), upstream("secondary", refuse=True)
    _, port = start_forwarder(a, b, tmp=tmp_path)
    status, data, resp = call(port, "POST", "/v1/messages", b"{}")
    assert status == 502 and resp.getheader("Content-Type") == "application/json"
    assert json.loads(data) == {"type": "error", "error": {
        "type": "api_error", "message": "gclaude: neither %s nor %s answers" % (a.netloc, b.netloc)}}


def test_replies_504_when_no_headers_come_and_moves_the_next_request(upstream, tmp_path):
    """Not replayed (the gateway may be running it), but Claude Code's retry goes to the other upstream."""
    a, b = upstream("primary"), upstream("secondary")
    a.delay = 3
    _, port = start_forwarder(a, b, tmp=tmp_path, extra=["--header-timeout", "1"])
    assert call(port, "POST", "/v1/messages", b"{}")[0] == 504
    assert b.requests == []
    assert call(port, "POST", "/v1/messages", b"{}")[:2] == (200, b"from secondary")
    assert len(a.requests) == 1


def test_exits_when_the_watched_pid_is_gone(upstream, tmp_path):
    a, b = upstream("primary"), upstream("secondary")
    sleeper = subprocess.Popen(["sleep", "60"])
    proc, _ = start_forwarder(a, b, watch_pid=sleeper.pid, tmp=tmp_path)
    time.sleep(0.5)
    assert proc.poll() is None
    sleeper.kill()
    sleeper.wait()   # reaped: a zombie still answers os.kill(pid, 0)
    t = time.time()
    proc.wait(timeout=6)
    assert time.time() - t < 6


def local_non_loopback_address():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))   # picks the outgoing interface; sends nothing
        addr = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    return None if addr.startswith("127.") or addr == "0.0.0.0" else addr


def test_binds_loopback_only(upstream, tmp_path):
    a, b = upstream("primary"), upstream("secondary")
    _, port = start_forwarder(a, b, tmp=tmp_path)
    addr = local_non_loopback_address()
    if addr is None:
        pytest.skip("no non-loopback local address")
    with pytest.raises(OSError):
        socket.create_connection((addr, port), timeout=2)
    assert call(port)[:2] == (200, b"from primary")


def test_logs_only_the_switch(upstream, tmp_path):
    a, b = upstream("primary", refuse=True), upstream("secondary")
    log = tmp_path / "fwd.log"
    _, port = start_forwarder(a, b, tmp=tmp_path, extra=["--log", str(log)])
    call(port, "POST", "/v1/messages", b"secret-body", {"x-api-key": "sk-secret"})
    assert log.read_text() == "gclaude-forward: now using %s\n" % b.netloc


def test_a_truncated_response_reaches_the_client_as_a_dropped_connection(upstream, tmp_path):
    a, b = upstream("primary"), upstream("secondary")
    a.truncate = True
    _, port = start_forwarder(a, b, tmp=tmp_path)
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)   # keep-alive client: must still see EOF
    c.request("POST", "/v1/messages", body=b"{}")
    r = c.getresponse()
    t = time.time()
    with pytest.raises(http.client.IncompleteRead):
        r.read()
    assert time.time() - t < 2 and b.requests == []
    assert call(port, "POST", "/v1/messages", b"{}")[:2] == (200, b"from secondary")   # the retry: the other one


def test_passes_on_a_reply_that_closes_the_upstream_connection(upstream, tmp_path):
    """http.client drops conn.sock once such a reply's headers are read; the forwarder must still pass it on."""
    a, b = upstream("primary"), upstream("secondary")
    a.close_after = True
    _, port = start_forwarder(a, b, tmp=tmp_path)
    assert call(port)[:2] == (200, b"from primary")


def test_ssl_context_falls_back_to_the_system_bundle(tmp_path, monkeypatch):
    import importlib.util
    bundle = next((p for p in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt")
                   if os.path.isfile(p)), None)
    if bundle is None:
        pytest.skip("no system CA bundle")
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("SSL_CERT_FILE", str(empty / "none.pem"))
    monkeypatch.setenv("SSL_CERT_DIR", str(empty))
    spec = importlib.util.spec_from_file_location("gclaude_forward", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    import ssl
    assert ssl.create_default_context().cert_store_stats()["x509_ca"] == 0   # the premise: nothing by default
    ctx = mod.build_ssl_context()
    assert ctx.cert_store_stats()["x509_ca"] > 0 and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


class FakeUrl:
    def __init__(self, url):
        self.url = url


# Less than the stalled peer's kernel takes plus the sender's send buffer, so sendall() returns, but more than the
# peer takes (some 300 KB on macOS, whose loopback grows the buffer it is given; a few KB on Linux, where it holds).
SMALL_STALL = 450 * 1024


def test_fails_over_when_a_small_upload_stalls(upstream, tmp_path):
    """A body that fits in the kernel's send buffer leaves sendall() at once: the forwarder waits for the peer to
    acknowledge it all (unacknowledged bytes: the gateway cannot have the whole body) and replays when that stops."""
    a, b = upstream("primary", stall_upload=True), upstream("secondary")
    _, port = start_forwarder(a, b, tmp=tmp_path, extra=["--header-timeout", "10"])
    t = time.time()
    status, data, _ = call(port, "POST", "/v1/messages", os.urandom(SMALL_STALL))
    assert (status, data) == (200, b"from secondary") and time.time() - t < 5
    assert len(a.requests) == 1


def drop_after_body_server():
    """Reads a request's headers and body, then closes without a status line: the gateway may have run it."""
    import re
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    seen = []

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            data = b""
            while b"\r\n\r\n" not in data:
                data += c.recv(65536)
            head, rest = data.split(b"\r\n\r\n", 1)
            n = int(re.search(rb"(?i)content-length: *(\d+)", head).group(1))
            while len(rest) < n:
                rest += c.recv(65536)
            seen.append(head.split(b" ")[1])
            c.close()
    threading.Thread(target=serve, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.getsockname()[1], seen


def test_a_drop_after_the_body_is_not_replayed_but_moves_the_next_request(upstream, tmp_path):
    srv, url, seen = drop_after_body_server()
    b = upstream("secondary")
    try:
        _, port = start_forwarder(FakeUrl(url), b, tmp=tmp_path)
        status, data, _ = call(port, "POST", "/v1/messages", b"{}")
        assert status == 502 and json.loads(data)["error"]["message"] == "gclaude: %s closed the connection" % url[7:]
        assert b.requests == []
        assert call(port, "POST", "/v1/messages", b"{}")[:2] == (200, b"from secondary")
        assert seen == [b"/v1/messages"]
    finally:
        srv.close()


def test_a_client_that_goes_away_mid_stream_does_not_move_the_next_request(upstream, tmp_path):
    """The user pressed Esc: Claude Code closed its connection. The upstream is fine, so it stays current."""
    a, b = upstream("primary"), upstream("secondary")
    a.chunks, a.chunk_delay = [b"data: %d\n\n" % i for i in range(4)], 0.5
    _, port = start_forwarder(a, b, tmp=tmp_path)
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("POST", "/v1/messages", body=b"{}")
    assert c.getresponse().read1(65536) == b"data: 0\n\n"
    c.sock.shutdown(socket.SHUT_RDWR)
    c.close()
    time.sleep(2.2)   # the forwarder has tried to pass on the rest by now
    a.chunks = None
    assert call(port, "POST", "/v1/messages", b"{}")[:2] == (200, b"from primary")
    assert b.requests == []


class ConnectProxy:
    """A fake HTTPS proxy: answers CONNECT host:port (recording it and its Proxy-Authorization), then pipes the bytes
    both ways. Refuses (403) a CONNECT to a port in `refuse`."""

    def __init__(self, refuse=()):
        self.connects, self.auth, self.refuse = [], [], set(refuse)
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(c,), daemon=True).start()

    def handle(self, c):
        data = b""
        while b"\r\n\r\n" not in data:
            piece = c.recv(4096)
            if not piece:
                return c.close()
            data += piece
        head, rest = data.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        method, target = lines[0].split(" ")[:2]
        headers = dict((k.lower(), v) for k, v in (l.split(": ", 1) for l in lines[1:] if ": " in l))
        self.connects.append(target)
        self.auth.append(headers.get("proxy-authorization"))
        host, port = target.rsplit(":", 1)
        try:
            if method != "CONNECT" or int(port) in self.refuse:
                raise OSError("refused")
            u = socket.create_connection((host, int(port)), timeout=5)
        except OSError:
            c.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return c.close()
        u.settimeout(None)
        c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        if rest:
            u.sendall(rest)

        def pipe(src, dst):
            try:
                while True:
                    piece = src.recv(65536)
                    if not piece:
                        break
                    dst.sendall(piece)
            except OSError:
                pass
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass
        threading.Thread(target=pipe, args=(u, c), daemon=True).start()
        pipe(c, u)

    def close(self):
        self.srv.close()


@pytest.fixture
def no_proxy_env(monkeypatch):   # cleanup has removed every proxy variable already
    return monkeypatch


def test_goes_through_the_https_proxy_claude_code_would_use(upstream, tmp_path, no_proxy_env):
    a, b = upstream("primary"), upstream("secondary")
    proxy = ConnectProxy()
    try:
        no_proxy_env.setenv("HTTPS_PROXY", "http://me:p%%40ss@127.0.0.1:%d" % proxy.port)
        _, port = start_forwarder(a, b, tmp=tmp_path)
        assert call(port, "POST", "/v1/messages", b"hello", {"x-api-key": "sk-secret"})[:2] == (200, b"from primary")
        assert proxy.connects == [a.netloc] and proxy.auth == ["Basic bWU6cEBzcw=="]   # me:p@ss
        assert a.requests[0][3]["x-api-key"] == "sk-secret" and "proxy-authorization" not in a.requests[0][3]
    finally:
        proxy.close()


def test_falls_back_to_http_proxy_as_claude_code_does(upstream, tmp_path, no_proxy_env):
    """Claude Code (2.1.355) sends an https:// request through HTTP_PROXY when no HTTPS_PROXY is set."""
    a, b = upstream("primary"), upstream("secondary")
    proxy = ConnectProxy()
    try:
        no_proxy_env.setenv("HTTP_PROXY", "http://127.0.0.1:%d" % proxy.port)
        _, port = start_forwarder(a, b, tmp=tmp_path)
        assert call(port)[:2] == (200, b"from primary")
        assert proxy.connects == [a.netloc] and proxy.auth == [None]
    finally:
        proxy.close()


def test_no_proxy_names_hosts_that_go_direct(upstream, tmp_path, no_proxy_env):
    a, b = upstream("primary"), upstream("secondary")
    no_proxy_env.setenv("HTTPS_PROXY", "http://127.0.0.1:%d" % free_port())   # nothing there
    no_proxy_env.setenv("NO_PROXY", "example.com,127.0.0.1")
    _, port = start_forwarder(a, b, tmp=tmp_path)
    assert call(port)[:2] == (200, b"from primary")


def test_a_refused_connect_counts_as_a_connect_failure(upstream, tmp_path, no_proxy_env):
    a, b = upstream("primary"), upstream("secondary")
    proxy = ConnectProxy(refuse={a.port})
    try:
        no_proxy_env.setenv("HTTPS_PROXY", "http://127.0.0.1:%d" % proxy.port)
        _, port = start_forwarder(a, b, tmp=tmp_path)
        assert call(port, "POST", "/v1/messages", b"x")[:2] == (200, b"from secondary")
        assert proxy.connects == [a.netloc, b.netloc] and a.requests == []
    finally:
        proxy.close()


def test_the_recovery_probe_goes_through_the_proxy(upstream, tmp_path, no_proxy_env):
    a, b = upstream("primary"), upstream("secondary")
    proxy = ConnectProxy()
    try:
        no_proxy_env.setenv("HTTPS_PROXY", "http://127.0.0.1:%d" % proxy.port)
        _, port = start_forwarder(a, b, start="secondary", probe_interval=1, tmp=tmp_path)
        time.sleep(2.5)
        assert ("POST", "/health") in a.paths() and a.netloc in proxy.connects
        assert call(port)[:2] == (200, b"from primary")
    finally:
        proxy.close()
