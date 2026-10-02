# WiFi Management System

Billing and administration backend for a pay-per-use Wi-Fi hotspot.

Customers buy a time-based package, receive a voucher code, and redeem it to
get online. This repository contains the billing core: the catalogue of
packages, the customer and voucher ledgers, a payment audit log, session
records, and a staff dashboard. M-Pesa payment collection and the RADIUS
integration that actually grants bandwidth are **not implemented yet** — see
[Status](#status).

## Stack

| Component | Version |
|---|---|
| Python | 3.12 |
| Django | 5.2 (LTS) |
| PostgreSQL | 16 |
| Redis | 7 (cache + sessions) |
| WSGI | gunicorn |
| Orchestration | Docker Compose (`web`, `db`, `redis`) |

Everything is configured through environment variables. There is no settings
file to edit and no secret committed to the repository.

## Quick start

```bash
# 1. Create your environment file and replace the two secrets
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(64))"   # -> DJANGO_SECRET_KEY
python -c "import secrets; print(secrets.token_urlsafe(24))"   # -> POSTGRES_PASSWORD

# 2. Build and start. The web container runs `migrate` and `collectstatic`
#    before starting gunicorn.
docker compose up -d --build
docker compose logs -f web

# 3. Load the standard packages
docker compose exec web python manage.py seed_packages

# 4. Create an admin user (interactive)
docker compose exec web python manage.py createsuperuser
```

Then open:

- <http://localhost:8000/admin/> — admin site
- <http://localhost:8000/dashboard/> — staff dashboard

Run the tests:

```bash
docker compose exec web python manage.py test
```

If the stack is not running, use `docker compose run --rm web <command>`
instead of `docker compose exec`.

### Useful commands

```bash
docker compose up -d --build          # build and start everything
docker compose down                   # stop (keeps the database volume)
docker compose down -v                # stop and delete the database
docker compose logs -f web            # tail the application log

docker compose exec web python manage.py migrate
docker compose exec web python manage.py seed_packages
docker compose exec web python manage.py seed_packages --list   # preview, no writes
docker compose exec web python manage.py createsuperuser
docker compose exec web python manage.py test
docker compose exec web python manage.py shell
```

## Packages

`seed_packages` is idempotent — it matches on the package name, so re-running
it updates prices in place and never duplicates rows.

| Package | Price (KES) | Duration | Down / up | Devices |
| ------- | ----------: | -------: | --------- | ------: |
| 1 Hour  | 10 | 1 hour | 2000 / 1000 kbps | 1 |
| 2 Hours | 20 | 2 hours | 2000 / 1000 kbps | 1 |
| 4 Hours | 35 | 4 hours | 3000 / 1500 kbps | 1 |
| 8 Hours | 40 | 8 hours | 4000 / 2000 kbps | 2 |
| 1 Day | 50 | 1 day | 4000 / 2000 kbps | 2 |
| 3 Days | 120 | 3 days | 6000 / 3000 kbps | 3 |
| 1 Week | 175 | 7 days | 8000 / 4000 kbps | 3 |
| 1 Month | 560 | 30 days | 10000 / 5000 kbps | 5 |

All packages are currently uncapped on data (`data_limit_mb` is null, meaning
unlimited). Speeds and device limits are defaults — edit them in the admin or
in `packages/management/commands/seed_packages.py`.

Packages that exist in the database but not in the seed list are **reported and
left alone**, never deleted: vouchers and payments reference them.

## Data model

| Model | Purpose |
|---|---|
| `Package` | A sellable plan: price, duration, optional data cap, speeds, device limit |
| `Customer` | A subscriber identified by phone number |
| `Voucher` | A prepaid 8-character access code, optionally grouped into a batch |
| `Payment` | One checkout attempt; an audit log, never edited by hand |
| `SessionLog` | One device's authenticated session and its data usage |

All models carry `created_at` / `updated_at` from `core.models.TimeStampedModel`.

### Phone number normalization

`Customer.phone` is always stored as `254XXXXXXXX`. A validator accepts what
customers actually type and normalizes it:

| Input | Stored as |
| --- | --- |
| `0712345678` | `254712345678` |
| `+254 712 345 678` | `254712345678` |
| `00254712345678` | `254712345678` |
| `254712345678` | `254712345678` |
| `712345678` | `254712345678` |

Both `2547` (Safaricom) and `2541` (Airtel) prefixes are accepted.

Normalization runs in `Customer.clean()` as well as `Customer.save()`.
Django discards the return value of a field validator, so a validator alone
would never rewrite the value — and uniqueness checks would run against the
un-normalized form.

### Voucher codes

Eight characters drawn with `secrets` from a 24-character alphabet:

```
ACDEFGHJKMNPQRTUVWXY34679
```

Ambiguous glyph pairs are excluded so codes survive being read aloud or retyped
from a printed slip: `0/O`, `1/I/L`, `2/Z`, `5/S`, `8/B`. That leaves roughly
110 billion combinations.

Bulk generation checks candidate codes for collisions in a single query rather
than one query per code, and tags every voucher in a run with the same
`batch_id` (a UUID).

## Admin

| Area | What you can do |
| --- | --- |
| Packages | Full CRUD, price and active flag editable inline |
| Customers | Search by phone, block / unblock in bulk, see lifetime value |
| Vouchers | Generate in bulk (package + quantity), revoke in bulk, filter by batch |
| Payments | **Read-only** — add, change and delete are all disabled |
| Session log | Browse sessions, durations and termination reasons |

Payments are deliberately view-only. They are written by the payment
integration and act as the ledger of record; letting staff hand-edit them would
let the books drift from reality.

The voucher admin has a **Generate vouchers in bulk** button on the changelist
toolbar, which opens a form asking for a package, a quantity and optionally a
pre-print validity window in days. After generating, you are redirected to the
changelist filtered to that batch.

## Dashboard

`/dashboard/` is restricted to active staff users; anyone else is redirected to
the admin login. It shows:

- Revenue today, this week (from Monday) and this month — successful payments only
- Active and unused voucher counts
- Payment totals grouped by status
- A Chart.js bar chart of daily revenue for the last 30 days

All period boundaries are computed in `Africa/Nairobi` local time, matching the
timezone `TruncDate` uses when bucketing, so revenue is not misattributed by the
UTC offset.

## Configuration

| Variable | Purpose |
| --- | --- |
| `DJANGO_SECRET_KEY` | **Required.** Signing key. Must be replaced and at least 32 characters, or the app refuses to boot |
| `DJANGO_DEBUG` | `True` for local development, `False` in production |
| `DJANGO_ALLOWED_HOSTS` | Comma separated hostnames |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | Comma separated origins, if not same-origin |
| `DJANGO_TIME_ZONE` | Defaults to `Africa/Nairobi` |
| `DJANGO_SECURE_COOKIES` | Force `Secure` cookies and HSTS. Defaults on when `DEBUG` is off |
| `DJANGO_SECURE_SSL_REDIRECT` | Set to `1` only if no proxy already redirects to HTTPS |
| `DJANGO_LOG_LEVEL` | Root log level, defaults to `INFO` |
| `POSTGRES_DB` / `_USER` / `_PASSWORD` | Database credentials |
| `POSTGRES_HOST` / `_PORT` / `_CONN_MAX_AGE` | `db` and `5432` inside Compose |
| `REDIS_URL` | `redis://redis:6379/0` inside Compose |
| `GUNICORN_WORKERS` / `_TIMEOUT` / `_PORT` | Defaults `3` / `60` / `8000` |

`DJANGO_SECRET_KEY` and `POSTGRES_PASSWORD` are required and have no defaults.
There is an explicit guard against the placeholder value shipped in
`.env.example`, because a forgotten `cp .env.example .env` would otherwise
produce a publicly known signing key.

### Deploying

1. Set `DJANGO_DEBUG=False`.
2. Generate fresh secrets; never reuse the development ones.
3. Terminate TLS in front of the app and forward `X-Forwarded-Proto`.
4. Leave `DJANGO_SECURE_SSL_REDIRECT=0` if the proxy handles the redirect.
5. Set `DJANGO_ALLOWED_HOSTS` and, if the app is on a different origin from the
   proxy, `DJANGO_CSRF_TRUSTED_ORIGINS`.
6. Back up the `pgdata` volume; it holds every ledger table.

Check the production posture with:

```bash
docker compose exec web python manage.py check --deploy
```

## Dependencies

Every version is pinned exactly, so a rebuild months from now produces the same
image.

### Runtime — `requirements.txt`

| Package | Version | Why it is needed |
| --- | --- | --- |
| `Django` | 5.2.17 | The framework: ORM, migrations, admin, auth, templates, settings |
| `psycopg[binary]` | 3.3.6 | PostgreSQL driver. The `binary` extra ships prebuilt libpq, so the image needs no compiler or `libpq-dev` build chain |
| `redis` | 8.1.0 | Client library used by Django's Redis cache backend, which backs sessions and caching |
| `gunicorn` | 23.0.0 | WSGI server. Django's built-in server is single-threaded and unsuitable for production |
| `whitenoise` | 6.12.0 | Serves collected static files (admin CSS/JS) straight from gunicorn, so no separate web server or CDN is needed to get started |

### Development — `requirements-dev.txt`

| Package | Version | Why it is needed |
| --- | --- | --- |
| `pyflakes` | 4.0.1 | Flags unused imports and undefined names. Runs in CI, needs no configuration |

The dev requirements are kept in a separate file so the production image only
ever contains what it needs to serve requests.

### Deliberately absent

- **Celery / a task queue.** Nothing needs background processing yet. Expiry
  sweeping will need one; voucher generation does not.
- **Django REST Framework.** There is no public API. The admin site and the
  dashboard are the only interfaces so far.
- **A CSS framework.** The dashboard reuses the admin's own stylesheet.
- **Model factories or mocking libraries.** Tests build model instances
  directly, which keeps them readable at this size.

## Continuous integration

`.github/workflows/ci.yml` runs on every push to `main`, every pull request, and
on demand from the Actions tab. Three independent jobs:

| Job | What it does |
| --- | --- |
| `lint` | `pyflakes` over the whole tree — catches unused imports and undefined names |
| `test` | Starts a PostgreSQL 16 and a Redis 7 service, then runs `manage.py check`, `makemigrations --check` (fails if a model change has no migration) and the full test suite |
| `docker-build` | Builds the web image without pushing it, catching a broken Dockerfile or an unpinned dependency |

Notes:

- CI runs with `DJANGO_DEBUG=False`, so the settings exercised there match
  production rather than local development.
- The `DJANGO_SECRET_KEY` and `POSTGRES_PASSWORD` in the workflow file are
  throwaway values that exist only inside the ephemeral runner. Real secrets are
  never committed.
- A new push to a branch cancels the run already in progress for that branch.
- The workflow requests `contents: read` only.
- The PostgreSQL service credentials are repeated inside the job rather than
  reused from the top-level `env`, because GitHub does not expose the `env`
  context to service definitions. If you change one, change both.

To require CI to pass before merging, add a **required status check** on `main`
under **Settings → Branches → Branch protection rules** (or a repository
ruleset). Require `Lint`, `Checks and tests` and `Docker image builds`.

> **Not available on this plan.** Branch protection and repository rulesets for
> a *private* repository require GitHub Pro or higher. On a free account GitHub
> returns `403 Upgrade to GitHub Pro or make this repository public`, so CI here
> is advisory: check the run result on the Actions tab before merging. Upgrade
> the plan or use the public-visibility route if you need server-side
> enforcement.

## Tests

```bash
docker compose exec web python manage.py test
```

77 tests cover phone normalization, voucher code generation and bulk generation,
revenue period boundaries, dashboard access control, the read-only payment
admin, every admin action, and the seed command's idempotency.

## Status

Implemented:

- Package catalogue with the `seed_packages` command
- Customer, voucher, payment and session models with admin interfaces
- Bulk voucher generation, revocation, customer blocking
- Staff dashboard with revenue reporting

Not implemented yet — deliberately, with no placeholder code:

- **M-Pesa integration.** The `Payment` model has the fields an M-Pesa callback
  needs (`checkout_request_id`, `mpesa_receipt`, `raw_callback`, `failure_reason`)
  but nothing populates them yet. Because payments are an audit log, the code
  that writes them must land before the ledger is trusted.
- **Voucher redemption.** `Voucher.activate()` does not exist; status moves
  between `unused`, `active`, `expired` and `revoked` are not yet automated.
  Expiry is currently evaluated at read time via `Voucher.is_expired`; a
  scheduled job is still needed to persist the transition.
- **RADIUS / CoovaChilli integration.** No packet handling, no device
  authorization, no accounting. This is what will actually grant bandwidth when
  a code is redeemed.

## Project layout

```
.
├── core/                     shared TimeStampedModel base and field validators
├── packages/                 Package model, admin, seed_packages command
├── customers/                Customer model, admin, block/unblock actions
├── vouchers/                 Voucher model, code generation service, bulk admin
├── payments/                 Payment audit log, read-only admin
├── sessions_log/             SessionLog model and admin
├── dashboard/                staff dashboard: views, reporting queries, template
├── hotspot/                  Django project: settings, urls, wsgi/asgi
├── .github/workflows/ci.yml  lint, checks + tests, docker build
├── Dockerfile                web image, runs as a non-root user
├── docker-compose.yml        web + db + redis with healthchecks
├── requirements.txt          pinned runtime dependencies
├── requirements-dev.txt      pinned development-only tooling
└── entrypoint.sh             migrate -> collectstatic -> gunicorn
```

The project is mounted into the `web` container as a volume, so code edits are
picked up on restart without rebuilding the image. Use `--build` after changing
dependencies.

## Licence

Private and proprietary. All rights reserved.