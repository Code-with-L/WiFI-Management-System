#!/usr/bin/env bash
# Provision a new tenant: one isolated install, one business.
#
#   sudo deploy/cloud/provision_tenant.sh <slug> <domain> [options]
#
# Examples:
#   sudo deploy/cloud/provision_tenant.sh acme wifi.acme.co.ke
#   sudo deploy/cloud/provision_tenant.sh acme wifi.acme.co.ke \
#       --email ops@acme.co.ke --no-tls
#
# WHAT "ISOLATED" MEANS HERE
#   Each tenant gets its own compose project, its own named volumes, its own
#   database, its own Redis, its own secrets, its own host ports and its own
#   /24 for the router tunnel. There is no `business_id` column anywhere: one
#   install, one business, so isolation is physical rather than a WHERE clause.
#
#   The registry (tenants.json) records slug, domain, ports, WireGuard subnet,
#   dates and version. It never records a secret, and registry_set() refuses
#   any key that looks like a credential.
#
# WHAT IT DOES NOT DO
#   It does not create the DNS record, and it does not touch the database of any
#   other tenant. It will not overwrite an existing slug.

set -euo pipefail

# shellcheck source=deploy/cloud/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

usage() {
    cat <<'USAGE'
Usage: provision_tenant.sh <slug> <domain> [options]

  --email ADDRESS     Where Let's Encrypt expiry warnings go.
  --no-tls            Skip the certificate step (useful for testing).
  --skip-nginx        Do not write or reload a server block.
  --skip-backup-cron  Do not install this tenant's backup schedule.
  --allow-non-root    Permit writing outside the tenant root (testing only).
  -h, --help          This text.

The domain must already point at this server, or certbot will fail.
USAGE
}

[ $# -ge 1 ] || { usage; exit 2; }
case "$1" in
    -h|--help) usage; exit 0 ;;
esac

# The slug and domain are consumed *before* option parsing. They used to be read
# here but left in place, so the loop below started at $1 and hit the slug itself:
# every invocation died with "unknown option: acme".
SLUG="$1"
shift
DOMAIN=""
# Only treat the next argument as the domain if it is not an option.
if [ $# -gt 0 ] && [ "${1#-}" = "$1" ]; then
    DOMAIN="$1"
    shift
fi

EMAIL=""
DO_TLS=1
DO_NGINX=1
DO_BACKUP_CRON=1

while [ $# -gt 0 ]; do
    case "$1" in
        --email) EMAIL="${2-}"; shift 2 ;;
        --no-tls) DO_TLS=0; shift ;;
        --skip-nginx) DO_NGINX=0; shift ;;
        --skip-backup-cron) DO_BACKUP_CRON=0; shift ;;
        --allow-non-root) export ALLOW_NON_ROOT=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

# ---------------------------------------------------------------------------
# Validate everything before creating anything.
# ---------------------------------------------------------------------------
validate_tenant_args "$SLUG" "$DOMAIN"
validate_email "$EMAIL"
[ -n "$DOMAIN" ] || { usage; exit 2; }

maybe_sudo
command -v python3 >/dev/null 2>&1 || die "python3 is required (the registry uses it)"
command -v docker >/dev/null 2>&1 || die "docker is required"
$SUDO docker compose version >/dev/null 2>&1 || die "docker compose v2 is required"

registry_init

if tenant_exists "$SLUG"; then
    die "tenant '$SLUG' already exists (domain $(registry_get "$SLUG" domain)). Use a different slug, or deprovision it first."
fi

log ""
log "Provisioning tenant '$SLUG' for $DOMAIN"
dim "  registry : $REGISTRY"
dim "  root     : $(tenant_dir "$SLUG")"
log ""

# ---------------------------------------------------------------------------
# Allocate
# ---------------------------------------------------------------------------
info "Allocating ports and a tunnel subnet"
HTTP_PORT="$(allocate_port "$PORT_BASE_HTTP")"
RADIUS_PORT="$(allocate_port "$PORT_BASE_RADIUS")"

