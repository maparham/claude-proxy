"""The Windows client (install.ps1, scripts/windows), run under Windows PowerShell 5.1 against a stub gateway and
dashboard (Windows client design section 5). Everything but the static checks runs only on Windows: CI's
client-scripts workflow."""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from claude_proxy.config import Config
from claude_proxy.web import install_ps1

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "install.ps1"
WINDOWS = ROOT / "scripts" / "windows"
CODE = "BCDF-GHJK"
QR = ["1100", "0110", "0011"]   # an odd number of rows: the last line is padded with light modules
on_windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 runs only on Windows")


# ---------- static checks, on any OS ----------

def test_the_installer_never_exits_the_callers_powershell():
    """irm | iex runs install.ps1 in the user's own session, where `exit` would close their window."""
    code = "\n".join(l.split("#", 1)[0] for l in INSTALL.read_text().splitlines())
    assert not re.search(r"(?im)(^|[;{}]\s*|\s)exit\b", code)


def pwsh():
    return shutil.which("powershell") or shutil.which("pwsh")


@pytest.mark.skipif(not pwsh(), reason="no PowerShell here")
@pytest.mark.parametrize("script", [INSTALL, *sorted(WINDOWS.glob("*.ps1"))], ids=lambda p: p.name)
def test_the_scripts_parse(script):
    path = str(script).replace("'", "''")
    check = (f"$e = $null; [System.Management.Automation.Language.Parser]::ParseFile('{path}', [ref]$null, [ref]$e) | Out-Null;"
             " $e | ForEach-Object { $_.ToString() }")
    r = subprocess.run([pwsh(), "-NoProfile", "-Command", check], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and not r.stdout.strip(), r.stdout + r.stderr


# ---------- a stub gateway + dashboard ----------

class Stub:
    """The dashboard's device endpoints and /api/me/status, and the proxy's /v1/models, on one port."""

    def __init__(self):
        self.tokens: list[tuple[int, dict]] = []   # answers to /api/device/token, in order; then pending
        self.revoked: set[str] = set()   # keys /api/me/status answers 401 for, as for a computer removed in the dashboard
        self.status_line: str | None = "maya · daily $10/$100"   # None: /api/me/status fails
        self.account_line = "maya · user · key sk-proxy-ab1… for PC, authorized 2026-09-20"   # ?format=account
        self.default_models = ""   # ?format=models: the NAME=value lines gclaude.cmd applies
        self.health = 200   # /health's status; a 5xx is the gateway down behind Cloudflare
        self.models_status = 200
        self.logout = (200, {"ok": True, "revoked": True})   # POST /api/me/logout: status, body
        self.files: dict[str, bytes] = {}   # GET path -> body, e.g. the dashboard's /install.ps1
        self.requests: list[tuple[str, dict, dict]] = []
        d = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body, ctype="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                d.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, {}))
                if self.path in d.files:
                    self.reply(200, d.files[self.path], "text/plain; charset=utf-8")
                elif self.path == "/health":
                    self.reply(d.health, {"ok": True})
                elif self.path.startswith("/v1/models"):
                    ms = d.models_status   # a list: answers in order, the last repeats
                    self.reply((ms.pop(0) if len(ms) > 1 else ms[0]) if isinstance(ms, list) else ms, {"data": [], "has_more": False})
                elif self.path.startswith("/api/me/status") and self.headers.get("authorization", "").removeprefix("Bearer ") in d.revoked:
                    self.reply(401, {"detail": "Not signed in."})
                elif self.path.startswith("/api/me/status"):
                    line = d.account_line if "format=account" in self.path else d.status_line
                    body = d.default_models.encode() if "format=models" in self.path else ((line or "") + "\n").encode()
                    self.reply(200 if line is not None else 503, body, "text/plain; charset=utf-8")
                else:
                    self.reply(404, {})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("content-length", 0)))
                if self.path == "/health":   # gclaude.cmd's start check uploads probe.bin, as a request does
                    d.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, {"size": len(raw)}))
                    return self.reply(d.health, {"ok": True})
                body = json.loads(raw or b"{}")
                d.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                if self.path == "/api/device/start":
                    self.reply(200, {"device_code": "dc-1", "user_code": CODE, "interval": 0.1, "expires_in": 20,
                                     "verification_uri": f"{d.url}/dashboard#authorize",
                                     "verification_uri_complete": f"{d.url}/dashboard#authorize/{CODE}", "qr": QR})
                elif self.path == "/api/device/token":
                    self.reply(*(d.tokens.pop(0) if d.tokens else (400, {"error": "authorization_pending"})))
                elif self.path == "/api/me/logout":
                    self.reply(*d.logout)
                elif self.path == "/v1/messages":   # a session-naming request from the --warn hook
                    self.reply(200, {"content": [{"type": "text", "text": json.dumps({"title": "Flaky login test"})}]})
                else:
                    self.reply(404, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def paths(self):
        return [p for p, *_ in self.requests]


@pytest.fixture
def stub():
    s = Stub()
    yield s
    s.server.shutdown()


@pytest.fixture(scope="session")
def source_zip(tmp_path_factory):
    """The repository's Windows scripts as GitHub's zip has them: under one top-level folder."""
    path = tmp_path_factory.mktemp("zip") / "claude-proxy-test.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.write(INSTALL, "claude-proxy-test/install.ps1")
        for f in WINDOWS.iterdir():
            z.write(f, f"claude-proxy-test/scripts/windows/{f.name}")
        z.writestr("claude-proxy-test/scripts/VERSION", "v1.0-8-gabc1234\n")   # as GitHub fills it in (export-subst)
    return path


class Win:
    """A sandboxed Windows user: its own USERPROFILE and TEMP, the source zip, and no browser."""

    def __init__(self, tmp_path, source_zip, home="home"):
        self.home = tmp_path / home
        self.temp = tmp_path / "temp"
        self.bin = self.home / ".local" / "bin"
        for p in (self.home, self.temp):
            p.mkdir(parents=True, exist_ok=True)
        # A Claude Code that runs, as install.ps1 checks for one (CI has none); fake_claude's goes ahead of it.
        self.claudebin = tmp_path / "claudebin"
        self.claudebin.mkdir(exist_ok=True)
        (self.claudebin / "claude.cmd").write_text("@echo 2.1.0 (Claude Code)\r\n")
        self.env = {k: v for k, v in os.environ.items() if k != "SSH_CONNECTION"}
        self.env.update({"USERPROFILE": str(self.home), "TEMP": str(self.temp), "TMP": str(self.temp),
                         "CLAUDE_GATEWAY_ZIP": str(source_zip), "CLAUDE_GATEWAY_BIN": str(self.bin),
                         "CLAUDE_GATEWAY_OPEN": "none",
                         "CLAUDE_GATEWAY_CLAUDE_INSTALLER": str(tmp_path / "no-claude-installer.ps1"), "PATH": f"{self.bin};{self.claudebin};{os.environ['PATH']}"})
        self.config = self.home / ".config" / "claude-gateway"
        self.gdir = self.config / "claude"

    def run(self, argv, stdin=None, **env):   # a variable given as None is left out
        full = {k: v for k, v in {**self.env, **env}.items() if v is not None}
        r = subprocess.run(argv, input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=full, timeout=120)
        r.out = r.stdout + r.stderr
        return r

    def ps(self, command, **env):
        return self.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command], **env)

    def install(self, *args, **env):
        """install.ps1 the way the dashboard's /install.ps1 runs it: a scriptblock in the caller's own session. A
        failure is a throw, which the session catches and goes on from; an `exit` would end it (try can't catch
        that), so 'session still open' never prints."""
        quoted = " ".join("'" + a.replace("'", "''") + "'" for a in args)
        return self.ps(f"try {{ & ([scriptblock]::Create((Get-Content -Raw -LiteralPath '{INSTALL}'))) {quoted} }}"
                       " catch { Write-Output \"install.ps1 threw: $_\" }; Write-Output 'session still open'", **env)

    def install_command(self, *args, **env):
        """install.ps1 the way gclaude.cmd's update runs it: the dashboard's /install.ps1 wrapper (web.install_ps1),
        `& ([scriptblock]::Create((irm <installer>))) <args>`, piped into iex inside the try/catch that Gclaude-On
        writes, since Windows PowerShell's -Command exits 0 when a throw happens inside iex."""
        quoted = " ".join("'" + a.replace("'", "''") + "'" for a in args)
        wrapper = f"& ([scriptblock]::Create((Get-Content -Raw -LiteralPath '{INSTALL}'))) {quoted}"
        return self.ps("try { '" + wrapper.replace("'", "''") + "' | iex } catch { [Console]::Error.WriteLine($_); exit 1 }", **env)

    def cg(self, *args, **env):
        return self.run(["cmd.exe", "/d", "/c", "claude-gateway", *args], **env)

    def client(self):
        return json.loads((self.config / "client.json").read_text(encoding="utf-8"))

    def settings(self):
        raw = (self.gdir / "settings.json").read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), "settings.json has a BOM"
        return json.loads(raw)


@pytest.fixture
def win(tmp_path, source_zip):
    return Win(tmp_path, source_zip)


@pytest.fixture
def installed(win):
    r = win.install()
    assert r.returncode == 0 and "session still open" in r.out, r.out
    return win


# ---------- install.ps1 ----------

@on_windows
def test_install_puts_the_scripts_and_the_launcher_in_place(installed):
    win = installed
    share = win.home / ".local" / "share" / "claude-gateway" / "scripts" / "windows"
    assert (share / "claude-gateway.ps1").is_file()
    assert "rem Installed by claude-gateway install.ps1." in (win.bin / "claude-gateway.cmd").read_text()
    r = win.cg("help")
    assert r.returncode == 0 and "claude-gateway (Windows)" in r.out, r.out
    r = win.cg("version")
    assert r.returncode == 0 and r.out.strip() == "1.0.8", r.out
    again = win.install()   # an update replaces the copy and the launcher
    assert again.returncode == 0 and "session still open" in again.out, again.out
    assert not (win.home / ".local" / "share" / "claude-gateway.new").exists()


@on_windows
def test_install_leaves_a_foreign_launcher_alone(win):
    win.bin.mkdir(parents=True)
    (win.bin / "claude-gateway.cmd").write_bytes(b"@echo mine\r\n")
    r = win.install()
    assert "session still open" in r.out and "left as it is" in r.out, r.out
    assert (win.bin / "claude-gateway.cmd").read_bytes() == b"@echo mine\r\n"
    assert not (win.home / ".local" / "share" / "claude-gateway").exists()


@on_windows
def test_install_reports_a_bad_archive_without_closing_the_session(win, tmp_path):
    r = win.install(CLAUDE_GATEWAY_ZIP=str(tmp_path / "missing.zip"))
    assert "session still open" in r.out and "could not get" in r.out, r.out


