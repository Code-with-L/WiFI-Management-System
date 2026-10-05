"""Tests for the data-retention job.

The rule these exist to protect: retention removes personal data and nothing
else. A job that quietly deletes a Payment or rewrites an amount would destroy
the audit trail for money that has already moved, which is a far worse failure
than keeping a phone number for too long. So there is a test per money field.
"""

import uuid
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from billing.models import AuditLog, Invoice, InvoiceItem
from customers.models import Customer
from jobs import retention
from jobs.tasks import retention_sweep
from payments.models import Payment
from radius.models import Radacct
from sessions_log.models import SessionLog
from vouchers.models import Voucher

from .helpers import clear_cache, make_customer, make_package, make_payment


def make_raw_callback(phone="254712345678", receipt="QJG7RT61SA", amount="50.00"):
    """A Daraja callback payload shaped like the real one."""
    return {
        "Body": {
            "stkCallback": {
                "CheckoutRequestID": "ws_ABC123",
                "ResultCode": 0,
                "ResultDesc": "Accepted",
                "CallbackMetadata": {
                    "Item": [
                        {"Name": "Amount", "Value": amount},
                        {"Name": "MpesaReceiptNumber", "Value": receipt},
                        {"Name": "PhoneNumber", "Value": phone},
                        {"Name": "TransactionDate", "Value": "20260101120000"},
                    ]
                },
            }
        }
    }


def make_radacct(*, started=None, unique=None):
    return Radacct.objects.create(
        acctsessionid=f"S{uuid.uuid4().hex[:12]}",
        acctuniqueid=unique or f"u-{uuid.uuid4().hex}",
        username=f"U{uuid.uuid4().hex[:8]}",
        nasipaddress="10.66.0.2",
        nasportid="0",
        acctstarttime=started,
        acctstoptime=(started + timedelta(hours=1)) if started else None,
        acctsessiontime=3600,
        callingstationid="AA:BB:CC:DD:EE:FF",
        framedipaddress="10.66.0.55",
    )


def make_session(*, started=None, customer=None, mac=None):
    return SessionLog.objects.create(
        customer=customer or make_customer(),
        mac_address=mac or "AA:BB:CC:DD:EE:%02X" % (uuid.uuid4().int % 256),
        ip_address="10.66.0.55",
        started_at=started or timezone.now(),
        ended_at=(started or timezone.now()) + timedelta(hours=1),
        data_used_mb=Decimal("12.50"),
    )


# ---------------------------------------------------------------------------
# raw_callback redaction
# ---------------------------------------------------------------------------
class RedactRawCallbackTests(TestCase):
    def test_the_phone_number_is_removed(self):
        cleaned = retention.redact_raw_callback(make_raw_callback())
        items = {
            item["Name"]: item["Value"]
            for item in cleaned["Body"]["stkCallback"]["CallbackMetadata"]["Item"]
        }
        self.assertEqual(items["PhoneNumber"], retention.REDACTED)
        self.assertNotIn("254712345678", str(cleaned))

    def test_the_receipt_and_amount_survive(self):
        """Reconciliation and dispute handling need exactly these two."""
        cleaned = retention.redact_raw_callback(make_raw_callback())
        items = {
            item["Name"]: item["Value"]
            for item in cleaned["Body"]["stkCallback"]["CallbackMetadata"]["Item"]
        }
        self.assertEqual(items["MpesaReceiptNumber"], "QJG7RT61SA")
        self.assertEqual(items["Amount"], "50.00")

    def test_the_result_code_survives(self):
        cleaned = retention.redact_raw_callback(make_raw_callback())
        self.assertEqual(cleaned["Body"]["stkCallback"]["ResultCode"], 0)
        self.assertEqual(cleaned["Body"]["stkCallback"]["ResultDesc"], "Accepted")

    def test_an_unknown_future_field_is_dropped_by_default(self):
        """Allowlist, not blocklist: anything new is redacted unless kept."""
        payload = make_raw_callback()
        payload["Body"]["stkCallback"]["CallbackMetadata"]["Item"].append(
            {"Name": "CustomerNotes", "Value": "my grandmother's wifi"}
        )
        cleaned = retention.redact_raw_callback(payload)
        items = {
            item["Name"]: item["Value"]
            for item in cleaned["Body"]["stkCallback"]["CallbackMetadata"]["Item"]
        }
        self.assertEqual(items["CustomerNotes"], retention.REDACTED)
        self.assertNotIn("grandmother", str(cleaned))

    def test_the_input_payload_is_not_mutated(self):
        payload = make_raw_callback()
        retention.redact_raw_callback(payload)
        items = {
            item["Name"]: item["Value"]
            for item in payload["Body"]["stkCallback"]["CallbackMetadata"]["Item"]
        }
        self.assertEqual(
            items["PhoneNumber"], "254712345678",
            "redaction must not modify the caller's dict in place",
        )

    def test_a_payload_with_no_metadata_is_left_alone(self):
        self.assertIsNone(retention.redact_raw_callback({"Body": {"stkCallback": {}}}))
        self.assertIsNone(retention.redact_raw_callback({}))
        self.assertIsNone(retention.redact_raw_callback(None))
        self.assertIsNone(retention.redact_raw_callback("not a dict"))


