from django.core.management.base import BaseCommand

from payments.services import reconcile_pending_payments


class Command(BaseCommand):
    help = (
        "Reconcile pending M-Pesa payments by querying Daraja for lost or "
        "missed STK push callbacks. Safe to run repeatedly (idempotent). "
        "Schedule it every 1-2 minutes from cron or a scheduler."
    )

    def handle(self, *args, **options):
        finalized = reconcile_pending_payments()
        self.stdout.write(
            self.style.SUCCESS(f"Reconciliation complete. Finalized {len(finalized)} payment(s).")
        )