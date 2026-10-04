"""Invoice lifecycle: draft -> issued -> paid, and the rules that protect history."""

from decimal import Decimal

from django.test import TestCase

from billing import services
from billing.money import line_total, money
from billing.models import Invoice

from .helpers import at_nairobi, make_customer, make_product, make_staff


def draft_with(product=None, qty=1, price=None, actor=None, **line_extra):
    """A fresh draft invoice.

    Every operation returns a re-read invoice, so callers must use the return
    value. Passing a stale object into a state-dependent call raises
    InvalidTransition and looks like a bug in the service rather than in the test.
    """
    product = product or make_product(price="100.00")
    line = {"product": product, "qty": qty}
    if price is not None:
        line["unit_price"] = Decimal(price)
    line.update(line_extra)
    return services.create_invoice(actor=actor, lines=[line])


def issued_invoice(product=None, qty=1, price=None, actor=None, **line_extra):
    """A freshly issued invoice."""
    return services.issue_invoice(
        draft_with(product, qty, price, actor=actor, **line_extra), actor=actor)


def paid_invoice(product=None, qty=1, price=None, actor=None):
    return services.mark_paid(issued_invoice(product, qty, price, actor=actor), actor=actor)


class MoneyTests(TestCase):
    def test_rounds_half_up(self):
        # The documented rule. The database would not normally hand us a third
        # decimal, but a discounted line can arrive from an import.
        self.assertEqual(money("1.005"), Decimal("1.01"))
        self.assertEqual(money("1.004"), Decimal("1.00"))
        self.assertEqual(money("2.675"), Decimal("2.68"))

    def test_line_total_multiplies_then_rounds_once(self):
        self.assertEqual(line_total(3, "33.33"), Decimal("99.99"))
        self.assertEqual(line_total(1, "0.01"), Decimal("0.01"))

    def test_result_is_always_two_places(self):
        self.assertEqual(money("7").as_tuple().exponent, -2)


class TotalsTests(TestCase):
    def test_total_is_the_sum_of_the_lines(self):
        invoice = services.create_invoice(lines=[
            {"product": make_product(price="100.00"), "qty": 2},
            {"product": make_product(price="37.50"), "qty": 4},
        ])
        self.assertEqual(invoice.subtotal, Decimal("350.00"))
        self.assertEqual(invoice.total, Decimal("350.00"))
        self.assertEqual(invoice.computed_total(), invoice.total)

    def test_stored_total_matches_a_recomputation(self):
        invoice = issued_invoice(qty=3, price="12.34")
        self.assertEqual(invoice.total, invoice.computed_total())
        self.assertEqual(invoice.total, Decimal("37.02"))

    def test_the_printed_lines_add_up_to_the_printed_total(self):
        """The property that matters when someone counts cash against a receipt."""
        invoice = services.create_invoice(lines=[
            {"product": make_product(price="19.99"), "qty": 3},
            {"product": make_product(price="0.01"), "qty": 1},
            {"product": make_product(price="5.55"), "qty": 7},
        ])
        added_up = sum((item.line_total for item in invoice.items.all()), Decimal("0.00"))
        self.assertEqual(invoice.total, added_up)
        self.assertEqual(invoice.total, Decimal("98.83"))

    def test_a_free_text_line_needs_a_price(self):
        with self.assertRaises(services.BillingError):
            services.create_invoice(lines=[{"description": "Handyped", "qty": 1}])