# ---------------------------------------------------------------------------
# session pruning
# ---------------------------------------------------------------------------
class PruneOldSessionsTests(TestCase):
    def test_old_radacct_rows_are_deleted(self):
        old = make_radacct(started=timezone.now() - timedelta(days=400))
        make_radacct(started=timezone.now() - timedelta(days=10))
        retention.prune_old_sessions(sessions_days=365)
        self.assertFalse(Radacct.objects.filter(pk=old.pk).exists())

    def test_recent_radacct_rows_survive(self):
        recent = make_radacct(started=timezone.now() - timedelta(days=30))
        retention.prune_old_sessions(sessions_days=365)
        self.assertTrue(Radacct.objects.filter(pk=recent.pk).exists())

    def test_a_session_older_than_the_window_is_deleted(self):
        old = make_session(started=timezone.now() - timedelta(days=500))
        retention.prune_old_sessions(sessions_days=365)
        self.assertFalse(SessionLog.objects.filter(pk=old.pk).exists())

    def test_a_recent_session_survives(self):
        recent = make_session()
        retention.prune_old_sessions(sessions_days=365)
        self.assertEqual(SessionLog.objects.filter(pk=recent.pk).count(), 1)

    def test_a_radacct_row_that_never_started_is_left_to_the_stale_sweep(self):
        """No start and no stop time: undatable, so retention must not guess."""
        orphan = make_radacct(started=None)
        retention.prune_old_sessions(sessions_days=365)
        self.assertTrue(
            Radacct.objects.filter(pk=orphan.pk).exists(),
            "a row with no timestamps belongs to close_stale_sessions, not here",
        )

    def test_an_open_radacct_row_is_never_deleted(self):
        """An in-progress session must not be reaped by the retention job."""
        live = make_radacct(started=timezone.now() - timedelta(days=400))
        Radacct.objects.filter(pk=live.pk).update(acctstoptime=None)
        retention.prune_old_sessions(sessions_days=365)
        self.assertTrue(
            Radacct.objects.filter(pk=live.pk).exists(),
            "an open session belongs to close_stale_sessions, not retention",
        )

    def test_deletes_are_batched(self):
        for _ in range(7):
            make_radacct(started=timezone.now() - timedelta(days=400))
        stats = retention.prune_old_sessions(sessions_days=365, batch_size=2)
        self.assertEqual(stats.radacct_deleted, 7)
        self.assertEqual(
            Radacct.objects.count(), 0, "every batch must be processed, not just the first"
        )

    def test_a_recent_open_session_is_never_deleted(self):
        """An open session is the live one; pruning must not cut a customer off."""
        live = make_session(started=timezone.now() - timedelta(days=500))
        SessionLog.objects.filter(pk=live.pk).update(ended_at=None)
        retention.prune_old_sessions(sessions_days=365)
        self.assertTrue(
            SessionLog.objects.filter(pk=live.pk).exists(),
            "an open session must survive regardless of age",
        )


