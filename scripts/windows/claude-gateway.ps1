# claude-gateway (Windows): run Claude Code through a claude-proxy gateway as `gclaude`, beside plain `claude`.
#
#   claude-gateway on --url https://claude.example.com   # first time: authorize this computer in the browser
#   claude-gateway on --url https://claude.example.com --key sk-proxy-...   # or with a key from the admin
#   claude-gateway on                # later: refresh what it set up
#   claude-gateway on --login        # authorize this computer again, e.g. after it was removed in the dashboard
#   claude-gateway off               # remove gclaude (its history stays)
#   claude-gateway status
#   claude-gateway version          # gclaude's version, as ``gclaude --version`` shows it
# gclaude users need none of these: `gclaude update`, `gclaude status` and `gclaude uninstall` run them.
#
# gclaude runs Claude Code with CLAUDE_CONFIG_DIR=%USERPROFILE%\.config\claude-gateway\claude, whose settings.json
# sends requests to the gateway with this computer's key, shows your gateway limits on the status line, warns at
# 80% of a limit, answers /usage with the gateway's figures and /account with your account and a dashboard link. Plain `claude` keeps this machine's own login.
# When the dashboard names a relay (the gateway's route from Iran), each gclaude session goes through its own localhost
# forwarder (gclaude-forward.ps1), which sends each request to the gateway or the relay, whichever answers, so a
# session goes on when the route changes.
# `gclaude update` updates claude-gateway from the dashboard (refreshing gclaude), then Claude Code itself.
# gclaude's /logout_gclaude signs this computer out: it revokes the key when it is this computer's own and removes it here;
# the next gclaude then signs this computer in again in the browser (as `on --login` does) before it starts, as it
# does when the dashboard answers 401 to the saved key (the computer was removed there).
# Without --key (and none saved for that URL), `on` opens the dashboard (--dashboard, else the URL with claude.
# replaced by dash.) at a code; once you click Authorize there, the dashboard hands this computer a key of
# its own. Over SSH it only prints the link and the code. The URL and key are kept in
# %USERPROFILE%\.config\claude-gateway\client.json, readable by you alone. Start a new gclaude session after `on`.
# Global mode and OpenCode are not on Windows yet: https://github.com/maparham/claude-proxy/issues/22
# Installed by install.ps1; runs as powershell -ExecutionPolicy Bypass -File (see claude-gateway.cmd).

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
# Windows PowerShell 5.1 gives arrays an extra Count property that ConvertTo-Json writes out as {"value": [...], "Count": n}.
Remove-TypeData System.Array -ErrorAction SilentlyContinue

$HomeDir = $env:USERPROFILE
$Client = if ($env:CLAUDE_GATEWAY_CLIENT) { $env:CLAUDE_GATEWAY_CLIENT } else { Join-Path $HomeDir '.config\claude-gateway\client.json' }
$ClientDir = Split-Path -Parent $Client
$GDir = if ($env:CLAUDE_GATEWAY_GCLAUDE_DIR) { $env:CLAUDE_GATEWAY_GCLAUDE_DIR } else { Join-Path $ClientDir 'claude' }   # gclaude's CLAUDE_CONFIG_DIR
$Bin = if ($env:CLAUDE_GATEWAY_BIN) { $env:CLAUDE_GATEWAY_BIN } else { Join-Path $HomeDir '.local\bin' }
$Launcher = Join-Path $Bin 'gclaude.cmd'
$LauncherMark = 'rem Installed by claude-gateway on --gclaude.'
$UsageMark = '# Installed by claude-gateway on --gclaude.'   # the same as on macOS/Linux
$Settings = Join-Path $GDir 'settings.json'
$Statusline = Join-Path $ClientDir 'statusline.ps1'   # a copy, so the installed folder can be replaced
$Forwarder = Join-Path $ClientDir 'gclaude-forward.ps1'   # the same, for gclaude's per-session forwarder
# How Claude Code runs it: forward slashes and double quotes read the same in cmd, PowerShell and Git Bash.
$LineCmd = 'powershell -NoProfile -ExecutionPolicy Bypass -File "' + ($Statusline -replace '\\', '/') + '"'
$WarnCmd = "$LineCmd --warn"
# Without a claude.ai login Claude Code gives fable, opus and sonnet a 200K context window; only their [1m] forms get 1M.
# So gclaude's aliases (and its /model picker) name those. The newest of each; update when one ships.
$OneMModels = [ordered]@{ ANTHROPIC_DEFAULT_FABLE_MODEL = 'claude-fable-5-2[1m]'; ANTHROPIC_DEFAULT_OPUS_MODEL = 'claude-opus-5-5[1m]'
                          ANTHROPIC_DEFAULT_SONNET_MODEL = 'claude-sonnet-5-5[1m]' }
# gclaude signs in to the gateway, not to Claude: Claude Code's /login and /logout would only confuse that (its
# /logout_gclaude is the way out), /upgrade and /extra-usage are for a claude.ai plan it doesn't have, and
# /install-github-app works with Anthropic outside the gateway. These hide them, as no hook can block a built-in. (Claude
# Code 2.1.312 also reads DISABLE_BUG_COMMAND and DISABLE_FEEDBACK_COMMAND, but /bug and /feedback stay listed.)
# A limit 429 from the gateway carries a retry-after of hours (a pass's 5-hour or week limit). Claude Code gives up on
# any over 60 s and the turn ends, to be resumed by hand; its retry watchdog waits it out (up to 6 h a sleep, then asks
# again) and goes on with the same turn. Scope "capacity" keeps the long waits to 429/529: a gateway outage still fails fast.
$GclaudeEnv = [ordered]@{ DISABLE_LOGIN_COMMAND = '1'; DISABLE_LOGOUT_COMMAND = '1'; DISABLE_UPGRADE_COMMAND = '1'
                          DISABLE_EXTRA_USAGE_COMMAND = '1'; DISABLE_INSTALL_GITHUB_APP_COMMAND = '1'
                          CLAUDE_CODE_RETRY_WATCHDOG = '1'; CLAUDE_CODE_RETRY_WATCHDOG_SCOPE = 'capacity'
                          # Claude Code's own calls to Anthropic (feature flags, MCP server list, telemetry) bypass the
                          # gateway, from Iranian addresses too. Off; MCP works, gclaude update still updates Claude Code.
                          CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = '1' }
$Issue = 'https://github.com/maparham/claude-proxy/issues/22'

function Get-Version {   # MAJOR.MINOR.N, as version() in scripts/claude-gateway works it out; '' when unknown
  $v = ''
  try { $v = [IO.File]::ReadAllText((Join-Path $PSScriptRoot '..\VERSION')).Trim() } catch { }
  if ($v -notmatch '^v\d') {   # a checkout: scripts/client-version.sh's count, without sh (the same CLIENT_PATHS)
    try {
      $root = Join-Path $PSScriptRoot '..\..'
      $paths = 'install.sh install.ps1 scripts/claude-gateway scripts/statusline.sh scripts/gclaude-sync.py scripts/gclaude-forward.py scripts/windows examples/opencode' -split ' '
      $tag = [string](& git -C $root describe --tags --abbrev=0 --match 'v[0-9]*' 2>$null)
      $n = [string](& git -C $root rev-list --count "$tag..HEAD" -- @paths 2>$null)
      $v = if (-not $tag -or -not $n) { '' } elseif ($n -eq '0') { $tag } else { "$tag-$n-g$([string](& git -C $root log -1 --format=%h HEAD -- @paths 2>$null))" }
    } catch { $v = '' }
  }
  if ($v -match '^v(\d+\.\d+)-(\d+)-g[0-9a-f]+$') { return "$($Matches[1]).$($Matches[2])" }
  if ($v -match '^v(\d+\.\d+)$') { return "$($Matches[1]).0" }
  return ''
}

