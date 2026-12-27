# gclaude Local Forwarder Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A gclaude session keeps working when the route to the gateway changes mid-session, by sending each request through a per-session 127.0.0.1 forwarder that fails over between the gateway URL and the Iranian relay.

**Architecture:** The launcher (`gclaude` on macOS/Linux, `gclaude.cmd` on Windows) starts a forwarder bound to 127.0.0.1 and gives Claude Code `--settings {"env":{"ANTHROPIC_BASE_URL":"http://127.0.0.1:<port>"}}`. The forwarder holds two upstreams (primary = gateway `url`, secondary = relay from `fallback-settings.json`), sends each request to the current one, replays on the other when the request provably never reached the gateway, and probes the primary every 30 s while on the secondary. If the forwarder can't start, the launcher falls back to today's behavior (start-time probe, direct URL).

**Tech Stack:** Python 3 stdlib (`http.server.ThreadingHTTPServer`, `http.client`), Windows PowerShell 5.1 (`System.Net.HttpListener`, `System.Net.Http.HttpClient`, runspace pool), POSIX sh / cmd launchers, pytest.

**Spec:** `docs/superpowers/specs/2026-12-25-gclaude-local-forwarder-design.md`

## Global Constraints

- Listen on loopback only; never log or write request/response bodies, headers or keys. The only state it reports is which upstream is current (one stderr line per switch, to a log file, never the terminal).
- No relay configured, `gclaude --url …`, or the user's own `--settings`: no forwarder; behavior exactly as today.
- Forwarder start failure (no port within 2 s on macOS/Linux, 5 s by the clock on Windows, where PowerShell 5.1 starts slowly): launcher uses today's start-time probe + `fallback-settings.json` path, silently.
- Recovery probe: `POST <primary>/health` with a 64 KB zero body, 3 s timeout, every 30 s while on the secondary; 2xx–4xx = back to primary.
- Replay on the other upstream **only** when the gateway cannot have run the request: connect/TLS failure or >5 s to connect; sending the body makes no progress for 5 s; Cloudflare origin-unreachable status `521`, `522`, `523`, `530`, or `502` with `server: cloudflare`. After a replay, the other upstream becomes current. Never replay once any response byte has been passed to Claude Code.
- No response headers within 120 s after the body is sent: answer `504`; don't replay or switch.
- Both upstreams fail: answer `502` with body `{"type":"error","error":{"type":"api_error","message":"gclaude: neither <primary host> nor <secondary host> answers"}}`.
- The forwarder exits within 5 s after the session ends (watched PID gone).
- Upstream URLs from `fallback-settings.json` are already validated as `https://host[:port]` by the existing code; the forwarder also accepts `http://` (tests).

## Review Focus

1. **Concurrent requests** (main turn + title/haiku call + statusline at once) must all go through; Windows needs a worker pool, not one `GetContext()` loop. Test: two concurrent slow requests both finish (Tasks 1 and 3).
2. **Streaming not buffered:** SSE chunks must reach Claude Code as they arrive. Test: upstream sends chunk 1, waits 1 s, sends chunk 2; the client reads chunk 1 before 1 s has passed (Tasks 1 and 3).
3. **Primary dies between requests, and recovers:** the next request goes to the secondary without an error, and requests return to the primary after the probe passes. Test with the probe interval set to 1 s via `--probe-interval` (Task 1).
4. **The session ends while the forwarder is mid-stream or idle:** the forwarder exits; no orphan processes pile up across sessions. Test: kill the watched PID; the forwarder process is gone within 6 s (Tasks 1 and 3).
5. **Request with a large body (2 MB) and `Expect`/keep-alive from Node:** passes through byte-identical. Test: the upstream echoes the body's sha256; it matches (Task 1).

---

### Task 1: Python forwarder `scripts/gclaude-forward.py`

**Files:**
- Create: `scripts/gclaude-forward.py`
- Test: `tests/test_gclaude_forward.py`

