from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from radius import services
from radius.models import Radcheck, Radreply, VoucherLimit

from .helpers import GIB, make_acct, make_customer, make_package, make_voucher


def rows_of(model, username):
    return {r.attribute: (r.op, r.value) for r in model.objects.filter(username=username)}


def view_rows(view, username):
    with connection.cursor() as cur:
        cur.execute(f"SELECT attribute, value FROM {view} WHERE username = %s", [username])
        return dict(cur.fetchall())


class RowBuildingTests(TestCase):
    def sync(self, voucher):
        return services.sync_voucher(services.Voucher.objects.select_related("package", "customer").get(pk=voucher.pk))

    def test_active_voucher_writes_all_rows(self):
        v = make_voucher(package=make_package(max_devices=3, speed_up_kbps=1024, speed_down_kbps=4096))
        self.assertTrue(self.sync(v))
        check, reply = rows_of(Radcheck, v.code), rows_of(Radreply, v.code)
        self.assertEqual(check["Cleartext-Password"], (":=", v.code))
        self.assertEqual(check["Simultaneous-Use"], (":=", "3"))
        self.assertEqual(check["Expiration"][1], services.format_radius_date(v.expires_at))
        self.assertEqual(reply["Mikrotik-Rate-Limit"], (":=", "1024k/4096k"))  # up/down = rx/tx
        self.assertEqual(reply["Acct-Interim-Interval"][1], "60")
        self.assertIn("Idle-Timeout", reply)
        self.assertEqual(VoucherLimit.objects.get(username=v.code).total_bytes, None)

    def test_expiration_is_converted_to_utc(self):
        dt = datetime(2026, 10, 3, 17, 30, 0, tzinfo=ZoneInfo("Africa/Nairobi"))
        self.assertEqual(services.format_radius_date(dt), "Oct 03 2026 14:30:00")

    def test_sync_is_idempotent(self):
        v = make_voucher()
        self.sync(v)
        self.sync(v)
        self.assertEqual(Radcheck.objects.filter(username=v.code).count(), 3)
        self.assertEqual(VoucherLimit.objects.filter(username=v.code).count(), 1)

    def test_non_eligible_states_have_no_rows(self):
        past = timedelta(minutes=-1)
        cases = {
            "unused": make_voucher(status="unused"),
            "expired": make_voucher(status="expired"),
            "revoked": make_voucher(status="revoked"),
            "past_expiry": make_voucher(expires_in=past),
            "blocked": make_voucher(customer=make_customer(is_blocked=True)),
        }
        for name, v in cases.items():
            with self.subTest(name):
                Radcheck.objects.create(username=v.code, attribute="Cleartext-Password", value=v.code)
                self.assertFalse(self.sync(v))
                self.assertFalse(Radcheck.objects.filter(username=v.code).exists())
                self.assertFalse(VoucherLimit.objects.filter(username=v.code).exists())

    def test_block_then_unblock_via_signals(self):
        customer = make_customer()
        with self.captureOnCommitCallbacks(execute=True):
            v = make_voucher(customer=customer)
        self.assertTrue(Radcheck.objects.filter(username=v.code).exists())
        with mock.patch("radius.services.disconnect_usernames") as disc, \
                self.captureOnCommitCallbacks(execute=True):
            customer.is_blocked = True
            customer.save()
        self.assertFalse(Radcheck.objects.filter(username=v.code).exists())
        disc.assert_called_once_with([v.code])
        with self.captureOnCommitCallbacks(execute=True):
            customer.is_blocked = False
            customer.save()
        self.assertTrue(Radcheck.objects.filter(username=v.code).exists())

    def test_revocation_via_signal_disconnects(self):
        with self.captureOnCommitCallbacks(execute=True):
            v = make_voucher()
        with mock.patch("radius.services.disconnect_usernames") as disc, \
                self.captureOnCommitCallbacks(execute=True):
            v.status = "revoked"
            v.save()
        self.assertFalse(Radcheck.objects.filter(username=v.code).exists())
        disc.assert_called_once_with([v.code])

    def test_speed_string_variants(self):
        # Package speed columns are NOT NULL, so "unset" is expressed as 0,
        # which RouterOS reads as unlimited for that direction.
        self.assertEqual(services.rate_limit_string(make_package(speed_up_kbps=512, speed_down_kbps=2048)), "512k/2048k")
        self.assertEqual(services.rate_limit_string(make_package(speed_up_kbps=0, speed_down_kbps=2048)), "0k/2048k")
        self.assertIsNone(services.rate_limit_string(make_package(speed_up_kbps=0, speed_down_kbps=0)))


