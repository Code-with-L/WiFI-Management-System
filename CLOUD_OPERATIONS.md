# Cloud operations: running this for several businesses

One server, one business per stack, no shared database. If you only have one
business, use [SELF_HOSTING.md](SELF_HOSTING.md); the tooling here has no reason
to exist.

## The model, and why it is this way

Each business gets its own:

| | why |
|---|---|
| Docker Compose project | container names, network, labels |
| PostgreSQL database | one business cannot read another's ledger |
| Redis | sessions, locks and Celery cannot cross over |
| set of secrets | `DJANGO_SECRET_KEY`, DB and Redis passwords, RADIUS secret, M-Pesa credentials |
| host port | nginx routes by name, but the upstreams do not collide |
| WireGuard /24 | a misconfigured router cannot reach another tenant's tunnel |
| named volumes | database data and collected static |
| **code directory** | so one tenant can be updated or rolled back alone |
| domain and TLS certificate | the public face |

There is no `business_id` column anywhere in the schema. Isolation is physical,
so there is no `WHERE` clause to get wrong and no query that can forget it.

The cost of this choice is real and worth stating: one machine means one kernel,
one Docker daemon and one nginx for everyone. A host failure takes down every
tenant. See "What is still shared" below.

## Daily commands

    sudo deploy/cloud/list_tenants.sh          # every tenant, port, version, backup age
    sudo deploy/cloud/verify_isolation.sh      # prove they are still separate
    sudo deploy/cloud/update_tenants.sh --dry-run

`list_tenants.sh` is the one to run daily. It flags a tenant whose newest backup
is older than you want.

## Adding a business

- [ ] Point the new domain's A record at this server.
- [ ] Provision:

      sudo deploy/cloud/provision_tenant.sh acme wifi.acme.co.ke --email ops@acme.co.ke

      Add `--no-tls` while DNS has not propagated yet.

- [ ] The manager password and the RADIUS secret are printed **once**, and only
      when stdout is a terminal. Piping the command into a log deliberately does
      not print them, because a log keeps them forever. Both are in
      `/opt/tenants/acme/.env` if you missed them:

          sudo grep -E 'RADIUS_SHARED_SECRET' /opt/tenants/acme/.env
          sudo docker compose -p hotspot-acme exec web \
              python manage.py changepassword manager

- [ ] Add M-Pesa credentials to `/opt/tenants/acme/.env`, then
      `docker compose -p hotspot-acme up -d`.
- [ ] Give the business its router page from `/opt/tenants/acme/router-hotspot-acme/`.
- [ ] `sudo deploy/cloud/verify_isolation.sh acme` before you let them take money.

### Where things live

    /opt/tenants/tenants.json                  the registry. No secrets, ever.
    /opt/tenants/<slug>/.env                   that tenant's secrets, mode 600
    /opt/tenants/<slug>/app/                   that tenant's code
    /opt/tenants/<slug>/media/                 that tenant's uploads, served by nginx
    /opt/tenants/<slug>/docker-compose.override.yml
    /etc/nginx/sites-available/hotspot-<slug>.conf

The registry records slug, domain, ports, subnet, dates and version. It never
records a credential, and `registry_set` refuses any key whose name looks like
one.

## Updating

- [ ] Read the migration files first. They must be backward compatible for one
      release: add columns, do not rename or drop. If a migration is not, the
      rollback will run the old code against a schema it cannot read.
- [ ] `sudo deploy/cloud/update_tenants.sh --dry-run` and read the plan.
- [ ] Update one tenant and stop: `sudo deploy/cloud/update_tenants.sh --canary acme`
- [ ] Watch it: `sudo deploy/cloud/list_tenants.sh`
- [ ] Then the rest: `sudo deploy/cloud/update_tenants.sh`

Per tenant, in order: encrypted backup, copy in the new code, migrate, restart
web/worker/beat, poll `/healthz` for 90 seconds. Any failure rolls that tenant
back to the recorded version and the run continues with the next one. A canary
failure stops the run.

The migration is never reversed. The schema stays at the newer version, which is
exactly why migrations have to stay backward compatible.

## Removing a business

- [ ] `sudo deploy/cloud/deprovision_tenant.sh <slug>`