class SnapshotTests(TestCase):
    """Later product edits must not rewrite an invoice."""

    def test_a_draft_keeps_the_price_that_was_quoted(self):
        """Issuing must not silently reprice a line the customer already saw."""
        product = make_product(name="Router", price="100.00")
        invoice = draft_with(product)
        self.assertEqual(invoice.total, Decimal("100.00"))

        product.unit_price = Decimal("250.00")
        product.name = "Router (new price)"
        product.save()

        issued = services.issue_invoice(invoice)
        item = issued.items.get()
        self.assertEqual(item.unit_price, Decimal("100.00"))
        self.assertEqual(item.description, "Router")
        self.assertEqual(issued.total, Decimal("100.00"))

    def test_a_blank_description_is_filled_in_when_issued(self):
        product = make_product(name="Cable", price="75.00")
        invoice = services.create_invoice()
        invoice.items.create(product=product, description="", qty=2, unit_price="75.00")
        issued = services.issue_invoice(invoice)
        self.assertEqual(issued.items.get().description, "Cable")

    def test_edits_after_issue_do_not_touch_the_invoice(self):
        product = make_product(name="Router", price="100.00")
        issued = issued_invoice(product)
        number, total = issued.number, issued.total

        product.unit_price = Decimal("999.00")
        product.name = "Renamed"
        product.save()

        with self.assertRaises(services.InvalidTransition):
            services.set_lines(issued, [{"product": product, "qty": 1}])

        issued.refresh_from_db()
        self.assertEqual(issued.total, total)
        self.assertEqual(issued.number, number)
        self.assertEqual(issued.items.get().unit_price, Decimal("100.00"))
        self.assertEqual(issued.items.get().description, "Router")

    def test_a_paid_invoice_keeps_its_lines_after_the_product_changes(self):
        product = make_product(name="Router", price="100.00")
        paid = paid_invoice(product)
        product.unit_price = Decimal("5.00")
        product.save()
        paid.refresh_from_db()
        self.assertEqual(paid.items.get().unit_price, Decimal("100.00"))
        self.assertEqual(paid.items.get().description, "Router")

    def test_a_deactivated_product_leaves_old_invoices_alone(self):
        product = make_product(name="Router", price="100.00")
        issued = issued_invoice(product)
        services.deactivate_product(product)
        issued.refresh_from_db()
        self.assertEqual(issued.items.get().unit_price, Decimal("100.00"))


class TransitionTests(TestCase):
    def setUp(self):
        self.staff = make_staff(superuser=True)
        self.product = make_product(price="100.00")

    def test_happy_path(self):
        invoice = draft_with(self.product)
        self.assertEqual(invoice.status, Invoice.Status.DRAFT)
        self.assertTrue(invoice.is_editable)

        invoice = services.issue_invoice(invoice, actor=self.staff)
        self.assertEqual(invoice.status, Invoice.Status.ISSUED)
        self.assertIsNotNone(invoice.issued_at)
        self.assertFalse(invoice.is_editable)

        invoice = services.mark_paid(invoice, actor=self.staff, payment_method="cash")
        self.assertEqual(invoice.status, Invoice.Status.PAID)
        self.assertIsNotNone(invoice.paid_at)

    def test_an_empty_draft_cannot_be_issued(self):
        with self.assertRaises(services.BillingError):
            services.issue_invoice(services.create_invoice())

    def test_an_issued_invoice_cannot_be_issued_twice(self):
        issued = issued_invoice(self.product)
        with self.assertRaises(services.InvalidTransition):
            services.issue_invoice(issued)

    def test_a_draft_cannot_be_marked_paid(self):
        with self.assertRaises(services.InvalidTransition):
            services.mark_paid(draft_with(self.product))

    def test_a_void_invoice_cannot_be_paid(self):
        voided = services.void_invoice(issued_invoice(self.product), reason="Returned")
        with self.assertRaises(services.InvalidTransition):
            services.mark_paid(voided)

    def test_a_paid_invoice_can_be_voided_but_only_once(self):
        paid = paid_invoice(self.product)
        voided = services.void_invoice(paid, reason="Refunded")
        self.assertEqual(voided.status, Invoice.Status.VOID)
        # A repeated submit must be refused, not applied twice.
        with self.assertRaises(services.InvalidTransition):
            services.void_invoice(voided, reason="Refunded again")

    def test_void_is_refused_even_from_a_stale_copy(self):
        """The status is re-checked under the row lock, not trusted from the caller."""
        paid = paid_invoice(self.product)
        services.void_invoice(paid, reason="Refunded")
        # `paid` still says PAID in memory; the service must not believe it.
        with self.assertRaises(services.InvalidTransition):
            services.void_invoice(paid, reason="Refunded again")

    def test_issue_is_refused_even_from_a_stale_copy(self):
        draft = draft_with(self.product)
        services.issue_invoice(draft)
        with self.assertRaises(services.InvalidTransition):
            services.issue_invoice(draft)

    def test_a_draft_cannot_be_voided(self):
        with self.assertRaises(services.InvalidTransition):
            services.void_invoice(draft_with(self.product), reason="Changed my mind")

    def test_void_requires_a_reason(self):
        issued = issued_invoice(self.product)
        for blank in ("", "   ", None):
            with self.assertRaises(services.BillingError):
                services.void_invoice(issued, reason=blank)
        issued.refresh_from_db()
        self.assertEqual(issued.status, Invoice.Status.ISSUED)

    def test_void_records_who_when_and_why(self):
        when = at_nairobi(2026, 6, 1, 10, 30)
        voided = services.void_invoice(
            issued_invoice(self.product), reason="Wrong item", actor=self.staff, now=when)
        self.assertEqual(voided.status, Invoice.Status.VOID)
        self.assertEqual(voided.void_reason, "Wrong item")
        self.assertEqual(voided.voided_by, self.staff)
        self.assertEqual(voided.voided_at, when)


