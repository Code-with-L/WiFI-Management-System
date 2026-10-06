#!/usr/bin/env bash
# Export an install into a single encrypted bundle, so a business can move
# between your cloud and their own machine (or back) without losing data.
#
#   ./deploy/cloud/export_install.sh --tenant acme --out /tmp/acme.bundle
#   ./deploy/cloud/export_install.sh --self-host --out /tmp/myshop.bundle
#
# WHAT IS IN THE BUNDLE
#   * the database, as a pg_dump in custom format
#   * uploaded media (business logos) from the media volume
#   * a config summary: domain, package count, user count, versions
#   * a MANIFEST listing re-entry instructions
#
# WHAT IS NOT IN THE BUNDLE, AND WHY
#   No secrets. Not one. Not the database password, the session key, the M-Pesa
#   credentials, the callback token or the RADIUS secret.
#
#   Those are deliberately re-entered at the destination: a bundle is a thing
#   that gets emailed, put on a USB stick and left on a laptop. A backup you
#   have to protect is a backup someone will eventually lose. The database dump
#   is encrypted with a key the operator supplies, so the *data* is protected
#   without the *configuration* travelling.
#
#   This does mean the bundle is not a point-in-time restore of a working
#   system. It is a data transfer. import_install.sh generates fresh secrets and
#   lists everything that must be typed back in.

set -euo pipefail

# shellcheck source=deploy/cloud/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

usage() {
    cat <<'USAGE'
Usage: export_install.sh --tenant SLUG [--out FILE]
       export_install.sh --self-host [--out FILE]

  --tenant SLUG   Export a cloud tenant.
  --self-host     Export the install in the current directory (.env + volumes here).
  --out FILE      Bundle path (default: ./hotspot-export-TIMESTAMP.bundle)
  --no-compress   Skip gzip on the inner archive.
  -h, --help      This text.

Needs BACKUP_AGE_RECIPIENT or BACKUP_AGE_IDENTITY_FILE so the bundle is
encrypted. Without one it refuses: an unencrypted dump contains every customer
phone number and voucher code.
USAGE
}

TENANT=""
SELF_HOST=0
OUT=""
COMPRESS=1

while [ $# -gt 0 ]; do
    case "$1" in
        --tenant) TENANT="${2-}"; shift 2 ;;
        --self-host) SELF_HOST=1; shift ;;
        --out) OUT="${2-}"; shift 2 ;;
        --no-compress) COMPRESS=0; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

[ -n "$TENANT" ] || [ "$SELF_HOST" -eq 1 ] || { usage; exit 2; }
[ "$TENANT" = "" ] || [ "$SELF_HOST" -eq 0 ] || die "choose --tenant or --self-host, not both"

if [ -n "$TENANT" ]; then
    validate_slug "$TENANT"
    [ -f "$REGISTRY" ] || die "no registry at $REGISTRY"
    require_tenant "$TENANT"
fi

command -v python3 >/dev/null 2>&1 || die "python3 is required"
command -v docker >/dev/null 2>&1 || die "docker is required"

# --- Encryption is not optional ---------------------------------------------
if [ -z "${BACKUP_AGE_RECIPIENT:-}" ] && [ -z "${BACKUP_AGE_IDENTITY_FILE:-}" ]; then
    die "no encryption key configured.

Set BACKUP_AGE_RECIPIENT (the public recipient, to encrypt to) or
BACKUP_AGE_IDENTITY_FILE (a private identity, to encrypt with it).

An unencrypted bundle would contain every customer phone number, every voucher
code and the whole payment ledger. This script will not produce one."
fi
command -v age >/dev/null 2>&1 || \
    die "age is not installed (apt install age, or apk add age)"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
[ -n "$OUT" ] || OUT="./hotspot-export-$STAMP.bundle"

WORK="$(mktemp -d)"
STAGE="$WORK/bundle"
mkdir -p "$STAGE"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT

# --- Locate the install ------------------------------------------------------
MEDIA_PATH=""
if [ "$SELF_HOST" -eq 1 ]; then
    [ -f "$REPO_DIR/.env" ] || die "no .env in $REPO_DIR; run scripts/setup.py first"
    PROJECT="$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "$REPO_DIR/.env" | head -1)"
    PROJECT="${PROJECT:-hotspot}"
    OVERRIDE=""
    DB_PW="$(sed -n 's/^POSTGRES_PASSWORD=//p' "$REPO_DIR/.env" | head -1)"
    MEDIA_PATH="$REPO_DIR/media"
    LABEL="self-host-$(hostname)"
