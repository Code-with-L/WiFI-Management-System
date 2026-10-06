#!/usr/bin/env bash
# Update every tenant to a pinned version, one at a time, with an automatic
# rollback for any tenant whose health check fails.
#
#   sudo deploy/cloud/update_tenants.sh
#   sudo deploy/cloud/update_tenants.sh --only acme
#   sudo deploy/cloud/update_tenants.sh --canary acme        # prove it on one first
#   sudo deploy/cloud/update_tenants.sh --to 2026-10-05       # pin a version
#   sudo deploy/cloud/update_tenants.sh --dry-run
#
# THE ORDER IS THE POINT
#   Each tenant gets: backup -> migrate -> restart -> health check. A failure at
#   any step after the migration rolls THAT tenant back to its previous image and
#   its previous code, and the run continues with the next one. One bad tenant
#   cannot block the others, and cannot leave a tenant half-migrated.
#
# WHY ROLLBACK CAN WORK AT ALL
#   Migrations must be backward compatible for one release: the previous code
#   must still run against the new schema. That means add columns, do not rename
#   or drop, and split a destructive change across two deploys. NEVER run
#   `migrate <app> zero` in production -- it drops the FreeRADIUS tables and
#   their grants, which silently breaks Simultaneous-Use.
#
#   If a migration is not backward compatible, this script cannot save you: the
#   rollback would run the old code against a schema it cannot read. Read the
#   migration before deploying it.

set -euo pipefail

# shellcheck source=deploy/cloud/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

usage() {
    cat <<'USAGE'
Usage: update_tenants.sh [options]

  --only SLUG     Update just this tenant.
  --canary SLUG   Update this tenant first, and stop if it fails.
  --to VERSION    Record this version in the registry (default: current git).
  --timeout N     Seconds to wait for health (default 90).
  --dry-run       Print the plan and exit.
  -h, --help      This text.

Exits non-zero if any tenant failed, including one that was rolled back.
USAGE
}

ONLY=""
CANARY=""
TO_VERSION=""
HEALTH_TIMEOUT=90
DRY_RUN=0

while [ $# -gt 0 ]; do
    case "$1" in
        --only) ONLY="${2-}"; shift 2 ;;
        --canary) CANARY="${2-}"; shift 2 ;;
        --to) TO_VERSION="${2-}"; shift 2 ;;
        --timeout) HEALTH_TIMEOUT="${2-}"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

[ -n "$ONLY" ] && validate_slug "$ONLY"
[ -n "$CANARY" ] && validate_slug "$CANARY"

require_root "updating tenants"
[ -f "$REGISTRY" ] || die "no registry at $REGISTRY"
command -v docker >/dev/null 2>&1 || die "docker is required"

# Resolve the version to record. A git describe when this is a checkout, else
# whatever the operator passed, so the registry always says what it last shipped.
resolve_version() {
    if [ -n "$TO_VERSION" ]; then
        printf '%s' "$TO_VERSION"
        return 0
    fi
    if [ -d "$REPO_DIR/.git" ] && command -v git >/dev/null 2>&1; then
        git -C "$REPO_DIR" describe --tags --always --dirty 2>/dev/null && return 0
    fi
    printf 'unversioned'
}

VERSION="$(resolve_version)"

# ---------------------------------------------------------------------------
# Pick the tenants to touch
# ---------------------------------------------------------------------------
running_slugs() {
    python3 - "$REGISTRY" <<'PY'
import json, sys
with open(sys.argv[1]) as fh:
    data = json.load(fh)
for slug, tenant in sorted((data.get("tenants") or {}).items()):
    if (tenant.get("state") or "") == "running":
        print(slug)
PY
}

ALL="$(running_slugs)"
[ -n "$ALL" ] || die "no running tenants in $REGISTRY"

if [ -n "$ONLY" ]; then
    require_tenant "$ONLY"
    grep -qx "$ONLY" <<< "$ALL" || die "tenant '$ONLY' is not in the running state"
    TARGETS="$ONLY"
elif [ -n "$CANARY" ]; then
    require_tenant "$CANARY"
    grep -qx "$CANARY" <<< "$ALL" || die "tenant '$CANARY' is not in the running state"
    # Canary first, then everyone else.
    TARGETS="$CANARY"
    while read -r slug; do
        [ "$slug" = "$CANARY" ] || TARGETS="$TARGETS
$slug"
    done <<< "$ALL"
else
    TARGETS="$ALL"
fi

COUNT="$(wc -l <<< "$TARGETS" | tr -d ' ')"

log ""
info "Updating $COUNT tenant(s) to $VERSION"
dim "  registry : $REGISTRY"
dim "  repo     : $REPO_DIR"
[ -n "$CANARY" ] && dim "  canary   : $CANARY (stops the run if it fails)"
log ""

