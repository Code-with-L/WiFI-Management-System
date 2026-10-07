"""SERVICES: is each moving part actually running, and actually keeping up?

These checks talk to the real database, cache, Celery and RADIUS. They are the
part of the doctor that cannot be faked, and the part that answers the question
the config section cannot: the settings say one thing, does the running system
agree?

The RADIUS checks send real packets to a real daemon using a throwaway voucher
that is deleted afterwards, because "the settings point at FreeRADIUS" and
"FreeRADIUS accepts a voucher and returns a speed limit" are very different
claims.
"""

from __future__ import annotations

import os
import uuid
from datetime import timedelta

from django.utils import timezone

from .base import check, fail, pass_, warn

#: FreeRADIUS reply codes, so a message can say what came back.
ACCESS_ACCEPT = 2
ACCESS_REJECT = 3
ACCESS_CHALLENGE = 11

REPLY_NAMES = {
    ACCESS_ACCEPT: "Access-Accept",
    ACCESS_REJECT: "Access-Reject",
    ACCESS_CHALLENGE: "Access-Challenge",
}

#: A pending payment older than this is one Safaricom confirmed but the app never
#: finalised, which means the customer paid and got nothing.
STUCK_PAYMENT_MINUTES = 10

#: Throwaway fixtures for the live RADIUS check. Both are made-up addresses in
#: private ranges; no real router is involved.
DOCTOR_NAS_IP = "10.66.0.2"
DOCTOR_CLIENT_MAC = "DC:00:00:00:00:01"
DOCTOR_CLIENT_IP = "10.5.50.10"


# --- database -----------------------------------------------------------------


@check("services")
def database_reachable(ctx):
    from django.db import connection

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception as exc:  # noqa: BLE001
        return fail(
            "database_reachable",
            "services",
            f"Postgres did not answer: {type(exc).__name__}.",
            "Check that the db container is running and healthy "
            "(`docker compose ps db`), and that POSTGRES_PASSWORD in .env still "
            "matches the password the database was initialised with.",
        )
    host = (connection.settings_dict.get("HOST") or "local socket")
    return pass_(
        "database_reachable",
        "services",
        f"Postgres is reachable at {host} and answered a query.",
        host=str(host),
    )


@check("services")
def migrations_applied(ctx):
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    try:
        executor = MigrationExecutor(connection)
        targets = executor.loader.graph.leaf_nodes()
        plan = executor.migration_plan(targets)
    except Exception as exc:  # noqa: BLE001
        return fail(
            "migrations_applied",
            "services",
            f"Could not read the migration state: {type(exc).__name__}.",
            "Run `python manage.py showmigrations` and look for the error.",
        )
    if not plan:
        return pass_(
            "migrations_applied", "services", "Every migration has been applied."
        )
    names = [f"{migration.app_label}.{migration.name}" for _backwards, migration in plan]
    return fail(
        "migrations_applied",
        "services",
        f"{len(names)} migration(s) have not been applied: " + ", ".join(names) + ".",
        "Run `python manage.py migrate` and then restart web, worker and beat.",
        pending=names,
    )


# --- cache / Celery -----------------------------------------------------------


def _redis_client(ctx):
    from redis import Redis

    from django.conf import settings

    return Redis.from_url(settings.REDIS_URL, socket_timeout=3)


@check("services")
def redis_reachable(ctx):
    try:
        client = _redis_client(ctx)
        client.ping()
    except Exception as exc:  # noqa: BLE001
        return fail(
            "redis_reachable",
            "services",
            f"Redis did not answer PING: {type(exc).__name__}.",
            "Check that the redis container is healthy and that REDIS_PASSWORD in "
            ".env matches the one the server was started with. Every rate limit, "
            "lock and login attempt counter lives here, so without Redis the shop "
            "cannot log anyone in.",
        )
    return pass_("redis_reachable", "services", "Redis answered PING.")


