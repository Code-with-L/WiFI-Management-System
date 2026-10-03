#!/usr/bin/env bash
# Run as root on the VPS. PUBLIC_IF = your internet-facing interface (ip route get 1.1.1.1).
set -euo pipefail
PUBLIC_IF="${PUBLIC_IF:?set PUBLIC_IF, e.g. eth0}"

# 1) Only WireGuard is reachable from the internet (add your SSH/HTTP(S) rules as usual).
ufw allow 51820/udp

# 2) Belt and braces: even if a port were published on 0.0.0.0 by mistake, drop RADIUS from the internet.
#    DOCKER-USER is evaluated before Docker's own rules, so ufw alone is NOT enough for published ports.
iptables -I DOCKER-USER -i "$PUBLIC_IF" -p udp -m multiport --dports 1812,1813,3799 -j DROP
ufw deny in on "$PUBLIC_IF" to any port 1812,1813,3799 proto udp || true

# 3) Docker must start after the tunnel exists (ports are bound to 10.66.0.1):
mkdir -p /etc/systemd/system/docker.service.d
cat > /etc/systemd/system/docker.service.d/wg.conf <<'UNIT'
[Unit]
After=wg-quick@wg0.service
Requires=wg-quick@wg0.service
UNIT
systemctl daemon-reload
systemctl enable --now wg-quick@wg0
apt-get install -y iptables-persistent >/dev/null 2>&1 || true && netfilter-persistent save || true
