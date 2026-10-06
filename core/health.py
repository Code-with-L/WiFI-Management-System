"""A minimal health endpoint for load balancers and the update tooling.

`/healthz` exists for three callers, and every one of them is automated:

* `deploy/cloud/update_tenants.sh`, which rolls a tenant back when this goes red.
* the container healthcheck, so Docker restarts a web process that cannot reach
  its own dependencies.
* an operator on a phone at 2am, who wants one word: healthy or not.

Design constraints, all of them deliberate:

* **No secrets, no hostnames, no versions, no exception text.** This is
  unauthenticated and unversioned, so anything it returns is public to anyone
  who can reach the port. It reports component *names* and booleans, nothing
  else. A stack trace or a DSN here would leak the database password's shape at
  minimum and the host's directory layout at worst.
* **Never raises.** A health check that 500s because a dependency is down is
  indistinguishable from one that 500s because the app is broken; it must always
  answer, with a status code that reflects reality.
* **Cheap.** Three `SELECT 1`-class operations and one cache read. No queries
  that touch business data, because this is polled every few seconds.

Status is `ok` when everything is up, `degraded` when a dependency is not, and
the HTTP status follows: 200 for ok, 503 for anything else. A load balancer must
be able to act on the code alone.
"""

from django.conf import settings
from django.db import connection
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from core.net import client_ip

from jobs import conf


def _check_database():
    """True when a trivial query succeeds.

    `SELECT 1` rather than touching a table, so a permissions or a missing-table
    problem is not what makes this report the database as down.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        return True, None
    except Exception:  # noqa: BLE001 - the point is that nothing may escape
        # Logged without the exception text: psycopg's messages can embed the
        # DSN, and this endpoint's output and log must both stay clean.
        return False, "unreachable"


def _check_cache():
    """True when Redis answers.

    Also the canary for Celery's broker, because they are the same server. If
    this is down the worker is almost certainly not connected either, which is
    why the heartbeat check is separate rather than redundant.
    """
    try:
        from django.core.cache import cache

        cache.set("healthz:probe", "1", timeout=10)
        return cache.get("healthz:probe") == "1", None
    except Exception:  # noqa: BLE001
        return False, "unreachable"


def _check_celery_heartbeat():
    """True when the worker's heartbeat is fresh enough.

    Separate from the cache check because the two fail independently: Redis can
    be up while Celery is wedged, and that is exactly the case worth alerting on
    because payments would be reconciling late without anything visibly broken.
    """
    try:
        from jobs import status

        previous = status.read_heartbeat()
        if previous is None:
            # Never written. Could be a brand-new install where the first tick has
            # not fired, so not "down" -- but worth reporting distinctly.
            return None, "never"
        age = (timezone.now() - previous).total_seconds()
        return age <= conf.HEARTBEAT_STALE_SECONDS, None
    except Exception:  # noqa: BLE001
        return False, "unreadable"


@never_cache
@require_GET
def healthz(request):
    """Report component health. 200 when all good, 503 otherwise."""
    db_ok, db_detail = _check_database()
    cache_ok, cache_detail = _check_cache()
    celery_ok, celery_detail = _check_celery_heartbeat()

    components = {
        "database": {"ok": db_ok, "detail": db_detail},
        "cache": {"ok": cache_ok, "detail": cache_detail},
        # `ok: null` means "not known yet", which is reported but does not fail
        # the check: a fresh install has not written a heartbeat yet, and failing
        # it would make a brand-new tenant look broken.
        "celery": {"ok": celery_ok, "detail": celery_detail},
    }

    healthy = db_ok and cache_ok and celery_ok is not False
    body = {
        "status": "ok" if healthy else "degraded",
        "components": components,
        # Only ever compared, never parsed as a date by a client. It makes two
        # consecutive responses distinguishable without exposing anything.
        "checked_at": timezone.now().isoformat(timespec="seconds"),
    }

    # What the rate limiter thinks this caller's address is.
    #
    # Off unless DJANGO_CLIENT_IP_DEBUG is set, because this reports the
    # connecting address to anyone who can reach /healthz. On a site behind a
    # proxy that is the proxy's address, so it is not a secret -- but there is no
    # reason to hand it out by default.
    #
    # It exists because the shared-NAT limits make this the first thing to check
    # when a shop reports that customers are being blocked: "one IP" is either
    # right (the shop's NAT) or wrong (the proxy is not in
    # DJANGO_TRUSTED_PROXY_IPS, or is not setting the header). This shows both
    # the raw peer and the resolved address, which is the whole diagnosis.
    if getattr(settings, "CLIENT_IP_DEBUG", False):
        body["client_ip"] = {
            "resolved": client_ip(request),
            "peer": request.META.get("REMOTE_ADDR", ""),
            "header": settings.CLIENT_IP_HEADER,
            "trusted_proxies": list(settings.TRUSTED_PROXY_IPS),
        }

    # `status=` is required, not optional: the second POSITIONAL argument of
    # JsonResponse is `encoder`, so passing the status positionally hands
    # json.dumps an int as its encoder and every /healthz returns 500.
    # Caught by a live request, not by the test suite.
    return JsonResponse(body, status=200 if healthy else 503)


@never_cache
@require_GET
def readyz(request):
    """Liveness only: is this process able to answer at all?

    Deliberately static. It does not touch the database, Redis, or even the
    business profile, because a liveness probe that reads a dependency will fail
    when that dependency is down -- and the container runtime then kills and
    restarts a perfectly healthy web process. On a cache-backed session store
    that logs everybody out, repeatedly, turning a dependency outage into an
    outage of its own.

    So the body is a fixed literal. Anything dynamic belongs in `/healthz`, which
    reports dependency state without this endpoint inheriting it.

    The load balancer distinguishes tenants by the Host header, not by anything
    returned here, so a constant body costs it nothing.
    """
    return JsonResponse({"status": "ok"}, status=200)