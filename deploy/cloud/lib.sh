#!/usr/bin/env bash
# Shared helpers for the cloud tenant tooling.
#
# Sourced, never executed. Everything here is deliberately small and boring:
# validation, a JSON registry wrapper, and a compose wrapper that knows the
# per-tenant project name.
#
# NOT sourced by the self-host path. scripts/setup.py handles that case on its
# own, because a business running its own machine should never have to think
# about tenants, ports or WireGuard subnets.

set -euo pipefail

# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------
CLOUD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$CLOUD_DIR/../.." && pwd)"
TENANT_ROOT="${TENANT_ROOT:-/opt/tenants}"
REGISTRY="${REGISTRY:-$TENANT_ROOT/tenants.json}"
BACKUP_ROOT="${BACKUP_ROOT:-$TENANT_ROOT/backups}"
LOG_ROOT="${LOG_ROOT:-/var/log/hotspot-tenants}"
NGINX_AVAILABLE="${NGINX_AVAILABLE:-/etc/nginx/sites-available}"
NGINX_ENABLED="${NGINX_ENABLED:-/etc/nginx/sites-enabled}"

# Base for the per-tenant localhost port allocations. Each tenant needs its own
# host port for gunicorn and for the RADIUS CoA port. Keeping them on loopback
# means nothing is published to the internet; nginx is the only thing that
# reaches gunicorn.
PORT_BASE_HTTP="${PORT_BASE_HTTP:-18000}"
PORT_BASE_RADIUS="${PORT_BASE_RADIUS:-18200}"
PORT_STRIDE=2
# First octets for WireGuard. A /24 per tenant: one for the server side, one for
# the router, and the rest free.
WG_BASE_OCTET_2="${WG_BASE_OCTET_2:-66}"
WG_BASE_OCTET_3="${WG_BASE_OCTET_3:-0}"

# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    C_RED=$'\033[31m'; C_GRN=$'\033[32m'; C_YEL=$'\033[33m'
    C_BLU=$'\033[34m'; C_DIM=$'\033[2m'; C_OFF=$'\033[033m'
else
    C_RED=""; C_GRN=""; C_YEL=""; C_BLU=""; C_DIM=""; C_OFF=""
fi

log()  { printf '%s\n' "$*"; }
info() { printf '%s==>%s %s\n' "$C_BLU" "$C_OFF" "$*"; }
ok()   { printf '%s  ok%s %s\n' "$C_GRN" "$C_OFF" "$*"; }
warn() { printf '%s  !%s  %s\n' "$C_YEL" "$C_OFF" "$*" >&2; }
err()  { printf '%sERROR%s %s\n' "$C_RED" "$C_OFF" "$*" >&2; }
die()  { err "$*"; exit 1; }
dim()  { printf '%s%s%s\n' "$C_DIM" "$*" "$C_OFF"; }

# ---------------------------------------------------------------------------
# Privilege
# ---------------------------------------------------------------------------
# Which sudo to use: empty when already root, `sudo` otherwise. Set once so a
# caller cannot accidentally mix the two.
SUDO=""
maybe_sudo() {
    if [ "$(id -u)" -ne 0 ]; then
        command -v sudo >/dev/null 2>&1 || \
            die "this needs root and sudo is not installed"
        SUDO="sudo"
    fi
}

require_root() {
    if [ "$(id -u)" -ne 0 ]; then
        die "$1 needs root; re-run with sudo"
    fi
}

# ---------------------------------------------------------------------------
# Strict input validation
# ---------------------------------------------------------------------------
# These are the only place a caller-supplied string is allowed to influence a
# path, a project name or a command. Everything is a fixed character class, so
# there is no way to smuggle a slash, a space, a quote or a `$(...)`.

# Lowercase letters, digits and single hyphens; must start and end alphanumeric.
# Bounded so a slug cannot be mistaken for a path component.
validate_slug() {
    local slug="${1-}"
    if [ -z "$slug" ]; then
        die "slug is required"
    fi
    if [ "${#slug}" -gt 40 ]; then
        die "slug must be 40 characters or fewer (got ${#slug})"
    fi
    if ! grep -Eq '^[a-z0-9]([a-z0-9-]*[a-z0-9])?$' <<< "$slug"; then
        die "slug must be lowercase letters, digits and single hyphens, starting and ending with a letter or digit: $slug"
    fi
    # Leading and trailing hyphens are already excluded by the check above, so the
    # only hyphen problem left is a doubled one.
    #
    # This used to be the pattern '-|--$', which rejects *any* hyphen: the first
    # alternative is a bare literal '-', not "one hyphen". So `big-mama` was
    # refused with the message "must not contain consecutive hyphens", which is
    # both wrong and baffling for a perfectly ordinary business slug.
    if grep -Eq -- '--' <<< "$slug"; then
        die "slug must not contain consecutive hyphens: $slug"
    fi
}