function Say([string]$m) { [Console]::Error.WriteLine($m) }
function Fail([string]$m) { Say $m; exit 1 }

function Usage {   # the comment block at the top of this file, up to its first blank line
  Write-Output 'claude-gateway (Windows)'
  foreach ($line in @(Get-Content -LiteralPath $PSCommandPath | Select-Object -Skip 1)) {
    if ($line -notmatch '^#') { break }
    Write-Output ($line -replace '^# ?', '')
  }
}

# ---------- JSON files ----------

function Read-Json([string]$Path) {
  if (-not (Test-Path -LiteralPath $Path)) { return $null }
  $text = [IO.File]::ReadAllText($Path)
  if (-not $text.Trim()) { return $null }
  return ($text | ConvertFrom-Json)
}

function Protect([string]$Path, [string]$Shown = $Path) {   # this user alone may read it: the Windows form of chmod 600
  # icacls can't on a FAT/exFAT drive or some shared folders; the file is already written, so warn rather than stop.
  $me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
  $ok = $false
  try { & icacls.exe $Path /inheritance:r /grant:r "${me}:F" | Out-Null; $ok = ($LASTEXITCODE -eq 0) } catch { }
  if (-not $ok) { Write-Warning "$Shown holds your gateway key but could not be made readable by you alone (icacls failed; is this a FAT/exFAT or shared drive?). Keep it where only you can read it." }
}

function Write-Json([string]$Path, $Object, [switch]$Private) {
  $dir = Split-Path -Parent $Path
  if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
  $tmp = "$Path.tmp-claude-gateway"
  [IO.File]::WriteAllText($tmp, (ConvertTo-Json -InputObject $Object -Depth 20) + "`n", (New-Object Text.UTF8Encoding $false))
  if ($Private) { Protect $tmp $Path }
  Move-Item -LiteralPath $tmp -Destination $Path -Force
}

function Has($o, [string]$n) { return ($null -ne $o) -and ($o -is [psobject]) -and ($null -ne $o.PSObject.Properties[$n]) }
function Set-Field($o, [string]$n, $v) { $o | Add-Member -NotePropertyName $n -NotePropertyValue $v -Force }
function Remove-Field($o, [string]$n) { if (Has $o $n) { $o.PSObject.Properties.Remove($n) } }
function Field($o, [string]$n) { if (Has $o $n) { return $o.$n } return $null }
function Is-Empty($o) { return @($o.PSObject.Properties).Count -eq 0 }