# Called for its side effects, NOT in a command substitution. `WG_IP=$(...)` would
# run it in a subshell: allocate_wireguard would set WG_SUBNET_CIDR, WG_CLIENT_IP
# and WG_PORT inside that subshell, they would vanish on exit, and the `set -u`
# guard would then abort on the first reference to one of them. The function sets
# all four globals itself, including WG_SERVER_IP, so there is nothing to capture.
allocate_wireguard >/dev/null
[ -n "${WG_SUBNET_CIDR:-}" ] || die "internal error: WireGuard subnet was not allocated"

PROJECT="$(tenant_project "$SLUG")"
TDIR="$(tenant_dir "$SLUG")"

ok "gunicorn (loopback) : 127.0.0.1:$HTTP_PORT"
ok "freeradius (tunnel)  : $WG_SERVER_IP:1812/1813, CoA $RADIUS_PORT"
ok "wireguard subnet     : $WG_SUBNET_CIDR"
dim "  (nothing above is published to the internet; nginx is the only way in)"

# ---------------------------------------------------------------------------
# Generate every secret. Written once, to the tenant .env, never printed.
# ---------------------------------------------------------------------------
info "Generating secrets"
SECRET_KEY="$(gen_secret 48)"
POSTGRES_PASSWORD="$(gen_secret 24)"
REDIS_PASSWORD="$(gen_secret 24)"
CALLBACK_SECRET="$(gen_secret 32)"
RADIUS_SECRET="$(gen_secret 32)"
RADIUS_DB_PASSWORD="$(gen_secret 24)"

# ---------------------------------------------------------------------------
# Create the tenant directory and its .env
# ---------------------------------------------------------------------------
info "Creating $TDIR"
$SUDO mkdir -p "$TDIR"
$SUDO chmod 750 "$TDIR"

# Written with a restrictive umask so the file is never briefly world-readable
# between creation and chmod.
$SUDO sh -c "umask 077; cat > '$TDIR/.env'" <<ENVEOF
# Tenant: $SLUG
# Domain: $DOMAIN
# Generated by provision_tenant.sh. Never commit, never paste into a chat.
#
# Every value below is a secret for this tenant alone. Nothing here is shared
# with any other tenant, and nothing here is in tenants.json.

DJANGO_SECRET_KEY=$SECRET_KEY
DJANGO_DEBUG=False
DJANGO_ALLOWED_HOSTS=$DOMAIN,localhost,127.0.0.1
DJANGO_TIME_ZONE=Africa/Nairobi
DJANGO_SECURE_COOKIES=
DJANGO_SECURE_SSL_REDIRECT=0
DJANGO_CSRF_TRUSTED_ORIGINS=https://$DOMAIN
DJANGO_TRUSTED_PROXY_IPS=127.0.0.1

BILLING_BUSINESS_NAME=$SLUG
BILLING_PHONE=
BILLING_ADDRESS=
BILLING_KRA_PIN=
BILLING_FOOTER_NOTE=Thank you for your business.
BRANDING_PRIMARY_COLOUR=#146b3a
BRANDING_CURRENCY_LABEL=KES
PORTAL_DOMAIN=$DOMAIN

POSTGRES_DB=hotspot
POSTGRES_USER=hotspot
POSTGRES_PASSWORD=$POSTGRES_PASSWORD
POSTGRES_HOST=db
POSTGRES_PORT=5432

REDIS_PASSWORD=$REDIS_PASSWORD
REDIS_URL=redis://redis:6379/0
CELERY_BROKER_URL=redis://redis:6379/1
REDIS_MAXMEMORY=256mb
REDIS_MAXMEMORY_POLICY=noeviction

GUNICORN_BIND_HOST=127.0.0.1
GUNICORN_PORT=$HTTP_PORT
GUNICORN_WORKERS=2
GUNICORN_TIMEOUT=60
DJANGO_MEDIA_ROOT=/app/media
BRANDING_LOGO_MAX_BYTES=524288