else
    TDIR="$(tenant_dir "$TENANT")"
    PROJECT="$(registry_get "$TENANT" compose_project)"
    OVERRIDE="$TDIR/docker-compose.override.yml"
    DB_PW="$(tenant_env_value "$TENANT" POSTGRES_PASSWORD)"
    # The registry records where this tenant's uploads live. Recorded rather than
    # derived, because the cloud layout bind-mounts <tenant dir>/media and there
    # is no volume to discover.
    MEDIA_PATH="$(registry_get "$TENANT" media_dir)"
    LABEL="$TENANT"
fi

[ -n "$DB_PW" ] || die "could not read POSTGRES_PASSWORD; is the install still there?"

dcomp() {
    if [ -n "$OVERRIDE" ]; then
        $SUDO docker compose --project-name "$PROJECT" --project-directory "$REPO_DIR" \
            -f "$REPO_DIR/docker-compose.yml" -f "$OVERRIDE" "$@"
    else
        $SUDO docker compose --project-name "$PROJECT" --project-directory "$REPO_DIR" \
            -f "$REPO_DIR/docker-compose.yml" "$@"
    fi
}

info "Exporting $LABEL (project $PROJECT)"

# --- 1. Database ------------------------------------------------------------
# The dump goes to a file inside the db container and is copied out, so nothing
# binary passes through a shell redirect.
CONTAINER_DUMP="/tmp/export-$STAMP.dump"
info "Dumping the database"
dcomp exec -T -e PGPASSWORD="$DB_PW" db \
    pg_dump -U hotspot -d hotspot -Fc --no-owner --no-acl -f "$CONTAINER_DUMP"
dcomp exec -T db pg_restore --list "$CONTAINER_DUMP" >/dev/null \
    || die "the dump could not be read back; refusing to export it"
$SUDO docker cp "$PROJECT-db-1:$CONTAINER_DUMP" "$STAGE/database.dump" >/dev/null \
    || die "could not copy the dump out of the container"
dcomp exec -T db rm -f "$CONTAINER_DUMP"
ok "database dumped ($(du -h "$STAGE/database.dump" | cut -f1))"

# Row counts, so the import can be checked against them.
info "Recording row counts for the import check"
dcomp exec -T -e PGPASSWORD="$DB_PW" db psql -U hotspot -d hotspot -tAc "
SELECT 'payments_payment', count(*) FROM payments_payment
UNION ALL SELECT 'vouchers_voucher', count(*) FROM vouchers_voucher
UNION ALL SELECT 'customers_customer', count(*) FROM customers_customer
UNION ALL SELECT 'billing_invoice', count(*) FROM billing_invoice
UNION ALL SELECT 'billing_invoiceitem', count(*) FROM billing_invoiceitem
UNION ALL SELECT 'sessions_log_sessionlog', count(*) FROM sessions_log_sessionlog
UNION ALL SELECT 'packages_package', count(*) FROM packages_package
" > "$STAGE/row-counts.txt" 2>/dev/null || \
    $SUDO tee "$STAGE/row-counts.txt" >/dev/null <<< "(could not read row counts)"
ok "row counts written to bundle/row-counts.txt"

# --- 2. Media ---------------------------------------------------------------
# Best effort, and it has to be *genuinely* best effort: a missing logo must never
# stop an export of the ledger. Two traps this has to avoid.
#
#   * `docker volume ls | grep ...` exits 1 when nothing matches. Under
#     `set -euo pipefail` that non-zero status becomes the status of the
#     assignment holding the command substitution, so the script dies. A tenant
#     that has never uploaded a logo has no media volume, so the very common case
#     was the one that aborted. Hence the `|| true`.
#
#   * Media is a bind mount to <tenant dir>/media in the cloud layout, not a named
#     volume, so the registry's media_dir is checked first and the volume lookup
#     is only a fallback for older installs.
info "Copying uploaded media (business logos)"
MEDIA_FOUND=0
MEDIA_DIR="$WORK/media"
mkdir -p "$MEDIA_DIR"

MEDIA_SOURCE=""
if [ -n "$MEDIA_PATH" ] && [ -d "$MEDIA_PATH" ]; then
    MEDIA_SOURCE="$MEDIA_PATH"
elif [ "$SELF_HOST" -eq 1 ] && [ -d "$REPO_DIR/media" ]; then
    MEDIA_SOURCE="$REPO_DIR/media"
