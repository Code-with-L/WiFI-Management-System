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

    def pay_at(self, amount, status, when, package=None):
        """Create a payment stamped at an exact moment."""
        payment = Payment.objects.create(
            customer=self.customer,
            package=package or self.package,
            amount=Decimal(amount),
            phone=self.customer.phone,
            status=status,
        )
        Payment.objects.filter(pk=payment.pk).update(created_at=when)
        payment.refresh_from_db()
        return payment

    def earlier_this_week(self):
        """A timestamp inside the current calendar week but before today.

        Note there is no such moment on a Monday: `start_of_week` is
        Monday-anchored, so the current week is only today and any
        "N days ago" lands in the previous week. Tests that need an
        "earlier but same period" timestamp must be anchored to the service's own
        boundaries, not to relative offsets, or they mean different things on
        different days of the week.
        """
        week_start = services.start_of_week()
        now = timezone.now()
        if week_start.date() == timezone.localtime(now).date():
            return None  # Monday: the week has no earlier part
        return min(week_start, now - timedelta(minutes=1))

    def test_revenue_periods_only_include_success(self):
        # Both successes are stamped now, so today == week == month and the
        # assertion is the same on every day of the week. Period nesting is
        # proven separately, against the service's own boundaries, below.
        self.pay("100.00", Payment.Status.SUCCESS)
        self.pay("500.00", Payment.Status.SUCCESS)
        self.pay("100.00", Payment.Status.FAILED)
        self.pay("100.00", Payment.Status.PENDING)
        self.pay("100.00", Payment.Status.CANCELLED)

        context = services.dashboard_context()
        # The failed/pending/cancelled payments never count at all.
        self.assertEqual(context["revenue_today"], Decimal("600.00"))
        self.assertEqual(context["revenue_week"], Decimal("600.00"))
        self.assertEqual(context["revenue_month"], Decimal("600.00"))
        self.assertEqual(dict(context["payments_by_status"])[Payment.Status.FAILED], 1)
        self.assertEqual(dict(context["payments_by_status"])[Payment.Status.SUCCESS], 2)

    def test_today_is_a_subset_of_the_week(self):
        """A payment earlier in the same week counts towards the week, not today."""
        earlier = self.earlier_this_week()
        if earlier is None:
            self.skipTest("today is Monday, so the current week has no earlier part")
        self.pay("100.00", Payment.Status.SUCCESS)
        self.pay_at("500.00", Payment.Status.SUCCESS, earlier)

        context = services.dashboard_context()
        self.assertEqual(context["revenue_today"], Decimal("100.00"))
        self.assertEqual(context["revenue_week"], Decimal("600.00"))
        self.assertEqual(context["revenue_month"], Decimal("600.00"))

    def test_the_week_is_a_calendar_week_not_a_rolling_seven_days(self):
        """Revenue for "this week" means Monday onwards, not the last 7 days.

        Worth pinning down, because the two definitions disagree at the start of
        the week: a payment from Sunday is inside a rolling 7-day window but
        outside a Monday-anchored one.
        """
        week_start = services.start_of_week()
        # A moment just before this week's Monday.
        previous_week = week_start - timedelta(seconds=1)
        self.pay_at("500.00", Payment.Status.SUCCESS, previous_week)
        self.pay("100.00", Payment.Status.SUCCESS)

        context = services.dashboard_context()
        self.assertEqual(
            context["revenue_week"], Decimal("100.00"),
            "a payment from before Monday must not count towards this week",
        )
        self.assertEqual(
            context["revenue_month"], Decimal("600.00"),
            "but it is still inside the month",
        )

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