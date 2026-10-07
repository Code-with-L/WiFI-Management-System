#!/bin/sh
# Prove a backup can actually be restored. Reports PASS or FAIL and exits non-zero
# on failure so cron and CI can act on it.
#
# A backup you have never restored is a hypothesis. This script takes an artifact
# (optionally the newest one offsite), decrypts it, restores it into a THROWAWAY
# database, and then checks that the database it produced is actually usable:
#
#   1. pg_restore completes with no errors
#   2. every table the application needs is present
#   3. the tables that matter for money are readable and queryable
#   4. row counts are reported, so a silently empty restore is visible
#
# It never touches the live database. The scratch database is dropped at the end,
# including on failure.
#
# USAGE
#   deploy/restore_drill.sh                                  # newest local artifact
#   deploy/restore_drill.sh --artifact hotspot-2026-10-04-0317.dump.age
#   deploy/restore_drill.sh --from-offsite                   # fetch newest offsite first
#   deploy/restore_drill.sh --from-offsite hotspot-2026-10-04-0317.dump.age
#
# Environment:
#   BACKUP_DIR            where local artifacts live          (deploy/backups)
#   BACKUP_RCLONE_REMOTE  rclone remote, for --from-offsite
#   BACKUP_SSH_TARGET     scp target, for --from-offsite
#   BACKUP_AGE_IDENTITY_FILE  age identity, required to decrypt an .age artifact
#   BACKUP_GPG_PASSPHRASE(_FILE)  for a .gpg artifact
#   PGUSER / PGDATABASE   credentials; PGDATABASE is never written to
set -eu