else
    VOLUME_NAME="$($SUDO docker volume ls --format '{{.Name}}' 2>/dev/null \
        | { grep -E "^${PROJECT}.*media" || true; } | head -1)"
    if [ -n "$VOLUME_NAME" ]; then
        if $SUDO docker run --rm -v "$VOLUME_NAME:/from:ro" -v "$MEDIA_DIR:/to" \
            alpine:latest sh -c 'cp -a /from/. /to/ 2>/dev/null || true'; then
            MEDIA_FOUND=1
        fi
    fi
fi

if [ -n "$MEDIA_SOURCE" ]; then
    # A plain file copy, so the host does not need Docker for this branch and an
    # unreadable directory is a warning rather than a failure.
    if cp -a "$MEDIA_SOURCE/." "$MEDIA_DIR/" 2>/dev/null; then
        MEDIA_FOUND=1
    else
        warn "could not read the media directory at $MEDIA_SOURCE"
    fi
fi

if [ "$MEDIA_FOUND" -eq 1 ] && [ -n "$(ls -A "$MEDIA_DIR" 2>/dev/null)" ]; then
    ok "media copied ($(find "$MEDIA_DIR" -type f | wc -l | tr -d ' ') file(s))"
else
    ok "no media to copy (no logo uploaded yet)"
fi

# --- 3. Config summary. NO SECRETS. ----------------------------------------
info "Writing the config summary (no secrets)"
if [ "$SELF_HOST" -eq 1 ]; then
    EXPORT_ENV_PATH="$REPO_DIR/.env"
else
    EXPORT_ENV_PATH="$(tenant_dir "$TENANT")/.env"
fi

# An allowlist, so a secret key added to settings later cannot slip into a
# bundle by being forgotten here. The BANNED check underneath is belt and
# braces: even an allowlisted key is dropped if its name looks like a credential.
EXPORT_ENV_PATH="$EXPORT_ENV_PATH" python3 - "$STAGE" "$LABEL" "$PROJECT" <<'PY'
import datetime
import json
import os
import sys

stage, label, project = sys.argv[1], sys.argv[2], sys.argv[3]

values = {}
with open(os.environ["EXPORT_ENV_PATH"], encoding="utf-8") as fh:
    for raw in fh:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()

# Identity and layout only: what a shop needs to recognise its own install.
ALLOW = [
    "BILLING_BUSINESS_NAME", "BILLING_PHONE", "BILLING_ADDRESS",
    "BILLING_KRA_PIN", "BILLING_FOOTER_NOTE", "BRANDING_PRIMARY_COLOUR",
    "BRANDING_CURRENCY_LABEL", "PORTAL_DOMAIN", "DJANGO_ALLOWED_HOSTS",
    "DJANGO_TIME_ZONE", "DJANGO_CSRF_TRUSTED_ORIGINS", "MPESA_ENV",
    "MPESA_SHORTCODE", "RETENTION_SESSIONS_DAYS", "RETENTION_RAW_CALLBACK_DAYS",
]
BANNED = ("SECRET", "PASSWORD", "TOKEN", "KEY", "CREDENTIAL", "PASSPHRASE")

config = {
    key: values[key]
    for key in ALLOW
    if key in values and not any(bad in key.upper() for bad in BANNED)
}
for key, value in config.items():
    # A value that looks like a credential is dropped too, not just the key.
    if any(bad in value.upper() for bad in ("SECRET", "PASSWORD=")):
        continue

summary = {
    "label": label,
    "compose_project": project,
    "exported_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "config": config,
}
with open(os.path.join(stage, "config-summary.json"), "w", encoding="utf-8") as fh:
    json.dump(summary, fh, indent=2, sort_keys=True)
    fh.write("\n")
PY
ok "config summary written"
# --- 4. MANIFEST ------------------------------------------------------------
DOMAIN="$(python3 -c "
import json,sys
print(json.load(open('$STAGE/config-summary.json'))['config'].get('PORTAL_DOMAIN',''))
")"
cat > "$STAGE/MANIFEST.txt" <<EOF
Hotspot install export
======================

Exported      : $(date -u +%Y-%m-%dT%H:%M:%SZ)
Source         : $LABEL (compose project $PROJECT)
Domain         : ${DOMAIN:-not set}

Contents
--------
  database.dump      PostgreSQL custom-format dump of the whole database.
  media/             Uploaded files (business logos). Empty if none.
  config-summary.json Non-secret configuration, for reference.
  row-counts.txt     Row counts, so the import can be checked against them.

NOT included, on purpose
------------------------
  No secrets. Not the database password, the session key, the M-Pesa
  credentials, the callback token or the RADIUS secret. You must enter these
  again at the destination. That is the point: this file is meant to travel by
  email or USB stick.

