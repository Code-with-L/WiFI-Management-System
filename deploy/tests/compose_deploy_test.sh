#!/usr/bin/env bash
# Verify deploy/docker-compose.override.example.yml with real compose.
#
# Run directly, or from the shell CI job:
#     bash deploy/tests/compose_deploy_test.sh
#
# WHY THIS IS A SCRIPT AND NOT A COMMENT
#   Every claim the override makes is a claim about how Docker Compose MERGES
#   files, not about how the YAML reads. The four that matter, and how each was
#   wrong at least once:
#
#     env_file / ports lists MERGE. An override that merely lists its own ports
#     gets BOTH, so a service ends up published on two addresses.
#     `!override` replaces instead. That tag is the whole reason this file works,
#     and nothing about the YAML alone tells you it is needed.
#
#   So this asks compose and reads the answer.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OVERRIDE="$REPO_ROOT/deploy/docker-compose.override.example.yml"
RADIUS_OVERRIDE="$REPO_ROOT/deploy/docker-compose.radius-override.example.yml"
BASE="$REPO_ROOT/docker-compose.yml"
# Used to build the staging directory below; the compose calls use STAGE_* copies.
# shellcheck disable=SC2034
RADIUS="$REPO_ROOT/deploy/docker-compose.radius.yml"


command -v docker >/dev/null 2>&1 || { echo "SKIP: docker not available"; exit 0; }
docker compose version >/dev/null 2>&1 || { echo "SKIP: compose plugin not available"; exit 0; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

pass=0
fail=0
ok_it()  { pass=$((pass + 1)); echo "ok    $1"; }
bad_it() { fail=$((fail + 1)); echo "FAIL  $1"; }

# Stage the compose files in a scratch directory and run there.
#
# The base compose file declares `env_file: .env` on web/worker/beat, and that is
# resolved relative to the compose file, not from --env-file. So running in the
# checkout requires a real .env to exist. It did on the machine this was written
# on, and a fresh CI runner has none, because .env is gitignored -- so the test
# passed locally and failed in CI for a reason that had nothing to do with the
# overrides. Staging the files with a throwaway .env makes it hermetic, and stops
# the developer's own .env from influencing the result.
STAGE="$WORK/stage"
mkdir -p "$STAGE"
cp "$BASE" "$STAGE/docker-compose.yml"
cp -a "$REPO_ROOT/deploy" "$STAGE/deploy"
cp "$OVERRIDE" "$STAGE/docker-compose.override.example.yml"
cp "$RADIUS_OVERRIDE" "$STAGE/docker-compose.radius-override.example.yml"

STAGE_BASE="$STAGE/docker-compose.yml"
STAGE_RADIUS="$STAGE/deploy/docker-compose.radius.yml"
STAGE_RADIUS_OVERRIDE="$STAGE/docker-compose.radius-override.example.yml"
STAGE_OVERRIDE="$STAGE/docker-compose.override.example.yml"

# The throwaway environment. In the STAGE directory, so the base file's
# `env_file: .env` resolves to it, and passed with --env-file for interpolation.
# No real value and no secret: these exist to be parsed.
cat > "$STAGE/.env" <<'ENV'
POSTGRES_DB=hotspot
POSTGRES_USER=hotspot
POSTGRES_PASSWORD=not-a-real-password-used-only-for-parsing
REDIS_PASSWORD=not-a-real-password-used-only-for-parsing
RADIUS_DB_USER=freeradius
RADIUS_DB_PASSWORD=not-a-real-password-used-only-for-parsing
RADIUS_SHARED_SECRET=not-a-real-secret-used-only-for-parsing
RADIUS_LOCAL_TEST_SECRET=not-a-real-secret-used-only-for-parsing
RADIUS_BIND_IP=192.168.1.10
RADIUS_CLIENT_NET=10.66.0.2/32
RADIUS_WG_BIND_IP=10.66.0.1
ENV

cd "$STAGE"

FILES=(-f "$STAGE_BASE" -f "$STAGE_RADIUS" -f "$STAGE_RADIUS_OVERRIDE" -f "$STAGE_OVERRIDE")
CONFIG="$WORK/merged.json"

if ! docker compose "${FILES[@]}" --project-name verifydeploy \
        --env-file "$STAGE/.env" config --format json > "$CONFIG" 2>"$WORK/err"; then
    echo "FAIL  docker compose config rejected the overrides:"
    sed 's/^/        /' "$WORK/err"
    exit 1
fi

python3 - "$CONFIG" <<'PY' || exit 1
import json
import sys

data = json.load(open(sys.argv[1]))
services = data.get("services", {})
networks = data.get("networks", {})
failures = []
passed = 0


def ok(message):
    global passed
    passed += 1
    print(f"ok    {message}")


def bad(message):
    failures.append(message)
    print(f"FAIL  {message}")


def published(name):
    """[(host_ip, published, target, protocol)] for a service."""
    out = []
    for entry in services.get(name, {}).get("ports", []) or []:
        out.append((
            str(entry.get("host_ip", "")),
            str(entry.get("published", "")),
            str(entry.get("target", "")),
            str(entry.get("protocol", "tcp")),
        ))
    return out


# --- (a) the subnet and gateway are pinned ---------------------------------
default = networks.get("default", {})
configs = ((default.get("ipam") or {}).get("config")) or []
subnets = {c.get("subnet") for c in configs}
gateways = {c.get("gateway") for c in configs}
if subnets == {"172.29.0.0/24"}:
    ok("default network subnet is pinned to 172.29.0.0/24")
else:
    bad(f"subnet is {subnets or 'unset'}, expected {{'172.29.0.0/24'}}")
if gateways == {"172.29.0.1"}:
    ok("default network gateway is pinned to 172.29.0.1")
else:
    bad(f"gateway is {gateways or 'unset'}, expected {{'172.29.0.1'}}")

# --- (d) gunicorn on loopback, container port 8000 -------------------------
web = published("web")
if not web:
    bad("web publishes nothing; the override should publish exactly one mapping")
elif len(web) == 1:
    ok("web publishes exactly one port (the base list did not survive as a second)")
else:
    bad(f"web publishes {len(web)} ports; a merged list means `!override` is missing: {web}")
for host_ip, pub, target, proto in web:
    if host_ip == "127.0.0.1":
        ok(f"web host side is loopback ({host_ip}:{pub})")
    else:
        bad(f"web host side is {host_ip!r}, not loopback")
    if target == "8000":
        ok(f"web container port is 8000, the port entrypoint.sh binds")
    else:
        bad(f"web container port is {target}; entrypoint.sh binds 8000, so this 502s")

# --- (c) Postgres and Redis unpublished -----------------------------------
for name, port in (("db", "5432"), ("redis", "6379")):
    entries = published(name)
    if not entries:
        ok(f"{name} publishes nothing")
    else:
        bad(f"{name} publishes {entries}; a database port on the host is a breach")

# Nothing anywhere publishes the database or cache ports.
for name, service in services.items():
    for host_ip, pub, target, proto in published(name):
        if target in ("5432", "6379"):
            bad(f"{name} publishes container port {target} on {host_ip}:{pub}")

# --- (b) RADIUS on one address, UDP, and only 1812/1813 -------------------
radius = published("freeradius")
if len(radius) == 2:
    ok("freeradius publishes exactly two ports")
else:
    bad(f"freeradius publishes {radius}, expected exactly 1812 and 1813")
for host_ip, pub, target, proto in radius:
    if proto == "udp":
        ok(f"freeradius {pub} is udp")
    else:
        bad(f"freeradius {pub} is {proto}; RADIUS over TCP is not what a router uses")
    if host_ip == "192.168.1.10":
        ok(f"freeradius is bound to RADIUS_BIND_IP ({host_ip}), not 0.0.0.0")
    elif host_ip:
        bad(f"freeradius is bound to {host_ip!r}, not RADIUS_BIND_IP")
    else:
        bad("freeradius has no host_ip, so it is published on 0.0.0.0")
    if target not in ("1812", "1813"):
        bad(f"freeradius publishes unexpected container port {target}")

# The container's own bind must follow RADIUS_BIND_IP, or the published port
# points at an address radiusd is not listening on.
radius_env = services.get("freeradius", {}).get("environment", {}) or {}
if str(radius_env.get("RADIUS_WG_BIND_IP", "")) == "192.168.1.10":
    ok("freeradius binds RADIUS_WG_BIND_IP to the same address as the host port")
else:
    bad(
        f"freeradius RADIUS_WG_BIND_IP is {radius_env.get('RADIUS_WG_BIND_IP')!r}, "
        f"so radiusd listens on a different address than the published port"
    )

print()
if failures:
    print(f"{len(failures)} problem(s). The overrides do NOT do what they claim.")
    raise SystemExit(1)
print(f"{passed} check(s) passed. The overrides do what they claim.")
PY
rc=$?
[ "$rc" -eq 0 ] || exit "$rc"

# --- each override must stand on its own ----------------------------------
# The main override must work for a site with no router at all. Naming a
# `freeradius` service there makes the project invalid for anyone not running
# one, which is a real failure: it was, until the two files were split.
if docker compose -f "$STAGE_BASE" -f "$STAGE_OVERRIDE" --project-name verifydeploy2 \
        --env-file "$STAGE/.env" config >/dev/null 2>"$WORK/err2"; then
    ok_it "the main override is valid on its own, with no router"
else
    bad_it "the main override only works with the FreeRADIUS overlay, so a site with no router cannot use it"
    sed 's/^/        /' "$WORK/err2"
fi

# --- and the RADIUS override must fail LOUDLY without RADIUS_BIND_IP ------
# A missing address here would publish RADIUS on 0.0.0.0. That must be a
# startup failure, not a silent fallback.
cat > "$STAGE/no-bind.env" <<'ENV'
POSTGRES_DB=hotspot
POSTGRES_USER=hotspot
POSTGRES_PASSWORD=x
REDIS_PASSWORD=x
RADIUS_DB_USER=freeradius
RADIUS_DB_PASSWORD=x
RADIUS_SHARED_SECRET=x
RADIUS_LOCAL_TEST_SECRET=x
RADIUS_CLIENT_NET=10.66.0.2/32
ENV
if docker compose -f "$STAGE_BASE" -f "$STAGE_RADIUS" -f "$STAGE_RADIUS_OVERRIDE" -f "$STAGE_OVERRIDE" \
        --project-name verifydeploy3 --env-file "$STAGE/no-bind.env" \
        config >/dev/null 2>"$WORK/err3"; then
    bad_it "the RADIUS override started without RADIUS_BIND_IP, which publishes RADIUS on 0.0.0.0"
else
    if grep -q 'RADIUS_BIND_IP' "$WORK/err3"; then
        ok_it "the RADIUS override refuses to start without RADIUS_BIND_IP, and says so"
    else
        bad_it "the RADIUS override failed for an unrelated reason"
        sed 's/^/        /' "$WORK/err3"
    fi
fi

echo
echo "passed=$pass failed=$fail"
[ "$fail" -eq 0 ] || exit 1
echo "compose deploy overrides OK"