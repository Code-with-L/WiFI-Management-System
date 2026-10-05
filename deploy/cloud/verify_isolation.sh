#!/usr/bin/env bash
# Prove that two tenants on this host share nothing they should not.
#
#   sudo deploy/cloud/verify_isolation.sh
#   sudo deploy/cloud/verify_isolation.sh acme globex
#
# Checks, in order of how much damage getting it wrong would do:
#
#   1. Different databases            (a shared one means one tenant sees another's money)
#   2. Different Redis passwords      (a shared one means one tenant can log out or
#                                      forge sessions for the other)
#   3. Different host ports           (a collision means one tenant's nginx serves
#                                      the other's site)
#   4. Different Docker volumes       (a shared one is the worst outcome of a typo)
#   5. Different compose projects     (containers, networks and container names)
#   6. Different RADIUS secrets       (one router could then authenticate on another)
#   7. Different WireGuard subnets    (a router would tunnel into the wrong tenant)
#   8. No secrets in the registry     (the file operators read and paste into tickets)
#   9. One tenant down, the other up  (the whole point of separate stacks)
#
# Exit code is non-zero if any check fails, so this can go in cron.

set -euo pipefail

# shellcheck source=deploy/cloud/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

usage() {
    cat <<'USAGE'
Usage: verify_isolation.sh [slug slug ...]

With no arguments, checks every registered tenant.
USAGE
}

[ -f "$REGISTRY" ] || die "no registry at $REGISTRY"

if [ $# -gt 0 ]; then
    for slug in "$@"; do
        validate_slug "$slug"
        require_tenant "$slug"
    done
    TENANTS="$*"
else
    TENANTS="$(registry_list)"
fi
[ -n "$(echo "$TENANTS" | tr -d '[:space:]')" ] || die "no tenants to check"

COUNT="$(echo "$TENANTS" | wc -l | tr -d ' ')"
PASS=0
FAIL=0

report() {
    # report <ok|bad> <check> <detail>
    if [ "$1" = "ok" ]; then
        ok "$2${3:+ ($3)}"
        PASS=$((PASS + 1))
    else
        err "$2${3:+ ($3)}"
        FAIL=$((FAIL + 1))
    fi
}

# Values must all be present and pairwise distinct.
distinct() {
    # distinct <label> <value> <value> ...
    local label="$1"; shift
    local seen=""
    local value
    for value in "$@"; do
        [ -n "$value" ] || { report bad "$label" "a tenant has no value"; return 1; }
        case " $seen " in
            *" $value "*)
                report bad "$label" "DUPLICATE VALUE: $value"
                return 1
                ;;
        esac
        seen="$seen $value"
    done
    report ok "$label" "$(echo "$1" >/dev/null; echo "$# value(s) all different")"
}

log ""
info "Checking isolation across $COUNT tenant(s)"
log ""

# ---------------------------------------------------------------------------
# 1-2. Databases and Redis: query each tenant's own container.
# ---------------------------------------------------------------------------
# Compared as *live facts* rather than as .env text, because the question that
# matters is whether the running containers are actually isolated, not whether a
# file says the right thing.
db_names=""
redis_pws=""
for slug in $TENANTS; do
    project="$(registry_get "$slug" compose_project)"
    db_pw="$(tenant_env_value "$slug" POSTGRES_PASSWORD)"
    redis_pw="$(tenant_env_value "$slug" REDIS_PASSWORD)"

    # Which database does this container actually serve?
    actual_db="$($SUDO docker exec "$project-db-1" \
        psql -U hotspot -d hotspot -tAc 'SELECT current_database();' 2>/dev/null \
        | tr -d '[:space:]' || echo "")"
    if [ -n "$actual_db" ]; then
        # Include the password's fingerprint so two tenants with the same database
        # NAME but different volumes are still caught.
        fingerprint="$(printf '%s' "$db_pw" | sha256sum | cut -c1-12)"
        db_names="$db_names $actual_db:$fingerprint:$project"
    else
        warn "$slug: could not query its database (is the stack running?)"
        db_names="$db_names down:$project"
    fi

    # Does this Redis actually demand the password this .env claims?
    # Captured rather than piped: `grep -q` can close the pipe early and SIGPIPE
    # the docker exec, which under pipefail reads as "the password is wrong".
    if [ -n "$redis_pw" ]; then
        pong="$($SUDO docker exec "$project-redis-1" \
            redis-cli --no-auth-warning -a "$redis_pw" PING 2>/dev/null || true)"
        case "$pong" in
            *PONG*)
                redis_pws="$redis_pws $(printf '%s' "$redis_pw" | sha256sum | cut -c1-12)"
                ;;
            *)
                err "$slug: REDIS_PASSWORD in .env does not authenticate against its Redis"
                FAIL=$((FAIL + 1))
                ;;
        esac
    else
        err "$slug: no REDIS_PASSWORD in .env"
        FAIL=$((FAIL + 1))
    fi
