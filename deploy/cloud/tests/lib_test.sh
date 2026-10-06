#!/usr/bin/env bash
# Contract tests for the cloud shell tooling: the pieces that decide which
# tenant gets which port, subnet and secret.
#
# These exist because every one of the bugs they guard was invisible to the
# Python suite and to `bash -n`:
#
#   * gen_secret returned 141 on every call, because `head -c` closed the pipe
#     and pipefail propagated tr's SIGPIPE to the caller's assignment. Every
#     provisioning run died on the first secret.
#   * validate_slug rejected any slug containing a hyphen, because the pattern
#     was '-|--$' where the first alternative is a bare literal '-'.
#   * allocate_wireguard's globals were read as if a command substitution could
#     set them, and it cannot.
#
# Run directly, or via core/tests/test_cloud_tooling.py in CI:
#     bash deploy/cloud/tests/lib_test.sh
#
# Needs: bash, python3, grep. No Docker, no network, no root.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"

WORK="$(mktemp -d)"
# The cleanup must not decide the exit status. `rm` failing inside an EXIT trap
# replaces whatever the script was about to return, so a permissions hiccup
# during teardown turned "84 assertions passed" into exit 1 on the CI runner --
# a failure that had nothing to do with the code under test.
trap 'rm -rf "$WORK" 2>/dev/null || true' EXIT

export TENANT_ROOT="$WORK/tenants"
export REGISTRY="$WORK/tenants.json"
export WG_BASE_OCTET_2=66
export WG_BASE_OCTET_3=0

# LOG_ROOT and BACKUP_ROOT have to be redirected too, not just TENANT_ROOT.
# registry_init creates all three, and LOG_ROOT defaults to
# /var/log/hotspot-tenants -- a real system path. A test that writes there
# pollutes the machine it runs on, and cannot write there at all as a non-root
# user, which is exactly how CI runs.
export LOG_ROOT="$WORK/log"
export BACKUP_ROOT="$WORK/backups"

# maybe_sudo() puts `sudo` in front of every mkdir when the script is not root.
# On a CI runner that makes the temp directories root-owned, and then this
# script's own `rm -rf` cannot remove them -- "Permission denied" -- which is how
# 84 passing assertions once exited 1 and the job went red for a reason that had
# nothing to do with the code.
#
# A shim named `sudo` that simply runs its arguments keeps the test
# unprivileged end to end, in a directory it owns, on any machine.
mkdir -p "$WORK/bin"
cat > "$WORK/bin/sudo" <<'SHIM'
#!/bin/sh
exec "$@"
SHIM
chmod +x "$WORK/bin/sudo"
export PATH="$WORK/bin:$PATH"

# shellcheck source=../lib.sh
. "$REPO_ROOT/deploy/cloud/lib.sh"

pass=0
fail=0
ok_it()  { pass=$((pass + 1)); echo "ok    $1"; }
bad_it() { fail=$((fail + 1)); echo "FAIL  $1"; }

eq() {
    # eq <label> <expected> <actual>
    if [ "$2" = "$3" ]; then ok_it "$1"; else
        bad_it "$1"
        echo "        expected: [$2]"
        echo "        actual:   [$3]"
    fi
}

accepts() {
    local out
    if out="$( $1 "$2" 2>&1 )"; then
        if [ -n "$out" ]; then bad_it "$3 (accepted but printed: $out)"; else ok_it "$3"; fi
    else
        bad_it "$3 (wrongly rejected: $out)"
    fi
}

rejects() {
    local out
    if out="$( $1 "$2" 2>&1 )"; then
        bad_it "$3 (wrongly accepted)"
    else
        case "$out" in
            *ERROR*) ok_it "$3" ;;
            *) bad_it "$3 (rejected without an ERROR line: $out)" ;;
        esac
    fi
}

echo "--- slug validation ---"
accepts validate_slug acme     "slug: acme accepted"
accepts validate_slug big-mama "slug: big-mama accepted (single hyphens are legal)"
accepts validate_slug shop2    "slug: shop2 accepted"
accepts validate_slug a1       "slug: a1 accepted"
rejects validate_slug Acme      "slug: Acme rejected (uppercase)"
rejects validate_slug big_mama  "slug: big_mama rejected (underscore)"
rejects validate_slug a/b       "slug: a/b rejected (slash)"
rejects validate_slug ../etc    "slug: ../etc rejected (traversal)"
rejects validate_slug ""        "slug: empty rejected"
rejects validate_slug 'a;touch' "slug: 'a;touch' rejected (shell metacharacters)"
rejects validate_slug 'a b'     "slug: 'a b' rejected (space)"
rejects validate_slug big--mama "slug: big--mama rejected (consecutive hyphens)"
rejects validate_slug -lead     "slug: -lead rejected (leading hyphen)"
rejects validate_slug trail-    "slug: trail- rejected (trailing hyphen)"
rejects validate_slug '----------' "slug: all hyphens rejected"

