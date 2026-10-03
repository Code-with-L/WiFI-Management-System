"""End-to-end check that FreeRADIUS writes Accounting-Requests to radacct.

Runs against a live daemon and the live database, so it is a management command
rather than a unit test: FreeRADIUS connects to the real `hotspot` database,
which the Django test runner replaces with a throwaway one.

Sending and verifying are separate steps because FreeRADIUS drops requests from
unregistered sources. Set RADIUS_CHECK_CLIENT_NET (for example to the Compose
subnet) so the web container is trusted, then:

    python manage.py check_radius_accounting

Omit both flags to have the command create a voucher and send the lifecycle
itself. To split the steps, send from a host the daemon trusts and verify here:

    python -m radius.packet --username VOUCHER --host <trusted-host>
    python manage.py check_radius_accounting --username VOUCHER \
        --session-id <printed session id>

Exits non-zero on the first failed expectation. Pass --keep to leave rows behind.
"""

import os
import time
import uuid
from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from customers.models import Customer
from packages.models import Package
from radius import accounting, packet
from radius.models import AccountingLink, Radacct
from sessions_log.models import SessionLog
from vouchers.models import Voucher

NAS_IP = "10.66.0.2"
CLIENT_MAC = "AA:BB:CC:DD:EE:FF"
CLIENT_IP = "10.5.50.10"

# Must match radius.packet.send_lifecycle defaults.
STOP_IN, STOP_OUT = 900_000, 1_800_000
STOP_SESSION_TIME = 120


class Command(BaseCommand):
    help = "Verify Start/Interim/Stop accounting reaches radacct and SessionLog."

    def add_arguments(self, parser):
        parser.add_argument("--host", default=os.environ.get("RADIUS_HOST", "freeradius"))
        parser.add_argument("--port", type=int, default=1813)
        parser.add_argument("--secret", default=os.environ.get("RADIUS_LOCAL_TEST_SECRET"))
        parser.add_argument("--session-id",
                            help="Verify a session sent by `python -m radius.packet` instead "
                                 "of sending one. Use with --username.")
        parser.add_argument("--username",
                            help="Existing voucher code to verify, instead of creating one.")
        parser.add_argument("--keep", action="store_true",
                            help="Do not delete the generated rows afterwards.")

    def handle(self, *args, **options):
        self.host, self.port, self.keep = options["host"], options["port"], options["keep"]
        self.secret = options["secret"]
        self.created = False

        if options["username"]:
            voucher = Voucher.objects.get(code=options["username"])
            session_id = options["session_id"]
            if not session_id:
                raise CommandError("--session-id is required with --username")
        else:
            session_id = options["session_id"] or f"chk{uuid.uuid4().hex[:10]}"
            voucher = self._make_voucher()
            self.created = True

        self.stdout.write(f"voucher {voucher.code} session {session_id}")
        if not session_id.startswith("chk"):
            # An externally supplied session is never ours to delete.
            self.keep = True

        try:
            if self.created and not options["session_id"]:
                self._send_lifecycle(session_id, voucher.code)
            self._check_radacct(session_id)
            self._check_ingestion(voucher)
        finally:
            if not self.keep:
                self._cleanup(voucher, session_id)

        self.stdout.write(self.style.SUCCESS("OK"))

    # -- steps ---------------------------------------------------------------

    def _send_lifecycle(self, session_id, username):
        if not self.secret:
            raise CommandError("a shared secret is required: set RADIUS_LOCAL_TEST_SECRET "
                                "or pass --secret")
        for label in packet.send_lifecycle(username, session_id=session_id, mac=CLIENT_MAC,
                                           ip=CLIENT_IP, nas_ip=NAS_IP, secret=self.secret,
                                           host=self.host, port=self.port):
            self.stdout.write(f"  {label}: Accounting-Response")

    def _check_radacct(self, session_id):
        row = self._await_row(session_id, stopped=True)
        self._expect((row.acctinputoctets, row.acctoutputoctets) == (STOP_IN, STOP_OUT),
                     f"Stop stored the final octets (got {row.acctinputoctets}/{row.acctoutputoctets})")
        self._expect(row.acctsessiontime == STOP_SESSION_TIME,
                     f"Stop stored Acct-Session-Time (got {row.acctsessiontime})")
        self._expect(row.acctterminatecause == "User-Request",
                     f"Stop stored the terminate cause (got {row.acctterminatecause!r})")
        self._expect(row.framedipaddress == CLIENT_IP,
                     f"Framed-IP-Address stored (got {row.framedipaddress})")
        self._expect(row.acctuniqueid not in (None, ""), "Acct-Unique-Session-Id was stored")
        self.stdout.write(f"  radacct {row.radacctid}: {row.acctinputoctets}/{row.acctoutputoctets} "
                          f"octets, cause={row.acctterminatecause}, unique={row.acctuniqueid}")

    def _await_row(self, session_id, *, stopped):
        """Poll until the daemon has written the row. FreeRADIUS is async."""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            row = Radacct.objects.filter(acctsessionid=session_id).first()
            if row and bool(row.acctstoptime) == stopped:
                return row
            time.sleep(0.25)
        raise CommandError(f"no radacct row for {session_id} (stopped={stopped})")

    def _check_ingestion(self, voucher):
        stats = accounting.ingest_accounting(full=True)
        # The background radius-worker may have ingested the row already, in
        # which case this run reports an update instead of a create.
        self._expect(stats.created + stats.updated == 1,
                     f"ingest accounted for 1 session (created={stats.created} "
                     f"updated={stats.updated})")
        log = SessionLog.objects.get(voucher=voucher)
        # data_used_mb has decimal_places=2, so the octets are rounded on write.
        expected_mb = (Decimal(STOP_IN + STOP_OUT) / Decimal(1024 * 1024)).quantize(Decimal("0.01"))
        self._expect(Decimal(str(log.data_used_mb)) == expected_mb,
                     f"SessionLog data_used_mb == {expected_mb} (got {log.data_used_mb})")
        self._expect(log.terminated_reason == "logout",
                     f"terminated_reason == 'logout' (got {log.terminated_reason!r})")
        self._expect(not log.is_open, "SessionLog is closed")
        self.stdout.write(f"  ingest: SessionLog {log.id} {log.data_used_mb} MB "
                          f"reason={log.terminated_reason}")

    # -- fixtures ------------------------------------------------------------

    def _make_voucher(self):
        now = timezone.now()
        package = Package.objects.create(
            name=f"CHK-{uuid.uuid4().hex[:8]}", price=Decimal("20.00"),
            duration_minutes=60, data_limit_mb=None, speed_down_kbps=4096,
            speed_up_kbps=1024, max_devices=1, is_active=True)
        customer = Customer.objects.create(phone=f"2547{uuid.uuid4().int % 10**8:08d}")
        return Voucher.objects.create(
            code=f"CHK{uuid.uuid4().hex[:8].upper()}", package=package, customer=customer,
            status="active", activated_at=now, expires_at=now + timedelta(hours=1))

    def _cleanup(self, voucher, session_id):
        # Capture the link key before radacct rows go away.
        keys = list(Radacct.objects.filter(acctsessionid=session_id)
                    .values_list("acctuniqueid", flat=True))
        SessionLog.objects.filter(voucher=voucher).delete()
        AccountingLink.objects.filter(acctuniqueid__in=keys).delete()
        Radacct.objects.filter(acctsessionid=session_id).delete()
        customer = voucher.customer
        voucher.delete()
        customer.delete()

    def _expect(self, condition, description):
        if not condition:
            raise CommandError(description)