# A hostname: labels of letters/digits/hyphens separated by dots, plus the
# special case "localhost". No scheme, no port, no path, no wildcards.
validate_domain() {
    local domain="${1-}"
    if [ -z "$domain" ]; then
        die "domain is required"
    fi
    if [ "${#domain}" -gt 253 ]; then
        die "domain must be 253 characters or fewer"
    fi
    if [ "$domain" = "localhost" ]; then
        return 0
    fi
    if ! grep -Eq \
        '^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$' <<< "$domain"; then
        die "domain must be a plain hostname such as wifi.example.co.ke (no https://, no port, no path): $domain"
    fi
}

# Optional email, only used for the Let's Encrypt expiry notification.
validate_email() {
    local email="${1-}"
    [ -z "$email" ] && return 0
    if ! grep -Eq '^[^@[:space:]]+@[^@[:space:]]+\.[A-Za-z]{2,}$' <<< "$email"; then
        die "not a valid email address: $email"
    fi
}

# Validate both before touching anything, so a bad argument cannot leave a
# half-created tenant.
validate_tenant_args() {
    validate_slug "${1-}"
    validate_domain "${2-}"
    if [ "$(id -u)" -eq 0 ]; then
        return 0
    fi
    # Not root: refuse early rather than after creating directories.
    if [ "${ALLOW_NON_ROOT:-0}" != "1" ]; then
        die "provisioning writes to $TENANT_ROOT and needs root; re-run with sudo, or set ALLOW_NON_ROOT=1 for a dry run"
    fi
}

# ---------------------------------------------------------------------------
# JSON registry
# ---------------------------------------------------------------------------
# python3 rather than jq: it is already required by scripts/setup.py and by the
# container image, so this adds no new dependency to the host.
registry_init() {
    maybe_sudo
    $SUDO mkdir -p "$TENANT_ROOT" "$BACKUP_ROOT" "$LOG_ROOT"
    if [ ! -f "$REGISTRY" ]; then
        $SUDO tee "$REGISTRY" > /dev/null <<'JSON'
{"version": 1, "tenants": {}}
JSON
        $SUDO chmod 600 "$REGISTRY"
    fi
}

# registry_get <slug> <field>  -> prints the value, empty when absent
registry_get() {
    local slug="$1" field="$2"
    python3 - "$REGISTRY" "$slug" "$field" <<'PY'
import json, sys
path, slug, field = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    with open(path) as fh:
        data = json.load(fh)
except Exception:
    sys.exit(0)
tenant = (data.get("tenants") or {}).get(slug) or {}
value = tenant.get(field)
if value is None:
    sys.exit(0)
if isinstance(value, (dict, list)):
    print(json.dumps(value))
else:
    print(value)
PY
}

# registry_list -> prints one slug per line
registry_list() {
    python3 - "$REGISTRY" <<'PY'
import json, sys
try:
    with open(sys.argv[1]) as fh:
        data = json.load(fh)
except Exception:
    sys.exit(0)
for slug in sorted((data.get("tenants") or {})):
    print(slug)
PY
}