class DeletionTests(TestCase):
    """Money records are never silently deleted."""

    def setUp(self):
        self.product = make_product(price="100.00")

    def test_a_draft_is_hard_deleted(self):
        invoice = draft_with(self.product)
        number = invoice.number
        services.delete_draft(invoice)
        self.assertFalse(Invoice.objects.filter(number=number).exists())

    def test_an_issued_invoice_cannot_be_deleted(self):
        issued = issued_invoice(self.product)
        with self.assertRaises(services.InvalidTransition):
            services.delete_draft(issued)
        self.assertTrue(Invoice.objects.filter(pk=issued.pk).exists())

    def test_a_paid_invoice_cannot_be_deleted(self):
        paid = paid_invoice(self.product)
        with self.assertRaises(services.InvalidTransition):
            services.delete_draft(paid)
        self.assertTrue(Invoice.objects.filter(pk=paid.pk).exists())

    def test_a_void_invoice_cannot_be_deleted_either(self):
        voided = services.void_invoice(issued_invoice(self.product), reason="Duplicate")
        with self.assertRaises(services.InvalidTransition):
            services.delete_draft(voided)
        self.assertTrue(Invoice.objects.filter(pk=voided.pk).exists())


class CustomerTests(TestCase):
    def test_a_walk_in_needs_no_customer_record(self):
        invoice = services.create_invoice(
            customer_name="Walk-in", customer_phone="0700 000 000",
            lines=[{"product": make_product(), "qty": 1}])
        self.assertIsNone(invoice.customer)
        self.assertEqual(invoice.customer_name, "Walk-in")

    def test_a_linked_customer_fills_the_snapshot_fields(self):
        customer = make_customer()
        invoice = services.create_invoice(
            customer=customer, lines=[{"product": make_product(), "qty": 1}])
        self.assertEqual(invoice.customer, customer)
        self.assertEqual(invoice.customer_phone, customer.phone)


class DefaultsTests(TestCase):
    def test_a_new_invoice_starts_as_an_unpaid_cash_draft(self):
        invoice = services.create_invoice()
        self.assertEqual(invoice.status, Invoice.Status.DRAFT)
        self.assertEqual(invoice.payment_method, Invoice.PaymentMethod.CASH)
        self.assertEqual(invoice.subtotal, Decimal("0.00"))
        self.assertFalse(invoice.stock_applied)
        self.assertIsNone(invoice.issued_at)
        self.assertTrue(invoice.number.startswith("INV-"))

    def test_is_sale_excludes_drafts_and_voids(self):
        product = make_product(price="100.00")
        self.assertFalse(draft_with(product).is_sale)
        self.assertTrue(issued_invoice(product).is_sale)
        voided = services.void_invoice(issued_invoice(product), reason="x")
        self.assertFalse(voided.is_sale)

    def test_source_is_counter_until_a_payment_is_linked(self):
        invoice = draft_with(make_product())
        self.assertEqual(invoice.source, "counter")
        self.assertIsNone(invoice.source_payment_id)

    def test_number_is_assigned_at_creation_not_at_issue(self):
        first = draft_with(make_product())
        second = draft_with(make_product())
        self.assertLess(first.number, second.number)
        issued = issued_invoice(make_product())
        self.assertTrue(issued.number.startswith("INV-"))