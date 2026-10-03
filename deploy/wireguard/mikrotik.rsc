# RouterOS 7 - run line by line (replace UPPERCASE values). Router initiates the tunnel (works behind ISP NAT).
/interface wireguard add name=wg-radius listen-port=13231 mtu=1420
/interface wireguard print                       # copy public-key into the VPS wg0.conf [Peer]
/ip address add address=10.66.0.2/24 interface=wg-radius
/interface wireguard peers add interface=wg-radius public-key="VPS_PUBLIC_KEY" \
    endpoint-address=VPS_PUBLIC_IP endpoint-port=51820 allowed-address=10.66.0.1/32 persistent-keepalive=25s

# RADIUS client (source = tunnel address, server = VPS tunnel address)
/radius add service=hotspot address=10.66.0.1 secret="SAME_AS_RADIUS_SHARED_SECRET" \
    src-address=10.66.0.2 timeout=3s authentication-port=1812 accounting-port=1813
/radius incoming set accept=yes port=3799        # allow Disconnect-Request from the VPS

# Hotspot: use RADIUS, accounting, interim interval taken from the Access-Accept
/ip hotspot profile set [find name=HOTSPOT_PROFILE] use-radius=yes radius-accounting=yes \
    radius-interim-update=received login-by=http-pap nas-port-type=wireless-802.11
# Device limit is enforced by FreeRADIUS (Simultaneous-Use); the router must not impose its own.
/ip hotspot user profile set [find name=default] shared-users=unlimited

# Firewall: tunnel may only reach CoA on the router. Put these ABOVE your final "drop all" input rule.
/ip firewall filter
add chain=input action=accept in-interface=wg-radius protocol=udp dst-port=3799 src-address=10.66.0.1 \
    comment="RADIUS CoA/PoD from VPS" place-before=0
add chain=input action=accept in-interface=wg-radius protocol=icmp comment="tunnel ping" place-before=1
add chain=input action=drop in-interface=wg-radius comment="drop everything else from tunnel" place-before=2
# Hotspot walled garden: let unauthenticated clients reach your Django portal/payment pages
/ip hotspot walled-garden add dst-host=YOUR_PORTAL_DOMAIN comment="portal"