@on_windows
def test_a_failed_install_fails_the_command_that_ran_it(win, tmp_path):
    """`powershell -Command "irm ... | iex"` (gclaude update) must exit non-zero when install.ps1 fails: a bad
    archive, a foreign launcher, or the chained `on` failing after a good install."""
    r = win.install_command(CLAUDE_GATEWAY_ZIP=str(tmp_path / "missing.zip"))
    assert r.returncode != 0 and "could not get" in r.out, r.out
    win.bin.mkdir(parents=True)
    (win.bin / "claude-gateway.cmd").write_bytes(b"@echo mine\r\n")
    r = win.install_command()
    assert r.returncode != 0 and "left as it is" in r.out, r.out
    (win.bin / "claude-gateway.cmd").unlink()
    r = win.install_command("on", "--url", "http://127.0.0.1:9", "--dashboard", "http://127.0.0.1:9")
    assert r.returncode != 0 and "Can't reach the dashboard" in r.out and "claude-gateway on failed" in r.out, r.out
    assert (win.bin / "claude-gateway.cmd").is_file()   # the install itself went through
    assert win.install_command().returncode == 0


def no_claude_path(win, tmp_path):
    """PATH without any claude: the machine's own folders that hold one left out."""
    keep = [d for d in os.environ["PATH"].split(";") if d and not any((Path(d) / f"claude{x}").exists() for x in (".exe", ".cmd", ".bat"))]
    return ";".join([str(win.bin), *keep])


@on_windows
def test_install_installs_claude_code_when_it_is_missing(win, tmp_path):
    # Like Claude Code's own installer: claude into .local\bin, and `exit` at the end, which mustn't end the session
    installer = tmp_path / "claude-install.ps1"
    installer.write_text("Write-Output 'Setting up Claude Code...'\n$d = Join-Path $env:USERPROFILE '.local\\bin'; New-Item -ItemType Directory -Force $d | Out-Null\n"
                         "Set-Content -LiteralPath (Join-Path $d 'claude.cmd') -Value '@echo 2.1.0 (Claude Code)'\nexit 0\n")
    r = win.install(PATH=no_claude_path(win, tmp_path), CLAUDE_GATEWAY_CLAUDE_INSTALLER=str(installer))
    assert "session still open" in r.out and "Installing Claude Code" in r.out and "threw" not in r.out, r.out
    assert "Installed Claude Code 2.1.0." in r.out and "Setting up" not in r.out, r.out   # its installer's output hidden
    assert (win.bin / "claude-gateway.cmd").exists()


@on_windows
@pytest.mark.parametrize("script", [None, "Write-Error broke\nexit 1\n", "exit 0\n"])   # no installer, fails, installs nothing
def test_install_stops_when_claude_code_cannot_be_installed(win, tmp_path, script):
    env = {"PATH": no_claude_path(win, tmp_path)}
    if script:
        (tmp_path / "claude-install.ps1").write_text(script)
        env["CLAUDE_GATEWAY_CLAUDE_INSTALLER"] = str(tmp_path / "claude-install.ps1")
    r = win.install(**env)
    assert "session still open" in r.out and "Claude Code (claude) could not be installed" in r.out, r.out
    assert ("broke" in r.out) == ("broke" in (script or "")), r.out   # its installer's output, on a failure
    assert not (win.bin / "claude-gateway.cmd").exists()
    r = win.install_command(**env)   # gclaude update's way: a failure exits non-zero
    assert r.returncode != 0 and "could not be installed" in r.out, r.out


@on_windows
def test_install_stops_when_claude_does_not_run(win, tmp_path):
    bad = tmp_path / "badclaude"
    bad.mkdir()
    (bad / "claude.cmd").write_text("@echo Error: claude native binary not installed. 1>&2\r\n@exit /b 1\r\n")
    r = win.install(PATH=f"{bad};{no_claude_path(win, tmp_path)}")
    assert "session still open" in r.out and "doesn't run" in r.out and "native binary not installed" in r.out, r.out
    assert "npm install -g @anthropic-ai/claude-code" in r.out
    assert not (win.bin / "claude-gateway.cmd").exists()


@on_windows
def test_help_prints_the_whole_header(installed):
    r = installed.cg("help")
    assert r.returncode == 0, r.out
    header = WINDOWS / "claude-gateway.ps1"
    lines = header.read_text(encoding="utf-8").splitlines()[1:]
    comment = [l[2:] if l.startswith("# ") else l[1:] for l in lines[:next(i for i, l in enumerate(lines) if not l.startswith("#"))]]
    assert comment[-1].startswith("Installed by install.ps1") and all(l in r.out for l in comment), r.out


# ---------- claude-gateway on / off / status ----------

def fake_claude(win, tmp_path):
    """A claude.cmd first on PATH that records, as UTF-8, the config dir gclaude gave it and its arguments. Not
    with echo: cmd would split a folder name with & in it, and print in the console's code page."""
    d = tmp_path / "fakebin"
    d.mkdir()
    (d / "saw.ps1").write_text("if ($args -contains '--version') { '2.1.0 (Claude Code)'; exit 0 }   # install.ps1's check\n"
                               "[IO.File]::WriteAllText($env:GW_OUT, $env:CLAUDE_CONFIG_DIR + '|' + ($args -join ' '))\n"
                               "if ($env:GW_NOPROXY) { [IO.File]::WriteAllText($env:GW_NOPROXY, [string]$env:NO_PROXY) }\n"
                               "if ($env:GW_SIGNOUT) { [IO.File]::WriteAllText((Join-Path $env:CLAUDE_CONFIG_DIR 'signed-out'), $env:GW_SIGNOUT) }\n"
                               # GW_FETCH: one request to the URL its --settings JSON names, as Claude Code's first would make
                               "if ($env:GW_FETCH -and $args[0] -eq '--settings' -and $args[1].StartsWith('{')) {\n"
                               "  $u = ($args[1] | ConvertFrom-Json).env.ANTHROPIC_BASE_URL\n"
                               "  [IO.File]::WriteAllText($env:GW_FETCH, (Invoke-WebRequest -UseBasicParsing -TimeoutSec 20 \"$u/v1/models\").Content) }\n")
    (d / "claude.cmd").write_text('@powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0saw.ps1" %*\r\n')
    return {"PATH": f"{d};{win.env['PATH']}", "GW_OUT": str(tmp_path / "claude-saw.txt")}


def claude_saw(tmp_path):
    return (tmp_path / "claude-saw.txt").read_text(encoding="utf-8")


@on_windows
def test_on_authorizes_in_the_browser_and_sets_up_gclaude(installed, stub, tmp_path):
    win = installed
    stub.tokens = [(400, {"error": "authorization_pending"}), (400, {"error": "authorization_pending"}),
                   (200, {"key": "sk-proxy-new", "user": "ana"})]
    r = win.cg("on", "--url", stub.url + "/", "--dashboard", stub.url)
    assert r.returncode == 0, r.out
    assert f"{stub.url}/dashboard#authorize/{CODE}" in r.out and CODE in r.out and "Authorized as ana" in r.out
    qr = r.out.split("Or scan this with your phone:")[1].splitlines()[1:3]   # in the console's code page, so only its shape
    assert [len(line) for line in qr] == [4, 4]
    assert "sk-proxy-new" not in r.out
    start = next(b for p, _, b in stub.requests if p == "/api/device/start")
    assert start == {"label": os.environ["COMPUTERNAME"]}
    assert [h["authorization"] for p, h, _ in stub.requests if p.startswith("/v1/models")] == ["Bearer sk-proxy-new"]
    c = win.client()
    assert (c["url"], c["key"], c["dashboard"]) == (stub.url, "sk-proxy-new", stub.url)
    s = win.settings()
    assert s["env"] == {"ANTHROPIC_BASE_URL": stub.url, "ANTHROPIC_AUTH_TOKEN": "sk-proxy-new", "CLAUDE_GATEWAY_DASHBOARD": stub.url,
                        "CLAUDE_GATEWAY_VERSION": "1.0.8",   # the source zip's VERSION, for the statusline to send
                        "ANTHROPIC_DEFAULT_FABLE_MODEL": "claude-fable-5-2[1m]", "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5[1m]",
                        "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5[1m]",
                        "DISABLE_LOGIN_COMMAND": "1", "DISABLE_LOGOUT_COMMAND": "1", "DISABLE_UPGRADE_COMMAND": "1",
                        "DISABLE_EXTRA_USAGE_COMMAND": "1", "DISABLE_INSTALL_GITHUB_APP_COMMAND": "1",
                        "CLAUDE_CODE_RETRY_WATCHDOG": "1", "CLAUDE_CODE_RETRY_WATCHDOG_SCOPE": "capacity",
                        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    assert s["disableClaudeAiConnectors"] is True
    line = s["statusLine"]["command"]
    assert line.startswith("powershell -NoProfile -ExecutionPolicy Bypass -File \"") and line.endswith("/statusline.ps1\"")
    assert "\\" not in line and s["statusLine"]["refreshInterval"] == 30
    assert s["hooks"]["UserPromptSubmit"] == [{"hooks": [{"type": "command", "command": line + " --warn", "timeout": 10}]}]
    assert (win.config / "statusline.ps1").is_file()
    for name in "usage", "account", "logout_gclaude":
        assert "# Installed by claude-gateway on --gclaude." in (win.gdir / "commands" / f"{name}.md").read_text()
    assert json.loads((win.gdir / ".claude.json").read_text())["hasCompletedOnboarding"] is True
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake_claude(win, tmp_path))
    assert r.returncode == 0 and claude_saw(tmp_path) == f"{win.gdir}|-p hi", r.out
    r = win.cg("status")
    assert r.returncode == 0 and f"gateway: {stub.url}" in r.out and "gclaude: installed" in r.out, r.out
    assert "status: maya" in r.out
    # Again with the saved key: no new authorization, and nothing added twice.
    stub.requests.clear()
    r = win.cg("on")
    assert r.returncode == 0, r.out
    assert "/api/device/start" not in stub.paths()
    assert win.settings() == s


