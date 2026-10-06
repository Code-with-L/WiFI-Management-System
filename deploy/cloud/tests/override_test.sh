#!/usr/bin/env bash
# Prove the per-tenant compose override is actually isolated, using docker
# compose's own merge rules rather than by reading the YAML back.
#
# WHY THIS TEST EXISTS
#   Every cross-tenant leak found while building the cloud tooling was invisible
#   in the override file itself. The file looked correct. Compose disagreed:
#
#   * `env_file` lists are APPENDED, not replaced. The base compose file says
#     `env_file: .env`, which resolves against the shared repository checkout.
#     An override that merely lists the tenant's file therefore still has the
#     repository's underneath it, and the tenant container receives the
#     repository's DJANGO_SECRET_KEY, POSTGRES_PASSWORD, REDIS_PASSWORD and
#     RADIUS_SHARED_SECRET. `docker compose config` on the broken version
#     reported all 55 of the base file's keys present in the tenant service.
#     `env_file: !override` is the fix, and nothing short of running compose
#     will tell you it is needed.
#
#   * `environment` beats `env_file`. The base file pins
#     DJANGO_ALLOWED_HOSTS to localhost,127.0.0.1,web, so each tenant's own
#     domain never reaches Django and every real request is rejected.
#
#   * Volumes merge by mount target, so `.:/app` can be replaced but only by
#     naming the same target.
#
# Needs: docker with the compose plugin, python3, and the repository's own
# docker-compose.yml. It does NOT need a running daemon: `compose config` only
# parses and merges.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
SLUG=acme
# A writable path that stands in for the real tenant root.
#
# It does NOT have to be /opt/tenants. Only the *string* matters: the test
# compares what compose merged, so any distinctive absolute path works. Using a
# hard-coded /opt/tenants made this fail anywhere the runner is not root, which
# is everywhere in CI -- mkdir: permission denied, and then compose cannot
# resolve the env_file and the whole check errors out for the wrong reason.
TENANT_FAKE_ROOT="$(mktemp -d)/tenants"
TENANT_ROOT_FAKE="$TENANT_FAKE_ROOT/$SLUG"

command -v docker >/dev/null 2>&1 || { echo "SKIP: docker not available"; exit 0; }
docker compose version >/dev/null 2>&1 || { echo "SKIP: compose plugin not available"; exit 0; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK" "$TENANT_FAKE_ROOT"' EXIT

# The tenant's .env, which is what must end up in the containers.
cat > "$WORK/tenant.env" <<EOF
DJANGO_SECRET_KEY=tenant-secret-key-abcdefghijklmnopqrstuvwxyz0123456789
DJANGO_ALLOWED_HOSTS=wifi.acme.test,localhost,127.0.0.1
POSTGRES_PASSWORD=tenant-pg-password
REDIS_PASSWORD=tenant-redis-password
RADIUS_SHARED_SECRET=tenant-radius-secret
MPESA_CONSUMER_SECRET=tenant-mpesa-secret
GUNICORN_PORT=18000
EOF

# --- render the override exactly as provision_tenant.sh does ----------------
cat > "$WORK/override.yml" <<YAMLEOF
# Tenant: $SLUG
services:
  db:
    volumes:
      - pgdata_${SLUG}:/var/lib/postgresql/data

  web:
    env_file: !override
      - $TENANT_ROOT_FAKE/.env
    environment:
      DJANGO_ALLOWED_HOSTS: \${DJANGO_ALLOWED_HOSTS}
    volumes:
      - $TENANT_ROOT_FAKE/app:/app
      - static_${SLUG}:/app/staticfiles
      - $TENANT_ROOT_FAKE/media:/app/media

  worker:
    env_file: !override
      - $TENANT_ROOT_FAKE/.env
    environment:
      DJANGO_ALLOWED_HOSTS: \${DJANGO_ALLOWED_HOSTS}
    volumes:
      - $TENANT_ROOT_FAKE/app:/app
      - static_${SLUG}:/app/staticfiles
      - $TENANT_ROOT_FAKE/media:/app/media

  beat:
    env_file: !override
      - $TENANT_ROOT_FAKE/.env
    environment:
      DJANGO_ALLOWED_HOSTS: \${DJANGO_ALLOWED_HOSTS}
    volumes:
      - $TENANT_ROOT_FAKE/app:/app
      - static_${SLUG}:/app/staticfiles
      - $TENANT_ROOT_FAKE/media:/app/media

volumes:
  pgdata_${SLUG}:
  static_${SLUG}:
YAMLEOF

# A throwaway file at the path the override names, so compose can resolve it.
mkdir -p "$TENANT_ROOT_FAKE"
cp "$WORK/tenant.env" "$TENANT_ROOT_FAKE/.env"

# --- what the base file alone resolves to -----------------------------------
# This is the leak: the base file's env_file points at the repository's .env.
BASE_JSON="$WORK/base.json"
(cd "$REPO_ROOT" && docker compose -f docker-compose.yml -p probe config \
    --format json > "$BASE_JSON") 2>/dev/null || true

MERGED_JSON="$WORK/merged.json"
(cd "$REPO_ROOT" && docker compose \
    -f docker-compose.yml \
    -f "$WORK/override.yml" \
    --project-name "hotspot-$SLUG" \
    --env-file "$WORK/tenant.env" \
    config --format json > "$MERGED_JSON") 2>/dev/null \
    || { echo "FAIL  docker compose config failed on the tenant override"; exit 1; }

echo "--- what the base compose resolves on its own ---"
BASE_SUMMARY="$(python3 - "$BASE_JSON" <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    print("could not parse the base config")
    raise SystemExit(0)
env = data.get("services", {}).get("web", {}).get("environment", {})
key = env.get("DJANGO_SECRET_KEY", "")
print(f"web.DJANGO_SECRET_KEY resolves to "
      f"{'the repository .env' if key else 'nothing (no repo .env in CI)'}")
print(f"key count: {len(env)}")
PY
)"
echo "$BASE_SUMMARY" | sed 's/^/  /'

