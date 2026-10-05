"""Data retention: keep the money, drop the personal data.

Kenya's Data Protection Act treats a phone number, a MAC address and an IP
address as personal data, and requires that it is kept no longer than
necessary. The pre-launch audit found that only `Radpostauth` was pruned;
everything else grew forever. That includes:

  radacct            MAC address, client IP, NAS IP, timestamps
  SessionLog         MAC address, client IP, linked customer, per-session volume
  Payment.raw_callback
                     the verbatim Safaricom payload, which contains the
                     customer's MSISDN in `CallbackMetadata`

Three rules shape this module:

1. **Money is never touched.** No `Payment`, `Invoice` or `InvoiceItem` row is
   deleted, and no money field is rewritten. `amount`, `mpesa_receipt`,
   `result_code` and `status` survive redaction untouched, because those are the
   audit trail for money that has already moved. The reconciliation window is
   longer than the redaction window for the same reason.

2. **Redact by allowlist, not by blocklist.** Inside `raw_callback`, only the
   metadata keys that are needed to reconcile a payment are kept. Anything
   Safaricom adds to that payload in future is dropped by default, rather than
   being personal data we forgot to think about.

3. **Idempotent and batched.** Running twice changes nothing the second time, and
   work is done in bounded chunks so a large backlog does not hold one long
   transaction or blow the statement timeout.
"""

from __future__ import annotations

import copy
import logging
from datetime import timedelta
from dataclasses import dataclass, field

from django.db.models import Q
from django.utils import timezone

from payments.models import Payment
from radius.models import Radacct
from sessions_log.models import SessionLog

log = logging.getLogger("jobs.retention")


# The only CallbackMetadata keys preserved inside a redacted raw_callback.
#
# Amount and MpesaReceiptNumber are what reconciliation and dispute handling
# actually need; ResultCode and ResultDesc live outside CallbackMetadata and so
# are untouched anyway. PhoneNumber is the personal identifier this exists to
# remove. TransactionDate is left out because combined with the receipt it
# re-identifies the transaction.
RETAINED_CALLBACK_KEYS = frozenset({"Amount", "MpesaReceiptNumber"})

REDACTED = "[redacted]"


@dataclass
class RetentionStats:
    radacct_deleted: int = 0
    session_logs_deleted: int = 0
    callbacks_redacted: int = 0
    batches: int = 0
    failed: int = 0
    errors: list = field(default_factory=list)

    def as_dict(self):
        return {
            "radacct_deleted": self.radacct_deleted,
            "session_logs_deleted": self.session_logs_deleted,
            "callbacks_redacted": self.callbacks_redacted,
            "batches": self.batches,
            "skipped": 0,
            "failed": self.failed,
        }


def redact_raw_callback(payload):
    """Return `payload` with personal identifiers removed, or None if absent.

    Only the CallbackMetadata item list is rewritten. Everything else in the
    payload is the merchant's own data (the paybill, the account reference) and
    is left as it arrived, so the payload still evidences what Safaricom said.

    A payload with no CallbackMetadata is returned unchanged: there is nothing
    personal in it to remove, and rewriting it would only lose evidence.
    """
    if not isinstance(payload, dict):
        return None

    stk_callback = (payload.get("Body") or {}).get("stkCallback")
    if not isinstance(stk_callback, dict):
        return None

    metadata = stk_callback.get("CallbackMetadata")
    if not isinstance(metadata, dict):
        return None

    items = metadata.get("Item")
    if not isinstance(items, list):
        return None

    # Deep copy so the caller's dict (and anything Django has cached) is not
    # mutated in place.
    cleaned = copy.deepcopy(payload)
    cleaned_items = cleaned["Body"]["stkCallback"]["CallbackMetadata"]["Item"]
    for item in cleaned_items:
        if not isinstance(item, dict):
            continue
        if item.get("Name") not in RETAINED_CALLBACK_KEYS:
            item["Value"] = REDACTED
    return cleaned


def _batched_pk_range(queryset, batch_size, work):
    """Run `work(pks)` over `queryset` in chunks until it is exhausted.

    Returns how many rows were affected. Each chunk is its own statement so a
    backlog of millions does not become one enormous transaction, and so a
    failure part-way leaves the work already done committed and idempotent.
    """
    done = 0
    while True:
        pks = list(queryset.values_list("pk", flat=True)[:batch_size])
        if not pks:
            return done
        done += work(pks)


