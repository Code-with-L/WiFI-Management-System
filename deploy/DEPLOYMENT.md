# Production Deployment Guide: Django Wi-Fi Billing

Two targets, one guide. **[PATH A]** on-site mini PC + Cloudflare Tunnel. **[PATH B]** cloud VPS + Nginx + WireGuard. Sections without a label apply to both.

> **This is a corrected copy.** Every command, variable name and file path here was
> checked against the repository rather than guessed. The list of what changed
> and why is at the very end. The original draft's assumptions — that variable
> names were "typical" guesses and that the wizard command had to be looked up —
> turned out to be the main source of error, and the fixes are load-bearing.

## How to read this

- `CAPS` = placeholder you must replace. Never paste real secrets into chat, tickets or screenshots.
- Commands starting with `sudo` need root. Commands without it run as your normal user.
- **WARNING** blocks come before anything that can lock you out or lose data.
- Commands are written to be re-runnable (idempotent) where practical.

### Assumptions (check each one)

1. Ubuntu Server 24.04 LTS (Debian 12 differences are noted). Router is MikroTik RouterOS 7.
2. Repo layout, verified: `docker-compose.yml` and `scripts/setup.py` at the root; `deploy/` holds `backup.sh`, `restore_drill.sh`, the FreeRADIUS overlay and the deployment overrides; `.env.example` lists every supported variable with its default; `SELF_HOSTING.md` is the short checklist.
3. Safaricom Daraja (STK Push). Anything about Safaricom's rules can change; confirm on the Daraja portal.
4. Cloudflare dashboard menus change often. If a menu name differs, search Cloudflare docs for "Cloudflare Tunnel remotely-managed".

---

## 0. Decision table

|  | **[A] On-site PC + Cloudflare Tunnel** | **[B] Cloud VPS + WireGuard** |
| --- | --- | --- |
| Monthly cost | ~KES 0 (electricity ~KES 300-600 + domain) | ~USD 6-15 (about KES 800-2,000) + domain |
| Reliability | Depends on site power and the site's internet | Datacentre power/network; only the tunnel to the site can fail |
| Power-cut risk | **High** without UPS; server and router die together | Low for server; router still needs its own UPS |
| Internet-down at site | Customers cannot pay *or* log in anyway; server is local so RADIUS keeps working for already-paid users | Router loses RADIUS and portal until the link returns |
| Difficulty | Medium (BIOS, UPS, LAN firewall) | Medium (Nginx, TLS, WireGuard) |
| Public IP needed | No | Yes (VPS has one) |
| Privacy | Cloudflare terminates TLS and can see traffic | You terminate TLS |
| Latency router to RADIUS | ~1 ms | 60-200 ms depending on region |
| Suits | One site, owner on-site, tight budget | Several sites later, or flaky site power/internet |

**Rule of thumb:** one site with stable power and a UPS, choose A. Unreliable power, or you want to add more sites, choose B.

---

## 1. Hardware / OS prep

### [PATH A] Choose and install the machine

- **Minimum:** x86-64 mini PC or laptop, 4 GB RAM (8 GB comfortable), 64 GB+ **SSD or NVMe**. Do **not** use an SD card or USB stick; PostgreSQL writes will kill it.
- **UPS:** a small line-interactive UPS (600-1000 VA) powering the **server, the MikroTik, and the 4G/ONT router together**. Powering only the server is pointless: if the router dies, nobody connects. Runtime estimate: `minutes ≈ (battery Wh × 0.7 ÷ total load W) × 60`. A 60 W load on a 12 V 7 Ah battery (84 Wh) gives roughly 50 minutes.
- **BIOS/UEFI:** set *Restore on AC Power Loss* / *After Power Failure* to **Power On**, enable *Wake on LAN* optionally, disable sleep/hibernate.
- **Ubuntu Server 24.04 install:** choose *Ubuntu Server (minimized not required)*, enable **OpenSSH server**, skip snaps, use the entire disk with ext4.

> **WARNING: do not enable full-disk encryption (LUKS) on Path A.** After every power cut the machine would sit at a passphrase prompt and your hotspot stays down. Protect data with encrypted offsite backups (section 9) and physical security instead.

**Connect the server to the router's admin/LAN port, NOT the hotspot bridge.** Hotspot customers must not be able to reach the server's SSH or RADIUS ports (section 3 and 8 enforce this).

Give the server a fixed address. **Preferred: DHCP reservation on the router** (no lockout risk). On the MikroTik:

```routeros
/ip dhcp-server lease add address=SERVER_LAN_IP mac-address=SERVER_MAC server=ADMIN_DHCP_SERVER_NAME comment="billing-server"
```

Alternative, static IP on the server (a typo here can cut you off, so keep a keyboard and monitor attached):

```bash
ip -br link   # find the interface name, e.g. enp1s0
sudo tee /etc/netplan/60-static.yaml >/dev/null <<'EOF'
network:
  version: 2
  ethernets:
    LAN_INTERFACE:
      dhcp4: false
      addresses: [SERVER_LAN_IP/24]
      routes:
        - to: default
          via ROUTER_LAN_IP
      nameservers:
        addresses: [1.1.1.1, 8.8.8.8]
EOF
sudo chmod 600 /etc/netplan/60-static.yaml
sudo netplan try    # auto-reverts in 120 s if you lose connectivity
```

### [PATH B] Choose a provider and region

- **Size:** 2 vCPU, 2-4 GB RAM, 40 GB+ SSD, Ubuntu 24.04. Enable provider backups/snapshots if cheap (they supplement, not replace, section 9).
- **Region:** the RADIUS login path crosses this link, so latency matters. Typical latency from Kenya: **Kenya/local datacentre or South Africa (Johannesburg, Cape Town) roughly 50-100 ms; Europe roughly 150-200 ms.** Check which providers offer Johannesburg/Cape Town or a Kenyan datacentre *today*, since availability and prices change. Test before buying: ask for a test IP or use the provider's looking-glass, then `ping -c 20 IP` / `mtr -rwc 50 IP` from the site.
- **Billing:** prefer a provider where you can pay by M-Pesa/card without surprise currency fees, and avoid providers that suspend for "port scanning" false positives.
- **Swap** (2 GB boxes benefit; idempotent):

```bash
if ! swapon --show | grep -q /swapfile; then
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
fi
```

---

## 2. First-login hardening (both paths)

> **WARNING: lockout risk.** Do these steps in order. **Keep your first SSH session open** and test every change from a **second** terminal before closing the first. Never change the SSH port; Ubuntu 24.04 uses socket activation and it adds a way to lock yourself out for no real gain.

**2.1 Create an admin user (as root or your install user).** You set a password because `sudo` will ask for it.

```bash
sudo adduser --disabled-password --gecos "" HOTSPOT_ADMIN
sudo passwd HOTSPOT_ADMIN
sudo usermod -aG sudo HOTSPOT_ADMIN
```

**2.2 SSH key only.** While your password login still works, install the key and *then* disable passwords.

```bash
sudo install -d -m 700 -o HOTSPOT_ADMIN -g HOTSPOT_ADMIN /home/HOTSPOT_ADMIN/.ssh
sudo -u HOTSPOT_ADMIN tee /home/HOTSPOT_ADMIN/.ssh/authorized_keys >/dev/null   # paste your public key
sudo chmod 600 /home/HOTSPOT_ADMIN/.ssh/authorized_keys
sudo chown -R HOTSPOT_ADMIN:HOTSPOT_ADMIN /home/HOTSPOT_ADMIN/.ssh
```

**2.3 SSH daemon, then verify from a second terminal before closing this one.**

```bash
sudo tee /etc/ssh/sshd_config.d/10-hardening.conf >/dev/null <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
MaxAuthTries 3
AllowUsers HOTSPOT_ADMIN
EOF
sudo sshd -t && sudo systemctl reload ssh
```

**2.4 Automatic security updates**, keeping a window for reboots:

```bash
sudo apt-get install -y unattended-upgrades
sudo dpkg-reconfigure -plow unattended-upgrades   # "Yes, automatically download and install"
sudo tee /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
EOF
```

**2.5 Fail2ban** (optional but cheap):

