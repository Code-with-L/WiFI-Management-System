"""Sales reports: the aggregates must match the raw rows, Nairobi days included."""

import datetime as dt
from decimal import Decimal

from django.db.models import Sum
from django.test import TestCase
from django.utils import timezone

from billing import reports, services
from billing.models import Invoice

from .helpers import at_nairobi, make_payment, make_product
from .test_invoices import draft_with, issued_invoice
from payments.models import Payment


def by_day_zero(report, day):
    return {row["day"]: row["total"] for row in report["by_day"]}[day]


def issued_between(product, price, when, qty=1, method=Invoice.PaymentMethod.CASH):
    """An issued invoice stamped at a chosen Nairobi moment."""
    return stamp(issued_invoice(product, qty, price), when, method)


def stamp(invoice, when, method=None):
    """Backdate an already-issued invoice, so tests can place it on any day."""
    fields = {"issued_at": when}
    if method is not None:
        fields["payment_method"] = method
    Invoice.objects.filter(pk=invoice.pk).update(**fields)
    invoice.refresh_from_db()
    return invoice


class SeededReportTests(TestCase):
    """One dataset, checked from several angles.

    Everything is pinned to a Nairobi wall-clock time so the day buckets and the
    UTC storage cannot drift apart unnoticed.
    """

    def setUp(self):
        self.start = at_nairobi(2026, 3, 1, 0, 0, 0)
        self.end = at_nairobi(2026, 3, 31, 23, 59, 59)

        self.router = make_product(name="Router", price="8000.00")
        self.cable = make_product(name="Cable", price="500.00")
        self.untracked = make_product(name="Installation", price="3000.00")

        # 1st: 8000 cash
        self.day_one = issued_between(
            self.router, "8000.00", at_nairobi(2026, 3, 1, 10, 0))
        # 2nd: 2 x 500 + 3000 = 4000 cash
        # 2nd: 2 x 500 + 3000 = 4000 cash
        multi = services.create_invoice()
        services.set_lines(multi, [
            {"product": self.cable, "qty": 2, "unit_price": Decimal("500.00")},
            {"product": self.untracked, "qty": 1, "unit_price": Decimal("3000.00")},
        ])
        self.day_two = stamp(services.issue_invoice(multi), at_nairobi(2026, 3, 2, 11, 0))
        # 15th: 1500 mpesa
        self.day_fifteen = issued_between(
            self.cable, "1500.00", at_nairobi(2026, 3, 15, 16, 0),
            qty=3, method=Invoice.PaymentMethod.MPESA)
        # Outside the range entirely.
        issued_between(self.router, "99.00", at_nairobi(2026, 2, 28, 12, 0))

        # A void inside the range, which must be shown separately not netted off.
        self.voided = issued_between(
            self.router, "8000.00", at_nairobi(2026, 3, 20, 9, 0))
        services.void_invoice(self.voided, reason="Customer cancelled")

        self.report = reports.sales_report(
            self.start.date(), self.end.date())

    def test_total_matches_the_raw_invoices(self):
        raw = Invoice.objects.filter(
            status__in=[Invoice.Status.ISSUED, Invoice.Status.PAID],
            issued_at__gte=self.start, issued_at__lte=self.end,
        ).aggregate(total=Sum("total"))
        self.assertEqual(self.report["total"], Decimal(raw["total"]))
        self.assertEqual(self.report["total"], Decimal("16500.00"))

    def test_count_excludes_the_void(self):
        self.assertEqual(self.report["count"], 3)
        self.assertEqual(self.report["void_count"], 1)

    def test_void_totals_are_reported_separately(self):
        self.assertEqual(self.report["void_total"], Decimal("8000.00"))
        self.assertEqual(by_day_zero(self.report, dt.date(2026, 3, 20)), 0)
        # And the void is not quietly subtracted from sales.
        self.assertEqual(self.report["total"], Decimal("16500.00"))

    def test_drafts_are_not_counted_as_sales(self):
        draft_with(self.router, price="5000.00")
        report = reports.sales_report(self.start.date(), self.end.date())
        self.assertEqual(report["total"], Decimal("16500.00"))
        self.assertEqual(report["invoice_count"], 4)

    def test_by_day_buckets_are_nairobi_days(self):
        by_day = {row["day"]: row for row in self.report["by_day"]}
        self.assertEqual(by_day[dt.date(2026, 3, 1)]["total"], Decimal("8000.00"))
        self.assertEqual(by_day[dt.date(2026, 3, 2)]["total"], Decimal("4000.00"))
        self.assertEqual(by_day[dt.date(2026, 3, 15)]["total"], Decimal("4500.00"))
        # The voided day still appears, as a zero: the range is every day.

    def test_quiet_days_are_present_with_zero(self):
        by_day = {row["day"]: row for row in self.report["by_day"]}
        self.assertEqual(len(self.report["by_day"]), 31, "every day in the range appears")
        self.assertEqual(by_day[dt.date(2026, 3, 7)]["total"], 0)
        self.assertEqual(by_day[dt.date(2026, 3, 7)]["count"], 0)

    def test_by_payment_method(self):
        by_method = {row["payment_method"]: row for row in self.report["by_method"]}
        self.assertEqual(by_method["cash"]["total"], Decimal("12000.00"))
        self.assertEqual(by_method["cash"]["count"], 2)
        self.assertEqual(by_method["mpesa"]["total"], Decimal("4500.00"))
        self.assertEqual(by_method["mpesa"]["count"], 1)

    def test_by_source_counts_everything_as_counter_here(self):
        """Source means "raised by an M-Pesa payment", not "paid by M-Pesa".

        None of this dataset is linked to a payment, so all of it is counter
        sales even where the payment *method* says M-Pesa.
        """
        by_source = {row["source"]: row for row in self.report["by_source"]}
        self.assertEqual(set(by_source), {"counter"})
        self.assertEqual(by_source["counter"]["total"], Decimal("16500.00"))
        self.assertEqual(by_source["counter"]["count"], 3)

    def test_top_products(self):
        top = {row["product__name"]: row for row in self.report["top_products"]}
        self.assertEqual(top["Router"]["total"], Decimal("8000.00"))
        self.assertEqual(top["Cable"]["qty"], 5)
        self.assertEqual(top["Installation"]["total"], Decimal("3000.00"))

    def test_top_packages_is_empty_for_counter_only_data(self):
        self.assertEqual(self.report["top_packages"], [])


