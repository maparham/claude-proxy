#!/usr/bin/env python3
"""Per-session local forwarder for gclaude: one 127.0.0.1 URL that follows whichever gateway answers; stdlib only.

    gclaude-forward.py --primary URL --secondary URL --start primary|secondary --watch-pid PID --port-file PATH
                       [--probe-interval 30] [--log PATH]

Why: Claude Code reads ANTHROPIC_BASE_URL once, at start, so a session stays on the URL gclaude picked even when the
route that works changes (VPN toggled, a new network, Cloudflare blocked from Iran, the relay or its tunnel down).
gclaude starts this forwarder per session and points Claude Code at http://127.0.0.1:<port>; each request goes to the
upstream that works now: <primary> is the gateway, <secondary> the Iranian relay. It binds 127.0.0.1 on a free port,
writes the port and a newline to --port-file (temp file, then rename) once it is listening, and exits within a few
seconds after --watch-pid is gone (checked every 2 s), so one session never leaves a forwarder behind.

What it does with a request (everything else is passed through as is: method, path, headers incl. x-api-key and
Authorization, status, body; only Host is rewritten to the upstream and hop-by-hop headers are dropped):
- It reads the whole request body first (needed to replay it), then sends it to the current upstream.
- It replays on the other upstream, once, ONLY when the gateway cannot have run the request: the connect (proxy
  CONNECT included) or TLS handshake fails or takes over 5 s; sending the body makes no progress for 5 s (or the
  connection breaks while sending); or the upstream answers Cloudflare's origin-unreachable 521, 522, 523, 530, or
  502 with `server: cloudflare`. The upstream that then answers becomes current (stays until the next switch).
  "Sent" means the peer acknowledged it: a body that fits in the kernel's send buffer leaves sendall() at once, so
  it then waits for the send queue to empty (SO_NWRITE on macOS, SIOCOUTQ on Linux; elsewhere it doesn't wait).
- Never replays once a response byte was passed on, and never after the body was sent and the connection broke
  without a status line (the gateway may have run it): that answers 502. A real gateway 502 (no `server:
  cloudflare`) is passed on, not replayed.
- No response headers within 120 s after the body was sent: answers 504, no replay.
- After that 502 or 504, or when the upstream breaks off a reply, the other upstream becomes current, so Claude
  Code's retry goes there. Claude Code closing its own connection (Esc) changes nothing.
- Both upstreams fail: answers 502 {"type":"error","error":{"type":"api_error","message":"gclaude: neither
  <primary host> nor <secondary host> answers"}}.
- Streaming is not buffered: a body with no Content-Length (SSE) goes to Claude Code in the pieces it arrives in
  (re-chunked). A drop mid-stream is passed on as a dropped connection; Claude Code's retry goes to the other one.
- Requests are served in parallel (main turn, title call, statusline), one upstream connection each.

Recovery: while the secondary is current, every --probe-interval seconds (default 30) it POSTs 64 KB of zeros to
<primary>/health (the same probe gclaude makes at start, 3 s timeout); a 2xx-4xx answer makes the primary current.

Privacy: never logs or stores bodies, headers or keys. With --log, the only thing written is one line per switch
(which upstream is current), so nothing reaches the terminal. Upstreams are https://host[:port] (http:// for tests).

Proxy: as Claude Code does for an https:// URL, it goes through https_proxy/HTTPS_PROXY, else http_proxy/HTTP_PROXY
(an http:// proxy URL, user:password@ allowed; others are ignored), with a CONNECT tunnel, except to hosts NO_PROXY
names; never the system's proxy settings, which Claude Code ignores too. gclaude adds 127.0.0.1 and localhost to
NO_PROXY for Claude Code only after this has started.

Hidden flags --connect-timeout, --stall-timeout and --header-timeout (5, 5, 120 s) exist for the tests.
"""
import argparse
import base64
import http.client
import json
import os
import socket
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