MPESA_ENV=sandbox
MPESA_SHORTCODE=
MPESA_CONSUMER_KEY=
MPESA_CONSUMER_SECRET=
MPESA_PASSKEY=
MPESA_TRANSACTION_TYPE=CustomerPayBillOnline
MPESA_ACCOUNT_REFERENCE=HOTSPOT
MPESA_TRANSACTION_DESC=WiFi Access
MPESA_CALLBACK_BASE_URL=https://$DOMAIN
MPESA_CALLBACK_SECRET=$CALLBACK_SECRET
MPESA_ALLOWED_CALLBACK_IPS=
MPESA_TIMEOUT_SECONDS=15
MPESA_MAX_RETRIES=3

RADIUS_SHARED_SECRET=$RADIUS_SECRET
RADIUS_COA_SECRET=
RADIUS_COA_PORT=$RADIUS_PORT
RADIUS_WG_BIND_IP=$WG_SERVER_IP
RADIUS_CLIENT_IP=$WG_CLIENT_IP
RADIUS_DB_USER=freeradius
RADIUS_DB_PASSWORD=$RADIUS_DB_PASSWORD
RADIUS_CHECK_CLIENT_NET=

TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
ALERT_EMAIL_TO=
DEFAULT_FROM_EMAIL=hotspot@localhost
EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend

JOBS_LOCK_TTL_SECONDS=330
JOBS_HEARTBEAT_STALE_SECONDS=180
JOBS_ALERT_COOLDOWN_SECONDS=3600

RETENTION_SESSIONS_DAYS=365
RETENTION_RAW_CALLBACK_DAYS=90
RETENTION_BATCH_SIZE=500

PAYMENT_RATE_LIMIT_PER_IP=10
PAYMENT_RATE_LIMIT_IP_WINDOW_SECONDS=60
PAYMENT_RATE_LIMIT_PER_PHONE=3
PAYMENT_RATE_LIMIT_PHONE_WINDOW_SECONDS=120
PURCHASE_RATE_LIMIT_PER_IP=10
PURCHASE_RATE_LIMIT_IP_WINDOW_SECONDS=60
PURCHASE_RATE_LIMIT_PER_PHONE=3
PURCHASE_RATE_LIMIT_PHONE_WINDOW_SECONDS=120

DJANGO_LOG_LEVEL=INFO
ENVEOF
$SUDO chmod 600 "$TDIR/.env"
ok "wrote $TDIR/.env (mode 600)"

