# gclaude-forward.ps1: gclaude's per-session local forwarder on Windows, the form of scripts/gclaude-forward.py there.
#
#   powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File gclaude-forward.ps1 -Primary URL
#              -Secondary URL|SETTINGS-FILE -Start primary|secondary -PortFile PATH [-Lease PATH] [-ProbeInterval 30]
#              [-Log PATH]
#
# Why: Claude Code reads ANTHROPIC_BASE_URL once, at start, so a session stays on the URL gclaude picked even when the
# route that works changes (VPN toggled, a new network, Cloudflare blocked from Iran, the relay or its tunnel down).
# gclaude.cmd starts this per session and points Claude Code at http://localhost:<port>; each request goes to the
# upstream that works now: -Primary is the gateway, -Secondary the Iranian relay (a URL, or gclaude's
# fallback-settings.json, whose env.ANTHROPIC_BASE_URL names it). It answers localhost only, on a free port, and
# writes the port to -PortFile (a temp file, then a rename) once it listens. It exits within a few seconds after its
# parent (the cmd.exe running gclaude.cmd) is gone, or after the -Lease file (without one, -PortFile) is removed:
# gclaude.cmd creates the lease before starting it and removes it when the session ends or when it gave up waiting
# for the port (typed in a cmd window, gclaude runs in that window's own cmd.exe, which goes on). A lease already
# gone when it is ready to write the port: it exits without writing it. It touches the lease every 10 minutes, so
# gclaude.cmd's sweep of leftovers two or more days old (a closed console window leaves its files) spares it. On exit
# it removes its files. A start that fails (a bad argument, no listener, PowerShell's constrained language) leaves
# PORTFILE.fail, so gclaude.cmd stops waiting for the port at once.
# gclaude.cmd starts it before its own /health check, so PowerShell's slow start overlaps that; it starts on -Start
# (default primary) and, when PORTFILE.secondary exists at its first request (gclaude.cmd's check failed), on the
# secondary instead, read once.
#
# What it does with a request (everything else is passed through as is: method, path, headers incl. x-api-key and
# Authorization, status, body; only Host is rewritten to the upstream and hop-by-hop headers are dropped):
# - It reads the whole request body first (needed to replay it), then sends it to the current upstream.
# - It replays on the other upstream, once, ONLY when the gateway cannot have run the request: the connect or TLS
#   handshake fails or takes over 5 s; sending the body makes no progress for 5 s (or the connection breaks while
#   sending); or the upstream answers Cloudflare's origin-unreachable 521, 522, 523, 530, or 502 with `server:
#   cloudflare`. The upstream that then answers becomes current (stays until the next switch). "Sent" means the
#   peer acknowledged it: a body that fits in the send buffer is written at once, so it then waits until the peer
#   has acknowledged as many bytes as it wrote (SIO_TCP_INFO on Windows 10 1703 and later, SO_NWRITE on macOS;
#   elsewhere, or when that can't be read, it doesn't wait).
# - Never replays once a response byte was passed on, and never after the body was sent and the connection broke
#   without a status line (the gateway may have run it): that answers 502. A real gateway 502 is passed on.
# - No response headers within 120 s after the body was sent: answers 504, no replay.
# - After that 502 or 504, or when the upstream breaks off a reply, the other upstream becomes current, so Claude
#   Code's retry goes there. Claude Code closing its own connection (Esc) changes nothing.
# - Both upstreams fail: answers 502 {"type":"error","error":{"type":"api_error","message":"gclaude: neither
#   <primary host> nor <secondary host> answers"}}.
# - Streaming is not buffered: a body with no Content-Length (SSE) goes to Claude Code in the pieces it arrives in
#   (re-chunked). A drop mid-stream, or a reply shorter than its Content-Length, is passed on as a dropped connection.
# - Requests are served in parallel (main turn, title call, statusline) by 16 workers, one upstream connection each.
#
# Recovery: while the secondary is current, every -ProbeInterval seconds (default 30) it POSTs 64 KB of zeros to
# <primary>/health (the same probe gclaude makes at start, 3 s timeouts); a 2xx-4xx answer makes the primary current.
#
# Privacy: never logs or stores bodies, headers or keys. With -Log, the only thing written is one line per switch
# (which upstream is current), so nothing reaches the terminal. It speaks HTTP itself over TcpClient/SslStream (TLS 1.2,
# the system's certificate checks).
#
# Proxy: as Claude Code does for an https:// URL, it goes through https_proxy/HTTPS_PROXY, else http_proxy/HTTP_PROXY
# (an http:// proxy URL, user:password@ allowed; others are ignored), with a CONNECT tunnel, except to hosts NO_PROXY
# names; never the system's (WinINET) proxy, which Claude Code ignores too. A refused CONNECT is a failed connect.
# gclaude.cmd adds localhost to NO_PROXY for Claude Code only after this has started.
# -ConnectTimeout, -StallTimeout and -HeaderTimeout (5, 5, 120 s) exist for the tests. Windows PowerShell 5.1; it also
# runs under pwsh elsewhere, where its tests check it.