HOP_BY_HOP = {"connection", "keep-alive", "te", "trailer", "transfer-encoding", "upgrade", "expect"}
CLOUDFLARE_ORIGIN_DOWN = (521, 522, 523, 530)
CHUNK = 65536
SO_NWRITE = 0x1024   # macOS: bytes in the socket's send queue (not yet acknowledged)
SIOCOUTQ = 0x5411    # Linux: the same, through ioctl
CA_BUNDLES = ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt")


def build_ssl_context():
    """Default verifying context; if Python has no CA certs (python.org macOS build without "Install Certificates"),
    load the system bundle. Verification is never turned off."""
    ctx = ssl.create_default_context()
    if ctx.cert_store_stats()["x509_ca"] == 0:
        capath = ssl.get_default_verify_paths().capath
        if not (capath and os.path.isdir(capath) and os.listdir(capath)):
            for bundle in CA_BUNDLES:
                if os.path.isfile(bundle):
                    ctx.load_verify_locations(cafile=bundle)
                    break
    return ctx


SSL_CONTEXT = None
PROXIES = {}   # getproxies_environment(), read once
PROXY = None   # (host, port, CONNECT headers) of the proxy Claude Code would use, or None


def read_proxy():
    """The proxy Claude Code uses for an https:// URL: https_proxy/HTTPS_PROXY, else http_proxy/HTTP_PROXY."""
    global PROXIES, PROXY
    PROXIES = getproxies_environment()
    url = PROXIES.get("https") or PROXIES.get("http")
    if not url:
        return
    parts = urlsplit(url if "://" in url else "http://" + url)
    try:
        if parts.scheme != "http" or not parts.hostname:
            return
        headers = {}
        if parts.username is not None:
            cred = "%s:%s" % (unquote(parts.username), unquote(parts.password or ""))
            headers["Proxy-Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
        PROXY = (parts.hostname, parts.port or 80, headers)
    except ValueError:   # a bad port
        return


def unsent(sock):
    """Bytes the kernel still holds for this socket (unsent or not yet acknowledged); None where it can't tell."""
    try:
        if sys.platform == "darwin":
            return sock.getsockopt(socket.SOL_SOCKET, SO_NWRITE)
        if sys.platform.startswith("linux"):
            import fcntl
            import struct
            return struct.unpack("i", fcntl.ioctl(sock.fileno(), SIOCOUTQ, b"\0\0\0\0"))[0]
    except (OSError, ValueError):
        pass
    return None


def drained(sock, stall_timeout):
    """Waits for the peer to acknowledge everything sent; False when that makes no progress for stall_timeout."""
    left = unsent(sock)
    last, since = left, time.monotonic()
    while left:   # None (can't tell) or 0: done
        if left < last:
            last, since = left, time.monotonic()
        elif time.monotonic() - since >= stall_timeout:
            return False
        time.sleep(0.01)
        left = unsent(sock)
    return True


def hop_by_hop(name):
    name = name.lower()
    return name in HOP_BY_HOP or name.startswith("proxy-")


class Upstream:
    def __init__(self, url):
        parts = urlsplit(url)
        self.https = parts.scheme == "https"
        self.host = parts.hostname
        self.port = parts.port or (443 if self.https else 80)
        self.netloc = parts.netloc
        self.prefix = parts.path.rstrip("/")

    def connection(self, timeout):
        proxy = PROXY if PROXY and not proxy_bypass_environment(self.netloc, PROXIES) else None
        host, port = (proxy[0], proxy[1]) if proxy else (self.host, self.port)
        if self.https:
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=SSL_CONTEXT)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        if proxy:   # a CONNECT tunnel; a refusal raises OSError in connect(), as a failed connect does
            conn.set_tunnel(self.host, self.port, headers=proxy[2])
        return conn


class Replayable(Exception):
    """The gateway cannot have run this request: try the other upstream."""


class NoHeaders(Exception):
    """No response headers within the header timeout: 504, no replay."""


