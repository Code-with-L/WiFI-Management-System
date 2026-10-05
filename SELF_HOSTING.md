# Self-hosting: running this on your own machine

For one business, on hardware you control. If you are hosting for several
businesses on one server, use [CLOUD_OPERATIONS.md](CLOUD_OPERATIONS.md) instead.

This is the short version. The README has the detail behind every step, and the
comments in `scripts/setup.py` explain why each answer is asked for.

## What you need

- A machine that stays on. A laptop that sleeps will take the hotspot offline.
- Docker Engine with Compose v2 (`docker compose version`).
- A domain with an A record pointing at this machine's public IP.
- A router you can put a WireGuard tunnel on, for the captive portal login page.
- Roughly 2 GB RAM free for the containers.

## Install

- [ ] Copy the project onto the machine and `cd` into it.
- [ ] Run the wizard. It asks eight questions and writes a `.env` for you.

      python scripts/setup.py

      Every secret is generated for you and written only to `.env`, which is
      created with mode 600. Nothing is printed except the admin password, once.

- [ ] To run it without answering anything, use a file instead:

      cp scripts/business.example.json business.json
      # edit it
      python scripts/setup.py --yes --config business.json

- [ ] Confirm it is up:

      curl -sS http://127.0.0.1:8000/healthz

      A healthy install prints JSON with `"status": "ok"`. `503` means a
      dependency is down and the body says which one.

- [ ] Create a cashier account in the admin: Admin -> Users.

## Put it behind nginx

Do not expose port 8000 to the internet. The wizard binds it to `127.0.0.1` for
exactly that reason, so without a reverse proxy nothing is reachable at all.

- [ ] Copy the nginx section from the README into a server block, changing the
      domain and the upstream port.
- [ ] Add the rate-limit zone to the `http {}` block in `nginx.conf`, as the
      README shows. Without it `nginx -t` fails.
- [ ] Serve `/media/` from the `media/` directory in the project, or the business
      logo will not appear on invoices.
- [ ] `nginx -t && systemctl reload nginx`
- [ ] Get the certificate: `certbot --nginx -d your-domain`
- [ ] Confirm it is real: `curl -I https://your-domain` and check the padlock.

## Router

- [ ] Set up WireGuard between the router and this machine, and give the router
      an address inside the tunnel.
- [ ] On the router, add the RADIUS service using the shared secret. It is in
      `.env` as `RADIUS_SHARED_SECRET`; it must match exactly.

      /radius add service=hotspot secret="<the value from .env>"

- [ ] Upload the login page. The wizard wrote it to `router-hotspot/` and printed
      the scp and RouterOS steps.
- [ ] Point the router's walled-garden / captive portal at it.

## Money

- [ ] Get Daraja credentials. Until `MPESA_SHORTCODE`, `MPESA_CONSUMER_KEY`,
      `MPESA_CONSUMER_SECRET` and `MPESA_PASSKEY` are all set, payments are
      disabled and the buy button says so.
- [ ] Test in `MPESA_ENV=sandbox` first, end to end, with a real phone.
- [ ] Only then switch to `production`.

## Backups

There is no automatic backup. You have to arrange this yourself, and you have to
prove it restores, before you take real money.

- [ ] Create an encryption key: `age-keygen -o ~/.age/hotspot.key`.
      Keep the private half somewhere that is not this machine if you can. It is
      only needed for restore drills.
- [ ] Set an offsite destination: `BACKUP_RCLONE_REMOTE` or `BACKUP_SSH_TARGET`.
- [ ] Run one by hand and check the artifact appears: `deploy/backup.sh`
- [ ] Prove it restores: `deploy/restore_drill.sh`. This builds a throwaway
      database, restores into it, and drops it. Do this on a schedule.
- [ ] Schedule both. The README has a `/etc/cron.d/hotspot-backup` example.

## Before you go live

- [ ] TLS works, and the admin login is not over plain HTTP.
- [ ] The logo, business name and colours are set: Admin -> Business profile.
- [ ] A cashier account exists and the owner is not using the `manager` login.
- [ ] `curl -sS https://your-domain/healthz` returns healthy.
- [ ] A backup has been taken, and a restore drill has passed.
- [ ] You know what happens if this machine dies, and where the last backup is.

## Day-to-day

    docker compose ps                        # is it up?
    docker compose logs -f web               # what is it saying?
    deploy/backup.sh                         # take a backup now
    deploy/restore_drill.sh                  # prove it restores
    docker compose run --rm web python manage.py createsuperuser

To change the logo or the business name: Admin -> Business profile. It applies
immediately, to the portal, the dashboard, the invoices and the receipts.

## Upgrading

- [ ] Take a backup first. `deploy/backup.sh`.
- [ ] `git pull`
- [ ] `docker compose build && docker compose up -d`
- [ ] `docker compose run --rm web python manage.py migrate`
- [ ] `curl -sS http://127.0.0.1:8000/healthz`

Read the release notes before migrating. Migrations should be backward
compatible for one release, but if you are skipping several versions, take a
backup you have actually restored from, not one you have only taken.

## Moving to another machine

- [ ] On the old machine: `deploy/cloud/export_install.sh --self-host --out shop.bundle`
- [ ] Copy `shop.bundle` across. It is encrypted.
- [ ] On the new machine: install the code, then
      `deploy/cloud/import_install.sh --bundle shop.bundle --domain your-domain`

The bundle carries your database and your logo. It does not carry secrets, by
design: M-Pesa credentials and the RADIUS secret are asked for again, and the
wizard generates new ones. Compare the row counts it prints against the ones in
the bundle before you trust it.
