"""Reject reason codes, as read by FreeRADIUS from radius_reply_v.

The hotspot login page shows a plain-language message based on Reply-Message, so
these codes are the difference between "your data is finished" and whatever the
router happens to call it. Each test states the condition the view must detect.

DEVICE_LIMIT is generated here but FreeRADIUS replaces the reply with
radiusd.conf's msg_denied on a Simultaneous-Use rejection, so it never reaches
the client; test_device_limit_row_is_generated documents what this view is
responsible for and nothing more.
"""

import uuid
from datetime import timedelta

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from radius import services
from radius.models import Radacct, Radcheck, VoucherLimit

from .helpers import make_package, make_voucher


def reply_message(username):
    with connection.cursor() as cur:
        cur.execute(
            "SELECT value FROM radius_reply_v "
            "WHERE username = %s AND attribute = 'Reply-Message'",
            [username],
        )
        row = cur.fetchone()
    return row[0] if row else None


def used_acct(username, *, closed=True, octets=5_000_000):
    return Radacct.objects.create(
        acctsessionid=f"{username}-{uuid.uuid4().hex[:6]}",
        acctuniqueid=uuid.uuid4().hex,
        username=username,
        nasipaddress="10.66.0.2",
        acctstarttime=timezone.now() - timedelta(minutes=30),
        acctupdatetime=timezone.now() - timedelta(minutes=20),
        acctstoptime=(timezone.now() - timedelta(minutes=20) if closed else None),
        acctinputoctets=octets,
        acctoutputoctets=0,
    )


class NoReasonTests(TestCase):
    def test_a_healthy_voucher_gets_no_reply_message(self):
        voucher = make_voucher()
        services.sync_voucher(voucher)
        self.assertIsNone(reply_message(voucher.code))

    def test_an_unknown_user_gets_no_reply_message(self):
        self.assertIsNone(reply_message("NOSUCHUSER"))


class ExpiredTests(TestCase):
    def test_expiry_is_reported(self):
        voucher = make_voucher()
        services.sync_voucher(voucher)
        # A voucher expires *after* its rows are written; is_eligible() refuses to
        # sync one that is already past expires_at, so the row has to be aged.
        past = timezone.now() - timedelta(minutes=1)
        VoucherLimit.objects.filter(username=voucher.code).update(expires_at=past)
        self.assertEqual(reply_message(voucher.code), "EXPIRED")

    def test_a_voucher_expiring_soon_is_not_reported(self):
        voucher = make_voucher(expires_in=timedelta(minutes=30))
        services.sync_voucher(voucher)
        self.assertIsNone(reply_message(voucher.code))


class DataFinishedTests(TestCase):
    def test_used_up_allowance_is_reported(self):
        voucher = make_voucher()
        package = make_package(data_limit_mb=1)
        voucher.package = package
        voucher.save()
        services.sync_voucher(voucher)
        used_acct(voucher.code, octets=2_000_000)
        self.assertEqual(reply_message(voucher.code), "DATA_FINISHED")

    def test_allowance_with_room_left_is_not_reported(self):
        voucher = make_voucher()
        voucher.package = make_package(data_limit_mb=1)
        voucher.save()
        services.sync_voucher(voucher)
        used_acct(voucher.code, octets=1_000)
        self.assertIsNone(reply_message(voucher.code))

    def test_unlimited_allowance_is_never_reported(self):
        voucher = make_voucher()
        voucher.package = make_package(data_limit_mb=None)
        voucher.save()
        services.sync_voucher(voucher)
        used_acct(voucher.code, octets=500_000_000)
        self.assertIsNone(reply_message(voucher.code))

    def test_the_boundary_counts_as_finished(self):
        voucher = make_voucher()
        voucher.package = make_package(data_limit_mb=1)
        voucher.save()
        services.sync_voucher(voucher)
        # data_limit_mb=1 is exactly 1 MiB, so this is "used up", not "under".
        used_acct(voucher.code, octets=1024 * 1024)
        self.assertEqual(reply_message(voucher.code), "DATA_FINISHED")


class DeviceLimitTests(TestCase):
    def test_device_limit_row_is_generated(self):
        voucher = make_voucher()
        services.sync_voucher(voucher)
        used_acct(voucher.code, closed=False)
        self.assertEqual(reply_message(voucher.code), "DEVICE_LIMIT")

    def test_a_closed_session_does_not_count(self):
        voucher = make_voucher()
        services.sync_voucher(voucher)
        used_acct(voucher.code, closed=True)
        self.assertIsNone(reply_message(voucher.code))

    def test_another_users_sessions_are_not_counted(self):
        voucher = make_voucher()
        services.sync_voucher(voucher)
        used_acct(make_voucher().code, closed=False)
        self.assertIsNone(reply_message(voucher.code))

    def test_device_limit_takes_precedence_over_data_finished(self):
        """Matches the order login.html checks, so the more specific reason wins."""
        voucher = make_voucher()
        voucher.package = make_package(data_limit_mb=1)
        voucher.save()
        services.sync_voucher(voucher)
        used_acct(voucher.code, closed=False, octets=2_000_000)
        self.assertEqual(reply_message(voucher.code), "DEVICE_LIMIT")

    def test_a_higher_device_allowance_is_not_a_violation(self):
        package = make_package(max_devices=2)
        voucher = make_voucher()
        voucher.package = package
        voucher.save()
        services.sync_voucher(voucher)
        used_acct(voucher.code, closed=False)
        self.assertIsNone(reply_message(voucher.code))


class RadcheckContractTests(TestCase):
    def test_simultaneous_use_is_written_so_the_view_can_read_it(self):
        package = make_package(max_devices=3)
        voucher = make_voucher()
        voucher.package = package
        voucher.save()
        services.sync_voucher(voucher)
        self.assertEqual(
            Radcheck.objects.get(
                username=voucher.code, attribute="Simultaneous-Use").value, "3")

    def test_customerless_vouchers_are_still_synced(self):
        """Nothing blocks a code that has no customer, so it stays usable.

        The customer-less skip lives in the accounting ingest (see
        test_accounting.py), not here: an unredeemed code is exactly the case that
        must reach FreeRADIUS so it can authenticate and create a session.
        """
        voucher = make_voucher(customer=None)
        services.sync_voucher(voucher)
        self.assertTrue(Radcheck.objects.filter(username=voucher.code).exists())
        self.assertTrue(VoucherLimit.objects.filter(username=voucher.code).exists())