param(
  [Parameter(Mandatory = $true)][string]$Primary,
  [Parameter(Mandatory = $true)][string]$Secondary,
  [ValidateSet('primary', 'secondary')][string]$Start = 'primary',
  [Parameter(Mandatory = $true)][string]$PortFile,
  [string]$Lease = '',
  [double]$ProbeInterval = 30,
  [string]$Log = '',
  [double]$ConnectTimeout = 5,
  [double]$StallTimeout = 5,
  [double]$HeaderTimeout = 120
)

$ErrorActionPreference = 'Stop'

trap {   # a start that fails: PORTFILE.fail tells gclaude.cmd to stop waiting (New-Item: constrained language allows it)
  try { New-Item -ItemType File -Force -Path "$PortFile.fail" | Out-Null } catch { }
  try { [Environment]::Exit(1) } catch { }
  exit 1
}

# What the workers and the probe share; text, so each runspace parses its own copy (a scriptblock would run back in
# this one, which is busy watching the parent).
$Lib = @'
$ErrorActionPreference = 'Stop'
$Latin1 = [Text.Encoding]::GetEncoding(28591)
$HopByHop = @('connection', 'keep-alive', 'te', 'trailer', 'transfer-encoding', 'upgrade', 'expect', 'host', 'content-length')
$OnWindows = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
$OnMac = [bool](Get-Variable -Name IsMacOS -ValueOnly -ErrorAction SilentlyContinue)

function Use-Upstream($shared, [int]$index) {   # makes it current; one log line when that is a switch
  [Threading.Monitor]::Enter($shared.SyncRoot)
  try {
    if ($shared.Current -eq $index) { return }
    $shared.Current = $index
    $line = 'gclaude-forward: now using ' + $shared.Ups[$index].Netloc
    if ($shared.Log) { try { [IO.File]::AppendAllText($shared.Log, $line + "`n") } catch { } } else { [Console]::Error.WriteLine($line) }
  } finally { [Threading.Monitor]::Exit($shared.SyncRoot) }
}

function Close-Conn($conn) {
  if ($conn) { try { $conn.Stream.Dispose() } catch { }; try { $conn.Tcp.Close() } catch { } }
}

function Test-NoProxy($up) {   # NO_PROXY names this host (as Python's urllib reads it: *, host, .domain, host:port)
  $list = [string]$shared.NoProxy
  if (-not $list) { return $false }
  if ($list.Trim() -eq '*') { return $true }
  $h = $up.Host.ToLowerInvariant()
  foreach ($e in $list.Split(',')) {
    $e = $e.Trim().TrimStart('.').ToLowerInvariant()
    $m = [regex]::Match($e, '^(.+):(\d+)$')
    if ($m.Success) { if ([int]$m.Groups[2].Value -ne $up.Port) { continue }; $e = $m.Groups[1].Value }
    if ($e -and ($h -eq $e -or $h.EndsWith('.' + $e))) { return $true }
  }
  return $false
}