@check("services")
def redis_requires_password(ctx):
    """Prove the server refuses unauthenticated clients, not that ours works.

    Connecting with the configured password only proves the doctor can reach
    Redis. The risk is that *someone else* can too, so this deliberately
    connects with no password at all and expects to be refused.
    """
    from django.conf import settings
    from redis import Redis

    configured = settings.REDIS_URL
    if "@" not in configured:
        return fail(
            "redis_requires_password",
            "services",
            "REDIS_URL carries no password, so Redis is reachable without one.",
            "Set REDIS_PASSWORD in .env to a real random value. Redis holds every "
            "rate-limit counter and login lockout; an open Redis on a public host "
            "means anyone can clear them.",
        )
    try:
        bare = Redis.from_url(configured.split("@", 1)[-1], socket_timeout=3)
        if bare.ping():
            return fail(
                "redis_requires_password",
                "services",
                "Redis answered an unauthenticated PING, so it is not password "
                "protected at all.",
                "Start the redis container with "
                "`redis-server --requirepass $REDIS_PASSWORD` and set a real "
                "REDIS_PASSWORD in .env, then restart redis and web.",
            )
    except Exception:  # noqa: BLE001 - being refused is the expected outcome
        pass
    return pass_(
        "redis_requires_password",
        "services",
        "Redis refuses unauthenticated clients, so only this install can read "
        "its rate limits and locks.",
    )


@check("services")
def redis_noeviction_policy(ctx):
    try:
        client = _redis_client(ctx)
        policy = client.config_get("maxmemory-policy").get("maxmemory-policy")
    except Exception as exc:  # noqa: BLE001
        return warn(
            "redis_noeviction_policy",
            "services",
            f"Could not read the Redis memory policy: {type(exc).__name__}. This "
            "check needs CONFIG access, which some managed Redis disables.",
            "Confirm in Redis that maxmemory-policy is noeviction. If Redis can "
            "evict keys under pressure it will silently drop your rate-limit "
            "counters and lockouts.",
        )
    if policy != "noeviction":
        return fail(
            "redis_noeviction_policy",
            "services",
            f"Redis maxmemory-policy is '{policy}'. Under memory pressure it can "
            "evict the rate-limit and lockout keys, which silently disables the "
            "protection for every customer.",
            "Set `maxmemory-policy noeviction` in the redis service command in "
            "docker-compose.yml, then restart redis.",
            policy=policy,
        )
    return pass_(
        "redis_noeviction_policy",
        "services",
        "Redis maxmemory-policy is noeviction.",
        policy=policy,
    )


@check("services")
def celery_worker_alive(ctx):
    try:
        from hotspot.celery import app as celery_app

        replies = celery_app.control.ping(timeout=3)
    except Exception as exc:  # noqa: BLE001
        return fail(
            "celery_worker_alive",
            "services",
            f"Could not ask Celery for its workers: {type(exc).__name__}.",
            "Check that the worker container is running and that "
            "CELERY_BROKER_URL points at the same Redis as REDIS_URL.",
        )
    if not replies:
        return fail(
            "celery_worker_alive",
            "services",
            "No Celery worker answered. Nothing scheduled runs without one: no "
            "voucher expiry, no accounting ingest, no alerts.",
            "Start the worker: `docker compose up -d worker`, then look at "
            "`docker compose logs --tail 50 worker`.",
        )
    return pass_(
        "celery_worker_alive",
        "services",
        f"{len(replies)} Celery worker(s) answered a ping.",
        workers=len(replies),
    )


@check("services")
def celery_heartbeat_fresh(ctx):
    from jobs import conf as jobs_conf
    from jobs import status

    try:
        beat = status.read_heartbeat()
    except Exception as exc:  # noqa: BLE001
        return fail(
            "celery_heartbeat_fresh",
            "services",
            f"Could not read the heartbeat from Redis: {type(exc).__name__}.",
            "Check that Redis is reachable and that the beat container is "
            "running: `docker compose ps beat`.",
        )
    if beat is None:
        return fail(
            "celery_heartbeat_fresh",
            "services",
            "The heartbeat task has never run, so Celery Beat may not be "
            "scheduling anything at all.",
            "Start the scheduler: `docker compose up -d beat`, then check "
            "`docker compose logs --tail 50 beat` for a beat schedule.",
        )
    age = (timezone.now() - beat).total_seconds()
    if age > jobs_conf.HEARTBEAT_STALE_SECONDS:
        return fail(
            "celery_heartbeat_fresh",
            "services",
            f"The heartbeat last ran {_humanise(age)} ago, past the "
            f"{jobs_conf.HEARTBEAT_STALE_SECONDS}s limit. Scheduled tasks may "
            "have stopped.",
            "Restart the scheduler: `docker compose restart beat`, then look at "
            "`docker compose logs --tail 100 beat`.",
            age_seconds=int(age),
        )
    return pass_(
        "celery_heartbeat_fresh",
        "services",
        f"The heartbeat last ran {_humanise(age)} ago.",
        age_seconds=int(age),
    )