echo "--- domain validation ---"
accepts validate_domain wifi.acme.co.ke "domain: wifi.acme.co.ke accepted"
accepts validate_domain localhost        "domain: localhost accepted"
accepts validate_domain 192.0.2.10       "domain: IPv4 accepted"
rejects validate_domain "wifi/acme"      "domain: slash rejected"
rejects validate_domain "wifi acme"      "domain: space rejected"
rejects validate_domain ""               "domain: empty rejected"
rejects validate_domain "https://x.co"   "domain: scheme rejected"
rejects validate_domain "x.co:8080"      "domain: port rejected"
rejects validate_domain "*.x.co"         "domain: wildcard rejected"
rejects validate_domain '-x.co'          "domain: leading hyphen rejected"

echo "--- email validation ---"
accepts validate_email ""               "email: empty accepted (it is optional)"
accepts validate_email "ops@acme.co.ke" "email: normal address accepted"
rejects validate_email "not-an-email"   "email: malformed rejected"
rejects validate_email "a@b"            "email: no TLD rejected"

echo "--- registry ---"
registry_init
eq "registry created"      "yes" "$( [ -f "$REGISTRY" ] && echo yes || echo no )"
eq "registry starts empty" ""   "$( registry_list )"

# --- WireGuard allocation ---------------------------------------------------
# allocate_wireguard must set four globals in the CALLER's shell. Reading its
# output in a command substitution is what lost WG_SUBNET_CIDR/WG_CLIENT_IP/
# WG_PORT and aborted provisioning on the first use of one of them.
allocate_wireguard >/dev/null
eq "wg server ip set"   "10.66.0.1"   "${WG_SERVER_IP:-unset}"
eq "wg subnet cidr set" "10.66.0.0/24" "${WG_SUBNET_CIDR:-unset}"
eq "wg client ip set"   "10.66.0.2"   "${WG_CLIENT_IP:-unset}"
eq "wg port set"        "51820"       "${WG_PORT:-unset}"

registry_set alpha "{\"slug\":\"alpha\",\"wg_server_ip\":\"$WG_SERVER_IP\"}"
second="$(allocate_wireguard >/dev/null; printf '%s' "$WG_SERVER_IP")"
eq "wg allocation skips a taken /24" "10.66.1.1" "$second"
registry_set beta "{\"slug\":\"beta\",\"wg_server_ip\":\"10.66.1.1\"}"
third="$(allocate_wireguard >/dev/null; printf '%s' "$WG_SERVER_IP")"
eq "wg allocation skips two taken /24s" "10.66.2.1" "$third"

# --- port allocation --------------------------------------------------------
eq "first http port" "18000" "$( allocate_port "$PORT_BASE_HTTP" )"
registry_set alpha "{\"slug\":\"alpha\",\"wg_server_ip\":\"10.66.0.1\",\"http_port\":18000,\"radius_port\":18200}"
eq "second http port" "18002" "$( allocate_port "$PORT_BASE_HTTP" )"
registry_set beta "{\"slug\":\"beta\",\"wg_server_ip\":\"10.66.1.1\",\"http_port\":18002,\"radius_port\":18202}"
eq "third http port" "18004" "$( allocate_port "$PORT_BASE_HTTP" )"
eq "radius port avoids the http ports" "18204" "$( allocate_port "$PORT_BASE_RADIUS" )"

# --- registry read/write ----------------------------------------------------
registry_set gamma '{"slug":"gamma","domain":"wifi.gamma.test","http_port":18004}'
eq "registry get"      "wifi.gamma.test" "$( registry_get gamma domain )"
eq "registry list"     "alpha beta gamma" "$( registry_list | tr '\n' ' ' | sed 's/ $//' )"
eq "tenant_exists yes" "yes" "$( tenant_exists gamma && echo yes || echo no )"
eq "tenant_exists no"  "no"  "$( tenant_exists nosuch && echo yes || echo no )"
# In a subshell: die calls exit, which would end this script at top level.
if ( require_tenant nosuch ) >/dev/null 2>&1; then
    bad_it "require_tenant rejects an unknown slug"
else
    ok_it "require_tenant rejects an unknown slug"
fi
if ( require_tenant gamma ) >/dev/null 2>&1; then
    ok_it "require_tenant accepts a known slug"
else
    bad_it "require_tenant rejects a known slug"
fi

# --- the registry must never hold a secret ----------------------------------
# registry_set is the choke point. If it ever accepts a credential-shaped key,
# every secret on the host becomes readable by whoever reads tenants.json, and
# that file gets pasted into support tickets.
for key in RADIUS_SHARED_SECRET POSTGRES_PASSWORD DJANGO_SECRET_KEY api_token \
           GPG_PASSPHRASE MPESA_CONSUMER_SECRET REDIS_PASSWORD; do
    registry_set gamma "{\"slug\":\"gamma\",\"$key\":\"hunter2\"}" >/dev/null 2>&1 || true
    if [ "$(registry_get gamma "$key")" = "hunter2" ]; then
        bad_it "registry refuses secret-like key $key"
    else
        ok_it "registry refuses secret-like key $key"
    fi