It takes a final encrypted backup and runs a restore drill **before stopping
anything**. If that does not verify, it stops and tells you, and nothing is
changed. `--skip-final-backup` overrides this and you should have a reason.

Then: containers stopped, volumes kept, nginx block removed, certificate left
alone, tenant directory archived to `/opt/tenants/archive/`, registry entry
marked offboarded rather than erased. Nothing is deleted, ever.

- [ ] Delete the volumes by hand only once a restore from the offsite copy has
      been proven:

          docker volume ls | grep acme
          docker volume rm pgdata_acme static_acme

## Moving a business between servers

- [ ] `sudo deploy/cloud/export_install.sh --tenant acme --out /tmp/acme.bundle`
- [ ] Verify the artifact decrypts (the script does this before it hands it over).
- [ ] Copy it, then on the new server:

      sudo deploy/cloud/provision_tenant.sh acme wifi.acme.co.ke --no-tls
      sudo deploy/cloud/import_install.sh --bundle /tmp/acme.bundle --domain wifi.acme.co.ke

- [ ] Compare the row counts it prints against `row-counts.txt` in the bundle.

The bundle contains the database, the logo and a non-secret config summary. It
does not contain secrets, and this is deliberate: a bundle gets emailed and put
on USB sticks, and a backup you have to protect is a backup someone eventually
loses. M-Pesa credentials and the RADIUS secret are re-entered at the
destination, and the import generates new database and session secrets so the two
installs cannot accept each other's cookies.

`import_install.sh` refuses to overwrite an existing `.env`.

## Proving isolation

    sudo deploy/cloud/verify_isolation.sh            # all tenants
    sudo deploy/cloud/verify_isolation.sh acme globex

It checks, as facts about the running containers rather than about the files that
describe them: distinct databases and passwords, that each Redis actually demands
the password its `.env` claims, distinct ports, subnets, projects, volumes,
networks and RADIUS secrets, that the registry holds no secrets, and that each
volume is mounted only by its own project's containers.

Then it measures blast radius rather than asserting it: it stops one tenant's
web container, confirms that tenant stops answering, confirms the other one keeps
answering, and puts it back.

Put it in cron. It exits non-zero on any failure.

## What is still shared

Isolation is not total, and pretending otherwise would be worse than the gap.

- **The host.** One kernel, one Docker daemon, one filesystem. A host failure,
  a disk failure or a Docker daemon bug affects every tenant at once. This is the
  price of one cheap server. If that is unacceptable, one physical server per
  business is the only real answer.
- **nginx.** One process routes every tenant by `Host` header. A bad config
  reload or a crash affects all of them. A tenant still cannot reach another's
  upstream, because the port is not theirs.
- **WireGuard.** One interface, many /24s. A router with the wrong
  `AllowedIPs` cannot reach another tenant's subnet, but a mistake in the
  interface configuration is host-wide.
- **The backup remote.** Artifacts are prefixed per tenant so one cannot
  overwrite another, but a lost remote loses everyone's backups.
- **CPU, memory and disk.** One tenant's traffic spike can make another slow.
  That is a capacity problem, not a confidentiality one.

## When something breaks

    sudo deploy/cloud/list_tenants.sh
    sudo docker compose -p hotspot-acme logs web | tail -100
    sudo docker compose -p hotspot-acme ps
    curl -sS http://127.0.0.1:18000/healthz          # the tenant's own port
    sudo tail -50 /var/log/nginx/hotspot-acme.error.log

`/healthz` returns 503 with the failing dependency named when the database or
Redis is unreachable, and stays 200 when only the site is up, so Docker does not
restart a healthy container during a dependency blip and log everybody out.

If a tenant is mid-update and unhealthy, `update_tenants.sh` has already rolled it
back. To retry by hand: `sudo deploy/cloud/update_tenants.sh --only <slug>`.

## Backups

Each tenant gets its own cron entry via `install_backup_cron`, writing to
`/opt/tenants/backups/<slug>/` with the slug as the artifact prefix, and its own
offsite path so two tenants cannot overwrite each other. Offsite uploads are
verified by size after the transfer, not assumed.

Encryption keys are host-level, not per tenant. Keep the private identity off the
server; it is only needed for restore drills.