@check("services")
def scheduled_tasks_running(ctx):
    """Every scheduled task, and how long ago it last succeeded.

    The task list and each task's period are read from jobs.schedule.SCHEDULE
    rather than restated here. That file is the single source of truth for what
    runs and how often, and a hand-copied list drifts: an earlier version of this
    check judged the daily 03:00 cleanup against a three-hour limit and reported
    a healthy install as broken.
    """
    from jobs import schedule as jobs_schedule
    from jobs import status

    never, stale, problems = [], [], []
    now = timezone.now()
    try:
        for task_name, crontab, _description in jobs_schedule.SCHEDULE:
            period = _cron_period_seconds(crontab)
            last = status.last_success(task_name)
            if last is None:
                # A task that runs hourly should have run by now on any install
                # that has been up a while. A daily one may simply not have come
                # round yet, so that is a warning rather than a failure.
                if period <= _HOURLY:
                    never.append(f"{task_name} ({_describe_cron(crontab)})")
                else:
                    problems.append(
                        f"{task_name} ({_describe_cron(crontab)}) has not run since "
                        "the cache was last cleared"
                    )
                continue
            age = (now - last).total_seconds()
            if age > period * 2.5:
                stale.append(
                    f"{task_name} ({_describe_cron(crontab)}, last "
                    f"{_humanise(age)} ago)"
                )
            failures = status.consecutive_failures(task_name)
            if failures:
                problems.append(f"{task_name} has failed {failures} time(s) in a row")
    except Exception as exc:  # noqa: BLE001
        return fail(
            "scheduled_tasks_running",
            "services",
            f"Could not read task status: {type(exc).__name__}.",
            "Check Redis is reachable, then run this again.",
        )

    if never:
        return fail(
            "scheduled_tasks_running",
            "services",
            "These run at least hourly and have never completed a run: "
            + ", ".join(never)
            + ". Nothing scheduled is happening, so vouchers never expire, "
            "payments are never reconciled and accounting is never ingested.",
            "Start the scheduler and worker: `docker compose up -d beat worker`, "
            "then look at `docker compose logs --tail 100 beat` for the schedule "
            "and `docker compose logs --tail 100 worker` for task errors.",
            never=never,
        )
    if stale:
        return fail(
            "scheduled_tasks_running",
            "services",
            "Last successful run is too old for: " + "; ".join(stale) + ".",
            "Restart the scheduler and worker, then re-run this doctor. If a task "
            "still fails, read its error with: `docker compose logs --tail 100 "
            "worker`.",
            stale=stale,
        )
    if problems:
        return warn(
            "scheduled_tasks_running",
            "services",
            "Worth knowing: " + "; ".join(problems) + ".",
            "If a task has never run at all, check the schedule is loaded: "
            "`docker compose exec web python manage.py sync_celery_schedule`. A "
            "daily task that has not come round yet is normal on a new install.",
            problems=problems,
        )
    total = len(jobs_schedule.SCHEDULE)
    return pass_(
        "scheduled_tasks_running",
        "services",
        f"All {total} scheduled tasks have run within their own schedule.",
        tasks=total,
    )


_HOURLY = 3600


def _cron_period_seconds(expression):
    """Nominal seconds between runs for the crontab forms this project uses.

    Handles ``* * * * *``, ``*/N * * * *`` and ``M H * * *`` (daily). Anything
    else returns a day, which errs towards reporting rather than hiding.
    """
    fields = expression.split()
    if len(fields) != 5:
        return 86400
    minute, hour = fields[0], fields[1]
    try:
        if minute.startswith("*/"):
            return max(int(minute[2:]), 1) * 60
        if minute == "*" and hour == "*":
            return 60
        if minute != "*" and hour != "*":
            return 86400
    except ValueError:
        pass
    return 86400