class Dropped(Exception):
    """The body was sent, then the connection broke with no status line: the gateway may have run it."""


class State:
    def __init__(self, upstreams, start):
        self.upstreams = upstreams   # [primary, secondary]
        self.current = 0 if start == "primary" else 1
        self.lock = threading.Lock()

    def order(self):
        with self.lock:
            return [self.current, 1 - self.current]

    def switch(self, index):
        with self.lock:
            if self.current == index:
                return
            self.current = index
        print("gclaude-forward: now using %s" % self.upstreams[index].netloc, file=sys.stderr, flush=True)

    def on_secondary(self):
        with self.lock:
            return self.current == 1


def probe_primary(primary):
    """Same probe as gclaude's start: POST 64 KB to /health, 3 s; 2xx-4xx means the gateway answers."""
    try:
        conn = primary.connection(3)
        try:
            conn.request("POST", primary.prefix + "/health", body=bytes(65536),
                         headers={"Content-Type": "application/octet-stream"})
            return 200 <= conn.getresponse().status < 500
        finally:
            conn.close()
    except Exception:
        return False


def probe_loop(state, interval):
    while True:
        time.sleep(interval)
        if state.on_secondary() and probe_primary(state.upstreams[0]):
            state.switch(0)


def watch_pid(pid):
    while True:
        time.sleep(2)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            os._exit(0)
        except PermissionError:
            pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (OSError, ValueError):
            self.close_connection = True

    def read_body(self):
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            out = []
            while True:
                size = int(self.rfile.readline(65537).split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline(65537).strip():   # trailers
                        pass
                    return b"".join(out)
                out.append(self.rfile.read(size))
                self.rfile.readline(3)
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def send_error_json(self, code, reason, message):
        body = json.dumps({"type": "error", "error": {"type": "api_error", "message": message}},
                          separators=(",", ":")).encode()
        self.send_response_only(code, reason)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_upstream(self, up, body, timeouts):
        """Connect and send the request; returns (conn, response) once the headers arrived."""
        connect_timeout, stall_timeout, header_timeout = timeouts
        conn = up.connection(connect_timeout)
        try:
            try:
                conn.connect()
            except OSError:   # includes timeouts, DNS and TLS errors
                raise Replayable()
            conn.sock.settimeout(stall_timeout)
            try:
                conn.putrequest(self.command, up.prefix + self.path, skip_host=True, skip_accept_encoding=True)
                conn.putheader("Host", up.netloc)
                for name, value in self.headers.items():
                    if not hop_by_hop(name) and name.lower() not in ("host", "content-length"):
                        conn.putheader(name, value)
                if body or self.command in ("POST", "PUT", "PATCH"):
                    conn.putheader("Content-Length", str(len(body)))
                conn.endheaders()
                for i in range(0, len(body), CHUNK):   # a piece at a time: each gets its own stall timeout
                    conn.sock.sendall(body[i:i + CHUNK])
            except OSError:   # stalled (timeout) or broken before the body was fully sent
                raise Replayable()
            if not drained(conn.sock, stall_timeout):   # the peer stopped taking it: it can't have the whole body
                raise Replayable()
            sock = conn.sock   # getresponse() drops conn.sock when the reply closes the connection; resp still reads it
            sock.settimeout(header_timeout)
            try:
                resp = conn.getresponse()
            except socket.timeout:
                raise NoHeaders()
            except (OSError, http.client.HTTPException):
                raise Dropped()
            if resp.status in CLOUDFLARE_ORIGIN_DOWN or (
                    resp.status == 502 and "cloudflare" in (resp.getheader("Server") or "").lower()):
                raise Replayable()
            sock.settimeout(300)
            return conn, resp
        except BaseException:
            conn.close()
            raise

    def relay(self, conn, resp, index):
        """Pass the response on in the pieces it arrives in. After this starts, nothing is replayed. When the upstream
        breaks off (not when the client goes away), the other upstream becomes current."""
        upstream_broke = False
        try:
            has_length = resp.getheader("Content-Length") is not None
            no_body = self.command == "HEAD" or resp.status in (204, 304) or resp.status < 200
            chunked = not has_length and not no_body and self.request_version == "HTTP/1.1"
            self.send_response_only(resp.status, resp.reason)
            for name, value in resp.getheaders():
                if not hop_by_hop(name):
                    self.send_header(name, value)
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            elif not has_length and not no_body:
                self.close_connection = True
            self.end_headers()
            self.wfile.flush()
            want = int(resp.getheader("Content-Length") or 0) if has_length and not no_body else None
            sent = 0
            while not no_body:
                try:
                    piece = resp.read1(CHUNK)
                except Exception:
                    upstream_broke = True
                    raise
                if not piece:
                    break
                sent += len(piece)
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece) if chunked else piece)
                self.wfile.flush()
            if want is not None and sent < want:   # upstream closed early: read1 returns b"" without raising
                upstream_broke = True
                raise ConnectionError("truncated")
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except Exception:   # upstream or client dropped mid-stream: pass it on as a dropped connection
            if upstream_broke:
                self.server.state.switch(1 - index)
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)   # the client sees EOF now, not on its own timeout
            except OSError:
                pass
        finally:
            conn.close()

    def forward(self):
        server = self.server
        try:
            body = self.read_body()
        except (OSError, ValueError):
            self.close_connection = True
            return
        order = server.state.order()
        failed = 0
        for index in order:
            up = server.state.upstreams[index]
            try:
                conn, resp = self.send_upstream(up, body, server.timeouts)
            except Replayable:
                failed += 1
                continue
            except NoHeaders:   # not replayed, but Claude Code's retry goes to the other one
                server.state.switch(1 - index)
                return self.send_error_json(504, "Gateway Timeout", "gclaude: %s sent no reply" % up.netloc)
            except Dropped:
                server.state.switch(1 - index)
                return self.send_error_json(502, "Bad Gateway", "gclaude: %s closed the connection" % up.netloc)
            if failed:
                server.state.switch(index)
            return self.relay(conn, resp, index)
        ups = server.state.upstreams
        self.send_error_json(502, "Bad Gateway", "gclaude: neither %s nor %s answers" % (ups[0].netloc, ups[1].netloc))

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = forward


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def handle_error(self, request, client_address):
        pass


