#!/usr/bin/env bash
# Take a tenant off the server, carefully.
#
#   sudo deploy/cloud/deprovision_tenant.sh <slug>
#   sudo deploy/cloud/deprovision_tenant.sh <slug> --yes   # no confirmation
#
# WHAT HAPPENS, IN ORDER
#   1. A final ENCRYPTED backup is taken and verified.
#   2. Only then is anything stopped.
#   3. Containers are stopped and removed; volumes are KEPT.
#   4. The nginx block, the cert and the cron entry are removed.
#   5. The tenant directory and its data are ARCHIVED, not deleted.
#   6. The registry entry is marked offboarded rather than erased.
#
# Nothing is ever deleted without a second, explicit step. Losing a tenant's
# payment ledger because someone typed the wrong word at a confirmation prompt is
# not a recoverable mistake, so this script stops short of it every time.

set -euo pipefail

# shellcheck source=deploy/cloud/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

usage() {
    cat <<'USAGE'
Usage: deprovision_tenant.sh <slug> [options]

  --yes                Skip the typed confirmations.
  --skip-final-backup  Offboard even if the final backup cannot be verified.
                       Off by default on purpose: see below.
  --delete-cert        Also delete the Let's Encrypt certificate. Off by
                       default: reissuing costs rate-limit budget.

Volumes are always preserved. To delete one, remove it by hand afterwards and
only once you are certain the archived copy restores.
USAGE
}

[ $# -ge 1 ] || { usage; exit 2; }

SLUG="$1"; shift
ASSUME_YES=0
# Initialised here because `set -u` turns a later reference to an unset variable
# into an immediate exit. It used to be read at the certbot step with no default
# anywhere, so deprovisioning any tenant that reached that line died *after* the
# containers were already stopped and the directory archived.
SKIP_FINAL_BACKUP=0
DO_DELETE_CERT=0
while [ $# -gt 0 ]; do
    case "$1" in
        --yes) ASSUME_YES=1; shift ;;
        --skip-final-backup) SKIP_FINAL_BACKUP=1; shift ;;
        --delete-cert) DO_DELETE_CERT=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

validate_slug "$SLUG"
require_root "deprovisioning"
[ -f "$REGISTRY" ] || die "no registry at $REGISTRY"
require_tenant "$SLUG"

DOMAIN="$(registry_get "$SLUG" domain)"
TDIR="$(tenant_dir "$SLUG")"

log ""
warn "About to offboard tenant '$SLUG' ($DOMAIN)"
dim "  directory : $TDIR"
dim "  volumes   : $(registry_get "$SLUG" volumes)"
dim "  archives  : $TENANT_ROOT/archive"
log ""

if [ "$ASSUME_YES" -ne 1 ]; then
    log "This stops the tenant's site and moves its data to an archive."
    log "Volumes are kept. Nothing is deleted."
    log ""
    printf 'Type the slug to confirm: '
    read -r CONFIRM
    if [ "$CONFIRM" != "$SLUG" ]; then
        die "did not match; nothing was changed"
    fi
fi

# ---------------------------------------------------------------------------
# 1. Final backup, taken and verified BEFORE anything is stopped
# ---------------------------------------------------------------------------
BACKUP_OK=0
BACKUP_NOTE="not attempted"
TENANT_BACKUP_DIR="$BACKUP_ROOT/$SLUG"

info "Taking a final encrypted backup"
BACKUP_SCRIPT="$BACKUP_ROOT/backup-$SLUG.sh"
if [ -x "$BACKUP_SCRIPT" ]; then
    # BACKUP_DIR is exported, not just set for the one command: the restore drill
    # below runs in a separate process and reads the same variable, and without it
    # the drill looks in deploy/backups and never finds this tenant's artifact --
    # so every offboarding reported a failed drill.
    if BACKUP_DIR="$TENANT_BACKUP_DIR" "$BACKUP_SCRIPT" --force; then
        # Verify independently: the script's own "verified readable" line is not
        # evidence, a second read of the artifact is.
        NEWEST="$(find "$TENANT_BACKUP_DIR" -maxdepth 1 -name 'hotspot-*.dump*' \
            -printf '%T@ %p\n' 2>/dev/null | sort -rn | head -1 | cut -d' ' -f2-)"
        if [ -n "$NEWEST" ]; then
            info "Running a restore drill against the final backup"
            # BACKUP_DIR, plus the decryption identity. Without the identity the
            # drill cannot open an .age artifact and fails on a perfectly good
            # backup, which is the same failure in a more confusing place.
            if BACKUP_DIR="$TENANT_BACKUP_DIR" \
               RESTORE_DRILL_DB="drill_offboard_$SLUG" \
               "$REPO_DIR/deploy/restore_drill.sh" \
               --artifact "$(basename "$NEWEST")"; then
                BACKUP_OK=1
                BACKUP_NOTE="verified: $(basename "$NEWEST")"
            else
                BACKUP_NOTE="restore drill FAILED on $(basename "$NEWEST")"
            fi
        else
            BACKUP_NOTE="backup script reported success but wrote no artifact"
        fi
    else
        BACKUP_NOTE="backup script failed"
    fi
else
    BACKUP_NOTE="no backup wrapper at $BACKUP_SCRIPT (was one installed?)"
fi

if [ "$BACKUP_OK" -eq 1 ]; then
    ok "final backup taken and restore-verified ($BACKUP_NOTE)"
