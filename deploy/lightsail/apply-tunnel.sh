#!/usr/bin/env bash
# Add the gateway's three hostnames to the box's existing cloudflared tunnel and restart it.
# Run from the repo root:  deploy/lightsail/apply-tunnel.sh ec2-user@<server-ip> rahkar.pro
# The tunnel's other hostnames drop for a few seconds during the restart.
set -euo pipefail
HOST=${1:?usage: $0 user@host domain}
DOMAIN=${2:?usage: $0 user@host domain}
ssh "$HOST" bash -s <<REMOTE_SCRIPT
set -euo pipefail
CFG=/etc/cloudflared/config.yml
RESULT=\$(sudo python3 - <<PY
import shutil, time
p = "\$CFG"
s = open(p).read()
old = "  - service: http_status:404"
assert s.count(old) == 1, "catch-all rule not found"
new = ""
for host, port in (("claude", 18480), ("dash", 18481), ("bot", 18482)):   # only the ones not there yet
    if "hostname: %s.$DOMAIN\n" % host not in s:
        new += "  - hostname: %s.$DOMAIN\n    service: http://127.0.0.1:%d\n" % (host, port)
if new:
    shutil.copy2(p, p + ".bak-" + time.strftime("%Y%m%d-%H%M%S"))   # a new name each time: earlier backups stay
    open(p, "w").write(s.replace(old, new + old))
n = new.count("hostname")
print("changed: added %d hostname%s" % (n, "" if n == 1 else "s") if new else "unchanged")
PY
)
echo "\$RESULT"
if [ "\$RESULT" = unchanged ]; then echo "already configured; nothing restarted"; exit 0; fi
sudo cloudflared tunnel --config \$CFG ingress validate | tail -1
UNIT=\$(systemctl list-units --type=service --all | grep -o "cloudflared[^ ]*\.service" | head -1)
sudo systemctl restart "\$UNIT"
sleep 5
systemctl is-active "\$UNIT"
REMOTE_SCRIPT
echo "Tunnel updated. DNS: proxied CNAMEs claude, dash and bot -> <tunnel-id>.cfargotunnel.com"