@on_windows
def test_on_with_a_key_keeps_the_users_settings_and_off_gives_them_back(installed, stub):
    win = installed
    mine = {"model": "opus", "statusLine": {"type": "command", "command": "mine"},
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "beep"}]}]}}
    win.gdir.mkdir(parents=True)
    (win.gdir / "settings.json").write_text(json.dumps(mine))
    r = win.cg("on", "--url", stub.url, "--key", "sk-proxy-k", "--dashboard", stub.url)
    assert r.returncode == 0, r.out
    assert "/api/device/start" not in stub.paths() and "already has a statusline" in r.out
    s = win.settings()
    assert s["model"] == "opus" and s["statusLine"] == mine["statusLine"] and s["hooks"]["Stop"] == mine["hooks"]["Stop"]
    assert s["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"].endswith("--warn")
    r = win.cg("off")
    assert r.returncode == 0 and "gclaude is removed" in r.out, r.out
    assert win.settings() == mine
    assert not (win.bin / "gclaude.cmd").exists() and not (win.gdir / "commands").exists()
    assert (win.gdir / ".claude.json").exists()   # gclaude's own state and history stay
    assert "gclaude" not in win.client() and win.client()["key"] == "sk-proxy-k"
    assert "gclaude: not set up" in win.cg("status").out


@on_windows
@pytest.mark.parametrize("error, message", [("access_denied", "Cancelled in the browser"),
                                            ("expired_token", "The code expired")])
def test_a_refused_authorization_changes_nothing(installed, stub, error, message):
    win = installed
    stub.tokens = [(400, {"error": error})]
    r = win.cg("on", "--url", stub.url, "--dashboard", stub.url)
    assert r.returncode != 0 and message in r.out, r.out
    assert not (win.config / "client.json").exists() and not (win.gdir / "settings.json").exists()
    assert not (win.bin / "gclaude.cmd").exists()


@on_windows
def test_a_gateway_restart_is_ridden_out(installed, stub):
    win = installed
    stub.models_status = [502, 200]   # the gateway restarting: retried, then set up
    r = win.cg("on", "--url", stub.url, "--key", "sk-proxy-full", "--dashboard", stub.url)
    assert r.returncode == 0 and "did not accept" not in r.out, r.out
    assert (win.bin / "gclaude.cmd").exists()


@on_windows
def test_a_key_the_gateway_refuses_changes_nothing(installed, stub):
    win = installed
    stub.models_status = 401
    r = win.cg("on", "--url", stub.url, "--key", "sk-proxy-bad", "--dashboard", stub.url)
    assert r.returncode != 0 and "did not accept the key (HTTP 401)" in r.out, r.out
    assert not (win.config / "client.json").exists() and not (win.gdir / "settings.json").exists()


@on_windows
@pytest.mark.parametrize("status", [402, 403, 429])
def test_on_goes_ahead_for_an_account_with_no_pass_or_credit(installed, stub, status):
    win = installed
    stub.models_status = status   # the key is good; the gateway just won't serve it yet (402: no pass, the usual case)
    r = win.cg("on", "--url", stub.url, "--key", "sk-proxy-full", "--dashboard", stub.url)
    assert r.returncode == 0 and f"not serving this account yet (HTTP {status})" in r.out, r.out
    assert (win.gdir / "settings.json").exists()


@on_windows
def test_on_leaves_a_foreign_gclaude_alone(installed, stub):
    win = installed
    (win.bin / "gclaude.cmd").write_bytes(b"@echo mine\r\n")
    r = win.cg("on", "--url", stub.url, "--key", "sk-proxy-k", "--dashboard", stub.url)
    assert r.returncode != 0 and "did not install it" in r.out, r.out
    assert (win.bin / "gclaude.cmd").read_bytes() == b"@echo mine\r\n"
    assert not stub.requests


@on_windows
@pytest.mark.parametrize("flag", ["--global", "--opencode", "--own-login"])
def test_modes_not_on_windows_yet_point_at_the_issue(installed, flag):
    r = installed.cg("on", flag)
    assert r.returncode != 0 and "issues/22" in r.out, r.out


# ---------- statusline.ps1, run the way Claude Code runs gclaude's settings ----------

@pytest.fixture
def gclaude(installed, stub):
    win = installed
    r = win.cg("on", "--url", stub.url, "--key", "sk-proxy-k", "--dashboard", stub.url)
    assert r.returncode == 0, r.out
    s = win.settings()
    env = {**s["env"], "CLAUDE_CONFIG_DIR": str(win.gdir)}
    line = s["statusLine"]["command"]
    return lambda extra="", stdin="{}", **more: win.run(f"cmd.exe /d /c {line}{extra}", stdin=stdin, **{**env, **more})


@on_windows
def test_the_installers_on_says_nothing_under_gclaude_update(gclaude, installed, stub):
    r = installed.cg("on", "--url", stub.url, "--dashboard", stub.url, CLAUDE_GATEWAY_UPDATE="1")
    assert r.returncode == 0 and r.out.strip() == "", r.out


@on_windows
def test_the_statusline_sends_gclaudes_version_from_its_settings(gclaude, installed, stub):
    assert installed.settings()["env"]["CLAUDE_GATEWAY_VERSION"] == "1.0.8"   # the source zip's VERSION
    gclaude()
    sent = [h for p, h, _ in stub.requests if p.startswith("/api/me/status")]
    assert sent and sent[-1].get("x-gclaude-version") == "1.0.8", sent


@on_windows
def test_the_statusline_shows_the_figures(gclaude, stub):
    stub.status_line = "maya \u00b7 daily $85/$100 \u00b7 5h 10%"
    r = gclaude()
    assert r.returncode == 0, r.out
    assert r.stdout.startswith("\x1b[36mmaya") and "\x1b[33m$85/$100 85%" in r.stdout and "5h 10%" in r.stdout, r.out
    assert [h["authorization"] for p, h, _ in stub.requests if p.startswith("/api/me/status")][-1] == "Bearer sk-proxy-k"


@on_windows
def test_the_statusline_says_so_when_the_gateway_is_down(gclaude, stub):
    stub.status_line = None
    r = gclaude()
    assert r.returncode == 0 and "gateway status unavailable" in r.stdout, r.out


@on_windows
@pytest.mark.parametrize("which", ["statusline", "hook"])
def test_the_statusline_and_hook_leave_the_consoles_code_page_alone(installed, stub, tmp_path, which):
    """Claude Code shares its console with the statusline and hook. Were they to switch it to UTF-8 (65001), the old
    console (conhost) would draw Claude Code's logo and bullets as boxes, as plain claude never does. A console of
    its own, since pytest's pipes have none, and cmd reports the code page it's left with."""
    win = installed
    assert win.cg("on", "--url", stub.url, "--key", "sk-proxy-k", "--dashboard", stub.url).returncode == 0
    s = win.settings()
    env = {**win.env, **s["env"], "CLAUDE_CONFIG_DIR": str(win.gdir)}
    command = s["statusLine"]["command"] if which == "statusline" else s["hooks"]["UserPromptSubmit"][-1]["hooks"][0]["command"]
    out, cp, prompt = tmp_path / "out.txt", tmp_path / "cp.txt", tmp_path / "prompt.json"
    prompt.write_text('{"prompt": "hi"}', encoding="ascii")
    script = tmp_path / "run.cmd"
    script.write_text(f'@chcp 437 >nul\r\n@{command} <"{prompt}" >"{out}"\r\n@chcp >"{cp}"\r\n', encoding="ascii")
    subprocess.run(["cmd.exe", "/d", "/c", str(script)], env=env, timeout=120, creationflags=subprocess.CREATE_NEW_CONSOLE)
    if which == "statusline":
        assert "\u00b7" in out.read_text(encoding="utf-8"), out.read_text(encoding="utf-8", errors="replace")
    assert cp.read_text().strip().endswith("437"), cp.read_text()


@on_windows
def test_the_warning_hook_warns_once_and_answers_usage(gclaude, stub):
    stub.status_line = "maya \u00b7 daily $85/$100"
    r = gclaude(" --warn", '{"prompt": "hi"}')
    assert r.returncode == 0, r.out
    assert json.loads(r.stdout)["systemMessage"].startswith("Gateway: maya \u00b7 daily $85/$100 85%")
    r = gclaude(" --warn", '{"prompt": "hi"}')
    assert r.returncode == 0 and not r.stdout.strip(), r.out   # once per band, not on every prompt
    r = gclaude(" --warn", '{"prompt": "/usage"}')
    out = json.loads(r.stdout)
    assert out["decision"] == "block" and "$85/$100 85%" in out["reason"] and f"{stub.url}/dashboard" in out["reason"]


@on_windows
def test_the_warning_hook_names_the_session_once(gclaude, stub):
    """gclaude turns off Claude Code's own naming with the rest of its nonessential traffic; the hook names it."""
    stdin = json.dumps({"session_id": "s-1", "prompt": "fix the flaky login test"})
    r = gclaude(" --warn", stdin)
    assert r.returncode == 0, r.out
    assert json.loads(r.stdout)["hookSpecificOutput"] == {"hookEventName": "UserPromptSubmit", "sessionTitle": "Flaky login test"}
    sent = [(h, b) for p, h, b in stub.requests if p == "/v1/messages"]
    assert sent[0][0]["x-claude-code-session-id"] == "s-1" and sent[0][0]["authorization"] == "Bearer sk-proxy-k"
    assert sent[0][1]["output_config"]["format"]["schema"]["properties"] == {"title": {"type": "string"}}
    assert not gclaude(" --warn", stdin).stdout.strip()   # once a session
    assert not gclaude(" --warn", json.dumps({"session_id": "s-2", "prompt": "/usage x"})).stdout.count("sessionTitle")


@on_windows
def test_account_prints_the_line_and_the_hook_answers_only_at_a_limit(gclaude, installed, stub):
    r = gclaude(" --account")
    assert r.returncode == 0, r.out
    assert r.stdout.strip() == f"Account: maya \u00b7 user \u00b7 key sk-proxy-ab1\u2026 for PC, authorized 2026-09-20 \u00b7 dashboard: {stub.url}/dashboard"
    assert "--account`" in (installed.gdir / "commands" / "account.md").read_text()
    stub.status_line = "maya \u00b7 credit $1/$5"
    r = gclaude(" --warn", '{"prompt": "/account"}')
    assert r.returncode == 0 and not r.stdout.strip(), r.out   # the model answers it
    stub.status_line = "maya \u00b7 credit $5/$5"
    out = json.loads(gclaude(" --warn", '{"prompt": "/account"}').stdout)
    assert out["decision"] == "block" and "for PC" in out["reason"] and "limit reached" in out["reason"]


@on_windows
def test_on_replaces_the_older_logout_command(installed, stub):
    win = installed
    assert win.cg("on", "--url", stub.url, "--key", "sk-proxy-k", "--dashboard", stub.url).returncode == 0
    old = win.gdir / "commands" / "logout.md"   # what an older gclaude named /logout_gclaude
    old.write_text("<!-- # Installed by claude-gateway on --gclaude. -->\n")
    r = win.cg("on")
    assert r.returncode == 0, r.out
    assert not old.exists() and (win.gdir / "commands" / "logout_gclaude.md").is_file()