# ---------------------------------------------------------------------------
# money is never touched
# ---------------------------------------------------------------------------
class MoneyIsNeverTouchedTests(TestCase):
    """The single most important property of this job."""

    def setUp(self):
        self.payment = make_payment(status=Payment.Status.SUCCESS)
        Payment.objects.filter(pk=self.payment.pk).update(
            created_at=timezone.now() - timedelta(days=800),
            amount=Decimal("123.45"),
            mpesa_receipt="RCPMONEY1",
            result_code=0,
            result_desc="Accepted",
            raw_callback=make_raw_callback(phone="254712345678", receipt="RCPMONEY1"),
        )
        self.payment.refresh_from_db()

        product_invoice = Invoice.objects.create(
            number="INV-2026-000901", total=Decimal("500.00"),
            subtotal=Decimal("500.00"), status=Invoice.Status.PAID,
        )
        InvoiceItem.objects.create(
            invoice=product_invoice, description="Router", qty=2,
            unit_price=Decimal("250.00"), line_total=Decimal("500.00"),
        )
        self.invoice = product_invoice

    def _snapshot(self):
        payment = Payment.objects.get(pk=self.payment.pk)
        invoice = Invoice.objects.get(pk=self.invoice.pk)
        item = InvoiceItem.objects.get(invoice=self.invoice)
        return {
            "payment_amount": payment.amount,
            "payment_receipt": payment.mpesa_receipt,
            "payment_result_code": payment.result_code,
            "payment_result_desc": payment.result_desc,
            "payment_status": payment.status,
            "payment_phone": payment.phone,
            "invoice_total": invoice.total,
            "invoice_subtotal": invoice.subtotal,
            "invoice_status": invoice.status,
            "invoice_number": invoice.number,
            "item_qty": item.qty,
            "item_unit_price": item.unit_price,
            "item_line_total": item.line_total,
        }

    def test_no_money_field_changes(self):
        before = self._snapshot()
        retention.run_retention(sessions_days=1, callback_days=1)
        self.assertEqual(
            self._snapshot(), before,
            "retention must not alter any money field on any record",
        )

    def test_no_payment_row_is_deleted_however_old(self):
        retention.run_retention(sessions_days=1, callback_days=1)
        self.assertTrue(
            Payment.objects.filter(pk=self.payment.pk).exists(),
            "a Payment row is the ledger; it is never deleted by retention",
        )

    def test_no_invoice_or_line_is_deleted_however_old(self):
        retention.run_retention(sessions_days=1, callback_days=1)
        self.assertEqual(Invoice.objects.filter(pk=self.invoice.pk).count(), 1)
        self.assertEqual(InvoiceItem.objects.filter(invoice=self.invoice).count(), 1)

    def test_the_audit_log_is_not_deleted(self):
        audit = AuditLog.objects.create(
            action=AuditLog.Action.INVOICE_PAY, message="paid",
        )
        retention.run_retention(sessions_days=1, callback_days=1)
        self.assertTrue(AuditLog.objects.filter(pk=audit.pk).exists())

    def test_the_payment_phone_column_is_not_redacted(self):
        """Only the payload blob is scrubbed; the ledger column is the record."""
        retention.run_retention(sessions_days=1, callback_days=1)
        self.assertEqual(
            Payment.objects.get(pk=self.payment.pk).phone, "254712345678",
            "Payment.phone is business data, not the callback payload; leave it",
        )

    def test_the_phones_msisdn_is_gone_from_the_payload_afterwards(self):
        retention.run_retention(sessions_days=1, callback_days=1)
        payload = Payment.objects.get(pk=self.payment.pk).raw_callback
        self.assertNotIn("254712345678", str(payload))
        self.assertIn("RCPMONEY1", str(payload))

    def test_a_recent_payment_payload_is_left_intact(self):
        fresh = make_payment(status=Payment.Status.SUCCESS)
        Payment.objects.filter(pk=fresh.pk).update(
            raw_callback=make_raw_callback(phone="254799999999", receipt="RCFRESH1"),
        )
        retention.run_retention(sessions_days=365, callback_days=90)
        payload = Payment.objects.get(pk=fresh.pk).raw_callback
        self.assertIn(
            "254799999999", str(payload),
            "a payment inside the window keeps its payload for reconciliation",
        )


# ---------------------------------------------------------------------------
# idempotency and the task wrapper
# ---------------------------------------------------------------------------
class RetentionTaskTests(TestCase):
    def setUp(self):
        clear_cache()
        self.addCleanup(clear_cache)

    def test_running_twice_changes_nothing_the_second_time(self):
        Payment.objects.filter(pk=make_payment(status=Payment.Status.SUCCESS).pk).update(
            created_at=timezone.now() - timedelta(days=800),
            raw_callback=make_raw_callback(),
        )
        make_radacct(started=timezone.now() - timedelta(days=400))
        make_session(started=timezone.now() - timedelta(days=500))

        first = retention_sweep()
        self.assertGreater(first["radacct_deleted"], 0)
        self.assertGreater(first["callbacks_redacted"], 0)

        second = retention_sweep()
        self.assertEqual(second["radacct_deleted"], 0)
        self.assertEqual(second["session_logs_deleted"], 0)
        self.assertEqual(
            second["callbacks_redacted"], 0,
            "an already-redacted payload must not be rewritten again",
        )

    def test_it_emits_one_summary_line(self):
        with self.assertLogs("jobs.retention", level="INFO") as captured:
            retention.run_retention(sessions_days=365, callback_days=90)
        self.assertEqual(len(captured.output), 1)
        self.assertIn("radacct_deleted=", captured.output[0])
        self.assertIn("callbacks_redacted=", captured.output[0])

    def test_the_task_reports_counters(self):
        result = retention_sweep()
        for key in ("radacct_deleted", "session_logs_deleted", "callbacks_redacted"):
            self.assertIn(key, result)

    def test_it_respects_the_configured_windows(self):
        from jobs import conf

        self.assertEqual(conf.RETENTION_SESSIONS_DAYS, 365)
        self.assertEqual(conf.RETENTION_RAW_CALLBACK_DAYS, 90)
        self.assertGreater(conf.RETENTION_BATCH_SIZE, 0)

    def test_nothing_is_deleted_before_the_window(self):
        make_radacct(started=timezone.now() - timedelta(days=10))
        make_session(started=timezone.now() - timedelta(days=10))
        stats = retention.run_retention(sessions_days=365, callback_days=90)
        self.assertEqual(stats.radacct_deleted, 0)
        self.assertEqual(stats.session_logs_deleted, 0)
        self.assertEqual(Radacct.objects.count(), 1)
        self.assertEqual(SessionLog.objects.count(), 1)

    def test_vouchers_and_customers_survive(self):
        """Only session history is prunable; entitlements are not."""
        customer = make_customer()
        voucher = Voucher.objects.create(package=make_package())
        retention.run_retention(sessions_days=1, callback_days=1)
        self.assertTrue(Customer.objects.filter(pk=customer.pk).exists())
        self.assertTrue(Voucher.objects.filter(pk=voucher.pk).exists())