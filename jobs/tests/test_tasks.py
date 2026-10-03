"""Each task calls the service function it wraps, and reports a summary.

The assertions mock the underlying service, not Celery, so a test fails when the
wrapper stops delegating rather than when the service's own logic changes (that
is covered by the payments and radius suites).
"""

from datetime import timedelta
from unittest import mock

from django.db import OperationalError
from django.db.models.query import QuerySet
from django.test import TestCase

from payments.models import Payment
from radius import accounting
from radius import services as radius_services
from radius.models import Radpostauth

from jobs import conf, tasks
from jobs.tests.helpers import clear_cache, make_payment, make_radpostauth

RECONCILE = "jobs.reconcile_pending_payments"


class ReconcileTaskTests(TestCase):
    def setUp(self):
        clear_cache()

    @mock.patch("payments.services.reconcile_pending_payments", return_value=[1, 2])
    def test_calls_the_service_and_reports_the_count(self, reconcile):
        summary = tasks.reconcile_pending_payments()
        reconcile.assert_called_once_with()
        self.assertIn("processed=2", summary)

    @mock.patch("payments.services.reconcile_pending_payments", side_effect=RuntimeError("boom"))
    def test_service_failure_propagates_and_is_recorded(self, reconcile):
        with self.assertRaises(RuntimeError):
            tasks.reconcile_pending_payments()
        from jobs import status
        self.assertEqual(status.consecutive_failures(RECONCILE), 1)
        self.assertIn("RuntimeError: boom", status.last_error(RECONCILE))


class ExpireVouchersTaskTests(TestCase):
    def setUp(self):
        clear_cache()

    @mock.patch("jobs.tasks.radius_services.expire_due_vouchers")
    def test_wraps_the_expiry_sweep(self, expire):
        expire.return_value = radius_services.ExpireStats(
            expired_vouchers=3, sessions_disconnected=2, disconnect_failures=1,
        )
        summary = tasks.expire_vouchers()
        expire.assert_called_once_with()
        self.assertIn("processed=3", summary)
        self.assertIn("disconnected=2", summary)
        # Disconnect failures are counted, never raised: one unreachable router
        # must not stop the expiry sweep.
        self.assertIn("failed=1", summary)


class IngestTaskTests(TestCase):
    def setUp(self):
        clear_cache()

    @mock.patch("jobs.tasks.accounting.ingest_accounting")
    def test_wraps_the_ingest(self, ingest):
        ingest.return_value = accounting.IngestStats(
            seen=10, created=4, updated=2, skipped_unknown_user=1,
            skipped_no_customer=1, unchanged=2,
        )
        summary = tasks.ingest_radius_accounting()
        ingest.assert_called_once_with()
        self.assertIn("seen=10", summary)
        self.assertIn("created=4", summary)
        # Both skip counters are folded into one number for the log line.
        self.assertIn("skipped=2", summary)


class CloseStaleSessionsTaskTests(TestCase):
    def setUp(self):
        clear_cache()

    @mock.patch("jobs.tasks.accounting.close_stale_sessions", return_value=7)
    def test_wraps_the_stale_sweep(self, close):
        summary = tasks.close_stale_sessions()
        close.assert_called_once_with()
        self.assertIn("processed=7", summary)


class CleanupTaskTests(TestCase):
    def setUp(self):
        clear_cache()

    def test_deletes_old_radpostauth_and_keeps_recent(self):
        old = make_radpostauth(age=timedelta(days=conf.RADPOSTAUTH_KEEP_DAYS + 5))
        recent = make_radpostauth(age=timedelta(days=1))
        tasks.cleanup()
        self.assertFalse(Radpostauth.objects.filter(pk=old.pk).exists())
        self.assertTrue(Radpostauth.objects.filter(pk=recent.pk).exists())

    def test_fails_old_pending_payments_without_deleting_them(self):
        payment = make_payment(
            status=Payment.Status.PENDING,
            age=timedelta(days=conf.ABANDONED_PAYMENT_DAYS + 1),
        )
        tasks.cleanup()
        payment.refresh_from_db()
        # The ledger row survives: money records are never deleted.
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertEqual(payment.failure_reason, conf.ABANDONED_REASON)

    def test_leaves_successful_payments_untouched(self):
        payment = make_payment(
            status=Payment.Status.SUCCESS,
            age=timedelta(days=conf.ABANDONED_PAYMENT_DAYS + 30),
        )
        tasks.cleanup()
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.SUCCESS)
        self.assertEqual(payment.failure_reason, "")

    def test_leaves_pending_payments_inside_the_window(self):
        payment = make_payment(
            status=Payment.Status.PENDING, age=timedelta(days=1),
        )
        tasks.cleanup()
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PENDING)

    def test_one_bad_row_does_not_stop_the_batch(self):
        """A row that cannot be written is counted and skipped, not raised.

        Two stale pending payments; the UPDATE against one of them fails the way
        a locked or contended row would. The other must still be cleaned up,
        otherwise a single bad row would silently abandon the rest forever.
        """
        doomed = make_payment(
            status=Payment.Status.PENDING,
            age=timedelta(days=conf.ABANDONED_PAYMENT_DAYS + 1),
        )
        survivor = make_payment(
            status=Payment.Status.PENDING,
            age=timedelta(days=conf.ABANDONED_PAYMENT_DAYS + 2),
        )
        real_update = QuerySet.update

        def flaky_update(self, **kwargs):
            if "failure_reason" in kwargs and doomed.pk in {p.pk for p in self}:
                raise OperationalError("row is locked")
            return real_update(self, **kwargs)

        with mock.patch.object(QuerySet, "update", flaky_update):
            summary = tasks.cleanup()

        self.assertIn("failed=1", summary)
        self.assertIn("payments_failed=1", summary)
        survivor.refresh_from_db()
        self.assertEqual(
            survivor.status, Payment.Status.FAILED,
            "the healthy row must still be processed after the bad one",
        )
        doomed.refresh_from_db()
        self.assertEqual(doomed.status, Payment.Status.PENDING)

    def test_is_idempotent(self):
        payment = make_payment(
            status=Payment.Status.PENDING,
            age=timedelta(days=conf.ABANDONED_PAYMENT_DAYS + 1),
        )
        tasks.cleanup()
        tasks.cleanup()
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertEqual(Payment.objects.filter(status=Payment.Status.FAILED).count(), 1)


class SummaryLineTests(TestCase):
    def test_summarise_renders_counters(self):
        self.assertEqual(tasks._summarise(processed=1, failed=0), "processed=1 failed=0")

    def test_every_task_records_status_on_success(self):
        clear_cache()
        from jobs import status
        with mock.patch("jobs.tasks.accounting.close_stale_sessions", return_value=0):
            tasks.close_stale_sessions()
        self.assertIsNotNone(status.last_success("jobs.close_stale_sessions"))
        self.assertIsNone(status.last_error("jobs.close_stale_sessions"))