# registry_set <slug> <json-object-fragment>
registry_set() {
    local slug="$1" fragment="$2"
    python3 - "$REGISTRY" "$slug" "$fragment" <<'PY'
import json, os, sys, tempfile
path, slug, fragment = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    with open(path) as fh:
        data = json.load(fh)
except Exception:
    data = {"version": 1, "tenants": {}}
data.setdefault("tenants", {})
new = json.loads(fragment)
# NEVER accept a secret. The registry is the one file an operator is expected to
# read, commit to a ticket or paste into a chat, so anything that looks like a
# credential is rejected outright rather than trusted.
for key in list(new):
    if any(word in key.upper() for word in
           ("SECRET", "PASSWORD", "TOKEN", "KEY", "CREDENTIAL", "PASSPHRASE")):
        sys.exit(f"refusing to store {key!r} in the tenant registry")
data["tenants"][slug] = new
handle, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
with os.fdopen(handle, "w") as fh:
    json.dump(data, fh, indent=2, sort_keys=True)
    fh.write("\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
PY
}

registry_remove() {
    local slug="$1"
    python3 - "$REGISTRY" "$slug" <<'PY'
import json, os, sys, tempfile
path, slug = sys.argv[1], sys.argv[2]
try:
    with open(path) as fh:
        data = json.load(fh)
except Exception:
    sys.exit(0)
data.setdefault("tenants", {}).pop(slug, None)
handle, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
with os.fdopen(handle, "w") as fh:
    json.dump(data, fh, indent=2, sort_keys=True)
    fh.write("\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
PY
}

# ---------------------------------------------------------------------------
# Allocation
# ---------------------------------------------------------------------------
# Lowest free host port pair starting at the base, skipping anything already in
# the registry. Deterministic and readable: the same registry always yields the
# same ports, which matters when comparing two tenants by eye.
allocate_port() {
    local base="$1"
    # Separate `local`: in a single declaration the right-hand sides do not see
    # the newly declared names, so candidate would expand an unset base.
    local candidate="$base" existing
    while [ "$candidate" -lt 65000 ]; do
        existing=0
        while read -r slug; do
            [ -n "$slug" ] || continue
            if [ "$(registry_get "$slug" http_port)" = "$candidate" ] ||
               [ "$(registry_get "$slug" radius_port)" = "$candidate" ]; then
                existing=1
                break
            fi
        done < <(registry_list)
        if [ "$existing" -eq 0 ]; then
            printf '%s' "$candidate"
            return 0
        fi
        candidate=$((candidate + PORT_STRIDE))
    done
    die "no free port available at or above $base"
}

# A /24 for WireGuard: 10.<octet2>.<octet3>.0/24. Unique per tenant, checked
# against the registry. Returns "10.66.7.1" style server address and sets
# WG_SUBNET_CIDR.
allocate_wireguard() {
    local third="$WG_BASE_OCTET_3" candidate existing
    while [ "$third" -lt 254 ]; do
        existing=0
        while read -r slug; do
            [ -n "$slug" ] || continue
            if [ "$(registry_get "$slug" wg_server_ip)" = \
                 "10.$WG_BASE_OCTET_2.$third.1" ]; then
                existing=1
                break
            fi
        done < <(registry_list)
        if [ "$existing" -eq 0 ]; then
            # Set as a side effect and read by the caller. A subshell would lose
            # them, and returning three values positionally would be easy to get
            # wrong at the call site.
            # shellcheck disable=SC2034  # read by provision_tenant.sh
            WG_SUBNET_CIDR="10.$WG_BASE_OCTET_2.$third.0/24"
            # shellcheck disable=SC2034  # read by provision_tenant.sh
            WG_SERVER_IP="10.$WG_BASE_OCTET_2.$third.1"
            # shellcheck disable=SC2034  # read by provision_tenant.sh
            WG_CLIENT_IP="10.$WG_BASE_OCTET_2.$third.2"
            # shellcheck disable=SC2034  # read by provision_tenant.sh
            WG_PORT=$((51820 + third))
            printf '%s' "$WG_SERVER_IP"
            return 0
        fi
        third=$((third + 1))
    done
    die "no free WireGuard subnet available"
}

# ---------------------------------------------------------------------------
# Compose wrapper
# ---------------------------------------------------------------------------
tenant_project() {
    # Validated by the caller before this is ever used as a project name.
    printf 'hotspot-%s' "$1"
}

tenant_dir() {
    printf '%s/%s' "$TENANT_ROOT" "$1"
}

tenant_compose() {
    local slug="$1"
    # The repo is shared read-only; each tenant brings its own compose override
    # and .env. That is what keeps the tenants from editing each other.
    $SUDO docker compose \
        --project-name "$(tenant_project "$slug")" \
        --project-directory "$REPO_DIR" \
        -f "$REPO_DIR/docker-compose.yml" \
        -f "$(tenant_dir "$slug")/docker-compose.override.yml" \
        "$@"
}

# Run a management command inside one tenant's web container.
tenant_manage() {
    local slug="$1"; shift
    tenant_compose "$slug" run --rm -T web python manage.py "$@"
}

tenant_health() {
    local slug="$1"
    local port
    port="$(registry_get "$slug" http_port)"
    [ -n "$port" ] || return 2
    curl -fsS --max-time 10 "http://127.0.0.1:$port/healthz" 2>/dev/null
}

tenant_ready() {
    local slug="$1"
    local port
    port="$(registry_get "$slug" http_port)"
    [ -n "$port" ] || return 1
    curl -fsS --max-time 5 "http://127.0.0.1:$port/readyz" >/dev/null 2>&1
}

# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------
# A URL-safe random secret of exactly the requested length. Never echoed.
#
# Written the way it is on purpose. The obvious version is
#
#     tr -dc 'A-Za-z0-9_-' < /dev/urandom | head -c "$bytes"
#
# and that is broken under `set -o pipefail`. head exits as soon as it has its N
# bytes, tr is still writing, tr takes SIGPIPE, and the pipeline reports 141.
# Because the usual call site is `SECRET_KEY="$(gen_secret 48)"`, that non-zero
# status is the *assignment's* status, so `set -e` aborts the caller. Provisioning
# therefore died on the very first secret, on every single run.
#
# The fix is to bound the random read first and to let the final filter consume
# all of its input, so nothing is ever killed by a closed pipe:
#
#   1. read a bounded amount of random bytes with dd
#   2. base64 them, which is what turns binary into printable text
#   3. drop anything outside the safe alphabet with tr
#   4. cut to length, which reads to EOF and therefore exits cleanly
gen_secret() {
    local bytes="${1:-32}"
    local raw out=""

    [ "$bytes" -gt 0 ] 2>/dev/null || die "gen_secret: length must be a positive number"

    if [ -r /dev/urandom ] && command -v dd >/dev/null 2>&1; then
        # 3x the requested length of entropy, so that after base64 expansion
        # (~1.33x) and the ~93% of characters tr keeps, there is comfortably more
        # than `bytes` left to cut down to.
        raw="$(dd if=/dev/urandom bs="$((bytes * 3))" count=1 2>/dev/null | base64 | tr -d '\n')"
    elif command -v openssl >/dev/null 2>&1; then
        raw="$(openssl rand -base64 "$((bytes * 3))" 2>/dev/null | tr -d '\n')"
    else
        die "gen_secret: no source of randomness (/dev/urandom, dd and openssl all unavailable)"
    fi

    [ -n "$raw" ] || die "gen_secret: the random source returned nothing"

    out="$(printf '%s' "$raw" | LC_ALL=C tr -dc 'A-Za-z0-9_-' | cut -c1-"$bytes")"

    # Should not be reachable with 3x entropy, but a short secret is a silently
    # weak one, so it is refused rather than used.
    [ "${#out}" -eq "$bytes" ] || \
        die "gen_secret: got ${#out} of $bytes characters; refusing to use a short secret"

    printf '%s' "$out"
}

# Read one key from a tenant's .env without printing anything else.
tenant_env_value() {
    local slug="$1" key="$2"
    local file
    file="$(tenant_dir "$slug")/.env"
    [ -f "$file" ] || return 1
    # Written by scripts/setup.py, so KEY=value with no quoting.
    sed -n "s/^${key}=//p" "$file" | head -1
}

tenant_exists() {
    [ -n "$(registry_get "$1" domain)" ]
}

require_tenant() {
    tenant_exists "$1" || die "no tenant called '$1' in $REGISTRY"
}

# ---------------------------------------------------------------------------
# nginx
# ---------------------------------------------------------------------------
# Rendered from a template rather than assembled with echo, so the block is
# readable and reviewable in one place.
#
# Two details are load-bearing:
#
# * `proxy_set_header X-Forwarded-Proto $scheme` is what makes request.is_secure()
#   true behind the proxy, so Secure cookies and HSTS behave.
# * The M-Pesa callback is excluded from the access log. Its URL carries the
#   callback secret, and gunicorn already redacts its own copy; letting nginx log
#   it too would put the secret in two places instead of none.
# One-time, host-wide nginx setup that every tenant block depends on.
#
# Both of these are referenced by deploy/cloud/nginx/tenant.conf.template, and
# nginx will refuse to start if either is missing. Installing them here, rather
# than asking the operator to do it by hand, is what stops the first
# provision_tenant.sh run from taking the whole site down with a bad include.
install_nginx_shared_files() {
    local snippet_src="$CLOUD_DIR/nginx/hotspot-proxy-headers.conf"
    local snippet_dst="/etc/nginx/snippets/hotspot-proxy-headers.conf"

    [ -f "$snippet_src" ] || die "missing nginx snippet: $snippet_src"

    # --- the proxy headers snippet -----------------------------------------
    if [ -f "$snippet_dst" ] && \
       cmp -s "$snippet_src" "$snippet_dst" 2>/dev/null; then
        dim "  proxy headers snippet already up to date"
    else
        $SUDO mkdir -p "$(dirname "$snippet_dst")"
        $SUDO cp "$snippet_src" "$snippet_dst"
        $SUDO chmod 644 "$snippet_dst"
        ok "installed $snippet_dst"
    fi

    # --- the admin login rate-limit zone ------------------------------------
    # `limit_req` needs a zone declared in the http{} context, which is the one
    # place a per-server block cannot declare it. nginx has no include-if-missing,
    # so the zone is appended to nginx.conf once, guarded by a marker comment.
    local conf="/etc/nginx/nginx.conf"
    $SUDO test -f "$conf" || die "$conf not found; is nginx installed?"
    if $SUDO grep -q 'hotspot_admin_login_zone' "$conf"; then
        dim "  admin login rate-limit zone already declared"
    else
        $SUDO cp "$conf" "$conf.hotspot-backup"
        # Inserted before the closing brace of the http{} block, which is the last
        # } in the file for the stock Debian/Ubuntu nginx.conf. Verified with
        # `nginx -t` by the caller.
        $SUDO python3 - "$conf" <<'PY'
import sys

path = sys.argv[1]
marker = "hotspot_admin_login_zone"
zone = """
# hotspot_admin_login_zone -- added by deploy/cloud/provision_tenant.sh
# Brute-force protection for /admin/login/. 5 requests per minute per IP with a
# burst of 10: slow enough that a person cannot be locked out by typing, fast
# enough that a script trying thousands of passwords never gets anywhere.
limit_req_zone $binary_remote_addr zone=admin_login:10m rate=5r/m;
"""

with open(path, encoding="utf-8") as fh:
    lines = fh.readlines()

if any(marker in line for line in lines):
    raise SystemExit(0)

# The http{} block is the last top-level block in the stock config.
start = None
for index, line in enumerate(lines):
    if line.strip() == "http {":
        start = index
if start is None:
    raise SystemExit("could not find an http { } block in nginx.conf")

# Walk to the matching close brace, tracking nesting.
depth = 0
end = None
for index in range(start, len(lines)):
    depth += lines[index].count("{") - lines[index].count("}")
    if depth == 0:
        end = index
        break
if end is None:
    raise SystemExit("could not find the end of the http { } block in nginx.conf")

lines.insert(end, zone)
with open(path, "w", encoding="utf-8") as fh:
    fh.writelines(lines)
PY
        ok "declared limit_req zone 'admin_login' in $conf"
    fi
}

# ---------------------------------------------------------------------------
# Per-tenant code
# ---------------------------------------------------------------------------
# Each tenant runs its own copy of the code at <tenant dir>/app, bind-mounted at
# /app. This is what makes "update one tenant" and "roll back one tenant" real
# rather than notional: with a single shared checkout, checking out the previous
# release changes the code under every other tenant at the same instant.
#
# Populated from a git ref, or from the working tree when the ref is WORKTREE.
#
# Written to a temporary directory and swapped into place, never over the live
# directory. Overwriting in place while gunicorn is importing modules out of it
# gives you a half-updated application: some requests served by new code, some by
# old, and an ImportError if the write lands between an open and a read.
sync_tenant_code() {
    local slug="$1"
    local ref="${2-}"
    local dest stage

    dest="$(tenant_dir "$slug")/app"
    stage="$dest.staging.$$"

    $SUDO rm -rf "$stage"
    $SUDO mkdir -p "$stage"

    if [ "$ref" = "WORKTREE" ] || [ -z "$ref" ]; then
        # The operator is deploying what is checked out right now.
        $SUDO tar -C "$REPO_DIR" -cf - \
            --exclude='./.git' \
            --exclude='./media' \
            --exclude='./staticfiles' \
            --exclude='./node_modules' \
            --exclude='*/__pycache__' \
            --exclude='*.pyc' \
            --exclude='./router-hotspot-*' \
            . | $SUDO tar -C "$stage" -xf -
    elif [ -d "$REPO_DIR/.git" ] && command -v git >/dev/null 2>&1 && \
         git -C "$REPO_DIR" rev-parse --verify -q "$ref^{commit}" >/dev/null 2>&1; then
        # Exactly what that revision contained, and nothing from since. This is
        # the rollback path: no chance of picking up an unrelated uncommitted
        # file, which is what a git checkout in a live directory would do.
        $SUDO git -C "$REPO_DIR" archive --format=tar "$ref" | $SUDO tar -C "$stage" -xf -
    else
        $SUDO rm -rf "$stage"
        die "cannot materialise code for '$slug': '$ref' is not a commit in $REPO_DIR"
    fi

    # entrypoint.sh is what the container's CMD runs, with WORKDIR /app. If the
    # copy did not contain it the container would not start at all.
    [ -f "$stage/entrypoint.sh" ] || {
        $SUDO rm -rf "$stage"
        die "the code copy for '$slug' has no entrypoint.sh; refusing to deploy it"
    }
    [ -f "$stage/manage.py" ] || {
        $SUDO rm -rf "$stage"
        die "the code copy for '$slug' has no manage.py; refusing to deploy it"
    }

    # Same uid as appuser in the Dockerfile, which has to read all of this and
    # write staticfiles.
    $SUDO chown -R 1000:1000 "$stage" 2>/dev/null || true

    $SUDO mv "$dest" "$dest.old.$$" 2>/dev/null || true
    if ! $SUDO mv "$stage" "$dest"; then
        # Put the old copy back rather than leaving the tenant with no code.
        $SUDO mv "$dest.old.$$" "$dest" 2>/dev/null || true
        die "could not put the new code in place for '$slug'"
    fi
    $SUDO rm -rf "$dest.old.$$"
}

render_nginx_block() {
    local slug="$1" domain="$2" port="$3" email="$4" media_dir="${5-}"
    local template="$CLOUD_DIR/nginx/tenant.conf.template"
    local target="$NGINX_AVAILABLE/hotspot-$slug.conf"

    [ -f "$template" ] || die "missing nginx template: $template"
    # Without a media directory the rendered block cannot serve /media/, and a
    # business logo would 404 on every printed invoice.
    [ -n "$media_dir" ] || die "render_nginx_block: no media directory given for '$slug'"

    $SUDO mkdir -p "$NGINX_AVAILABLE" "$NGINX_ENABLED"

    # Rendered through python3 rather than sed so a domain containing a slash
    # (already rejected by validate_domain) could not escape the substitution, and
    # so there is no sed-escaping footgun in the first place.
    $SUDO python3 - "$template" "$target" "$domain" "$port" "$slug" "$email" \
        "$media_dir" <<'PY'
import sys
template_path, target, domain, port, slug, email, media_dir = sys.argv[1:8]
with open(template_path) as fh:
    body = fh.read()
body = (body
        .replace("@@DOMAIN@@", domain)
        .replace("@@PORT@@", port)
        .replace("@@SLUG@@", slug)
        .replace("@@EMAIL@@", email)
        .replace("@@MEDIA_DIR@@", media_dir.rstrip("/")))
with open(target, "w") as fh:
    fh.write(body)
PY
    $SUDO chmod 644 "$target"
    printf '%s' "$target"
}

remove_nginx_block() {
    local slug="$1"
    $SUDO rm -f "$NGINX_ENABLED/hotspot-$slug.conf"
    $SUDO rm -f "$NGINX_AVAILABLE/hotspot-$slug.conf"
}

# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------
# One cron entry per tenant, with the tenant slug as the artifact prefix so two
# tenants writing into the same offsite remote never overwrite each other.
install_backup_cron() {
    local slug="$1"
    local marker="# hotspot-tenant:$slug"

    $SUDO mkdir -p "$LOG_ROOT"
    local file="$LOG_ROOT/backups.cron"

    # Remove any previous entry for this slug, so re-provisioning does not stack
    # duplicates.
    if [ -f "$file" ]; then
        $SUDO sed -i "\|$marker|d" "$file"
    fi

    local script="$BACKUP_ROOT/backup-$slug.sh"
    $SUDO tee "$script" > /dev/null <<EOF
#!/bin/sh
# Backup wrapper for tenant '$slug'. Generated by provision_tenant.sh.
#
# Keeps the tenant's artifacts prefixed with the slug inside the shared offsite
# remote, so two tenants on one server cannot clobber each other's backups.
set -eu
TENANT='$slug'
BACKUP_DIR='$BACKUP_ROOT/$slug'
export BACKUP_DIR
export BACKUP_AGE_RECIPIENT="\${BACKUP_AGE_RECIPIENT:-}"
export BACKUP_RCLONE_REMOTE="\${BACKUP_RCLONE_REMOTE:-}"

suffix="\${TENANT}"
if [ -n "\${BACKUP_SSH_TARGET:-}" ]; then
    BACKUP_SSH_TARGET="\${BACKUP_SSH_TARGET%/}/\$suffix"
    export BACKUP_SSH_TARGET
elif [ -n "\${BACKUP_RCLONE_REMOTE:-}" ]; then
    BACKUP_RCLONE_REMOTE="\${BACKUP_RCLONE_REMOTE%/}/\$suffix"
    export BACKUP_RCLONE_REMOTE
fi

exec '$REPO_DIR/deploy/backup.sh' "\$@"
EOF
    $SUDO chmod 750 "$script"

    # Stagger the minute by slug hash so every tenant does not dump at once.
    local minute
    minute=$(( 7 + $(printf '%s' "$slug" | cksum | cut -d' ' -f1) % 50 ))

    $SUDO tee -a "$file" > /dev/null <<EOF
# $(date -u +%Y-%m-%d) $marker
$minute 2 * * * root $script >> $LOG_ROOT/backup-$slug.log 2>&1 $marker
$(( (minute + 20) % 60 )) 3 * * 0 root $REPO_DIR/deploy/restore_drill.sh --from-offsite >> $LOG_ROOT/drill-$slug.log 2>&1 $marker-drill
EOF

    # Install into the system crontab.
    if [ -f /etc/cron.d/hotspot-tenants ]; then
        $SUDO cp /etc/cron.d/hotspot-tenants /etc/cron.d/hotspot-tenants.bak
    fi
    $SUDO cp "$file" /etc/cron.d/hotspot-tenants
    $SUDO chmod 644 /etc/cron.d/hotspot-tenants
    printf '%s' "$script"
}

remove_backup_cron() {
    local slug="$1"
    local marker="# hotspot-tenant:$slug"
    local file="$LOG_ROOT/backups.cron"
    [ -f "$file" ] || return 0
    $SUDO sed -i "\|$marker|d" "$file"
    $SUDO sed -i "\|$marker-drill|d" "$file"
    if [ -f /etc/cron.d/hotspot-tenants ]; then
        $SUDO cp "$file" /etc/cron.d/hotspot-tenants
    fi
}

# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
# Age of the newest backup artifact for a tenant, in whole days, or "never".
last_backup_age_days() {
    local slug="$1" newest=""
    local dir="$BACKUP_ROOT/$slug"
    [ -d "$dir" ] || { printf 'never'; return 0; }
    newest="$(find "$dir" -maxdepth 1 -name 'hotspot-*.dump*' -printf '%T@\n' 2>/dev/null \
        | sort -rn | head -1)"
    if [ -z "$newest" ]; then
        printf 'never'
        return 0
    fi
    local now
    now=$(date +%s)
    printf '%d' $(( (now - ${newest%.*}) / 86400 ))
}

print_summary() {
    local slug="$1" domain="$2" healthy="$3" cert="$4"
    local state="running" ver
    [ "$healthy" -eq 1 ] || state="UNHEALTHY"
    ver="$(registry_get "$slug" version)"

    log ""
    log "  Tenant          : $slug"
    log "  Domain          : $domain"
    log "  URL             : https://$domain/"
    log "  State           : $state"
    log "  Project         : $(registry_get "$slug" compose_project)"
    log "  Gunicorn        : 127.0.0.1:$(registry_get "$slug" http_port) (loopback only)"
    log "  WireGuard       : $(registry_get "$slug" wg_subnet) server $(registry_get "$slug" wg_server_ip)"
    log "  Volumes         : $(registry_get "$slug" volumes)"
    log "  Created         : $(registry_get "$slug" created)"
    log "  Last backup     : $(last_backup_age_days "$slug") day(s) ago"
    [ "$cert" -eq 1 ] && log "  Certificate     : requested" || log "  Certificate     : skipped"
    log "  Version         : $ver"
    log "  Directory       : $(tenant_dir "$slug")"
    log ""
}
