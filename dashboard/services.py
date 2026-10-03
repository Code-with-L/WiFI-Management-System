"""Read-only reporting queries backing the dashboard.

Kept apart from the view so the numbers can be tested and reused.
"""

from datetime import timedelta

from django.db.models import Count, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from payments.models import Payment
from vouchers.models import Voucher

REVENUE_CHART_DAYS = 30

# How long a job may go without a successful run before the panel shows it red.
# The busiest schedule is every minute, so three missed minutes is generous.
TASK_STALE_SECONDS = 180

# Friendlier names than the Celery task paths, which are too long for a table.
TASK_LABELS = {
    "jobs.reconcile_pending_payments": "Payment reconcile",
    "jobs.expire_vouchers": "Voucher expiry",
    "jobs.ingest_radius_accounting": "Accounting ingest",
    "jobs.close_stale_sessions": "Stale session close",
    "jobs.cleanup": "Daily cleanup",
    "jobs.alert_manual_review": "Manual review alerts",
    "jobs.healthcheck_heartbeat": "Heartbeat",
}


def revenue_between(start):
    """Total value of successful payments created since `start` (a datetime)."""
    total = Payment.objects.filter(
        status=Payment.Status.SUCCESS,
        created_at__gte=start,
    ).aggregate(total=Sum("amount"))["total"]
    return total or 0


def start_of_today(now=None):
    """Midnight of the current day in the project's local timezone.

    `timezone.now()` returns UTC, so the boundaries must be built from
    `timezone.localtime()`. Otherwise the cut-offs drift by the UTC offset and
    TruncDate (which truncates in local time) no longer lines up with the
    buckets.
    """
    return _local(now).replace(hour=0, minute=0, second=0, microsecond=0)


def start_of_week(now=None):
    """Monday 00:00 of the current week, local time."""
    local = _local(now)
    return start_of_today(local) - timedelta(days=local.weekday())


def start_of_month(now=None):
    local = _local(now)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _local(now=None):
    """Return `now` (or the current time) as an aware datetime in local time."""
    return timezone.localtime(now or timezone.now())


def voucher_counts():
    """Voucher totals by status, plus the two most actionable numbers."""
    by_status = dict(
        Voucher.objects.values_list("status").annotate(total=Count("id")).order_by()
    )
    return {
        # Keyed by the stored status value; the template shows the labels.
        "by_status": {value: by_status.get(value, 0) for value, _ in Voucher.Status.choices},
        "by_status_display": [
            (label, by_status.get(value, 0)) for value, label in Voucher.Status.choices
        ],
        "total": Voucher.objects.count(),
        "active": by_status.get(Voucher.Status.ACTIVE, 0),
        "unused": by_status.get(Voucher.Status.UNUSED, 0),
    }


def payments_by_status():
    """Payment totals per status.

    Returns a tuple of (mapping keyed by stored status value, list of
    (label, count) pairs in display order).
    """
    counts = dict(
        Payment.objects.values_list("status").annotate(total=Count("id")).order_by()
    )
    by_value = {value: counts.get(value, 0) for value, _ in Payment.Status.choices}
    display = [(label, counts.get(value, 0)) for value, label in Payment.Status.choices]
    return by_value, display


def daily_revenue(days=REVENUE_CHART_DAYS, now=None):
    """Revenue per day for the last `days` days, oldest first.

    Days with no successful payments are included with 0 so the chart has no
    gaps. Returns a list of dicts ready for json_script.
    """
    now = now or timezone.now()
    start = start_of_today(now) - timedelta(days=days - 1)

    rows = (
        Payment.objects.filter(
            status=Payment.Status.SUCCESS,
            created_at__gte=start,
        )
        .annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(total=Sum("amount"))
        .order_by("day")
    )
    totals = {row["day"]: row["total"] or 0 for row in rows}

    series = []
    for offset in range(days):
        day = (start + timedelta(days=offset)).date()
        series.append(
            {
                "date": day.isoformat(),
                "label": day.strftime("%d %b"),
                "total": float(totals.get(day, 0)),
            }
        )
    return series


def system_health(now=None):
    """Background-job and queue health for the dashboard panel.

    Everything here is a count or a cached timestamp, so the whole panel costs a
    handful of cheap queries and two cache reads. Nothing raises: a panel that
    cannot describe a broken system is least useful exactly when it is needed.
    """
    from jobs import conf, status
    from payments.models import Payment
    from radius.models import Radacct

    now = now or timezone.now()
    heartbeat = status.read_heartbeat()
    heartbeat_age = (now - heartbeat).total_seconds() if heartbeat else None

    tasks = []
    for name in status.SCHEDULED_TASKS:
        last = status.last_success(name)
        tasks.append({
            "name": name.split(".")[-1],
            "label": TASK_LABELS.get(name, name),
            "last_success": last,
            "last_error": status.last_error(name),
            # No successful run, or nothing since the job should have run.
            "stale": last is None or (now - last).total_seconds() > TASK_STALE_SECONDS,
        })

    stuck_cutoff = now - timedelta(seconds=conf.DASHBOARD_STUCK_PAYMENT_SECONDS)
    return {
        "heartbeat": heartbeat,
        "heartbeat_age_seconds": heartbeat_age,
        "heartbeat_ok": heartbeat is not None and heartbeat_age <= conf.HEARTBEAT_STALE_SECONDS,
        "tasks": tasks,
        "needs_review": Payment.objects.filter(needs_manual_review=True).count(),
        "stuck_pending": Payment.objects.filter(
            status=Payment.Status.PENDING, created_at__lt=stuck_cutoff,
        ).count(),
        "active_sessions": Radacct.objects.filter(acctstoptime__isnull=True).count(),
    }


def dashboard_context(now=None):
    """Everything the dashboard template needs."""
    now = now or timezone.now()
    payments_by_value, payments_by_label = payments_by_status()
    return {
        "generated_at": now,
        "revenue_today": revenue_between(start_of_today(now)),
        "revenue_week": revenue_between(start_of_week(now)),
        "revenue_month": revenue_between(start_of_month(now)),
        "vouchers": voucher_counts(),
        "payments_by_status": payments_by_value,
        "payments_by_status_display": payments_by_label,
        "revenue_series": daily_revenue(REVENUE_CHART_DAYS, now=now),
        "system_health": system_health(now=now),
    }