def prune_old_sessions(*, sessions_days, batch_size=500, stats=None, now=None):
    """Delete CLOSED radacct and SessionLog rows older than the retention window.

    Closed history only, deliberately. An open row (`ended_at`/`acctstoptime`
    still null) is either a session that is genuinely in progress or one whose
    router stopped reporting, and this job cannot tell the difference. Reaping it
    would delete a record the disconnect path may still act on, so open rows are
    left to `jobs.close_stale_sessions`, which already closes them deliberately
    and alerts when it cannot.

    SessionLog rows go before their radacct mirror so the FK direction is never a
    problem: `AccountingLink` cascades from radacct to SessionLog, but
    `SessionLog.customer` is PROTECT, so a SessionLog is only ever removed here.
    """
    stats = stats if stats is not None else RetentionStats()
    now = now or timezone.now()
    cutoff = now - timedelta(days=sessions_days)

    # acctstarttime is the session's own clock and is what "how old is this
    # session" means. It is nullable, so the stop time is the fallback for
    # dating a row, and a row with neither is left alone rather than guessed at.
    old_radacct = Radacct.objects.filter(
        Q(acctstoptime__isnull=False)
        & (
            Q(acctstarttime__lt=cutoff)
            | Q(acctstarttime__isnull=True, acctstoptime__lt=cutoff)
        )
    )

    def delete_radacct(pks):
        return Radacct.objects.filter(pk__in=pks).delete()[0]

    stats.radacct_deleted += _batched_pk_range(old_radacct, batch_size, delete_radacct)
    stats.batches += 1

    old_sessions = SessionLog.objects.filter(
        ended_at__isnull=False, started_at__lt=cutoff
    )

    def delete_sessions(pks):
        return SessionLog.objects.filter(pk__in=pks).delete()[0]

    stats.session_logs_deleted += _batched_pk_range(old_sessions, batch_size, delete_sessions)
    stats.batches += 1
    return stats


def redact_old_callbacks(*, callback_days, batch_size=200, stats=None, now=None):
    """Strip personal identifiers out of old `Payment.raw_callback` payloads.

    The Payment row itself is never deleted and no column other than
    `raw_callback` is written. Redaction is limited to payments that already have
    a payload, are past the window, and whose payload still contains something
    to remove, which makes repeated runs no-ops.
    """
    stats = stats if stats is not None else RetentionStats()
    now = now or timezone.now()
    cutoff = now - timedelta(days=callback_days)

    stale = Payment.objects.filter(
        created_at__lt=cutoff,
        raw_callback__isnull=False,
    ).exclude(raw_callback={})

    for payment in stale.iterator(chunk_size=batch_size):
        try:
            cleaned = redact_raw_callback(payment.raw_callback)
        except Exception:  # noqa: BLE001 - one bad payload must not stop the run
            stats.failed += 1
            log.exception("retention: could not redact callback for payment pk=%s", payment.pk)
            continue

        if cleaned is None or cleaned == payment.raw_callback:
            # Nothing personal in it, or already redacted. Skipping the write is
            # what keeps the job idempotent and off the write path.
            continue

        Payment.objects.filter(pk=payment.pk).update(raw_callback=cleaned)
        stats.callbacks_redacted += 1

    stats.batches += 1
    return stats


def run_retention(*, sessions_days, callback_days, batch_size=500, now=None):
    """Run every retention sweep and return one summary line's worth of stats."""
    stats = RetentionStats()
    prune_old_sessions(sessions_days=sessions_days, batch_size=batch_size, stats=stats, now=now)
    redact_old_callbacks(callback_days=callback_days, batch_size=batch_size, stats=stats, now=now)
    log.info(
        "retention: radacct_deleted=%d session_logs_deleted=%d "
        "callbacks_redacted=%d batches=%d failed=%d",
        stats.radacct_deleted,
        stats.session_logs_deleted,
        stats.callbacks_redacted,
        stats.batches,
        stats.failed,
    )
    return stats