done

# --- naming -----------------------------------------------------------------
eq "project name" "hotspot-acme" "$( tenant_project acme )"
eq "tenant dir"   "$TENANT_ROOT/acme" "$( tenant_dir acme )"

# --- registry_remove --------------------------------------------------------
registry_remove gamma
eq "removed from list"  "alpha beta" "$( registry_list | tr '\n' ' ' | sed 's/ $//' )"
eq "removed entry gone" ""            "$( registry_get gamma domain )"

# --- gen_secret -------------------------------------------------------------
# The SIGPIPE regression: this exited 141 on every single call under
# `set -euo pipefail`, which is how every script in this directory runs.
for len in 8 16 18 24 32 48 64 128; do
    s="$(gen_secret "$len")"
    if [ "${#s}" -eq "$len" ]; then
        ok_it "gen_secret exact length $len"
    else
        bad_it "gen_secret asked for $len, got ${#s}"
    fi
done
s="$(gen_secret 40)"
case "$s" in
    *[!A-Za-z0-9_-]*) bad_it "gen_secret alphabet is [A-Za-z0-9_-]" ;;
    *) ok_it "gen_secret alphabet is [A-Za-z0-9_-]" ;;
esac
if [ "$(gen_secret 32)" != "$(gen_secret 32)" ]; then
    ok_it "gen_secret does not repeat"
else
    bad_it "gen_secret repeated itself"
fi
for bad_len in 0 -5 abc; do
    if ( gen_secret "$bad_len" ) >/dev/null 2>&1; then
        bad_it "gen_secret refuses length '$bad_len'"
    else
        ok_it "gen_secret refuses length '$bad_len'"
    fi
done

# --- the shared nginx files the tenant block depends on ---------------------
# Without these, the first nginx -t after provisioning fails and the server
# cannot start at all.
for artefact in \
    deploy/cloud/nginx/tenant.conf.template \
    deploy/cloud/nginx/hotspot-proxy-headers.conf \
    deploy/postgres/radius_role.sql \
    deploy/backup.sh \
    deploy/restore_drill.sh \
    deploy/cloud/export_install.sh \
    deploy/cloud/import_install.sh \
    deploy/cloud/verify_isolation.sh; do
    if [ -f "$REPO_ROOT/$artefact" ]; then
        ok_it "shipped: $artefact"
    else
        bad_it "missing: $artefact"
    fi
done

# The tenant nginx block includes this snippet by absolute path, so the template
# and the installer have to agree on it.
if grep -q '/etc/nginx/snippets/hotspot-proxy-headers.conf' \
     "$REPO_ROOT/deploy/cloud/nginx/tenant.conf.template"; then
    ok_it "template includes the proxy headers snippet"
else
    bad_it "template does not include the proxy headers snippet"
fi
if grep -q 'install_nginx_shared_files' "$REPO_ROOT/deploy/cloud/provision_tenant.sh"; then
    ok_it "provision installs the shared nginx files"
else
    bad_it "provision never installs the shared nginx files"
fi

# --- env_file must be overridden, not appended ------------------------------
# The single most important line in the tenant override. Without `!override`,
# compose keeps the repository's .env underneath the tenant's and every tenant
# container gets the repository's secrets.
if grep -q 'env_file: !override' "$REPO_ROOT/deploy/cloud/provision_tenant.sh"; then
    ok_it "tenant override uses env_file: !override"
else
    bad_it "tenant override is missing env_file: !override"
fi
# All three services that declare env_file in the base compose file need it.
# Counted rather than assumed: two out of three would leave the worker's and
# beat's secrets still coming from the repository checkout.
OVERRIDE_COUNT="$(grep -c 'env_file: !override' \
    "$REPO_ROOT/deploy/cloud/provision_tenant.sh" || true)"
if [ "$OVERRIDE_COUNT" -ge 3 ]; then
    ok_it "override covers web, worker and beat ($OVERRIDE_COUNT blocks)"
else
    bad_it "override only has $OVERRIDE_COUNT env_file: !override blocks; need 3"
fi


# --- the FreeRADIUS grant must not need a path inside the db container -------
if grep -q '/app/deploy/postgres/radius_role.sql' "$REPO_ROOT/deploy/cloud/provision_tenant.sh"; then
    bad_it "provision still reads the grant from a path the db container lacks"
else
    ok_it "provision pipes the grant SQL instead of naming a container path"
fi

echo "---"
echo "passed=$pass failed=$fail"
[ "$fail" -eq 0 ] || exit 1
echo "cloud lib tests OK"