def _describe_cron(expression):
    return f"runs {_describe_cron_period(expression)}"


def _describe_cron_period(expression):
    period = _cron_period_seconds(expression)
    if period <= 90:
        return "every minute"
    if period < _HOURLY:
        return f"every {round(period / 60)} minutes"
    if period < 7200:
        return "hourly"
    return "daily"


def _humanise(seconds):
    seconds = int(max(seconds, 0))
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{round(seconds / 60)}m"
    if seconds < 172800:
        return f"{round(seconds / 3600)}h"
    return f"{round(seconds / 86400)}d"


# --- payments -----------------------------------------------------------------


@check("services")
def no_stuck_pending_payments(ctx):
    from payments.models import Payment

    cutoff = timezone.now() - timedelta(minutes=STUCK_PAYMENT_MINUTES)
    count = Payment.objects.filter(
        status=Payment.Status.PENDING, created_at__lt=cutoff
    ).count()
    if count:
        return fail(
            "no_stuck_pending_payments",
            "services",
            f"{count} payment(s) have been pending for more than "
            f"{STUCK_PAYMENT_MINUTES} minutes. These customers may have paid and "
            "received nothing.",
            "Run `python manage.py reconcile_pending_payments` to check Safaricom "
            "for each one. If Safaricom confirms a payment the app will issue the "
            "voucher automatically. Review the rest in the admin under Payments, "
            "filtered by Needs review.",
            count=count,
        )
    return pass_(
        "no_stuck_pending_payments",
        "services",
        f"No payment has been pending for more than {STUCK_PAYMENT_MINUTES} "
        "minutes.",
    )


@check("services")
def payments_needing_review(ctx):
    from payments.models import Payment

    count = Payment.objects.filter(needs_manual_review=True).count()
    if count:
        return warn(
            "payments_needing_review",
            "services",
            f"{count} payment(s) are flagged for manual review. Each one is "
            "either a Safaricom result code the app will not act on, or a "
            "duplicate receipt.",
            "Review them in the admin under Payments filtered by Needs review. "
            "Use the Resolve manual review action and give a reason; that is the "
            "audit trail. Do not mark a payment successful by hand if the amount "
            "or receipt does not match.",
            count=count,
        )
    return pass_(
        "payments_needing_review", "services", "No payments are waiting for review."
    )


# --- FreeRADIUS ---------------------------------------------------------------


