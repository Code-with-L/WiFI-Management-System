"""Stock: blocked when short, decremented on issue, restored exactly once on void."""

from django.test import TestCase

from billing import services
from billing.models import AuditLog

from .helpers import make_product, make_staff
from .test_invoices import draft_with, issued_invoice, paid_invoice


class IssueStockTests(TestCase):
    def test_issuing_decrements_tracked_stock(self):
        product = make_product(price="100.00", track_stock=True, stock_qty=10)
        services.issue_invoice(draft_with(product, qty=3))
        product.refresh_from_db()
        self.assertEqual(product.stock_qty, 7)

    def test_issuing_leaves_untracked_products_alone(self):
        product = make_product(price="100.00", track_stock=False, stock_qty=None)
        services.issue_invoice(draft_with(product, qty=3))
        product.refresh_from_db()
        self.assertIsNone(product.stock_qty)

    def test_drafting_moves_nothing(self):
        product = make_product(price="100.00", track_stock=True, stock_qty=10)
        draft_with(product, qty=3)
        product.refresh_from_db()
        self.assertEqual(product.stock_qty, 10)

    def test_issuing_the_exact_remaining_units_is_allowed(self):
        product = make_product(price="100.00", track_stock=True, stock_qty=2)
        services.issue_invoice(draft_with(product, qty=2))
        product.refresh_from_db()
        self.assertEqual(product.stock_qty, 0)

    def test_stock_applied_flag_is_set_only_when_something_moved(self):
        tracked = make_product(price="100.00", track_stock=True, stock_qty=5)
        untracked = make_product(price="100.00", track_stock=False)
        self.assertTrue(issued_invoice(tracked).stock_applied)
        self.assertFalse(issued_invoice(untracked).stock_applied)


class InsufficientStockTests(TestCase):
    def test_issuing_more_than_on_hand_is_blocked(self):
        product = make_product(price="100.00", track_stock=True, stock_qty=2)
        invoice = draft_with(product, qty=3)
        with self.assertRaises(services.InsufficientStock):
            services.issue_invoice(invoice)
        invoice.refresh_from_db()
        product.refresh_from_db()
        self.assertEqual(invoice.status, "draft", "a blocked issue must leave the draft alone")
        self.assertEqual(product.stock_qty, 2, "stock must not move on a blocked issue")

    def test_the_error_names_the_product_and_the_shortfall(self):
        product = make_product(name="Router", price="100.00", track_stock=True, stock_qty=1)
        with self.assertRaises(services.InsufficientStock) as caught:
            services.issue_invoice(draft_with(product, qty=5))
        self.assertEqual(caught.exception.shortages, [("Router", 5, 1)])
        self.assertIn("Router", str(caught.exception))

    def test_a_zero_stock_product_cannot_be_sold(self):
        product = make_product(price="100.00", track_stock=True, stock_qty=0)
        with self.assertRaises(services.InsufficientStock):
            services.issue_invoice(draft_with(product, qty=1))

    def test_untracked_products_are_never_blocked(self):
        product = make_product(price="100.00", track_stock=False, stock_qty=0)
        services.issue_invoice(draft_with(product, qty=999))

    def test_two_drafts_against_the_same_stock_cannot_both_pass(self):
        """Checking at issue time, not at draft time, is what makes this safe."""
        product = make_product(price="100.00", track_stock=True, stock_qty=3)
        first = draft_with(product, qty=2)
        second = draft_with(product, qty=2)
        services.issue_invoice(first)
        with self.assertRaises(services.InsufficientStock):
            services.issue_invoice(second)
        product.refresh_from_db()
        self.assertEqual(product.stock_qty, 1)


class VoidStockTests(TestCase):
    def test_voiding_returns_the_units(self):
        product = make_product(price="100.00", track_stock=True, stock_qty=10)
        invoice = issued_invoice(product, qty=4)
        product.refresh_from_db()
        self.assertEqual(product.stock_qty, 6)

        voided = services.void_invoice(invoice, reason="Returned")
        product.refresh_from_db()
        self.assertEqual(product.stock_qty, 10)
        self.assertFalse(voided.stock_applied)

    def test_voiding_a_paid_invoice_also_returns_the_units(self):
        product = make_product(price="100.00", track_stock=True, stock_qty=10)
        paid = paid_invoice(product, qty=4)
        services.void_invoice(paid, reason="Refunded")
        product.refresh_from_db()
        self.assertEqual(product.stock_qty, 10)

    def test_stock_is_returned_only_once(self):
        """A repeated submit must not inflate the count.

        Exercised through the public API: the second void is refused before any
        stock moves, so no supported path restores twice.
        """
        product = make_product(price="100.00", track_stock=True, stock_qty=10)
        invoice = issued_invoice(product, qty=4)
        voided = services.void_invoice(invoice, reason="Returned")
        with self.assertRaises(services.InvalidTransition):
            services.void_invoice(voided, reason="Returned")
        product.refresh_from_db()
        self.assertEqual(product.stock_qty, 10)

    def test_a_blocked_issue_leaves_no_stock_to_restore(self):
        product = make_product(price="100.00", track_stock=True, stock_qty=1)
        invoice = draft_with(product, qty=5)
        with self.assertRaises(services.InsufficientStock):
            services.issue_invoice(invoice)
        services.void_invoice(
            services.issue_invoice(draft_with(make_product(track_stock=False), qty=1)),
            reason="unrelated")
        product.refresh_from_db()
        self.assertEqual(product.stock_qty, 1)


class AdjustmentTests(TestCase):
    def test_adjusting_stock_records_the_difference(self):
        staff = make_staff(superuser=True)
        product = make_product(price="100.00", track_stock=True, stock_qty=4)
        services.adjust_stock(product, new_qty=11, actor=staff, reason="Delivery")
        product.refresh_from_db()
        self.assertEqual(product.stock_qty, 11)
        entry = AuditLog.objects.filter(action=AuditLog.Action.STOCK_ADJUST).latest("id")
        self.assertEqual(entry.changes["stock_qty"], {"from": "4", "to": "11"})
        self.assertEqual(entry.actor, staff)

    def test_untracked_products_cannot_be_adjusted(self):
        product = make_product(price="100.00", track_stock=False)
        with self.assertRaises(services.BillingError):
            services.adjust_stock(product, new_qty=5)

    def test_each_issue_writes_a_stock_audit_entry(self):
        product = make_product(price="100.00", track_stock=True, stock_qty=10)
        services.issue_invoice(draft_with(product, qty=2))
        services.issue_invoice(draft_with(product, qty=3))
        entries = AuditLog.objects.filter(
            action=AuditLog.Action.STOCK_ADJUST,
            changes__stock_qty__isnull=False)
        self.assertEqual(entries.count(), 2)