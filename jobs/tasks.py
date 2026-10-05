"""Scheduled background jobs.

Every task here is a thin wrapper: the business logic stays in the service layer
it already lived in (`payments.services`, `radius.services`,
`radius.accounting`) and this module only adds the things a scheduler needs.

Shared behaviour, applied by `run_locked`:

* a Redis lock, so a slow run and the next tick do not overlap;
* run status recorded in the cache for the dashboard;
* a failure counter, so "this has been broken for three ticks" is detectable;
* a one-line summary log, and an exception is re-raised so Celery's retry and
  failure logging still work.

A single bad row must not take the worker down, so the loops in `cleanup` and
`alert_manual_review` catch per row and keep a count. The service functions
called here already swallow their own per-row errors (reconcile logs a Daraja
failure per payment and continues); that behaviour is deliberately not
duplicated.
"""

import logging
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from payments.models import Payment
from radius import accounting
from radius import services as radius_services
from radius.models import Radpostauth

from . import alerts, conf, retention, status
from .locks import task_lock

log = logging.getLogger(__name__)


def run_locked(name, func):
    """Run `func` under the task lock, recording status and a summary line.

    Returns a dict with `skipped` set when another run held the lock, otherwise
    whatever `func` returned.
    """
    with task_lock(name) as acquired:
        if not acquired:
            return {"skipped": True}
        try:
            result = func()
        except Exception as exc:
            status.record_failure(name, exc)
            log.error("job=%s failed error=%s: %s", name, type(exc).__name__, exc)
            raise
        status.record_success(name)
        log.info("job=%s ok %s", name, result)
        return result


def _summarise(**counts):
    """Render the `processed/skipped/failed` counters as one log fragment."""
    return " ".join(f"{key}={value}" for key, value in counts.items())


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------


@shared_task(name="jobs.reconcile_pending_payments", soft_time_limit=240, time_limit=300)
def reconcile_pending_payments():
    """Ask Safaricom about pending STK pushes that never called back."""
    from payments.services import reconcile_pending_payments as _reconcile

    def body():
        finalized = _reconcile()
        return _summarise(processed=len(finalized), skipped=0, failed=0)

    return run_locked("jobs.reconcile_pending_payments", body)


@shared_task(name="jobs.cleanup", soft_time_limit=120, time_limit=180)
def cleanup():
    """Prune RADIUS auth history and fail payments that were never completed.

    Money records are never deleted: a pending payment older than the cutoff is
    marked failed with a reason, so the ledger still shows what was attempted.
    """
    def body():
        now = timezone.now()
        radpostauth_deleted, _ = Radpostauth.objects.filter(
            authdate__lt=now - timedelta(days=conf.RADPOSTAUTH_KEEP_DAYS)
        ).delete()

        # A payment can still be pending after the 24h sweep only if that sweep
        # did not exist when it was created, or if it was written by hand.
        stuck = Payment.objects.filter(status=Payment.Status.PENDING)
        processed = failed = 0
        for payment in stuck.iterator():
            age_days = (now - payment.created_at).days
            if age_days < conf.ABANDONED_PAYMENT_DAYS:
                continue
            try:
                Payment.objects.filter(pk=payment.pk, status=Payment.Status.PENDING).update(
                    status=Payment.Status.FAILED,
                    failure_reason=conf.ABANDONED_REASON,
                )
                processed += 1
            except Exception:  # noqa: BLE001 - one bad row must not stop the batch
                failed += 1
                log.exception("cleanup: could not abandon payment pk=%s", payment.pk)

        return _summarise(
            radpostauth_deleted=radpostauth_deleted,
            payments_failed=processed,
            skipped=0,
            failed=failed,
        )

    return run_locked("jobs.cleanup", body)


@shared_task(name="jobs.retention", soft_time_limit=900, time_limit=1200)
def retention_sweep():
    """Apply the data-retention windows: drop old session rows, redact old callbacks.

    Scheduled daily and early, because on a busy hotspot this is the only thing
    keeping `radacct`, `SessionLog` and the stored callbacks from growing without
    bound. Deletes are batched and redaction skips anything already clean, so a
    second run in the same day is a no-op rather than a second pass over the
    whole table.

    No money is touched: no Payment, Invoice or InvoiceItem row is deleted, and
    `amount`, `mpesa_receipt`, `result_code` and `status` are never rewritten.
    """
    def body():
        stats = retention.run_retention(
            sessions_days=conf.RETENTION_SESSIONS_DAYS,
            callback_days=conf.RETENTION_RAW_CALLBACK_DAYS,
            batch_size=conf.RETENTION_BATCH_SIZE,
        )
        return stats.as_dict()

    return run_locked("jobs.retention", body)


