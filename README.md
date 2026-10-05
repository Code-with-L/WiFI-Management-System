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
| `MPESA_ENV` | `sandbox` or `production` |
| `MPESA_CONSUMER_KEY` / `_SECRET` | Daraja app credentials |
| `MPESA_SHORTCODE` / `_PASSKEY` | Paybill or Till number and its passkey |
| `MPESA_TRANSACTION_TYPE` | `CustomerPayBillOnline` (paybill) or `CustomerBuyGoodsOnline` (till) |
| `MPESA_CALLBACK_BASE_URL` | Public HTTPS base URL Safaricom can reach |
| `MPESA_CALLBACK_SECRET` | **Required in production.** Random token guarding the unsigned callback |
| `MPESA_ALLOWED_CALLBACK_IPS` | Optional Safaricom IP allowlist; empty disables it |
| `MPESA_TIMEOUT_SECONDS` / `_MAX_RETRIES` / `_BACKOFF_FACTOR` | HTTP client tuning, defaults `15` / `3` / `1.5` |
| `PAYMENT_RATE_LIMIT_PER_IP` / `_PER_PHONE` | Initiate-endpoint throttling, defaults `10` per 60s and `3` per 120s |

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

## M-Pesa (Daraja STK Push)

Payments are collected with Safaricom's Daraja STK Push ("Lipa na M-Pesa
Online"). A customer posts their phone number and a package, gets an M-Pesa
prompt on their handset, enters their PIN, and Safaricom calls back the server.
Only once that callback reports success is a voucher issued.

### API

All three endpoints are public and JSON-only. The first two are unauthenticated
by design — they are called from a captive portal before the customer has any
account.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/payments/initiate/` | Start a payment and fire the STK push |
| `GET` | `/api/payments/<id>/status/?token=…` | Read the outcome |
| `POST` | `/api/mpesa/callback/<secret>/` | Safaricom's callback (configured by Daraja) |

```bash
# Start a payment. Returns the token needed to poll the status.
curl -X POST http://localhost:8000/api/payments/initiate/ \
  -H 'Content-Type: application/json' \
  -d '{"phone": "0712345678", "package_id": 1}'

# {"payment_id": 42, "status_token": "…", "status": "pending"}

