#!/bin/sh
# Take a backup of the hotspot database, encrypt it, and push it offsite.
#
# WHY THIS EXISTS
# The `pgdata` volume is the only copy of the payment ledger, the voucher ledger,
# the audit log and the FreeRADIUS tables. The pre-launch security audit found no
# backup mechanism anywhere in the project: no script, no cron, no Celery task, no
# documented procedure. A host disk failure or an accidental
# `docker compose down -v` would be unrecoverable.
#
# The three stages, and why each matters:
#   1. dump     - pg_dump in custom format. Written inside the container and
#                 copied out, because a shell redirect from `docker compose exec`
#                 is not binary-safe everywhere and a mangled dump that looks
#                 like a backup is worse than no dump.
#   2. encrypt  - age or gpg, keyed from the environment. A dump contains every
#                 customer phone number and voucher code, so it must not sit on
#                 the host unencrypted, and must not be readable from the backup
#                 destination either. The key is never stored in this repo.
#   3. push     - rclone or scp to a second location, then verified. An
#                 unverified upload is an assumption, not a backup.
#
# USAGE
#   deploy/backup.sh                       # dump + encrypt locally, push if configured
#   BACKUP_ENCRYPT=none deploy/backup.sh   # local dev only
#
# Environment (all optional; the script tells you what is missing):
#   BACKUP_DIR            where dumps are written        (deploy/backups)
#   BACKUP_DAYS           local copies to keep           (14)
#   BACKUP_KEEP_DAILY     offsite daily copies to keep   (7)
#   BACKUP_KEEP_WEEKLY    offsite weekly copies to keep  (4)
#   BACKUP_ENCRYPT        age | gpg | none                (age if a key is set)
#   BACKUP_AGE_RECIPIENT  age public recipient (age1...)
#   BACKUP_AGE_IDENTITY_FILE  path to the age identity, for decrypt/drill
#   BACKUP_GPG_RECIPIENT  gpg key id or email
#   BACKUP_GPG_PASSPHRASE gpg passphrase (or use BACKUP_GPG_PASSPHRASE_FILE)
#   BACKUP_RCLONE_REMOTE  rclone remote, e.g. "gdrive:hotspot-backups"
#   BACKUP_SSH_TARGET     scp target, e.g. "backup@10.0.0.9:/srv/backups"
#
# Schedule it from cron on the host; see the README.
#
# RESTORE - see deploy/restore_drill.sh and the README section "Backup and
# restore". Never restore over the live database without stopping the writers
# first.
set -eu

BACKUP_DIR="${BACKUP_DIR:-$(dirname "$0")/backups}"
KEEP_DAYS="${BACKUP_DAYS:-14}"
KEEP_DAILY="${BACKUP_KEEP_DAILY:-7}"
KEEP_WEEKLY="${BACKUP_KEEP_WEEKLY:-4}"
PGUSER="${POSTGRES_USER:-hotspot}"
PGDATABASE="${POSTGRES_DB:-hotspot}"
STAMP="$(date +%Y-%m-%d-%H%M)"
BASE="hotspot-$STAMP"

mkdir -p "$BACKUP_DIR"
RAW="$BACKUP_DIR/$BASE.dump"
TMP_RAW="$RAW.tmp"
CONTAINER_RAW="/tmp/$BASE.dump"

log() { echo "==> $*"; }
die() { echo "ERROR: $*" >&2; exit 1; }

# ---------------------------------------------------------------------------
# 1. dump
# ---------------------------------------------------------------------------
# radacct is NOT excluded, even though it is the largest table. Excluding it was
# tried and rejected: the radius reply/check views reference radacct, so
# restoring without it fails with "relation public.radacct does not exist" and
# leaves a subtly incomplete schema. A backup you cannot restore cleanly is not a
# backup. If the dump grows too large to move, take a separate radacct-only dump
# on a slower cycle and keep this one complete.
log "Dumping $PGDATABASE"
docker compose exec -T db pg_dump \
    -U "$PGUSER" -d "$PGDATABASE" \
    -Fc --no-owner --no-acl \
    -f "$CONTAINER_RAW"

# Read the table of contents back before trusting the file.
docker compose exec -T db pg_restore --list "$CONTAINER_RAW" > /dev/null \
    || { docker compose exec -T db rm -f "$CONTAINER_RAW"; die "dump could not be read back"; }

docker compose cp "db:$CONTAINER_RAW" "$TMP_RAW"
docker compose exec -T db rm -f "$CONTAINER_RAW"
mv "$TMP_RAW" "$RAW"