@on_windows
def test_gclaude_signs_in_again_when_its_key_was_removed_in_the_dashboard(gclaude, installed, stub, tmp_path):
    win = installed
    stub.revoked.add("sk-proxy-k")
    stub.tokens = [(200, {"key": "sk-proxy-new", "user": "ana"})]
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 0 and "key no longer works" in r.out and "Authorized as ana" in r.out, r.out
    assert win.settings()["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-proxy-new"
    assert claude_saw(tmp_path) == f"{win.gdir}|-p hi"
    assert all("sk-proxy" not in p for p, *_ in stub.requests)   # the key goes in a header, never the URL


@on_windows
def test_gclaude_starts_as_usual_while_its_key_works(gclaude, installed, stub, tmp_path):
    win = installed
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 0 and "sign" not in r.out and claude_saw(tmp_path) == f"{win.gdir}|-p hi", r.out
    assert "/api/device/start" not in stub.paths()


@on_windows
@pytest.mark.parametrize("args", [[], ["--continue"], ["-r", "1234"]])
def test_gclaude_leaves_output_sent_elsewhere_as_claude_wrote_it(gclaude, installed, stub, tmp_path, args):
    """Where the resume hint could be turned into gclaude's (:resumehint), output not on a console has no line to change."""
    win = installed
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", *args], **fake)
    assert r.returncode == 0 and "\x1b" not in r.out, r.out
    assert claude_saw(tmp_path) == f"{win.gdir}|{' '.join(args)}"
    assert not list(win.temp.glob("gclaude-start-*"))


@on_windows
def test_gclaude_moves_its_own_model_defaults_to_the_newest_the_dashboard_names(gclaude, installed, stub, tmp_path):
    """A new model needs only its price on the gateway; a default the user changed stays theirs."""
    win = installed
    s = win.settings()
    s["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] = "claude-opus-5"   # the user's own choice since
    (win.gdir / "settings.json").write_text(json.dumps(s), encoding="utf-8")
    stub.default_models = ("ANTHROPIC_DEFAULT_FABLE_MODEL=claude-fable-6[1m]\n"
                           "ANTHROPIC_DEFAULT_OPUS_MODEL=claude-opus-6[1m]\n"
                           "ANTHROPIC_DEFAULT_SONNET_MODEL=claude-sonnet-5-5[1m]\n")
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 0 and claude_saw(tmp_path) == f"{win.gdir}|-p hi", r.out
    env = win.settings()["env"]
    assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "claude-fable-6[1m]"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "claude-opus-5"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-sonnet-5-5[1m]"
    assert win.client()["gclaude"]["added_models"]["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "claude-fable-6[1m]"
    assert "/api/me/status?format=models" in stub.paths()
    assert not list(win.temp.glob("gclaude-models-*"))   # the reply is not left behind


@on_windows
def test_gclaude_knows_the_relay_from_the_install(gclaude, installed, stub, tmp_path):
    win = installed
    stub.default_models = "GATEWAY_FALLBACK_URL=https://relay.example.com\n"
    assert win.cg("on").returncode == 0
    relay = win.gdir / "fallback-settings.json"
    assert json.loads(relay.read_text(encoding="utf-8")) == {"env": {"ANTHROPIC_BASE_URL": "https://relay.example.com"}}


FORWARD_SAW = re.compile(r'^--settings \{"env": \{"ANTHROPIC_BASE_URL": "http://localhost:(\d+)"\}\} ')


def forwarder_args(win, delay=0):
    """Wraps the installed forwarder so each start appends its arguments to a file (and, with a delay, starts that
    many seconds late); returns that file."""
    fwd = win.config / "gclaude-forward.ps1"
    real = win.home / "real-forward.ps1"
    shutil.move(fwd, real)
    log = win.home / "forward-args.txt"
    fwd.write_text(f"[IO.File]::AppendAllText('{log}', ($args -join ' ') + \"`n\")\nStart-Sleep -Seconds {delay}\n& '{real}' @args\n")
    return log


def forwarder_gone(port):
    for _ in range(80):   # it checks every 0.5 s whether its lease or its parent is gone
        if refused(port):
            return True
        time.sleep(0.1)
    return False


@on_windows
def test_gclaude_goes_through_the_forwarder_when_a_relay_is_known(gclaude, installed, stub, tmp_path):
    """The dashboard names a relay; while it is known gclaude starts Claude Code on a per-session
    gclaude-forward.ps1 (a localhost URL in --settings, which outranks settings.json) that passes each request to the
    gateway or the relay, whichever answers, and ends with the session. It starts on the relay when the gateway's
    /health fails; never over the user's own --settings."""
    win = installed
    relay = win.gdir / "fallback-settings.json"
    assert (win.config / "gclaude-forward.ps1").read_bytes() == FORWARD.read_bytes()   # beside statusline.ps1
    stub.default_models = "GATEWAY_FALLBACK_URL=https://relay.example.com\n"
    assert win.cg("on").returncode == 0
    assert json.loads(relay.read_text(encoding="utf-8")) == {"env": {"ANTHROPIC_BASE_URL": "https://relay.example.com"}}
    args = forwarder_args(win)
    fake = fake_claude(win, tmp_path)
    fetched = tmp_path / "fetched.txt"
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake, GW_FETCH=str(fetched))
    assert r.returncode == 0 and r.out.strip() == "", r.out   # silently
    gdir, saw = claude_saw(tmp_path).split("|", 1)
    m = FORWARD_SAW.match(saw)
    assert gdir == str(win.gdir) and m and saw.endswith(" -p hi"), saw
    assert json.loads(fetched.read_text(encoding="utf-8")) == {"data": [], "has_more": False}   # the stub, through it
    assert [b for p, _, b in stub.requests if p == "/health"][-1] == {"size": 65536}
    first = args.read_text().splitlines()[0].split()
    assert first[:4] == ["-Primary", stub.url, "-Secondary", str(relay)] and "-Start" not in first, first
    assert f"-Log {win.gdir}\\gclaude-forward.log" in args.read_text()
    assert forwarder_gone(int(m.group(1)))   # it ended with the session
    assert not list(win.gdir.glob("gclaude-forward-*"))   # its port file and lease too
    stub.health = 502   # started before the /health check, it is told to start on the relay (PORTFILE.secondary)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake, GW_FETCH=str(fetched))
    assert r.returncode == 0 and FORWARD_SAW.match(claude_saw(tmp_path).split("|", 1)[1]), r.out
    log = (win.gdir / "gclaude-forward.log").read_text().splitlines()
    assert log[-1] == "gclaude-forward: now using " + stub.url.split("//")[1], log   # off the (unreachable) relay
    assert forwarder_gone(int(FORWARD_SAW.match(claude_saw(tmp_path).split("|", 1)[1]).group(1)))
    assert not list(win.gdir.glob("gclaude-forward-*"))
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "--settings", "mine.json"], **fake)
    assert claude_saw(tmp_path) == f"{win.gdir}|--settings mine.json", r.out   # the user's own: no forwarder
    assert len(args.read_text().splitlines()) == 2
    assert "relay: https://relay.example.com" in win.cg("status").out
    assert win.cg("off").returncode == 0 and not relay.exists() and not (win.gdir / "probe.bin").exists()
    assert not (win.config / "gclaude-forward.ps1").exists()


@on_windows
def test_gclaude_falls_back_to_the_relay_file_when_the_forwarder_cannot_start(gclaude, installed, stub, tmp_path):
    """Without a forwarder gclaude does what it did before it had one: the relay's settings file when /health fails."""
    win = installed
    relay = win.gdir / "fallback-settings.json"
    stub.default_models = "GATEWAY_FALLBACK_URL=https://relay.example.com\n"
    assert win.cg("on").returncode == 0 and relay.exists()
    (win.config / "gclaude-forward.ps1").write_text("exit 1\n")
    fake = fake_claude(win, tmp_path)
    stub.health = 502
    t = time.time()
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 0 and claude_saw(tmp_path) == f"{win.gdir}|--settings {relay} -p hi", r.out
    assert time.time() - t < 5   # its PORTFILE.fail ended the wait: not the whole 5 s
    assert "relay" not in r.out, r.out   # silently
    stub.health = 200
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 0 and claude_saw(tmp_path) == f"{win.gdir}|-p hi", r.out
    assert not list(win.gdir.glob("gclaude-forward-*"))


@on_windows
def test_gclaude_waits_5_seconds_by_the_clock_for_a_slow_forwarder(gclaude, installed, stub, tmp_path):
    """Windows PowerShell with an antivirus scan can take seconds to start: a forwarder ready after 3 s is still used."""
    win = installed
    stub.default_models = "GATEWAY_FALLBACK_URL=https://relay.example.com\n"
    assert win.cg("on").returncode == 0
    forwarder_args(win, delay=3)
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    m = FORWARD_SAW.match(claude_saw(tmp_path).split("|", 1)[1])
    assert r.returncode == 0 and m, r.out + claude_saw(tmp_path)
    assert forwarder_gone(int(m.group(1))) and not list(win.gdir.glob("gclaude-forward-*"))


@on_windows
def test_gclaude_leaves_no_forwarder_behind_when_it_starts_too_late(gclaude, installed, stub, tmp_path):
    """Past 5 s gclaude starts without it, and removes its lease, so a forwarder ready only then exits unused rather
    than living on with a cmd window's own cmd.exe."""
    win = installed
    relay = win.gdir / "fallback-settings.json"
    stub.default_models = "GATEWAY_FALLBACK_URL=https://relay.example.com\n"
    assert win.cg("on").returncode == 0
    args = forwarder_args(win, delay=7)
    fake = fake_claude(win, tmp_path)
    stub.health = 502
    t = time.time()
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 0 and claude_saw(tmp_path) == f"{win.gdir}|--settings {relay} -p hi", r.out
    assert 4.5 < time.time() - t < 12 and args.exists()
    time.sleep(max(0, t + 12 - time.time()))   # the forwarder got ready after 7 s, found no lease, and went
    assert not list(win.gdir.glob("gclaude-forward-*"))
    r = subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                        "Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | ForEach-Object CommandLine"],
                       capture_output=True, text=True, timeout=60)
    assert str(win.home) not in r.stdout, r.stdout


