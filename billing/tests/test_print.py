"""Printing: both layouts, the duplicate watermark, and the print log."""

from django.test import TestCase
from django.urls import reverse

from billing import permissions, services
from django.core.cache import cache
from core.models import BusinessProfile
from billing.models import AuditLog, PrintLog

from .helpers import make_product, make_staff
from .test_invoices import draft_with, issued_invoice


class PrintViewTests(TestCase):
    def setUp(self):
        self.cashier = make_staff(groups=[permissions.CASHIER_GROUP])
        self.client.force_login(self.cashier)
        self.product = make_product(name="Router", price="8000.00")
        self.invoice = issued_invoice(self.product, qty=2)

    def _print(self, **params):
        url = reverse("billing:invoice-print", args=[self.invoice.pk])
        return self.client.get(url, params)

    def test_a4_is_the_default_layout(self):
        response = self._print()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "INVOICE")
        self.assertContains(response, "210mm")
        self.assertContains(response, "Router")

    def test_the_thermal_layout_renders(self):
        response = self._print(layout="thermal")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "80mm")
        self.assertContains(response, "TOTAL")
        # Both layouts share one stylesheet; what differs is the sheet element.
        self.assertContains(response, 'class="sheet thermal"')
        self.assertNotContains(response, 'class="sheet a4"')

    def test_an_unknown_layout_falls_back_to_a4(self):
        self.assertContains(self._print(layout="hologram"), "210mm")

    def test_the_total_and_business_name_appear(self):
        response = self._print()
        self.assertContains(response, "16000.00")
        self.assertContains(response, "Wi-Fi Hotspot")

    def test_a_draft_can_be_printed(self):
        draft = draft_with(make_product(name="Cable", price="500.00"))
        url = reverse("billing:invoice-print", args=[draft.pk])
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_each_print_is_logged_with_who_and_when(self):
        self._print(layout="a4")
        self._print(layout="thermal")
        logs = PrintLog.objects.filter(invoice=self.invoice).order_by("id")
        self.assertEqual(logs.count(), 2)
        self.assertEqual([log.user for log in logs], [self.cashier, self.cashier])
        self.assertEqual(
            [log.layout for log in logs],
            [PrintLog.Layout.A4, PrintLog.Layout.THERMAL])
        for log in logs:
            self.assertFalse(log.is_duplicate)
            self.assertIsNotNone(log.printed_at)

    def test_a_reprint_carries_the_duplicate_watermark(self):
        response = self._print(layout="a4", duplicate="1")
        self.assertContains(response, "DUPLICATE")
        log = PrintLog.objects.latest("id")
        self.assertTrue(log.is_duplicate)

    def test_the_duplicate_watermark_is_absent_on_a_first_print(self):
        self.assertNotContains(self._print(), "DUPLICATE")

    def test_a_duplicate_thermal_receipt_is_watermarked_too(self):
        response = self._print(layout="thermal", duplicate="1")
        self.assertContains(response, "DUPLICATE")
        self.assertContains(response, "*** DUPLICATE ***")

    def test_reprinting_is_written_to_the_audit_log(self):
        self._print(duplicate="1")
        entry = AuditLog.objects.filter(
            action=AuditLog.Action.INVOICE_REPRINT).latest("id")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.actor, self.cashier)
        self.assertEqual(entry.object_id, str(self.invoice.pk))

    def test_a_void_invoice_is_always_watermarked(self):
        services.void_invoice(self.invoice, reason="Customer cancelled")
        self.assertContains(self._print(), "DUPLICATE")
        self.assertContains(self._print(), "VOID")

    def test_a_paid_invoice_is_not_marked_duplicate_by_default(self):
        paid = services.mark_paid(issued_invoice(make_product(price="100.00")))
        url = reverse("billing:invoice-print", args=[paid.pk])
        response = self.client.get(url)
        self.assertContains(response, "RECEIPT")
        self.assertFalse(
            PrintLog.objects.get(invoice=paid).is_duplicate)

    def test_printing_requires_the_sell_permission(self):
        self.client.logout()
        outsider = make_staff(groups=[])
        self.client.force_login(outsider)
        url = reverse("billing:invoice-print", args=[self.invoice.pk])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_the_print_page_carries_business_details_from_settings(self):
        """The environment still reaches the invoice when there is no profile row.

        Branding precedence is: BusinessProfile row, then environment, then a
        built-in default. Once the row exists (the setup wizard and the data
        migration both create it) the row wins, because it is what a shop owner
        edits in the admin. This test covers the second step of that chain, so it
        removes the row first; `test_the_profile_row_overrides_settings` in
        core/tests/test_branding.py covers the first.

        The cache is cleared on the way out because `get_profile()` caches a
        *miss* for 30 seconds. That is right in production, but the transaction
        rollback restores the row for the next test while the negative entry
        survives in the shared Redis, which would make this test's cleanup leak
        into whichever test runs next.
        """
        BusinessProfile.objects.all().delete()
        self.addCleanup(cache.clear)
        with self.settings(BILLING_BUSINESS_NAME="Kakamega Wifi Ltd",
                           BILLING_ADDRESS="Oginga Odinga Street",
                           BILLING_KRA_PIN="P051234567X"):
            response = self._print()
        self.assertContains(response, "Kakamega Wifi Ltd")
        self.assertContains(response, "Oginga Odinga Street")
        self.assertContains(response, "P051234567X")


class PrintLogAdminTests(TestCase):
    def test_the_print_log_cannot_be_deleted_from_the_admin(self):
        manager = make_staff(superuser=True)
        self.client.force_login(manager)
        invoice = issued_invoice(make_product(price="100.00"))
        url = reverse("billing:invoice-print", args=[invoice.pk])
        self.client.get(url)
        log = PrintLog.objects.get(invoice=invoice)

        # The change list offers no delete control for this model.
        changelist = self.client.get(reverse("admin:billing_printlog_changelist"))
        self.assertEqual(changelist.status_code, 200)
        self.assertNotContains(changelist, f'delete?_selected_action={log.pk}')


class LayoutConstantsTests(TestCase):
    def test_the_two_layouts_are_the_documented_pair(self):
        self.assertEqual(
            [value for value, _label in PrintLog.Layout.choices],
            ["a4", "thermal"])