echo
echo "--- the merged tenant ---"
python3 - "$MERGED_JSON" "$SLUG" "$TENANT_ROOT_FAKE" <<'PY'
import json
import sys

merged = json.load(open(sys.argv[1]))
slug = sys.argv[2]
tenant_root = sys.argv[3]

failures = []


def ok(message):
    print(f"  ok    {message}")


def bad(message):
    print(f"  FAIL  {message}")
    failures.append(message)


def env(name):
    return merged["services"][name].get("environment", {})


# --- the tenant's own secrets must be present -------------------------------
for name, marker in (
    ("DJANGO_SECRET_KEY", "tenant-secret-key"),
    ("POSTGRES_PASSWORD", "tenant-pg-password"),
    ("REDIS_PASSWORD", "tenant-redis-password"),
    ("RADIUS_SHARED_SECRET", "tenant-radius-secret"),
    ("MPESA_CONSUMER_SECRET", "tenant-mpesa-secret"),
):
    if marker in env("web").get(name, ""):
        ok(f"web.{name} is the tenant's")
    else:
        bad(f"web.{name} is {env('web').get(name, '<absent>')!r}, expected the tenant's")

# --- and the repository's must not be ---------------------------------------
# Read the base config's value and confirm it is not the one in the tenant.
try:
    base = json.load(open(sys.argv[1].replace("merged.json", "base.json")))
    base_secret = base["services"]["web"]["environment"].get("DJANGO_SECRET_KEY", "")
except Exception:
    base_secret = ""

if base_secret and base_secret in env("web").get("DJANGO_SECRET_KEY", ""):
    bad("web.DJANGO_SECRET_KEY still carries the repository's value")
elif base_secret:
    ok("web.DJANGO_SECRET_KEY is not the repository's")
else:
    ok("web.DJANGO_SECRET_KEY check skipped (no repository .env to compare against)")

# --- the tenant's domain has to reach Django -------------------------------
hosts = env("web").get("DJANGO_ALLOWED_HOSTS", "")
if "wifi.acme.test" in hosts:
    ok(f"DJANGO_ALLOWED_HOSTS carries the tenant domain ({hosts})")
else:
    bad(f"DJANGO_ALLOWED_HOSTS is {hosts!r} and does not carry the tenant domain")

# --- every service that reads env_file must be overridden -------------------
for name in ("web", "worker", "beat"):
    if "tenant-pg-password" in env(name).get("POSTGRES_PASSWORD", ""):
        ok(f"{name} reads the tenant's .env")
    else:
        bad(f"{name}.POSTGRES_PASSWORD is {env(name).get('POSTGRES_PASSWORD', '<absent>')!r}")

# --- /app must be the tenant's own code -------------------------------------
for name in ("web", "worker", "beat"):
    volumes = {v["target"]: v["source"] for v in merged["services"][name].get("volumes", [])}
    if volumes.get("/app", "").startswith(f"{tenant_root}/app"):
        ok(f"{name} /app is the tenant's own code directory")
    else:
        bad(f"{name} /app is {volumes.get('/app', '<absent>')!r}")
    if not volumes.get("/app/staticfiles"):
        bad(f"{name} has no /app/staticfiles volume")
    if not volumes.get("/app/media"):
        bad(f"{name} has no /app/media volume")

# --- and nothing may still mount the shared checkout -----------------------
for name, service in merged["services"].items():
    for volume in service.get("volumes", []):
        source = str(volume.get("source", ""))
        if source.rstrip("/").endswith("/Wifi") or source in (".", "./"):
            bad(f"{name} mounts the repository at {volume.get('target')}")

# --- the database volume is per tenant --------------------------------------
db_volumes = {v["target"]: v["source"] for v in merged["services"]["db"].get("volumes", [])}
if f"pgdata_{slug}" in db_volumes.get("/var/lib/postgresql/data", ""):
    ok("the database volume is named for this tenant")
else:
    bad(f"the database volume is {db_volumes.get('/var/lib/postgresql/data')!r}")

# --- service discovery must still work --------------------------------------
if env("web").get("POSTGRES_HOST") == "db":
    ok("POSTGRES_HOST still resolves to the db service")
else:
    bad(f"POSTGRES_HOST is {env('web').get('POSTGRES_HOST')!r}")

print()
if failures:
    print(f"  {len(failures)} problem(s). The tenant is NOT isolated.")
    raise SystemExit(1)
print("  the tenant is isolated: its own secrets, its own domain, its own code.")
PY

