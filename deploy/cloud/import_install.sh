#!/usr/bin/env bash
# Import a bundle produced by export_install.sh, into a fresh install.
#
#   ./deploy/cloud/import_install.sh --bundle acme.bundle
#   ./deploy/cloud/import_install.sh --bundle acme.bundle --project acme --domain wifi.acme.co.ke
#
# WHAT IT DOES
#   1. Decrypts the bundle and checks it is complete.
#   2. Creates a FRESH .env with new secrets. Nothing is carried over: the
#      bundle has no secrets to carry.
#   3. Starts an empty database, then restores the dump into it.
#   4. Copies the media back.
#   5. Compares row counts against the bundle's own manifest and reports any
#      difference.
#   6. Prints everything that still has to be re-entered.
#
# WHY FRESH SECRETS, ALWAYS
#   Restoring a database into an install that already has a .env would leave the
#   old database password and session key in place while the data came from
#   elsewhere. If the bundle ever came from a machine that is still running, both
#   installs would accept the same session cookie and the same Daraja callback.
#   Generating new secrets is the only way to guarantee the two installations are
#   actually separate. Refuses to overwrite an existing .env rather than doing it.

set -euo pipefail

# shellcheck source=deploy/cloud/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

usage() {
    cat <<'USAGE'
Usage: import_install.sh --bundle FILE [options]

  --bundle FILE     The encrypted bundle from export_install.sh.
  --project NAME    Docker Compose project name (default: hotspot).
  --domain DOMAIN   Public domain for this install. Must match or replace the
                    one in the bundle; a mismatch means a new TLS certificate.
  --bind-host HOST  127.0.0.1 (default) or 0.0.0.0.
  --skip-start      Restore and verify, but do not start the stack.
  --yes             Skip the typed confirmation.
  -h, --help        This text.

Refuses to overwrite an existing .env. Move it aside first if you meant to
replace an install rather than create a new one.
USAGE
}

BUNDLE=""
PROJECT="hotspot"
DOMAIN=""
BIND_HOST="127.0.0.1"
SKIP_START=0
ASSUME_YES=0

while [ $# -gt 0 ]; do
    case "$1" in
        --bundle) BUNDLE="${2-}"; shift 2 ;;
        --project) PROJECT="${2-}"; shift 2 ;;
        --domain) DOMAIN="${2-}"; shift 2 ;;
        --bind-host) BIND_HOST="${2-}"; shift 2 ;;
        --skip-start) SKIP_START=1; shift ;;
        --yes) ASSUME_YES=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

[ -n "$BUNDLE" ] || { usage; exit 2; }
[ -f "$BUNDLE" ] || die "bundle not found: $BUNDLE"
[ -n "$PROJECT" ] || die "--project must not be empty"
validate_domain "$DOMAIN" 2>/dev/null || [ -z "$DOMAIN" ] || die "invalid --domain"

case "$BIND_HOST" in
    127.0.0.1|0.0.0.0) ;;
    *) die "--bind-host must be 127.0.0.1 or 0.0.0.0" ;;
esac

command -v python3 >/dev/null 2>&1 || die "python3 is required"
command -v docker >/dev/null 2>&1 || die "docker is required"
command -v age >/dev/null 2>&1 || die "age is not installed"

ENV_PATH="$REPO_DIR/.env"
[ -f "$ENV_PATH" ] && die "$ENV_PATH already exists.

This import generates NEW secrets, so it cannot be merged into a running
install. Move it aside if that is what you meant:
    mv $ENV_PATH $ENV_PATH.bak
    then re-run this command."

maybe_sudo
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
STAGE="$WORK/bundle"
mkdir -p "$STAGE"

log ""
info "Importing $BUNDLE into project '$PROJECT'"
log ""

# ---------------------------------------------------------------------------
# 1. Decrypt and validate
# ---------------------------------------------------------------------------
info "Decrypting"
if [ -n "${BACKUP_AGE_IDENTITY_FILE:-}" ]; then
    age -d -i "$BACKUP_AGE_IDENTITY_FILE" -o "$WORK/bundle.tar" "$BUNDLE"
else
    age -d -o "$WORK/bundle.tar" "$BUNDLE" 2>/dev/null || \
        die "cannot decrypt the bundle. Set BACKUP_AGE_IDENTITY_FILE to the
    identity that matches the recipient the bundle was encrypted to."