BACKUP_DIR="${BACKUP_DIR:-$(dirname "$0")/backups}"
# Absolute, because the script may be invoked from any working directory and a
# relative path here silently doubles up when joined with a basename.
case "$BACKUP_DIR" in
    /*) ;;
    *) BACKUP_DIR="$(cd "$(dirname "$BACKUP_DIR")" 2>/dev/null && pwd)/$(basename "$BACKUP_DIR")" ;;
esac
PGUSER="${POSTGRES_USER:-hotspot}"
SCRATCH="${RESTORE_DRILL_DB:-hotspot_restore_drill}"

ARTIFACT=""
FROM_OFFSITE=0
FETCHED=""
while [ $# -gt 0 ]; do
    case "$1" in
        --artifact) ARTIFACT="${2:-}"; shift 2 ;;
        --from-offsite)
            FROM_OFFSITE=1
            if [ -n "${2:-}" ] && [ "${2#-}" = "$2" ]; then ARTIFACT="$2"; shift 2; else shift 1; fi
            ;;
        -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done

log()  { echo "==> $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

# Tables the application cannot run without. A restore missing any of these is
# not a usable restore, however clean pg_restore's exit code was.
REQUIRED_TABLES="billing_invoice billing_invoiceitem payments_payment vouchers_voucher billing_auditlog customers_customer radcheck radacct"

cleanup() {
    log "Dropping the scratch database $SCRATCH"
    docker compose exec -T db psql -U "$PGUSER" -d postgres \
        -c "DROP DATABASE IF EXISTS $SCRATCH;" > /dev/null 2>&1 || true
    [ -n "$FETCHED" ] && rm -f "$FETCHED"
    return 0
}
trap cleanup EXIT

# ---------------------------------------------------------------------------
# 1. obtain the artifact
# ---------------------------------------------------------------------------
if [ "$FROM_OFFSITE" -eq 1 ]; then
    if [ -n "${BACKUP_RCLONE_REMOTE:-}" ]; then
        command -v rclone > /dev/null 2>&1 || fail "rclone not installed"
        if [ -z "$ARTIFACT" ]; then
            ARTIFACT=$(rclone lsf "$BACKUP_RCLONE_REMOTE" --files-only 2>/dev/null \
                | grep -E '^hotspot-.*\.dump(\.age|\.gpg)?$' | sort -r | head -1)
        fi
        [ -n "$ARTIFACT" ] || fail "no artifact found on $BACKUP_RCLONE_REMOTE"
        FETCHED="$BACKUP_DIR/.drill-$ARTIFACT"
        mkdir -p "$BACKUP_DIR"
        log "Fetching $ARTIFACT from $BACKUP_RCLONE_REMOTE"
        rclone copyto "$BACKUP_RCLONE_REMOTE/$ARTIFACT" "$FETCHED" \
            || fail "could not fetch $ARTIFACT"
    elif [ -n "${BACKUP_SSH_TARGET:-}" ]; then
        if [ -z "$ARTIFACT" ]; then
            ARTIFACT=$(ssh "${BACKUP_SSH_TARGET%%:*}" \
                "ls -1 '${BACKUP_SSH_TARGET#*:}' 2>/dev/null | grep -E '^hotspot-.*\.dump(\.age|\.gpg)?$' | sort -r | head -1")
        fi
        [ -n "$ARTIFACT" ] || fail "no artifact found on $BACKUP_SSH_TARGET"
        FETCHED="$BACKUP_DIR/.drill-$ARTIFACT"
        mkdir -p "$BACKUP_DIR"
        log "Fetching $ARTIFACT from $BACKUP_SSH_TARGET"
        scp -q "${BACKUP_SSH_TARGET%%:*}:${BACKUP_SSH_TARGET#*:}/$ARTIFACT" "$FETCHED" \
            || fail "could not fetch $ARTIFACT"
    else
        fail "--from-offsite needs BACKUP_RCLONE_REMOTE or BACKUP_SSH_TARGET"
    fi
    SOURCE="$FETCHED"
else
    if [ -z "$ARTIFACT" ]; then
        # Newest artifact by name, which is a timestamp, so sorting by name is
        # sorting by age.
        #
        # The glob is safe here even though shellcheck suggests find -print0:
        # every artifact in this directory is written by deploy/backup.sh as
        # hotspot-YYYY-MM-DD-HHMM.dump with an optional .age or .gpg suffix, so
        # there is no space or newline to mis-split. An attacker who could
        # already write into the backup directory could do considerably worse
        # than confuse this listing.
        # shellcheck disable=SC2011
        ARTIFACT=$(ls -1 "$BACKUP_DIR"/hotspot-*.dump "$BACKUP_DIR"/hotspot-*.dump.age \
                        "$BACKUP_DIR"/hotspot-*.dump.gpg 2>/dev/null \
                   | xargs -r -n1 basename 2>/dev/null | sort -r | head -1)
    fi
    [ -n "$ARTIFACT" ] || fail "no backup artifact in $BACKUP_DIR (run deploy/backup.sh first)"
    case "$ARTIFACT" in
        /*) SOURCE="$ARTIFACT" ;;
        *)  SOURCE="$BACKUP_DIR/$ARTIFACT" ;;
    esac
fi

[ -f "$SOURCE" ] || fail "artifact not found: $SOURCE"
log "Artifact: $SOURCE ($(du -h "$SOURCE" | cut -f1))"

# ---------------------------------------------------------------------------
# 2. decrypt
# ---------------------------------------------------------------------------
PLAIN="$BACKUP_DIR/.drill-plain.dump"
case "$SOURCE" in
    *.age)
        command -v age > /dev/null 2>&1 || fail "age not installed"
        [ -n "${BACKUP_AGE_IDENTITY_FILE:-}" ] \
            || fail "decrypting an .age artifact needs BACKUP_AGE_IDENTITY_FILE"
        log "Decrypting with age"
        age -d -i "$BACKUP_AGE_IDENTITY_FILE" -o "$PLAIN" "$SOURCE" \
            || fail "age decryption failed (wrong or missing identity?)"
        ;;
    *.gpg)
        command -v gpg > /dev/null 2>&1 || fail "gpg not installed"
        log "Decrypting with gpg"
        if [ -n "${BACKUP_GPG_PASSPHRASE_FILE:-}" ]; then
            gpg --batch --yes --quiet --passphrase-file "$BACKUP_GPG_PASSPHRASE_FILE" \
                -o "$PLAIN" -d "$SOURCE" || fail "gpg decryption failed"
        elif [ -n "${BACKUP_GPG_PASSPHRASE:-}" ]; then
            gpg --batch --yes --quiet --pinentry-mode loopback \
                --passphrase "$BACKUP_GPG_PASSPHRASE" \
                -o "$PLAIN" -d "$SOURCE" || fail "gpg decryption failed"
        else
            gpg --batch --yes --quiet -o "$PLAIN" -d "$SOURCE" \
                || fail "gpg decryption failed"
        fi
        ;;
    *)
        log "Artifact is not encrypted; using it as-is (local development only)"
        PLAIN="$SOURCE"
        ;;
esac

# ---------------------------------------------------------------------------
# 3. restore into the scratch database
# ---------------------------------------------------------------------------
log "Restoring into scratch database $SCRATCH"
docker compose exec -T db psql -U "$PGUSER" -d postgres \
    -c "DROP DATABASE IF EXISTS $SCRATCH;" > /dev/null 2>&1 || true
docker compose exec -T db psql -U "$PGUSER" -d postgres \
    -c "CREATE DATABASE $SCRATCH;" > /dev/null \
    || fail "could not create the scratch database"

# Copy the dump into the container and restore from inside it. Piping a binary
# file through a shell heredoc is not reliable, and a truncated dump would show
# up as a mysterious restore failure rather than as the real problem.
docker compose cp "$PLAIN" "db:/tmp/drill.dump" > /dev/null 2>&1 \
    || fail "could not copy the dump into the db container"

# Capture stderr: pg_restore reports problems there and can still exit 0.
RESTORE_OUT=$(docker compose exec -T db pg_restore \
    -U "$PGUSER" -d "$SCRATCH" --no-owner --no-acl /tmp/drill.dump 2>&1) || true
docker compose exec -T db rm -f /tmp/drill.dump

if printf '%s' "$RESTORE_OUT" | grep -qiE '^pg_restore: (error|fatal)'; then
    printf '%s\n' "$RESTORE_OUT" >&2
    fail "pg_restore reported errors"
fi
log "pg_restore completed cleanly"

# ---------------------------------------------------------------------------
# 4. verify the result is actually usable
# ---------------------------------------------------------------------------
PRESENT=$(docker compose exec -T db psql -U "$PGUSER" -d "$SCRATCH" -tAc \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema='public';")
log "Tables present: $PRESENT"
if [ "${PRESENT:-0}" -lt 20 ]; then
    fail "only $PRESENT tables restored; expected the full schema"
fi

MISSING=""
for table in $REQUIRED_TABLES; do
    EXISTS=$(docker compose exec -T db psql -U "$PGUSER" -d "$SCRATCH" -tAc \
        "SELECT count(*) FROM information_schema.tables
          WHERE table_schema='public' AND table_name='$table';")
    [ "${EXISTS:-0}" = "1" ] || MISSING="$MISSING $table"
done
if [ -n "$MISSING" ]; then
    fail "required tables missing from the restore:$MISSING"
fi
log "All required tables present"

# Queryable, and report the counts. A restore that completes but yields empty
# money tables is exactly the failure this drill exists to catch.
TOTAL=0
for table in billing_invoice payments_payment vouchers_voucher customers_customer radacct; do
    COUNT=$(docker compose exec -T db psql -U "$PGUSER" -d "$SCRATCH" -tAc \
        "SELECT count(*) FROM $table;" 2>/dev/null | tr -d ' \r')
    [ -n "$COUNT" ] || fail "could not query $table after the restore"
    log "  $table = $COUNT"
    TOTAL=$((TOTAL + COUNT))
done

# The constraints that protect money must have come across too.
CONSTRAINTS=$(docker compose exec -T db psql -U "$PGUSER" -d "$SCRATCH" -tAc \
    "SELECT count(*) FROM pg_constraint WHERE conname LIKE 'billing_item_%';")
if [ "${CONSTRAINTS:-0}" -lt 2 ]; then
    fail "the billing CHECK constraints are missing; the dump predates them"
fi
log "Money constraints present ($CONSTRAINTS)"

if [ "$TOTAL" -eq 0 ]; then
    fail "the restore is empty: every table has zero rows. This is not a usable backup."
fi

echo
echo "PASS: $SOURCE restored into $SCRATCH cleanly, $PRESENT tables, $TOTAL rows across the money tables."

# Record that a drill happened, so `manage.py doctor` can report how long it is
# since one. The marker is what stops the backup check from permanently warning
# about a restore nobody has ever attempted, and the age is what makes an
# untested-for-a-year backup show up before it is needed.
MARKER="$BACKUP_DIR/.restore-drill-ok"
if printf '%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ) restored $SOURCE into $SCRATCH" \
    > "$MARKER"; then
    echo "Marked: $MARKER"
else
    echo "Note: could not write $MARKER (read-only BACKUP_DIR?), so the doctor" >&2
    echo "cannot report the age of this drill. The restore itself succeeded." >&2
fi