@shared_task(name="jobs.alert_manual_review")
def alert_manual_review():
    """Alert on payments that need a human, and on stuck pending payments.

    Both are one alert per kind per cooldown, so a backlog of twenty payments
    produces one notification, not twenty.
    """
    def body():
        now = timezone.now()
        reviewed = alerted = failed = 0

        pending = Payment.objects.filter(needs_manual_review=True, alerted_at__isnull=True)
        for payment in pending.iterator():
            try:
                sent = alerts.alert_once(
                    alerts.KIND_MANUAL_REVIEW,
                    "Payment needs manual review",
                    f"Payment #{payment.pk} {payment.status} "
                    f"phone={alerts.mask_phone(payment.phone)}\n"
                    f"created={payment.created_at:%Y-%m-%d %H:%M} "
                    f"result={payment.result_desc or 'n/a'}\n"
                    f"Review: /admin/payments/payment/?needs_manual_review__exact=1",
                )
            except Exception:  # noqa: BLE001
                failed += 1
                log.exception("alert_manual_review: payment pk=%s", payment.pk)
                continue

            # Only stamp when the notification actually went out, so an alert
            # that was suppressed or undeliverable is retried on the next tick.
            if not sent:
                continue
            Payment.objects.filter(pk=payment.pk, alerted_at__isnull=True).update(
                alerted_at=timezone.now()
            )
            reviewed += 1
            alerted += 1

        stuck_cutoff = now - timedelta(seconds=conf.STUCK_PAYMENT_SECONDS)
        stuck = Payment.objects.filter(status=Payment.Status.PENDING, created_at__lt=stuck_cutoff)
        stuck_count = stuck.count()
        if stuck_count:
            oldest = stuck.order_by("created_at").first()
            try:
                if alerts.alert_once(
                    alerts.KIND_PAYMENT_STUCK,
                    "Payments stuck pending",
                    f"{stuck_count} payment(s) pending for over "
                    f"{conf.STUCK_PAYMENT_SECONDS // 60} minutes.\n"
                    f"Oldest: #{oldest.pk} at {oldest.created_at:%Y-%m-%d %H:%M}\n"
                    f"If Safaricom is unreachable the reconcile job will retry them.",
                ):
                    alerted += 1
            except Exception:  # noqa: BLE001
                failed += 1
                log.exception("alert_manual_review: stuck payments")

        return _summarise(
            review_flagged=reviewed, stuck_pending=stuck_count,
            alerts_sent=alerted, skipped=0, failed=failed,
        )

    return run_locked("jobs.alert_manual_review", body)


# ---------------------------------------------------------------------------
# Vouchers and RADIUS
# ---------------------------------------------------------------------------


@shared_task(name="jobs.expire_vouchers", soft_time_limit=120, time_limit=180)
def expire_vouchers():
    """Expire vouchers past expires_at, drop their RADIUS rows, disconnect them."""
    def body():
        stats = radius_services.expire_due_vouchers()
        return _summarise(
            processed=stats.expired_vouchers,
            disconnected=stats.sessions_disconnected,
            skipped=0,
            failed=stats.disconnect_failures,
        )

    return run_locked("jobs.expire_vouchers", body)


@shared_task(name="jobs.ingest_radius_accounting", soft_time_limit=120, time_limit=180)
def ingest_radius_accounting():
    """Mirror radacct rows into SessionLog."""
    def body():
        stats = accounting.ingest_accounting()
        return _summarise(
            seen=stats.seen, created=stats.created, updated=stats.updated,
            skipped=stats.skipped_unknown_user + stats.skipped_no_customer,
            failed=0,
        )

    return run_locked("jobs.ingest_radius_accounting", body)


@shared_task(name="jobs.close_stale_sessions", soft_time_limit=60, time_limit=120)
def close_stale_sessions():
    """Close radacct sessions whose router stopped sending updates."""
    def body():
        closed = accounting.close_stale_sessions()
        return _summarise(processed=closed, skipped=0, failed=0)

    return run_locked("jobs.close_stale_sessions", body)


# ---------------------------------------------------------------------------
# Monitoring
# ---------------------------------------------------------------------------


@shared_task(name="jobs.healthcheck_heartbeat", soft_time_limit=30, time_limit=60)
def healthcheck_heartbeat():
    """Write a timestamp so the dashboard and alerts can see the worker alive.

    Also raises the stale-heartbeat alert, and the reconcile-failure alert once
    that task has failed repeatedly. Both live here because this is the job that
    is guaranteed to run; if the worker or beat is dead, nothing runs, and the
    absence of the heartbeat is the signal.
    """
    def body():
        alerts_sent = failed = 0
        # Read the old stamp before writing the new one, otherwise the gap is
        # always zero and a dead worker is never detected.
        previous = status.write_heartbeat()

        gap = (timezone.now() - previous).total_seconds() if previous else None
        # The first run after a deploy has no previous beat to compare against,
        # so a gap is only worth reporting once two beats exist.
        if gap is not None and gap > conf.HEARTBEAT_STALE_SECONDS:
            failed += 1
            try:
                if alerts.alert_once(
                    alerts.KIND_HEARTBEAT_STALE,
                    "Celery heartbeat is stale",
                    f"No heartbeat for {int(gap)}s "
                    f"(limit {conf.HEARTBEAT_STALE_SECONDS}s).\n"
                    f"Check that the worker and beat containers are running.",
                ):
                    alerts_sent += 1
            except Exception:  # noqa: BLE001
                log.exception("healthcheck_heartbeat: stale heartbeat alert")

        failures = status.consecutive_failures("jobs.reconcile_pending_payments")
        if failures >= conf.RECONCILE_FAILURE_THRESHOLD:
            try:
                if alerts.alert_once(
                    alerts.KIND_RECONCILE_FAILING,
                    "Payment reconcile keeps failing",
                    f"jobs.reconcile_pending_payments has failed {failures} times in a row.\n"
                    f"Last error: {status.last_error('jobs.reconcile_pending_payments')}",
                ):
                    alerts_sent += 1
            except Exception:  # noqa: BLE001
                log.exception("healthcheck_heartbeat: reconcile alert")

        return _summarise(gap_seconds=int(gap) if gap else 0,
                          alerts_sent=alerts_sent, skipped=0, failed=failed)

    return run_locked("jobs.healthcheck_heartbeat", body)