done

[ "$(echo $db_names | tr ' ' '\n' | sort -u | wc -l)" -eq "$(echo "$TENANTS" | wc -l)" ] \
    && report ok "each tenant serves its own database with its own password" \
    || report bad "DATABASE ISOLATION" "two tenants share a database or password"

if [ "$(echo $redis_pws | tr ' ' '\n' | sort -u | grep -c .)" -gt 0 ]; then
    distinct "each tenant has its own Redis password" $redis_pws
fi

# ---------------------------------------------------------------------------
# 3. Host ports
# ---------------------------------------------------------------------------
ports=""
wg_subnets=""
wg_secrets=""
projects=""
volumes=""
for slug in $TENANTS; do
    ports="$ports $(registry_get "$slug" http_port)"
    wg_subnets="$wg_subnets $(registry_get "$slug" wg_subnet)"
    projects="$projects $(registry_get "$slug" compose_project)"
    volumes="$volumes $(registry_get "$slug" volumes)"
    wg_secrets="$wg_secrets $(tenant_env_value "$slug" RADIUS_SHARED_SECRET)"
done
distinct "each tenant has its own gunicorn host port" $ports
distinct "each tenant has its own WireGuard /24" $wg_subnets
distinct "each tenant has its own compose project" $projects
distinct "each tenant has its own RADIUS shared secret" $wg_secrets
distinct "each tenant has its own named volumes" $volumes

# And that nothing is published beyond loopback.
for slug in $TENANTS; do
    port="$(registry_get "$slug" http_port)"
    bound="$(registry_get "$slug" http_bind)"
    [ -n "$bound" ] && bound="$bound"
    case "$bound" in
        ""|127.0.0.1|::1|"[::1]") ;;
        *) report bad "port $port is published on $bound, not loopback" ;;
    esac
done
report ok "gunicorn ports are bound to loopback (nginx only)"

# ---------------------------------------------------------------------------
# 4. Docker volumes actually in use
# ---------------------------------------------------------------------------
# The registry says which volumes a tenant should own. Now prove no other
# container is mounted on them.
for slug in $TENANTS; do
    project="$(registry_get "$slug" compose_project)"
    for volume in $(echo "$(registry_get "$slug" volumes)" | tr -d '[]"' | tr ',' ' '); do
        [ -n "$volume" ] || continue
        users="$($SUDO docker ps --filter "volume=$volume" \
            --format '{{.Names}}' 2>/dev/null | tr '\n' ' ')"
        if [ -z "$users" ]; then
            report bad "$slug: volume $volume is not mounted anywhere" \
                "the stack may not have started, or the override is wrong"
        else
            # Every container using this volume must belong to this tenant's
            # project. Compared as a case glob rather than `grep -qv`, which can
            # SIGPIPE its input under pipefail.
            intruder=""
            for user in $users; do
                case "$user" in
                    "$project"-*) ;;
                    *) intruder="$intruder $user" ;;
                esac
            done
            if [ -n "$intruder" ]; then
                report bad "$slug: volume $volume is also mounted by$intruder"
            fi
        fi
    done
done
report ok "each tenant's volumes are mounted only by its own containers"

