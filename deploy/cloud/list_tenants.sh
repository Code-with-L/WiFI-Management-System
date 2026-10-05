#!/usr/bin/env bash
# Show every tenant: state, version and how long since its last backup.
#
#   sudo deploy/cloud/list_tenants.sh
#
# The backup age is the column worth scanning. A tenant whose backup is more than
# a day old has a problem whether or not everything else says green.

set -euo pipefail

# shellcheck source=deploy/cloud/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

command -v python3 >/dev/null 2>&1 || die "python3 is required"
[ -f "$REGISTRY" ] || die "no registry at $REGISTRY (no tenants provisioned yet)"

# Rendered in one python3 pass so the table columns line up regardless of slug
# length, and so nothing shells out per tenant (which would be slow with many).
python3 - "$REGISTRY" "$BACKUP_ROOT" <<'PY'
import json, os, subprocess, sys, time

registry, backup_root = sys.argv[1], sys.argv[2]
with open(registry) as fh:
    data = json.load(fh)
tenants = data.get("tenants") or {}

def age_days(slug):
    """Newest artifact age in whole days, or None when there is none."""
    directory = os.path.join(backup_root, slug)
    if not os.path.isdir(directory):
        return None
    newest = 0.0
    for name in os.listdir(directory):
        if not (name.startswith("hotspot-") and ".dump" in name):
            continue
        try:
            newest = max(newest, os.path.getmtime(os.path.join(directory, name)))
        except OSError:
            continue
    return None if not newest else int((time.time() - newest) // 86400)

def container_state(project):
    """One word: running, stopped, or absent. Never talks to a container's env."""
    try:
        out = subprocess.run(
            ["docker", "ps", "-a", "--filter", f"name={project}",
             "--format", "{{.Status}}"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    lines = [ln.strip() for ln in (out.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return "absent"
    if any(ln.startswith("Up") for ln in lines):
        return "running"
    return "stopped"

WIDTHS = (16, 26, 11, 22, 10, 12, 9)
HEADER = ("SLUG", "DOMAIN", "STATE", "CONTAINERS", "BACKUP", "VERSION", "TENANT")

def row(*cells):
    return "  ".join(str(c).ljust(w) for c, w in zip(cells, WIDTHS)).rstrip()

print(row(*HEADER))
print("-" * (sum(WIDTHS) + 2 * (len(WIDTHS) - 1)))

running = offboarded = 0
stale_backups = []
now = time.time()

for slug in sorted(tenants):
    tenant = tenants[slug]
    state = tenant.get("state", "?")
    project = tenant.get("compose_project", f"hotspot-{slug}")
    containers = container_state(project)
    if containers == "running":
        running += 1
    days = age_days(slug)
    backup = "never" if days is None else f"{days}d ago"
    if state == "running" and (days is None or days > 1):
        stale_backups.append(slug)
    created = tenant.get("created", "")[:10]
    version = str(tenant.get("version", "?"))[:9]
    if state == "offboarded":
        offboarded += 1
    print(row(slug, tenant.get("domain", "?"), state, containers, backup,
              version, created))

print()
print(f"  {len(tenants)} tenant(s): {running} running, {offboarded} offboarded")

if stale_backups:
    print()
    print("  Backups older than a day on a running tenant:")
    for slug in stale_backups:
        print(f"    - {slug}")
    print("    Check /etc/cron.d/hotspot-tenants and the per-tenant log in")
    print(f"    {os.path.dirname(backup_root)}/../log")

# Secrets must never be reachable from this output. Cheap, and it makes the
# guarantee testable rather than a promise.
blob = json.dumps(tenants).lower()
for word in ("secret", "password", "token", "passphrase", "credential"):
    if word in blob:
        print()
        print(f"  ERROR: the registry appears to contain a '{word}' field.")
        print("  registry_set() is supposed to refuse these. Investigate.")
        sys.exit(1)
PY

log ""
dim "  Offboard a tenant:  sudo $0"