def main():
    global SSL_CONTEXT
    SSL_CONTEXT = build_ssl_context()
    read_proxy()
    ap = argparse.ArgumentParser()
    ap.add_argument("--primary", required=True)
    ap.add_argument("--secondary", required=True)
    ap.add_argument("--start", choices=("primary", "secondary"), default="primary")
    ap.add_argument("--watch-pid", type=int, required=True)
    ap.add_argument("--port-file", required=True)
    ap.add_argument("--probe-interval", type=float, default=30)
    ap.add_argument("--log")
    ap.add_argument("--connect-timeout", type=float, default=5, help=argparse.SUPPRESS)
    ap.add_argument("--stall-timeout", type=float, default=5, help=argparse.SUPPRESS)
    ap.add_argument("--header-timeout", type=float, default=120, help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.log:
        sys.stderr = open(args.log, "a", buffering=1)
    server = Server(("127.0.0.1", 0), Handler)
    server.state = State([Upstream(args.primary), Upstream(args.secondary)], args.start)
    server.timeouts = (args.connect_timeout, args.stall_timeout, args.header_timeout)
    threading.Thread(target=watch_pid, args=(args.watch_pid,), daemon=True).start()
    threading.Thread(target=probe_loop, args=(server.state, args.probe_interval), daemon=True).start()
    tmp = args.port_file + ".tmp"
    with open(tmp, "w") as f:
        f.write("%d\n" % server.server_address[1])
    os.replace(tmp, args.port_file)
    server.serve_forever()


if __name__ == "__main__":
    main()
