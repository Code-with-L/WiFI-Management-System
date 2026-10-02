from decimal import Decimal
from io import StringIO

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from packages.models import Package


class SeedPackagesCommandTests(TestCase):
    # name -> (price, duration in minutes)
    EXPECTED = {
        "1 Hour": ("10.00", 60),
        "2 Hours": ("20.00", 120),
        "4 Hours": ("35.00", 240),
        "8 Hours": ("40.00", 480),
        "1 Day": ("50.00", 60 * 24),
        "3 Days": ("120.00", 60 * 24 * 3),
        "1 Week": ("175.00", 60 * 24 * 7),
        "1 Month": ("560.00", 60 * 24 * 30),
    }

    def test_creates_the_standard_packages(self):
        call_command("seed_packages", verbosity=0)
        packages = {package.name: package for package in Package.objects.all()}

        self.assertEqual(set(packages), set(self.EXPECTED))
        for name, (price, minutes) in self.EXPECTED.items():
            with self.subTest(package=name):
                self.assertEqual(packages[name].price, Decimal(price))
                self.assertEqual(packages[name].duration_minutes, minutes)
                self.assertTrue(packages[name].is_active)
                self.assertIsNone(packages[name].data_limit_mb)  # unlimited

    def test_prices_increase_with_duration(self):
        call_command("seed_packages", verbosity=0)
        packages = sorted(Package.objects.all(), key=lambda p: p.duration_minutes)
        prices = [package.price for package in packages]
        self.assertEqual(prices, sorted(prices))

    def test_speeds_increase_with_duration(self):
        call_command("seed_packages", verbosity=0)
        packages = sorted(Package.objects.all(), key=lambda p: p.duration_minutes)
        down = [package.speed_down_kbps for package in packages]
        self.assertEqual(down, sorted(down))
        self.assertEqual(
            down[-1], max(down), msg="the longest package should be the fastest"
        )

    def test_is_idempotent(self):
        call_command("seed_packages", verbosity=0)
        call_command("seed_packages", verbosity=0)
        self.assertEqual(Package.objects.count(), len(self.EXPECTED))

    def test_updates_existing_package_price(self):
        call_command("seed_packages", verbosity=0)
        Package.objects.filter(name="1 Day").update(price=Decimal("999.00"))

        call_command("seed_packages", verbosity=0)
        self.assertEqual(Package.objects.get(name="1 Day").price, Decimal("50.00"))

    def test_reports_packages_that_are_not_in_the_seed_list(self):
        call_command("seed_packages", verbosity=0)
        Package.objects.create(
            name="Retired Promo",
            price=Decimal("5.00"),
            duration_minutes=30,
            speed_down_kbps=1000,
            speed_up_kbps=500,
        )

        out = StringIO()
        call_command("seed_packages", stdout=out)
        # Reported, never deleted: vouchers and payments may reference it.
        self.assertIn("Retired Promo", out.getvalue())
        self.assertTrue(Package.objects.filter(name="Retired Promo").exists())

    def test_list_flag_does_not_write(self):
        call_command("seed_packages", "--list", verbosity=0)
        self.assertEqual(Package.objects.count(), 0)


class PackageModelTests(TestCase):
    def test_defaults(self):
        package = Package.objects.create(
            name="Hour",
            price=Decimal("20.00"),
            duration_minutes=60,
            speed_down_kbps=2000,
            speed_up_kbps=1000,
        )
        self.assertEqual(package.max_devices, 1)
        self.assertTrue(package.is_active)
        self.assertIsNone(package.data_limit_mb)

    def test_duration_display(self):
        base = {
            "price": Decimal("20.00"),
            "speed_down_kbps": 2000,
            "speed_up_kbps": 1000,
        }
        self.assertEqual(
            Package(name="Hour", duration_minutes=60, **base).duration_display, "1 hour"
        )
        self.assertEqual(
            Package(name="Day", duration_minutes=60 * 24, **base).duration_display, "1 day"
        )
        self.assertEqual(
            Package(name="Week", duration_minutes=60 * 24 * 7, **base).duration_display, "7 days"
        )
        self.assertEqual(
            Package(name="Odd", duration_minutes=90, **base).duration_display, "90 min"
        )

    def test_data_limit_display(self):
        base = {
            "price": Decimal("20.00"),
            "duration_minutes": 60,
            "speed_down_kbps": 2000,
            "speed_up_kbps": 1000,
        }
        self.assertEqual(Package(name="A", data_limit_mb=None, **base).data_limit_display, "Unlimited")
        self.assertEqual(Package(name="B", data_limit_mb=512, **base).data_limit_display, "512 MB")


class PackageAdminTests(TestCase):
    def setUp(self):
        User.objects.create_superuser(username="boss", password="pw", email="boss@example.com")
        self.client.login(username="boss", password="pw")

    def test_add_form_renders(self):
        self.assertEqual(
            self.client.get(reverse("admin:packages_package_add")).status_code, 200
        )