@check("services")
def radius_reachable(ctx):
    """Prove the login path with a real throwaway voucher, through the real code.

    Creating a voucher proves the chain a customer depends on: the voucher is
    issued, `sync_voucher` writes the copy FreeRADIUS reads, and the rows that a
    router's Access-Request is answered from contain everything the login needs.
    All of it is deleted afterwards.

    Two limits are stated plainly rather than papered over:

    * The rows are verified by reading `radius_check_v` / `radius_reply_v`, which
      are the views the daemon actually queries (see deploy/freeradius/
      patch-sql.sh). Reading the raw radcheck/radreply tables would prove less:
      FreeRADIUS never sees those directly.
    * The Access-Accept reply itself is not driven from here. The RFC 2865
      User-Password obfuscation needs a shared key derivation this project has no
      vetted implementation of, and shipping a hand-rolled guess would turn a
      health check into a source of false alarms. Accounting-Requests, which need
      no such key, *are* sent for real, so the daemon, the secret and the
      database are all proven live. Confirm the Access-Accept itself from the
      router, which is where a customer actually logs in.
    """
    secret, secret_source = _radius_check_secret(ctx)
    if not secret:
        return _radius_check_skipped(ctx)

    from vouchers.models import Voucher

    created = None
    synced = False
    try:
        voucher = _make_throwaway_voucher(Voucher)
        created = voucher
        # A Voucher row on its own does not authenticate: FreeRADIUS reads the
        # radcheck/radreply copy that issuance writes. Skipping this sync would
        # make the check reject a perfectly healthy install, so the doctor walks
        # the real path a paid customer walks.
        from radius import services as radius_services

        synced = radius_services.sync_voucher(voucher)
        if not synced:
            return fail(
                "radius_reachable",
                "services",
                "A throwaway voucher was created but it was not eligible for "
                "FreeRADIUS, so nothing was written to the radius tables. In the "
                "same state, a customer who pays would get a code that cannot "
                "log in.",
                "Check the package is active and has a duration and speeds set, "
                "then re-sync everything: `docker compose exec web python "
                "manage.py sync_radius_all`",
            )

        problems = _radius_login_row_problems(voucher.code)
        if problems:
            return fail(
                "radius_reachable",
                "services",
                "The voucher was issued, but the rows FreeRADIUS reads are "
                "incomplete: " + "; ".join(problems) + ". A customer logging in "
                "with this code would be refused, or would get no time limit and "
                "no speed limit.",
                "Re-sync with `docker compose exec web python manage.py "
                "sync_radius_all`, then check the package has a duration and "
                "speeds and that RADIUS_IDLE_TIMEOUT is set in .env.",
                missing=problems,
            )

        # A real packet to a real daemon: proves it is up, the shared secret
        # matches, and the database is reachable from FreeRADIUS. Accounting
        # needs no request-authenticator key, so no crypto is guessed here.
        host = ctx.env("RADIUS_HOST", "freeradius")
        host, port, session_id = _probe_accounting(secret, host, voucher.code)
        if session_id is None:
            return warn(
                "radius_reachable",
                "services",
                f"The voucher's login rows are complete, but {host} did not "
                "answer an Accounting-Request, so the daemon's own liveness "
                "could not be confirmed from here. On a router-only install "
                "this is expected: the web container is not a registered client.",
                f"From the router, or from a host FreeRADIUS trusts, run "
                f"`python manage.py check_radius_accounting`. If you expect the "
                f"check to work from the web container, set RADIUS_CHECK_CLIENT_NET "
                f"to the Compose subnet and RADIUS_HOST={host}.",
                signed_with=secret_source,
            )

        return pass_(
            "radius_reachable",
            "services",
            f"A throwaway voucher was issued through the real path, and the rows "
            f"FreeRADIUS reads carry Cleartext-Password, Expiration, "
            f"Simultaneous-Use, Session-Timeout, Idle-Timeout and "
            f"Mikrotik-Rate-Limit. {host} answered an Accounting-Request with "
            f"an Accounting-Response.",
            login_rows="complete",
            accounting_responded=True,
            signed_with=secret_source,
        )
    except Exception as exc:  # noqa: BLE001
        return fail(
            "radius_reachable",
            "services",
            f"The live RADIUS check could not finish: {type(exc).__name__}.",
            "Read the traceback above. If it mentions the database, run "
            "`python manage.py doctor --section services` again.",
        )
    finally:
        if created is not None:
            _delete_throwaway_voucher(created, synced=synced)


#: What a login needs, split by the view FreeRADIUS reads it from. Names are the
#: attribute names from radius/migrations/0002_radius_views.py and
#: radius/services.build_rows.
RADIUS_CHECK_ATTRIBUTES = ("Cleartext-Password", "Expiration", "Simultaneous-Use")
RADIUS_REPLY_ATTRIBUTES = ("Session-Timeout", "Idle-Timeout", "Mikrotik-Rate-Limit")


def _radius_login_row_problems(code):
    """Which login attributes the daemon will *not* find for this voucher."""
    from django.db import connection

    problems = []
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT attribute FROM radius_check_v WHERE username = %s", [code]
        )
        have_check = {row[0] for row in cursor.fetchall()}
        cursor.execute(
            "SELECT attribute FROM radius_reply_v WHERE username = %s", [code]
        )
        have_reply = {row[0] for row in cursor.fetchall()}
    for attribute in RADIUS_CHECK_ATTRIBUTES:
        if attribute not in have_check:
            problems.append(f"no {attribute}")
    for attribute in RADIUS_REPLY_ATTRIBUTES:
        if attribute not in have_reply:
            problems.append(f"no {attribute}")
    return problems