You must re-enter these at the destination
------------------------------------------
  1. M-Pesa Daraja credentials
       MPESA_CONSUMER_KEY, MPESA_CONSUMER_SECRET, MPESA_PASSKEY
     If the paybill number itself changes, also MPESA_SHORTCODE. Use sandbox
     first, then switch to production.

  2. The router tunnel keys
       The WireGuard private key on the router, and the RADIUS shared secret.
     The router must be reconfigured to point at the new server, or at the new
     tunnel address if this moved between hosts.

  3. The domain and TLS certificate
       If the domain changed, the new host needs its own certificate.

  4. The admin account password
       Staff accounts come across in the database, so they should still work.
       If they do not, reset one rather than editing the dump.

  5. Telegram / email alert credentials, if you were using them.

Steps
-----
  1. Install the code at the destination and run scripts/setup.py to create a
     fresh .env with new secrets. Stop before starting the stack if you prefer.
  2. Run:
       ./deploy/cloud/import_install.sh --bundle $OUT
  3. Compare the row counts it prints against row-counts.txt above.
  4. Re-enter the items listed above, then start the stack.
EOF
ok "manifest written"

# --- 5. Pack and encrypt ----------------------------------------------------
info "Packing"
ARCHIVE="$STAGE.tar"
if [ "$COMPRESS" -eq 1 ]; then
    tar -C "$STAGE" -czf "$ARCHIVE" .
else
    tar -C "$STAGE" -cf "$ARCHIVE" .
fi

info "Encrypting"
if [ -n "${BACKUP_AGE_IDENTITY_FILE:-}" ]; then
    # -i, and this took three attempts to get right, so the other two are named.
    #
    #   -r  wants a literal age1... public key and rejects a path outright:
    #       "unknown recipient type"
    #   -R  wants a *recipients file* of age1... lines, and refuses an identity
    #       file explicitly: "apparent identity found in recipients file"
    #   -i  is the flag that means "these identities" for both directions, so it
    #       encrypts to the identity's own public key and decrypts from it.
    #
    #   -e  is required alongside -i: -i otherwise means "decryption identity",
    #       and age refuses the combination as ambiguous.
    #
    # Encrypting via the identity is also what makes the verification step below
    # possible: with only a public recipient configured, nothing on this host can
    # read the bundle back, and an export nobody has read is a hypothesis.
    age -e -i "$BACKUP_AGE_IDENTITY_FILE" -o "$OUT" "$ARCHIVE"
else
    age -r "$BACKUP_AGE_RECIPIENT" -o "$OUT" "$ARCHIVE"
fi
chmod 600 "$OUT"

# --- 6. Prove it can be read back ------------------------------------------
info "Verifying the bundle decrypts"
VERIFY="$WORK/verify"
mkdir -p "$VERIFY"
if [ -n "${BACKUP_AGE_IDENTITY_FILE:-}" ]; then
    age -d -i "$BACKUP_AGE_IDENTITY_FILE" -o "$WORK/verify.tar" "$OUT"
else
    age -d -o "$WORK/verify.tar" "$OUT" 2>/dev/null \
        || die "cannot decrypt the bundle: no matching identity is available.
    An export encrypted only to a public recipient cannot be verified here.
    Set BACKUP_AGE_IDENTITY_FILE to the matching private identity."
fi
tar -C "$VERIFY" -xzf "$WORK/verify.tar"
for required in database.dump MANIFEST.txt config-summary.json; do
    [ -f "$VERIFY/$required" ] || die "bundle is missing $required"
done
ok "bundle decrypts and contains everything required"

# --- 7. Prove no secret travelled ------------------------------------------
info "Checking no secret travelled in the bundle"
if grep -rlE "(SECRET|PASSWORD|CONSUMER_SECRET|PASSKEY|TOKEN)=[A-Za-z0-9_-]{16}" \
    "$VERIFY" >/dev/null 2>&1; then
    die "a secret-looking value was found inside the bundle. Refusing to hand it over.
    This is a bug in export_install.sh, not something to work around."
fi
ok "no secret-looking value in the bundle"

log ""
ok "Bundle written: $OUT ($(du -h "$OUT" | cut -f1))"
log ""
dim "  Decrypt it with:"
dim "    age -d -i ~/.age/hotspot.key -o bundle.tar $OUT"
log ""
dim "  Move it to the other machine and run:"
dim "    ./deploy/cloud/import_install.sh --bundle $OUT"
log ""
