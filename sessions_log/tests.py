from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from customers.models import Customer
from sessions_log.models import SessionLog


class SessionLogModelTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(phone="0712345678")

    def make_session(self, **overrides):
        defaults = {
            "customer": self.customer,
            "mac_address": "AA:BB:CC:DD:EE:FF",
            "ip_address": "10.0.0.5",
        }
        defaults.update(overrides)
        return SessionLog.objects.create(**defaults)

    def test_session_starts_open(self):
        session = self.make_session()
        self.assertTrue(session.is_open)
        self.assertEqual(session.data_used_mb, Decimal("0"))
        self.assertEqual(session.terminated_reason, "")

    def test_duration_of_closed_session(self):
        session = self.make_session(started_at=timezone.now() - timedelta(minutes=90))
        session.ended_at = session.started_at + timedelta(minutes=45)
        self.assertFalse(session.is_open)
        self.assertEqual(session.duration_seconds, 45 * 60)

    def test_duration_of_open_session_grows(self):
        session = self.make_session(started_at=timezone.now() - timedelta(minutes=10))
        self.assertGreaterEqual(session.duration_seconds, 600)

    def test_mac_address_is_validated(self):
        with self.assertRaises(ValidationError):
            SessionLog(customer=self.customer, mac_address="not-a-mac").full_clean()

    def test_voucher_is_optional(self):
        session = self.make_session()
        self.assertIsNone(session.voucher)

    def test_terminated_reason_choices(self):
        session = self.make_session(terminated_reason=SessionLog.Reason.EXPIRED)
        self.assertEqual(session.get_terminated_reason_display(), "Voucher/session expired")

    def test_str_is_descriptive(self):
        session = self.make_session()
        self.assertIn(self.customer.phone, str(session))
        self.assertIn("AA:BB:CC:DD:EE:FF", str(session))