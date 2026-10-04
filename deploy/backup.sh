#!/bin/sh
# Take a compressed backup of the hotspot database and prune old ones.
#
# WHY THIS EXISTS
# The `pgdata` volume is the only copy of the payment ledger, the voucher
# ledger, the audit log and the FreeRADIUS tables. The pre-launch security audit
# found no backup mechanism anywhere in the project: no script, no cron, no
# Celery task, no documented procedure. A host disk failure, an accidental
# `docker compose down -v`, or `migrate radius zero` would be unrecoverable.
#
# WHAT IT DOES NOT DO
# It does not copy the dump off the machine. A backup on the same disk as the
# database is not a backup. Copy BACKUP_DIR to another host or to object storage
# on a schedule, and run this from cron if you want it unattended:
#
#   deploy/backup.sh >> /var/log/hotspot-backup.log 2>&1
#
# USAGE
#   deploy/backup.sh                    # one dump into deploy/backups/
#   BACKUP_DIR=/mnt/usb deploy/backup.sh
#   BACKUP_DAYS=30 deploy/backup.sh
#
# RESTORE
# See the "Backup and restore" section of the README, which also lists the
# one-off steps this script cannot do for you (stopping writers, re-applying the
# FreeRADIUS grants). Short version:
#
#   docker compose stop web worker beat
#   docker compose cp deploy/backups/hotspot-YYYY-MM-DD-HHMM.dump db:/tmp/r.dump
#   docker compose exec -T db pg_restore -U hotspot -d hotspot --clean --if-exists \
#       --no-owner --no-acl /tmp/r.dump
#   docker compose start web worker beat
#   psql -f deploy/postgres/radius_role.sql      # grants do not survive --clean
set -eu

BACKUP_DIR="${BACKUP_DIR:-$(dirname "$0")/backups}"
KEEP_DAYS="${BACKUP_DAYS:-14}"
PGUSER="${POSTGRES_USER:-hotspot}"
PGDATABASE="${POSTGRES_DB:-hotspot}"
STAMP="$(date +%Y-%m-%d-%H%M)"

CONTAINER_DUMP="/tmp/hotspot-$STAMP.dump"
DUMP="$BACKUP_DIR/hotspot-$STAMP.dump"
TMP="$DUMP.tmp"

mkdir -p "$BACKUP_DIR"

# Custom format (-Fc) so pg_restore can restore selectively and skip the
# expensive index rebuild that a plain SQL dump forces.
#
# The dump is written to a path inside the container and then copied out rather
# than piped through a shell redirect: a redirect from `docker compose exec` is
# binary-safe in POSIX sh but not everywhere this might run, and a truncated or
# mangled dump is worse than no dump because it looks like a backup.
#
# radacct is deliberately NOT excluded, even though it is the largest table.
# Excluding it was tried and rejected: the radius reply/check views reference
# radacct, so restoring without it fails with "relation public.radacct does not
# exist" and leaves a schema that is subtly incomplete. A backup you cannot
# restore cleanly is not a backup. If the dump grows too large to move, take a
# separate radacct-only dump on a slower cycle and keep this one complete.
docker compose exec -T db pg_dump \
    -U "$PGUSER" -d "$PGDATABASE" \
    -Fc --no-owner --no-acl \
    -f "$CONTAINER_DUMP"

# Read the table of contents back before trusting the file. A backup nobody has
# verified is a hypothesis, not a backup.
if ! docker compose exec -T db pg_restore --list "$CONTAINER_DUMP" > /dev/null; then
    echo "ERROR: the dump could not be read back. Investigate; do not keep this file." >&2
    docker compose exec -T db rm -f "$CONTAINER_DUMP"
    exit 1
fi

docker compose cp "db:$CONTAINER_DUMP" "$TMP"
docker compose exec -T db rm -f "$CONTAINER_DUMP"

# Only now does it become a real backup, under its final name.
mv "$TMP" "$DUMP"

echo "==> Wrote $DUMP ($(du -h "$DUMP" | cut -f1))"

# Fail loudly if the copy back out was corrupted in transit.
if ! docker compose cp "$DUMP" "db:/tmp/verify.dump" > /dev/null 2>&1; then
    echo "ERROR: could not verify $DUMP. Treat it as failed." >&2
    exit 1
fi
docker compose exec -T db pg_restore --list /tmp/verify.dump > /dev/null
docker compose exec -T db rm -f /tmp/verify.dump

# Prune. -mtime +N keeps N full days plus today's, so pruning never races a
# dump that is still being written. Stale .tmp files from a killed run go too.
find "$BACKUP_DIR" -name 'hotspot-*.dump' -mtime "+$KEEP_DAYS" -print -delete
find "$BACKUP_DIR" -name 'hotspot-*.dump.tmp' -mtime "+1" -print -delete

echo "==> Verified readable. Copy $BACKUP_DIR off this machine."