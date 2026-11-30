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
sudo cp -p \$CFG \$CFG.bak-before-claude
sudo python3 - <<PY
p = "\$CFG"
s = open(p).read()
old = "  - service: http_status:404"
assert s.count(old) == 1, "catch-all rule not found"
new = ""
for host, port in (("claude", 18480), ("dash", 18481), ("bot", 18482)):   # only the ones not there yet
    if "hostname: %s.$DOMAIN\n" % host not in s:
        new += "  - hostname: %s.$DOMAIN\n    service: http://127.0.0.1:%d\n" % (host, port)
if new:
    open(p, "w").write(s.replace(old, new + old))
print("added:" if new else "already configured", new.count("hostname"), "hostnames")
PY
sudo cloudflared tunnel --config \$CFG ingress validate | tail -1
UNIT=\$(systemctl list-units --type=service --all | grep -o "cloudflared[^ ]*\.service" | head -1)
sudo systemctl restart "\$UNIT"
sleep 5
systemctl is-active "\$UNIT"
REMOTE_SCRIPT
echo "Tunnel updated. DNS: proxied CNAMEs claude, dash and bot -> <tunnel-id>.cfargotunnel.com"
