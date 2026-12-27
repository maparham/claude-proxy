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
- It replays on the other upstream, once, ONLY when the gateway cannot have run the request: the connect or TLS
  handshake fails or takes over 5 s; sending the body makes no progress for 5 s (or the connection breaks while
  sending); or the upstream answers Cloudflare's origin-unreachable 521, 522, 523, 530, or 502 with `server:
  cloudflare`. The upstream that then answers becomes current (stays until the next switch).
- Never replays once a response byte was passed on, and never after the body was sent and the connection broke
  without a status line (the gateway may have run it): that answers 502. A real gateway 502 (no `server:
  cloudflare`) is passed on, not replayed.
- No response headers within 120 s after the body was sent: answers 504, no replay, no switch.
- Both upstreams fail: answers 502 {"type":"error","error":{"type":"api_error","message":"gclaude: neither
  <primary host> nor <secondary host> answers"}}.
- Streaming is not buffered: a body with no Content-Length (SSE) goes to Claude Code in the pieces it arrives in
  (re-chunked). A drop mid-stream is passed on as a dropped connection; Claude Code retries and the retry fails over.
- Requests are served in parallel (main turn, title call, statusline), one upstream connection each.

Recovery: while the secondary is current, every --probe-interval seconds (default 30) it POSTs 64 KB of zeros to
<primary>/health (the same probe gclaude makes at start, 3 s timeout); a 2xx-4xx answer makes the primary current.

Privacy: never logs or stores bodies, headers or keys. With --log, the only thing written is one line per switch
(which upstream is current), so nothing reaches the terminal. Upstreams are https://host[:port] (http:// for tests);
it never uses proxy environment variables. Hidden flags --connect-timeout, --stall-timeout and --header-timeout
(5, 5, 120 s) exist for the tests.
"""
import argparse
import http.client
import json
import os
import socket
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOP_BY_HOP = {"connection", "keep-alive", "te", "trailer", "transfer-encoding", "upgrade", "expect"}
CLOUDFLARE_ORIGIN_DOWN = (521, 522, 523, 530)
CHUNK = 65536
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
        if not self.https:
            return http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        return http.client.HTTPSConnection(self.host, self.port, timeout=timeout, context=SSL_CONTEXT)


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

    def relay(self, conn, resp):
        """Pass the response on in the pieces it arrives in. After this starts, nothing is replayed."""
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
                piece = resp.read1(CHUNK)
                if not piece:
                    break
                sent += len(piece)
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece) if chunked else piece)
                self.wfile.flush()
            if want is not None and sent < want:   # upstream closed early: read1 returns b"" without raising
                raise ConnectionError("truncated")
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except Exception:   # upstream or client dropped mid-stream: pass it on as a dropped connection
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
            except NoHeaders:
                return self.send_error_json(504, "Gateway Timeout", "gclaude: %s sent no reply" % up.netloc)
            except Dropped:
                return self.send_error_json(502, "Bad Gateway", "gclaude: %s closed the connection" % up.netloc)
            if failed:
                server.state.switch(index)
            return self.relay(conn, resp)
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