class DataLimitTests(TestCase):
    def test_gigaword_split(self):
        cases = {0: (0, 0), 4294967295: (4294967295, 0), 4294967296: (0, 1),
                 10 * GIB: (2147483648, 2), 10 * GIB + 5: (2147483653, 2)}
        for total, expected in cases.items():
            with self.subTest(total=total):
                self.assertEqual(services.split_total_limit(total), expected)

    def test_mb_to_bytes(self):
        self.assertEqual(services.mb_to_bytes(1024), GIB)

    def test_remaining_bytes_across_sessions(self):
        v = make_voucher(package=make_package(data_limit_mb=10240))
        make_acct(v.code, in_octets=GIB // 2, out_octets=GIB // 2, stop=timezone.now())
        make_acct(v.code, in_octets=0, out_octets=GIB)  # open session counts too
        self.assertEqual(services.remaining_bytes(v), 8 * GIB)
        unlimited = make_voucher()
        self.assertIsNone(services.remaining_bytes(unlimited))

    def test_remaining_never_negative(self):
        v = make_voucher(package=make_package(data_limit_mb=1))
        make_acct(v.code, out_octets=5 * GIB)
        self.assertEqual(services.remaining_bytes(v), 0)

    def _synced(self, **pkg):
        v = make_voucher(package=make_package(**pkg))
        services.sync_voucher(services.Voucher.objects.select_related("package", "customer").get(pk=v.pk))
        return v

    def test_reply_view_emits_remaining_limit_and_timeout(self):
        v = self._synced(data_limit_mb=10240)
        make_acct(v.code, in_octets=GIB // 2, out_octets=GIB // 2)
        reply = view_rows("radius_reply_v", v.code)
        self.assertEqual(reply["Mikrotik-Total-Limit"], str(9 * GIB % 2**32))      # 1073741824
        self.assertEqual(reply["Mikrotik-Total-Limit-Gigawords"], str(9 * GIB // 2**32))  # 2
        self.assertTrue(
            1 <= int(reply["Session-Timeout"]) <= 3600,
            f"Session-Timeout was {reply['Session-Timeout']!r} for voucher {v.code}",
        )
        self.assertNotIn("Auth-Type", view_rows("radius_check_v", v.code))

    def test_small_remaining_has_no_gigawords_row(self):
        v = self._synced(data_limit_mb=100)
        reply = view_rows("radius_reply_v", v.code)
        self.assertEqual(reply["Mikrotik-Total-Limit"], str(100 * 1024 * 1024))
        self.assertNotIn("Mikrotik-Total-Limit-Gigawords", reply)

    def test_exhausted_allowance_rejects_login(self):
        v = self._synced(data_limit_mb=100)
        make_acct(v.code, out_octets=200 * 1024 * 1024, stop=timezone.now())
        self.assertEqual(view_rows("radius_check_v", v.code).get("Auth-Type"), "Reject")

    def test_session_timeout_is_capped(self):
        v = make_voucher(package=make_package(), expires_in=timedelta(days=60))
        services.sync_voucher(services.Voucher.objects.select_related("package", "customer").get(pk=v.pk))
        self.assertEqual(int(view_rows("radius_reply_v", v.code)["Session-Timeout"]), 604800)

    def test_enforce_data_limits_expires_and_disconnects(self):
        v = make_voucher(package=make_package(data_limit_mb=100))
        services.sync_voucher(services.Voucher.objects.select_related("package", "customer").get(pk=v.pk))
        make_acct(v.code, out_octets=60 * 1024 * 1024)                       # device A
        make_acct(v.code, out_octets=60 * 1024 * 1024, session_id="devB")    # device B
        with mock.patch("radius.services.disconnect_usernames") as disc:
            disc.return_value = mock.Mock(acknowledged=2, already_gone=0, failed=0)
            stats = services.enforce_data_limits()
        self.assertEqual(stats.expired_vouchers, 1)
        v.refresh_from_db()
        self.assertEqual(v.status, "expired")
        self.assertFalse(Radcheck.objects.filter(username=v.code).exists())


class ExpiryAndRebuildTests(TestCase):
    def test_expire_due_vouchers(self):
        v = make_voucher(expires_in=timedelta(minutes=-5))
        Radcheck.objects.create(username=v.code, attribute="Cleartext-Password", value=v.code)
        with mock.patch("radius.services.disconnect_usernames") as disc:
            disc.return_value = mock.Mock(acknowledged=1, already_gone=0, failed=0)
            stats = services.expire_due_vouchers()
        v.refresh_from_db()
        self.assertEqual((v.status, stats.expired_vouchers), ("expired", 1))
        self.assertFalse(Radcheck.objects.filter(username=v.code).exists())
        disc.assert_called_once()

    def test_sync_all_rebuilds_and_wipes_orphans(self):
        good = make_voucher()
        make_voucher(status="revoked")
        Radcheck.objects.create(username="STALE000", attribute="Cleartext-Password", value="x")
        make_acct("STALE000")
        with mock.patch("radius.services.disconnect_usernames") as disc:
            disc.return_value = mock.Mock(acknowledged=1)
            stats = services.sync_all()
        self.assertEqual(stats.synced, 1)
        self.assertTrue(Radcheck.objects.filter(username=good.code).exists())
        self.assertFalse(Radcheck.objects.filter(username="STALE000").exists())
        disc.assert_called_once()
        self.assertEqual(set(disc.call_args[0][0]), {"STALE000"})
