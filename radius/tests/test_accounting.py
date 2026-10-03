from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from radius import accounting
from radius.models import Radacct
from sessions_log.models import SessionLog

from .helpers import make_acct, make_voucher

MB = 1024 * 1024


class IngestTests(TestCase):
    def test_start_interim_stop_lifecycle_is_idempotent(self):
        v = make_voucher()
        row = make_acct(v.code, in_octets=0, out_octets=0)
        stats = accounting.ingest_accounting(full=True)
        self.assertEqual(stats.created, 1)
        log = SessionLog.objects.get(voucher=v)
        self.assertEqual((log.mac_address, log.ip_address, log.ended_at), ("AA:BB:CC:DD:EE:FF", "10.5.50.10", None))

        # re-run: nothing changes, no duplicates
        accounting.ingest_accounting(full=True)
        self.assertEqual(SessionLog.objects.filter(voucher=v).count(), 1)

        # interim update
        Radacct.objects.filter(pk=row.pk).update(acctinputoctets=MB, acctoutputoctets=9 * MB)
        accounting.ingest_accounting(full=True)
        log.refresh_from_db()
        self.assertEqual(Decimal(str(log.data_used_mb)), Decimal("10.00"))
        self.assertIsNone(log.ended_at)

        # stop
        Radacct.objects.filter(pk=row.pk).update(
            acctstoptime=timezone.now(), acctterminatecause="User-Request",
            acctinputoctets=2 * MB, acctoutputoctets=18 * MB)
        accounting.ingest_accounting(full=True)
        log.refresh_from_db()
        self.assertEqual(log.terminated_reason, "logout")
        self.assertIsNotNone(log.ended_at)
        self.assertEqual(Decimal(str(log.data_used_mb)), Decimal("20.00"))
        # a closed session is final
        accounting.ingest_accounting(full=True)
        self.assertEqual(SessionLog.objects.filter(voucher=v).count(), 1)

    def test_terminate_cause_mapping(self):
        cases = {"User-Request": "logout", "Session-Timeout": "expired", "Idle-Timeout": "no_traffic",
                 "Admin-Reset": "admin", "Lost-Carrier": "other", "Something-New": "other", None: "other"}
        for cause, expected in cases.items():
            with self.subTest(cause=cause):
                v = make_voucher()
                make_acct(v.code, stop=timezone.now(), cause=cause)
                accounting.ingest_accounting(full=True)
                self.assertEqual(SessionLog.objects.get(voucher=v).terminated_reason, expected)

    def test_expired_or_revoked_voucher_overrides_generic_cause(self):
        expired = make_voucher(status="expired")
        revoked = make_voucher(status="revoked")
        make_acct(expired.code, stop=timezone.now(), cause="Lost-Service")
        make_acct(revoked.code, stop=timezone.now(), cause="Admin-Reset")
        make_acct(revoked.code + "", stop=timezone.now(), cause="User-Request")
        accounting.ingest_accounting(full=True)
        self.assertEqual(SessionLog.objects.get(voucher=expired).terminated_reason, "expired")
        reasons = set(SessionLog.objects.filter(voucher=revoked).values_list("terminated_reason", flat=True))
        self.assertEqual(reasons, {"admin", "logout"})

    def test_unknown_usernames_are_skipped(self):
        make_acct("NOTAVOUCHER")
        stats = accounting.ingest_accounting(full=True)
        self.assertEqual((stats.created, stats.skipped_unknown_user), (0, 1))

    def test_voucher_without_a_customer_is_skipped_not_fatal(self):
        """SessionLog.customer is NOT NULL, so a customer-less voucher must be
        skipped rather than crashing the whole ingest run."""
        v = make_voucher(customer=None)
        make_acct(v.code, out_octets=MB)

        stats = accounting.ingest_accounting(full=True)

        self.assertEqual((stats.created, stats.skipped_no_customer), (0, 1))
        self.assertEqual(SessionLog.objects.count(), 0)
        # The radacct row is untouched, so byte limits are still enforced from it.
        self.assertEqual(Radacct.objects.filter(username=v.code).count(), 1)

    def test_no_n_plus_one(self):
        for _ in range(30):
            make_acct(make_voucher().code)
        with CaptureQueriesContext(connection) as ctx:
            accounting.ingest_accounting(full=True)
        self.assertLess(len(ctx), 20)
        self.assertEqual(SessionLog.objects.count(), 30)

    def test_close_stale_sessions(self):
        v = make_voucher()
        stale = make_acct(v.code)
        Radacct.objects.filter(pk=stale.pk).update(acctupdatetime=timezone.now() - timedelta(hours=1))
        fresh = make_acct(v.code, session_id="fresh")
        self.assertEqual(accounting.close_stale_sessions(), 1)
        stale.refresh_from_db(); fresh.refresh_from_db()
        self.assertIsNotNone(stale.acctstoptime)
        self.assertIsNone(fresh.acctstoptime)