```bash
sudo apt-get install -y fail2ban
sudo tee /etc/fail2ban/jail.local >/dev/null <<'EOF'
[sshd]
enabled = true
maxretry = 5
findtime = 10m
bantime = 1h
EOF
sudo systemctl enable --now fail2ban
```

---

## 3. Firewall

### Why `ufw` alone is not enough

Docker writes its own rules into the `DOCKER-USER` chain and they sit **in front of** `ufw`'s `INPUT` chain. A published container port is therefore reachable even when `ufw` denies it. Anything published must be allowed in `DOCKER-USER` explicitly, and everything else there must be dropped.

### 3.1 ufw

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp comment 'ssh'
sudo ufw allow 80/tcp  comment 'http (acme + redirect)'
sudo ufw allow 443/tcp comment 'https'
sudo ufw allow from HOTSPOT_SUBNET to any port 1812 proto udp comment 'radius auth from hotspot clients'
sudo ufw allow from HOTSPOT_SUBNET to any port 1813 proto udp comment 'radius acct from hotspot clients'
sudo ufw enable
sudo ufw status verbose
```

> **PATH B only:** the router reaches RADIUS over the tunnel, so also
> `sudo ufw allow in on wg0 to any port 1812 proto udp` and the same for 1813.

### 3.2 DOCKER-USER allowlist (both paths)

```bash
sudo iptables -N DOCKER-USER 2>/dev/null || true
sudo iptables -F DOCKER-USER
# Allow established
sudo iptables -A DOCKER-USER -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
# Loopback
sudo iptables -A DOCKER-USER -o lo -j RETURN
# SSH, HTTP, HTTPS
sudo iptables -A DOCKER-USER -p tcp --dport 22 -j RETURN
sudo iptables -A DOCKER-USER -p tcp --dport 80 -j RETURN
sudo iptables -A DOCKER-USER -p tcp --dport 443 -j RETURN
# ---- [PATH A] keep these two lines, delete the [PATH B] ones ----
sudo iptables -A DOCKER-USER -i HOTSPOT_BRIDGE -p udp --dport 1812 -j RETURN
sudo iptables -A DOCKER-USER -i HOTSPOT_BRIDGE -p udp --dport 1813 -j RETURN
# ---- [PATH B] keep these two lines, delete the [PATH A] ones ----
sudo iptables -A DOCKER-USER -i wg0 -s 10.66.0.2 -p udp -m conntrack --ctorigdstport 1812 -j RETURN
sudo iptables -A DOCKER-USER -i wg0 -s 10.66.0.2 -p udp -m conntrack --ctorigdstport 1813 -j RETURN
# everything else arriving from outside to a published port: drop
sudo iptables -A DOCKER-USER -j DROP
sudo netfilter-persistent save
```

Persist with `sudo apt-get install -y iptables-persistent` on first run.

### 3.3 Prove nothing sensitive is reachable

Run after sections 5-7, from a **different network** (your phone's hotspot, or another VPS):

```bash
# TCP
for p in 22 80 443 5432 6379 8000; do
  printf '%-6s ' "$p"
  nc -zvw3 SERVER_PUBLIC_IP "$p" 2>&1 | tail -1
done
# UDP: "open|filtered" or "filtered" is fine; "open" is not
nmap -sU -p 1812,1813 SERVER_PUBLIC_IP
```

Expected: only 22, 80, 443 open. From the admin LAN, 5432/6379/8000 closed or filtered. From a hotspot client, everything filtered.

And on the server itself:

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.radius.yml \
  -f deploy/docker-compose.radius-override.yml -f docker-compose.override.yml ps
```

- 8000 must show `127.0.0.1:8000`. **5432/6379 must not appear at all.**
- 1812/1813 must show only `RADIUS_BIND_IP` or the `wg0` address.

---

## 4. Docker and Compose

```bash
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker HOTSPOT_ADMIN     # log out and back in for this to take effect
docker run --rm hello-world
docker compose version                     # v2 required: the overrides below use !override
```

> **WARNING: anyone in the `docker` group is root.** On a single-admin machine
> that is acceptable; do not add untrusted users.

---

## 5. Get the code and run the setup wizard

**5.1 Read-only deploy key** (one key per machine; the server can pull but never push):

```bash
mkdir -p ~/.ssh && chmod 700 ~/.ssh
[ -f ~/.ssh/hotspot_deploy ] || ssh-keygen -t ed25519 -N "" -C "hotspot-deploy-SERVERNAME" -f ~/.ssh/hotspot_deploy
cat ~/.ssh/hotspot_deploy.pub     # copy THIS (public) line
```

On GitHub: repo, then **Settings, Deploy keys, Add deploy key**, paste it, leave **"Allow write access" unticked**.

```bash
grep -q "Host github-hotspot" ~/.ssh/config 2>/dev/null || cat >> ~/.ssh/config <<'EOF'
Host github-hotspot
  HostName github.com
  User git
  IdentityFile ~/.ssh/hotspot_deploy
  IdentitiesOnly yes
EOF
chmod 600 ~/.ssh/config
ssh -T git@github-hotspot          # "Hi OWNER/REPO! You've successfully authenticated"
sudo install -d -o HOTSPOT_ADMIN -g HOTSPOT_ADMIN /opt/hotspot
[ -d /opt/hotspot/.git ] || sudo -u HOTSPOT_ADMIN git clone git@github-hotspot:GITHUB_OWNER/REPO_NAME.git /opt/hotspot
cd /opt/hotspot && git log -1 --oneline
```

**5.2 Network overrides BEFORE the first start.**

Two files ship with the repo, both verified against `docker compose config`:

```bash
cd /opt/hotspot
cp deploy/docker-compose.override.example.yml         docker-compose.override.yml
cp deploy/docker-compose.radius-override.example.yml  docker-compose.radius-override.yml
$EDITOR docker-compose.override.yml          # usually no change: the subnet is already pinned
$EDITOR docker-compose.radius-override.yml   # set RADIUS_BIND_IP below
```

`docker-compose.override.yml` pins the Compose network to `172.29.0.0/24` with gateway `172.29.0.1`, keeps gunicorn on `127.0.0.1`, and states that Postgres and Redis publish nothing. The gateway address matters in section 6.0.

> **Why two files, and not one.** An earlier draft put the FreeRADIUS ports in the
> same override. Naming a `freeradius` service there makes the project
> *invalid* for anyone not running a router, because compose then demands an image
> or build context for a service nothing defines. Splitting them means a
> single-site install with no router can use the main override unchanged.

Add to `.env` (the wizard in 5.3 writes `.env`, so do this after, or before and let the wizard fill in the rest):

```bash
# PATH A: the server's LAN address.   PATH B: the wg0 address, e.g. 10.66.0.1
RADIUS_BIND_IP=10.66.0.1
# The router's address inside the tunnel. FreeRADIUS only accepts this client.
RADIUS_CLIENT_NET=10.66.0.2/32
```

`RADIUS_BIND_IP` has no default on purpose. Compose refuses to start without it
(`${RADIUS_BIND_IP:?...}`), because the fallback would be `0.0.0.0`, and RADIUS has
no TLS — publishing it on every interface hands the internet an authentication
target protected only by a cleartext secret.

Confirm the merge before you trust it:

```bash
cd /opt/hotspot
docker compose -f docker-compose.yml \
               -f deploy/docker-compose.radius.yml \
               -f deploy/docker-compose.radius-override.yml \
               -f docker-compose.override.yml config \
  | grep -nE 'published|host_ip|subnet|gateway'
```

You should see the subnet and gateway, gunicorn's host side as `127.0.0.1`, RADIUS
on `RADIUS_BIND_IP` only, and **no 5432 and no 6379 anywhere**.

The same check runs automatically:

```bash
bash deploy/tests/compose_deploy_test.sh     # 15 assertions, no root, no containers started
```

**5.3 Run the wizard.** The real command, and the real options:

```bash
cd /opt/hotspot
python3 scripts/setup.py                 # interactive: asks 8 questions
# or, unattended, from a file you edit:
cp scripts/business.example.json business.json
$EDITOR business.json                    # _comment/_... keys are comments; the rest must be real flags
python3 scripts/setup.py --yes --config business.json
```