fi
tar -C "$STAGE" -xzf "$WORK/bundle.tar"
ok "decrypted"

for required in database.dump MANIFEST.txt config-summary.json row-counts.txt; do
    [ -f "$STAGE/$required" ] || die "bundle is missing $required; refusing to import"
done
ok "bundle contents verified"

BUNDLE_DOMAIN="$(python3 -c "
import json
print(json.load(open('$STAGE/config-summary.json'))['config'].get('PORTAL_DOMAIN',''))
")"
BUNDLE_LABEL="$(python3 -c "
import json
print(json.load(open('$STAGE/config-summary.json')).get('label','unknown'))
")"
BUNDLE_COUNTS="$(python3 -c "
import json
print(json.load(open('$STAGE/config-summary.json')).get('compose_project','unknown'))
")"
dim "  from        : $BUNDLE_LABEL"
dim "  domain      : ${BUNDLE_DOMAIN:-not set}"
dim "  was project : $BUNDLE_COUNTS"
dim "  exported    : $(python3 -c "
import json
print(json.load(open('$STAGE/config-summary.json')).get('exported_at','?'))
")"

if [ -z "$DOMAIN" ]; then
    DOMAIN="$BUNDLE_DOMAIN"
    dim "  using the bundle's domain"
fi
if [ -n "$BUNDLE_DOMAIN" ] && [ -n "$DOMAIN" ] && [ "$BUNDLE_DOMAIN" != "$DOMAIN" ]; then
    warn "the bundle was for '$BUNDLE_DOMAIN' but you asked for '$DOMAIN'."
    warn "That is a legitimate move, but the destination needs its own TLS"
    warn "certificate for the new domain."
fi

# ---------------------------------------------------------------------------
# 2. Fresh .env
# ---------------------------------------------------------------------------
info "Generating a fresh .env with new secrets"
SECRET_KEY="$(gen_secret 48)"
POSTGRES_PASSWORD="$(gen_secret 24)"
REDIS_PASSWORD="$(gen_secret 24)"
CALLBACK_SECRET="$(gen_secret 32)"
RADIUS_SECRET="$(gen_secret 32)"
RADIUS_DB_PASSWORD="$(gen_secret 24)"
HTTP_PORT="$(allocate_port "$PORT_BASE_HTTP")"

BUSINESS_NAME="$(python3 -c "
import json
print(json.load(open('$STAGE/config-summary.json'))['config'].get('BILLING_BUSINESS_NAME',''))
")"
[ -n "$BUSINESS_NAME" ] || BUSINESS_NAME="$PROJECT"

$SUDO sh -c "umask 077; cat > '$ENV_PATH'" <<ENVEOF
# Generated by import_install.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ).
#
# Every secret below is NEW. None came from the bundle, because the bundle
# contains no secrets. This install is therefore independent of wherever the
# data came from, even if that machine is still running.
#
# Re-enter M-Pesa credentials and the router settings before going live.