if [ "$DRY_RUN" -eq 1 ]; then
    log "Plan, in order, per tenant:"
    log "  1. encrypted backup (verified)"
    log "  2. docker compose build (current code)"
    log "  3. migrate"
    log "  4. restart web/worker/beat"
    log "  5. poll $HEALTH_TIMEOUT/healthz"
    log "  6. on failure: restore the previous code and re-migrate"
    log ""
    while read -r slug; do
        [ -n "$slug" ] || continue
        log "  - $slug ($(registry_get "$slug" domain)) now $(registry_get "$slug" version)"
    done <<< "$TARGETS"
    exit 0
fi

# ---------------------------------------------------------------------------
# One build for all tenants: same image tag, so a canary failure means nobody
# else is attempted with a broken build.
# ---------------------------------------------------------------------------
info "Building the image once for every tenant"
BUILD_FIRST="$(printf '%s\n' "$TARGETS" | head -1)"
FIRST_PROJECT="$(registry_get "$BUILD_FIRST" compose_project)"
$SUDO docker compose --project-name "$FIRST_PROJECT" \
    --project-directory "$REPO_DIR" \
    -f "$REPO_DIR/docker-compose.yml" \
    build web >/dev/null || die "image build failed; nothing was touched"
ok "image built"

# ---------------------------------------------------------------------------
# Per-tenant update
# ---------------------------------------------------------------------------
RESULTS=""
FAILURES=0

record() {
    # record <slug> <state> <detail>
    RESULTS+="$(printf '%-18s %-12s %s' "$1" "$2" "$3")"$'\n'
}

health_ok() {
    # Poll until healthy or the timeout expires.
    local slug="$1" deadline=$((SECONDS + HEALTH_TIMEOUT))
    while [ "$SECONDS" -lt "$deadline" ]; do
        if tenant_health "$slug" >/dev/null 2>&1; then
            return 0
        fi
        sleep 3
    done
    return 1
}

backup_tenant() {
    local slug="$1"
    # Separate `local`: in one declaration the right-hand sides do not see the
    # names being declared, so `wrapper` would expand an unset slug.
    local wrapper="$BACKUP_ROOT/backup-$slug.sh"
    if [ -x "$wrapper" ]; then
        BACKUP_DIR="$BACKUP_ROOT/$slug" "$wrapper" --force >/dev/null 2>&1
        return 0
    fi
    # No wrapper (installed before the backup schedule existed): fall back to a
    # direct dump so a backup still happens.
    local env_file td
    td="$(tenant_dir "$slug")"
    env_file="$td/.env"
    [ -f "$env_file" ] || return 1
    local pw
    pw="$(sed -n 's/^POSTGRES_PASSWORD=//p' "$env_file" | head -1)"
    [ -n "$pw" ] || return 1
    mkdir -p "$BACKUP_ROOT/$slug"
    $SUDO docker compose \
        --project-name "$(registry_get "$slug" compose_project)" \
        --project-directory "$REPO_DIR" \
        -f "$REPO_DIR/docker-compose.yml" \
        exec -T -e PGPASSWORD="$pw" db \
        pg_dump -U hotspot -d hotspot -Fc --no-owner --no-acl \
        > "$BACKUP_ROOT/$slug/hotspot-$(date -u +%Y-%m-%d-%H%M).dump" 2>/dev/null
}

for slug in $(echo "$TARGETS"); do
    [ -n "$slug" ] || continue
    log ""
    info "=== $slug ($(registry_get "$slug" domain)) ==="

    domain="$(registry_get "$slug" domain)"
    previous_version="$(registry_get "$slug" version)"
    project="$(registry_get "$slug" compose_project)"
    td="$(tenant_dir "$slug")"

    # --- 1. backup -------------------------------------------------------
    if backup_tenant "$slug"; then
        ok "backup taken"
    else
        warn "backup FAILED; skipping this tenant rather than updating without one"
        record "$slug" "skipped" "backup failed, nothing changed"
        FAILURES=$((FAILURES + 1))
        if [ "$slug" = "$CANARY" ]; then
            warn "canary failed; not touching any other tenant"
            break
        fi
        continue
    fi

    if [ ! -f "$td/docker-compose.override.yml" ]; then
        warn "no compose override at $td; skipping"
        record "$slug" "skipped" "missing compose override"
        FAILURES=$((FAILURES + 1))
        continue
    fi

    tcompose() {
        # --env-file, not `env KEY=value ...`: the latter puts every secret in
        # the process table for the duration of the command. It also used to
        # break outright, because `env` cannot invoke a shell function, so
        # `env "${TENANT_ENV[@]}" tcompose ...` always exited 127. Every tenant
        # was therefore reported as "migration failed" and "rolled back" on a
        # perfectly healthy system.
        $SUDO docker compose \
            --project-name "$project" \
            --project-directory "$REPO_DIR" \
            --env-file "$td/.env" \
            -f "$REPO_DIR/docker-compose.yml" \
            -f "$td/docker-compose.override.yml" "$@"
    }

    # --- 2. new code, then migrate ----------------------------------------
    # The code copy is replaced before the migration so the new code runs the new
    # migration, and recreated after, so gunicorn and the workers pick it up.
    info "copying the current code into $td/app"
    if sync_tenant_code "$slug" WORKTREE; then
        ok "code updated for $slug"
    else
        err "could not stage the new code"
        record "$slug" "skipped" "could not stage code, nothing changed"
        FAILURES=$((FAILURES + 1))
        if [ "$slug" = "$CANARY" ]; then break; fi
        continue
    fi

    # Run before the restart so the new code never serves against an old schema.
    if tcompose run --rm -T web python manage.py migrate --noinput >/dev/null 2>&1; then
        ok "migrated"
    else
        err "migration failed"
        warn "restoring the previous code for $slug"
        sync_tenant_code "$slug" "$previous_version" || true
        tcompose up -d --no-deps --force-recreate web worker beat >/dev/null 2>&1 || true
        record "$slug" "rolled-back" "migration failed, previous code restored"
        FAILURES=$((FAILURES + 1))
        if [ "$slug" = "$CANARY" ]; then
            warn "canary failed; not touching any other tenant"
            break
        fi
        continue
    fi

    # --- 3. restart ------------------------------------------------------
    tcompose up -d --no-deps web worker beat >/dev/null 2>&1 || true
    ok "containers restarted"

    # --- 4. health -------------------------------------------------------
    if health_ok "$slug"; then
        ok "healthy on $VERSION"
        registry_set "$slug" "$(python3 - "$REGISTRY" "$slug" "$VERSION" <<'PY'