Useful flags, all verified:

| Flag | Effect |
| --- | --- |
| `--yes` | do not prompt; take answers from flags or `--config` |
| `--config FILE` | JSON file of answers; `_*` keys are comments and ignored |
| `--no-start` | write `.env` and stop, before any container exists |
| `--dry-run` | print the plan and write nothing |
| `--domain`, `--business-name`, `--support-phone`, `--admin-username`, `--admin-email` | individual answers |
| `--admin-password` | blank generates one and shows it once |
| `--project` | Compose project name (default `hotspot`) |
| `--bind-host` | `127.0.0.1` (default) or `0.0.0.0` |

The wizard generates every secret, writes `.env` (mode 600), builds and starts the
stack, migrates, applies `deploy/postgres/radius_role.sql`, creates the manager
account and the Cashier group, seeds packages, runs `check --deploy`, and writes
the router login page to `router-hotspot/`.

```bash
ls -l .env                 # expect -rw------- (600), owned by the install user
```

**5.4 `.env` values that MUST differ from dev.** These are the real names, from
`.env.example`. The wizard generates all of them; verify rather than trust.

| Variable | Production value | How to generate |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | fresh, 50+ chars | wizard; or `python3 -c "import secrets;print(secrets.token_urlsafe(64))"` |
| `DJANGO_DEBUG` | `False` | n/a |
| `DJANGO_ALLOWED_HOSTS` | `PORTAL_DOMAIN` only | n/a |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | `https://PORTAL_DOMAIN` | n/a |
| `DJANGO_TRUSTED_PROXY_IPS` | see section 6.0 — **required**, or every request looks like the proxy | n/a |
| `DJANGO_CLIENT_IP_HEADER` | `cf_connecting_ip` [A] / `x_forwarded_for` [B] | n/a |
| `GUNICORN_BIND_HOST` | `127.0.0.1` | n/a |
| `POSTGRES_PASSWORD` | fresh | wizard |
| `REDIS_PASSWORD` | fresh | wizard |
| `RADIUS_DB_PASSWORD` | fresh, different from the above | wizard |
| `RADIUS_SHARED_SECRET` | 24+ random chars, identical on router and server | wizard |
| `RADIUS_CLIENT_NET` | the router's address in the tunnel, `10.66.0.2/32` [B] | n/a |
| `RADIUS_BIND_IP` | LAN address [A] / `10.66.0.1` [B] | n/a |
| `MPESA_SHORTCODE`, `MPESA_CONSUMER_KEY`, `MPESA_CONSUMER_SECRET`, `MPESA_PASSKEY` | **production** Daraja values, never sandbox | Daraja portal (section 11) |
| `MPESA_CALLBACK_BASE_URL` | `https://PORTAL_DOMAIN` — Daraja builds the callback from it | n/a |
| `MPESA_CALLBACK_SECRET` | 32+ chars, URL-safe; the callback path is `/api/pay/cb/<this>/` | wizard |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | yours | BotFather |
| `BACKUP_AGE_RECIPIENT` | from section 9 | `age-keygen` on another machine |
| `BACKUP_RCLONE_REMOTE` or `BACKUP_SSH_TARGET` | offsite destination | section 9 |

Two names the original draft got wrong, both of which fail silently:

- It is **`DJANGO_CSRF_TRUSTED_ORIGINS`**, not `CSRF_TRUSTED_ORIGINS`. The
  application's variable wins; the other is simply ignored, and you get
  "CSRF verification failed" on every POST with no clue why.
- It is **`RADIUS_DB_PASSWORD`** (not "the RADIUS DB role password"). `radius_role.sql`
  is run with `-v fr_pw=$RADIUS_DB_PASSWORD`, so if that name is wrong the grant
  fails and every hotspot login reports "permission denied for table radcheck".

**Do not skip `MPESA_CALLBACK_BASE_URL`.** Without it `callback_url()` raises and
payments cannot start, while the portal looks perfectly healthy.

Sanity check without printing secrets:

```bash
grep -nE '^(DJANGO_DEBUG|DJANGO_ALLOWED_HOSTS|GUNICORN_BIND_HOST|DJANGO_TRUSTED_PROXY_IPS|MPESA_ENV)=' .env
# DJANGO_DEBUG=False
# MPESA_ENV=sandbox  <- correct until section 11; not an error
```

> The original draft said `grep -ciE 'changeme|placeholder|example|sandbox|dev' .env`
> should return **0**. On a wizard-generated `.env` it returns **1**, matching
> `MPESA_ENV=sandbox`, which is exactly the state you are in before section 11.
> Chasing that match wastes an afternoon. Check the specific keys above instead.

---

## 6. Public HTTPS

### 6.0 Rate limiting needs the real client IP (both paths)