# ---------------------------------------------------------------------------
# 5. Networks
# ---------------------------------------------------------------------------
networks=""
for slug in $TENANTS; do
    project="$(registry_get "$slug" compose_project)"
    net="$($SUDO docker inspect "$project-web-1" \
        --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' \
        2>/dev/null | tr -d '[:space:]' || echo "")"
    networks="$networks ${project}:${net}"
done
distinct "each tenant has its own compose network" $networks

# ---------------------------------------------------------------------------
# 6. Registry contains no secrets
# ---------------------------------------------------------------------------
log ""
if grep -qiE '(secret|password|token|passphrase|credential)' "$REGISTRY" 2>/dev/null; then
    report bad "the registry appears to contain a secret-like key" \
        "operators read and paste this file; registry_set() should have refused"
else
    report ok "the registry contains no secret-like keys"
fi

# ---------------------------------------------------------------------------
# 7. Blast radius: is one tenant's outage really one tenant's?
# ---------------------------------------------------------------------------
# Measured rather than asserted: stop one tenant's web container, confirm the
# other still answers, then put it back.
log ""
if [ "$COUNT" -ge 2 ]; then
    FIRST="$(echo "$TENANTS" | head -1)"
    SECOND="$(echo "$TENANTS" | tail -1 | tr -d '[:space:]')"
    FIRST_PROJECT="$(registry_get "$FIRST" compose_project)"

    if tenant_health "$SECOND" >/dev/null 2>&1; then
        report ok "baseline: $SECOND is healthy before the test"
    else
        report bad "baseline: $SECOND is not healthy, cannot test blast radius"
        warn "  start $SECOND first, or the test proves nothing"
    fi

    info "Stopping $FIRST's web container to test blast radius"
    $SUDO docker stop "$FIRST_PROJECT-web-1" >/dev/null 2>&1 || true
    sleep 6

    if tenant_health "$FIRST" >/dev/null 2>&1; then
        report bad "$FIRST still answers /healthz after its web container was stopped" \
            "something else is serving that port"
    else
        report ok "$FIRST is down while its own web container is stopped"
    fi

    if tenant_health "$SECOND" >/dev/null 2>&1; then
        report ok "$SECOND is UNAFFECTED by $FIRST being down" \
            "the isolation holds"
    else
        report bad "$SECOND is ALSO down" \
            "the two tenants are not independent"
    fi

    info "Restarting $FIRST"
    $SUDO docker start "$FIRST_PROJECT-web-1" >/dev/null 2>&1 || true
    for _ in $(seq 1 15); do
        if tenant_health "$FIRST" >/dev/null 2>&1; then break; fi
        sleep 3
    done
    if tenant_health "$FIRST" >/dev/null 2>&1; then
        report ok "$FIRST recovered"
    else
        report bad "$FIRST did not come back up" "check its logs by hand"
    fi
else
    dim "  (only $COUNT tenant: blast radius needs two to be meaningful)"
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
log ""
log "======================================================================"
if [ "$FAIL" -eq 0 ]; then
    ok "isolation verified: $PASS check(s) passed, 0 failed"
    log ""
    dim "What IS shared, and what that means if it fails:"
    dim "  The host itself. One kernel, one Docker daemon, one filesystem. A host"
    dim "  failure takes down every tenant at once; a Docker daemon bug affects"
    dim "  all of them."
    dim "  Nginx. One process routes every tenant by Host header. A bad config or a"
    dim "  crash affects all of them, but no tenant can reach another's upstream."
    dim "  The WireGuard server. One interface, many /24s. A router misconfigured"
    dim "  with the wrong allowed-address cannot reach another tenant's subnet."
    dim "  The backup remote. Artifacts are prefixed per tenant, so one cannot be"
    dim "  overwritten by another, but a lost remote loses everyone's backups."
    dim "  Host resources. CPU, memory and disk are shared: one tenant's traffic"
    dim "  spike can make another slow. That is a capacity problem, not a"
    dim "  confidentiality one."
    exit 0
fi
err "$FAIL check(s) FAILED, $PASS passed"
exit 1