function Open-Upstream($up, [int]$ms) {   # TCP (through the proxy, if any) and TLS within $ms each; throws when it can't
  $proxy = $shared.Proxy
  if ($proxy -and (Test-NoProxy $up)) { $proxy = $null }
  $tcp = New-Object Net.Sockets.TcpClient
  try {
    $tcp.NoDelay = $true
    if ($proxy) { $task = $tcp.ConnectAsync($proxy.Host, $proxy.Port) } else { $task = $tcp.ConnectAsync($up.Host, $up.Port) }
    if (-not $task.Wait($ms)) { throw 'connect timed out' }
    $tcp.ReceiveTimeout = $ms
    $tcp.SendTimeout = $ms
    $stream = $tcp.GetStream()
    if ($proxy) {   # a CONNECT tunnel: anything but a 200 is a failed connect
      $target = $up.Host + ':' + $up.Port
      $ask = $Latin1.GetBytes("CONNECT $target HTTP/1.1`r`nHost: $target`r`n" + $proxy.Auth + "`r`n")
      $stream.Write($ask, 0, $ask.Length)
      if ((Read-Head @{ Stream = $stream; Buf = (New-Object byte[] 4096); Pos = 0; Len = 0 }).Status -ne 200) { throw 'the proxy refused' }
    }
    if ($up.Https) {
      $ssl = New-Object Net.Security.SslStream($stream, $false)
      $ssl.AuthenticateAsClient($up.Host, $null, [Security.Authentication.SslProtocols]::Tls12, $false)
      $stream = $ssl
    }
    return @{ Tcp = $tcp; Stream = $stream; Buf = (New-Object byte[] 65536); Pos = 0; Len = 0 }
  } catch { $tcp.Close(); throw }
}

function Get-Acked($sock) {   # Windows: bytes the peer acknowledged, at most (SIO_TCP_INFO v0: BytesOut - BytesInFlight)
  try {   # $null when it can't tell (before Windows 10 1703, or a reply that does not look right)
    $info = New-Object byte[] 88
    if ($sock.IOControl(-671088601, [BitConverter]::GetBytes([int]0), $info) -lt 64) { return $null }
    $state = [BitConverter]::ToInt32($info, 0); $mss = [BitConverter]::ToUInt32($info, 4)
    $inFlight = [BitConverter]::ToUInt32($info, 28); $out = [BitConverter]::ToUInt64($info, 48)
    if ($state -ne 4 -or $mss -lt 88 -or $mss -gt 65535 -or $inFlight -gt $out) { return $null }   # 4: established
    return [long]($out - $inFlight)
  } catch { return $null }
}

function Get-Unacked($sock, $start, [long]$written) {   # of the $written bytes, those not acknowledged yet; $null: unknown
  if ($OnWindows) {   # written bytes (TLS adds some), less those acknowledged since $start: never more than the truth
    if ($null -eq $start) { return $null }
    $acked = Get-Acked $sock
    if ($null -eq $acked) { return $null }
    return [Math]::Max([long]0, [long]$start + $written - $acked)
  }
  if ($OnMac) {   # SO_NWRITE: what the send queue holds
    try { $b = New-Object byte[] 4; [void]$sock.GetRawSocketOption(0xffff, 0x1024, $b); return [long][BitConverter]::ToInt32($b, 0) } catch { return $null }
  }
  return $null
}

function Wait-Acked($sock, $start, [long]$written, [int]$stallMs) {   # throws when acknowledgements stop for $stallMs
  $left = Get-Unacked $sock $start $written
  $last = $left
  $watch = [Diagnostics.Stopwatch]::StartNew()
  while ($left) {   # $null (can't tell) or 0: done
    if ($left -lt $last) { $last = $left; $watch.Reset(); $watch.Start() }
    elseif ($watch.ElapsedMilliseconds -ge $stallMs) { throw 'upload stalled' }
    Start-Sleep -Milliseconds 10
    $left = Get-Unacked $sock $start $written
  }
}

function Send-Request($conn, $up, [string]$method, [string]$path, $headers, [byte[]]$body, [int]$stallMs) {
  # Headers, then the body 64 KB at a time: a piece that can't be sent within $stallMs throws (a stalled upload), as
  # does a body the peer stops acknowledging for $stallMs once it is all written.
  $conn.Tcp.SendTimeout = $stallMs
  $sock = $conn.Tcp.Client
  $start = $null
  if ($OnWindows) { $start = Get-Acked $sock }
  $sb = New-Object Text.StringBuilder
  [void]$sb.Append("$method $($up.Prefix)$path HTTP/1.1`r`nHost: $($up.Netloc)`r`n")
  foreach ($h in $headers) { if ($HopByHop -notcontains $h[0].ToLowerInvariant() -and -not $h[0].ToLowerInvariant().StartsWith('proxy-')) { [void]$sb.Append($h[0] + ': ' + $h[1] + "`r`n") } }
  if ($body.Length -gt 0 -or @('POST', 'PUT', 'PATCH') -contains $method) { [void]$sb.Append("Content-Length: $($body.Length)`r`n") }
  [void]$sb.Append("`r`n")
  $head = $Latin1.GetBytes($sb.ToString())
  $conn.Stream.Write($head, 0, $head.Length)
  for ($i = 0; $i -lt $body.Length; $i += 65536) { $conn.Stream.Write($body, $i, [Math]::Min(65536, $body.Length - $i)) }
  $conn.Stream.Flush()
  Wait-Acked $sock $start ($head.Length + $body.Length) $stallMs
}

