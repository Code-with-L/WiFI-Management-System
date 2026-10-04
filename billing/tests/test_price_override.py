"""A cashier may charge something other than the list price; that must be recorded.

Nothing else in the ledger shows it: once issued, a line only carries what was
charged, so a discounted invoice is otherwise indistinguishable from a full-price
one. Issuing deliberately keeps the price typed on the line (see services._snapshot)
which is what makes a per-sale price possible, so it has to be logged here.
"""

from decimal import Decimal

from django.test import TestCase

from billing import services
from billing.models import AuditLog
from billing.tests.helpers import make_package, make_product, make_staff

from .test_invoices import draft_with, issued_invoice


class PriceOverrideAuditTests(TestCase):
    def setUp(self):
        self.cashier = make_staff(superuser=True)
        self.router = make_product(name="Router", price="8000.00")

    def overrides(self, invoice):
        return list(AuditLog.objects.filter(
            object_id=str(invoice.pk),
            action=AuditLog.Action.INVOICE_PRICE_OVERRIDE))

    def test_a_discounted_line_is_recorded(self):
        invoice = issued_invoice(self.router, qty=2, price="7500.00",
                                 actor=self.cashier)
        entries = self.overrides(invoice)
        self.assertEqual(len(entries), 1)
        changes = entries[0].changes
        self.assertEqual(changes["unit_price"],
                         {"from": "8000.00", "to": "7500.00"})
        self.assertEqual(Decimal(changes["difference_per_unit"]), Decimal("-500.00"))
        self.assertEqual(changes["quantity"], 2)
        self.assertEqual(Decimal(changes["line_total_difference"]),
                         Decimal("-1000.00"))
        self.assertEqual(changes["description"], "Router")

    def test_the_entry_names_the_cashier_and_the_invoice(self):
        invoice = issued_invoice(self.router, qty=1, price="1.00",
                                 actor=self.cashier)
        entry = self.overrides(invoice)[0]
        self.assertEqual(entry.actor, self.cashier)
        self.assertEqual(entry.object_type, "invoice")
        self.assertEqual(entry.object_id, str(invoice.pk))
        self.assertIn(invoice.number, entry.message)
        self.assertIn("8000.00", entry.message)

    def test_a_line_at_the_list_price_is_not_recorded(self):
        invoice = issued_invoice(self.router, qty=1, actor=self.cashier)
        self.assertEqual(self.overrides(invoice), [])

    def test_a_charge_above_the_list_price_is_also_recorded(self):
        """Overcharging is just as worth an audit entry as a discount."""
        invoice = issued_invoice(self.router, qty=1, price="9000.00",
                                 actor=self.cashier)
        entry = self.overrides(invoice)[0]
        self.assertEqual(entry.changes["unit_price"],
                         {"from": "8000.00", "to": "9000.00"})
        self.assertEqual(Decimal(entry.changes["difference_per_unit"]),
                         Decimal("1000.00"))

    def test_each_overridden_line_gets_its_own_entry(self):
        cable = make_product(name="Cable", price="500.00")
        invoice = services.create_invoice(actor=self.cashier)
        services.set_lines(invoice, [
            {"product": self.router, "qty": 1, "unit_price": Decimal("7000.00")},
            {"product": cable, "qty": 1, "unit_price": Decimal("500.00")},
            {"product": cable, "qty": 2, "unit_price": Decimal("450.00")},
        ])
        invoice = services.issue_invoice(invoice, actor=self.cashier)
        descriptions = sorted(e.changes["description"] for e in self.overrides(invoice))
        self.assertEqual(descriptions, ["Cable", "Router"])

    def test_a_free_text_line_has_no_list_price_to_compare(self):
        invoice = services.create_invoice(actor=self.cashier)
        services.set_lines(invoice, [
            {"description": "Goodwill", "qty": 1, "unit_price": Decimal("100.00")},
        ])
        invoice = services.issue_invoice(invoice, actor=self.cashier)
        self.assertEqual(self.overrides(invoice), [])

    def test_a_package_line_is_compared_against_the_package_price(self):
        package = make_package(price="50.00")
        invoice = services.create_invoice(actor=self.cashier)
        services.set_lines(invoice, [
            {"package": package, "qty": 1, "unit_price": Decimal("40.00")},
        ])
        invoice = services.issue_invoice(invoice, actor=self.cashier)
        entry = self.overrides(invoice)[0]
        self.assertEqual(entry.changes["unit_price"],
                         {"from": "50.00", "to": "40.00"})

    def test_no_entry_is_written_while_the_invoice_is_still_a_draft(self):
        draft_with(self.router, qty=1, price="100.00", actor=self.cashier)
        self.assertEqual(
            AuditLog.objects.filter(
                action=AuditLog.Action.INVOICE_PRICE_OVERRIDE).count(), 0)

    def test_the_override_is_recorded_before_it_can_be_issued_twice(self):
        """Once issued, editing is refused, so the entry is the only record."""
        invoice = issued_invoice(self.router, qty=1, price="7000.00",
                                 actor=self.cashier)
        with self.assertRaises(services.InvalidTransition):
            services.set_lines(invoice, [{"product": self.router, "qty": 1,
                                           "unit_price": Decimal("1.00")}])
        self.assertEqual(len(self.overrides(invoice)), 1)

    def test_the_later_product_price_change_does_not_add_an_entry(self):
        """The comparison is against the price at issue time, not afterwards."""
        invoice = issued_invoice(self.router, qty=1, price="8000.00",
                                 actor=self.cashier)
        self.assertEqual(self.overrides(invoice), [])
        self.router.unit_price = Decimal("9999.00")
        self.router.save()
        self.assertEqual(self.overrides(invoice), [])

    def test_voiding_keeps_the_override_on_record(self):
        invoice = issued_invoice(self.router, qty=1, price="7000.00",
                                 actor=self.cashier)
        services.void_invoice(invoice, reason="Customer cancelled", actor=self.cashier)
        self.assertEqual(len(self.overrides(invoice)), 1,
                         "the discount history must survive the void")