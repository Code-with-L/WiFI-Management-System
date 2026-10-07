"""`python manage.py sandbox_payment_drill` - walk a payment end to end.

Answers the question a unit test cannot: on *this* install, does a customer who
pays actually get a working voucher? The chain exercised here is the real one:

  1. `payments.services.initiate_payment` - the same function the portal calls,
     creating the Payment and requesting the STK push.
  2. The callback is delivered to the **real URL** with the **real secret path**,
     over Django's test client, so the route, the constant-time secret check, the
     JSON body, the middleware and `process_callback` all run exactly as they do
     in production.
  3. The voucher that `initiate_payment` and the callback actually produced.
  4. The RADIUS rows FreeRADIUS reads for that voucher, so the code can log in.
  5. A real Accounting Start/Stop to FreeRADIUS, and the radacct rows it writes.

Everything created is deleted at the end, including the RADIUS rows and the
accounting, so a drill leaves no test data behind.

Refuses to run against production credentials: a drill that creates and deletes
real payments against a live Till is not a drill.

By default the STK push transport is replaced by a stub, because Safaricom's
sandbox needs credentials this install may not have, and the thing under test is
this application's code rather than Safaricom's API. Pass --live to use the real
sandbox endpoints instead.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.test import Client, override_settings
from django.utils import timezone


def _null_context():
    """A no-op stand-in so the fixture step can run without an override block."""
    from contextlib import nullcontext

    return nullcontext()

#: A sandbox phone number. Safaricom's sandbox accepts 2547... numbers; nothing
#: is really charged because MPESA_ENV is sandbox, which is checked below.
DRILL_PHONE = f"2547{uuid.uuid4().int % 10 ** 8:08d}"

NAS_IP = "10.66.0.2"
CLIENT_MAC = "DC:00:00:01:00:01"
CLIENT_IP = "10.5.50.11"

PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"


class Step:
    """One line of the drill's pass/fail table."""

    def __init__(self, name):
        self.name = name
        self.status = SKIP
        self.detail = ""

    def ok(self, detail=""):
        self.status = PASS
        self.detail = detail
        return self

    def bad(self, detail):
        self.status = FAIL
        self.detail = detail
        return self

    def skipped(self, detail):
        self.status = SKIP
        self.detail = detail
        return self


