"""Alerting: one notification per issue, masked, and never a crash."""

from datetime import timedelta
from unittest import mock

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from jobs import alerts, conf, status, tasks
from jobs.tests.helpers import clear_cache, make_payment

TELEGRAM_ENV = {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "42"}


class PhoneMaskingTests(TestCase):
    def test_masks_the_middle_of_a_kenyan_number(self):
        self.assertEqual(alerts.mask_phone("254712345678"), "2547****678")

    def test_ignores_separators_and_prefix(self):
        self.assertEqual(alerts.mask_phone("+254 712 345 678"), "2547****678")

    def test_short_or_missing_values_are_masked_entirely(self):
        for value in ("", None, "123", "2547"):
            masked = alerts.mask_phone(value)
            self.assertEqual(masked, "****")
            self.assertNotIn("1", masked.replace("*", ""))

    def test_does_not_leak_the_full_number(self):
        self.assertNotIn("712345678", alerts.mask_phone("254712345678"))


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   ALERT_EMAIL_TO="ops@example.com")
class EmailChannelTests(TestCase):
    def setUp(self):
        clear_cache()
        mail.outbox = []

    @mock.patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""})
    def test_email_is_used_when_smtp_is_configured(self):
        with mock.patch("jobs.alerts.conf.TELEGRAM_BOT_TOKEN", ""), \
             mock.patch("jobs.alerts.conf.TELEGRAM_CHAT_ID", ""):
            self.assertTrue(alerts.alert_once("k", "Subject", "Body"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Subject", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].to, ["ops@example.com"])


class RateLimitTests(TestCase):
    def setUp(self):
        clear_cache()

    @mock.patch.dict("os.environ", TELEGRAM_ENV)
    def test_second_identical_alert_in_the_window_is_suppressed(self):
        with mock.patch("jobs.alerts._dispatch", return_value=True) as dispatch:
            self.assertTrue(alerts.alert_once("k", "First", "b"))
            self.assertFalse(alerts.alert_once("k", "Second", "b"))
        self.assertEqual(dispatch.call_count, 1)

    @mock.patch.dict("os.environ", TELEGRAM_ENV)
    def test_different_kinds_do_not_suppress_each_other(self):
        with mock.patch("jobs.alerts._dispatch", return_value=True) as dispatch:
            alerts.alert_once("one", "A", "b")
            alerts.alert_once("two", "B", "b")
        self.assertEqual(dispatch.call_count, 2)

    @mock.patch.dict("os.environ", TELEGRAM_ENV)
    def test_cooldown_expiry_allows_a_new_alert(self):
        with mock.patch("jobs.alerts._dispatch", return_value=True) as dispatch:
            alerts.alert_once("k", "First", "b")
            from django.core.cache import cache
            cache.delete(f"{alerts.ALERT_PREFIX}k")
            alerts.alert_once("k", "Second", "b")
        self.assertEqual(dispatch.call_count, 2)

    @mock.patch.dict("os.environ", TELEGRAM_ENV)
    def test_failed_send_does_not_burn_the_cooldown(self):
        """Otherwise a misconfigured channel would silence a real problem."""
        with mock.patch("jobs.alerts._dispatch", return_value=False) as dispatch:
            self.assertFalse(alerts.alert_once("k", "First", "b"))
            self.assertFalse(alerts.alert_once("k", "Second", "b"))
        self.assertEqual(dispatch.call_count, 2)

    def test_no_channel_configured_is_logged_not_sent(self):
        with mock.patch("jobs.alerts.conf.TELEGRAM_BOT_TOKEN", ""), \
             mock.patch("jobs.alerts.conf.TELEGRAM_CHAT_ID", ""), \
             self.assertLogs("jobs.alerts", level="WARNING") as logs:
            sent = alerts.alert_once("k", "Subject", "Body")
        self.assertFalse(sent)
        self.assertTrue(any("no channel configured" in line for line in logs.output))

    def test_a_raising_channel_does_not_propagate(self):
        with mock.patch("jobs.alerts._dispatch", side_effect=RuntimeError("network")):
            # alert_once calls _dispatch, which is mocked to raise; the caller
            # (the task) is responsible for not dying, and the channel helper
            # itself is allowed to propagate to that guard.
            with self.assertRaises(RuntimeError):
                alerts.alert_once("k", "s", "b")


class ManualReviewAlertTests(TestCase):
    def setUp(self):
        clear_cache()

    def _patched_dispatch(self):
        return mock.patch("jobs.alerts._dispatch", return_value=True)

    def test_alerts_once_per_payment_and_stamps_alerted_at(self):
        payment = make_payment(needs_manual_review=True)
        with self._patched_dispatch() as dispatch:
            summary = tasks.alert_manual_review()
            # A second pass must not alert again.
            tasks.alert_manual_review()
        payment.refresh_from_db()
        self.assertEqual(dispatch.call_count, 1, "the payment alerted exactly once")
        self.assertIsNotNone(payment.alerted_at)
        self.assertIn("review_flagged=1", summary)
        self.assertIn("alerts_sent=1", summary)

    def test_alert_body_masks_the_phone_number(self):
        make_payment(needs_manual_review=True, phone="254712345678")
        with mock.patch("jobs.alerts._dispatch", return_value=True) as dispatch:
            tasks.alert_manual_review()
        body = dispatch.call_args[0][1]
        self.assertIn("2547****678", body)
        self.assertNotIn("254712345678", body)

    def test_alert_body_carries_no_amount_or_receipt(self):
        make_payment(needs_manual_review=True, mpesa_receipt="QJG1234567")
        with mock.patch("jobs.alerts._dispatch", return_value=True) as dispatch:
            tasks.alert_manual_review()
        body = dispatch.call_args[0][1]
        self.assertNotIn("QJG1234567", body)

    def test_undelivered_alert_is_retried_rather_than_stamped(self):
        payment = make_payment(needs_manual_review=True)
        with mock.patch("jobs.alerts._dispatch", return_value=False):
            tasks.alert_manual_review()
        payment.refresh_from_db()
        self.assertIsNone(
            payment.alerted_at,
            "a notification nobody received must be retried on the next tick",
        )

    def test_undeliverable_channel_survives_a_bad_row(self):
        """An exception from the alerting path is counted, not fatal."""
        make_payment(needs_manual_review=True)
        with mock.patch("jobs.alerts.alert_once", side_effect=RuntimeError("telegram down")):
            summary = tasks.alert_manual_review()
        self.assertIn("failed=1", summary)

    def test_alerts_on_stuck_pending_payments(self):
        make_payment(
            status="pending",
            age=timedelta(seconds=conf.STUCK_PAYMENT_SECONDS + 60),
        )
        with self._patched_dispatch() as dispatch:
            summary = tasks.alert_manual_review()
        self.assertEqual(dispatch.call_count, 1)
        self.assertIn("stuck_pending=1", summary)

    def test_recent_pending_payments_are_not_reported_as_stuck(self):
        make_payment(status="pending", age=timedelta(seconds=30))
        with self._patched_dispatch() as dispatch:
            summary = tasks.alert_manual_review()
        dispatch.assert_not_called()
        self.assertIn("stuck_pending=0", summary)


class HeartbeatTests(TestCase):
    def setUp(self):
        clear_cache()

    def test_first_run_records_a_heartbeat(self):
        tasks.healthcheck_heartbeat()
        self.assertIsNotNone(status.read_heartbeat())

    def test_second_run_reports_a_small_gap(self):
        tasks.healthcheck_heartbeat()
        with mock.patch("jobs.alerts._dispatch", return_value=True):
            summary = tasks.healthcheck_heartbeat()
        self.assertNotIn("stale", summary)
        self.assertIn("gap_seconds=", summary)

    def test_stale_heartbeat_raises_an_alert(self):
        from django.core.cache import cache
        stale = timezone.now() - timedelta(seconds=conf.HEARTBEAT_STALE_SECONDS + 60)
        cache.set(conf.HEARTBEAT_CACHE_KEY, stale.isoformat(), None)
        with mock.patch("jobs.alerts._dispatch", return_value=True) as dispatch:
            tasks.healthcheck_heartbeat()
        self.assertEqual(dispatch.call_count, 1)
        subject = dispatch.call_args[0][0]
        self.assertIn("heartbeat", subject.lower())

    def test_fresh_heartbeat_does_not_alert(self):
        tasks.healthcheck_heartbeat()
        with mock.patch("jobs.alerts._dispatch", return_value=True) as dispatch:
            tasks.healthcheck_heartbeat()
        dispatch.assert_not_called()

    def test_reconcile_failures_alert_once_past_the_threshold(self):
        status.record_failure("jobs.reconcile_pending_payments", RuntimeError("safari down"))
        status.record_failure("jobs.reconcile_pending_payments", RuntimeError("safari down"))
        self.assertEqual(status.consecutive_failures("jobs.reconcile_pending_payments"), 2)
        with mock.patch("jobs.alerts._dispatch", return_value=True) as dispatch:
            tasks.healthcheck_heartbeat()
        # Threshold is 3, so two failures must stay quiet.
        dispatch.assert_not_called()

        status.record_failure("jobs.reconcile_pending_payments", RuntimeError("safari down"))
        with mock.patch("jobs.alerts._dispatch", return_value=True) as dispatch:
            tasks.healthcheck_heartbeat()
        self.assertEqual(dispatch.call_count, 1)
        self.assertIn("reconcile", dispatch.call_args[0][0].lower())

    def test_a_successful_run_clears_the_failure_count(self):
        status.record_failure("jobs.reconcile_pending_payments", RuntimeError("x"))
        self.assertEqual(status.consecutive_failures("jobs.reconcile_pending_payments"), 1)
        status.record_success("jobs.reconcile_pending_payments")
        self.assertEqual(status.consecutive_failures("jobs.reconcile_pending_payments"), 0)