function Fill($conn) {   # an upstream read that fails marks the connection (UpFail): the upstream broke, not the client
  $conn.Pos = 0
  try { $conn.Len = $conn.Stream.Read($conn.Buf, 0, $conn.Buf.Length) } catch { $conn.UpFail = $true; throw }
  return $conn.Len -gt 0
}

function Read-Line($conn) {   # one line without its CRLF; $null at the end of the stream
  $ms = New-Object IO.MemoryStream
  while ($true) {
    if ($conn.Pos -ge $conn.Len) { if (-not (Fill $conn)) { if ($ms.Length -gt 0) { break }; return $null } }
    $i = [Array]::IndexOf($conn.Buf, [byte]10, $conn.Pos, $conn.Len - $conn.Pos)
    if ($i -ge 0) { $ms.Write($conn.Buf, $conn.Pos, $i + 1 - $conn.Pos); $conn.Pos = $i + 1; break }
    $ms.Write($conn.Buf, $conn.Pos, $conn.Len - $conn.Pos); $conn.Pos = $conn.Len
    if ($ms.Length -gt 1048576) { throw 'line too long' }
  }
  return $Latin1.GetString($ms.ToArray()).TrimEnd("`r", "`n")
}

function Read-Head($conn) {   # status, reason and headers ([name, value] pairs); skips 1xx; throws on EOF
  while ($true) {
    $line = Read-Line $conn
    if ($null -eq $line) { throw 'closed before a status line' }
    $m = [regex]::Match($line, '^HTTP/\d\.\d (\d{3})(?: (.*))?$')
    if (-not $m.Success) { throw 'not HTTP' }
    $headers = New-Object Collections.ArrayList
    while ($true) {
      $h = Read-Line $conn
      if ($null -eq $h) { throw 'closed in the headers' }
      if ($h -eq '') { break }
      $c = $h.IndexOf(':')
      if ($c -gt 0) { [void]$headers.Add(@($h.Substring(0, $c).Trim(), $h.Substring($c + 1).Trim())) }
    }
    $status = [int]$m.Groups[1].Value
    if ($status -ge 200 -or $status -eq 101) { return @{ Status = $status; Reason = $m.Groups[2].Value; Headers = $headers } }
  }
}

function Get-Header($head, [string]$name) {   # all its values, joined as one; $null when it has none
  $values = @(foreach ($h in $head.Headers) { if ($h[0] -eq $name) { $h[1] } })
  if ($values.Count -eq 0) { return $null }
  return $values -join ', '
}

function Is-Timeout($e) {
  while ($e) {
    if ($e -is [Net.Sockets.SocketException] -and $e.SocketErrorCode -eq [Net.Sockets.SocketError]::TimedOut) { return $true }
    if ($e -is [TimeoutException]) { return $true }
    $e = $e.InnerException
  }
  return $false
}
'@

$Worker = @'
function Send-Json($ctx, [int]$code, [string]$message) {
  $res = $ctx.Response
  $body = [Text.Encoding]::UTF8.GetBytes('{"type":"error","error":{"type":"api_error","message":"' + $message.Replace('\', '\\').Replace('"', '\"') + '"}}')
  $res.StatusCode = $code
  $res.ContentType = 'application/json'
  $res.ContentLength64 = $body.Length
  $res.OutputStream.Write($body, 0, $body.Length)
  $res.Close()
}

function Copy-Out($conn, $out, [long]$count) {   # $count bytes, or to the end with -1: buffered ones first, then as they come
  while ($count -ne 0) {
    if ($conn.Pos -ge $conn.Len) {
      $want = $conn.Buf.Length
      if ($count -gt 0 -and $count -lt $want) { $want = [int]$count }
      $conn.Pos = 0
      try { $conn.Len = $conn.Stream.Read($conn.Buf, 0, $want) } catch { $conn.UpFail = $true; throw }
      if ($conn.Len -le 0) { $conn.Len = 0; if ($count -gt 0) { $conn.UpFail = $true; throw 'truncated' }; return }
    }
    $n = $conn.Len - $conn.Pos
    if ($count -gt 0 -and $n -gt $count) { $n = [int]$count }
    $out.Write($conn.Buf, $conn.Pos, $n)
    $out.Flush()
    $conn.Pos += $n
    if ($count -gt 0) { $count -= $n }
  }
}