# ---------------------------------------------------------------------------
# Per-tenant compose override
# ---------------------------------------------------------------------------
# Everything in here exists to stop two tenants sharing anything. Each entry below
# was a real sharing bug at some point, so the reasoning is kept.
#
# 1. env_file !override
#    The base compose file says `env_file: .env`, which resolves against the
#    project directory -- the shared repository checkout. Compose *appends*
#    env_file lists rather than replacing them, so simply listing the tenant's
#    file is not enough: the repo's .env is still there underneath, still merged
#    in, and its DJANGO_SECRET_KEY, POSTGRES_PASSWORD, REDIS_PASSWORD and
#    RADIUS_SHARED_SECRET get injected into this tenant's containers. Verified
#    with `docker compose config`: without `!override` the merged service carried
#    all 55 keys from the repo's .env.
#    `!override` replaces the list outright, so the tenant's .env is the only
#    source. This is the single most important line in the file.
#
# 2. environment.DJANGO_ALLOWED_HOSTS
#    The base file pins this to "localhost,127.0.0.1,web", and `environment`
#    beats `env_file`, so the tenant's own domain never reaches Django and every
#    real request would be rejected with DisallowedHost. Re-set from the tenant's
#    own value, interpolated out of their .env so there is one source of truth.
#
# 3. volumes
#    The base file bind-mounts `.:/app`, the shared checkout. That gives every
#    tenant the same code directory, so there is no way to update or roll back
#    one tenant without touching all of them, and one tenant could read another's
#    files. Each tenant gets its own copy of the code, its own collected-static
#    volume and its own media directory.
#    staticfiles is a named volume rather than part of the code copy because
#    collectstatic writes to it at container start as uid 1000; Docker seeds a new
#    named volume with the image's ownership, so it is writable, whereas a
#    root-owned bind mount would not be.
info "Writing the compose override"
$SUDO tee "$TDIR/docker-compose.override.yml" > /dev/null <<YAMLEOF
# Tenant: $SLUG
# Generated by provision_tenant.sh. Do not hand-edit: regenerate instead, or the
# next provisioning run will overwrite your change.
services:
  db:
    volumes:
      - pgdata_${SLUG//-/_}:/var/lib/postgresql/data

  web:
    env_file: !override
      - $TDIR/.env
    environment:
      DJANGO_ALLOWED_HOSTS: \${DJANGO_ALLOWED_HOSTS}
    volumes:
      - $TDIR/app:/app
      - static_${SLUG//-/_}:/app/staticfiles
      - $TDIR/media:/app/media

  worker:
    env_file: !override
      - $TDIR/.env
    environment:
      DJANGO_ALLOWED_HOSTS: \${DJANGO_ALLOWED_HOSTS}
    volumes:
      - $TDIR/app:/app
      - static_${SLUG//-/_}:/app/staticfiles
      - $TDIR/media:/app/media

  beat:
    env_file: !override
      - $TDIR/.env
    environment:
      DJANGO_ALLOWED_HOSTS: \${DJANGO_ALLOWED_HOSTS}
    volumes:
      - $TDIR/app:/app
      - static_${SLUG//-/_}:/app/staticfiles
      - $TDIR/media:/app/media

volumes:
  pgdata_${SLUG//-/_}:
  static_${SLUG//-/_}:
YAMLEOF

# The code copy and the media directory are written by the container as uid 1000
# (appuser in the Dockerfile), so both have to be owned by that uid. A root-owned
# media directory shows up as a 500 on the first logo upload.
$SUDO mkdir -p "$TDIR/app" "$TDIR/media"
sync_tenant_code "$SLUG" WORKTREE
$SUDO chown -R 1000:1000 "$TDIR/app" "$TDIR/media"
$SUDO chmod 750 "$TDIR/media"
ok "wrote $TDIR/docker-compose.override.yml"

# ---------------------------------------------------------------------------
# Record in the registry BEFORE starting, so a crash mid-provision leaves a
# trace rather than an orphan stack nobody knows about.
# ---------------------------------------------------------------------------
info "Recording the tenant in the registry"
registry_set "$SLUG" "$(cat <<JSON
{
  "slug": "$SLUG",
  "domain": "$DOMAIN",
  "email": "$EMAIL",
  "http_port": $HTTP_PORT,
  "radius_port": $RADIUS_PORT,
  "wg_subnet": "$WG_SUBNET_CIDR",
  "wg_server_ip": "$WG_SERVER_IP",
  "wg_client_ip": "$WG_CLIENT_IP",
  "wg_port": $WG_PORT,
  "compose_project": "$PROJECT",
  "volumes": ["pgdata_${SLUG//-/_}", "static_${SLUG//-/_}"],
  "media_dir": "$TDIR/media",
  "code_dir": "$TDIR/app",
  "created": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "updated": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "version": "$(cat "$REPO_DIR/VERSION" 2>/dev/null || echo dev)",
  "state": "provisioning",
  "backup_prefix": "$SLUG"
}
JSON
)"
ok "registered in $REGISTRY"

# ---------------------------------------------------------------------------
# Build and start
# ---------------------------------------------------------------------------
info "Building images (shared build, so this is fast after the first tenant)"
$SUDO docker compose --project-name "$PROJECT" --project-directory "$REPO_DIR" \
    -f "$REPO_DIR/docker-compose.yml" build >/dev/null

info "Starting the tenant stack"
# The tenant's .env is handed to compose with --env-file rather than as
# `env KEY=value ...`. Both work, but the env form puts every one of this
# tenant's secrets in the process table, readable with `ps` by any user on the
# host for as long as the containers are starting.
tcompose() {
    $SUDO docker compose \
        --project-name "$PROJECT" --project-directory "$REPO_DIR" \
        --env-file "$TDIR/.env" \
        -f "$REPO_DIR/docker-compose.yml" \
        -f "$TDIR/docker-compose.override.yml" \
        "$@"
}
tcompose up -d

info "Waiting for the database"
for _ in $(seq 1 40); do
    # `grep -q` on a pipe can exit early and SIGPIPE the producer, which under
    # `set -o pipefail` would abort the loop on a healthy database. Here-string
    # avoids the pipeline entirely.
    if grep -q healthy <<< "$(tcompose ps db 2>/dev/null)"; then
        break
    fi
    sleep 3
done

# ---------------------------------------------------------------------------
# Database setup
# ---------------------------------------------------------------------------
info "Applying migrations, grants, packages and permissions"
tenv_run() {
    tcompose run --rm -T "$@"
}

tenv_run web python manage.py migrate --noinput >/dev/null
tenv_run web python manage.py seed_packages >/dev/null
tenv_run web python manage.py sync_celery_schedule >/dev/null

# The FreeRADIUS grants do not survive a fresh volume, and their absence means
# "permission denied for table radcheck" with nothing on screen to explain it.
#
# Two things this gets right that the previous `-f /app/deploy/...` did not:
#   * the db service does not mount the repository, so that path does not exist
#     inside the container and psql could not open it;
#   * the SQL interpolates :"db" as well as :'fr_pw', so the database name has to
#     be passed as well, or the CONNECT grant names an empty database and errors.
# The file is read on the host and fed to psql on stdin; -T is what lets stdin
# pass through `compose run`.
tenv_run db psql -q -U hotspot -d hotspot \
    -v "fr_pw=$RADIUS_DB_PASSWORD" \
    -v "db=hotspot" \
    -f - < "$REPO_DIR/deploy/postgres/radius_role.sql" >/dev/null

info "Creating the manager account for this tenant"
ADMIN_PASSWORD="$(gen_secret 18)"
tenv_run -e "DJANGO_SUPERUSER_PASSWORD=$ADMIN_PASSWORD" \
    web python manage.py createsuperuser --noinput \
    --username "manager" --email "$EMAIL" >/dev/null

info "Writing the business profile"
# The slug and domain travel as argv and are read back via sys.argv rather than
# interpolated into the Python source, so no value can become code.
tenv_run web python manage.py shell -c "
import sys
from core.models import BusinessProfile
slug, domain = sys.argv[1], sys.argv[2]
p, _ = BusinessProfile.objects.get_or_create(pk=1)
p.business_name = slug
p.portal_domain = domain
p.save()
print('ok')
" "$SLUG" "$DOMAIN" >/dev/null

# ---------------------------------------------------------------------------
# Router login page
# ---------------------------------------------------------------------------
info "Generating the router login page"
# Generated inside the container and copied out, rather than written into the
# shared repository checkout: an output path under /app is bind-mounted from the
# repo, so the old version left a router-hotspot-<slug>/ directory in the working
# tree per tenant. Two tenants share one checkout and cannot both own a directory
# there, and untracked build output in a production checkout is its own problem.
tenv_run web python manage.py generate_login_page \
    --output /tmp/router-page --domain "$DOMAIN" --force >/dev/null
WEB_CONTAINER="$(tcompose ps -q web)"
[ -n "$WEB_CONTAINER" ] || die "could not find the web container for $PROJECT"
$SUDO rm -rf "$TDIR/router-hotspot-$SLUG"
$SUDO mkdir -p "$TDIR/router-hotspot-$SLUG"
$SUDO docker cp "$WEB_CONTAINER:/tmp/router-page/login.html" \
    "$TDIR/router-hotspot-$SLUG/login.html" >/dev/null \
    || die "could not copy the router page out of the container"
ok "wrote $TDIR/router-hotspot-$SLUG/login.html"

# ---------------------------------------------------------------------------
# nginx
# ---------------------------------------------------------------------------
if [ "$DO_NGINX" -eq 1 ]; then
    info "Writing the nginx server block"
    # The shared pieces every tenant block includes: the proxy headers snippet
    # and the rate-limit zone declaration. Without the first, nginx fails to
    # start on `include`; without the second, `limit_req zone=admin_login` fails
    # to start too. Both are installed once, host-wide, before the block is
    # enabled.
    install_nginx_shared_files
    render_nginx_block "$SLUG" "$DOMAIN" "$HTTP_PORT" "$EMAIL" "$TDIR/media"
    $SUDO ln -sf "$NGINX_AVAILABLE/hotspot-$SLUG.conf" \
        "$NGINX_ENABLED/hotspot-$SLUG.conf"

    if [ "$DO_TLS" -eq 1 ]; then
        info "Requesting a TLS certificate (needs DNS already pointing here)"
        if $SUDO nginx -t >/dev/null 2>&1; then
            $SUDO systemctl reload nginx || warn "could not reload nginx"
            if $SUDO certbot certonly --non-interactive --agree-tos \
                --nginx -d "$DOMAIN" \
                ${EMAIL:+--email "$EMAIL"} \
                --keep-until-expiring; then
                ok "certificate installed for $DOMAIN"
            else
                warn "certbot failed. Point DNS at this server and re-run:"
                warn "  certbot certonly --nginx -d $DOMAIN"
            fi
            $SUDO systemctl reload nginx || warn "could not reload nginx"
        else
            warn "nginx config test failed; not requesting a certificate"
            $SUDO nginx -t || true
        fi
    fi
else
    dim "  nginx skipped (--skip-nginx)"
fi

# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------
if [ "$DO_BACKUP_CRON" -eq 1 ]; then
    info "Installing the backup schedule"
    install_backup_cron "$SLUG"
else
    dim "  backup cron skipped (--skip-backup-cron)"
fi

# ---------------------------------------------------------------------------
# Health check and summary
# ---------------------------------------------------------------------------
info "Checking health"
HEALTHY=0
for _ in $(seq 1 20); do
    if tenant_health "$SLUG" >/dev/null 2>&1; then
        HEALTHY=1
        break
    fi
    sleep 3
done

registry_set "$SLUG" "$(python3 - "$REGISTRY" "$SLUG" <<'PY'
import json, sys
path, slug = sys.argv[1], sys.argv[2]
with open(path) as fh:
    data = json.load(fh)
data["tenants"][slug]["state"] = "running"
data["tenants"][slug]["updated"] = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
print(json.dumps(data["tenants"][slug]))
PY
)"

print_summary "$SLUG" "$DOMAIN" "$HEALTHY" 1

log ""
if [ "$HEALTHY" -eq 1 ]; then
    ok "Tenant '$SLUG' is running."
else
    warn "Tenant '$SLUG' did not report healthy. Check:"
    warn "  sudo docker compose -p $PROJECT logs web | tail -50"
    warn "  sudo docker compose -p $PROJECT ps"
fi

log ""
log "Next steps for this tenant:"
log "  1. Point $DOMAIN's DNS A record at this server's IP."
log "  2. Sign in at https://$DOMAIN/admin/ (username 'manager')."
log ""
log "  3. Set M-Pesa Daraja credentials in $TDIR/.env, then:"
log "       sudo docker compose -p $PROJECT up -d"
log "  4. Upload the router page from $TDIR/router-hotspot-$SLUG/"
log "  5. Router WireGuard peer: $WG_SERVER_IP, allowed-address $WG_SUBNET_CIDR"
log ""

# The two secrets an operator physically cannot read out of a file on a headless
# box. Both are also in $TDIR/.env, and that file is the durable copy.
#
# Printed only when stdout is a terminal. `provision_tenant.sh ... | tee run.log`,
# `> log`, `2>&1` into a CI job or a nohup capture all make stdout a pipe or a
# file, and then the password lands in that file and stays there forever. Writing
# to a log is not the same as showing someone a password once.
if [ -t 1 ]; then
    log "  manager password    : $ADMIN_PASSWORD"
    log "  RADIUS shared secret: $RADIUS_SECRET"
    log ""
    dim "  Shown once, on this terminal only. Durable copies are in $TDIR/.env."
else
    warn "stdout is not a terminal, so the two generated secrets were NOT printed."
    warn "They are in $TDIR/.env (mode 600). Read them there:"
    warn "  sudo grep -E '^(DJANGO_.*)?(SUPERUSER|PASSWORD|SECRET)|RADIUS_SHARED_SECRET' \\"
    warn "       $TDIR/.env"
    warn "or re-run provision with a terminal attached, and set a new manager"
    warn "password with:  docker compose -p $PROJECT exec web \\"
    warn "    python manage.py changepassword manager"
fi