# Copy back and read again: catches corruption in transit, not just in pg_dump.
docker compose cp "$RAW" "db:/tmp/verify.dump" > /dev/null 2>&1 \
    || die "could not verify $RAW"
docker compose exec -T db pg_restore --list /tmp/verify.dump > /dev/null \
    || die "$RAW failed verification after copying"
docker compose exec -T db rm -f /tmp/verify.dump

log "Wrote $RAW ($(du -h "$RAW" | cut -f1))"

# ---------------------------------------------------------------------------
# 2. encrypt
# ---------------------------------------------------------------------------
# Explicitly prefer age when a recipient is configured, so a half-configured gpg
# setup cannot silently fall through to an unencrypted dump.
if [ -n "${BACKUP_AGE_RECIPIENT:-}" ]; then
    BACKUP_ENCRYPT="${BACKUP_ENCRYPT:-age}"
fi

case "${BACKUP_ENCRYPT:-}" in
    age)
        command -v age > /dev/null 2>&1 || die "BACKUP_ENCRYPT=age but age is not installed"
        [ -n "${BACKUP_AGE_RECIPIENT:-}" ] || die "BACKUP_ENCRYPT=age needs BACKUP_AGE_RECIPIENT"
        OUT="$BACKUP_DIR/$BASE.dump.age"
        log "Encrypting with age to $BACKUP_AGE_RECIPIENT"
        # -r encrypts to a recipient public key. The private key never touches
        # this host unless it is explicitly mounted for a restore drill.
        age -r "$BACKUP_AGE_RECIPIENT" -o "$OUT" "$RAW" || die "age encryption failed"
        # Verify by decrypting to /dev/null with the identity, when we have one.
        if [ -n "${BACKUP_AGE_IDENTITY_FILE:-}" ]; then
            age -d -i "$BACKUP_AGE_IDENTITY_FILE" "$OUT" > /dev/null \
                || die "encrypted file failed its own decrypt check"
        fi
        rm -f "$RAW"
        ARTIFACT="$OUT"
        ;;
    gpg)
        command -v gpg > /dev/null 2>&1 || die "BACKUP_ENCRYPT=gpg but gpg is not installed"
        [ -n "${BACKUP_GPG_RECIPIENT:-}" ] || die "BACKUP_ENCRYPT=gpg needs BACKUP_GPG_RECIPIENT"
        OUT="$BACKUP_DIR/$BASE.dump.gpg"
        log "Encrypting with gpg to $BACKUP_GPG_RECIPIENT"
        if [ -n "${BACKUP_GPG_PASSPHRASE_FILE:-}" ]; then
            gpg --batch --yes --quiet \
                --passphrase-file "$BACKUP_GPG_PASSPHRASE_FILE" \
                --recipient "$BACKUP_GPG_RECIPIENT" \
                --encrypt --output "$OUT" "$RAW" || die "gpg encryption failed"
        elif [ -n "${BACKUP_GPG_PASSPHRASE:-}" ]; then
            gpg --batch --yes --quiet --pinentry-mode loopback \
                --passphrase "$BACKUP_GPG_PASSPHRASE" \
                --recipient "$BACKUP_GPG_RECIPIENT" \
                --encrypt --output "$OUT" "$RAW" || die "gpg encryption failed"
        else
            gpg --batch --yes --quiet \
                --recipient "$BACKUP_GPG_RECIPIENT" \
                --encrypt --output "$OUT" "$RAW" || die "gpg encryption failed"
        fi
        rm -f "$RAW"
        ARTIFACT="$OUT"
        ;;
    none)
        ARTIFACT="$RAW"
        log "WARNING: writing an UNENCRYPTED dump. Fine for local development, not for a real deployment."
        ;;
    *)
        die "BACKUP_ENCRYPT must be one of: age, gpg, none (got '${BACKUP_ENCRYPT:-}')"
        ;;
esac

log "Artifact: $ARTIFACT ($(du -h "$ARTIFACT" | cut -f1))"

# ---------------------------------------------------------------------------
# 3. push offsite
# ---------------------------------------------------------------------------
UPLOADED=""
if [ -n "${BACKUP_RCLONE_REMOTE:-}" ]; then
    command -v rclone > /dev/null 2>&1 || die "BACKUP_RCLONE_REMOTE is set but rclone is not installed"
    log "Uploading to rclone remote $BACKUP_RCLONE_REMOTE"
    rclone copyto "$ARTIFACT" "$BACKUP_RCLONE_REMOTE/$(basename "$ARTIFACT")" \
        || die "rclone upload failed"
    # Verify by size, then by re-reading the remote's metadata. A zero-byte or
    # truncated object is the failure mode that matters.
    LOCAL_SIZE=$(wc -c < "$ARTIFACT" | tr -d ' ')
    REMOTE_SIZE=$(rclone size --json "$BACKUP_RCLONE_REMOTE/$(basename "$ARTIFACT")" 2>/dev/null \
        | sed -n 's/.*"bytes":\([0-9]*\).*/\1/p')
    [ "${REMOTE_SIZE:-0}" = "$LOCAL_SIZE" ] \
        || die "uploaded size $REMOTE_SIZE does not match local $LOCAL_SIZE"
    log "Upload verified ($REMOTE_SIZE bytes)"
    UPLOADED="$BACKUP_RCLONE_REMOTE"