@on_windows
def test_gclaude_keeps_claude_code_off_the_proxy_for_its_forwarder(gclaude, installed, stub, tmp_path):
    """Claude Code sends http://localhost:<port> through HTTP_PROXY like any URL: with the forwarder, gclaude adds
    localhost and 127.0.0.1 to NO_PROXY, keeping the user's own entries."""
    win = installed
    stub.default_models = "GATEWAY_FALLBACK_URL=https://relay.example.com\n"
    assert win.cg("on").returncode == 0
    fake = fake_claude(win, tmp_path)
    saw = tmp_path / "no-proxy.txt"
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake, GW_NOPROXY=str(saw), NO_PROXY=None)
    assert r.returncode == 0 and saw.read_text() == "localhost,127.0.0.1", r.out
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake, GW_NOPROXY=str(saw), NO_PROXY="example.com")
    assert r.returncode == 0 and saw.read_text() == "example.com,localhost,127.0.0.1", r.out
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "--settings", "mine.json"], **fake, GW_NOPROXY=str(saw), NO_PROXY="example.com")
    assert r.returncode == 0 and saw.read_text() == "example.com", r.out   # no forwarder: left alone


@on_windows
def test_gclaude_sweeps_forwarder_files_a_closed_window_left_behind(gclaude, installed, stub, tmp_path):
    """A console window closed mid-session never reaches :fwdstop. Files two or more days old go; a running
    forwarder's lease (touched every 10 minutes) and the log stay."""
    win = installed
    stub.default_models = "GATEWAY_FALLBACK_URL=https://relay.example.com\n"
    assert win.cg("on").returncode == 0
    old = [win.gdir / n for n in ("gclaude-forward-1.port.lease", "gclaude-forward-1.port.secondary", "gclaude-forward-2.port.fail")]
    fresh = win.gdir / "gclaude-forward-3.port.lease"
    log = win.gdir / "gclaude-forward.log"
    for f in (*old, fresh, log):
        f.write_text("")
    for f in (*old, log):
        os.utime(f, (time.time() - 3 * 86400, time.time() - 3 * 86400))
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 0, r.out
    assert not any(f.exists() for f in old) and fresh.exists() and log.exists()


@on_windows
def test_gclaude_without_a_relay_starts_no_forwarder(gclaude, installed, stub, tmp_path):
    win = installed
    args = forwarder_args(win)
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 0 and claude_saw(tmp_path) == f"{win.gdir}|-p hi", r.out
    assert not args.exists()


@on_windows
@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_gclaude_drops_a_pasted_forwarder_url_and_starts_its_own(gclaude, installed, stub, tmp_path, host):
    """A command line from an earlier session pasted back names a forwarder that is gone: gclaude starts without it,
    with a forwarder of its own. Settings that only look like it are the user's own."""
    win = installed
    stub.default_models = "GATEWAY_FALLBACK_URL=https://relay.example.com\n"
    assert win.cg("on").returncode == 0
    fake = fake_claude(win, tmp_path)
    stale = json.dumps({"env": {"ANTHROPIC_BASE_URL": f"http://{host}:1"}})
    fetched = tmp_path / "fetched.txt"
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "--settings", stale, "--resume", "abc"], **fake, GW_FETCH=str(fetched))
    assert r.returncode == 0, r.out
    saw = claude_saw(tmp_path).split("|", 1)[1]
    assert FORWARD_SAW.match(saw) and saw.endswith(" --resume abc") and ":1\"" not in saw, saw
    assert json.loads(fetched.read_text(encoding="utf-8")) == {"data": [], "has_more": False}
    near = '{"env": {"ANTHROPIC_BASE_URL": "http://localhost:1"}, "x": "1"}'
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "--settings", near, "-p", "hi"], **fake)
    assert claude_saw(tmp_path) == f"{win.gdir}|--settings {near} -p hi", r.out


@on_windows
def test_gclaude_updates_itself_before_starting_when_the_dashboard_serves_a_newer_one(gclaude, installed, stub, tmp_path):
    """The dashboard compares the version gclaude.cmd sends with the one it serves; gclaude then runs the dashboard's
    installer, as gclaude update does, and starts the new launcher, which does not ask to update again."""
    win = installed
    marker = tmp_path / "installer-ran.txt"
    stub.files["/install.ps1"] = f"[IO.File]::AppendAllText('{marker}', 'ran ' + $env:CLAUDE_GATEWAY_UPDATE + ';')\n".encode()
    stub.default_models = "GCLAUDE_UPDATE=1\n"
    fake = fake_claude(win, tmp_path)
    stub.requests.clear()   # the install's own models request
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 0 and claude_saw(tmp_path) == f"{win.gdir}|-p hi", r.out
    assert "updating to the newer version on the gateway" in r.out and "failed" not in r.out, r.out
    assert marker.read_text() == "ran 1;"   # once, quietly (CLAUDE_GATEWAY_UPDATE)
    sent = [h.get("x-gclaude-version") for p, h, _ in stub.requests if p.endswith("format=models")]
    assert sent == ["1.0.8", "1.0.8"], sent
    assert not list(win.temp.glob("gclaude-models-*"))


@on_windows
def test_gclaude_starts_its_own_version_when_the_update_fails(gclaude, installed, stub, tmp_path):
    win = installed
    stub.default_models = "GCLAUDE_UPDATE=1\n"   # and no /install.ps1 to give
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 0 and claude_saw(tmp_path) == f"{win.gdir}|-p hi", r.out
    assert "the update failed, so this version starts" in r.out, r.out


@on_windows
def test_gclaude_status_and_uninstall(gclaude, installed, stub, tmp_path):
    win = installed
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "status"], **fake)
    assert r.returncode == 0 and f"gateway: {stub.url}" in r.out and "status: maya" in r.out, r.out
    assert not (tmp_path / "claude-saw.txt").exists()
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "uninstall"], **fake)
    assert r.returncode == 0 and "gclaude is removed" in r.out, r.out
    assert not (win.bin / "gclaude.cmd").exists() and not (tmp_path / "claude-saw.txt").exists()


@on_windows
def test_logout_revokes_the_key_and_the_next_gclaude_signs_in_again(gclaude, installed, stub, tmp_path):
    win = installed
    out = json.loads(gclaude(" --warn", '{"prompt": "/logout_gclaude"}').stdout)
    assert out["continue"] is False and "revoked on the gateway" in out["stopReason"], out
    assert "run gclaude again" in out["stopReason"]
    assert [h["authorization"] for p, h, _ in stub.requests if p == "/api/me/logout"] == ["Bearer sk-proxy-k"]
    s = win.settings()
    assert "ANTHROPIC_AUTH_TOKEN" not in s["env"] and s["env"]["ANTHROPIC_BASE_URL"] == stub.url
    assert s["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"].endswith("--warn")   # arrays stay arrays
    assert "key" not in win.client() and win.client()["url"] == stub.url
    assert (win.gdir / "signed-out").is_file()
    launcher = win.bin / "gclaude.cmd"   # the installer's `on` (gclaude update) refreshes the launcher, says nothing, signs no one in
    launcher.write_text(launcher.read_text().replace("Checking for updates", "an older gclaude"))
    r = win.cg("on", "--url", stub.url, "--dashboard", stub.url)
    assert r.returncode == 0 and r.out.strip() == "", r.out
    assert "Checking for updates" in launcher.read_text() and (win.gdir / "signed-out").is_file()
    assert not any(p == "/api/device/start" for p, _, _ in stub.requests)
    fake = fake_claude(win, tmp_path)
    stub.tokens = [(400, {"error": "access_denied"})]   # cancelled: Claude Code is not started
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 1 and "Cancelled in the browser" in r.out, r.out
    assert (win.gdir / "signed-out").is_file() and not (tmp_path / "claude-saw.txt").exists()
    stub.tokens = [(200, {"key": "sk-proxy-new", "user": "ana"})]   # like plain claude: gclaude signs in, then starts
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake)
    assert r.returncode == 0 and "Authorized as ana" in r.out, r.out
    assert not (win.gdir / "signed-out").exists()
    assert win.settings()["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-proxy-new"
    assert claude_saw(tmp_path) == f"{win.gdir}|-p hi"


@on_windows
@pytest.mark.skipif(not shutil.which("node"), reason="no node here")
def test_logout_ends_the_claude_session_that_ran_it(installed, stub, tmp_path):
    """Stopped, as Windows has no SIGINT: only a claude running the hook, and only when Claude Code runs it."""
    win = installed
    assert win.cg("on", "--url", stub.url, "--key", "sk-proxy-k", "--dashboard", stub.url).returncode == 0
    s = win.settings()
    fake = tmp_path / "claude.js"   # node running claude, as an npm install does
    fake.write_text("""
const hook = require("child_process").spawn(process.argv[2], { shell: true, stdio: ["pipe", "inherit", "inherit"] });
hook.stdin.end(JSON.stringify({ prompt: "/logout_gclaude" }));
hook.on("close", () => setTimeout(() => process.exit(7), 15000));
""")
    argv = ["node", str(fake), s["statusLine"]["command"] + " --warn"]
    started = time.monotonic()
    r = win.run(argv, **s["env"], CLAUDE_CONFIG_DIR=str(win.gdir), CLAUDE_PROJECT_DIR=str(tmp_path))
    assert r.returncode not in (0, 7) and time.monotonic() - started < 14, r.out
    assert "gclaude is closing" in r.stdout
    said = (win.gdir / "signed-out").read_text(encoding="utf-8")
    assert said.startswith("gclaude: Signed out: this computer's key is revoked") and "Run gclaude again" in said
    assert win.cg("on", "--url", stub.url, "--key", "sk-proxy-k", "--dashboard", stub.url).returncode == 0
    r = win.run(argv, **s["env"], CLAUDE_CONFIG_DIR=str(win.gdir))   # not run by Claude Code: left running
    assert r.returncode == 7 and "Exit gclaude now (/exit)" in r.stdout, r.out


@on_windows
def test_gclaude_shows_why_claude_closed_after_a_logout(gclaude, installed, tmp_path):
    win = installed
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "-p", "hi"], **fake, GW_SIGNOUT="gclaude: Signed out: test.\n")
    assert r.returncode == 0 and "gclaude: Signed out: test." in r.out and "\x1b[1G\x1b[0J" in r.stdout and "\x1b[?25h" in r.stdout, r.out


@on_windows
@pytest.mark.parametrize("body", [b"", b"<html>maintenance</html>"], ids=["empty", "html"])
def test_logout_after_a_200_with_an_odd_reply_still_signs_out_and_says_so(gclaude, installed, stub, body):
    """A 2xx whose body isn't the JSON expected is not 'the gateway could not be reached'."""
    stub.logout = (200, body)
    out = json.loads(gclaude(" --warn", '{"prompt": "/logout_gclaude"}').stdout)
    assert out["continue"] is False, out
    assert "unexpected reply" in out["stopReason"] and "HTTP 200" in out["stopReason"], out
    assert "could not be reached" not in out["stopReason"] and "revoked on the gateway" not in out["stopReason"], out
    assert "ANTHROPIC_AUTH_TOKEN" not in installed.settings()["env"] and "key" not in installed.client()
    assert (installed.gdir / "signed-out").is_file()