# Poll until it succeeds; the voucher code appears in the response.
curl "http://localhost:8000/api/payments/42/status/?token=<status_token>"
```

### Why the status endpoint needs a token

Payment IDs are sequential, and a voucher code is a bearer token: whoever holds
it gets the bandwidth. An endpoint keyed on the payment ID alone would let
anyone walk `1, 2, 3…` and harvest every paid voucher. So `initiate` returns a
random `status_token` once, and the status endpoint returns `404` without it.

### Idempotency and lost callbacks

Safaricom retries callbacks, and sometimes none arrive at all. Both are handled:

- The row is locked with `select_for_update()` for the whole state change, and
  an already-successful payment returns immediately. **One payment can only ever
  issue one voucher**, no matter how many callbacks arrive.
- `reconcile_pending_payments` asks Daraja directly (STK Query) about any payment
  pending between 2 minutes and 24 hours. Anything older is treated as abandoned
  and failed. It is idempotent, so schedule it as often as you like:

```bash
docker compose exec web python manage.py reconcile_pending_payments
```

It runs automatically every minute from the Celery worker (see
[Background jobs](#background-jobs)). The management command above is still the
supported way to run it once by hand.

### Guard rails

| Risk | Handling |
| --- | --- |
| Unsigned callback forged | Long random secret in the URL path, compared with `hmac.compare_digest`; optional Safaricom IP allowlist |
| Amount mismatch | Payment failed and flagged `needs_manual_review`; **no voucher issued** |
| Receipt reused on a second payment | Second payment failed and flagged |
| Double-clicked pay button | Same phone + package pending within 120s is rejected with `409` |
| Daraja down or slow | Network errors and 5xx retried with exponential backoff, then the payment fails cleanly rather than hanging |
| Callback storm | Every valid callback path returns `200` immediately, including for malformed bodies |
| Voucher-code guessing | 404 on a token mismatch, and the response never contains a code without one |
| Config missing or left as the placeholder | Payment fails with an explicit reason instead of raising a 500 |

`needs_manual_review` is the operator queue. A payment reconciled through STK
Query is marked successful but flagged, because that response carries neither
the amount nor the receipt number, so it cannot be fully verified.

### Sandbox testing

1. Create an app at <https://developer.safaricom.co.ke> and subscribe to
   "Lipa na M-Pesa Online".
2. Put the consumer key and secret in `.env`, plus the sandbox paybill `174379`
   and its published passkey.
3. Expose the app over HTTPS: `ngrok http 8000`, then set
   `MPESA_CALLBACK_BASE_URL` to the ngrok URL.
4. Generate a real `MPESA_CALLBACK_SECRET` and set it in `.env`.
5. `docker compose up -d --build`, then POST to `/api/payments/initiate/` with
   `{"phone": "254708374149", "package_id": 1}`. That MSISDN is Safaricom's
   sandbox test number and completes without a real PIN prompt.
6. Watch the callback arrive in the ngrok inspector on <http://127.0.0.1:4040>,
   then poll the status endpoint until `voucher_code` appears.

Before going live: switch `MPESA_ENV` to `production`, use your production
shortcode and credentials, serve a real HTTPS domain, enable
`MPESA_ALLOWED_CALLBACK_IPS` with Safaricom's current ranges, and make sure the
server clock is NTP-synced (the Daraja password scheme is time sensitive).

## Customer portal

The site root (`/`) is a mobile-first customer portal. No framework, no build
step: Django templates, one vendored copy of HTMX, and one hand-written
stylesheet. It is built for a phone on a slow or metered connection inside a
captive portal browser.

### Pages

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Package list, one card per active package |
| `GET` | `/buy/<id>/` | Confirm the package, collect the phone number |
| `POST` | `/buy/<id>/pay/` | Fire the STK push, redirect to the waiting screen |
| `GET` | `/pay/` | "Check your phone" screen, polls via HTMX |
| `GET` | `/pay/status/` | Polled fragment: pending / success / failed / timed out |
| `GET` `POST` | `/sign-in/` | Sign in with phone + voucher code |
| `POST` | `/sign-out/` | Clear the session |
| `GET` | `/account/` | Remaining time, data used, devices connected |
| `GET` | `/account/payments/` | This customer's own payments, paginated |
| `GET` `POST` | `/redeem/` | Activate a code bought by cash or over WhatsApp |
| `GET` `POST` | `/recover/` | Lost code: phone in, masked code out |
| `POST` | `/recover/reveal/` | Reveal the full code once the M-Pesa receipt matches |

Add `?lang=sw` to any page to switch to Kiswahili; the choice is remembered in
the session.

### Purchase flow

1. `/buy/<id>/` shows the package and asks for the paying phone number.
2. Posting it calls the existing `payments.services.initiate_payment` — no
   payment logic is duplicated in the portal.
3. The customer lands on `/pay/`, which polls `/pay/status/` every 3 seconds.
4. Pending fragments keep the polling attributes; the terminal ones drop them,
   which is what stops the loop. After 2 minutes the screen offers **Retry** and
   **I already paid** (which routes to receipt verification).
5. On success the voucher code is shown large, with a copy button.

The payment's `public_token` is held in the **session**, never in the URL, and
the fragment looks the payment up by token alone. Neither the token nor the
sequential payment id is ever in a link, and a guessed token returns 404.

### Security

| Concern | How it is handled |
| --- | --- |
| Enumeration | One message for "no such phone", "wrong code" and "blocked" |
| Harvesting voucher codes | Codes are only shown after signing in with the code, or after matching an M-Pesa receipt |
| Brute force | 5 attempts, then a 15-minute lockout, counted per IP **and** per phone in the cache |
| Voucher code in a URL | Never; session cookie holds an opaque id and the server-side session holds the state |
| CSRF | On every form; `CSRF_COOKIE_SECURE` applies in production |
| SQL injection | ORM throughout; `redeem_voucher` uses `select_for_update` |
| XSS | Templates auto-escape; no inline scripts, enforced by CSP |
| Clickjacking / sniffing / referrer leak | `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, CSP |
| Indexing | `noindex, nofollow` |
| Blocked customers | Polite message, cannot buy, redeem or sign in; a block mid-session drops the session on the next request |
| Double payment | Submit button disables on click, and `initiate_payment` rejects a duplicate pending payment within 120s |

The CSP is `script-src 'self'` with no `unsafe-inline`, which is why all
JavaScript lives in `portal/static/portal/portal.js` rather than in templates.

### Reusing what already exists

The portal deliberately does **not** reimplement anything:

- `core.validators.normalize_kenyan_phone` — every phone field cleans through it
- `payments.services.initiate_payment` — the only way a portal payment starts
- `vouchers.models.Voucher` — codes are generated by the model, never here
- `sessions_log.SessionLog` — usage figures are summed from real session rows

### Running it