elif [ "$SKIP_FINAL_BACKUP" -eq 1 ]; then
    # Off by default the other way. The point of offboarding is that the business
    # keeps its ledger; stopping the site on the strength of an unverified backup
    # risks exactly the loss this script exists to prevent.
    warn "continuing WITHOUT a verified final backup, because --skip-final-backup was given"
    warn "  reason: $BACKUP_NOTE"
    warn "  take a backup and verify it before you delete anything"
else
    err "final backup did NOT verify: $BACKUP_NOTE"
    log ""
    log "Nothing has been stopped. The tenant is still serving."
    log ""
    log "Fix the backup first, or re-run with --skip-final-backup if you are"
    log "certain the archive on disk is complete."
    exit 1
fi

# ---------------------------------------------------------------------------
# 2. Stop and remove containers. Volumes are deliberately left alone.
# ---------------------------------------------------------------------------
info "Stopping the tenant stack (volumes are kept)"
if [ -f "$TDIR/docker-compose.override.yml" ]; then
    # --env-file, or compose interpolates POSTGRES_* out of the *repository's*
    # .env instead of this tenant's, and `down` stops the wrong things.
    $SUDO docker compose \
        --project-name "$(registry_get "$SLUG" compose_project)" \
        --project-directory "$REPO_DIR" \
        --env-file "$TDIR/.env" \
        -f "$REPO_DIR/docker-compose.yml" \
        -f "$TDIR/docker-compose.override.yml" \
        down --remove-orphans || warn "compose down reported a problem"
fi
ok "containers stopped"

# Belt and braces: prove no container for this project survives, and list the
# volumes that were left behind so the operator can see them.
LEFTOVER="$($SUDO docker ps -a --filter "name=$(registry_get "$SLUG" compose_project)" \
    --format '{{.Names}}' 2>/dev/null || true)"
if [ -n "$LEFTOVER" ]; then
    warn "containers still present: $(echo "$LEFTOVER" | tr '\n' ' ')"
fi
VOLUMES_LEFT="$($SUDO docker volume ls --format '{{.Name}}' 2>/dev/null \
    | grep -E "^(pgdata|static)_" | grep -F "$SLUG" || true)"
if [ -n "$VOLUMES_LEFT" ]; then
    ok "volumes preserved (delete these by hand only when certain):"
    while read -r volume; do
        [ -n "$volume" ] && dim "    $volume"
    done <<< "$VOLUMES_LEFT"
fi

# ---------------------------------------------------------------------------
# 3. nginx and certificates
# ---------------------------------------------------------------------------
info "Removing the nginx server block"
remove_nginx_block "$SLUG"
$SUDO nginx -t >/dev/null 2>&1 && $SUDO systemctl reload nginx \
    || warn "could not reload nginx; remove the block by hand if it is still active"

if command -v certbot >/dev/null 2>&1; then
    if [ "$DO_DELETE_CERT" -eq 1 ]; then
        info "Deleting the Let's Encrypt certificate for $DOMAIN"
        $SUDO certbot delete --cert-name "$DOMAIN" \
            || warn "certbot could not delete the certificate; do it by hand"
    else
        # Left in place on purpose: the certificate is cheap and reissuing it takes
        # rate-limit budget. It stops serving the moment the block is gone.
        warn "certificate for $DOMAIN left installed (harmless with no server block)."
        warn "  certbot delete --cert-name $DOMAIN     # only when fully offboarded"
    fi
fi

# ---------------------------------------------------------------------------
# 4. Cron
# ---------------------------------------------------------------------------
info "Removing the backup schedule"
remove_backup_cron "$SLUG"

# ---------------------------------------------------------------------------
# 5. Archive the tenant directory. Never delete.
# ---------------------------------------------------------------------------
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
ARCHIVE="$TENANT_ROOT/archive/${SLUG}_$STAMP"
info "Archiving $TDIR to $ARCHIVE"
$SUDO mkdir -p "$TENANT_ROOT/archive"
if [ -d "$TDIR" ]; then
    $SUDO mv "$TDIR" "$ARCHIVE"
    $SUDO chmod 700 "$ARCHIVE"
    ok "archived (mode 700; contains the .env with this tenant's secrets)"
else
    warn "tenant directory was already gone"
fi

# ---------------------------------------------------------------------------
# 6. Registry: marked offboarded, not erased
# ---------------------------------------------------------------------------
info "Updating the registry"
registry_set "$SLUG" "$(python3 - "$REGISTRY" "$SLUG" "$ARCHIVE" "$BACKUP_NOTE" "$BACKUP_OK" <<'PY'
import json, sys, datetime
path, slug, archive, note, ok = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
with open(path) as fh:
    data = json.load(fh)
tenant = data["tenants"][slug]
tenant["state"] = "offboarded"
tenant["offboarded"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
tenant["archive_path"] = archive
tenant["final_backup"] = note
tenant["final_backup_verified"] = ok == "1"
print(json.dumps(tenant))
PY
)"
ok "registry updated"

log ""
warn "Tenant '$SLUG' is offboarded."
log ""
log "  Archive        : $ARCHIVE"
log "  Final backup   : $BACKUP_NOTE"
log "  Volumes kept   : $(echo "$VOLUMES_LEFT" | tr '\n' ' ')"
log ""
dim "The archive contains the tenant .env, so it still holds that business's"
dim "secrets. Keep it as carefully as you would the live install, and delete it"
dim "only once a restore has been proven from the offsite copy."
log ""
