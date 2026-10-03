"""radacct -> sessions_log.SessionLog mirror (idempotent, batch oriented, no per-row queries)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from django.db import connection, transaction
from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from sessions_log.models import SessionLog
from vouchers.models import Voucher

from . import conf
from .models import AccountingLink, IngestCheckpoint, Radacct
from .services import STATUS_EXPIRED, STATUS_REVOKED

logger = logging.getLogger(__name__)

CHECKPOINT_NAME = "radacct"
REASON_LOGOUT, REASON_EXPIRED, REASON_ADMIN = "logout", "expired", "admin"
REASON_NO_TRAFFIC, REASON_OTHER = "no_traffic", "other"

# RFC 2866 Acct-Terminate-Cause (as stored by FreeRADIUS, lower-cased) -> SessionLog choice
TERMINATE_CAUSE_MAP = {
    "user-request": REASON_LOGOUT,
    "session-timeout": REASON_EXPIRED,
    "idle-timeout": REASON_NO_TRAFFIC,
    "admin-reset": REASON_ADMIN,
    "admin-reboot": REASON_ADMIN,
    "nas-request": REASON_ADMIN,
    "lost-carrier": REASON_OTHER,
    "lost-service": REASON_OTHER,
    "nas-error": REASON_OTHER,
    "nas-reboot": REASON_OTHER,
    "port-error": REASON_OTHER,
    "service-unavailable": REASON_OTHER,
    "user-error": REASON_OTHER,
    "host-request": REASON_OTHER,
}

_ROW_FIELDS = ("radacctid", "acctuniqueid", "username", "acctstarttime", "acctupdatetime",
               "acctstoptime", "acctinputoctets", "acctoutputoctets", "callingstationid",
               "framedipaddress", "acctterminatecause")
_SESSION_FIELD_NAMES = {f.name for f in SessionLog._meta.get_fields()}
_UPDATE_FIELDS = [f for f in ("mac_address", "ip_address", "started_at", "ended_at", "data_used_mb",
                              "terminated_reason", "updated_at") if f in _SESSION_FIELD_NAMES]


def bytes_to_mb(total_bytes: int) -> Decimal:
    return (Decimal(total_bytes) / Decimal(1024 * 1024)).quantize(Decimal("0.01"))


def normalise_mac(raw) -> str:
    return (raw or "").strip().replace("-", ":").upper()[:17]


def resolve_terminated_reason(cause, voucher) -> str:
    base = TERMINATE_CAUSE_MAP.get((cause or "").strip().lower(), REASON_OTHER)
    if base == REASON_LOGOUT:
        return base
    if voucher.status == STATUS_EXPIRED:
        return REASON_EXPIRED
    if voucher.status == STATUS_REVOKED:
        return REASON_ADMIN
    return base


@dataclass
class IngestStats:
    seen: int = 0
    created: int = 0
    updated: int = 0
    skipped_unknown_user: int = 0
    skipped_no_customer: int = 0
    unchanged: int = 0


def _derive(row: dict, voucher, now: datetime) -> dict:
    total = int(row["acctinputoctets"] or 0) + int(row["acctoutputoctets"] or 0)
    ip = row["framedipaddress"]
    values = {
        "mac_address": normalise_mac(row["callingstationid"]),
        "ip_address": str(ip) if ip else None,
        "started_at": row["acctstarttime"] or row["acctupdatetime"] or now,
        "ended_at": row["acctstoptime"],
        "data_used_mb": bytes_to_mb(total),
    }
    if row["acctstoptime"] is not None:
        values["terminated_reason"] = resolve_terminated_reason(row["acctterminatecause"], voucher)
    return values


def _same(old, new) -> bool:
    if isinstance(new, Decimal) and old is not None:
        return Decimal(str(old)) == new
    return old == new


def _process_batch(rows: list[dict], stats: IngestStats, now: datetime) -> None:
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", [conf.INGEST_LOCK_KEY])
        vouchers = {v.code: v for v in Voucher.objects.filter(
            code__in={r["username"] for r in rows if r["username"]}).select_related("customer")}
        links = {l.acctuniqueid: l for l in AccountingLink.objects.filter(
            acctuniqueid__in=[r["acctuniqueid"] for r in rows]).select_related("session")}
        new_pairs, logs_to_update, links_to_close = [], [], []
        for row in rows:
            stats.seen += 1
            voucher = vouchers.get(row["username"])
            if voucher is None:
                stats.skipped_unknown_user += 1
                continue
            if voucher.customer_id is None:
                # SessionLog.customer is NOT NULL and there is nobody to
                # attribute the session to. Skip rather than crash: the radacct
                # row still exists, so data limits keep being enforced by
                # enforce_data_limits; only the portal mirror is missing.
                stats.skipped_no_customer += 1
                continue
            link = links.get(row["acctuniqueid"])
            if link is not None and link.closed:
                stats.unchanged += 1
                continue
            values = _derive(row, voucher, now)
            if link is None:
                new_pairs.append((row, SessionLog(customer=voucher.customer, voucher=voucher, **values)))
                continue
            log, changed = link.session, False
            for name, value in values.items():
                if not _same(getattr(log, name), value):
                    setattr(log, name, value)
                    changed = True
            if changed:
                if "updated_at" in _SESSION_FIELD_NAMES:
                    log.updated_at = now
                logs_to_update.append(log)
                stats.updated += 1
            else:
                stats.unchanged += 1
            if row["acctstoptime"] is not None:
                link.closed = True
                links_to_close.append(link)
        if new_pairs:
            SessionLog.objects.bulk_create([log for _, log in new_pairs])
            AccountingLink.objects.bulk_create(
                [AccountingLink(acctuniqueid=r["acctuniqueid"], session=log,
                                closed=r["acctstoptime"] is not None) for r, log in new_pairs],
                ignore_conflicts=True)
            stats.created += len(new_pairs)
        if logs_to_update:
            SessionLog.objects.bulk_update(logs_to_update, _UPDATE_FIELDS)
        if links_to_close:
            AccountingLink.objects.bulk_update(links_to_close, ["closed"])


def ingest_accounting(*, full: bool = False, overlap: timedelta = timedelta(minutes=5),
                      batch_size: int = 2000, now: datetime | None = None) -> IngestStats:
    """Mirror new/changed radacct rows. Every open session is re-read each run (tiny set via
    the partial index); closed ones only inside the overlap window. `full=True` re-scans all."""
    now = now or timezone.now()
    stats = IngestStats()
    checkpoint, _ = IngestCheckpoint.objects.get_or_create(name=CHECKPOINT_NAME)
    since = None if (full or checkpoint.last_run_at is None) else checkpoint.last_run_at - overlap
    qs = Radacct.objects.all()
    if since is not None:
        qs = qs.filter(Q(acctstoptime__isnull=True) | Q(acctupdatetime__gte=since)
                       | Q(acctstoptime__gte=since) | Q(acctstarttime__gte=since))
    last_id = 0
    while True:
        rows = list(qs.filter(radacctid__gt=last_id).order_by("radacctid").values(*_ROW_FIELDS)[:batch_size])
        if not rows:
            break
        last_id = rows[-1]["radacctid"]
        _process_batch(rows, stats, now)
    checkpoint.last_run_at = now
    checkpoint.save(update_fields=["last_run_at", "updated_at"])
    return stats


def close_stale_sessions(now: datetime | None = None) -> int:
    """Close radacct rows whose router stopped reporting (reboot, power cut, tunnel down) so they
    stop counting towards Simultaneous-Use. Stop time = last time we heard from the NAS."""
    now = now or timezone.now()
    cutoff = now - timedelta(seconds=conf.STALE_AFTER_SECONDS)
    return (Radacct.objects.filter(acctstoptime__isnull=True)
            .filter(Q(acctupdatetime__lt=cutoff) | Q(acctupdatetime__isnull=True, acctstarttime__lt=cutoff))
            .update(acctstoptime=Coalesce(F("acctupdatetime"), F("acctstarttime")),
                    acctterminatecause="Lost-Service"))
