"""Raise paid receipts for M-Pesa payments that never got one.

The live hook in billing.signals creates an invoice the moment a payment reaches
SUCCESS. This command exists for the two cases that hook cannot cover:

* payments that succeeded before the billing app existed;
* a payment whose receipt failed to raise at the time (the hook logs and gives up
  rather than undoing a paid payment).

It is idempotent, so it is safe to run as often as you like:

    python manage.py backfill_invoices --dry-run
    python manage.py backfill_invoices
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from billing import services
from billing.models import Invoice
from payments.models import Payment


class Command(BaseCommand):
    help = ("Create the missing paid invoice for every successful M-Pesa payment. "
            "Safe to re-run; existing invoices are left alone.")

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Report what would be created without writing anything.")

    def handle(self, *args, **options):
        pending = Payment.objects.filter(
            status=Payment.Status.SUCCESS, invoice__isnull=True).order_by("pk")
        candidates = pending.count()
        if options["dry_run"]:
            self.stdout.write(f"{candidates} successful payment(s) have no invoice.")
            return

        created, skipped, failed = 0, 0, 0
        for payment in pending.select_related("customer", "package").iterator():
            try:
                with transaction.atomic():
                    _invoice, was_created = services.invoice_for_payment(payment)
            except services.BillingError:
                # Raced with another backfill run: someone else made it.
                skipped += 1
                continue
            except Exception:  # noqa: BLE001
                failed += 1
                self.stderr.write(f"  payment {payment.pk}: could not raise an invoice")
                continue
            if was_created:
                created += 1
            else:
                skipped += 1

        summary = (f"created={created} skipped={skipped} failed={failed} "
                   f"already_had_invoice={Invoice.objects.count()}")
        self.stdout.write(self.style.SUCCESS(summary))