function Send-Reply($ctx, $conn, $head, [int]$index) {   # the upstream's answer, passed on as it arrives; after this, no replay
  $res = $ctx.Response
  $method = $ctx.Request.HttpMethod
  try {
    $length = Get-Header $head 'Content-Length'
    $chunked = [string](Get-Header $head 'Transfer-Encoding') -match 'chunked'
    $noBody = $method -eq 'HEAD' -or $head.Status -eq 204 -or $head.Status -eq 304 -or $head.Status -lt 200
    $res.StatusCode = $head.Status
    if ($head.Reason) { try { $res.StatusDescription = $head.Reason } catch { } }
    foreach ($h in $head.Headers) {
      $n = $h[0].ToLowerInvariant()
      if ($HopByHop -contains $n -or $n.StartsWith('proxy-')) { continue }
      try { $res.Headers.Add($h[0], $h[1]) } catch { }   # a header HttpListener sets itself
    }
    if ($noBody) { $res.Close(); return }
    if ($null -ne $length -and -not $chunked) { $res.ContentLength64 = [long]$length } else { $res.SendChunked = $true }
    $out = $res.OutputStream
    $conn.Tcp.ReceiveTimeout = 300000
    if ($chunked) {
      while ($true) {
        $line = Read-Line $conn
        if ($null -eq $line) { $conn.UpFail = $true; throw 'truncated' }
        try { $size = [Convert]::ToInt64(($line.Split(';')[0].Trim()), 16) } catch { $conn.UpFail = $true; throw }
        if ($size -eq 0) { break }
        Copy-Out $conn $out $size
        [void](Read-Line $conn)
      }
    } elseif ($null -ne $length) { Copy-Out $conn $out ([long]$length) } else { Copy-Out $conn $out -1 }
    $res.Close()
  } catch {
    if ($conn.UpFail) { Use-Upstream $shared (1 - $index) }   # the upstream broke off: Claude Code's retry goes elsewhere
    try { $res.Abort() } catch { }   # upstream or client dropped mid-reply: the client sees the connection end
  } finally { Close-Conn $conn }
}

function Forward($ctx) {
  if (-not $shared.Checked) {   # gclaude.cmd's /health check failed after this started: the secondary, read once
    [Threading.Monitor]::Enter($shared.SyncRoot)
    try {
      if (-not $shared.Checked) {
        $shared.Checked = $true
        if (Test-Path -LiteralPath $shared.Marker) {
          $shared.Current = 1
          Remove-Item -LiteralPath $shared.Marker -Force -ErrorAction SilentlyContinue
        }
      }
    } finally { [Threading.Monitor]::Exit($shared.SyncRoot) }
  }
  $req = $ctx.Request
  $ms = New-Object IO.MemoryStream
  $req.InputStream.CopyTo($ms)
  [byte[]]$body = $ms.ToArray()
  $headers = New-Object Collections.ArrayList
  foreach ($k in $req.Headers.AllKeys) { [void]$headers.Add(@($k, $req.Headers.Get($k))) }
  [Threading.Monitor]::Enter($shared.SyncRoot)
  try { $first = $shared.Current } finally { [Threading.Monitor]::Exit($shared.SyncRoot) }
  $failed = 0
  foreach ($index in @($first, (1 - $first))) {
    $up = $shared.Ups[$index]
    $conn = $null
    $phase = 'connect'
    $head = $null
    try {
      $conn = Open-Upstream $up $shared.ConnectMs
      $phase = 'send'
      Send-Request $conn $up $req.HttpMethod $req.RawUrl $headers $body $shared.StallMs
      $phase = 'head'
      $conn.Tcp.ReceiveTimeout = $shared.HeaderMs
      $watch = [Diagnostics.Stopwatch]::StartNew()
      $head = Read-Head $conn
    } catch {
      Close-Conn $conn
      if ($phase -eq 'head') {   # not replayed (the gateway may have run it), but Claude Code's retry goes elsewhere
        Use-Upstream $shared (1 - $index)
        if ((Is-Timeout $_.Exception) -or $watch.ElapsedMilliseconds -ge $shared.HeaderMs - 100) {
          Send-Json $ctx 504 ('gclaude: ' + $up.Netloc + ' sent no reply')
        } else { Send-Json $ctx 502 ('gclaude: ' + $up.Netloc + ' closed the connection') }
        return
      }
      $failed++
      continue   # the gateway cannot have run it: the other upstream
    }
    if (@(521, 522, 523, 530) -contains $head.Status -or ($head.Status -eq 502 -and [string](Get-Header $head 'Server') -match 'cloudflare')) {
      Close-Conn $conn
      $failed++
      continue   # Cloudflare could not reach the gateway
    }
    if ($failed) { Use-Upstream $shared $index }
    Send-Reply $ctx $conn $head $index
    return
  }
  Send-Json $ctx 502 ('gclaude: neither ' + $shared.Ups[0].Netloc + ' nor ' + $shared.Ups[1].Netloc + ' answers')
}