function Cmd-Path([string]$Path) {
  # How a .cmd file should spell a path: the profile folder as %USERPROFILE%, since its name may hold letters the
  # console's code page lacks, or & % ^, and the rest with % doubled.
  $h = ([string]$env:USERPROFILE).TrimEnd('\')
  if ($h -and $Path.StartsWith($h + '\', [StringComparison]::OrdinalIgnoreCase)) { return '%USERPROFILE%' + $Path.Substring($h.Length).Replace('%', '%%') }
  return $Path.Replace('%', '%%')
}

function Write-Cmd([string]$Path, [string]$Text) {   # cmd.exe reads a .cmd file in the console's code page, not UTF-8
  $enc = [Text.Encoding]::GetEncoding([Globalization.CultureInfo]::CurrentCulture.TextInfo.OEMCodePage)
  $bytes = $enc.GetBytes($Text)
  if ($enc.GetString($bytes) -ne $Text) { throw "$Path would need letters this console's code page lacks; set CLAUDE_GATEWAY_BIN or CLAUDE_GATEWAY_GCLAUDE_DIR to a plainer folder" }
  [IO.File]::WriteAllBytes($Path, $bytes)
}

# ---------- HTTP ----------

function Invoke-Json([string]$Method, [string]$Uri, $Body, [hashtable]$Headers = @{}) {
  # -> @{code; data; text}. An HTTP error status is an answer, not an exception; no answer at all still throws.
  $p = @{ Method = $Method; Uri = $Uri; Headers = $Headers; UseBasicParsing = $true; TimeoutSec = 15 }
  if ($null -ne $Body) { $p.Body = (ConvertTo-Json -InputObject $Body -Compress); $p.ContentType = 'application/json; charset=utf-8' }
  try {
    $r = Invoke-WebRequest @p
    $code = [int]$r.StatusCode
    $text = [string]$r.Content
  } catch {
    $resp = $_.Exception.Response
    if ($null -eq $resp) { throw }
    $code = [int]$resp.StatusCode
    $text = ''
    if ($_.ErrorDetails -and $_.ErrorDetails.Message) { $text = $_.ErrorDetails.Message }
    elseif ($resp -is [Net.HttpWebResponse]) {
      try { $text = (New-Object IO.StreamReader($resp.GetResponseStream())).ReadToEnd() } catch { $text = '' }
    }
  }
  $data = $null
  try { $data = $text | ConvertFrom-Json } catch { $data = $null }
  return @{ code = $code; data = $data; text = $text }
}

function Authorize([string]$Dash) {   # the key the dashboard hands this computer once someone authorizes it there
  try { $s = Invoke-Json POST "$Dash/api/device/start" @{ label = $env:COMPUTERNAME } }
  catch { Fail "Can't reach the dashboard at ${Dash}: $($_.Exception.Message)" }
  if ($s.code -ne 200 -or -not (Field $s.data 'device_code')) {
    $hint = if ($s.code -eq 404) { " (is $Dash this gateway's dashboard? Give it with --dashboard)" } else { '' }
    $err = Field $s.data 'error'; if (-not $err) { $err = "HTTP $($s.code)" }
    Fail "The dashboard at $Dash can't authorize this computer: $err$hint"
  }
  $link = $s.data.verification_uri_complete
  Say "To connect this computer, open $link"
  Say "and check that it shows the code $($s.data.user_code)."
  $qr = @(Field $s.data 'qr')
  $glyph = ' ', [char]0x2584, [char]0x2580, [char]0x2588
  $enc = [Console]::Error.Encoding   # a code page without half blocks would print the code as question marks
  if ($qr.Count -gt 1 -and $enc.GetString($enc.GetBytes(-join $glyph)) -eq (-join $glyph)) {
    # Two rows per line in half blocks, the light modules drawn: right on a dark console.
    if ($qr.Count % 2) { $qr += '0' * ([string]$qr[0]).Length }
    Say 'Or scan this with your phone:'
    for ($i = 0; $i -lt $qr.Count; $i += 2) {
      $top = [string]$qr[$i]; $bottom = [string]$qr[$i + 1]
      $line = New-Object Text.StringBuilder
      for ($j = 0; $j -lt $top.Length; $j++) { [void]$line.Append($glyph[2 * ($top[$j] -eq '0') + ($bottom[$j] -eq '0')]) }
      Say $line.ToString()
    }
  }
  $opener = $env:CLAUDE_GATEWAY_OPEN
  if (-not $env:SSH_CONNECTION -and $opener -ne 'none') {
    try {
      if ($opener) { Start-Process -FilePath $opener -ArgumentList $link } else { Start-Process $link }
      Say 'It is open in your browser.'
    } catch { }
  }
  Say 'Waiting for you to authorize it there...'
  $interval = 3.0; if (Field $s.data 'interval') { $interval = [double]$s.data.interval }
  $expires = 600.0; if (Field $s.data 'expires_in') { $expires = [double]$s.data.expires_in }
  $deadline = (Get-Date).AddSeconds($expires)
  while ((Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds ([int]($interval * 1000))
    try { $t = Invoke-Json POST "$Dash/api/device/token" @{ device_code = $s.data.device_code } } catch { continue }   # a blip
    if ($t.code -ge 500 -or $t.code -eq 429) { continue }   # e.g. the gateway restarting; the approval is still there
    if ($t.code -eq 200 -and (Field $t.data 'key')) {
      $who = Field $t.data 'user'; if (-not $who) { $who = '?' }
      Say "Authorized as $who."
      return [string]$t.data.key
    }
    $err = Field $t.data 'error'
    if ($err -eq 'slow_down') { $interval += 2; continue }
    if ($err -eq 'authorization_pending') { continue }
    if ($err -eq 'access_denied') { Fail 'Cancelled in the browser; nothing was changed.' }
    if ($err -eq 'expired_token') { Fail 'The code expired. Run the command again for a new one.' }
    if (-not $err) { $err = $t.code }
    Fail "Authorization failed: $err"
  }
  Fail 'The code expired. Run the command again for a new one.'
}

function Preflight([string]$Url, [string]$Key) {   # the gateway answers and accepts the key
  for ($try = 1; $try -le 4; $try++) {   # an unreachable gateway or a 5xx (e.g. it is restarting) gets three more tries, 2 s apart
    try { $r = Invoke-Json GET "$Url/v1/models" $null @{ Authorization = "Bearer $Key"; 'anthropic-version' = '2023-06-01' } }
    catch { $r = @{ code = '000'; text = $_.Exception.Message } }
    if (-not ([string]$r.code -eq '000' -or [int]$r.code -ge 500) -or $try -eq 4) { break }
    Start-Sleep -Seconds 2
  }
  $detail = [string]$r.text; if ($detail.Length -gt 400) { $detail = $detail.Substring(0, 400) }
  if ($r.code -eq 402 -or $r.code -eq 403 -or $r.code -eq 429) {   # the key is good; the account has no pass or credit for now
    Say "Signed in, but the gateway is not serving this account yet (HTTP $($r.code)):`n$detail"
  } elseif ($r.code -ne 200) {
    Fail "The gateway at $Url did not accept the key (HTTP $($r.code)); leaving Claude Code as it is.`n$detail"
  }
}

# ---------- gclaude ----------

function Launcher-Ours { return (Test-Path -LiteralPath $Launcher) -and (Select-String -LiteralPath $Launcher -SimpleMatch $LauncherMark -Quiet) }

function Ours-Hook($group) {
  foreach ($h in @(Field $group 'hooks')) { if ((Field $h 'command') -eq $WarnCmd) { return $true } }
  return $false
}

function Remove-Ours($s, $rec) {   # what an earlier `on` added to gclaude's settings.json, as far as it is still ours
  $envBlock = Field $s 'env'
  if ($envBlock -is [psobject]) {
    foreach ($k in 'ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_GATEWAY_DASHBOARD', 'CLAUDE_GATEWAY_VERSION') { Remove-Field $envBlock $k }
    foreach ($r in 'added_models', 'added_env') {
      $added = Field $rec $r
      if ($added -is [psobject]) {   # only while still ours: the user has not picked another model for that alias, or set it, since
        foreach ($p in $added.PSObject.Properties) { if ((Field $envBlock $p.Name) -eq $p.Value) { Remove-Field $envBlock $p.Name } }
      }
    }
    if (Is-Empty $envBlock) { Remove-Field $s 'env' }
  }
  if (Field $rec 'added_disable_connectors') { Remove-Field $s 'disableClaudeAiConnectors' }
  if ((Field $rec 'added_statusline') -and ((Field (Field $s 'statusLine') 'command') -eq $LineCmd)) { Remove-Field $s 'statusLine' }
  $hooks = Field $s 'hooks'
  if ((Field $rec 'added_warn_hook') -and ($hooks -is [psobject]) -and (Has $hooks 'UserPromptSubmit')) {
    $groups = @(@($hooks.UserPromptSubmit) | Where-Object { -not (Ours-Hook $_) })
    if ($groups.Count) { Set-Field $hooks 'UserPromptSubmit' $groups } else { Remove-Field $hooks 'UserPromptSubmit' }
    if (Is-Empty $hooks) { Remove-Field $s 'hooks' }
  }
  foreach ($k in 'added_disable_connectors', 'added_statusline', 'added_warn_hook', 'added_models', 'added_env') { Remove-Field $rec $k }
}

function Command-Text([string]$name) {
  if ($name -eq 'logout_gclaude') {   # answered by the --warn hook, as the key it removes is the one a model call would need
    return @"
---
description: Sign this computer out of the gateway
disable-model-invocation: true
---
<!-- $UsageMark -->
The claude-gateway hook that signs gclaude out did not run, so nothing was changed. Tell the user, in one sentence,
that running ``gclaude update`` in a terminal reinstalls the hook and ``gclaude uninstall`` removes gclaude with its key. Use no tools.
"@
  }
  if ($name -eq 'account') {   # statusline.ps1 --account, repeated by a small model call; see statusline.ps1
    return @"
---
description: Your gateway account and a link to the dashboard
allowed-tools: Bash($LineCmd --account)
model: haiku
disable-model-invocation: true
---
<!-- $UsageMark -->
!``$LineCmd --account``

Repeat the line above to the user exactly as it is, and nothing else. Use no tools.
"@
  }
  return @"
---
description: Your gateway limits and usage
disable-model-invocation: true
---
<!-- $UsageMark -->
The claude-gateway hook that answers /usage did not run. Tell the user, in one sentence, that their gateway limits
are on the status line and on the dashboard, and that running ``gclaude update`` in a terminal reinstalls the hook. Use no tools.
"@
}

function Write-Commands {
  # Claude Code's own /usage can't see the gateway, nor its /logout sign out of it; the --warn hook answers /usage
  # and /logout_gclaude instead (not /logout: gclaude hides the built-in one ($GclaudeEnv), but an older Claude Code would list both). /account: Command-Text.
  $old = Join-Path $GDir 'commands\logout.md'   # what an older gclaude named /logout_gclaude
  if ((Test-Path -LiteralPath $old) -and (Select-String -LiteralPath $old -SimpleMatch $UsageMark -Quiet)) { Remove-Item -LiteralPath $old -Force }
  foreach ($name in 'usage', 'account', 'logout_gclaude') {
    $file = Join-Path $GDir "commands\$name.md"
    if ((Test-Path -LiteralPath $file) -and -not (Select-String -LiteralPath $file -SimpleMatch $UsageMark -Quiet)) {
      Write-Output "$file is your own, so it was left as it is; /$name in gclaude runs it instead of the gateway's."
    } else {
      New-Item -ItemType Directory -Path (Split-Path -Parent $file) -Force | Out-Null
      [IO.File]::WriteAllText($file, ((Command-Text $name) -replace "`r`n", "`n") + "`n", (New-Object Text.UTF8Encoding $false))
    }
  }
}

function Update-Models([string]$File) {   # the dashboard's NAME=value lines (/api/me/status?format=models), which
  # gclaude.cmd fetches at every start and passes here when one of them is not in settings.json yet. Each /model default
  # gclaude set and the user has not changed since moves to the newest model the dashboard names, so a new model needs
  # only its price on the gateway, not a gclaude update. Anything odd: no change.
  $new = [ordered]@{}
  $fallback = $null
  foreach ($line in [IO.File]::ReadAllLines($File)) {
    $m = [regex]::Match($line.Trim(), '^ANTHROPIC_DEFAULT_(FABLE|OPUS|SONNET)_MODEL=(claude-([a-z]+)-[0-9][0-9-]*\[1m\])$')
    if ($m.Success -and $m.Groups[3].Value -ceq $m.Groups[1].Value.ToLowerInvariant()) { $new[$line.Trim().Split('=')[0]] = $m.Groups[2].Value }
    $m = [regex]::Match($line.Trim(), '^GATEWAY_FALLBACK_URL=(https://[A-Za-z0-9.-]+(:[0-9]+)?)$')
    if ($m.Success) { $fallback = $m.Groups[1].Value }
  }
  # The relay gclaude.cmd starts on when the gateway's URL does not answer: a settings file it passes with --settings,
  # which outranks settings.json (an ANTHROPIC_BASE_URL in the environment would not). Removed when the dashboard names
  # none, or names the URL this computer already uses.
  $relay = Join-Path $GDir 'fallback-settings.json'
  $url = ([string](Field (Field (Read-Json $Settings) 'env') 'ANTHROPIC_BASE_URL')).TrimEnd('/')
  if ($url) {
    if ($fallback -and $fallback -cne $url) {
      [IO.File]::WriteAllText($relay, '{"env": {"ANTHROPIC_BASE_URL": "' + $fallback + '"}}' + "`n", (New-Object Text.UTF8Encoding $false))
    } else { Remove-Item -LiteralPath $relay -Force -ErrorAction SilentlyContinue }
  }
  if ($new.Count -eq 0) { return }
  $c = Read-Json $Client
  $added = Field (Field $c 'gclaude') 'added_models'
  if (-not ($added -is [psobject])) { return }
  $s = Read-Json $Settings
  $envBlock = Field $s 'env'
  if (-not ($envBlock -is [psobject])) { return }
  $changed = $false
  foreach ($k in $new.Keys) {
    $was = Field $added $k
    if ((Has $added $k) -and ((Field $envBlock $k) -ceq $was) -and ($was -cne $new[$k])) {
      Set-Field $envBlock $k $new[$k]; Set-Field $added $k $new[$k]; $changed = $true
    }
  }
  if ($changed) { Write-Json $Settings $s -Private; Write-Json $Client $c -Private }
}

function Write-Launcher($c) {   # gclaude.cmd, which reads the key from gclaude's settings.json, not from here
  # The 64 KB gclaude.cmd uploads to the gateway's /health at start (cmd has no way to make one itself).
  New-Item -ItemType Directory -Path $GDir -Force | Out-Null
  [IO.File]::WriteAllBytes((Join-Path $GDir 'probe.bin'), (New-Object byte[] 65536))
  if (-not (Test-Path -LiteralPath $Bin)) { New-Item -ItemType Directory -Path $Bin -Force | Out-Null }
  $ver = Get-Version   # sent with the status request, so the dashboard can say a newer gclaude is ready
  $verHeader = if ($ver) { "-H `"X-Gclaude-Version: $ver`" " } else { '' }
  $installer = "try { irm -TimeoutSec 30 '$(($c.dashboard + '/install.ps1').Replace("'", "''").Replace('%', '%%'))' | iex } catch { [Console]::Error.WriteLine(`$_); exit 1 }"
  $cmd = @(
    '@echo off',
    'rem gclaude: Claude Code through the claude-proxy gateway, with its own settings and history in the',
    'rem CLAUDE_CONFIG_DIR below. Plain claude keeps this machine''s own login.',
    $LauncherMark,
    'rem Remove it with: gclaude uninstall',
    'setlocal',
    'rem Users only need gclaude: its update, status and uninstall run claude-gateway for them.',
    'if /i "%~1"=="status" goto status',
    'if /i "%~1"=="uninstall" goto uninstall',
    'where claude >nul 2>nul || (echo gclaude: Claude Code ^(claude^) is not installed or not on PATH 1>&2 & exit /b 127)',
    'rem gclaude --version: gclaude''s version, then Claude Code''s ("2.1.286 (Claude Code)").',
    'for %%a in (-v -V --version) do if "%~1"=="%%a" goto version',
    'rem gclaude update: the latest claude-gateway from the dashboard, whose installer also refreshes gclaude, then',
    'rem Claude Code''s own update, and a last line saying it was gclaude''s. One block, so cmd has read all of it before the installer rewrites this file.',
    'rem install.ps1 throws when it fails. Windows PowerShell exits 0 all the same when the throw happens inside iex,',
    'rem so the try/catch turns it into exit 1. The failure then goes to :updatefailed (a label is found by name, so',
    'rem the rewritten file serves; keep the name), whose top-level exit /b 1 reaches cmd /c where one in a nested',
    'rem block would not, and Claude Code is left alone. Claude Code''s own output shows only when it updated or failed',
    'rem (:claudeupdatefailed), not "... is up to date", so the update reads as gclaude''s; :updated then gives its version.',
    ('if /i "%~1"=="update" (' + "`r`n" +
     '  set CLAUDE_GATEWAY_UPDATE=1' + "`r`n" +
     '  for /f "delims=" %%v in (''claude-gateway version 2^>nul'') do set "GW_OLD=%%v"' + "`r`n" +
     "  powershell -NoProfile -ExecutionPolicy Bypass -Command `"try { irm '$(($c.dashboard + '/install.ps1').Replace("'", "''").Replace('%', '%%'))' | iex } catch { [Console]::Error.WriteLine(`$_); exit 1 }`" || goto :updatefailed" + "`r`n" +
     '  echo Checking for updates...' + "`r`n" +
     '  call claude %* >"%TEMP%\gclaude-update.log" 2>&1 || goto :claudeupdatefailed' + "`r`n" +
     '  findstr /c:"is up to date" "%TEMP%\gclaude-update.log" >nul || type "%TEMP%\gclaude-update.log"' + "`r`n" +
     '  del "%TEMP%\gclaude-update.log" 2>nul' + "`r`n" +
     '  goto :updated' + "`r`n" +
     ')'),
    "set `"CLAUDE_CONFIG_DIR=$(Cmd-Path $GDir)`"",
    'rem A --settings naming an earlier session''s forwarder (http://localhost:N or 127.0.0.1:N, below), as in an old',
    'rem command line pasted back, would point Claude Code at a port nothing listens on: gclaude starts again without',
    'rem it, and that start gets a forwarder of its own. After --, every argument is Claude Code''s (:argscan).',
    'set "GW_SCAN=" & set "GW_DROP=" & set "GW_REST=" & set "GW_PEND=" & set "GW_DASH="',
    'for %%a in (%*) do if /i "%%~a"=="--settings" set "GW_SCAN=1"',
    'if defined GW_SCAN for %%a in (%*) do call :argscan %%a',
    'if defined GW_DROP if defined GW_PEND set GW_REST=%GW_REST% --settings',
    'if defined GW_DROP call "%~f0" %GW_REST%',
    'if defined GW_DROP exit /b',
    'rem With a relay known, and unless an argument names settings of its own, Claude Code goes through',
    'rem gclaude-forward.ps1 (a copy beside statusline.ps1): a localhost URL for this session that passes each request',
    'rem to the gateway or the relay, whichever answers now, so a session goes on when the route changes (VPN, network,',
    'rem Cloudflare). It starts here, before the dashboard and /health requests below, so Windows PowerShell''s slow',
    'rem start overlaps them; when /health fails, GW_PF.secondary tells it to start on the relay (it reads that file',
    'rem before its first request). start /b: its parent is this cmd, and it ends a few seconds after this cmd does, or',
    'rem after its lease file (GW_PF.lease, made here first) is removed: when the session ends (:fwdstop), when sign-in',
    'rem fails, before an update starts the new gclaude, or when this gives up waiting for its port. Typed in a cmd',
    'rem window, gclaude runs in that window''s own cmd, which goes on. Its output goes nowhere: it shares the console.',
    'rem -Command rather than -File: a script that fails, or that PowerShell will not run at all (execution policy),',
    'rem leaves GW_PF.fail at once, and :fwdwait stops waiting. A console window closed mid-session leaves the files',
    'rem behind: those two or more days old go first (a running forwarder touches its lease every 10 minutes).',
    'set "GW_OWN=" & set "GW_PF=" & set "GW_PORT="',
    'for %%a in (%*) do if /i "%%~a"=="--settings" set "GW_OWN=1"',
    'if exist "%CLAUDE_CONFIG_DIR%\gclaude-forward-*" forfiles /p "%CLAUDE_CONFIG_DIR%" /m "gclaude-forward-*" /d -2 /c "cmd /d /c del /q @path" >nul 2>nul',
    'if exist "%CLAUDE_CONFIG_DIR%\fallback-settings.json" if not defined GW_OWN set "GW_PF=%CLAUDE_CONFIG_DIR%\gclaude-forward-%RANDOM%%RANDOM%.port"',
    'if defined GW_PF type nul >"%GW_PF%.lease" 2>nul || set "GW_PF="',
    "if defined GW_PF set `"GW_FWD=$(Cmd-Path $Forwarder)`"",
    ('if defined GW_PF start "" /b powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "try { & $env:GW_FWD' +
     ' -Primary ''' + $c.url.TrimEnd('/').Replace("'", "''").Replace('%', '%%') + '''' +
     ' -Secondary ($env:CLAUDE_CONFIG_DIR + ''\fallback-settings.json'') -PortFile $env:GW_PF -Lease ($env:GW_PF + ''.lease'')' +
     ' -Log ($env:CLAUDE_CONFIG_DIR + ''\gclaude-forward.log'') } catch { }; $null = New-Item -ItemType File -Force -Path ($env:GW_PF + ''.fail'')" <nul >nul 2>nul'),
    'if defined GW_PF call :now GW_FT0',
    'rem Sign this computer in again first, as plain claude''s login would, when /logout_gclaude left its signed-out file',
    'rem (`if exist` reads any folder name, where findstr can''t) or the dashboard no longer accepts the key (the computer',
    'rem was removed there). Only a 401 counts: offline, without curl.exe, or with the dashboard slow or down, gclaude',
    'rem starts as usual. The key reaches curl on stdin, through GW_KEY, which the inner cmd expands: never in a command line.',
    'rem The same request names the newest models, which become the /model defaults (:models).',
    'set "GW_WHY=" & set "GW_KEY=" & set "GW_CODE=" & set "GW_UPDATE=" & set "GW_MODELS=%TEMP%\gclaude-models-%RANDOM%%RANDOM%.txt"',
    'if exist "%CLAUDE_CONFIG_DIR%\signed-out" set "GW_WHY=signed out by /logout_gclaude"',
    'if not defined GW_WHY for /f "tokens=2 delims=:, " %%k in (''type "%CLAUDE_CONFIG_DIR%\settings.json" 2^>nul ^| findstr ANTHROPIC_AUTH_TOKEN'') do set "GW_KEY=%%~k"',
    ("if defined GW_KEY for /f %%c in ('echo Authorization: Bearer %%GW_KEY%%^| curl.exe -s -o `"%GW_MODELS%`" --max-time 3 -H @- $verHeader-w `"%%{http_code}`" `"" +
     ($c.dashboard + '/api/me/status?format=models').Replace('%', '%%') + "`" 2^>nul') do set `"GW_CODE=%%c`""),
    'if "%GW_CODE%"=="401" set "GW_WHY=this computer''s key no longer works, removed in the dashboard?"',
    'set "GW_KEY="',
    'rem One block, read before `on` rewrites this file; GW_WHY holds no parentheses, which would end it.',
    'rem The dashboard serves a newer gclaude (GCLAUDE_UPDATE=1): update first, as gclaude update does but without Claude',
    'rem Code''s own update, then start the new one. One block, read before the installer rewrites this file. A failed',
    'rem update starts this version; GCLAUDE_AUTO_UPDATED keeps the new one from asking again. /b, not /x: findstr''s /x',
    'rem misses a line that ends in a bare LF, as the dashboard''s do.',
    'if "%GW_CODE%"=="200" if not defined GCLAUDE_AUTO_UPDATED (findstr /b /c:"GCLAUDE_UPDATE=1" "%GW_MODELS%" >nul 2>nul && set "GW_UPDATE=1")',
    ('if defined GW_UPDATE (' + "`r`n" +
     '  del "%GW_MODELS%" 2>nul' + "`r`n" +
     '  echo gclaude: updating to the newer version on the gateway... 1>&2' + "`r`n" +
     '  set CLAUDE_GATEWAY_UPDATE=1' + "`r`n" +
     "  powershell -NoProfile -ExecutionPolicy Bypass -Command `"$installer`" >nul || echo gclaude: the update failed, so this version starts 1>&2" + "`r`n" +
     '  set "CLAUDE_GATEWAY_UPDATE="' + "`r`n" +
     '  set GCLAUDE_AUTO_UPDATED=1' + "`r`n" +
     '  if defined GW_PF del "%GW_PF%.lease" 2>nul' + "`r`n" +
     '  call "%~f0" %*' + "`r`n" +
     '  exit /b' + "`r`n" +
     ')'),
    'if "%GW_CODE%"=="200" call :models',
    'del "%GW_MODELS%" 2>nul',
    'rem The gateway''s /health: when it does not answer within 3 s (curl''s 000) or Cloudflare answers for it (5xx), Claude',
    'rem Code starts on the relay the dashboard named, unless an argument names settings of its own. Its --settings outranks',
    'rem settings.json, which an ANTHROPIC_BASE_URL in the environment would not. Without curl.exe, nothing changes.',
    'rem It uploads probe.bin (64 KB, written with this file), as a request does: from Iran, Cloudflare passes a small',
    'rem request but stalls on an upload.',
    'rem GW_HEALTH is never empty: cmd mangles a line that takes a substring of an unset variable.',
    'set "GW_RELAY=" & set "GW_HEALTH=none" & set "GW_ARGS="',
    ("if exist `"%CLAUDE_CONFIG_DIR%\fallback-settings.json`" for /f %%h in ('curl.exe -s -o nul --max-time 3 -X POST --data-binary `"@%CLAUDE_CONFIG_DIR%\probe.bin`" -w `"%%{http_code}`" `"" +
     ($c.url.TrimEnd('/') + '/health').Replace('%', '%%') + "`" 2^>nul') do set `"GW_HEALTH=%%h`""),
    'if not "%GW_HEALTH%"=="none" set "GW_RELAY=1"',
    'for %%c in (2 3 4) do if "%GW_HEALTH:~0,1%"=="%%c" set "GW_RELAY="',
    'if defined GW_OWN set "GW_RELAY="',
    'rem The forwarder (started above) gets 5 s from its start (:fwdwait). Without its port by then, Claude Code starts',
    'rem on the relay''s settings file when /health failed, as before it had one.',
    'if defined GW_PF if defined GW_RELAY type nul >"%GW_PF%.secondary" 2>nul',
    'if defined GW_PF call :fwdwait',
    'if defined GW_PF if exist "%GW_PF%" set /p GW_PORT=<"%GW_PF%"',
    'if defined GW_PF del "%GW_PF%" "%GW_PF%.fail" 2>nul',
    'if defined GW_PORT for /f "delims=0123456789" %%x in ("%GW_PORT%") do set "GW_PORT="',
    'if not defined GW_PORT if defined GW_PF del "%GW_PF%.lease" "%GW_PF%.secondary" 2>nul',
    'if not defined GW_PORT set "GW_PF="',
    'if defined GW_PORT set "GW_RELAY="',
    'if defined GW_PORT set GW_ARGS=--settings "{\"env\": {\"ANTHROPIC_BASE_URL\": \"http://localhost:%GW_PORT%\"}}"',
    'rem Claude Code sends that URL through HTTP_PROXY like any other: not with localhost in NO_PROXY (the user''s own',
    'rem entries kept). The forwarder, started above, still has the user''s NO_PROXY.',
    'if defined GW_PORT if defined NO_PROXY set "NO_PROXY=%NO_PROXY%,localhost,127.0.0.1"',
    'if defined GW_PORT if not defined NO_PROXY set "NO_PROXY=localhost,127.0.0.1"',
    ('if defined GW_RELAY (' + "`r`n" +
     '  set GW_ARGS=--settings "%CLAUDE_CONFIG_DIR%\fallback-settings.json"' + "`r`n" +
     ')'),
    ('if defined GW_WHY (' + "`r`n" +
     '  echo gclaude: %GW_WHY%; signing this computer in again. 1>&2' + "`r`n" +
     '  set CLAUDE_GATEWAY_FROM_GCLAUDE=1' + "`r`n" +
     '  call claude-gateway on --gclaude --login || goto signinfailed' + "`r`n" +
     '  call claude %GW_ARGS% %*' + "`r`n" +
     '  if defined GW_PF call :fwdstop' + "`r`n" +
     '  if exist "%CLAUDE_CONFIG_DIR%\signed-out" call :closed' + "`r`n" +
     '  exit /b' + "`r`n" +
     ')'),
    'rem On exit Claude Code prints "Resume this session with:" and then claude --resume ID, ending one line below it;',
    'rem there is no setting for the name, so :resumehint puts a g before that claude. Only where the hint is known to be',
    'rem exactly that line: no arguments, or only -c/--continue or -r/--resume [ID], which Claude Code leaves out of it.',
    'set "GW_HINT=" & set "GW_A2=%~2" & set "GW_MARK=%TEMP%\gclaude-start-%RANDOM%%RANDOM%.tmp"',
    'if "%~1"=="" set GW_HINT=1',
    'for %%a in (-c --continue -r --resume) do if "%~1"=="%%a" if "%~2"=="" set GW_HINT=1',
    'for %%a in (-r --resume) do if "%~1"=="%%a" if "%~3"=="" if not "%~2"=="" if not "%GW_A2:~0,1%"=="-" set GW_HINT=1',
    'rem With the relay''s settings file, Claude Code''s hint repeats --settings, so it is left as it is (the',
    'rem forwarder''s --settings, JSON, it leaves out).',
    'if defined GW_RELAY set "GW_HINT="',
    'if defined GW_HINT type nul >"%GW_MARK%" 2>nul || set "GW_HINT="',
    'rem call: an npm install''s claude is claude.cmd, and a batch run without call never comes back here.',
    'call claude %GW_ARGS% %*',
    'if defined GW_PF call :fwdstop',
    'if defined GW_HINT call :resumehint',
    'if exist "%CLAUDE_CONFIG_DIR%\signed-out" call :closed',
    'exit /b',
    'rem The session ended: removing the lease stops its forwarder. Keeps claude''s exit code. Ctrl+C answered Y at',
    'rem "Terminate batch job" never gets here: the forwarder then idles until its console window closes, and the',
    'rem sweep above removes its files two days on.',
    ':fwdstop',
    'set "GW_RC=%ERRORLEVEL%"',
    'del "%GW_PF%.lease" 2>nul',
    'exit /b %GW_RC%',
    'rem Waits for the forwarder''s port file until 5 s after its start (GW_FT0), by the clock: cmd''s time as',
    'rem centiseconds since midnight (any locale''s separators; 1xx-100 keeps 08 from reading as octal); at once when',
    'rem its start failed (GW_PF.fail). ping is only a short pause between looks.',
    ':fwdwait',
    'if exist "%GW_PF%" exit /b 0',
    'if exist "%GW_PF%.fail" exit /b 1',
    'ping -n 1 -w 100 127.255.255.255 >nul 2>nul',
    'call :now GW_T1',
    'set /a GW_EL=GW_T1-GW_FT0',
    'if %GW_EL% lss 0 set /a GW_EL+=8640000',
    'if %GW_EL% lss 500 goto fwdwait',
    'exit /b 1',
    ':now',
    'for /f "tokens=1-4 delims=:.," %%a in ("%time: =0%") do set /a "%1=(((1%%a-100)*60+(1%%b-100))*60+(1%%c-100))*100+(1%%d-100)"',
    'exit /b 0',
    'rem One argument of gclaude''s (see the top): added to GW_REST, or, when it is a --settings value naming a forwarder',
    'rem (http://localhost:N or 127.0.0.1:N, as gclaude gives it), left out with that --settings, setting GW_DROP.',
    'rem findstr''s . stands for each of \" there.',
    ':argscan',
    'if defined GW_DASH goto argkeep',
    'if defined GW_PEND goto argvalue',
    'if "%~1"=="--" set "GW_DASH=1"',
    'if /i "%~1"=="--settings" set "GW_PEND=1" & exit /b 0',
    ':argkeep',
    'set GW_REST=%GW_REST% %1',
    'exit /b 0',
    ':argvalue',
    'set "GW_PEND="',
    ('echo(%1| findstr /r /c:"^.{..env..: {..ANTHROPIC_BASE_URL..: ..http://localhost:[0-9][0-9]*..}}.$"' +
     ' /c:"^.{..env..: {..ANTHROPIC_BASE_URL..: ..http://127\.0\.0\.1:[0-9][0-9]*..}}.$" >nul && set "GW_DROP=1" && exit /b 0'),
    'set GW_REST=%GW_REST% --settings %1',
    'exit /b 0',
    'rem The hint shows when this folder''s transcript exists, so one written during the session marks it; a console',
    'rem narrower than the line wrapped it, and output sent elsewhere has no line to change. Keeps claude''s exit code.',
    ':resumehint',
    'set "GW_RC=%ERRORLEVEL%"',
    ('powershell -NoProfile -Command "try { $m = Get-Item -LiteralPath $env:GW_MARK; if ([Console]::IsOutputRedirected -or [Console]::WindowWidth -lt 54) { exit 1 };' +
     ' $p = Join-Path $env:CLAUDE_CONFIG_DIR (''projects\'' + ((Get-Location).ProviderPath -replace ''[^A-Za-z0-9]'', ''-''));' +
     ' if (Get-ChildItem -LiteralPath $p -Filter *.jsonl -ErrorAction SilentlyContinue | Where-Object { $_.LastWriteTime -gt $m.LastWriteTime }) { exit 0 } } catch {}; exit 1"' +
     ' && <nul set /p "=' + ((@('[1A', '[1G', '[1@', '[2mg', '[22m', '[1B', '[1G') | ForEach-Object { [char]27 + $_ }) -join '') + '"'),
    'del "%GW_MARK%" 2>nul',
    'exit /b %GW_RC%',
    'rem Each NAME=value line the dashboard sent whose value settings.json lacks starts claude-gateway models, which',
    'rem moves the defaults gclaude set itself; PowerShell starts only then, so an ordinary start stays quick. /l: [1m] is literal.',
    ':models',
    'set "GW_STALE="',
    'for /f "usebackq tokens=1,* delims==" %%a in ("%GW_MODELS%") do findstr /l /c:"%%b" "%CLAUDE_CONFIG_DIR%\settings.json" "%CLAUDE_CONFIG_DIR%\fallback-settings.json" >nul 2>nul || set "GW_STALE=1"',
    'if defined GW_STALE call claude-gateway models --gclaude "%GW_MODELS%" >nul 2>nul',
    'exit /b 0',
    'rem /logout_gclaude signed out and stopped claude (statusline.ps1): the terminal back as Claude Code would leave it',
    'rem (colours, cursor, bracketed paste, focus reports, keyboard mode), with the lines Claude Code drew below its cursor',
    'rem cleared from the start of its line, then the reason it left in the signed-out file.',
    ':closed',
    ('<nul set /p "=' + ((@('[1G', '[0J', '[0m', '[?25h', '[?2004l', '[?1004l', '[<u') | ForEach-Object { [char]27 + $_ }) -join '') + '"'),
    'type "%CLAUDE_CONFIG_DIR%\signed-out"',
    'exit /b 0',
    ':updated',
    'set "GW_NEW="',
    'for /f "delims=" %%v in (''claude-gateway version 2^>nul'') do set "GW_NEW=%%v"',
    'if not defined GW_NEW echo gclaude is up to date& exit /b 0',
    'if "%GW_OLD%"=="%GW_NEW%" echo gclaude is up to date ^(%GW_NEW%^)& exit /b 0',
    'if defined GW_OLD echo gclaude updated from %GW_OLD% to %GW_NEW%& exit /b 0',
    'echo gclaude updated to %GW_NEW%',
    'exit /b 0',
    ':version',
    'set "GW_V=unknown"',
    'for /f "delims=" %%v in (''claude-gateway version 2^>nul'') do set "GW_V=%%v"',
    'echo %GW_V% (gclaude)',
    'call claude %*',
    'exit /b',
    ':updatefailed',
    'echo gclaude: the gateway update failed, so Claude Code was not updated 1>&2',
    'exit /b 1',
    ':claudeupdatefailed',
    'set "GW_RC=%ERRORLEVEL%"',
    'type "%TEMP%\gclaude-update.log" 1>&2',
    'del "%TEMP%\gclaude-update.log" 2>nul',
    'exit /b %GW_RC%',
    ':signinfailed',   # a top-level label, like :updatefailed, so cmd /c really returns 1
    'if defined GW_PF del "%GW_PF%.lease" 2>nul',
    'echo gclaude: not signed in, so Claude Code was not started 1>&2',
    'exit /b 1',
    ':status',
    'call claude-gateway status & exit /b',
    'rem `off` deletes this file, and cmd would go on reading it ("The batch file cannot be found.", exit 1): (goto)',
    'rem first ends the batch, and the rest of the line runs on its own, its exit code going to cmd /c.',
    ':uninstall',
    '(goto) 2>nul & call claude-gateway off'
  ) -join "`r`n"
  try { Write-Cmd $Launcher ($cmd + "`r`n") } catch { Fail $_.Exception.Message }
}

function Gclaude-On($c) {
  $rec = Field $c 'gclaude'
  if (-not ($rec -is [psobject])) { $rec = New-Object psobject; Set-Field $c 'gclaude' $rec }

  foreach ($d in $ClientDir, $GDir) { if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null } }
  Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'statusline.ps1') -Destination $Statusline -Force
  Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'gclaude-forward.ps1') -Destination $Forwarder -Force

  $s = Read-Json $Settings
  if (-not ($s -is [psobject])) { $s = New-Object psobject }
  Remove-Ours $s $rec
  $envBlock = Field $s 'env'
  if (-not ($envBlock -is [psobject])) { $envBlock = New-Object psobject; Set-Field $s 'env' $envBlock }
  Set-Field $envBlock 'ANTHROPIC_BASE_URL' $c.url
  Set-Field $envBlock 'ANTHROPIC_AUTH_TOKEN' $c.key
  Set-Field $envBlock 'CLAUDE_GATEWAY_DASHBOARD' $c.dashboard
  $v = Get-Version   # sent by the statusline, so the dashboard shows which gclaude each computer runs
  if ($v) { Set-Field $envBlock 'CLAUDE_GATEWAY_VERSION' $v }
  $added = New-Object psobject
  foreach ($k in $OneMModels.Keys) {
    if (-not (Has $envBlock $k)) { Set-Field $envBlock $k $OneMModels[$k]; Set-Field $added $k $OneMModels[$k] }
  }
  if (-not (Is-Empty $added)) { Set-Field $rec 'added_models' $added }
  $added = New-Object psobject
  foreach ($k in $GclaudeEnv.Keys) {
    if (-not (Has $envBlock $k)) { Set-Field $envBlock $k $GclaudeEnv[$k]; Set-Field $added $k $GclaudeEnv[$k] }
  }
  if (-not (Is-Empty $added)) { Set-Field $rec 'added_env' $added }
  if (-not (Has $s 'disableClaudeAiConnectors')) {   # no claude.ai login in gclaude: silence its connectors warning
    Set-Field $s 'disableClaudeAiConnectors' $true
    Set-Field $rec 'added_disable_connectors' $true
  }
  if (-not (Has $s 'statusLine')) {
    Set-Field $s 'statusLine' ([pscustomobject]@{ type = 'command'; command = $LineCmd; refreshInterval = 30 })
    Set-Field $rec 'added_statusline' $true
  } elseif ((Field $s.statusLine 'command') -ne $LineCmd) {
    Write-Output "gclaude already has a statusline, so it was left as it is. To show your gateway limits in it too,"
    Write-Output "add the output of this command to it: $LineCmd"
  }
  $hooks = Field $s 'hooks'
  if (-not ($hooks -is [psobject])) { $hooks = New-Object psobject; Set-Field $s 'hooks' $hooks }
  $groups = @(); if (Has $hooks 'UserPromptSubmit') { $groups = @($hooks.UserPromptSubmit) }
  if (-not @($groups | Where-Object { Ours-Hook $_ }).Count) {
    $hook = [pscustomobject]@{ type = 'command'; command = $WarnCmd; timeout = 10 }
    $groups += [pscustomobject]@{ hooks = @($hook) }
    Set-Field $hooks 'UserPromptSubmit' $groups
    Set-Field $rec 'added_warn_hook' $true
  }
  Write-Json $Settings $s -Private   # it holds the key
  Remove-Item -LiteralPath (Join-Path $GDir 'signed-out') -Force -ErrorAction SilentlyContinue   # left by /logout_gclaude
  Write-Json $Client $c -Private

  Write-Commands

  $state = Join-Path $GDir '.claude.json'   # Claude Code's own state; seeded once so it skips its welcome screens
  if (-not (Test-Path -LiteralPath $state)) {
    $seed = [pscustomobject]@{ hasCompletedOnboarding = $true }
    try { $theme = Field (Read-Json (Join-Path $HomeDir '.claude.json')) 'theme'; if ($theme) { Set-Field $seed 'theme' $theme } } catch { }
    Write-Json $state $seed
  }

  Write-Launcher $c

  # The dashboard's models reply, which gclaude.cmd otherwise first fetches at its first start: it names the relay, so
  # that very start can already check the gateway and use the relay when the gateway does not answer (from Iran,
  # Cloudflare can stall). Offline or with the dashboard down, nothing changes.
  try {
    $r = Invoke-Json GET "$($c.dashboard)/api/me/status?format=models" $null @{ Authorization = "Bearer $($c.key)" }
    if ($r.code -eq 200) {
      $tmp = [IO.Path]::GetTempFileName()
      try { [IO.File]::WriteAllText($tmp, [string]$r.text); Update-Models $tmp } finally { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
    }
  } catch { }

  if ($env:CLAUDE_GATEWAY_UPDATE) { return }   # gclaude update: its own lines say what happened
  Write-Output "gclaude now runs Claude Code through the gateway at $($c.url); plain 'claude' is unchanged."
  if (($env:Path -split ';') -notcontains $Bin -and -not $env:CLAUDE_GATEWAY_FROM_GCLAUDE) { Write-Output "Open a new terminal (or add $Bin to your PATH) to run gclaude." }
}

function Gclaude-Off {
  if (-not (Launcher-Ours) -and -not (Test-Path -LiteralPath $Settings)) { Write-Output 'gclaude was not set up; nothing to undo.'; return }
  $c = Read-Json $Client
  if (-not ($c -is [psobject])) { $c = New-Object psobject }
  $rec = Field $c 'gclaude'
  if (-not ($rec -is [psobject])) { $rec = New-Object psobject }
  $s = Read-Json $Settings
  if ($s -is [psobject]) { Remove-Ours $s $rec; Write-Json $Settings $s -Private }
  Remove-Item -LiteralPath (Join-Path $GDir 'signed-out') -Force -ErrorAction SilentlyContinue
  Remove-Item -LiteralPath (Join-Path $GDir 'fallback-settings.json') -Force -ErrorAction SilentlyContinue
  Remove-Item -LiteralPath (Join-Path $GDir 'probe.bin') -Force -ErrorAction SilentlyContinue
  Remove-Item -LiteralPath $Forwarder -Force -ErrorAction SilentlyContinue
  Remove-Item -LiteralPath (Join-Path $GDir 'gclaude-forward.log') -Force -ErrorAction SilentlyContinue
  $cmds = Join-Path $GDir 'commands'
  foreach ($name in 'usage', 'account', 'logout_gclaude', 'logout') {   # logout: an older gclaude's
    $file = Join-Path $cmds "$name.md"
    if ((Test-Path -LiteralPath $file) -and (Select-String -LiteralPath $file -SimpleMatch $UsageMark -Quiet)) { Remove-Item -LiteralPath $file -Force }
  }
  if ((Test-Path -LiteralPath $cmds) -and -not (Get-ChildItem -LiteralPath $cmds -Force)) { Remove-Item -LiteralPath $cmds -Force }
  Remove-Field $c 'gclaude'
  if (Test-Path -LiteralPath $Client) { Write-Json $Client $c -Private }
  if (Launcher-Ours) {
    Remove-Item -LiteralPath $Launcher -Force
    Write-Output "gclaude is removed. Its history and sessions are still in $GDir; delete that folder to drop them."
  } else {
    Write-Output "gclaude's gateway settings are removed. $Launcher was not installed by claude-gateway, so it was left as it is."
  }
}

function Show-Status {
  $c = Read-Json $Client
  $url = Field $c 'url'
  if (-not $url) { Write-Output 'Not set up yet. Run: claude-gateway on --url https://claude.example.com'; return }
  Write-Output "gateway: $url"
  $relay = Field (Field (Read-Json (Join-Path $GDir 'fallback-settings.json')) 'env') 'ANTHROPIC_BASE_URL'
  if ($relay) { Write-Output "relay: $relay (gclaude switches to it when the gateway does not answer)" }
  Write-Output "dashboard: $($c.dashboard)"
  if (Launcher-Ours) { Write-Output "gclaude: installed ($Launcher)" } else { Write-Output 'gclaude: not set up' }
  try {
    $r = Invoke-Json GET "$($c.dashboard)/api/me/status?format=text" $null @{ Authorization = "Bearer $($c.key)" }
    if ($r.code -eq 200) { Write-Output "status: $(([string]$r.text).Trim())" }
    elseif (-not $c.key) { Write-Output 'status: signed out; run gclaude to sign in' }
    elseif ($r.code -eq 401) { Write-Output "status: this computer's key no longer works; run gclaude to sign in again" }
    else { Write-Output "status: unavailable (HTTP $($r.code))" }
  } catch { Write-Output "status: unavailable ($($_.Exception.Message))" }
}

# ---------- commands ----------

$cmd = 'status'; $rest = @()
if ($args.Count -gt 0) { $cmd = [string]$args[0] }
if ($args.Count -gt 1) { $rest = @($args[1..($args.Count - 1)]) }
if ($cmd -eq 'models') {   # gclaude.cmd only, not for users: models --gclaude FILE (see Update-Models)
  if ($rest.Count -ne 2 -or [string]$rest[0] -ne '--gclaude') { Fail 'usage: claude-gateway models --gclaude FILE' }
  Update-Models ([string]$rest[1])
  exit 0
}
$url = ''; $key = ''; $dash = ''; $login = $false
for ($i = 0; $i -lt $rest.Count; $i++) {
  $a = [string]$rest[$i]
  $next = { if ($i + 1 -ge $rest.Count) { Fail "$a needs a value" }; $script:i++; [string]$rest[$script:i] }
  switch -Exact ($a) {
    '--url' { $url = & $next }
    '--key' { $key = & $next }
    '--dashboard' { $dash = & $next }
    '--login' { $login = $true }
    '--gclaude' { }
    { $_ -in '--global', '--own-login', '--key-only', '--opencode', '--routes-key' } { Fail "$a is not available on Windows yet; see $Issue" }
    { $_ -in '-h', '--help' } { Usage; exit 0 }
    default { Fail "Unknown option: $a (see claude-gateway help)" }
  }
}

switch -Exact ($cmd) {
  'on' {
    if ((Test-Path -LiteralPath $Launcher) -and -not (Launcher-Ours)) {
      Fail "$Launcher already exists and claude-gateway did not install it; left as it is."
    }
    $c = Read-Json $Client
    if (-not ($c -is [psobject])) { $c = New-Object psobject }
    $savedUrl = [string](Field $c 'url'); $savedKey = [string](Field $c 'key'); $savedDash = [string](Field $c 'dashboard')
    if (-not $url) { $url = $savedUrl }
    if (-not $url) { Fail 'No gateway yet: claude-gateway on --url https://claude.example.com' }
    $url = $url.TrimEnd('/')
    if (-not $dash) {
      if ($savedUrl -eq $url -and $savedDash) { $dash = $savedDash } else { $dash = ([regex]'://claude\.').Replace($url, '://dash.', 1) }
    }
    $dash = $dash.TrimEnd('/')
    if (-not $key -and -not $login -and -not $savedKey -and $savedUrl -eq $url -and (Launcher-Ours)) {
      # Signed out by /logout_gclaude, and here from the installer (gclaude update): no browser mid-update. The next
      # gclaude signs in (`on --login`), which refreshes the rest of its setup; it says so then, so nothing is said here.
      # Its launcher and commands are refreshed now, so the update's own new lines reach a signed-out computer too.
      Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'statusline.ps1') -Destination $Statusline -Force
      Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'gclaude-forward.ps1') -Destination $Forwarder -Force
      Write-Commands
      Write-Launcher $c
      exit 0
    }
    if (-not $key) {
      if ($login -or $savedUrl -ne $url -or -not $savedKey) { $key = Authorize $dash } else { $key = $savedKey }
    }
    Preflight $url $key
    Set-Field $c 'url' $url; Set-Field $c 'key' $key; Set-Field $c 'dashboard' $dash
    Gclaude-On $c
    if (-not ($env:CLAUDE_GATEWAY_FROM_GCLAUDE -or $env:CLAUDE_GATEWAY_UPDATE)) { Write-Output 'Start a new gclaude session to use it.' }   # else gclaude starts now
  }
  'off' { Gclaude-Off }
  'status' { Show-Status }
  'version' { $v = Get-Version; if (-not $v) { Fail 'claude-gateway: its version is unknown' }; Write-Output $v }
  { $_ -in 'help', '-h', '--help' } { Usage }
  default { Fail "Unknown command: $cmd (on, off, status, version or help)" }
}