class MpesaSourceTests(TestCase):
    def test_a_payment_receipt_shows_under_mpesa_and_its_package(self):
        package_payment = make_payment(amount="60.00")
        Payment.objects.filter(pk=package_payment.pk).update(
            status=Payment.Status.SUCCESS, created_at=timezone.now())
        services.invoice_for_payment(Payment.objects.get(pk=package_payment.pk))

        today = timezone.localdate()
        report = reports.sales_report(today, today)
        by_source = {row["source"]: row for row in report["by_source"]}
        self.assertEqual(by_source["mpesa"]["count"], 1)
        self.assertEqual(report["top_packages"][0]["package__name"],
                         package_payment.package.name)
        self.assertEqual(report["top_packages"][0]["total"], Decimal("60.00"))


class DateBoundaryTests(TestCase):
    """A day boundary is a Nairobi midnight, not a UTC one."""

    def setUp(self):
        self.product = make_product(name="Cable", price="1000.00")

    def test_midnight_nairobi_belongs_to_the_new_day(self):
        issued_between(self.product, "1000.00", at_nairobi(2026, 4, 9, 23, 59, 59))
        exactly_midnight = issued_between(
            self.product, "2000.00", at_nairobi(2026, 4, 10, 0, 0, 0))
        self.assertEqual(exactly_midnight.total, Decimal("2000.00"))

        ninth = reports.sales_report(dt.date(2026, 4, 9), dt.date(2026, 4, 9))
        tenth = reports.sales_report(dt.date(2026, 4, 10), dt.date(2026, 4, 10))
        self.assertEqual(ninth["total"], Decimal("1000.00"))
        self.assertEqual(tenth["total"], Decimal("2000.00"))

    def test_the_window_covers_both_whole_days(self):
        start_at, end_at = reports.date_window(
            dt.date(2026, 4, 9), dt.date(2026, 4, 10))
        self.assertEqual(start_at, at_nairobi(2026, 4, 9, 0, 0, 0))
        self.assertEqual(end_at, at_nairobi(2026, 4, 11, 0, 0, 0))

    def test_a_reverse_range_is_corrected(self):
        from billing.views import _parse_range

        start, end = _parse_range({"start": "2026-04-30", "end": "2026-04-01"})
        self.assertLess(start, end)

    def test_nonsense_dates_fall_back_to_this_month(self):
        from billing.views import _parse_range

        first, last = reports.month_bounds()
        self.assertEqual(_parse_range({"start": "not-a-date"}), (first, last))
        self.assertEqual(_parse_range({}), (first, last))
        self.assertEqual(_parse_range({"end": ""}), (first, last))


class CsvTests(TestCase):
    def test_csv_carries_the_summary_and_the_breakdowns(self):
        product = make_product(name="Cable", price="1500.00")
        issued_between(product, "1500.00", timezone.now())
        report = reports.sales_report(timezone.localdate(), timezone.localdate())
        rows = reports.report_csv(report)
        sections = {row[0] for row in rows[1:]}  # row 0 is the header
        self.assertEqual(
            sections,
            {"Summary", "By day", "By payment method", "By source", "Top products"})
        summary = [row for row in rows if row[0] == "Summary"]
        self.assertIn(["Summary", "Total sales", "1500.00", 1], summary)


class MonthBoundsTests(TestCase):
    def test_month_bounds_cover_the_whole_month(self):
        first, last = reports.month_bounds(dt.date(2026, 2, 14))
        self.assertEqual(first, dt.date(2026, 2, 1))
        self.assertEqual(last, dt.date(2026, 2, 28))

    def test_month_bounds_handle_december(self):
        first, last = reports.month_bounds(dt.date(2026, 12, 9))
        self.assertEqual(first, dt.date(2026, 12, 1))
        self.assertEqual(last, dt.date(2026, 12, 31))