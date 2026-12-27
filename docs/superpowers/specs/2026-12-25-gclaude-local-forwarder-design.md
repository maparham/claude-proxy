# gclaude local forwarder: switch gateway URL mid-session

## Why
gclaude picks `claude.rahkar.pro` or the Iranian relay `claude-ir.rahkar.pro` once, at start (64 KB probe of
`/health`, 3 s). Claude Code reads `ANTHROPIC_BASE_URL` only at start, so a session stays on that URL even when
the route that works changes: VPN toggled, laptop changes network, Cloudflare blocked from Iran mid-session,
or the relay/its Xray tunnel goes down. The session must keep working through all four, in both directions,
without a restart.

## Goals / non-goals
- Goal: every request goes to whichever of the two gateways works *now*; switching is automatic and silent.
- Goal: macOS/Linux and Windows in the same change.
- Non-goal: choosing by country (reachability already covers it); server/DNS changes; more than two URLs.
- Anti-goal: a session that breaks or hangs when the forwarder dies or both routes are down; anything that
  logs or stores request bodies or keys.

## Approaches
- **Local forwarder (picked).** Claude Code points at `http://127.0.0.1:<port>`; a per-session forwarder sends
  each request to the current upstream and fails over. Covers all four cases.
- Geo-DNS on `claude.rahkar.pro`: no client change, but blind to relay-down/Cloudflare-blocked, lags VPN toggles
  (DNS caching), needs paid geo-steering and a relay cert for the main name.
- Restart prompt via hook: simple but manual and interrupts work.

## Design
- **Where.** macOS/Linux: `gclaude-forward.py` (python3, stdlib only: `asyncio` streams + `ssl`), copied beside
  `gclaude-sync.py`. Windows: a PowerShell forwarder (`HttpListener` + `HttpClient`, streamed), written by
  `claude-gateway.ps1` beside `statusline.ps1`, started hidden from `gclaude.cmd`.
- **Upstreams.** Primary = gateway `url`; secondary = relay from `fallback-settings.json`. No relay configured,
  or `gclaude --url` / own `--settings` given: no forwarder, behaviour as today.
- **Start.** The launcher starts the forwarder on port 0, reads the chosen port from its first stdout line
  (≤1 s; on any failure fall back to today's start-time probe and direct URL), then passes
  `--settings '{"env":{"ANTHROPIC_BASE_URL":"http://127.0.0.1:<port>"}}'`. The existing start probe seeds which
  upstream is "current".
- **Per request.** Buffer the request body (needed to replay), send to current upstream. Connect/TLS error, or
  no response headers within a timeout, or a Cloudflare 5xx (520–530) *before any response byte is passed on*:
  replay once on the other upstream and make it current. Once bytes flow (SSE), stream through untouched; a
  mid-stream drop is passed on as a dropped connection, Claude Code retries, and the retry fails over.
- **Recovery.** While on the secondary, re-probe the primary (`/health`, 64 KB POST, as today) every 30 s; switch
  back when it answers 2xx–4xx.
- **Lifetime.** Bound to 127.0.0.1 only; exits when the launcher's PID (which `exec claude` keeps) is gone,
  checked every few seconds. One forwarder per session.
- **Pass-through.** Headers (incl. `x-api-key`/`Authorization`, `anthropic-*`), status, and body forwarded as-is;
  `Host` rewritten to the upstream. Nothing logged beyond which upstream is current.
- **Statusline.** Uses `ANTHROPIC_BASE_URL`, so it goes through the forwarder too; no change needed.

## Left to the builder
Exact timeouts (header timeout must allow slow first tokens — measure), keep-alive pooling to upstreams,
test layout (extend `tests/test_client_scripts.py` / `tests/test_windows_client.py`; a fake two-upstream test
where one dies mid-session), and verifying on the Windows VM (`docs/windows-test-vm.md`).

## Amendments after the final review (2026-12-27)
- **Proxy.** Claude Code sends the forwarder's `http://127.0.0.1`/`localhost` URL through `HTTP_PROXY`, so the
  launchers add `127.0.0.1,localhost` to `NO_PROXY` (user's entries kept) when the forwarder is used. The forwarders
  themselves go through the proxy Claude Code would use for an https URL (`https_proxy`/`HTTPS_PROXY`, else
  `http_proxy`/`HTTP_PROXY`, as Claude Code 2.1.355 does), by CONNECT, honouring `NO_PROXY`; a refused CONNECT is a
  connect failure (replayable).
- **Small stalled uploads.** "Sent" means acknowledged: after writing the body the forwarder waits for the send queue
  to drain (SO_NWRITE on macOS, SIOCOUTQ on Linux, SIO_TCP_INFO on Windows) and replays when it makes no progress
  for 5 s; where it can't read the queue it behaves as before.
- **504 / drop.** Still never replayed, but a 504, a drop after the body, or an upstream breaking off a reply makes
  the other upstream current, so Claude Code's retry goes there. The client going away changes nothing.
- **Windows start.** `gclaude.cmd` starts the forwarder before the dashboard and `/health` requests, so PowerShell's
  start overlaps them; a failed `/health` leaves `PORTFILE.secondary`, read before the first request. A failed start
  (or a script PowerShell won't run) leaves `PORTFILE.fail`, which ends the 5 s wait at once.