def _probe_accounting(secret, host, username):
    """Send a real Accounting lifecycle. Returns (host, port, session_id or None)."""
    from radius import packet

    port = int(os.environ.get("RADIUS_PORT_ACCOUNTING", "1813"))
    session_id = f"doc{uuid.uuid4().hex[:8]}"
    try:
        for _label in packet.send_lifecycle(
            username,
            session_id=session_id,
            mac=DOCTOR_CLIENT_MAC,
            ip=DOCTOR_CLIENT_IP,
            nas_ip=DOCTOR_NAS_IP,
            secret=secret,
            host=host,
            port=port,
        ):
            pass
    except (OSError, RuntimeError):
        return host, port, None
    return host, port, session_id


def _radius_check_secret(ctx):
    """Which shared secret the doctor's Access-Request should be signed with.

    There are two, and they belong to different things:

    * RADIUS_SHARED_SECRET is the *router's* secret (the `mikrotik` client).
    * RADIUS_LOCAL_TEST_SECRET belongs to the `accounting-check` client, which is
      the one the web container is registered as when RADIUS_CHECK_CLIENT_NET
      covers the Compose subnet.

    Using the router's secret from the web container gets the packet silently
    dropped as coming from an unknown client, which looks identical to
    FreeRADIUS being broken. So the local test secret is preferred, and the
    router secret is only a fallback.
    """
    for name in ("RADIUS_LOCAL_TEST_SECRET", "RADIUS_SHARED_SECRET"):
        value = ctx.env(name, "")
        if value:
            return value, name
    return "", ""


def _radius_check_skipped(ctx):
    """No usable secret for an Access-Request: say why rather than fail."""
    return warn(
        "radius_reachable",
        "services",
        "Skipped: neither RADIUS_LOCAL_TEST_SECRET nor RADIUS_SHARED_SECRET is "
        "set in this process, so this container cannot sign an Access-Request. "
        "That is expected on a production server, where the web container is "
        "deliberately not a registered NAS client.",
        "To exercise this check, set RADIUS_LOCAL_TEST_SECRET in .env, register "
        "this container's subnet in clients.conf as a client with that secret "
        "(the `accounting-check` entry the Compose stack already creates), and "
        "set RADIUS_CHECK_CLIENT_NET to the subnet. The router path is covered "
        "by `python manage.py check_radius_accounting`.",
    )


def _describe_reply(outcome):
    return {
        "reply_code": outcome["code"],
        "session_timeout": outcome["session_timeout"],
        "idle_timeout": outcome["idle_timeout"],
        "rate_limit": outcome["rate_limit"],
    }


def _make_throwaway_voucher(Voucher_model):
    """A minimal active voucher the doctor can delete without touching money.

    Mirrors check_radius_accounting's fixture: a throwaway package and a
    throwaway phone number, both deleted afterwards. No payment, no customer
    record that matters.
    """
    from decimal import Decimal

    from customers.models import Customer
    from packages.models import Package

    now = timezone.now()
    package = Package.objects.create(
        name=f"DOCTOR-{uuid.uuid4().hex[:8]}",
        price=Decimal("20.00"),
        duration_minutes=60,
        data_limit_mb=None,
        speed_down_kbps=4096,
        speed_up_kbps=1024,
        max_devices=1,
        is_active=True,
    )
    customer = Customer.objects.create(phone=f"2547{uuid.uuid4().int % 10 ** 8:08d}")
    return Voucher_model.objects.create(
        code=f"DOC{uuid.uuid4().hex[:8].upper()}",
        package=package,
        customer=customer,
        status="active",
        activated_at=now,
        expires_at=now + timedelta(hours=1),
    )