**Interfaces:**
- Produces: CLI `python3 gclaude-forward.py --primary URL --secondary URL --start primary|secondary --watch-pid PID --port-file PATH [--probe-interval 30] [--log PATH]`. It binds `127.0.0.1:0`, writes the port number plus `\n` to `--port-file` (atomically, via a temp file and rename) once it's listening, then serves until `--watch-pid` is gone (checked with `os.kill(pid, 0)` every 2 s).
- Test helpers in the test file: `Upstream` (a ThreadingHTTPServer fake with knobs `status`, `server_header`, `stall_upload`, `refuse` (closed port), `chunks`, `chunk_delay`; records request paths and bodies' sha256), `start_forwarder(primary, secondary, start="primary", probe_interval=30) -> (proc, port)`.

- [ ] **Step 1: Write the failing tests** in `tests/test_gclaude_forward.py`, all against real subprocesses:
  - `test_forwards_to_the_primary_byte_for_byte`: POST `/v1/messages` with a 2 MB body and an `x-api-key` header; the primary sees the same sha256 and header; the secondary sees nothing; the status and body come back unchanged.
  - `test_fails_over_when_the_primary_refuses_and_stays_there`: primary port closed; request 1 → 200 from secondary; request 2 also goes to the secondary only (the primary isn't contacted again before a probe).
  - `test_fails_over_on_cloudflare_origin_errors` (parametrized `521`, `522`, `523`, `530`, and `502`+`server: cloudflare`): the secondary answers. `test_does_not_replay_a_gateway_502` (`502` without `server: cloudflare`): the client gets the 502; the secondary sees nothing.
  - `test_fails_over_when_the_upload_stalls`: the primary accepts the connection but stops reading the body; the secondary answers within 8 s.
  - `test_returns_to_the_primary_after_the_probe_passes`: `--start secondary --probe-interval 1`; after 2.5 s the primary has had a `POST /health` carrying 65536 bytes; the next request goes to the primary.
  - `test_streams_chunks_as_they_arrive`: chunk 1, a 1 s pause, chunk 2; chunk 1 is read in under 0.8 s.
  - `test_concurrent_requests`: two requests to an upstream that takes 1 s each finish in under 1.8 s total.
  - `test_both_down_gives_a_502_naming_both_hosts`: the JSON body matches Global Constraints.
  - `test_exits_when_the_watched_pid_is_gone`: watch a `sleep 60` child, kill it, and the forwarder exits within 6 s.
  - `test_binds_loopback_only`: the port file has a number; connecting to it on a non-loopback local address is refused (skip if the host has none).

- [ ] **Step 2: Run** `uv run pytest tests/test_gclaude_forward.py -v`. Expected: FAIL (script missing).

- [ ] **Step 3: Implement `scripts/gclaude-forward.py`.** `ThreadingHTTPServer` with `daemon_threads=True`, handler `protocol_version = "HTTP/1.1"`, every method passed through. Read the whole request body (`Content-Length`; chunked request bodies decoded), then for each upstream try in order (current first): `http.client.HTTP(S)Connection(host, port, timeout=5)`. Use `putrequest`/`putheader` with `Host` set to the upstream and hop-by-hop headers dropped (`Connection`, `Keep-Alive`, `Proxy-*`, `TE`, `Trailer`, `Transfer-Encoding`, `Upgrade`, `Expect`), `endheaders()`, and send the body in 64 KB pieces (socket timeout 5 s, so a stalled upload raises). Then set the socket timeout to 120 s for `getresponse()`, and after that to 300 s for reads. Classify failures per Global Constraints. Respond to the client with the upstream status and headers minus hop-by-hop ones, re-chunked with `Transfer-Encoding: chunked` when the upstream had no `Content-Length`, using `resp.read1(65536)` + `wfile.flush()` per piece. One upstream connection per request (no pooling in v1). Shared `current` behind a `threading.Lock`; a probe thread wakes every `probe_interval` and probes only while `current` is the secondary. Write a header comment in the style of the other scripts explaining why it exists.

- [ ] **Step 4: Run** `uv run pytest tests/test_gclaude_forward.py -v`. Expected: all PASS.

- [ ] **Step 5: Commit** `scripts/gclaude-forward.py tests/test_gclaude_forward.py`: "gclaude-forward.py: per-session 127.0.0.1 forwarder that fails over between the gateway and the relay".

### Task 2: macOS/Linux launcher wiring

**Files:**
- Modify: `scripts/claude-gateway` (constants near `GCLAUDE_SYNC` at :64; launcher text in `gclaude_files` around :683–770; `gclaude_on` :797; `gclaude_off` :828; update path :987; `status` near :854)
- Modify: `install.sh:75-77`, `Dockerfile:8`, `src/claude_proxy/client_dist.py:23` (add `scripts/gclaude-forward.py`)
- Test: `tests/test_client_scripts.py` (relay tests at :1429–1505), `tests/test_install.py` (file list, if it asserts one)

**Interfaces:**
- Consumes: Task 1's CLI.
- Produces: `GCLAUDE_FORWARD=$(dirname "$CLIENT")/gclaude-forward.py`, copied wherever `gclaude-sync.py` is copied and removed by `off`.

- [ ] **Step 1: Update and add the failing tests** in `tests/test_client_scripts.py`:
  - Rewrite `test_gclaude_starts_on_the_relay_the_dashboard_names_when_the_gateway_does_not_answer` → `test_gclaude_goes_through_the_forwarder_when_a_relay_is_known`. With a relay known, the fake claude's args start with `--settings {"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:<n>"}}`. Extend the fake claude used by `run_gclaude` so that, when `GCLAUDE_TEST_FETCH=1`, it curls `$ANTHROPIC_BASE_URL/v1/models` via the settings URL and prints the reply; it must show the stub's answer. With `stub.health = 502` at start, the forwarder starts on the secondary (`--start secondary`). Assert no `gclaude-forward` process outlives `run_gclaude` (within 6 s).
  - `test_gclaude_without_a_relay_starts_no_forwarder`: args unchanged (`claude started -p hi`).
  - `test_gclaude_url_points_one_start_at_another_gateway_url` and the own-`--settings` case: unchanged expectations (no forwarder).
  - `test_gclaude_falls_back_to_the_start_probe_when_the_forwarder_cannot_start`: replace the installed `gclaude-forward.py` with `exit 1`. With `stub.health = 502`, args are `--settings <gdir>/fallback-settings.json -p hi` (today's behavior), and stderr is empty.
  - `test_gclaude_off_removes_the_forwarder_copy`.

- [ ] **Step 2: Run** `uv run pytest tests/test_client_scripts.py -k "gclaude" -v`. Expected: the new and rewritten tests FAIL.

- [ ] **Step 3: Implement in the launcher text.** After the existing probe `wait`, and only when `$probe` was started (relay known), there is no `--url`, and there is no own `--settings`: `start=primary` (or `secondary` when the probe failed). Run `python3 "$GCLAUDE_FORWARD" --primary <url> --secondary <relay> --start $start --watch-pid $$ --port-file "$pf" --log "$CLAUDE_CONFIG_DIR/gclaude-forward.log" </dev/null >/dev/null 2>&1 &`. Wait up to 2 s (20 × 0.1 s) for `$pf`. On success, `set -- --settings "{\"env\": {\"ANTHROPIC_BASE_URL\": \"http://127.0.0.1:$port\"}}" "$@"` and skip the `fallback-settings.json` branch; otherwise kill it and keep today's branch. Read the relay URL with the same python one-liner `status` uses (:854). `$$` survives `exec claude`, so the forwarder's PID watch ends it with the session. Update the launcher's comments and the script header (:40-ish) in the existing voice. Copy/remove `gclaude-forward.py` next to every `gclaude-sync.py` copy/remove, and add it to `install.sh`, `Dockerfile` and `client_dist.FILES`.

- [ ] **Step 4: Run** `uv run pytest tests/test_client_scripts.py tests/test_install.py tests/test_gclaude_forward.py -v`. Expected: PASS. Then run the full suite: `uv run pytest -q`. Expected: no new failures.

- [ ] **Step 5: Commit** the files above: "gclaude (macOS/Linux) sends requests through gclaude-forward.py when a relay is known, so a session switches between the gateway and the relay as either stops answering".

### Task 3: Windows forwarder and `gclaude.cmd` wiring

**Files:**
- Create: `scripts/windows/gclaude-forward.ps1`
- Modify: `scripts/windows/claude-gateway.ps1` (copy beside `statusline.ps1` at :530 and :693; remove in `off` near :612; launcher lines around :425–445)
- Test: `tests/test_windows_client.py` (relay tests at :638–670; add the new script to `test_the_scripts_parse`'s parametrization)

**Interfaces:**
- Consumes: the same behavior contract as Task 1 (Global Constraints), with the same parameter names: `-Primary -Secondary -Start primary|secondary -PortFile -ProbeInterval 30 -Log`. No `-WatchPid`: it watches its parent process (the `cmd.exe` running `gclaude.cmd`), found via `Get-CimInstance Win32_Process -Filter "ProcessId=$PID"` → `ParentProcessId`.
- Produces: `%CLAUDE_CONFIG_DIR%\..\gclaude-forward.ps1`, at the same place `statusline.ps1` is copied to.

- [ ] **Step 1: Write the failing tests** (`@on_windows`, run on the VM per `docs/windows-test-vm.md`). Port Task 1's test list to drive `gclaude-forward.ps1` directly: byte-for-byte, refuse→failover, Cloudflare 52x, no replay of a plain 502, probe return with `-ProbeInterval 1`, streaming chunk timing, concurrency, both down, exit when the parent is gone. Rewrite `test_gclaude_starts_on_the_relay_…` like Task 2's launcher test: `claude_saw` shows `--settings {"env": {"ANTHROPIC_BASE_URL": "http://localhost:<n>"}} -p hi`, the fake claude can fetch through it, and the fallback-on-start-failure and own-`--settings` cases behave as in Task 2. The parse test runs on every platform where `pwsh` exists.

- [ ] **Step 2: Run** on the VM: `uv run pytest tests/test_windows_client.py -k "forward or relay" -v`. Expected: FAIL.

- [ ] **Step 3: Implement `gclaude-forward.ps1`.** Pick a free port with `[Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)`, read the port and stop it. `HttpListener` prefix `http://localhost:<port>/` (no URL ACL or admin needed for `localhost`). A `RunspacePool` of 32 workers, each looping `GetContext()` and handling one request. Use one shared `HttpClient` (handler `AllowAutoRedirect=$false`, `UseProxy` per system default). The request body goes into a `byte[]`; `SendAsync(..., ResponseHeadersRead)`; the response is copied in 64 KB reads with `OutputStream.Flush()` each, with `SendChunked = $true` when there's no length. Shared `current` in a synchronized hashtable. Failure classification and timeouts follow Global Constraints: connect over 5 s comes from a `CancellationTokenSource` on the send until headers, and the upload stall from a progress-watching wrapper `HttpContent`, or from a 5 s token reset on each 64 KB written if that's simpler. A probe runspace and a parent-watch loop on the main thread; on exit, `Stop()` the listener. Write the port file atomically. Launcher (`gclaude.cmd` lines in `claude-gateway.ps1`): when `GW_RELAY` logic would run (relay known, no own `--settings`, no `--url`), start it with `start "" /b powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "…\gclaude-forward.ps1" … -Start primary|secondary` and poll the port file for up to 5 s, measured with `%time%` (ping is only a pause between looks; a lease file the launcher creates first and removes on give-up, sign-in failure or session end makes a late forwarder exit). Then set `GW_ARGS=--settings "{\"env\": {\"ANTHROPIC_BASE_URL\": \"http://localhost:<port>\"}}"`; on failure, keep today's `GW_ARGS`. Comments in the existing `rem` style.

- [ ] **Step 4: Run** on the VM: `uv run pytest tests/test_windows_client.py -v`, and on the Mac: `uv run pytest -q`. Expected: PASS, no new failures.

- [ ] **Step 5: Commit** `scripts/windows/gclaude-forward.ps1 scripts/windows/claude-gateway.ps1 tests/test_windows_client.py`: "gclaude (Windows) goes through gclaude-forward.ps1 when a relay is known: mid-session switching between the gateway and the relay".