@on_windows
def test_logout_tells_a_refusal_and_an_unreachable_gateway_apart(gclaude, installed, stub):
    stub.logout = (500, {"error": "boom"})
    out = json.loads(gclaude(" --warn", '{"prompt": "/logout_gclaude"}').stdout)
    assert "refused to revoke it (HTTP 500)" in out["stopReason"] and "could not be reached" not in out["stopReason"], out
    assert "ANTHROPIC_AUTH_TOKEN" not in installed.settings()["env"]
    out = json.loads(gclaude(" --warn", '{"prompt": "/logout_gclaude"}', CLAUDE_GATEWAY_DASHBOARD="http://127.0.0.1:9").stdout)
    assert "could not be reached" in out["stopReason"] and "HTTP" not in out["stopReason"], out


@on_windows
def test_a_key_file_that_cannot_be_made_private_gets_a_warning(win, tmp_path):
    """icacls fails on FAT/exFAT and some shared drives; the file is written all the same, and the warning names it."""
    script = str(WINDOWS / "claude-gateway.ps1").replace("'", "''")
    real, shown = tmp_path / "ok.tmp", tmp_path / "client.json"
    real.write_text("{}")
    r = win.ps(f". '{script}'; Protect '{real}' '{shown}'; Protect '{tmp_path / 'missing.tmp'}' '{shown}'; Write-Output done",
               CLAUDE_GATEWAY_CLIENT=str(tmp_path / "none.json"))
    assert "done" in r.out and r.out.count("WARNING") == 1 and "client.json" in r.out and "icacls" in r.out, r.out


@on_windows
def test_gclaude_update_stops_when_the_gateway_update_fails(gclaude, installed, stub, tmp_path):
    """install.ps1 throws, the try/catch in gclaude.cmd exits 1, and its :updatefailed path exits 1 instead of running
    `claude update`."""
    win = installed
    stub.files["/install.ps1"] = INSTALL.read_bytes()
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "update"], CLAUDE_GATEWAY_ZIP=str(tmp_path / "missing.zip"), **fake)
    assert r.returncode == 1 and "could not get" in r.out and "gateway update failed" in r.out, r.out
    assert not (tmp_path / "claude-saw.txt").exists()   # Claude Code's own update did not run


@on_windows
def test_gclaude_update_runs_the_dashboards_installer_then_claude_update(gclaude, installed, stub, tmp_path):
    win = installed
    marker = tmp_path / "installer-ran.txt"
    stub.files["/install.ps1"] = f"[IO.File]::WriteAllText('{marker}', 'yes')\n".encode()
    fake = fake_claude(win, tmp_path)
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "update"], **fake)
    assert r.returncode == 0 and marker.read_text() == "yes", r.out
    assert r.out.rstrip().endswith("gclaude is up to date (1.0.8)"), r.out
    assert claude_saw(tmp_path).endswith("|update") and str(win.gdir) not in claude_saw(tmp_path)   # plain claude's own update
    r = win.run(["cmd.exe", "/d", "/c", "gclaude", "--version"], **fake)
    assert r.returncode == 0 and r.out.splitlines()[:2] == ["1.0.8 (gclaude)", "2.1.0 (Claude Code)"], r.out


@on_windows
def test_the_warning_hook_is_quiet_below_80_percent(gclaude, stub):
    stub.status_line = "maya \u00b7 daily $50/$100"
    r = gclaude(" --warn", '{"prompt": "hi"}')
    assert r.returncode == 0 and not r.stdout.strip(), r.out


# ---------- a profile folder with spaces, cmd metacharacters and non-ASCII letters ----------

GIT_BASH = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"


@on_windows
def test_everything_works_from_a_profile_folder_like_ivan_and_co(tmp_path, source_zip, stub):
    """cmd.exe reads .cmd files in the console's code page, not UTF-8, and expands % in them; Claude Code may run
    the statusline through cmd, PowerShell or Git Bash."""
    win = Win(tmp_path, source_zip, home="Иван Müller & 100%x")
    r = win.install()
    assert r.returncode == 0 and "session still open" in r.out, r.out
    assert win.cg("help").returncode == 0
    r = win.cg("on", "--url", stub.url, "--key", "sk-proxy-k", "--dashboard", stub.url)
    assert r.returncode == 0, r.out
    for f in (win.bin / "claude-gateway.cmd", win.bin / "gclaude.cmd"):
        f.read_bytes().decode("ascii")   # nothing a code page could garble
    r = win.run(["cmd.exe", "/d", "/c", "gclaude"], **fake_claude(win, tmp_path))
    assert r.returncode == 0 and claude_saw(tmp_path) == f"{win.gdir}|", r.out
    s = win.settings()
    env = {**s["env"], "CLAUDE_CONFIG_DIR": str(win.gdir)}
    line = s["statusLine"]["command"]
    stub.status_line = "maya \u00b7 daily $85/$100"
    shells = [["cmd.exe", "/d", "/s", "/c", f'"{line}"'], ["powershell.exe", "-NoProfile", "-Command", line]]
    if GIT_BASH.exists():
        shells.append([str(GIT_BASH), "-c", line])
    for argv in shells:
        r = win.run(argv if argv[0] != "cmd.exe" else " ".join(argv), stdin="{}", **env)
        assert r.returncode == 0 and "$85/$100 85%" in r.stdout, (argv[0], r.out)


@on_windows
def test_adding_to_path_keeps_its_variables(win):
    r"""The user's PATH is REG_EXPAND_SZ with entries like %USERPROFILE%\...\WindowsApps; rewriting it must not
    freeze them to today's values."""
    import winreg
    k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_ALL_ACCESS)
    try:
        before = winreg.QueryValueEx(k, "Path")
    except FileNotFoundError:
        before = None
    try:
        winreg.SetValueEx(k, "Path", 0, winreg.REG_EXPAND_SZ, r"%SystemRoot%\gw-test;C:\gw-plain")
        env = {k2: v for k2, v in win.env.items() if k2 != "CLAUDE_GATEWAY_BIN"}   # the default bin: PATH is ours to edit
        install = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                   f"& ([scriptblock]::Create((Get-Content -Raw -LiteralPath '{INSTALL}')))"]
        r = subprocess.run(install, capture_output=True, text=True, env=env, timeout=120)
        assert r.returncode == 0, r.stdout + r.stderr
        value, kind = winreg.QueryValueEx(k, "Path")
        assert kind == winreg.REG_EXPAND_SZ
        assert value == r"%SystemRoot%\gw-test;C:\gw-plain;" + str(win.bin)
        subprocess.run(install, capture_output=True, text=True, env=env, timeout=120)
        assert winreg.QueryValueEx(k, "Path")[0] == value   # not added twice
    finally:
        if before is None:
            winreg.DeleteValue(k, "Path")
        else:
            winreg.SetValueEx(k, "Path", 0, before[1], before[0])
        winreg.CloseKey(k)


# ---------- the dashboard's one-liner, end to end ----------

