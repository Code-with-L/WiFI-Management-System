"""The manual-review admin action: note required, audit trail written."""

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse

from jobs.tests.helpers import clear_cache, make_payment

User = get_user_model()


class ResolveActionTests(TestCase):
    def setUp(self):
        clear_cache()
        self.staff = User.objects.create_superuser(
            "staff", "staff@example.com", "Str0ngPassw0rd!xyz",
        )
        self.staff.is_staff = True
        self.staff.save()
        self.client.force_login(self.staff)
        self.list_url = reverse("admin:payments_payment_changelist")

    def _run(self, payment, note):
        return self.client.post(
            self.list_url,
            {
                "action": "resolve_manual_review",
                "_selected_action": [str(payment.pk)],
                "resolution_note": note,
            },
            follow=True,
        )

    def test_resolves_and_records_who_when_and_why(self):
        payment = make_payment(needs_manual_review=True)
        self._run(payment, "Checked with Safaricom, receipt matches.")
        payment.refresh_from_db()
        self.assertFalse(payment.needs_manual_review)
        self.assertEqual(payment.resolution_note, "Checked with Safaricom, receipt matches.")
        self.assertEqual(payment.resolved_by, self.staff)
        self.assertIsNotNone(payment.resolved_at)

    def test_writes_an_audit_log_entry_containing_the_note(self):
        payment = make_payment(needs_manual_review=True)
        self._run(payment, "Confirmed in the Daraja log.")
        entry = LogEntry.objects.filter(
            content_type=ContentType.objects.get_for_model(type(payment)),
            object_id=str(payment.pk),
        ).latest("id")
        self.assertEqual(entry.user_id, self.staff.pk)
        self.assertEqual(entry.action_flag, CHANGE)
        self.assertIn("Confirmed in the Daraja log.", entry.change_message)

    def test_refuses_without_a_note_and_changes_nothing(self):
        payment = make_payment(needs_manual_review=True)
        self._run(payment, "   ")
        payment.refresh_from_db()
        self.assertTrue(payment.needs_manual_review)
        self.assertIsNone(payment.resolved_at)
        self.assertEqual(
            LogEntry.objects.filter(object_id=str(payment.pk)).count(), 0,
        )

    def test_never_changes_the_amount_or_receipt(self):
        from decimal import Decimal

        payment = make_payment(
            needs_manual_review=True, amount=Decimal("20.00"), mpesa_receipt="QJG1234567",
        )
        before = (payment.amount, payment.mpesa_receipt, payment.status)
        self._run(payment, "Reviewed.")
        payment.refresh_from_db()
        self.assertEqual(
            (payment.amount, payment.mpesa_receipt, payment.status), before,
        )

    def test_skips_payments_that_are_not_awaiting_review(self):
        payment = make_payment(needs_manual_review=False)
        self._run(payment, "Reviewed.")
        payment.refresh_from_db()
        self.assertIsNone(payment.resolved_at)
        self.assertEqual(payment.resolution_note, "")

    def test_is_idempotent(self):
        payment = make_payment(needs_manual_review=True)
        self._run(payment, "First pass.")
        first = payment.__class__.objects.get(pk=payment.pk).resolved_at
        self._run(payment, "Second pass.")
        self.assertEqual(
            payment.__class__.objects.get(pk=payment.pk).resolved_at, first,
            "a payment no longer awaiting review must not be re-resolved",
        )

    def test_action_is_available_on_the_changelist(self):
        # The action bar only renders when there is at least one row.
        make_payment(needs_manual_review=True)
        response = self.client.get(self.list_url)
        self.assertContains(response, "resolve_manual_review")

    def test_change_form_stays_read_only(self):
        """Resolving must not open the door to editing the ledger."""
        payment = make_payment(needs_manual_review=True)
        url = reverse("admin:payments_payment_change", args=[payment.pk])
        # The change form renders as a view, because the model is read-only.
        self.assertEqual(self.client.get(url).status_code, 200)
        # And a POST to it changes nothing.
        response = self.client.post(url, {"amount": "1.00", "status": "success"})
        self.assertIn(response.status_code, (403, 302))
        payment.refresh_from_db()
        self.assertEqual(payment.needs_manual_review, True)
        self.assertEqual(str(payment.amount), "20.00")

    def test_non_staff_cannot_see_the_action(self):
        self.client.logout()
        outsider = User.objects.create_user("outsider", "out@example.com", "Str0ngPassw0rd!xyz")
        self.client.force_login(outsider)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, 302)