elif [ -n "${BACKUP_SSH_TARGET:-}" ]; then
    command -v scp > /dev/null 2>&1 || die "BACKUP_SSH_TARGET is set but scp is not installed"
    log "Uploading to $BACKUP_SSH_TARGET"
    scp -q "$ARTIFACT" "$BACKUP_SSH_TARGET/" || die "scp upload failed"
    # Verify with a remote stat, so a truncated transfer is caught here rather
    # than during a restore.
    LOCAL_SIZE=$(wc -c < "$ARTIFACT" | tr -d ' ')
    REMOTE_SIZE=$(ssh "${BACKUP_SSH_TARGET%%:*}" \
        "wc -c < '${BACKUP_SSH_TARGET#*:}/$(basename "$ARTIFACT")'" 2>/dev/null | tr -d ' ')
    [ "${REMOTE_SIZE:-0}" = "$LOCAL_SIZE" ] \
        || die "uploaded size $REMOTE_SIZE does not match local $LOCAL_SIZE"
    log "Upload verified ($REMOTE_SIZE bytes)"
    UPLOADED="$BACKUP_SSH_TARGET"
else
    log "No offsite target configured (set BACKUP_RCLONE_REMOTE or BACKUP_SSH_TARGET)."
    log "The copy at $ARTIFACT is on the same disk as the database and is NOT a backup."
fi

# ---------------------------------------------------------------------------
# retention
# ---------------------------------------------------------------------------
# Local: age-based, simple.
find "$BACKUP_DIR" -name 'hotspot-*.dump' -mtime "+$KEEP_DAYS" -print -delete
find "$BACKUP_DIR" -name 'hotspot-*.dump.age' -mtime "+$KEEP_DAYS" -print -delete
find "$BACKUP_DIR" -name 'hotspot-*.dump.gpg' -mtime "+$KEEP_DAYS" -print -delete
# A .tmp left behind means a killed run; an hour is generous.
find "$BACKUP_DIR" -name '*.tmp' -mtime "+0" -print -delete

if [ -n "$UPLOADED" ]; then
    # Offsite: N daily plus N weekly, the standard 3-2-1-ish shape. Implemented by
    # walking newest-first and keeping the first KEEP_DAILY, then keeping one
    # extra per ISO week for KEEP_WEEKLY weeks. Week numbers come from the
    # filename date, so nothing depends on the remote's clock or timezone.
    if [ -n "${BACKUP_RCLONE_REMOTE:-}" ]; then
        log "Applying offsite retention (daily=$KEEP_DAILY weekly=$KEEP_WEEKLY)"
        rclone lsf "$BACKUP_RCLONE_REMOTE" --files-only 2>/dev/null \
        | grep -E '^hotspot-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{4}\.dump' \
        | sort -r \
        | awk -v daily="$KEEP_DAILY" -v weekly="$KEEP_WEEKLY" '
            BEGIN { d = 0; seen = "" }
            {
                # Filename form: hotspot-YYYY-MM-DD-HHMM.dump[.age|.gpg]
                split(substr($0, 10, 10), p, "-")
                ymd = p[1] p[2] p[3]
                iso = ""
                cmd = "date -u -d " ymd " +%G-%V 2>/dev/null"
                if ((cmd | getline iso) > 0) { close(cmd) }
                if (iso != "") { wk = iso } else { wk = "day-" substr(ymd, 1, 8) }
                if (d < daily) { d++; next }
                if (wk != seen) {
                    if (seen != "") { w++ }
                    if (w < weekly) { seen = wk; next }
                }
                print $0
            }' \
        | while IFS= read -r old; do
            [ -n "$old" ] || continue
            log "  pruning remote $old"
            rclone deletefile "$BACKUP_RCLONE_REMOTE/$old" 2>/dev/null || true
          done
    fi
    log "Offsite retention applied."
fi

log "Done. Restore drill: deploy/restore_drill.sh --artifact $(basename "$ARTIFACT")"