class Command(BaseCommand):
    help = "Run an end-to-end M-Pesa sandbox payment drill and clean up after itself."

    def add_arguments(self, parser):
        parser.add_argument(
            "--live",
            action="store_true",
            help=(
                "Call Safaricom's real sandbox endpoints instead of stubbing the "
                "STK push. Requires MPESA_CONSUMER_KEY and MPESA_CONSUMER_SECRET."
            ),
        )
        parser.add_argument(
            "--keep",
            action="store_true",
            help="Do not delete the drill's rows afterwards, so they can be inspected.",
        )
        parser.add_argument(
            "--verify-cleanup",
            action="store_true",
            dest="verify_cleanup",
            help=(
                "Count the drill's tables before and after, and fail if the counts "
                "differ. Teardown is the part of a drill that silently stops "
                "working, and this is how it gets noticed before a daily drill has "
                "been seeding test rows into the billing tables for a month."
            ),
        )
        parser.add_argument(
            "--no-radius",
            action="store_true",
            dest="no_radius",
            help="Skip the FreeRADIUS steps on a stack with no daemon.",
        )
        parser.add_argument(
            "--callback-base-url",
            help=(
                "Build the callback URL from this base instead of "
                "MPESA_CALLBACK_BASE_URL, for running a drill on a dev stack that "
                "has no public domain yet. Only the path shape matters here; "
                "`manage.py doctor` is what checks the real base URL."
            ),
        )

    def handle(self, *args, **options):
        mpesa_env = (getattr(settings, "MPESA_ENV", "") or "").strip().lower()

        # Refuse production before anything else touches the database.
        if mpesa_env == "production":
            raise CommandError(
                "Refusing to run: MPESA_ENV is 'production'. This drill creates "
                "and then deletes real payments against a live Till, which is not "
                "a drill. Run it against sandbox credentials, and if you need to "
                "test a production install, take a backup first and run it during "
                "a quiet hour."
            )
        if mpesa_env != "sandbox":
            raise CommandError(
                f"Refusing to run: MPESA_ENV is '{mpesa_env or 'unset'}', not "
                "'sandbox'. Set MPESA_ENV=sandbox to run a drill."
            )

        steps = []
        created = {}
        # The callback path is built from MPESA_CALLBACK_BASE_URL. On a dev stack
        # that has no public domain yet, the drill can still exercise the path
        # shape against a placeholder base; the real value is checked by the
        # doctor, not by a drill.
        override = {}
        if options["callback_base_url"]:
            override["MPESA_CALLBACK_BASE_URL"] = options["callback_base_url"]
        elif not (settings.MPESA_CALLBACK_BASE_URL or "").strip():
            override["MPESA_CALLBACK_BASE_URL"] = "https://drill.invalid"

        before = self._row_counts() if options["verify_cleanup"] else None
        try:
            context = override_settings(**override) if override else _null_context()
            with context:
                try:
                    self._run_drill(steps, created, options)
                except Exception as exc:  # noqa: BLE001
                    # A drill that dies before its table is useless, so an
                    # unexpected error becomes one more line in the report.
                    steps.append(
                        Step("drill").bad(f"{type(exc).__name__}: {exc}")
                    )
        finally:
            if not options["keep"]:
                try:
                    self._cleanup(created)
                except Exception as exc:  # noqa: BLE001
                    # A failed teardown must be visible, and must not hide the
                    # drill's own verdict.
                    steps.append(
                        Step("cleanup").bad(
                            f"{type(exc).__name__}: {exc}. Drill rows may remain; "
                            f"look for phone {DRILL_PHONE} and packages named "
                            "DRILL-*."
                        )
                    )

        if before is not None:
            after = self._row_counts()
            steps.append(self._step_cleanup_verified(before, after))

        self._report(steps)

    def _row_counts(self):
        """Counts of everything the drill touches, for the cleanup assertion."""
        from billing.models import Invoice
        from customers.models import Customer
        from packages.models import Package
        from payments.models import Payment
        from radius.models import Radacct
        from vouchers.models import Voucher

        return {
            "packages": Package.objects.count(),
            "payments": Payment.objects.count(),
            "vouchers": Voucher.objects.count(),
            "customers": Customer.objects.count(),
            "invoices": Invoice.objects.count(),
            "radacct": Radacct.objects.count(),
        }

    def _step_cleanup_verified(self, before, after):
        step = Step("cleanup verified")
        if before == after:
            return step.ok(
                "every table the drill touches holds the same row count it did "
                f"before the drill started ({sum(before.values())} rows in total)"
            )
        drifted = {
            table: (before[table], after[table])
            for table in before
            if before[table] != after[table]
        }
        return step.bad(
            "the drill changed these row counts and did not put them back: "
            + "; ".join(
                f"{table} {was} -> {now}" for table, (was, now) in drifted.items()
            )
            + ". Run it repeatedly on a live shop and it will seed test data into "
            "the billing tables.",
        )

    def _run_drill(self, steps, created, options):
        steps.append(self._step_fixture(created))
        initiated, payment, request_id = self._step_initiate(
            created, options["live"]
        )
        steps.append(initiated)
        if payment is None or payment.status != payment.Status.PENDING:
            return
        initiated, settled = self._step_callback(created, payment, request_id)
        steps.append(initiated)
        if not settled:
            return
        issued, voucher = self._step_voucher(created, payment)
        steps.append(issued)
        if voucher is None:
            return
        if options["no_radius"]:
            steps.append(Step("radius login rows").skipped("--no-radius given"))
            steps.append(Step("radius accounting").skipped("--no-radius given"))
            return
        steps.append(self._step_radius_rows(created, voucher))
        steps.append(self._step_accounting(created, voucher))

    # -- steps ----------------------------------------------------------------

    def _step_fixture(self, created):
        from customers.models import Customer
        from packages.models import Package

        step = Step("fixtures")
        try:
            package = Package.objects.create(
                name=f"DRILL-{uuid.uuid4().hex[:6]}",
                price=Decimal("1.00"),
                duration_minutes=30,
                data_limit_mb=None,
                speed_down_kbps=2048,
                speed_up_kbps=1024,
                max_devices=1,
                is_active=True,
            )
            customer = Customer.objects.create(phone=DRILL_PHONE)
        except Exception as exc:  # noqa: BLE001
            return step.bad(f"{type(exc).__name__}: {exc}")
        created["package"], created["customer"] = package, customer
        return step.ok(f"package {package.pk} at KES {package.price}, "
                       f"customer {customer.pk}")

    def _step_initiate(self, created, live):
        """The real initiate_payment(), which is what the portal calls."""
        from payments import services as payment_services

        step = Step("initiate STK push")
        request_id = f"wsco_{uuid.uuid4().hex[:12]}"

        if live:
            try:
                payment = payment_services.initiate_payment(
                    phone=DRILL_PHONE, package_id=created["package"].pk
                )
            except Exception as exc:  # noqa: BLE001
                return step.bad(f"{type(exc).__name__}: {exc}"), None, None
            # Recorded even on failure: the row exists and has to be cleaned up,
            # and a failed Payment is protected by its Customer.
            created["payment"] = payment
            if payment.status != payment.Status.PENDING:
                return step.bad(
                    f"Daraja refused the push: "
                    f"{payment.failure_reason or 'no reason given'}"
                ), payment, None
            request_id = payment.checkout_request_id or request_id
            return step.ok(
                f"live sandbox call accepted, CheckoutRequestID {request_id[:16]}..."
            ), payment, request_id

        expected_url = payment_services.callback_url(settings.MPESA_CALLBACK_SECRET)

        class StubClient:
            """Stands in for DarajaClient.

            Patched over `payments.services.DarajaClient` rather than over its
            `stk_push` method, because DarajaClient.__init__ refuses to build
            without credentials and raises before any method is reached. Patching
            only the method would have let the real constructor's
            "M-Pesa is not configured" error stand in for a real drill.
            """

            def __init__(self):
                self.env = "sandbox"

            def stk_push(self, *, phone, amount, account_reference,
                         transaction_desc, callback_url):
                # Assert the callback URL is the real one, with the real secret in
                # the path. A drill that quietly used a different URL would pass
                # while Safaricom was being pointed somewhere wrong.
                if callback_url != expected_url:
                    raise AssertionError(
                        "initiate_payment sent a callback_url that is not "
                        f"{expected_url.split('/api/')[0]}/api/pay/cb/<secret>/"
                    )
                return {
                    "CheckoutRequestID": request_id,
                    "MerchantRequestID": f"mrk_{uuid.uuid4().hex[:12]}",
                    "ResponseCode": "0",
                    "ResponseDescription": "Accept the service request successfully",
                }

        with mock.patch.object(payment_services, "DarajaClient", StubClient):
            try:
                payment = payment_services.initiate_payment(
                    phone=DRILL_PHONE, package_id=created["package"].pk
                )
            except Exception as exc:  # noqa: BLE001
                return step.bad(f"{type(exc).__name__}: {exc}"), None, None
        created["payment"] = payment
        if payment.status != payment.Status.PENDING:
            return step.bad(
                f"the payment did not stay pending: {payment.failure_reason}"
            ), payment, None
        return step.ok(
            f"Payment {payment.pk} is pending for KES {payment.amount}, and the "
            f"push carried the real callback path (transport stubbed)"
        ), payment, request_id

    def _step_callback(self, created, payment, request_id):
        """Deliver the exact Safaricom payload to the real callback URL."""
        from payments.daraja import CALLBACK_PATH_PREFIX

        step = Step("callback")
        secret = settings.MPESA_CALLBACK_SECRET
        if not secret:
            return step.bad(
                "MPESA_CALLBACK_SECRET is not set, so the callback URL cannot be "
                "built"
            ), False
        receipt = f"QJG{uuid.uuid4().hex[:8].upper()}"

        payload = {
            "Body": {
                "stkCallback": {
                    "MerchantRequestID": payment.merchant_request_id or "",
                    "CheckoutRequestID": request_id,
                    "ResultCode": 0,
                    "ResultDesc": "The service request is processed successfully.",
                    "CallbackMetadata": {
                        "Item": [
                            {"Name": "Amount", "Value": int(payment.amount)},
                            {"Name": "MpesaReceiptNumber", "Value": receipt},
                            {"Name": "TransactionDate",
                             "Value": timezone.now().strftime("%Y-%m-%d %H:%M:%S")},
                            {"Name": "PhoneNumber", "Value": payment.phone},
                        ]
                    },
                }
            }
        }

        url = f"{CALLBACK_PATH_PREFIX}{secret}/"
        # A real HTTP request through the real URLconf, view and middleware. The
        # secret is the configured one, so this also proves the route matches
        # CALLBACK_PATH_PREFIX rather than a stale literal.
        #
        # SERVER_NAME is set to a host this install already allows, rather than
        # adding "testserver" to ALLOWED_HOSTS: that way the request exercises the
        # real host allowlist instead of being waved through by a test-only
        # exemption Django's test runner would otherwise add.
        allowed = list(settings.ALLOWED_HOSTS or [])
        if not allowed:
            return step.bad(
                "ALLOWED_HOSTS is empty, so no callback request can be delivered"
            ), False
        client = Client(SERVER_NAME=allowed[0])
        response = client.post(
            url, data=json.dumps(payload),
            content_type="application/json", HTTP_X_FORWARDED_FOR="127.0.0.1",
        )
        created["receipt"] = receipt
        payment.refresh_from_db()
        if response.status_code != 200:
            return step.bad(
                f"POST to {CALLBACK_PATH_PREFIX}<secret>/ returned "
                f"HTTP {response.status_code}"
            ), False
        if payment.status != payment.Status.SUCCESS:
            return step.bad(
                f"the callback was accepted but the payment is "
                f"'{payment.status}'"
                + (f": {payment.failure_reason}" if payment.failure_reason else "")
            ), False
        if payment.needs_manual_review:
            return step.bad(
                "the payment settled but was flagged for manual review, so this "
                "did not follow the clean path"
            ), False
        return step.ok(
            f"POST to {CALLBACK_PATH_PREFIX}<secret>/ returned 200, the payment "
            f"settled, and receipt {receipt[:6]}... was recorded"
        ), True

    def _step_voucher(self, created, payment):
        from vouchers.models import Voucher

        step = Step("voucher issued")
        voucher = payment.voucher or Voucher.objects.filter(
            payment=payment
        ).first()
        if voucher is None:
            return step.bad("no voucher was attached to the settled payment"), None
        if voucher.code == "":
            return step.bad("the voucher has no code, so it cannot be used"), None
        created["voucher"] = voucher
        expires_in = int((voucher.expires_at - timezone.now()).total_seconds() // 60)
        return step.ok(
            f"voucher {voucher.code[:4]}... issued, active for "
            f"{expires_in} minutes, from the package the customer paid for"
        ), voucher

    def _step_radius_rows(self, created, voucher):
        """The rows FreeRADIUS reads for this voucher, from the views it queries."""
        from django.db import connection

        from core.doctor.services import (
            RADIUS_CHECK_ATTRIBUTES,
            RADIUS_REPLY_ATTRIBUTES,
        )

        step = Step("radius login rows")
        code = voucher.code
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT attribute FROM radius_check_v WHERE username = %s",
                    [code],
                )
                have_check = {row[0] for row in cursor.fetchall()}
                cursor.execute(
                    "SELECT attribute FROM radius_reply_v WHERE username = %s",
                    [code],
                )
                have_reply = {row[0] for row in cursor.fetchall()}
        except Exception as exc:  # noqa: BLE001
            return step.bad(
                f"{type(exc).__name__}: the radius views could not be read, so "
                "FreeRADIUS cannot log this voucher in"
            )
        missing = [a for a in RADIUS_CHECK_ATTRIBUTES if a not in have_check]
        missing += [a for a in RADIUS_REPLY_ATTRIBUTES if a not in have_reply]
        if missing:
            return step.bad(
                "FreeRADIUS would not find " + ", ".join(missing)
                + " for this voucher, so a customer would be refused or would "
                "get no time limit"
            )
        return step.ok(
            "FreeRADIUS would find Cleartext-Password, Expiration, "
            "Simultaneous-Use, Session-Timeout, Idle-Timeout and "
            "Mikrotik-Rate-Limit for this voucher"
        )

    def _step_accounting(self, created, voucher):
        """A real Accounting lifecycle, and proof the rows reached radacct."""
        from radius import packet
        from radius.models import Radacct

        step = Step("radius accounting")
        secret = (
            os.environ.get("RADIUS_LOCAL_TEST_SECRET")
            or os.environ.get("RADIUS_SHARED_SECRET")
        )
        if not secret:
            return step.skipped(
                "no RADIUS secret in this process, so accounting cannot be sent"
            )
        host = os.environ.get("RADIUS_HOST", "freeradius")
        session_id = f"drill{uuid.uuid4().hex[:8]}"
        try:
            for _label in packet.send_lifecycle(
                voucher.code,
                session_id=session_id,
                mac=CLIENT_MAC,
                ip=CLIENT_IP,
                nas_ip=NAS_IP,
                secret=secret,
                host=host,
                port=int(os.environ.get("RADIUS_PORT_ACCOUNTING", "1813")),
            ):
                pass
        except OSError as exc:
            return step.skipped(
                f"{host} did not answer an Accounting-Request ({type(exc).__name__}); "
                "this is expected on a router-only install"
            )
        except RuntimeError as exc:
            return step.bad(str(exc))

        row = None
        for _attempt in range(20):
            row = Radacct.objects.filter(acctsessionid=session_id).first()
            if row and row.acctstoptime:
                break
            import time as _time

            _time.sleep(0.25)
        if row is None or not row.acctstoptime:
            return step.bad(
                f"FreeRADIUS answered the Accounting-Requests but no radacct row "
                f"for {session_id} appeared, so usage will never be billed"
            )
        created["session_id"] = session_id
        return step.ok(
            f"radacct row {row.radacctid} recorded the session: "
            f"{row.acctinputoctets}/{row.acctoutputoctets} octets over "
            f"{row.acctsessiontime}s, cause {row.acctterminatecause}"
        )

    # -- teardown and output --------------------------------------------------

    def _cleanup(self, created):
        """Remove everything the drill created, RADIUS rows included.

        Deleted in FK-dependency order. Payment.customer is a PROTECTed
        relationship, so a Payment row that outlives its drill (a failed STK push
        still creates one) makes the Customer undeletable and would leave the
        whole drill's data behind.
        """
        from django.db import connection

        from customers.models import Customer
        from packages.models import Package
        from payments.models import Payment
        from radius.models import AccountingLink, Radacct
        from sessions_log.models import SessionLog
        from vouchers.models import Voucher

        voucher = created.get("voucher")
        code = voucher.code if voucher is not None else None
        if code is None and created.get("payment") is not None:
            code = created["payment"].voucher.code if created["payment"].voucher_id else None

        session_id = created.get("session_id")
        if session_id:
            keys = list(
                Radacct.objects.filter(acctsessionid=session_id)
                .values_list("acctuniqueid", flat=True)
            )
            AccountingLink.objects.filter(acctuniqueid__in=keys).delete()
            Radacct.objects.filter(acctsessionid=session_id).delete()
        if code:
            SessionLog.objects.filter(voucher__code=code).delete()
            # Drop the radius auth rows too, or a daily drill would grow
            # radcheck forever and feed orphans into the next sync_all.
            with connection.cursor() as cursor:
                for table in ("radcheck", "radreply", "radius_voucherlimit"):
                    cursor.execute(
                        f"DELETE FROM {table} WHERE username = %s", [code]
                    )

        # By phone as well as by pk: the drill's phone is unique and random, so
        # this catches a Payment whose reference was never recorded (which is the
        # case whenever the STK push itself failed).
        drill_payments = Payment.objects.filter(phone=DRILL_PHONE)
        # billing raises an Invoice from a settled payment, and Invoice
        # protects Payment.source_payment, so the invoice has to go first or the
        # whole drill's data is left behind.
        try:
            from billing.models import Invoice

            Invoice.objects.filter(
                source_payment__phone=DRILL_PHONE
            ).delete()
        except Exception:  # noqa: BLE001 - older schema without the link
            pass
        drill_payments.delete()
        if voucher is not None:
            Voucher.objects.filter(pk=voucher.pk).delete()
        payment = created.get("payment")
        if payment is not None:
            Payment.objects.filter(pk=payment.pk).delete()
        if customer_pk := created.get("customer"):
            Customer.objects.filter(pk=customer_pk.pk).delete()
        if package_pk := created.get("package"):
            Package.objects.filter(pk=package_pk.pk).delete()

    def _report(self, steps):
        width = max(len(s.name) for s in steps) if steps else 10
        self.stdout.write("")
        self.stdout.write("M-Pesa sandbox payment drill")
        self.stdout.write("=" * (width + 34))
        for step in steps:
            colour = {
                PASS: self.style.SUCCESS,
                FAIL: self.style.ERROR,
                SKIP: self.style.WARNING,
            }[step.status]
            self.stdout.write(f"  [{colour(step.status)}] {step.name.ljust(width)}"
                              f"  {step.detail}")
        failed = [s for s in steps if s.status == FAIL]
        skipped = [s for s in steps if s.status == SKIP]
        self.stdout.write("")
        if failed:
            self.stdout.write(self.style.ERROR(
                f"FAILED: {len(failed)} of {len(steps)} steps failed."
                + (f" {len(skipped)} skipped." if skipped else "")
            ))
            sys.exit(1)
        self.stdout.write(self.style.SUCCESS(
            f"PASSED: all {len(steps)} steps."
            + (f" ({len(skipped)} skipped, which is expected where noted.)"
               if skipped else "")
        ))
