"""M-Pesa receipts: one per successful payment, created without touching payments."""

from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from payments.models import Payment

from billing import services
from billing.models import Invoice, InvoiceItem

from .helpers import make_package, make_payment


class AutoInvoiceTests(TestCase):
    """The hook listens to Payment; the payment code knows nothing about billing."""

    def test_a_successful_payment_raises_a_paid_receipt(self):
        payment = make_payment(amount="75.00", mpesa_receipt="QJG1234567")
        with self.captureOnCommitCallbacks(execute=True):
            payment.status = Payment.Status.SUCCESS
            payment.amount = "75.00"
            payment.mpesa_receipt = "QJG1234567"
            payment.save()

        invoice = Invoice.objects.get(source_payment=payment)
        self.assertEqual(invoice.status, Invoice.Status.PAID)
        self.assertEqual(invoice.payment_method, Invoice.PaymentMethod.MPESA)
        self.assertEqual(invoice.mpesa_receipt, "QJG1234567")
        self.assertEqual(invoice.total, invoice.computed_total())
        item = invoice.items.get()
        self.assertEqual(item.package, payment.package)
        self.assertEqual(item.unit_price, Decimal(payment.amount))
        self.assertEqual(item.description, payment.package.name)

    def test_the_receipt_is_created_once_per_payment(self):
        payment = make_payment()
        with self.captureOnCommitCallbacks(execute=True):
            payment.status = Payment.Status.SUCCESS
            payment.save()
        self.assertEqual(Invoice.objects.filter(source_payment=payment).count(), 1)

        # A second save of the same successful payment, as a duplicate callback
        # would produce.
        with self.captureOnCommitCallbacks(execute=True):
            payment.save()
        payment.refresh_from_db()
        self.assertEqual(Invoice.objects.filter(source_payment=payment).count(), 1)

    def test_saving_as_success_twice_never_makes_two_receipts(self):
        """Once one exists, repeated calls are a no-op rather than a duplicate."""
        payment = make_payment()
        Payment.objects.filter(pk=payment.pk).update(status=Payment.Status.SUCCESS)
        first, created_first = services.invoice_for_payment(
            Payment.objects.get(pk=payment.pk))
        self.assertTrue(created_first)
        for _ in range(3):
            again, created_again = services.invoice_for_payment(
                Payment.objects.get(pk=payment.pk))
            self.assertFalse(created_again)
            self.assertEqual(again.pk, first.pk)
        self.assertEqual(Invoice.objects.filter(source_payment=payment).count(), 1)

    def test_pending_payments_do_not_raise_anything(self):
        payment = make_payment(status=Payment.Status.PENDING)
        with self.captureOnCommitCallbacks(execute=True):
            payment.save()
        self.assertFalse(Invoice.objects.filter(source_payment=payment).exists())
        self.assertEqual(Invoice.objects.count(), 0)

    def test_failed_payments_do_not_raise_anything(self):
        for status in (Payment.Status.FAILED, Payment.Status.CANCELLED):
            payment = make_payment(status=Payment.Status.PENDING)
            # Set it on the instance as well: a queryset .update() bypasses the
            # save that fires the receiver, so the in-memory copy would still say
            # SUCCESS and the test would prove nothing.
            payment.status = status
            with self.captureOnCommitCallbacks(execute=True):
                payment.save()
        self.assertEqual(Invoice.objects.count(), 0)

    def test_the_service_refuses_a_non_successful_payment(self):
        payment = make_payment(status=Payment.Status.PENDING)
        invoice, created = services.invoice_for_payment(payment)
        self.assertIsNone(invoice)
        self.assertFalse(created)

    def test_the_receipt_keeps_the_charged_amount_not_the_list_price(self):
        """If the package price changes later the receipt must not follow it."""
        package = make_package(price="50.00")
        payment = make_payment(package=package, amount="40.00")  # discounted at checkout
        Payment.objects.filter(pk=payment.pk).update(status=Payment.Status.SUCCESS)
        invoice, _created = services.invoice_for_payment(Payment.objects.get(pk=payment.pk))
        self.assertEqual(invoice.items.get().unit_price, payment.amount)
        self.assertEqual(invoice.total, payment.amount)

        package.price = "99.00"
        package.save()
        invoice.refresh_from_db()
        self.assertEqual(invoice.items.get().unit_price, payment.amount)


class BackfillTests(TestCase):
    def setUp(self):
        self.paid = make_payment()
        Payment.objects.filter(pk=self.paid.pk).update(status=Payment.Status.SUCCESS)

    def test_backfill_creates_the_missing_receipt(self):
        out = StringIO()
        call_command("backfill_invoices", stdout=out)
        self.assertEqual(Invoice.objects.filter(source_payment=self.paid).count(), 1)
        self.assertIn("created=1", out.getvalue())

    def test_backfill_is_idempotent(self):
        call_command("backfill_invoices", stdout=StringIO())
        call_command("backfill_invoices", stdout=StringIO())
        self.assertEqual(Invoice.objects.filter(source_payment=self.paid).count(), 1)
        self.assertEqual(Invoice.objects.count(), 1)

    def test_backfill_skips_payments_that_already_have_one(self):
        call_command("backfill_invoices", stdout=StringIO())
        out = StringIO()
        call_command("backfill_invoices", stdout=out)
        self.assertIn("created=0", out.getvalue())

    def test_backfill_ignores_unsuccessful_payments(self):
        pending = make_payment(status=Payment.Status.PENDING)
        failed = make_payment(status=Payment.Status.FAILED)
        call_command("backfill_invoices", stdout=StringIO())
        self.assertFalse(Invoice.objects.filter(source_payment__in=[pending, failed]).exists())

    def test_dry_run_writes_nothing(self):
        out = StringIO()
        call_command("backfill_invoices", "--dry-run", stdout=out)
        self.assertIn("1 successful payment", out.getvalue())
        self.assertEqual(Invoice.objects.count(), 0)

    def test_a_receipt_can_be_raised_by_hand_for_an_old_payment(self):
        invoice, created = services.invoice_for_payment(Payment.objects.get(pk=self.paid.pk))
        self.assertTrue(created)
        self.assertEqual(invoice.status, Invoice.Status.PAID)
        self.assertEqual(invoice.source, "mpesa")


class PaymentIndependenceTests(TestCase):
    def test_the_payment_app_does_not_import_billing(self):
        """The hook lives in billing precisely so payments stays unaware of it."""
        import pathlib

        payments_dir = pathlib.Path("payments")
        offenders = [
            path.name
            for path in payments_dir.glob("*.py")
            if "billing" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(offenders, [],
                         "payments must not reference billing; the hook is a receiver")

    def test_receipt_lines_reference_the_package_not_a_product(self):
        package = make_package(price="50.00")
        payment = make_payment(package=package)
        Payment.objects.filter(pk=payment.pk).update(status=Payment.Status.SUCCESS)
        invoice, _created = services.invoice_for_payment(Payment.objects.get(pk=payment.pk))
        item = InvoiceItem.objects.get(invoice=invoice)
        self.assertIsNone(item.product)
        self.assertEqual(item.package, package)