@on_windows
def test_the_dashboards_one_liner_installs_and_authorizes(win, stub, source_zip):
    """`irm <dashboard>/install.ps1 | iex` in the user's own PowerShell, as the dashboard serves it: install.ps1, which
    hands `on --url … --dashboard …` to claude-gateway in a child PowerShell, then gclaude."""
    c = Config()
    c.listener.public_url = c.listener.dashboard_url = stub.url
    stub.files = {"/install.ps1": install_ps1(c).encode(), "/client/install.ps1": INSTALL.read_bytes(),
                  "/client/claude-gateway.zip": source_zip.read_bytes()}   # the gateway serves the client itself
    stub.tokens = [(400, {"error": "authorization_pending"}), (200, {"key": "sk-proxy-new", "user": "ana"})]
    r = win.ps(f"irm {stub.url}/install.ps1 | iex; Write-Output 'session still open'")
    assert "session still open" in r.out and "claude-gateway is installed" in r.out, r.out
    assert "Authorized as ana" in r.out and "gclaude now runs Claude Code" in r.out, r.out
    c = win.client()
    assert (c["url"], c["key"], c["dashboard"]) == (stub.url, "sk-proxy-new", stub.url)
    assert win.settings()["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-proxy-new"
    assert (win.bin / "gclaude.cmd").is_file()


# ---------- authorizing: the paths the macOS/Linux tests cover too ----------

def opener(tmp_path):
    """A stand-in browser that records the link it was asked to open."""
    log = tmp_path / "opened.txt"
    (tmp_path / "opener.cmd").write_text(f'@echo %~1> "{log}"\r\n')
    return str(tmp_path / "opener.cmd"), log


@on_windows
def test_slow_down_and_a_gateway_restart_while_waiting_are_not_fatal(installed, stub, tmp_path):
    win = installed
    stub.tokens = [(400, {"error": "slow_down"}), (503, {}), (502, {}), (429, {}),
                   (200, {"key": "sk-proxy-new", "user": "ana"})]
    path, log = opener(tmp_path)
    r = win.cg("on", "--url", stub.url, "--dashboard", stub.url, CLAUDE_GATEWAY_OPEN=path)
    assert r.returncode == 0 and "Authorized as ana" in r.out, r.out
    assert win.client()["key"] == "sk-proxy-new"
    for _ in range(50):   # Start-Process doesn't wait for the browser
        if log.exists():
            break
        time.sleep(0.1)
    assert log.read_text().strip() == f"{stub.url}/dashboard#authorize/{CODE}"


@on_windows
def test_over_ssh_it_only_prints_the_link(installed, stub):
    stub.tokens = [(200, {"key": "sk-proxy-new", "user": "ana"})]
    r = installed.cg("on", "--url", stub.url, "--dashboard", stub.url, CLAUDE_GATEWAY_OPEN=None,
                     SSH_CONNECTION="10.0.0.1 5000 10.0.0.2 22")
    assert r.returncode == 0, r.out
    assert f"{stub.url}/dashboard#authorize/{CODE}" in r.out and "open in your browser" not in r.out


@on_windows
def test_an_unreachable_or_wrong_dashboard_says_so(installed, stub):
    win = installed
    r = win.cg("on", "--url", "http://127.0.0.1:9", "--dashboard", "http://127.0.0.1:9")
    assert r.returncode != 0 and "Can't reach the dashboard at http://127.0.0.1:9" in r.out, r.out
    r = win.cg("on", "--url", stub.url, "--dashboard", f"{stub.url}/nope")
    assert r.returncode != 0 and "Give it with --dashboard" in r.out, r.out
    r = win.cg("on", "--url", "https://claude.invalid")   # the dashboard follows the gateway's naming
    assert r.returncode != 0 and "https://dash.invalid" in r.out, r.out
    assert not (win.config / "client.json").exists()


@on_windows
def test_login_authorizes_again_and_a_key_alone_keeps_the_saved_gateway(installed, stub):
    win = installed
    stub.tokens = [(200, {"key": "sk-proxy-one", "user": "ana"})]
    assert win.cg("on", "--url", stub.url, "--dashboard", stub.url).returncode == 0
    stub.requests.clear()
    stub.tokens = [(200, {"key": "sk-proxy-two", "user": "ana"})]
    r = win.cg("on", "--login")
    assert r.returncode == 0 and "/api/device/start" in stub.paths(), r.out
    assert win.client()["key"] == "sk-proxy-two" and win.settings()["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-proxy-two"
    stub.requests.clear()
    r = win.cg("on", "--key", "sk-proxy-three")
    assert r.returncode == 0 and "/api/device/start" not in stub.paths(), r.out
    c = win.client()
    assert (c["url"], c["key"], c["dashboard"]) == (stub.url, "sk-proxy-three", stub.url)


# ---------- gclaude-forward.ps1, the per-session forwarder, against fake upstreams ----------
# Windows PowerShell 5.1 on Windows; elsewhere pwsh where it is installed, so its logic is checked off Windows too (the
# launcher that starts it, gclaude.cmd, runs only on Windows).

from tests.test_gclaude_forward import PROXY_VARS, SMALL_STALL, ConnectProxy, Upstream   # noqa: E402  (the Python forwarder's)

FORWARD = WINDOWS / "gclaude-forward.ps1"
FWD_SHELL = "powershell.exe" if sys.platform == "win32" else shutil.which("pwsh")
on_powershell = pytest.mark.skipif(not FWD_SHELL, reason="no PowerShell here")
FWD_SHORT = ["-ConnectTimeout", "1", "-StallTimeout", "1"]   # the real ones are 5 s: too slow for tests


@pytest.fixture
def ups(monkeypatch):
    for name in PROXY_VARS:   # the forwarder honours them; each test sets its own
        monkeypatch.delenv(name, raising=False)
    made, procs = [], []

    def make(*a, **kw):
        u = Upstream(*a, **kw)
        made.append(u)
        return u
    make.procs = procs
    yield make
    for p in procs:
        if p.poll() is None:
            p.kill()
        p.wait()
    for u in made:
        u.close()


def fwd_command(primary, secondary, port_file, start="primary", probe_interval=30, extra=()):
    return [FWD_SHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(FORWARD),
            "-Primary", primary if isinstance(primary, str) else primary.url,
            "-Secondary", secondary if isinstance(secondary, str) else secondary.url,
            "-Start", start, "-PortFile", str(port_file), "-ProbeInterval", str(probe_interval), *FWD_SHORT, *extra]


def wait_port(proc, pf, timeout=20):
    deadline = time.time() + timeout
    while not pf.exists():
        if proc.poll() is not None or time.time() > deadline:
            raise AssertionError("forwarder did not start: " + (proc.stderr.read().decode(errors="replace") if proc.stderr else ""))
        time.sleep(0.05)
    return int(pf.read_text().strip())


def start_ps_forwarder(ups, tmp_path, primary, secondary, **kw):
    pf = tmp_path / f"port-{time.time_ns()}"
    proc = subprocess.Popen(fwd_command(primary, secondary, pf, **kw), stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    ups.procs.append(proc)
    return proc, wait_port(proc, pf), pf


def fcall(port, method="GET", path="/v1/models", body=None, headers=None, timeout=20):
    """As Claude Code reaches it: http://localhost:<port> (the listener answers that name)."""
    import http.client
    c = http.client.HTTPConnection("localhost", port, timeout=timeout)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data, r


@on_powershell
def test_forward_ps1_passes_a_request_to_the_primary_byte_for_byte(ups, tmp_path):
    import hashlib
    a, b = ups("primary"), ups("secondary")
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    body = os.urandom(2 * 1024 * 1024)
    status, data, resp = fcall(port, "POST", "/v1/messages?beta=true", body, {"x-api-key": "sk-secret", "anthropic-version": "2023-06-01"})
    assert (status, data) == (200, b"from primary")
    assert resp.getheader("Content-Type") == "text/plain"
    [(method, path, sha, headers)] = a.requests
    assert (method, path, sha) == ("POST", "/v1/messages?beta=true", hashlib.sha256(body).hexdigest())
    assert headers["x-api-key"] == "sk-secret" and headers["anthropic-version"] == "2023-06-01"
    assert headers["host"] == a.netloc and headers["content-length"] == str(len(body))
    assert b.requests == []


@on_powershell
def test_forward_ps1_fails_over_when_the_primary_refuses_and_stays_there(ups, tmp_path):
    a, b = ups("primary", refuse=True), ups("secondary")
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    assert fcall(port, "POST", "/v1/messages", b"x")[:2] == (200, b"from secondary")
    revived = ups("primary-back", port=a.port)   # the primary comes back: not tried until a probe passes
    assert fcall(port, "POST", "/v1/messages", b"y")[:2] == (200, b"from secondary")
    assert len(b.requests) == 2 and revived.requests == []


@on_powershell
@pytest.mark.parametrize("status,server", [(521, None), (522, None), (523, None), (530, None), (502, "cloudflare")])
def test_forward_ps1_fails_over_on_cloudflare_origin_errors(ups, tmp_path, status, server):
    import hashlib
    a, b = ups("primary"), ups("secondary")
    a.status, a.server_header = status, server
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    assert fcall(port, "POST", "/v1/messages", b"hello")[:2] == (200, b"from secondary")
    assert b.requests[0][2] == hashlib.sha256(b"hello").hexdigest()   # replayed with its body
    assert fcall(port)[:2] == (200, b"from secondary") and a.paths() == [("POST", "/v1/messages")]


@on_powershell
def test_forward_ps1_does_not_replay_a_gateway_502(ups, tmp_path):
    a, b = ups("primary"), ups("secondary")
    a.status = 502
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    assert fcall(port, "POST", "/v1/messages", b"hello")[:2] == (502, b"from primary")
    assert b.requests == []


@on_powershell
def test_forward_ps1_fails_over_when_the_upload_stalls(ups, tmp_path):
    a, b = ups("primary", stall_upload=True), ups("secondary")
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    t = time.time()
    status, data, _ = fcall(port, "POST", "/v1/messages", os.urandom(32 * 1024 * 1024))
    assert (status, data) == (200, b"from secondary") and time.time() - t < 8
    assert len(a.requests) == 1


def drop_after_body_server():
    """Reads a request's headers and body, then closes without a status line: the gateway may have run it."""
    import socket as so
    srv = so.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)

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
            c.close()
    threading.Thread(target=serve, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.getsockname()[1]


@on_powershell
def test_forward_ps1_does_not_replay_once_the_body_was_sent(ups, tmp_path):
    srv, url = drop_after_body_server()
    b = ups("secondary")
    try:
        _, port, _ = start_ps_forwarder(ups, tmp_path, url, b)
        status, data, _ = fcall(port, "POST", "/v1/messages", b"{}")
        assert status == 502 and json.loads(data)["error"]["message"] == "gclaude: %s closed the connection" % url[7:]
        assert b.requests == []
        assert fcall(port, "POST", "/v1/messages", b"{}")[:2] == (200, b"from secondary")   # the retry: the other one
    finally:
        srv.close()


@on_powershell
def test_forward_ps1_returns_to_the_primary_after_the_probe_passes(ups, tmp_path):
    a, b = ups("primary"), ups("secondary")
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b, start="secondary", probe_interval=1)
    assert fcall(port)[:2] == (200, b"from secondary") and a.requests == []
    deadline = time.time() + 5
    while ("POST", "/health") not in a.paths() and time.time() < deadline:
        time.sleep(0.1)
    assert ("POST", "/health") in a.paths() and 65536 in a.upload_sizes
    time.sleep(0.3)
    assert fcall(port)[:2] == (200, b"from primary")


@on_powershell
def test_forward_ps1_does_not_return_while_the_probe_fails(ups, tmp_path):
    a, b = ups("primary"), ups("secondary")
    a.status = 521
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b, start="secondary", probe_interval=1)
    deadline = time.time() + 8   # its runspaces start slowly on a busy machine
    while ("POST", "/health") not in a.paths() and time.time() < deadline:
        time.sleep(0.1)
    assert ("POST", "/health") in a.paths()
    assert fcall(port)[:2] == (200, b"from secondary")


@on_powershell
def test_forward_ps1_streams_chunks_as_they_arrive(ups, tmp_path):
    import http.client
    a, b = ups("primary"), ups("secondary")
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    fcall(port)   # warm: the first request on a fresh PowerShell compiles the handler (slow on a busy machine)
    a.chunks, a.chunk_delay = [b"data: one\n\n", b"data: two\n\n"], 1.0
    c = http.client.HTTPConnection("localhost", port, timeout=10)
    t = time.time()
    c.request("POST", "/v1/messages", body=b"{}")
    r = c.getresponse()
    first = r.read1(65536)
    assert first == b"data: one\n\n" and time.time() - t < 0.8
    assert r.getheader("Transfer-Encoding") == "chunked" and r.getheader("Content-Type") == "text/event-stream"
    assert r.read() == b"data: two\n\n" and time.time() - t >= 1.0


@on_powershell
def test_forward_ps1_serves_concurrent_requests(ups, tmp_path):
    a, b = ups("primary"), ups("secondary")
    a.delay = 1.0
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    fcall(port)   # warm: the first request on a fresh PowerShell compiles the handler
    results = []
    threads = [threading.Thread(target=lambda: results.append(fcall(port, "POST", "/v1/messages", b"{}")[:2])) for _ in range(3)]
    t = time.time()
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert time.time() - t < 1.8
    assert results == [(200, b"from primary")] * 3


@on_powershell
def test_forward_ps1_both_down_gives_a_502_naming_both_hosts(ups, tmp_path):
    a, b = ups("primary", refuse=True), ups("secondary", refuse=True)
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    status, data, resp = fcall(port, "POST", "/v1/messages", b"{}")
    assert status == 502 and resp.getheader("Content-Type") == "application/json"
    assert json.loads(data) == {"type": "error", "error": {
        "type": "api_error", "message": "gclaude: neither %s nor %s answers" % (a.netloc, b.netloc)}}


@on_powershell
def test_forward_ps1_replies_504_when_no_headers_come_and_moves_the_next_request(ups, tmp_path):
    a, b = ups("primary"), ups("secondary")
    a.delay = 3
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b, extra=["-HeaderTimeout", "1"])
    status, data, _ = fcall(port, "POST", "/v1/messages", b"{}")
    assert status == 504 and json.loads(data)["error"]["message"] == "gclaude: %s sent no reply" % a.netloc
    assert b.requests == []   # not replayed: the gateway may be running it
    assert fcall(port, "POST", "/v1/messages", b"{}")[:2] == (200, b"from secondary")   # Claude Code's retry
    assert len(a.requests) == 1