while ($shared.Listener.IsListening) {
  try { $ctx = $shared.Listener.GetContext() } catch { break }
  # Loopback clients only: http.sys takes the port on every address and goes by the Host header alone.
  if (-not [Net.IPAddress]::IsLoopback($ctx.Request.RemoteEndPoint.Address)) { try { $ctx.Response.Abort() } catch { }; continue }
  try { Forward $ctx } catch { try { $ctx.Response.Abort() } catch { } }
}
'@

$ProbeLoop = @'
function Test-Primary {   # the probe gclaude makes at start: 64 KB to /health, 3 s; 2xx-4xx means the gateway answers
  $up = $shared.Ups[0]
  $conn = $null
  try {
    $conn = Open-Upstream $up 3000
    Send-Request $conn $up 'POST' '/health' (, @('Content-Type', 'application/octet-stream')) (New-Object byte[] 65536) 3000
    $conn.Tcp.ReceiveTimeout = 3000
    $status = (Read-Head $conn).Status
    return $status -ge 200 -and $status -lt 500
  } catch { return $false } finally { Close-Conn $conn }
}
while ($true) {
  Start-Sleep -Milliseconds ([int]($shared.ProbeInterval * 1000))
  if ($shared.Current -eq 1 -and (Test-Primary)) { Use-Upstream $shared 0 }
}
'@

function New-Upstream([string]$Url) {
  $m = [regex]::Match($Url.Trim(), '^(https?)://([^/?#]+)(/[^?#]*)?$')
  if (-not $m.Success) { throw "gclaude-forward: not an http(s) URL: $Url" }
  $netloc = $m.Groups[2].Value
  $https = $m.Groups[1].Value -eq 'https'
  $hp = [regex]::Match($netloc, '^(.*?)(?::(\d+))?$')
  $port = if ($hp.Groups[2].Success) { [int]$hp.Groups[2].Value } elseif ($https) { 443 } else { 80 }
  return @{ Https = $https; Host = $hp.Groups[1].Value; Port = $port; Netloc = $netloc; Prefix = $m.Groups[3].Value.TrimEnd('/') }
}

function Get-Proxy {   # the proxy Claude Code uses for an https:// URL: @{ Host; Port; Auth } or $null
  $url = ''
  foreach ($n in @('https_proxy', 'HTTPS_PROXY', 'http_proxy', 'HTTP_PROXY')) {
    $v = [string][Environment]::GetEnvironmentVariable($n)
    if ($v.Trim()) { $url = $v.Trim(); break }
  }
  if (-not $url) { return $null }
  if ($url -notmatch '://') { $url = 'http://' + $url }
  $m = [regex]::Match($url, '^http://(?:([^:@/]*)(?::([^@/]*))?@)?([^:/@?#]+)(?::(\d+))?/?$', 'IgnoreCase')
  if (-not $m.Success) { return $null }
  $auth = ''
  if ($m.Groups[1].Success) {
    $cred = [Uri]::UnescapeDataString($m.Groups[1].Value) + ':' + [Uri]::UnescapeDataString($m.Groups[2].Value)
    $auth = 'Proxy-Authorization: Basic ' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($cred)) + "`r`n"
  }
  $port = 80
  if ($m.Groups[4].Success) { $port = [int]$m.Groups[4].Value }
  return @{ Host = $m.Groups[3].Value; Port = $port; Auth = $auth }
}