```bash
docker compose up -d --build
docker compose exec web python manage.py seed_packages   # if not already seeded
```

Open <http://localhost:8000/>. Nothing extra to configure: the portal works
with M-Pesa unconfigured, in which case payments fail cleanly with a readable
message instead of erroring.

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
| `requests` | 2.34.2 | HTTP client for the Daraja M-Pesa API |

### Development — `requirements-dev.txt`

| Package | Version | Why it is needed |
| --- | --- | --- |
| `pyflakes` | 4.0.1 | Flags unused imports and undefined names. Runs in CI, needs no configuration |

The dev requirements are kept in a separate file so the production image only
ever contains what it needs to serve requests.

### Deliberately absent

- **Django REST Framework.** There is no public API. The admin site and the
  dashboard are the only interfaces so far.
- **A CSS framework.** The dashboard reuses the admin's own stylesheet.
- **Model factories or mocking libraries.** Tests build model instances
  directly, which keeps them readable at this size.

## Billing and invoicing

Counter sales (routers, cables, printed vouchers, installation) are invoiced
through the `billing` app at **`/billing/`**. Every successful M-Pesa package
payment also gets a paid receipt automatically, so the ledger covers both channels.

### Who may do what

| Group | Can |
| --- | --- |
| **Cashier** | create, edit, issue and print invoices; record payment |
| **Manager** | everything above, plus voiding, products, and the revenue reports |

Both groups are created by a data migration and their permissions are assigned
after Django has created the permission rows. Every screen is staff-only *and*
group-checked; a staff user in neither group can see nothing. Superusers pass.

### Money rules

- **Nothing issued or paid is ever deleted.** Drafts are hard-deleted; anything
  else is *voided* with a required reason, recorded with who and when. Voiding
  returns any stock the issue took.
- **Prices are snapshotted.** A line keeps its own description and price, so
  editing a Product tomorrow cannot rewrite an invoice printed today. Issuing
  freezes what is on the line rather than re-reading the product, because the
  customer was quoted the number on screen.
- **Rounding:** every amount is a `Decimal` quantised to 2dp, `ROUND_HALF_UP`. A
  line is rounded once from `qty x unit price`, and the invoice total is the sum
  of the already-rounded lines, so the printed lines always add up to the printed
  total. No float ever touches a price.
- **Numbers** are `INV-<year>-<6 digits>`, allocated from a counter row locked
  with `SELECT ... FOR UPDATE`, so two cashiers issuing at the same moment cannot
  collide.

### Stock

Set `track_stock` on a product to count it. Issuing decrements stock, is refused
if there is not enough, and voiding puts it back exactly once.

### Printing

`/billing/invoice/<n>/print/?layout=a4` and `?layout=thermal` give an A4 invoice
and an 80mm receipt. Add `&duplicate=1` for a reprint, which prints a DUPLICATE
watermark and is logged — that is the copy someone might present twice. Every
print writes a `PrintLog` with who, when and which layout.

**PDF is print-to-PDF from the browser**, not a server-side library: the print
stylesheet sets the paper width per layout and the browser's "Save as PDF" does
the rest. A PDF dependency was not added because it could not be verified to
install in the image from this environment, and an unverified dependency that
breaks the Docker build is worse than a browser dialog.

### M-Pesa receipts

The hook lives in `billing`, not in the payment code: `payments` is an audit log
and stays unaware of invoicing. It runs on `transaction.on_commit` and is
idempotent per payment, enforced by a unique constraint on
`Invoice.source_payment`.

For payments that predate the app, or whose receipt failed to raise:

```bash
python manage.py backfill_invoices --dry-run
python manage.py backfill_invoices
```

### Reports

`/billing/reports/` defaults to this month and takes two dates, read as
**Africa/Nairobi** days. It shows totals by day, by payment method and by source
(M-Pesa packages vs counter sales), the top products and packages, and voided
totals **separately** so they are never silently netted off. `?format=csv` exports
the same figures. Everything is database aggregation; there are no per-row loops.

### Audit

`AuditLog` records creates, issues, voids, reprints, and price/stock/activation
changes with who, when and what changed. It is read-only in the admin, and no
code path updates or deletes an entry.

## Background jobs

Scheduled work runs on Celery with the broker on Redis and the schedule stored in
the database by `django-celery-beat`, so it is editable in the admin and survives
a restart.

### Running the worker and beat

Both are ordinary Compose services built from the same image as `web`:

```bash
docker compose up -d worker beat
docker compose logs -f worker
docker compose logs -f beat
```

Outside Compose:

```bash
celery -A hotspot worker -l info
celery -A hotspot beat -l info --scheduler django_celery_beat.schedulers:DatabaseScheduler
```

A single-process alternative, with no worker or beat at all:

```bash
CELERY_TASK_ALWAYS_EAGER=True python manage.py runserver
```

### The schedule

| Job | Schedule | What it does |
| --- | --- | --- |
| `jobs.reconcile_pending_payments` | every minute | STK Query for pending payments older than 2 minutes |
| `jobs.expire_vouchers` | every minute | Expire vouchers past `expires_at`, drop their RADIUS rows, disconnect |
| `jobs.ingest_radius_accounting` | every minute | Mirror `radacct` into `SessionLog` |
| `jobs.close_stale_sessions` | every 5 minutes | Close `radacct` rows whose router stopped reporting |
| `jobs.alert_manual_review` | every 5 minutes | Alert on payments needing review and on stuck payments |
| `jobs.healthcheck_heartbeat` | every minute | Write a heartbeat; alert if Celery or reconcile is unhealthy |
| `jobs.cleanup` | daily at 03:00 | Prune `radpostauth`; fail abandoned pending payments |

To view or edit it, use the admin at **/admin/django_celery_beat/periodictask/**,
or from the command line:

```bash
python manage.py sync_celery_schedule --show        # print only
python manage.py sync_celery_schedule               # add anything missing
python manage.py sync_celery_schedule --reschedule  # overwrite edits too
```

`jobs/migrations/0001_default_schedule.py` seeds the rows on first deploy, so a
fresh install needs no manual step.

### Behaviour worth knowing

- **Idempotent.** Every job can run twice with no effect, because the underlying
  service functions are.
- **Locked.** Each job takes a Redis lock (`cache.add`) so a slow run and the
  next tick do not overlap. A run that finds the lock held skips and says so:
  `job=jobs.ingest_radius_accounting skipped: another run holds the lock`.
- **One bad row never kills the batch.** Failures are logged and counted, and the
  run continues; only a whole-task failure is re-raised so Celery can log it.
- **One log line per run**, e.g.
  `job=jobs.ingest_radius_accounting ok seen=12 created=3 updated=1 skipped=0 failed=0`.
- **Task defaults** are in `hotspot/settings.py`: `acks_late`, a 300s time limit,
  and `prefetch_multiplier=1`.

### Alerts

Two channels, both optional and configured by environment variable: a Telegram
bot (`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`) and email (`ALERT_EMAIL_TO`
plus Django's `EMAIL_*` settings). Whichever is configured is used; with neither,
each alert is logged as a warning.

| Alert | Fires when | What it means |
| --- | --- | --- |
| Payment needs manual review | A payment has `needs_manual_review` and has not been alerted yet | We could not fully verify it — an amount mismatch, a duplicate receipt, or a payment settled by STK Query with no callback. Resolve it from the admin. |
| Payments stuck pending | A payment has been pending over 30 minutes | Usually Safaricom is unreachable, or the callback is not arriving. Reconcile will retry; investigate if it persists. |
| Celery heartbeat is stale | No heartbeat for over 3 minutes | The worker or beat is not running. This is the alert that tells you the alerting itself is broken. |
| Payment reconcile keeps failing | `reconcile_pending_payments` failed 3 times in a row | Daraja is unreachable or credentials are wrong. Check `MPESA_*`. |

Alerts are **rate limited to one per issue per hour**, so a fault that lasts a
day does not produce a day of notifications. Messages never contain secrets,
amounts, receipts or full phone numbers — phone numbers are masked
(`2547****678`).

### Reading the health of the system

The staff dashboard has a **System health** panel: last heartbeat, last
successful run per job, payments awaiting review (linked to the filtered admin
list), pending payments over 10 minutes, and active RADIUS sessions. Red means
the job has not succeeded within three minutes.

The worker and beat also have Compose healthchecks. The beat check is process
liveness only, because beat registers no worker; the dashboard heartbeat is what
detects a beat that is alive but not sending.

### A note on the legacy poller

`deploy/docker-compose.radius.yml` also defines `radius-worker`, which polls
accounting every 15 seconds. Celery now does that work on a schedule, so running
both means the same sweep executes twice and duplicate disconnect packets go
out. The poller is behind a profile and off by default:

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.radius.yml \
  --profile legacy-poller up -d
```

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

115 tests cover phone normalization, voucher code generation and bulk generation,
revenue period boundaries, dashboard access control, the read-only payment
admin, every admin action, and the seed command's idempotency. The M-Pesa suite
mocks Daraja's transport, so the full flow — push, callback, duplicate callback,
amount mismatch, duplicate receipt, cancellation, reconciliation and the rate
limits — runs offline.

## Status

Implemented and tested:

- Package catalogue with the `seed_packages` command
- Customer, voucher, payment and session models with admin interfaces
- Bulk voucher generation, revocation, customer blocking
- Staff dashboard with revenue reporting
- M-Pesa Daraja STK Push: initiation, callbacks, reconciliation, rate limiting
- Voucher redemption and the lost-code recovery flow in the customer portal
- FreeRADIUS integration: `radcheck`/`radusergroup` sync, device authorization,
  accounting ingest into `SessionLog`, machine-readable reject reasons, and
  CoA disconnect for expired, revoked and over-quota vouchers
- Background jobs: reconciliation, expiry, accounting ingest, stale-session
  cleanup, alerting and a heartbeat health panel
- Billing: invoices, sequential numbering, stock, A4/thermal printing, M-Pesa
  receipts, sales reports with CSV export, and an append-only audit log

## Putting it behind nginx

Gunicorn is published on **loopback only** by default
(`GUNICORN_BIND_HOST=127.0.0.1`), so the only thing that can reach it is nginx on
the same host. Do not set `GUNICORN_BIND_HOST=0.0.0.0` outside local
development: `manage.py check --deploy` raises `core.W002` if you do while
`DJANGO_DEBUG` is off.

A working `/etc/nginx/sites-available/hotspot`:

```nginx
server {
    listen 80;
    server_name hotspot.example.co.ke;
    # Certbot's challenge must stay reachable over plain HTTP.
    location /.well-known/acme-challenge/ { root /var/www/html; }
    location / { return 301 https://$host$request_uri; }
}

server {
    listen 443 ssl http2;
    server_name hotspot.example.co.ke;

    ssl_certificate     /etc/letsencrypt/live/hotspot.example.co.ke/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/hotspot.example.co.ke/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;

    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;

    # A voucher code or a M-Pesa token must never reach a third party in a
    # Referer header.
    add_header Referrer-Policy "no-referrer" always;

    # Uploads are small; 5m is generous and bounds a slowloris.
    client_max_body_size 5m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;

        # The two headers the app actually reads. Both matter:
        #   X-Forwarded-Proto  -> request.is_secure(), so the Secure cookie flag
        #                         and HSTS behave correctly behind the proxy
        #   X-Forwarded-For    -> only consulted when the peer's address is in
        #                         DJANGO_TRUSTED_PROXY_IPS
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        proxy_read_timeout 60s;
    }

    # Long enough for an interactive admin session, short enough that a stolen
    # cookie is not useful for long.
    location = /admin/login/ {
        limit_req zone=admin burst=10;
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}

# Needs http {} -> limit_req_zone $binary_remote_addr zone=admin:10m rate=10r/m;
# in the nginx.conf http block, to blunt admin credential stuffing.
```

Two settings must agree with this, and `check --deploy` will tell you if they
do not:

```bash
DJANGO_SECURE_COOKIES=1                  # Secure cookies + HSTS
DJANGO_SECURE_SSL_REDIRECT=0             # nginx already redirects; leave Django alone
DJANGO_CSRF_TRUSTED_ORIGINS=https://hotspot.example.co.ke
DJANGO_TRUSTED_PROXY_IPS=127.0.0.1       # nginx runs on this host
```

`$proxy_add_x_forwarded_for` **appends**, so the leftmost entry is the real
client as long as nothing else prepends. That is why the app also checks the
immediate peer against `DJANGO_TRUSTED_PROXY_IPS`: a client that sends its own
`X-Forwarded-For` cannot become a trusted peer, so the header it forges is
ignored. If you change nginx to *set* the header instead, that is still fine.

If you use a containerised proxy (Traefik, Caddy) put its container address in
`DJANGO_TRUSTED_PROXY_IPS` and update the compose healthcheck accordingly.

## Data retention

Kenya's Data Protection Act treats a phone number, a MAC address and an IP
address as personal data that must not be kept longer than necessary. The
`jobs.retention` job runs daily at 03:30 and enforces two windows:

| What | Default | What it does |
|---|---|---|
| `radacct`, `SessionLog` | `RETENTION_SESSIONS_DAYS=365` | Deletes **closed** sessions older than the window. Open rows are left to `jobs.close_stale_sessions`, which closes them deliberately and alerts when it cannot. |
| `Payment.raw_callback` | `RETENTION_RAW_CALLBACK_DAYS=90` | Replaces the phone number and any other identifier inside the stored Safaricom payload, keeping only `Amount` and `MpesaReceiptNumber` for reconciliation. |

Three properties are enforced by tests in `jobs/tests/test_retention.py`:

- **Money is never touched.** No `Payment`, `Invoice` or `InvoiceItem` row is
  ever deleted, and `amount`, `mpesa_receipt`, `result_code`, `status`,
  `Invoice.total`, `InvoiceItem.qty` and `InvoiceItem.unit_price` are never
  rewritten. `Payment.phone` is also left alone: it is business data, not the
  callback payload.
- **Redaction is an allowlist.** Only the two metadata keys reconciliation needs
  survive, so anything Safaricom adds to that payload later is dropped by
  default rather than becoming personal data nobody thought about.
- **Idempotent and batched.** A second run in the same day changes nothing, and
  work is done in bounded chunks so a large backlog is not one long transaction.

Adjust the windows in `.env`; both are plain integers in days.

## Backup and restore

The `pgdata` volume is the only copy of the payment ledger, the voucher ledger,
the audit log and the FreeRADIUS tables. The pre-launch security audit found no
backup mechanism of any kind in the project, so `deploy/backup.sh` was added as
part of that work, and it now encrypts and pushes offsite.

`deploy/backup.sh` does three things in order, and verifies each:

1. **dump** — `pg_dump` in custom format, written inside the container and copied
   out (a shell redirect from `docker compose exec` is not binary-safe
   everywhere, and a mangled dump that looks like a backup is worse than none).
   The table of contents is read back before the file is trusted, then read back
   again after the copy, to catch corruption in transit.
2. **encrypt** — `age` or `gpg`, keyed from the environment. The plaintext dump
   is deleted immediately afterwards. The key never lives in this repository.
3. **push** — `rclone` or `scp` to a second location, then **verified by size**.
   An unverified upload is an assumption, not a backup.

`radacct` is deliberately **included**, even though it is the largest table.
Excluding it was tried and rejected: the radius reply/check views reference
`radacct`, so restoring without it fails with *"relation public.radacct does not
exist"* and leaves a subtly incomplete schema.

### Setting it up

```bash
# One-time: an encryption key. Keep the private half OFF this host if you can;
# it is only needed for restore drills.
age-keygen -o ~/.age/hotspot.key
age-keygen -y ~/.age/hotspot.key      # -> BACKUP_AGE_RECIPIENT

# One-time: an offsite destination, either
rclone config                          # name it, e.g. "gdrive"
# or just an SSH target you can scp to
```

Then in `.env`:

```bash
BACKUP_AGE_RECIPIENT=age1...
BACKUP_RCLONE_REMOTE=gdrive:hotspot-backups
BACKUP_KEEP_DAILY=7
BACKUP_KEEP_WEEKLY=4
```

Retention is `BACKUP_KEEP_DAILY` daily copies plus one per ISO week for
`BACKUP_KEEP_WEEKLY` weeks, so the weekly copies still exist after the daily
rotation has dropped them.

### Scheduling

From cron on the host. Note the scripts call `docker compose`, so they need the
compose project and credentials in the environment:

```bash
# /etc/cron.d/hotspot-backup
SHELL=/bin/sh
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# 03:17 daily: dump, encrypt, upload, prune.
17 3 * * *  hotspot /srv/hotspot/deploy/backup.sh >> /var/log/hotspot-backup.log 2>&1

# 04:42 on Sundays: prove the offsite copy actually restores.
42 4 * * 0  hotspot /srv/hotspot/deploy/restore_drill.sh --from-offsite >> /var/log/hotspot-drill.log 2>&1
```

If you would rather not use cron, add a loop service to a compose override:

```yaml
# docker-compose.backup.yml
services:
  backup:
    image: postgres:16-alpine
    restart: unless-stopped
    depends_on:
      db:
        condition: service_healthy
    environment:
      POSTGRES_USER: ${POSTGRES_USER}
      POSTGRES_DB: ${POSTGRES_DB}
      PGHOST: db
    volumes:
      - .:/repo:ro
    entrypoint: >
      sh -c 'while true; do
        apk add --no-cache age docker-cli docker-cli-compose >/dev/null 2>&1;
        sh /repo/deploy/backup.sh;
        sleep 86400;
      done'
```

Run it with `docker compose -f docker-compose.yml -f docker-compose.backup.yml up -d`.

### The restore drill

A backup you have never restored is a hypothesis. `deploy/restore_drill.sh`
proves otherwise and exits non-zero on failure so cron notices:

```bash
deploy/restore_drill.sh                                  # newest local artifact
deploy/restore_drill.sh --artifact hotspot-2026-10-04-0317.dump.age
deploy/restore_drill.sh --from-offsite                   # fetch the newest offsite first
```

It never touches the live database. It creates a throwaway database, and drops it
on the way out including on failure. It then checks that what came back is
actually usable:

- `pg_restore` reported no errors,
- at least 20 tables are present,
- every table the application needs exists,
- the money tables are queryable and their row counts are reported,
- the `billing_item_*` CHECK constraints survived,
- the restore is not empty.

The final check matters most: a restore that completes cleanly but yields zero
rows everywhere is exactly the failure this exists to catch.

### Restoring for real

```bash
docker compose stop web worker beat
docker compose cp deploy/backups/hotspot-YYYY-MM-DD-HHMM.dump.age db:/tmp/r.dump.age
# Decrypt inside the db container if that is where age lives, or decrypt locally:
#   age -d -i ~/.age/hotspot.key -o /tmp/r.dump /tmp/r.dump.age
docker compose cp /tmp/r.dump db:/tmp/r.dump
docker compose exec -T db pg_restore -U hotspot -d hotspot \
    --clean --if-exists --no-owner --no-acl /tmp/r.dump
docker compose exec -T db rm -f /tmp/r.dump

# Grants do not survive --clean. Without this, every hotspot login fails with
# "permission denied for table radcheck".
docker compose exec -T db psql -U hotspot -d hotspot -f /app/deploy/postgres/radius_role.sql

docker compose start web worker beat
```

Both drill and restore were exercised end to end against a live PostgreSQL
during development: a dump was taken, encrypted with a real `age` key, the
plaintext confirmed deleted, then decrypted and restored into a scratch database
— 41 tables, zero errors, zero warnings.

## Pre-launch security checklist

The pre-launch audit (see `billing/tests/test_security.py` for the regression
tests behind each fixed finding) is done. These remain **production-only**
actions that cannot be completed or verified from a development machine:

- [ ] `DJANGO_DEBUG=False` and `DJANGO_SECURE_COOKIES=1` in the production `.env`.
      Note that an *empty* value now correctly means "derive from DEBUG"; this
      used to silently disable Secure cookies and HSTS.
- [ ] `manage.py check --deploy` passes. `core.W001` means
      `DJANGO_TRUSTED_PROXY_IPS` is empty while DEBUG is off — set it if a proxy
      is in front. `core.W002` means gunicorn is published on every interface.
- [ ] `REDIS_PASSWORD` set to a fresh 16+ character value. The app refuses to
      boot without it when DEBUG is off.
- [ ] nginx installed, configured from the section above, and
      `DJANGO_TRUSTED_PROXY_IPS` set to its address.
- [ ] `DJANGO_CSRF_TRUSTED_ORIGINS` covers the public origin.
- [ ] `RADIUS_SHARED_SECRET` is set, is not the `.env.example` placeholder, and
      matches the router. Without it every disconnect fails silently and
      expired or over-quota customers keep their bandwidth.
- [ ] `RADIUS_CHECK_CLIENT_NET` is **empty**. Set, it adds an accounting client
      covering a whole CIDR with `require_message_authenticator=no`, letting
      anything on the Docker network write forged `radacct` rows.
- [ ] `MPESA_CALLBACK_SECRET` is a fresh 32+ character token registered in the
      Daraja dashboard, and `MPESA_ALLOWED_CALLBACK_IPS` is filled in.
- [ ] `RETENTION_SESSIONS_DAYS` and `RETENTION_RAW_CALLBACK_DAYS` agreed with
      whoever owns data-protection compliance, and `jobs.retention` is enabled at
      `/admin/django_celery_beat/periodictask/`.
- [ ] An `age` or `gpg` key generated, the public recipient in `.env`, and the
      private identity stored somewhere that is not this host's disk.
- [ ] An offsite target configured (`BACKUP_RCLONE_REMOTE` or
      `BACKUP_SSH_TARGET`), `deploy/backup.sh` scheduled from cron, and
      `deploy/restore_drill.sh --from-offsite` scheduled weekly.
- [ ] A restore drill has been run on the production host and reported PASS.
- [ ] Base images are pinned to digests, and the CI actions are pinned to commit
      SHAs. CI is advisory only: there is no branch protection on the free plan.
- [ ] Log shipping is configured and its access level is reviewed, because the
      callback secret and payment status tokens are deliberately kept out of the
      gunicorn access log and only ever written in redacted form.
- [ ] Telegram alert token and chat ID are filled in, and a test alert is
      received.

## Known limitations carried into production

These were found by the audit, judged not to be Critical or High, and left in
place deliberately. Each is a real weakness, not an oversight:

- **`/dashboard/` is `is_staff`-only**, so a Cashier sees today's, this week's and
  this month's takings plus a 30-day revenue series, even though
  `billing.permissions.can_view_reports` says cashiers are kept out of revenue.
  The boundary is also porous via `invoice_list`, which shows every invoice's
  total. Decide deliberately whether cashiers may see takings, then make the
  permission model and the dashboard agree.
- **The redeem page returns a distinct message per failure reason** ("not valid"
  vs "already used" vs "expired"), which is a code-existence oracle. It is now
  rate limited, and the code space is far too large to enumerate, so this is
  defence in depth rather than an open door.
- **`POST /api/payments/initiate/` is unauthenticated and CSRF-exempt**, so
  anyone can trigger an STK prompt to an arbitrary number. It is rate limited per
  IP and per phone.
- **`/admin/` is at a guessable path.**
- **The Django app connects to PostgreSQL as a cluster superuser**, because the
  official `postgres` image creates the bootstrap user as one. The `freeradius`
  role is correctly least-privilege; the application role is not.
- **`_restore_stock` reads the current `track_stock` flag** rather than
  remembering what was actually deducted, so untracking a product between issue
  and void silently loses the returned units.
- **The revenue dashboard and the sales report disagree by design**: the
  dashboard sums `Payment` rows, the report sums `Invoice` rows, and nothing
  reconciles the two.
- **`jobs.status` caches exception text with no expiry**, which can surface
  internal detail on the dashboard.

## Project layout

```
.
|-- core/                     shared TimeStampedModel base and field validators,
                              client-IP resolution, redacted request logging
|-- packages/                 Package model, admin, seed_packages command
|-- customers/                Customer model, admin, block/unblock actions
|-- vouchers/                 Voucher model, code generation service, bulk admin
|-- payments/                 Payment ledger, read-only admin, Daraja client, services
|-- sessions_log/             SessionLog model and admin
|-- dashboard/                staff dashboard: views, reporting queries, template
|-- portal/                   customer portal: templates, vendored HTMX, plain CSS
|-- jobs/                     Celery tasks, Redis lock, alerting, schedule seed
|-- billing/                  invoices, receipts, stock, sales reports, audit log
|-- radius/                   FreeRADIUS schema, sync services, accounting ingest
|-- deploy/                   FreeRADIUS image, WireGuard, DB role, backup.sh,
                              compose overlay
|-- deploy/cloud/             multi-tenant provisioning, per-tenant isolation,
                              updates with rollback, export/import
|-- scripts/                  setup.py, the first-install wizard
|-- hotspot/                  Django project: settings, celery app, urls, wsgi/asgi
|-- .github/workflows/ci.yml  lint, checks + tests, shell scripts, docker build
|-- Dockerfile                web image, runs as a non-root user
|-- docker-compose.yml        web + worker + beat + db + redis with healthchecks
|-- requirements.txt          pinned runtime dependencies
|-- requirements-dev.txt      pinned development-only tooling
|-- SELF_HOSTING.md           tickable checklist for one business on its own machine
|-- CLOUD_OPERATIONS.md       one stack per business: provision, update, verify
`-- entrypoint.sh             migrate -> collectstatic -> gunicorn
```

## Two ways to run it

The same code, delivered two ways.

**One business on its own machine.** Start with [SELF_HOSTING.md](SELF_HOSTING.md):
a tickable checklist from an empty directory to taking real payments, including
nginx, TLS, the router, and the backups you have to prove restore. The wizard
does the first part:

    python scripts/setup.py

**Several businesses on one server.** See
[CLOUD_OPERATIONS.md](CLOUD_OPERATIONS.md). Each business gets its own compose
project, database, Redis, secrets, ports, WireGuard subnet and code directory.
There is no `business_id` column anywhere in the schema, so isolation is physical
rather than a `WHERE` clause that a query could forget.

    sudo deploy/cloud/provision_tenant.sh acme wifi.acme.co.ke
    sudo deploy/cloud/list_tenants.sh
    sudo deploy/cloud/verify_isolation.sh

That document also states plainly what is *not* isolated, because one server
means one kernel, one Docker daemon and one nginx for everyone, and pretending
otherwise would be worse than the gap.

The project is mounted into the `web` container as a volume, so code edits are
picked up on restart without rebuilding the image. Use `--build` after changing
dependencies.


## Licence

Private and proprietary. All rights reserved.
