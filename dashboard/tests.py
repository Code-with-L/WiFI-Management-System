from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from customers.models import Customer
from packages.models import Package
from payments.models import Payment
from vouchers.models import Voucher

from . import services


class ReportWindowTests(TestCase):
    """Period boundaries must be local midnight, not UTC midnight.

    The project runs on Africa/Nairobi (UTC+3), so a UTC-based cut-off would
    misattribute the first and last few hours of every day.
    """

    def test_start_of_today_is_local_midnight(self):
        now = timezone.now()
        start = services.start_of_today(now)
        local = timezone.localtime(now)

        self.assertEqual(start.hour, 0)
        self.assertEqual(start.minute, 0)
        self.assertEqual(start.utcoffset(), local.utcoffset())
        # Same calendar day in local terms.
        self.assertEqual(start.date(), local.date())

    def test_week_starts_on_monday(self):
        start = services.start_of_week(timezone.now())
        self.assertEqual(start.weekday(), 0)  # Monday
        self.assertEqual(start.hour, 0)

    def test_month_starts_on_the_first(self):
        start = services.start_of_month(timezone.now())
        self.assertEqual(start.day, 1)
        self.assertEqual(start.hour, 0)

    def test_payment_just_after_local_midnight_counts_today(self):
        package = Package.objects.create(
            name="Day",
            price=Decimal("100.00"),
            duration_minutes=1440,
            speed_down_kbps=4000,
            speed_up_kbps=2000,
        )
        customer = Customer.objects.create(phone="0712345678")

        payment = Payment.objects.create(
            customer=customer,
            package=package,
            amount=Decimal("70.00"),
            phone=customer.phone,
            status=Payment.Status.SUCCESS,
        )
        # 30 minutes into the local day.
        just_after_midnight = services.start_of_today() + timedelta(minutes=30)
        Payment.objects.filter(pk=payment.pk).update(created_at=just_after_midnight)

        self.assertEqual(services.revenue_between(services.start_of_today()), Decimal("70.00"))


class DashboardAccessTests(TestCase):
    def setUp(self):
        self.url = reverse("dashboard:index")

    def test_anonymous_user_is_sent_to_login(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("admin:login"), response["Location"])

    def test_non_staff_user_is_denied(self):
        User.objects.create_user(username="shopper", password="pw", is_staff=False)
        self.client.login(username="shopper", password="pw")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)

    def test_inactive_staff_user_is_denied(self):
        User.objects.create_user(username="ex", password="pw", is_staff=True, is_active=False)
        self.client.login(username="ex", password="pw")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)

    def test_staff_user_sees_the_page(self):
        User.objects.create_superuser(username="boss", password="pw", email="boss@example.com")
        self.client.login(username="boss", password="pw")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "dashboard/index.html")
        self.assertContains(response, "Revenue")


class DashboardNumbersTests(TestCase):
    """Only successful payments count towards revenue."""

    def setUp(self):
        self.package = Package.objects.create(
            name="Day",
            price=Decimal("100.00"),
            duration_minutes=1440,
            speed_down_kbps=4000,
            speed_up_kbps=2000,
        )
        self.customer = Customer.objects.create(phone="0712345678")

    def pay(self, amount, status, days_ago=0, package=None):
        """Create a payment and backdate it via created_at."""
        payment = Payment.objects.create(
            customer=self.customer,
            package=package or self.package,
            amount=Decimal(amount),
            phone=self.customer.phone,
            status=status,
        )
        created = timezone.now() - timedelta(days=days_ago)
        Payment.objects.filter(pk=payment.pk).update(created_at=created)
        payment.refresh_from_db()
        return payment

    def test_revenue_periods_only_include_success(self):
        self.pay("100.00", Payment.Status.SUCCESS)
        self.pay("500.00", Payment.Status.SUCCESS, days_ago=2)
        self.pay("100.00", Payment.Status.FAILED)
        self.pay("100.00", Payment.Status.PENDING)
        self.pay("100.00", Payment.Status.CANCELLED)

        context = services.dashboard_context()
        # Today only sees the 100.00 payment; the 500.00 one is 2 days old.
        # The failed/pending/cancelled payments never count at all.
        self.assertEqual(context["revenue_today"], Decimal("100.00"))
        self.assertEqual(context["revenue_week"], Decimal("600.00"))
        self.assertEqual(context["revenue_month"], Decimal("600.00"))
        self.assertEqual(dict(context["payments_by_status"])[Payment.Status.FAILED], 1)
        self.assertEqual(dict(context["payments_by_status"])[Payment.Status.SUCCESS], 2)

    def test_revenue_last_month_excluded_from_month(self):
        self.pay("100.00", Payment.Status.SUCCESS)
        self.pay("500.00", Payment.Status.SUCCESS, days_ago=45)
        context = services.dashboard_context()
        self.assertEqual(context["revenue_today"], Decimal("100.00"))
        self.assertEqual(context["revenue_month"], Decimal("100.00"))

    def test_daily_revenue_has_one_entry_per_day(self):
        self.pay("100.00", Payment.Status.SUCCESS, days_ago=1)
        self.pay("50.00", Payment.Status.SUCCESS, days_ago=3)

        series = services.daily_revenue(days=30)
        self.assertEqual(len(series), 30)
        totals = [point["total"] for point in series]
        self.assertEqual(sum(totals), 150.0)
        # Oldest first, today last.
        self.assertEqual(totals[-1], 0.0)
        self.assertEqual(totals[-2], 100.0)
        self.assertEqual(totals[-4], 50.0)

    def test_voucher_counts(self):
        Voucher.objects.create(package=self.package, status=Voucher.Status.UNUSED)
        Voucher.objects.create(package=self.package, status=Voucher.Status.ACTIVE)
        Voucher.objects.create(package=self.package, status=Voucher.Status.ACTIVE)
        Voucher.objects.create(package=self.package, status=Voucher.Status.REVOKED)

        counts = services.voucher_counts()
        self.assertEqual(counts["total"], 4)
        self.assertEqual(counts["active"], 2)
        self.assertEqual(counts["unused"], 1)
        self.assertEqual(counts["by_status"][Voucher.Status.REVOKED], 1)

    def test_empty_dashboard_does_not_explode(self):
        context = services.dashboard_context()
        self.assertEqual(context["revenue_today"], 0)
        self.assertEqual(context["vouchers"]["total"], 0)
        self.assertEqual(len(context["revenue_series"]), 30)

    def test_staff_page_contains_the_chart(self):
        User.objects.create_superuser(username="boss", password="pw", email="boss@example.com")
        self.client.login(username="boss", password="pw")
        response = self.client.get(reverse("dashboard:index"))
        self.assertContains(response, "revenue-chart")
        self.assertContains(response, "chart.js")
        self.assertContains(response, "revenue-data")