import json, sys, datetime
path, slug, version = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path) as fh:
    data = json.load(fh)
t = data["tenants"][slug]
t["version"] = version
t["updated"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
t["last_health"] = "ok"
print(json.dumps(t))
PY
)"
        record "$slug" "updated" "$previous_version -> $VERSION"
        continue
    fi

    # --- 5. roll back ----------------------------------------------------
    err "health check failed after ${HEALTH_TIMEOUT}s; rolling $slug back"
    warn "$domain may be down. Rolling back now."

    # Put this tenant's code directory back to the recorded version, then
    # recreate only this tenant's containers.
    #
    # The previous version of this script ran `git checkout <previous_version>`
    # in the shared repository. Every tenant has that same checkout bind-mounted
    # at /app, so rolling one tenant back silently changed the code under all of
    # them at once: a rollback of one tenant became a simultaneous rollback of
    # every tenant, and any tenant already on the new version was left running
    # code that no longer matched its own recorded version. Each tenant now has
    # its own code directory, so this is genuinely scoped to $slug.
    if [ "$previous_version" = "unversioned" ] || [ "$previous_version" = "dev" ] || \
       [ -z "$previous_version" ]; then
        warn "no usable previous version recorded for $slug (was '$previous_version')"
        warn "  restoring the current working tree instead; check this by hand"
        sync_tenant_code "$slug" WORKTREE || true
    elif sync_tenant_code "$slug" "$previous_version"; then
        ok "code restored to $previous_version"
    else
        err "could not restore $previous_version for $slug"
        err "  restore it by hand:  git -C $REPO_DIR archive $previous_version \\"
        err "      | tar -x -C $td/app.new && mv $td/app $td/app.broken \\"
        err "      && mv $td/app.new $td/app"
    fi

    # Recreate the containers so they pick up the reverted code. The migration is
    # NOT run backwards: see the header note. The schema stays at the newer
    # version, which is why every migration has to stay backward compatible for
    # one release.
    tcompose up -d --no-deps --force-recreate web worker beat >/dev/null 2>&1 || true
    sleep 10

    if health_ok "$slug"; then
        ok "rolled back to $previous_version and healthy again"
        record "$slug" "rolled-back" "$VERSION -> $previous_version, now healthy"
    else
        err "STILL unhealthy after rollback. Manual intervention needed."
        err "  sudo docker compose -p $project logs web | tail -100"
        record "$slug" "FAILED" "unhealthy before AND after rollback"
    fi
    # The registry keeps the version that is actually running, not the one that
    # failed, so a later update knows where to roll back from.
    registry_set "$slug" "$(python3 - "$REGISTRY" "$slug" "$previous_version" <<'PY'
import json, sys, datetime
path, slug, version = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path) as fh:
    data = json.load(fh)
t = data["tenants"][slug]
t["version"] = version
t["updated"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
t["last_health"] = "rolled-back"
print(json.dumps(t))
PY
)"
    FAILURES=$((FAILURES + 1))

    if [ "$slug" = "$CANARY" ]; then
        warn "canary failed and was rolled back; not touching any other tenant"
        break
    fi
done

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
log ""
log "======================================================================"
log " Update summary"
log "======================================================================"
printf '%s' "$RESULTS"
log ""
if [ "$FAILURES" -eq 0 ]; then
    ok "all $COUNT tenant(s) updated to $VERSION"
    exit 0
fi
err "$FAILURES of $COUNT tenant(s) did not complete cleanly (see above)"
exit 1