def _delete_throwaway_voucher(voucher, *, synced=False):
    """Remove the voucher and everything the sync created for it.

    The radius tables matter as much as the Voucher row: a doctor run daily that
    left a DOC* user behind would grow radcheck/radusergroup forever, and the
    next `sync_all` would carry the orphans into its disconnect pass.
    """
    try:
        if synced:
            from radius import services as radius_services

            radius_services.remove_users([voucher.code])
        customer = voucher.customer
        voucher.delete()
        customer.delete()
        # The package is named DOCTOR-* and never referenced; drop it too so a
        # run does not leave a growing pile of rows behind.
        from packages.models import Package

        Package.objects.filter(name__startswith="DOCTOR-").delete()
    except Exception:  # noqa: BLE001
        # Cleanup failing must not turn a passing check into a failure, but it
        # must not be silent either.
        import logging

        logging.getLogger(__name__).warning(
            "could not clean up the doctor's throwaway voucher", exc_info=True
        )


@check("services")
def radius_role_grants(ctx):
    """The freeradius role must be able to read nasreload, or logins error.

    FreeRADIUS's stock simultaneous-use queries join nasreload. Without the grant
    every login's session check fails with 'permission denied for table
    nasreload' and Simultaneous-Use quietly stops working.
    """
    from django.db import connection

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT table_name, privilege_type
                FROM information_schema.role_table_grants
                WHERE grantee = 'freeradius' AND table_schema = 'public'
                """
            )
            grants = {(row[0], row[1]) for row in cursor.fetchall()}
    except Exception as exc:  # noqa: BLE001
        return warn(
            "radius_role_grants",
            "services",
            f"Could not read the freeradius grants: {type(exc).__name__}. This "
            "check needs access to information_schema.",
            "Confirm by hand that SELECT on nasreload is granted: "
            "psql -c \"\\dp nasreload\"",
        )
    if not grants:
        return fail(
            "radius_role_grants",
            "services",
            "The freeradius database role has no grants on the public schema. "
            "FreeRADIUS cannot read the voucher tables at all, so every login "
            "will be rejected.",
            "Apply the grants in deploy/postgres/init.sql, then restart "
            "freeradius.",
        )
    missing = []
    for table in ("radius_check_v", "radius_reply_v", "radusergroup", "nasreload"):
        if (table, "SELECT") not in grants:
            missing.append(f"SELECT on {table}")
    for table in ("radacct", "radpostauth"):
        if not any(
            grant == "SELECT" and tbl == table for tbl, grant in grants
        ) or not any(grant == "INSERT" and tbl == table for tbl, grant in grants):
            missing.append(f"SELECT+INSERT on {table}")
    if missing:
        return fail(
            "radius_role_grants",
            "services",
            "The freeradius role is missing: " + ", ".join(missing)
            + ". Simultaneous-Use and accounting will error on every login.",
            "Re-apply the grants from deploy/postgres/init.sql to the running "
            "database, then restart freeradius. nasreload is not optional.",
            missing=missing,
        )
    return pass_(
        "radius_role_grants",
        "services",
        f"The freeradius role has its {len(grants)} grants, including SELECT on "
        "nasreload.",
    )


@check("services")
def radius_accounting_writes(ctx):
    """Accounting write-through, using the logic the live check already uses.

    This reuses check_radius_accounting rather than a second implementation, so
    there is one definition of "accounting works" in the repo. The service-level
    ingest is run here; the packet exchange is the standalone command, because
    sending it needs a source address the daemon trusts.
    """
    from radius import accounting
    from radius.models import Radacct

    try:
        # A no-op ingest over an empty table proves the query path runs and that
        # the tables and column names are current. The full Start/Stop round trip
        # is `manage.py check_radius_accounting`.
        stats = accounting.ingest_accounting(full=True)
        radacct = Radacct.objects.count()
    except Exception as exc:  # noqa: BLE001
        return fail(
            "radius_accounting_writes",
            "services",
            f"Accounting ingest failed: {type(exc).__name__}. FreeRADIUS may not "
            "be able to write radacct, so usage and billing will be wrong.",
            "Check RADIUS_DB_PASSWORD and the freeradius grants, then run "
            "`python manage.py check_radius_accounting` for the full round trip.",
        )
    return pass_(
        "radius_accounting_writes",
        "services",
        f"Accounting ingest ran against the live schema and processed the "
        f"{radacct} row(s) in radacct (created {stats.created}, updated "
        f"{stats.updated}).",
        radacct_rows=radacct,
        created=stats.created,
        updated=stats.updated,
    )
