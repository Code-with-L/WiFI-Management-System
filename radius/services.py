"""Sync layer: Django vouchers -> FreeRADIUS tables. All functions are idempotent."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
from typing import Iterable, Sequence

from django.db import connection, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from vouchers.models import Voucher

from . import conf
from .disconnect import DisconnectResult, disconnect_usernames, disconnect_voucher
from .models import Radacct, Radcheck, Radreply, VoucherLimit

logger = logging.getLogger(__name__)

# Disconnect helpers are re-exported so callers have one import site
# (services.disconnect_voucher). __all__ also stops linters flagging them.
__all__ = [
    "STATUS_UNUSED",
    "STATUS_ACTIVE",
    "STATUS_EXPIRED",
    "STATUS_REVOKED",
    "DisconnectResult",
    "ExpireStats",
    "SyncAllStats",
    "SyncResult",
    "VoucherRows",
    "build_rows",
    "disconnect_usernames",
    "disconnect_voucher",
    "enforce_data_limits",
    "expire_due_vouchers",
    "format_radius_date",
    "is_eligible",
    "mb_to_bytes",
    "purge_usernames",
    "rate_limit_string",
    "remaining_bytes",
    "remove_users",
    "resync_customer",
    "resync_package",
    "resync_voucher_pks",
    "split_total_limit",
    "sync_all",
    "sync_voucher",
    "sync_vouchers",
    "used_bytes",
]

STATUS_UNUSED = "unused"
STATUS_ACTIVE = "active"
STATUS_EXPIRED = "expired"
STATUS_REVOKED = "revoked"

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_GIGA = 1 << 32
_BYTES_PER_MB = 1024 * 1024


# ---------------------------------------------------------------- pure helpers
def format_radius_date(dt: datetime) -> str:
    """FreeRADIUS date format, in UTC, locale independent: 'Oct 03 2026 14:30:00'.

    The FreeRADIUS container runs with TZ=UTC, so this is compared against UTC "now".
    """
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    dt = dt.astimezone(dt_timezone.utc)
    return f"{_MONTHS[dt.month - 1]} {dt.day:02d} {dt.year} {dt:%H:%M:%S}"


def rate_limit_string(package) -> str | None:
    """Mikrotik-Rate-Limit is '<rx-rate>/<tx-rate>' from the ROUTER's perspective:
    rx = bytes the router RECEIVES from the client = client UPLOAD; tx = client DOWNLOAD.
    So the string is 'up/down'. In RouterOS 0 means unlimited for that direction."""
    up = int(package.speed_up_kbps or 0)
    down = int(package.speed_down_kbps or 0)
    if up <= 0 and down <= 0:
        return None
    return f"{up}k/{down}k"


def mb_to_bytes(mb) -> int:
    return int((Decimal(str(mb)) * _BYTES_PER_MB).to_integral_value())


def split_total_limit(total_bytes: int) -> tuple[int, int]:
    """Returns (Mikrotik-Total-Limit, Mikrotik-Total-Limit-Gigawords).
    Total-Limit is a 32-bit counter; Gigawords counts full 2**32-byte units."""
    if total_bytes < 0:
        raise ValueError("total_bytes must be >= 0")
    return total_bytes % _GIGA, total_bytes // _GIGA


def used_bytes(username: str) -> int:
    agg = Radacct.objects.filter(username=username).aggregate(
        i=Sum("acctinputoctets"), o=Sum("acctoutputoctets"))
    return int(agg["i"] or 0) + int(agg["o"] or 0)


def remaining_bytes(voucher) -> int | None:
    """Remaining allowance across ALL sessions (None = unlimited)."""
    if voucher.package.data_limit_mb is None:
        return None
    return max(mb_to_bytes(voucher.package.data_limit_mb) - used_bytes(voucher.code), 0)


def is_eligible(voucher, now: datetime) -> bool:
    if voucher.status != STATUS_ACTIVE:
        return False
    if voucher.expires_at is None or voucher.expires_at <= now:
        return False
    customer = voucher.customer
    return not (customer is not None and customer.is_blocked)


@dataclass(frozen=True)
class VoucherRows:
    username: str
    check: tuple
    reply: tuple
    expires_at: datetime
    total_bytes: int | None
    max_session_seconds: int


def build_rows(voucher, now: datetime | None = None) -> VoucherRows | None:
    """Return the RADIUS rows for a voucher, or None if it must not be able to log in."""
    now = now or timezone.now()
    if not is_eligible(voucher, now):
        return None
    pkg = voucher.package
    check = (
        ("Cleartext-Password", ":=", voucher.code),
        ("Expiration", ":=", format_radius_date(voucher.expires_at)),
        ("Simultaneous-Use", ":=", str(max(int(pkg.max_devices or 1), 1))),
    )
    reply = []
    rate = rate_limit_string(pkg)
    if rate:
        reply.append(("Mikrotik-Rate-Limit", ":=", rate))
    reply.append(("Acct-Interim-Interval", ":=", str(conf.INTERIM_INTERVAL)))
    reply.append(("Idle-Timeout", ":=", str(conf.IDLE_TIMEOUT)))
    total = mb_to_bytes(pkg.data_limit_mb) if pkg.data_limit_mb is not None else None
    return VoucherRows(voucher.code, check, tuple(reply), voucher.expires_at, total,
                       conf.MAX_SESSION_SECONDS)


# ------------------------------------------------------------------ DB writers
def _advisory_lock() -> None:
    with connection.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", [conf.SYNC_LOCK_KEY])


def _insert_rows(rows: Sequence[VoucherRows]) -> None:
    Radcheck.objects.bulk_create([
        Radcheck(username=r.username, attribute=a, op=op, value=v) for r in rows for a, op, v in r.check])
    Radreply.objects.bulk_create([
        Radreply(username=r.username, attribute=a, op=op, value=v) for r in rows for a, op, v in r.reply])
    VoucherLimit.objects.bulk_create([
        VoucherLimit(username=r.username, expires_at=r.expires_at, total_bytes=r.total_bytes,
                     max_session_seconds=r.max_session_seconds) for r in rows])


def _delete_users(usernames: Sequence[str]) -> None:
    Radcheck.objects.filter(username__in=usernames).delete()
    Radreply.objects.filter(username__in=usernames).delete()
    VoucherLimit.objects.filter(username__in=usernames).delete()


@dataclass
class SyncResult:
    eligible: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


def sync_vouchers(vouchers: Iterable, now: datetime | None = None) -> SyncResult:
    """Bulk sync. Pass vouchers loaded with select_related('package', 'customer')."""
    now = now or timezone.now()
    result, rows, seen = SyncResult(), [], []
    for voucher in vouchers:
        seen.append(voucher.code)
        built = build_rows(voucher, now)
        if built is None:
            result.removed.append(voucher.code)
        else:
            result.eligible.append(voucher.code)
            rows.append(built)
    if seen:
        with transaction.atomic():
            _advisory_lock()
            _delete_users(seen)
            _insert_rows(rows)
    return result


def sync_voucher(voucher) -> bool:
    """Sync one voucher. Returns True if it can log in, False if its rows were removed."""
    return bool(sync_vouchers([voucher]).eligible)


def remove_users(usernames: Sequence[str]) -> None:
    names = [u for u in usernames if u]
    if names:
        with transaction.atomic():
            _advisory_lock()
            _delete_users(names)


def _loaded(qs):
    return qs.select_related("package", "customer")


def resync_voucher_pks(pks: Sequence[int]) -> SyncResult:
    """Used by signals/admin: reload fresh, sync, disconnect whoever lost access."""
    result = sync_vouchers(_loaded(Voucher.objects.filter(pk__in=pks)))
    if result.removed:
        disconnect_usernames(result.removed)
    return result


def resync_customer(customer_pk: int) -> SyncResult:
    result = sync_vouchers(_loaded(Voucher.objects.filter(customer_id=customer_pk, status=STATUS_ACTIVE)))
    if result.removed:
        disconnect_usernames(result.removed)
    return result


def resync_package(package_pk: int) -> SyncResult:
    result = sync_vouchers(_loaded(Voucher.objects.filter(package_id=package_pk, status=STATUS_ACTIVE)))
    if result.removed:
        disconnect_usernames(result.removed)
    return result


def purge_usernames(usernames: Sequence[str]) -> DisconnectResult:
    remove_users(usernames)
    return disconnect_usernames(usernames)


# ------------------------------------------------------- disaster recovery
@dataclass
class SyncAllStats:
    synced: int = 0
    orphan_sessions_disconnected: int = 0


def sync_all(chunk_size: int = 2000, disconnect_orphans: bool = True,
             now: datetime | None = None) -> SyncAllStats:
    """Rebuild radcheck/radreply/radius_voucherlimit from scratch in ONE transaction, so
    FreeRADIUS never sees a half-empty state. WARNING: rows not derived from vouchers
    (e.g. hand-made test users in radcheck) are wiped."""
    now = now or timezone.now()
    stats, eligible = SyncAllStats(), set()
    qs = (_loaded(Voucher.objects.filter(status=STATUS_ACTIVE, expires_at__gt=now))
          .filter(Q(customer__isnull=True) | Q(customer__is_blocked=False)).order_by("pk"))
    with transaction.atomic():
        _advisory_lock()
        Radcheck.objects.all().delete()
        Radreply.objects.all().delete()
        VoucherLimit.objects.all().delete()
        batch: list[VoucherRows] = []
        for voucher in qs.iterator(chunk_size=chunk_size):
            built = build_rows(voucher, now)
            if built is None:
                continue
            eligible.add(built.username)
            batch.append(built)
            if len(batch) >= chunk_size:
                _insert_rows(batch)
                batch = []
        if batch:
            _insert_rows(batch)
    stats.synced = len(eligible)
    if disconnect_orphans:
        open_users = set(Radacct.objects.filter(acctstoptime__isnull=True)
                         .values_list("username", flat=True).distinct())
        orphans = {u for u in open_users if u} - eligible
        if orphans:
            stats.orphan_sessions_disconnected = disconnect_usernames(orphans).acknowledged
    return stats


# --------------------------------------------------------------- expiry / limits
@dataclass
class ExpireStats:
    expired_vouchers: int = 0
    sessions_disconnected: int = 0
    disconnect_failures: int = 0


def _expire_codes(codes: Sequence[str], now: datetime) -> ExpireStats:
    stats = ExpireStats()
    for i in range(0, len(codes), 1000):
        chunk = list(codes[i : i + 1000])
        updated = Voucher.objects.filter(code__in=chunk, status=STATUS_ACTIVE).update(
            status=STATUS_EXPIRED, updated_at=now)
        stats.expired_vouchers += updated
        remove_users(chunk)
        res = disconnect_usernames(chunk)
        stats.sessions_disconnected += res.acknowledged + res.already_gone
        stats.disconnect_failures += res.failed
    return stats


def expire_due_vouchers(now: datetime | None = None) -> ExpireStats:
    """Mark vouchers past expires_at as expired, drop RADIUS rows, disconnect live sessions.
    Safe to run every minute (cron, Celery beat, or --with-expiry in the poller)."""
    now = now or timezone.now()
    codes = list(Voucher.objects.filter(status=STATUS_ACTIVE, expires_at__lte=now)
                 .values_list("code", flat=True))
    return _expire_codes(codes, now) if codes else ExpireStats()


_OVER_LIMIT_SQL = """
SELECT l.username
FROM radius_voucherlimit l
JOIN radacct a ON a.username = l.username
WHERE l.total_bytes IS NOT NULL
  AND l.username IN (SELECT DISTINCT o.username FROM radacct o WHERE o.acctstoptime IS NULL)
GROUP BY l.username, l.total_bytes
HAVING SUM(COALESCE(a.acctinputoctets, 0) + COALESCE(a.acctoutputoctets, 0)) >= l.total_bytes
"""


def enforce_data_limits(now: datetime | None = None) -> ExpireStats:
    """Cross-device enforcement: any voucher with an open session whose TOTAL usage
    (all sessions, latest interim counters) reached its allowance is expired and kicked."""
    now = now or timezone.now()
    with connection.cursor() as cur:
        cur.execute(_OVER_LIMIT_SQL)
        codes = [row[0] for row in cur.fetchall()]
    return _expire_codes(codes, now) if codes else ExpireStats()