if ($Secondary -notmatch '^https?://') {   # gclaude's fallback-settings.json
  $Secondary = [string]((Get-Content -Raw -LiteralPath $Secondary | ConvertFrom-Json).env.ANTHROPIC_BASE_URL)
}
$noProxy = ''
foreach ($n in @('no_proxy', 'NO_PROXY')) { $v = [string][Environment]::GetEnvironmentVariable($n); if ($v) { $noProxy = $v; break } }
$shared = [hashtable]::Synchronized(@{
  Ups = @((New-Upstream $Primary), (New-Upstream $Secondary))
  Current = $(if ($Start -eq 'secondary') { 1 } else { 0 })
  Log = $Log
  ProbeInterval = $ProbeInterval
  ConnectMs = [int]($ConnectTimeout * 1000); StallMs = [int]($StallTimeout * 1000); HeaderMs = [int]($HeaderTimeout * 1000)
  Proxy = (Get-Proxy)
  NoProxy = $noProxy
  Marker = "$PortFile.secondary"; Checked = $false
})

# A free port: the system picks one for a loopback TcpListener; HttpListener then takes it for localhost (on Windows
# through http.sys, which needs no admin rights or URL reservation for localhost).
$listener = $null
for ($try = 0; -not $listener -and $try -lt 5; $try++) {
  $picker = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 0)
  $picker.Start()
  $port = $picker.LocalEndpoint.Port
  $picker.Stop()
  $l = New-Object Net.HttpListener
  $l.Prefixes.Add("http://localhost:$port/")
  try { $l.Start(); $listener = $l } catch { $l.Close() }
}
if (-not $listener) { throw 'gclaude-forward: no port to listen on' }
$shared.Listener = $listener

if (-not $Lease) { $Lease = $PortFile }   # without a lease, the port file is one
if ($Lease -ne $PortFile -and -not (Test-Path -LiteralPath $Lease)) { $listener.Stop(); [Environment]::Exit(0) }   # gclaude.cmd gave up on it
$tmp = "$PortFile.tmp"
[IO.File]::WriteAllText($tmp, "$port`r`n")
if (Test-Path -LiteralPath $PortFile) { Remove-Item -LiteralPath $PortFile -Force }
[IO.File]::Move($tmp, $PortFile)

$iss = [Management.Automation.Runspaces.InitialSessionState]::CreateDefault2()
$pool = [RunspaceFactory]::CreateRunspacePool(1, 17, $iss, $Host)
$pool.Open()
$running = New-Object Collections.ArrayList
foreach ($script in (@($Worker) * 16) + @($ProbeLoop)) {
  $ps = [PowerShell]::Create()
  $ps.RunspacePool = $pool
  [void]$ps.AddScript("param(`$shared)`n" + $Lib + "`n" + $script).AddArgument($shared)
  [void]$running.Add(@($ps, $ps.BeginInvoke()))
}

# The parent: the cmd.exe running gclaude.cmd (elsewhere, under pwsh, whatever started this).
$parentId = 0
$parentStart = $null
try {
  if ($env:OS -eq 'Windows_NT') { $parentId = [int](Get-CimInstance Win32_Process -Filter "ProcessId=$PID").ParentProcessId }
  else { $parentId = [int](Get-Process -Id $PID).Parent.Id }
  $parentStart = (Get-Process -Id $parentId).StartTime
} catch { }

$touched = [DateTime]::Now
while ($true) {
  Start-Sleep -Milliseconds 500
  if (-not (Test-Path -LiteralPath $Lease)) { break }   # gclaude.cmd ended the session, or gave up on this start
  if (([DateTime]::Now - $touched).TotalMinutes -ge 10) {   # alive: spared by gclaude.cmd's sweep of leftovers
    $touched = [DateTime]::Now   # by the clock, so the first look after a computer's sleep touches it
    try { [IO.File]::SetLastWriteTime($Lease, $touched) } catch { }
  }
  if ($parentId) {
    $p = Get-Process -Id $parentId -ErrorAction SilentlyContinue
    if (-not $p) { break }
    try { if ($parentStart -and $p.StartTime -ne $parentStart) { break } } catch { }   # its number, reused
  }
}
Remove-Item -LiteralPath $PortFile, $Lease, $shared.Marker, "$PortFile.fail" -Force -ErrorAction SilentlyContinue
try { $listener.Stop() } catch { }
[Environment]::Exit(0)