@on_powershell
def test_forward_ps1_drops_the_client_connection_on_a_truncated_response(ups, tmp_path):
    import http.client
    a, b = ups("primary"), ups("secondary")
    a.truncate = True
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    c = http.client.HTTPConnection("localhost", port, timeout=5)   # keep-alive client: must still see the end
    c.request("POST", "/v1/messages", body=b"{}")
    r = c.getresponse()
    t = time.time()
    with pytest.raises((http.client.IncompleteRead, ConnectionError)):
        r.read()
    assert time.time() - t < 2 and b.requests == []
    assert fcall(port, "POST", "/v1/messages", b"{}")[:2] == (200, b"from secondary")   # the retry: the other one


@on_powershell
def test_forward_ps1_passes_on_a_reply_that_closes_the_upstream_connection(ups, tmp_path):
    a, b = ups("primary"), ups("secondary")
    a.close_after = True
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    assert fcall(port)[:2] == (200, b"from primary")


@on_powershell
def test_forward_ps1_reads_the_relay_from_gclaudes_settings_file_and_logs_only_the_switch(ups, tmp_path):
    a, b = ups("primary", refuse=True), ups("secondary")
    relay = tmp_path / "fallback-settings.json"
    relay.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": b.url}}))
    log = tmp_path / "fwd.log"
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, str(relay), extra=["-Log", str(log)])
    assert fcall(port, "POST", "/v1/messages", b"secret-body", {"x-api-key": "sk-secret"})[:2] == (200, b"from secondary")
    assert log.read_text().splitlines() == ["gclaude-forward: now using %s" % b.netloc]


@on_powershell
def test_forward_ps1_listens_on_loopback_only(ups, tmp_path):
    from tests.test_gclaude_forward import local_non_loopback_address
    import socket as so
    a, b = ups("primary"), ups("secondary")
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    addr = local_non_loopback_address()
    if addr is None:
        pytest.skip("no non-loopback local address")
    try:   # refused, or (http.sys, which takes the port on every address) dropped unanswered
        s = so.create_connection((addr, port), timeout=3)
    except OSError:
        got = b""
    else:
        s.sendall(b"GET /v1/models HTTP/1.1\r\nHost: localhost:%d\r\n\r\n" % port)
        try:
            got = s.recv(100)
        except OSError:
            got = b""
        s.close()
    assert b" 200 " not in got and a.requests == [], got
    assert fcall(port)[:2] == (200, b"from primary")


def refused(port):
    import socket as so
    try:
        so.create_connection(("localhost", port), timeout=1).close()
        return False
    except OSError:
        return True


@on_powershell
def test_forward_ps1_exits_when_its_parent_is_gone(ups, tmp_path):
    """Its parent is the cmd.exe running gclaude.cmd; here a cmd.exe or sh that waits for it, as that one would."""
    a, b = ups("primary"), ups("secondary")
    pf = tmp_path / "port"
    cmd = fwd_command(a, b, pf)
    wrapper = ["cmd.exe", "/d", "/c", subprocess.list2cmdline(cmd)] if sys.platform == "win32" else ["sh", "-c", '"$@"; :', "sh", *cmd]
    parent = subprocess.Popen(wrapper, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ups.procs.append(parent)
    port = wait_port(parent, pf)
    time.sleep(1)
    assert fcall(port)[:2] == (200, b"from primary")
    parent.kill()
    parent.wait()
    t = time.time()
    while not refused(port) and time.time() - t < 6:
        time.sleep(0.1)
    assert refused(port), "still listening %.1f s after its parent went" % (time.time() - t)
    assert not pf.exists()


@on_powershell
def test_forward_ps1_exits_when_its_port_file_is_removed(ups, tmp_path):
    """gclaude.cmd removes the port file when the session ends: the forwarder ends then, even where its parent goes on
    (gclaude typed in a cmd window runs in that window's own cmd.exe)."""
    a, b = ups("primary"), ups("secondary")
    proc, port, pf = start_ps_forwarder(ups, tmp_path, a, b)
    assert fcall(port)[:2] == (200, b"from primary")
    pf.unlink()
    proc.wait(timeout=6)
    assert refused(port)


@on_powershell
def test_forward_ps1_exits_when_its_lease_is_removed(ups, tmp_path):
    a, b = ups("primary"), ups("secondary")
    lease = tmp_path / "port.lease"
    lease.write_text("")
    proc, port, pf = start_ps_forwarder(ups, tmp_path, a, b, extra=["-Lease", str(lease)])
    assert fcall(port)[:2] == (200, b"from primary")
    lease.unlink()
    proc.wait(timeout=6)
    assert refused(port) and not pf.exists()


@on_powershell
def test_forward_ps1_that_starts_after_gclaude_gave_up_exits_without_a_port(ups, tmp_path):
    """gclaude.cmd stops waiting and removes the lease; a forwarder only then ready must not live on unused (its
    parent, a cmd window's own cmd.exe, may go on for days)."""
    a, b = ups("primary"), ups("secondary")
    pf = tmp_path / "port"
    proc = subprocess.Popen(fwd_command(a, b, pf, extra=["-Lease", str(tmp_path / "gone.lease")]),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ups.procs.append(proc)
    assert proc.wait(timeout=20) == 0
    assert not pf.exists() and not (tmp_path / "port.tmp").exists()


@on_powershell
@pytest.mark.skipif(sys.platform.startswith("linux"), reason="pwsh on Linux has no way to read the send queue")
def test_forward_ps1_fails_over_when_a_small_upload_stalls(ups, tmp_path):
    """A body that fits in the kernel's send buffer is written at once: the forwarder waits for the peer to
    acknowledge it (SIO_TCP_INFO on Windows, SO_NWRITE on macOS) and replays when that stops."""
    a, b = ups("primary", stall_upload=True), ups("secondary")
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b, extra=["-HeaderTimeout", "10"])
    t = time.time()
    status, data, _ = fcall(port, "POST", "/v1/messages", os.urandom(SMALL_STALL))
    assert (status, data) == (200, b"from secondary") and time.time() - t < 5
    assert len(a.requests) == 1


@on_powershell
def test_forward_ps1_a_client_that_goes_away_mid_stream_does_not_move_the_next_request(ups, tmp_path):
    import http.client
    import socket as so
    a, b = ups("primary"), ups("secondary")
    a.chunks, a.chunk_delay = [b"data: %d\n\n" % i for i in range(4)], 0.5
    _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
    c = http.client.HTTPConnection("localhost", port, timeout=10)
    c.request("POST", "/v1/messages", body=b"{}")
    assert c.getresponse().read1(65536) == b"data: 0\n\n"
    c.sock.shutdown(so.SHUT_RDWR)
    c.close()
    time.sleep(2.2)   # the forwarder has tried to pass on the rest by now
    a.chunks = None
    assert fcall(port, "POST", "/v1/messages", b"{}")[:2] == (200, b"from primary")
    assert b.requests == []


@on_powershell
def test_forward_ps1_goes_through_the_proxy_claude_code_would_use(ups, tmp_path, monkeypatch):
    """https_proxy/HTTPS_PROXY (user:password@ too), else http_proxy/HTTP_PROXY, through a CONNECT tunnel; the
    probe too; NO_PROXY's hosts direct."""
    a, b = ups("primary"), ups("secondary")
    proxy = ConnectProxy()
    try:
        monkeypatch.setenv("HTTPS_PROXY", "http://me:p%%40ss@127.0.0.1:%d" % proxy.port)
        _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
        assert fcall(port, "POST", "/v1/messages", b"hello", {"x-api-key": "sk-secret"})[:2] == (200, b"from primary")
        assert proxy.connects == [a.netloc] and proxy.auth == ["Basic bWU6cEBzcw=="]   # me:p@ss
        assert a.requests[0][3]["x-api-key"] == "sk-secret" and "proxy-authorization" not in a.requests[0][3]
        monkeypatch.delenv("HTTPS_PROXY")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:%d" % proxy.port)   # as Claude Code falls back to it
        _, port, _ = start_ps_forwarder(ups, tmp_path, a, b, start="secondary", probe_interval=1)
        deadline = time.time() + 5
        while ("POST", "/health") not in a.paths() and time.time() < deadline:
            time.sleep(0.1)
        assert proxy.connects[1:] == [a.netloc] and proxy.auth[1:] == [None]   # the probe, through it
        monkeypatch.setenv("NO_PROXY", "example.com, 127.0.0.1")
        _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
        assert fcall(port)[:2] == (200, b"from primary") and len(proxy.connects) == 2
    finally:
        proxy.close()


@on_powershell
def test_forward_ps1_counts_a_refused_connect_as_a_connect_failure(ups, tmp_path, monkeypatch):
    a, b = ups("primary"), ups("secondary")
    proxy = ConnectProxy(refuse={a.port})
    try:
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:%d" % proxy.port)
        _, port, _ = start_ps_forwarder(ups, tmp_path, a, b)
        assert fcall(port, "POST", "/v1/messages", b"x")[:2] == (200, b"from secondary")
        assert proxy.connects == [a.netloc, b.netloc] and a.requests == []
    finally:
        proxy.close()


@on_powershell
def test_forward_ps1_starts_on_the_relay_when_gclaude_leaves_a_secondary_file(ups, tmp_path):
    """gclaude.cmd starts it before its /health check, so PowerShell's slow start overlaps the check; when the check
    fails it leaves PORTFILE.secondary, which the forwarder reads before its first request (not a switch: no log)."""
    a, b = ups("primary"), ups("secondary")
    log = tmp_path / "fwd.log"
    _, port, pf = start_ps_forwarder(ups, tmp_path, a, b, extra=["-Log", str(log)])
    marker = Path(str(pf) + ".secondary")
    marker.write_text("")
    assert fcall(port)[:2] == (200, b"from secondary") and a.requests == []
    assert not marker.exists() and not log.exists()
    marker.write_text("")   # read once: a later one changes nothing
    assert fcall(port)[:2] == (200, b"from secondary")


@on_powershell
def test_forward_ps1_leaves_a_fail_file_when_it_cannot_start(ups, tmp_path):
    """gclaude.cmd stops waiting for the port at once rather than after 5 s."""
    a = ups("primary")
    pf = tmp_path / "port"
    proc = subprocess.Popen(fwd_command(a, str(tmp_path / "no-such-settings.json"), pf),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ups.procs.append(proc)
    assert proc.wait(timeout=20) != 0
    assert Path(str(pf) + ".fail").exists() and not pf.exists()