Gunicorn sits behind a proxy, so every request arrives from the proxy's address.
If `DJANGO_TRUSTED_PROXY_IPS` is wrong, rate limits either key on the proxy (one
customer's abuse blocks everyone) or trust a forged header (attackers bypass limits).

**This is the single most important setting pair on the page.** Every customer on
your hotspot reaches the portal through the site's single public address, so a
correctly resolved address still shows one IP for the whole shop. The application's
rate limits are sized for that (section 6.0.1); what this setting decides is
whether they see *the shop's* address or *the proxy's*.

How the stack sees the proxy: both `cloudflared` [A] and Nginx [B] run **on the
host** and connect to `127.0.0.1:8000`. Docker forwards that to the container,
where the source address appears as the **Compose network gateway**, not
`127.0.0.1`. Because section 5.2 pinned the subnet:

```bash
# in .env, both paths:
DJANGO_TRUSTED_PROXY_IPS=172.29.0.1          # or 172.29.0.0/24 — CIDR IS supported
```

Verified live on a real stack: a host process connecting to `127.0.0.1:8000` is
seen by the application as `172.29.0.1`, with and without a header.

Which header carries the real client — `DJANGO_CLIENT_IP_HEADER`:

- **[PATH A]** `cf_connecting_ip`. Cloudflare sets `CF-Connecting-IP` to the
  visitor, and it is safe to trust **only because** the only way to reach port 8000
  is through `cloudflared` on `127.0.0.1`. Set `DJANGO_CLIENT_IP_HEADER=cf_connecting_ip`.
- **[PATH B]** `x_forwarded_for`, with Nginx's standard `$proxy_add_x_forwarded_for`.

> The original draft told you to make Nginx **overwrite**
> `X-Forwarded-For` with `$remote_addr`, because appending "lets a client prefix a
> fake address". That was true of the old code, which read the **leftmost** entry.
> The application now walks the chain from the **right** and takes the first entry
> that is not a trusted proxy, so a client-supplied prefix is discarded. Appending
> is safe again, and better: it keeps the chain intact if you ever put a CDN in
> front of Nginx. The repo's own snippet
> (`deploy/cloud/nginx/hotspot-proxy-headers.conf`) already appends.

Fail-closed by design: with `DJANGO_TRUSTED_PROXY_IPS` empty, every header is
ignored and the socket peer is used; an unrecognised `DJANGO_CLIENT_IP_HEADER`
falls back to `remote_addr` rather than failing.

**Test it rather than assuming.** Turn the diagnostic on briefly:

```bash
# in .env
DJANGO_CLIENT_IP_DEBUG=True
docker compose up -d
curl -s https://PORTAL_DOMAIN/healthz | python3 -m json.tool
```

`client_ip` should show your phone's real address, and `peer` the gateway. Turn
`DJANGO_CLIENT_IP_DEBUG` **off** afterwards — it reports the connecting address
to anyone who can reach `/healthz`.

Then the behavioural check, which is the one that matters: from your phone on
mobile data, fail a voucher redeem on `/redeem/` until the limit triggers; then
confirm a different device on a different network is *not* blocked. If both are
blocked, the app is keying on the proxy address; fix `DJANGO_TRUSTED_PROXY_IPS`.

#### 6.0.1 How the rate limits are shaped, and why you must not "tune" them into a wall

Every hotspot has one public IP, so **every per-IP limit is a per-shop limit**.
The shipped defaults are sized for ~100 customers behind one address, and they are
only a backstop against a runaway script:

| Limit | Default | Role |
| --- | --- | --- |
| `PURCHASE_RATE_LIMIT_PER_IP` / `PAYMENT_RATE_LIMIT_PER_IP` | 200 / 60s | backstop |
| `LOGIN_MAX_ATTEMPTS_PER_IP`, `REDEEM_..._PER_IP`, `RECOVER_..._PER_IP` | 60 / 15 min | backstop |
| `PURCHASE_RATE_LIMIT_PER_PHONE`, `PAYMENT_RATE_LIMIT_PER_PHONE` | 3 / 120s | **the real control** |
| `LOGIN_MAX_ATTEMPTS`, `REDEEM_MAX_ATTEMPTS_PER_CODE` | 5 / 15 min | **the real control** |

The per-IP limit cannot simply be deleted: an attacker spraying 40 *different*
handset numbers from one address never touches a per-phone bucket, and only the
IP limit stops that from burning your Daraja quota and sending unsolicited STK
prompts to strangers.

### [PATH A] Cloudflare Tunnel

**What Cloudflare can see:** TLS terminates at Cloudflare's edge. Cloudflare can technically see request content (phone numbers entered on the portal, voucher codes, the payment callback body and its secret URL path). That is the cost of a free tunnel and no public IP. Mitigations: do not enable Logpush or custom logging, treat the callback secret as rotatable (section 11), and mention Cloudflare in your privacy notice (section 13). If that is unacceptable, choose Path B.

**A1. Domain.** Buy one domain from any registrar (a `.co.ke` works through KENIC-accredited registrars; `.com` is easier). Create a free Cloudflare account, **Add a site**, and change the registrar's nameservers to the two Cloudflare gives you. Wait until the site shows **Active**.

**A2. Create the tunnel.** Cloudflare dashboard: **Zero Trust, Networks, Tunnels, Create a tunnel, Cloudflared**. Name it `hotspot-SITENAME`. Choose **Debian**/Linux, and copy the **token** shown in the install command (treat it as a password).

**A3. Add the public hostname** in the tunnel's settings: hostname `PORTAL_DOMAIN`, **Service type HTTP**, **URL `127.0.0.1:8000`**. Cloudflare creates the proxied DNS record automatically. Never point it at a LAN address or at port 80/443.

**A4. Install cloudflared as a service:**

```bash
sudo mkdir -p --mode=0755 /usr/share/keyrings
curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null
echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' | sudo tee /etc/apt/sources.list.d/cloudflared.list
sudo apt-get update && sudo apt-get install -y cloudflared
# a leading space keeps the token out of shell history (if HISTCONTROL=ignorespace, the Ubuntu default)
 sudo cloudflared service install TUNNEL_TOKEN
sudo systemctl enable --now cloudflared
systemctl status cloudflared --no-pager
```

**A5. Hardening and behaviour on flaky 4G:**

- `cloudflared` opens several outbound connections and **reconnects automatically with back-off** after drops; the portal returns Cloudflare error 1033/502 while it is down and recovers by itself. No inbound ports are required.
- If your 4G carrier or router blocks UDP, force TCP/HTTP2:

```bash
sudo systemctl edit cloudflared    # add the two lines below, save
#   [Service]
#   Environment=TUNNEL_TRANSPORT_PROTOCOL=http2
sudo systemctl restart cloudflared
```

- Keep log level at the default **info** (never `debug`, which can print request details). `journalctl -u cloudflared` should show connection events, not request paths.
- Cloudflare dashboard, **SSL/TLS, Edge Certificates**: set **Always Use HTTPS = On**, **Minimum TLS = 1.2**, enable **HSTS** only after testing (this makes browsers refuse HTTP for a long time).
- Turn off features that rewrite pages (Rocket Loader, Auto Minify) and do not cache `/api/*`.
- **Payment callback vs Cloudflare bot protection:** Bot Fight Mode / Super Bot Fight Mode / "Browser Integrity Check" can block Safaricom's servers (they are not browsers). Add a **WAF custom rule** (Security, WAF) with action **Skip** for URI path *starts with* `/api/pay/cb/`. Test with a real payment (section 11).
- Optional: a WAF rule that blocks `/api/pay/cb/` unless `ip.src` is in Safaricom's published ranges. Same maintenance warning as B5.
- **Callback path out of logs:** do not create WAF/rate-limit rules or Logpush jobs that log URLs for that path. Keep the rule as *Skip* and avoid *Log* actions. Gunicorn already omits the path from its access log (section 13).

### [PATH B] Nginx + certbot

**B1. DNS:** at your registrar/Cloudflare DNS (set to **DNS only / grey cloud**), create an `A` record `PORTAL_DOMAIN` to `VPS_PUBLIC_IP`. Verify: `dig +short PORTAL_DOMAIN`.

**B2. Install and get a certificate.** Bootstrap with an HTTP-only site, then request the certificate (re-runnable):

```bash
sudo apt-get install -y nginx certbot
sudo mkdir -p /var/www/certbot
sudo tee /etc/nginx/sites-available/hotspot >/dev/null <<'EOF'
server {
  listen 80;
  server_name PORTAL_DOMAIN;
  location /.well-known/acme-challenge/ { root /var/www/certbot; }
  location / { return 404; }
}
EOF
sudo ln -sf /etc/nginx/sites-available/hotspot /etc/nginx/sites-enabled/hotspot
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
sudo certbot certonly --webroot -w /var/www/certbot -d PORTAL_DOMAIN -m YOUR_EMAIL --agree-tos --no-eff-email
sudo tee /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh >/dev/null <<'EOF'
#!/bin/sh
systemctl reload nginx
EOF
sudo chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
sudo certbot renew --dry-run
```

**B3. Global settings** (log format and rate-limit zones). Put in `/etc/nginx/conf.d/hotspot-global.conf`:

```bash
sudo tee /etc/nginx/conf.d/hotspot-global.conf >/dev/null <<'EOF'
# Hide the secret callback path from ANY log line that records the URI
map $request_uri $log_uri {
  ~^/api/pay/cb/    "/api/pay/cb/[redacted]/";
  default           $request_uri;
}
log_format redacted '$remote_addr [$time_local] "$request_method $log_uri" '
                    '$status $body_bytes_sent rt=$request_time';

# Coarse edge backstops only. See 6.0.1: every hotspot customer shares one
# public address, so these numbers count the WHOLE SHOP, not one browser.
# They exist to stop a runaway script cheaply, before it reaches the database.
# The real limits are the application's per-phone and per-code counters.
limit_req_zone $binary_remote_addr zone=buy:10m     rate=120r/m;
limit_req_zone $binary_remote_addr zone=signin:10m  rate=120r/m;
limit_req_zone $binary_remote_addr zone=recover:10m rate=60r/m;
limit_req_zone $binary_remote_addr zone=redeem:10m  rate=120r/m;
limit_req_zone $binary_remote_addr zone=pay:10m     rate=120r/m;
limit_req_status 429;
server_tokens off;
EOF
```

> **This is the most damaging error in the original draft**, and it was a
> suggestion to *raise* the numbers rather than to check them. It shipped
> `buy: 6r/m` and `pay: 6r/m`. Those zones key on `$binary_remote_addr`, which for
> a hotspot means **every customer at the shop is one client** — so the seventh
> purchase in a minute got a 429 from Nginx, before the application was even
> reached, for a customer who had bought once and done nothing wrong. That is
> stricter than the application's own limit was, and it defeats the fix. The
> numbers above are shop-sized; the per-phone and per-voucher limits do the work.

**B4. Proxy snippet** (reused by every location). This matches
`deploy/cloud/nginx/hotspot-proxy-headers.conf` in the repo:

```bash
sudo tee /etc/nginx/snippets/hotspot-proxy.conf >/dev/null <<'EOF'
proxy_pass http://127.0.0.1:8000;
proxy_http_version 1.1;
proxy_set_header Host              $host;
proxy_set_header X-Real-IP         $remote_addr;
# APPENDS. Safe because the application takes the rightmost entry that is not a
# trusted proxy, so anything a client prepends is discarded. See 6.0.
proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header X-Forwarded-Host  $host;
proxy_set_header X-Forwarded-Port  $server_port;
proxy_connect_timeout 5s;
proxy_send_timeout    30s;
proxy_read_timeout    60s;
proxy_buffering off;
EOF
```

**B5. Final site config:**

```bash
sudo tee /etc/nginx/sites-available/hotspot >/dev/null <<'EOF'
server {
  listen 80;
  server_name PORTAL_DOMAIN;
  location /.well-known/acme-challenge/ { root /var/www/certbot; }
  location / { return 301 https://$host$request_uri; }
}

server {
  listen 443 ssl;
  http2 on;
  server_name PORTAL_DOMAIN;

  ssl_certificate     /etc/letsencrypt/live/PORTAL_DOMAIN/fullchain.pem;
  ssl_certificate_key /etc/letsencrypt/live/PORTAL_DOMAIN/privkey.pem;
  ssl_protocols TLSv1.2 TLSv1.3;
  ssl_prefer_server_ciphers off;
  ssl_session_timeout 1d;
  ssl_session_cache shared:SSL:10m;
  ssl_session_tickets off;

  # Start with a short HSTS; raise to 31536000 once everything is proven.
  add_header Strict-Transport-Security "max-age=300" always;
  add_header X-Content-Type-Options "nosniff" always;
  add_header X-Frame-Options "DENY" always;
  add_header Referrer-Policy "same-origin" always;

  access_log /var/log/nginx/hotspot.access.log redacted;
  error_log  /var/log/nginx/hotspot.error.log warn;
  client_max_body_size 64k;

  # Payment callback: NO access log, error log discarded (error lines include the
  # full URL). The path is /api/pay/cb/<secret>/ -- see section 11.4.
  location /api/pay/cb/ {
    access_log off;
    error_log /dev/null crit;
    client_max_body_size 64k;
    # OPTIONAL Safaricom allowlist (see warning below):
    # allow SAFARICOM_IP_OR_CIDR_1;
    # deny all;
    include snippets/hotspot-proxy.conf;
  }

  location = /healthz { access_log off; include snippets/hotspot-proxy.conf; }
  location = /readyz  { access_log off; include snippets/hotspot-proxy.conf; }

  location = /admin/login/ { limit_req zone=signin burst=40 nodelay; include snippets/hotspot-proxy.conf; }
  location /buy/     { limit_req zone=buy     burst=40  nodelay; include snippets/hotspot-proxy.conf; }
  location /sign-in/ { limit_req zone=signin  burst=40  nodelay; include snippets/hotspot-proxy.conf; }
  location /recover/ { limit_req zone=recover burst=20  nodelay; include snippets/hotspot-proxy.conf; }
  location /redeem/  { limit_req zone=redeem  burst=40  nodelay; include snippets/hotspot-proxy.conf; }
  location /api/payments/initiate/ { limit_req zone=pay burst=40 nodelay; include snippets/hotspot-proxy.conf; }

  location / { include snippets/hotspot-proxy.conf; }
}
EOF
sudo nginx -t && sudo systemctl reload nginx
```

> **WARNING (Safaricom IP allowlist):** Safaricom's source IPs can change without notice. If you enable `allow/deny` and they change, every payment callback is silently rejected and customers pay without getting service. Get the current ranges, record the date, and re-check on a schedule (section 10). Skipping the allowlist is acceptable because the secret path already authenticates the callback.

**B6.** Check: `curl -sI https://PORTAL_DOMAIN/healthz` returns `200`. Test TLS at `https://www.ssllabs.com/ssltest/` (target A or A+; HSTS preload and long max-age only after you are sure).

---

## 7. First start verification

```bash
cd /opt/hotspot
docker compose ps
curl -sS http://127.0.0.1:8000/readyz     # {"status": "ok"}
curl -sS http://127.0.0.1:8000/healthz    # components: database, cache, celery
```

### 7.1 Run the doctor

Do this before the browser checks and before you take customers. It reads the
running install rather than the files you meant to deploy, so it catches the
mistake the manual checks cannot: **an edited `.env` that the running containers
never re-read.**

```bash
docker compose exec web python manage.py doctor
```

One line per check, `PASS` / `WARN` / `FAIL`, a fix hint under anything that is
not a pass, and a summary. It exits non-zero if anything failed, so it works as a
gate in a script.

Six sections: `config`, `services`, `network`, `security`, `backups`, `data`.
Useful variations:

```bash
docker compose exec web python manage.py doctor --section config   # one section
docker compose exec web python manage.py doctor --quiet             # problems only
docker compose exec web python manage.py doctor --json | jq .summary
docker compose exec web python manage.py doctor --send-test-alert   # Telegram
```

No secret value is ever printed: secrets are reported by name and length only.
So the output is safe to paste into a ticket or a chat window.

Expect failures on a fresh install that are not yet your problem - Telegram, the
offsite backup remote, the certificate - because the doctor reports what a
production shop needs, not what a test install has. Fix every `FAIL` and read
every `WARN`. On a first run the network section skips itself: it cannot see the
public internet from inside the container.

Then, in a browser:

- [ ] `https://PORTAL_DOMAIN/` loads the portal and shows **your** business name (Admin -> Business profile).
- [ ] Admin -> Users: a Cashier account exists; you are not using the `manager` login for daily work.
- [ ] Admin -> System health: beat and worker are both green.
- [ ] A test package appears on the portal and the Buy button reaches the STK prompt.
- [ ] `router-hotspot/login.html` opens on the router's login page.

### 7.2 Walk one payment end to end

The doctor reads configuration and services; this proves a *customer* can pay
and get a working voucher, through the real code path on this install:

```bash
docker compose exec web python manage.py sandbox_payment_drill
```

It initiates a KES 1 sandbox payment, delivers the exact Safaricom callback
payload to the real callback URL with the real secret, confirms the voucher was
issued, confirms FreeRADIUS would find the rows to log it in, sends a real
Accounting Start/Stop, and then deletes everything it created. A table of
PASS/FAIL/SKIP steps, and a non-zero exit on any failure.

It **refuses to run** if `MPESA_ENV=production`, so it cannot touch a live Till
by accident.

Use `--live` to call Safaricom's real sandbox instead of stubbing the STK push
(needs sandbox credentials), `--no-radius` on a stack without FreeRADIUS, and
`--keep` to leave the rows behind while you investigate. On a dev machine with no
public domain yet, pass `--callback-base-url https://anything.invalid` so the
callback path can still be exercised.

---

## 8. Router connectivity

### [PATH A] Router and server on the same LAN (no WireGuard)

RADIUS goes to the server's LAN address:

```routeros
/radius add service=hotspot address=SERVER_LAN_IP secret="<RADIUS_SHARED_SECRET from .env>" \
    src-address=ROUTER_LAN_IP authentication-port=1812 accounting-port=1813 timeout=3s
/radius incoming set accept=yes port=3799
/ip hotspot profile set [find name=HOTSPOT_PROFILE_NAME] use-radius=yes radius-accounting=yes login-by=http-pap
/ip hotspot walled-garden add dst-host=PORTAL_DOMAIN comment="billing portal"
```

FreeRADIUS must accept `ROUTER_LAN_IP` as a client with the **same** secret. That
is `RADIUS_CLIENT_NET` in `.env`, which the container renders into
`deploy/freeradius/clients.conf`. On PATH A set it to `ROUTER_LAN_IP/32`.

The walled-garden entry works by name, so it follows Cloudflare's changing IPs.
Do **not** override the portal domain in local DNS; there is no certificate on
the origin, so it would break HTTPS.

**Router firewall (critical on Path A).** Only the router may reach RADIUS
(already enforced by `ufw` and the DOCKER-USER script). In the other direction,
CoA (server to router, UDP 3799) must be allowed in, and hotspot clients must not
reach the server:

```routeros
/ip firewall filter add chain=input action=accept protocol=udp dst-port=3799 src-address=SERVER_LAN_IP comment="RADIUS CoA from server" place-before=0
/ip firewall filter add chain=forward action=drop src-address=HOTSPOT_SUBNET dst-address=SERVER_LAN_IP comment="hotspot clients cannot reach billing server" place-before=0
```

Differences from the VPS router guide: no WireGuard interface, no tunnel
keepalive, RADIUS latency ~1 ms, and the router keeps working with the server even
when the site's internet is down (only M-Pesa and the public portal need internet).

### [PATH B] WireGuard on the VPS (wg0 = 10.66.0.1/24, router = 10.66.0.2)

```bash
sudo apt-get install -y wireguard
sudo install -d -m 700 /etc/wireguard
[ -f /etc/wireguard/server.key ] || { umask 077; wg genkey | sudo tee /etc/wireguard/server.key | wg pubkey | sudo tee /etc/wireguard/server.pub; }
sudo cat /etc/wireguard/server.pub          # PUBLIC key; give this to the router
```

On the **router**, generate its own keypair (the private key never leaves the router) and read its public key:

```routeros
/interface wireguard add name=wg-vps listen-port=13231 mtu=1380
/interface wireguard print        # copy the router's public-key
/ip address add address=10.66.0.2/24 interface=wg-vps
/interface wireguard peers add interface=wg-vps public-key="SERVER_PUBLIC_KEY" endpoint-address=VPS_PUBLIC_IP endpoint-port=51820 allowed-address=10.66.0.1/32 persistent-keepalive=25s
/ip firewall filter add chain=input action=accept protocol=udp dst-port=3799 src-address=10.66.0.1 comment="RADIUS CoA over WireGuard" place-before=0
/radius add service=hotspot address=10.66.0.1 secret="<RADIUS_SHARED_SECRET from .env>" \
    src-address=10.66.0.2 authentication-port=1812 accounting-port=1813 timeout=3s
/radius incoming set accept=yes port=3799
/ip hotspot walled-garden add dst-host=PORTAL_DOMAIN
```

`persistent-keepalive=25s` keeps the NAT mapping alive on mobile data; `mtu=1380`
avoids fragmentation on 4G.

On the **VPS**:

```bash
sudo tee /etc/wireguard/wg0.conf >/dev/null <<EOF
[Interface]
Address = 10.66.0.1/24
ListenPort = 51820
PrivateKey = $(sudo cat /etc/wireguard/server.key)

[Peer]
PublicKey = ROUTER_PUBLIC_KEY
AllowedIPs = 10.66.0.2/32
EOF
sudo chmod 600 /etc/wireguard/wg0.conf
sudo systemctl enable --now wg-quick@wg0
sudo wg show
```

Verify:

```bash
sudo wg show wg0 latest-handshakes        # recent timestamp (< 2 min) means the tunnel is up
ping -c 3 10.66.0.2
# From the router, RADIUS must answer:
/radius incoming print
```

Start the RADIUS service:

```bash
cd /opt/hotspot
docker compose -f docker-compose.yml \
               -f deploy/docker-compose.radius.yml \
               -f deploy/docker-compose.radius-override.yml \
               -f docker-compose.override.yml up -d
```

**Router login page.** The wizard writes `router-hotspot/login.html` and prints
the scp and RouterOS steps. Copy it to the router's files directory and set it on
the hotspot profile:

```routeros
/file add name=hotspot-login.html src-address=hotspot-login.html
/ip hotspot profile set [find name=HOTSPOT_PROFILE_NAME] login-by=http-https \
    http-cookie-lifetime=HOTSPOT_SESSION_MINUTES html-directory=hotspot login-html=hotspot-login.html
```

---

## 9. Backups

`deploy/backup.sh` reads its configuration **from the process environment only** —
it does not read `.env` itself. The variables are:

| Variable | Meaning |
| --- | --- |
| `BACKUP_DIR` | where dumps are written (default `deploy/backups`) |
| `BACKUP_ENCRYPT` | `age`, `gpg` or `none`. **Unset is an error, not a fallback** |
| `BACKUP_AGE_RECIPIENT` | age public key (`age1...`); setting it implies `BACKUP_ENCRYPT=age` |
| `BACKUP_AGE_IDENTITY_FILE` | age identity, for restore drills only. Keep it OFF the server |
| `BACKUP_GPG_RECIPIENT`, `BACKUP_GPG_PASSPHRASE[_FILE]` | gpg alternative |
| `BACKUP_RCLONE_REMOTE` | rclone remote for the offsite copy |
| `BACKUP_SSH_TARGET` | `user@host` alternative to rclone |
| `BACKUP_DAYS`, `BACKUP_KEEP_DAILY`, `BACKUP_KEEP_WEEKLY` | retention |

> **The original draft's systemd unit had no `EnvironmentFile`, so `backup.sh` ran
> with nothing set and died on every invocation** with
> `BACKUP_ENCRYPT must be one of: age, gpg, none`. `OnFailure` fired the alert, so
> the symptom was a nightly Telegram message and no backups at all. The unit below
> carries the fix, and it is the difference between having backups and not.

**9.1 Generate the age key pair on ANOTHER machine** (your laptop), not the server:

```bash
age-keygen -o hotspot-backup-key.txt     # prints "Public key: age1..."
```

Give the server **only the public key** (`age1...`). Store the private key file in
a password manager **and** print one paper copy kept in a safe place. **Without the
private key, your backups are unrecoverable.** Also keep an encrypted copy of `.env`
(all secrets) somewhere offsite; `backup.sh` does not include it, and you cannot
rebuild the install without it.

Put the public key in `.env`:

```bash
BACKUP_ENCRYPT=age
BACKUP_AGE_RECIPIENT=age1...
```

**9.2 Offsite targets (cheap or free):**

| Option | Cost | Notes |
| --- | --- | --- |
| Another PC at home/office via `scp` over Tailscale | Free | Different building from the server, ideally |
| Backblaze B2 via `rclone` | ~10 GB free, then cheap | Simple |
| Cloudflare R2 via `rclone` | ~10 GB free, no egress fees | Fits well with Path A |
| Google Drive via `rclone` | 15 GB free | OAuth token expires/rotates, monitor it |
| A second small VPS | USD 3-5/month | Independent provider |

```bash
sudo apt-get install -y rclone
rclone config                     # creates ~/.config/rclone/rclone.conf (chmod 600)
rclone lsd OFFSITE_REMOTE:
# then in .env:
BACKUP_RCLONE_REMOTE=OFFSITE_REMOTE:hotspot
```

> **WARNING: test the offsite pruning on a throwaway remote first.** A wrong
> retention path or `rclone sync` vs `copy` mistake can delete *all* your backups.
> Run the whole backup + prune cycle against `TEST_REMOTE:throwaway/` and confirm
> only the intended old files vanish.

**9.3 Schedule with a systemd timer**, plus a Telegram alert on failure.

```bash
sudo install -d -m 700 /etc/hotspot
sudo tee /etc/hotspot/telegram.env >/dev/null <<'EOF'
TG_TOKEN=YOUR_BOT_TOKEN
TG_CHAT=YOUR_CHAT_ID
EOF
sudo chmod 600 /etc/hotspot/telegram.env

sudo tee /etc/systemd/system/hotspot-alert@.service >/dev/null <<'EOF'
[Service]
Type=oneshot
EnvironmentFile=/etc/hotspot/telegram.env
ExecStart=/bin/sh -c 'curl -fsS -m 20 -X POST "https://api.telegram.org/bot$TG_TOKEN/sendMessage" -d chat_id="$TG_CHAT" -d text="[HOTSPOT] %i FAILED on $(hostname)"'
EOF

sudo tee /etc/systemd/system/hotspot-backup.service >/dev/null <<'EOF'
[Unit]
Description=Hotspot encrypted backup
OnFailure=hotspot-alert@%n.service
After=docker.service

[Service]
Type=oneshot
User=HOTSPOT_ADMIN
WorkingDirectory=/opt/hotspot
# backup.sh reads the environment, NOT .env. Without this line it has no
# BACKUP_ENCRYPT, no recipient and no offsite target, and exits 1 every night.
EnvironmentFile=/opt/hotspot/.env
ExecStart=/opt/hotspot/deploy/backup.sh
EOF

sudo tee /etc/systemd/system/hotspot-backup.timer >/dev/null <<'EOF'
[Unit]
Description=Daily hotspot backup

[Timer]
OnCalendar=*-*-* 03:15:00
Persistent=true
RandomizedDelaySec=300

[Install]
WantedBy=timers.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now hotspot-backup.timer
systemctl list-timers hotspot-backup.timer
sudo systemctl start hotspot-backup.service && journalctl -u hotspot-backup.service -n 30 --no-pager
```

That last line is the real test: **confirm the journal shows an `.age` artifact and
an upload**, not just a zero exit code.

Test the alert path deliberately: `sudo systemctl start hotspot-alert@manual-test.service`.
`Persistent=true` runs a missed backup after a power cut.

**9.4 Monthly restore drill.** Put a recurring calendar reminder:

```bash
cd /opt/hotspot
sudo -u HOTSPOT_ADMIN BACKUP_DIR=/opt/hotspot/deploy/backups \
  BACKUP_AGE_IDENTITY_FILE=/path/to/hotspot-backup-key.txt \
  ./deploy/restore_drill.sh
```

It builds a throwaway database, restores into it, checks the tables and drops it.

> **WARNING:** a backup that has never been restored is a hope, not a backup.
> **At least once, restore the OFFSITE copy onto a DIFFERENT machine** (a laptop
> or temporary VPS) using only the age private key from your password manager, and
> log in to the restored app. Do this before go-live.

---

## 10. Power and reliability

### [PATH A]

UPS on server + router + ONT (section 1). `sudo systemctl enable unattended-upgrades`
already handles security reboots. Test the runtime:

```bash
sudo systemctl list-units --failed
uptime -p
```

### [PATH B]

Provider snapshots supplement, never replace, section 9. Configure a memory
threshold alert, and alert on a stale WireGuard handshake:

```bash
# also alert if the WireGuard handshake is stale (> 5 min)
sudo tee /etc/cron.d/hotspot-heartbeat >/dev/null <<'EOF'
*/5 * * * * root H=$(sudo wg show wg0 latest-handshakes | awk '{print $2}'); [ -z "$H" ] || [ $(( $(date +%s) - H )) -gt 300 ] && /usr/local/bin/hotspot-alert "WireGuard handshake stale"
EOF
```

---

## 11. M-Pesa go-live

1. **Sandbox to production.** Complete testing on the Daraja sandbox first. Then on the Daraja portal use **Go Live**, which requires an M-Pesa business shortcode (Paybill or Till) and the organisation's M-Pesa portal admin account. Requirements and documents vary (business registration, ID, KRA PIN, etc.); check Safaricom's current list before starting.
2. **Credentials:** production consumer key/secret, shortcode, and the production **passkey** go into `.env` only (never in the repo). Production API host is `api.safaricom.co.ke` (sandbox uses `sandbox.safaricom.co.ke`). Do not mix them.
3. **Paybill vs Till (TransactionType):**
   - Paybill: `CustomerPayBillOnline`.
   - Till (Buy Goods): `CustomerBuyGoodsOnline`; the `BusinessShortCode` is the head-office number and `PartyB` is the till number.
4. **Callback URL:** `https://PORTAL_DOMAIN/api/pay/cb/MPESA_CALLBACK_SECRET/`.

   Safaricom has rejected callback URLs containing words like "mpesa" or
   "safaricom", which is why the route is a neutral path. **This is not a
   work-around to apply after the fact — the application ships on
   `/api/pay/cb/<secret>/` and the old path no longer exists.** It must be public
   HTTPS with a valid certificate. For STK Push the callback URL is sent with each
   request; if you also use C2B URL registration, register it once on the
   production API.

   Check it without printing the secret:

   ```bash
   curl -sS "https://PORTAL_DOMAIN/$(python3 -c "
   from django.conf import settings; print('api/pay/cb/' + settings.MPESA_CALLBACK_SECRET + '/')
   ")" -o /dev/null -w '%{http_code}\n'
   ```

   A real Daraja callback is a `POST`; a `GET` should return 405, which still
   proves the route is live.
5. **Approval:** Safaricom typically checks business documents, a working callback, and sometimes a screen demo.
6. **Real test, KES 10:** create a KES 10 package, pay it from your own phone through the portal, and confirm in order: STK prompt arrives, callback received (**check Admin -> Payments, not logs**), voucher issued, voucher logs in on the hotspot, RADIUS session appears, and the M-Pesa statement matches. Then repeat with the portal reached **from the hotspot walled garden**, and once with the web container briefly stopped, to prove the reconcile job recovers the payment.
7. **Rollback:** keep the sandbox `.env` values in your password manager. If production misbehaves: restore the previous `.env`, `docker compose up -d`, and tell customers to use the support contact. **Rotate the callback secret** (new `MPESA_CALLBACK_SECRET`, restart `web`, update the URL with Safaricom) if it may have leaked.

---

## 12. Updates and rollback

> **WARNING:** always take a backup first. **Never run `migrate <app> zero` (or
> any destructive reverse migration) in production**; it drops the FreeRADIUS
> tables and their grants, and every hotspot login then fails with
> "permission denied for table radcheck".

```bash
cd /opt/hotspot
git pull
sudo systemctl start hotspot-backup.service        # and READ the journal
docker compose build
docker compose up -d
docker compose run --rm web python manage.py migrate --noinput
docker compose exec web python manage.py check --deploy
curl -sS http://127.0.0.1:8000/healthz
```

**Existing installs must also pick up the shared-IP rate limits.** A `.env` pins
its own values, so the new code defaults are dead code until the file changes:

```bash
grep -E '^(PAYMENT|PURCHASE)_RATE_LIMIT_PER_IP=' .env
# both should read 200; if they read 10, edit them
docker compose up -d
```

---

## 13. Log hygiene and privacy

**Rules:** logs must not contain secrets, voucher codes, full phone numbers, or
the callback path.

```bash
cd /opt/hotspot
# 1. phone numbers (254... or 07xx... full numbers)
sudo grep -rE '(254|07)[0-9]{8,10}' /var/log/nginx/ | head
# 2. the callback secret (read from .env without printing it)
S=$(grep -E '^MPESA_CALLBACK_SECRET=' .env | cut -d= -f2-)
sudo grep -rlF "$S" /var/log/ /var/lib/docker/containers/ 2>/dev/null | head
# 3. a voucher you just bought/used in a test
sudo grep -rE '[ACDEFGHJKMNPQRTUVWXY34679]{8}' /var/log/nginx/ | head
# 4. DB/Redis/RADIUS secrets
for k in POSTGRES_PASSWORD REDIS_PASSWORD RADIUS_SHARED_SECRET DJANGO_SECRET_KEY; do
  V=$(grep -E "^$k=" .env | cut -d= -f2-)
  sudo grep -rlF "$V" /var/log/ /var/lib/docker/containers/ 2>/dev/null | head
done
# 5. the callback path itself
sudo grep -rlE '/api/pay/cb/' /var/log/nginx/ | head
```

All five must print nothing. Gunicorn's access log format is
`%(h)s %(m)s %(s)s %(b)s %(D)sus "%(a)s"` — IP, method, status, bytes, duration,
user agent, and deliberately **no path**. The application logs the path itself
with secrets replaced. Do not add `%r`, `%U` or `%q` back to it.

Docker's own json-file log driver keeps container output; with
`access_log off` in the callback location there is nothing sensitive in there
either.

Rotate logins, the callback secret and API credentials on a schedule, and after
anyone with log access leaves.

---

## 14. Disaster recovery runbook (target: rebuilt in under 2 hours)

| Step | Action | Time |
| --- | --- | --- |
| 1:00 | New machine: Ubuntu, Docker (section 4), clone the repo | 20 min |
| 1:20 | Copy `.env` from the password manager. It is the only thing that cannot be regenerated | 5 min |
| 1:25 | Restore the newest offsite `.age` artifact (section 9) | 10 min |
| 1:35 | `docker compose up -d`, `migrate`, `check --deploy` | 10 min |
| 1:45 | Restore the router page and RADIUS secret; point DNS back | 5 min |
| 1:50-2:00 | Verify handshake, a test voucher login, `/healthz`, and re-register the callback if the domain changed | 15 min |

The `age` private key is the one artifact whose loss is unrecoverable. Two copies,
two buildings.

---

## 15. Moving between paths

| Item | [A] -> [B] | [B] -> [A] |
| --- | --- | --- |
| DNS | Remove the Cloudflare tunnel hostname; add an `A` record to the VPS, DNS-only | Add the tunnel hostname; remove the `A` record |
| TLS | Certbot on the VPS (`B2`) | Cloudflare edge certificate, automatic |
| `DJANGO_CLIENT_IP_HEADER` | `cf_connecting_ip` -> `x_forwarded_for` | reverse |
| `DJANGO_TRUSTED_PROXY_IPS` | unchanged: `172.29.0.1` (the gateway) | unchanged |
| RADIUS | Remove WireGuard; `RADIUS_BIND_IP` becomes the LAN address, `RADIUS_CLIENT_NET` becomes `ROUTER_LAN_IP/32` | inverse |
| `MPESA_CALLBACK_BASE_URL` | Unchanged **if the domain is the same**; re-register only if the URL changed | Same |
| Data | Move the `.env` and the database; nothing else is path-specific | Same |

Because the callback path carries the domain, keeping the domain is what avoids
re-registering with Safaricom.

---

## 16. FINAL GO-LIVE CHECKLIST

- [ ] `ufw status verbose` shows only 22/80/443 open
- [ ] `docker compose ... ps` shows gunicorn on `127.0.0.1`, RADIUS on `RADIUS_BIND_IP`, and **no** 5432/6379
- [ ] `bash deploy/tests/compose_deploy_test.sh` passes
- [ ] `.env` is mode 600, owned by the install user, and `git status` is clean
- [ ] `DJANGO_DEBUG=False`, `DJANGO_ALLOWED_HOSTS` is the portal domain only
- [ ] `DJANGO_TRUSTED_PROXY_IPS=172.29.0.1` and `/healthz` shows a real client address with `DJANGO_CLIENT_IP_DEBUG=True`
- [ ] `DJANGO_CLIENT_IP_DEBUG` is **off** again
- [ ] TLS is A or better at ssllabs.com
- [ ] Callback path absent from Nginx/Cloudflare/gunicorn logs (the five greps in section 13 are all empty)
- [ ] Cloudflare bot/WAF rule allows the callback [A]; Safaricom allowlist decision made and maintenance owner named [B]
- [ ] `BACKUP_ENCRYPT=age` and `BACKUP_AGE_RECIPIENT` set; one manual `systemctl start hotspot-backup.service` shows an `.age` artifact in the journal
- [ ] `docker compose exec web python manage.py doctor` reports **no FAIL**, and every `WARN` has been read and accepted
- [ ] `docker compose exec web python manage.py sandbox_payment_drill` passes every step (sandbox credentials)
- [ ] A restore drill has passed, and the offsite copy has been restored on a different machine
- [ ] `age` private key in two places in two buildings
- [ ] RADIUS accepts one login from the router (`/log print` on the MikroTik shows it)
- [ ] Callback URL registered/accepted; **real KES 10 payment** end to end (voucher, login, RADIUS session, statement match)

---

# What changed from the original draft, and why

Every item below was checked against the repository. Where the original was
wrong, the correction is not cosmetic.

### 1. The wizard command (was: a placeholder)

The draft said the command was `WIZARD_COMMAND`, "e.g.", to be found in
`SELF_HOSTING.md`. It is `python3 scripts/setup.py`, and the flags are now listed
with what each one does. There is also a file-driven mode the draft did not
mention: `python3 scripts/setup.py --yes --config business.json`, using
`scripts/business.example.json` as the starting template.

### 2. Two override files instead of one

The draft put the FreeRADIUS ports in the main `docker-compose.override.yml`.
That makes the project **invalid** for any install without a router: compose sees
a `freeradius` service with no image and no build context. The repo now ships
`deploy/docker-compose.override.example.yml` (network, gunicorn, db/redis) and
`deploy/docker-compose.radius-override.example.yml` (the RADIUS ports), so each
stands alone.

`SERVER_LAN_IP` was not a variable anything reads. The real names are
`RADIUS_BIND_IP` (which address to publish on) and `RADIUS_CLIENT_NET` (which
router FreeRADIUS will accept).

### 3. `CSRF_TRUSTED_ORIGINS` -> `DJANGO_CSRF_TRUSTED_ORIGINS`

The application's name wins; the draft's version is ignored silently and you get
"CSRF verification failed" on every POST.

### 4. "RADIUS DB role password" -> `RADIUS_DB_PASSWORD`

`radius_role.sql` is run with `-v fr_pw=$RADIUS_DB_PASSWORD`. A different name in
your notes means the grant never happens and every login reports "permission
denied for table radcheck".

### 5. `MPESA_CALLBACK_BASE_URL` was missing entirely

It is required: `callback_url()` raises without it, and payments cannot start
while the portal still looks healthy.

### 6. The `.env` grep expected 0 matches and gets 1

`MPESA_ENV=sandbox` is the correct pre-go-live state, not a leak. Replaced with a
check of the specific keys that matter.

### 7. The nginx rate limits were shop-sized by accident — this was the worst error

The draft shipped `limit_req_zone ... zone=buy rate=6r/m` and `pay rate=6r/m`.
Those key on `$binary_remote_addr`, which for a hotspot is **the whole shop**. The
seventh purchase in a minute was rejected by nginx before the application saw it.
The application's own limit (10/min) was more generous, so the tighter limit won.
Raised to 120r/m with an explanation, and `burst` raised to match.

### 8. Nginx no longer needs to overwrite `X-Forwarded-For`

The draft required `proxy_set_header X-Forwarded-For $remote_addr` and warned that
appending "lets a client prefix a fake address". True of the old code, which read
the **leftmost** entry. `core/net.py` now walks from the **right** and takes the
first entry that is not a trusted proxy, so a client-supplied prefix is discarded.
Appending is safe, and keeps the chain intact behind a CDN. The snippet now
matches the repo's own.

### 9. CIDR support is a fact, not a maybe

The draft said "or `172.29.0.0/24` if the app accepts CIDR". It does now.

### 10. `DJANGO_CLIENT_IP_HEADER` is named and documented

The draft said "use whichever setting name your `settings.py` expects". It is
`DJANGO_CLIENT_IP_HEADER`, with `remote_addr`, `x_forwarded_for` and
`cf_connecting_ip`, plus a behavioural test to run and a temporary diagnostic
(`DJANGO_CLIENT_IP_DEBUG`) to prove it.

### 11. The callback path is `/api/pay/cb/<secret>/`

The draft treated the neutral name as a contingency ("if registration is rejected,
rename the route to something neutral such as `/api/pay/cb/`"). It is now the only
route; the old one returns 404. Updated in the Cloudflare WAF rule, the nginx
`map` and `location`, the log-hygiene greps, and the go-live checklist.

### 12. The systemd backup unit was missing `EnvironmentFile`

`deploy/backup.sh` reads the **process environment only**. With no
`EnvironmentFile`, `BACKUP_ENCRYPT` was unset and the script exited 1 on every
run: no backups, and a Telegram alert every night. Added, plus the real variable
table and a check that reads the journal for an `.age` artifact rather than
trusting the exit code.

### 13. Router and RADIUS client settings

The draft said "make FreeRADIUS accept `ROUTER_LAN_IP`... see `SELF_HOSTING.md`".
It is `RADIUS_CLIENT_NET` in `.env`, which the container renders into
`deploy/freeradius/clients.conf`. The PATH B `/radius add` line also gained the
`authentication-port`/`accounting-port` that PATH A already had, and the hotspot
profile / login-page commands are spelled out rather than referred to another
document.

### 14. The assumptions section no longer admits to guessing

It said "I have not seen your files... variable names marked (typical) are
guesses". Every name in this copy came from `.env.example`, `hotspot/settings.py`,
`scripts/setup.py` or the deployment scripts.

### Still unverified

- Real Let's Encrypt issuance, Cloudflare tunnel setup, and a MikroTik
  `RADIUS incoming` round trip all need hardware or accounts this could not reach.
- The Ubuntu firewall and systemd units were reviewed, not executed.
- `GUNICORN_HOST_PORT` exists because a check machine already had 8000 bound; on a
  clean server you can ignore it.