DJANGO_SECRET_KEY=$SECRET_KEY
DJANGO_DEBUG=False
DJANGO_ALLOWED_HOSTS=${DOMAIN:+$DOMAIN,}localhost,127.0.0.1
DJANGO_TIME_ZONE=Africa/Nairobi
DJANGO_SECURE_COOKIES=
DJANGO_SECURE_SSL_REDIRECT=0
DJANGO_CSRF_TRUSTED_ORIGINS=${DOMAIN:+https://$DOMAIN}
DJANGO_TRUSTED_PROXY_IPS=127.0.0.1

BILLING_BUSINESS_NAME=$BUSINESS_NAME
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

GUNICORN_BIND_HOST=$BIND_HOST
GUNICORN_PORT=$HTTP_PORT
GUNICORN_WORKERS=2
GUNICORN_TIMEOUT=60
DJANGO_MEDIA_ROOT=/app/media
BRANDING_LOGO_MAX_BYTES=524288

# M-Pesa: RE-ENTER THESE. They are not in the bundle.
MPESA_ENV=sandbox
MPESA_SHORTCODE=
MPESA_CONSUMER_KEY=
MPESA_CONSUMER_SECRET=
MPESA_PASSKEY=
MPESA_TRANSACTION_TYPE=CustomerPayBillOnline
MPESA_ACCOUNT_REFERENCE=HOTSPOT
MPESA_TRANSACTION_DESC=WiFi Access
MPESA_CALLBACK_BASE_URL=
MPESA_CALLBACK_SECRET=$CALLBACK_SECRET
MPESA_ALLOWED_CALLBACK_IPS=
MPESA_TIMEOUT_SECONDS=15
MPESA_MAX_RETRIES=3

# Router: RE-ENTER THESE, and make the router match.
RADIUS_SHARED_SECRET=$RADIUS_SECRET
RADIUS_COA_SECRET=
RADIUS_WG_BIND_IP=10.66.0.1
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
$SUDO chmod 600 "$ENV_PATH"
ok "wrote $ENV_PATH (mode 600, all secrets new)"

# ---------------------------------------------------------------------------
# 3. Start an empty stack and restore into it
# ---------------------------------------------------------------------------
# The generated .env is handed to compose with --env-file rather than as
# `env KEY=value ...`. The env form works, but it puts every secret this install
# has just generated into the process table, readable with `ps` by any user on the
# host while the containers start.
dcomp() {
    $SUDO docker compose \
        --project-name "$PROJECT" --project-directory "$REPO_DIR" \
        --env-file "$ENV_PATH" \
        -f "$REPO_DIR/docker-compose.yml" "$@"
}

if [ "$SKIP_START" -eq 1 ]; then
    warn "--skip-start: the database was NOT restored. Nothing has been imported"
    warn "yet, so do not use this install. Re-run without --skip-start."
    exit 0
fi

if [ "$ASSUME_YES" -ne 1 ]; then
    log ""
    log "About to create a NEW install and restore the data into it."
    printf 'Type the project name to confirm: '
    read -r CONFIRM
    [ "$CONFIRM" = "$PROJECT" ] || die "did not match; nothing was changed"
fi

info "Building and starting the empty stack"
dcomp build >/dev/null
dcomp up -d db redis >/dev/null

info "Waiting for the database"
for _ in $(seq 1 40); do
    if grep -q healthy <<< "$(dcomp ps db 2>/dev/null)"; then
        break
    fi
    sleep 3
done

info "Starting the web container to run migrations"
dcomp up -d web >/dev/null
dcomp run --rm -T web python manage.py migrate --noinput >/dev/null

info "Restoring the database"
# Copied into the container rather than piped: a binary dump through a shell
# redirect is not safe everywhere.
$SUDO docker cp "$STAGE/database.dump" "$PROJECT-db-1:/tmp/restore.dump" >/dev/null
RESTORE_OUT="$(dcomp exec -T db pg_restore \
    -U hotspot -d hotspot --clean --if-exists --no-owner --no-acl \
    /tmp/restore.dump 2>&1)" || true
dcomp exec -T db rm -f /tmp/restore.dump

# Here-string rather than a pipe: `grep -q` can exit early and SIGPIPE the
# producer, which under `set -o pipefail` would look like a restore failure.
if grep -qiE '^pg_restore: (error|fatal)' <<< "$RESTORE_OUT"; then
    printf '%s\n' "$RESTORE_OUT" >&2
    die "pg_restore reported errors. The database is in an unknown state."
fi
ok "database restored with no errors"

# The grants do not survive --clean.
info "Re-applying the FreeRADIUS grants"
dcomp exec -T db psql -q -U hotspot -d hotspot \
    -v "fr_pw=$RADIUS_DB_PASSWORD" \
    -v "db=hotspot" \
    -f - < "$REPO_DIR/deploy/postgres/radius_role.sql" >/dev/null

# ---------------------------------------------------------------------------
# 4. Media
# ---------------------------------------------------------------------------
if [ -n "$(ls -A "$STAGE/media" 2>/dev/null)" ]; then
    info "Copying media back"
    # This import builds a self-host shaped install at $REPO_DIR, where media is
    # the project's own media/ directory -- a path bind-mounted into the
    # container. So that is where the files go.
    #
    # The volume lookup is only a fallback for an install that puts media in a
    # named volume. It has to tolerate finding nothing: `docker volume ls |
    # grep ...` exits 1 on no match, and under `set -euo pipefail` that would
    # abort the import of a perfectly good database because a logo was in the
    # bundle.
    $SUDO mkdir -p "$REPO_DIR/media"
    if $SUDO cp -a "$STAGE/media/." "$REPO_DIR/media/" 2>/dev/null; then
        ok "media restored to $REPO_DIR/media"
    else
        MEDIA_VOLUME="$($SUDO docker volume ls --format '{{.Name}}' 2>/dev/null \
            | { grep -E "^${PROJECT}.*media" || true; } | head -1)"
        if [ -n "$MEDIA_VOLUME" ]; then
            $SUDO docker run --rm -v "$STAGE/media:/from:ro" -v "$MEDIA_VOLUME:/to" \
                alpine:latest sh -c 'cp -a /from/. /to/ 2>/dev/null || true'
            ok "media restored into $MEDIA_VOLUME"
        else
            warn "could not restore the media automatically."
            warn "  copy it by hand:  sudo cp -a <extracted>/media/. $REPO_DIR/media/"
        fi
    fi
else
    dim "  no media in the bundle"
fi

# ---------------------------------------------------------------------------
# 5. Row counts, compared
# ---------------------------------------------------------------------------
info "Comparing row counts against the bundle"
dcomp up -d web >/dev/null 2>&1 || true
ACTUAL="$WORK/actual-counts.txt"
dcomp exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db psql -U hotspot -d hotspot -tAc "
SELECT 'payments_payment', count(*) FROM payments_payment
UNION ALL SELECT 'vouchers_voucher', count(*) FROM vouchers_voucher
UNION ALL SELECT 'customers_customer', count(*) FROM customers_customer
UNION ALL SELECT 'billing_invoice', count(*) FROM billing_invoice
UNION ALL SELECT 'billing_invoiceitem', count(*) FROM billing_invoiceitem
UNION ALL SELECT 'sessions_log_sessionlog', count(*) FROM sessions_log_sessionlog
UNION ALL SELECT 'packages_package', count(*) FROM packages_package
" > "$ACTUAL" 2>/dev/null || : > "$ACTUAL"

python3 - "$STAGE/row-counts.txt" "$ACTUAL" <<'PY'
import sys

def load(path):
    rows = {}
    try:
        for line in open(path, encoding="utf-8"):
            parts = line.split("|")
            if len(parts) == 2 and parts[0].strip():
                rows[parts[0].strip()] = parts[1].strip()
    except OSError:
        pass
    return rows

expected, actual = load(sys.argv[1]), load(sys.argv[2])
if not expected:
    print("  (the bundle carried no row counts; nothing to compare)")
    sys.exit(0)

print(f"  {'TABLE':<30} {'BEFORE':>10} {'AFTER':>10}  ")
print("  " + "-" * 54)
problems = 0
for table in sorted(expected):
    before = expected[table]
    after = actual.get(table, "?")
    flag = ""
    if after == "?" or (after.isdigit() and before.isdigit() and int(after) < int(before)):
        flag = "  <-- CHECK"
        problems += 1
    print(f"  {table:<30} {before:>10} {after:>10}{flag}")
print()
if problems:
    print(f"  {problems} table(s) did not match. Investigate before going live.")
    sys.exit(1)
print("  All tables match.")
PY
if [ $? -ne 0 ]; then
    warn "row counts did not match; read the report above before going live"
fi

# ---------------------------------------------------------------------------
# 6. Finish
# ---------------------------------------------------------------------------
info "Starting the remaining services"
dcomp up -d >/dev/null

ok "import complete"

log ""
log "======================================================================"
log " Still to do before this install takes money"
log "======================================================================"
log ""
log "  1. M-Pesa Daraja credentials, in $ENV_PATH:"
log "       MPESA_CONSUMER_KEY, MPESA_CONSUMER_SECRET, MPESA_PASSKEY"
log "     (and MPESA_SHORTCODE if the paybill changed). Start in sandbox."
log ""
log "  2. The router. Reconfigure it to point here:"
echo "       RADIUS shared secret : $RADIUS_SECRET"
log "       (also in $ENV_PATH as RADIUS_SHARED_SECRET)"
log "     If the router tunnels to a different address now, update RADIUS_WG_BIND_IP."
log ""
log "  3. TLS. This install has no certificate yet:"
log "       certbot certonly --nginx -d ${DOMAIN:-$BUNDLE_DOMAIN}"
log ""
log "  4. Telegram or email alerts, if you were using them."
log ""
log "  5. Check the site loads and the staff logins still work:"
log "       curl -sS http://127.0.0.1:$HTTP_PORT/healthz"
log ""
dim "  Staff accounts came across in the database. If a password does not work,"
dim "  reset it rather than editing the dump:"
dim "    docker compose -p $PROJECT exec web python manage.py changepassword <user>"
log ""
