"""Seed the standard packages.

Idempotent: existing packages are updated in place, so it is safe to re-run
after changing prices. Packages that are no longer in the list are reported
but never deleted, because vouchers and payments reference them.

    python manage.py seed_packages
    python manage.py seed_packages --list   # show what would be created
"""

from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction

from packages.models import Package

MINUTE = 1
HOUR = 60 * MINUTE
DAY = 24 * HOUR
WEEK = 7 * DAY
MONTH = 30 * DAY

# name, price (KES), duration, data cap (MB or None = unlimited), down/up kbps
DEFAULT_PACKAGES = [
    {
        "name": "1 Hour",
        "price": Decimal("10.00"),
        "duration_minutes": HOUR,
        "data_limit_mb": None,
        "speed_down_kbps": 2000,
        "speed_up_kbps": 1000,
        "max_devices": 1,
        "is_active": True,
    },
    {
        "name": "2 Hours",
        "price": Decimal("20.00"),
        "duration_minutes": 2 * HOUR,
        "data_limit_mb": None,
        "speed_down_kbps": 2000,
        "speed_up_kbps": 1000,
        "max_devices": 1,
        "is_active": True,
    },
    {
        "name": "4 Hours",
        "price": Decimal("35.00"),
        "duration_minutes": 4 * HOUR,
        "data_limit_mb": None,
        "speed_down_kbps": 3000,
        "speed_up_kbps": 1500,
        "max_devices": 1,
        "is_active": True,
    },
    {
        "name": "8 Hours",
        "price": Decimal("40.00"),
        "duration_minutes": 8 * HOUR,
        "data_limit_mb": None,
        "speed_down_kbps": 4000,
        "speed_up_kbps": 2000,
        "max_devices": 2,
        "is_active": True,
    },
    {
        "name": "1 Day",
        "price": Decimal("50.00"),
        "duration_minutes": DAY,
        "data_limit_mb": None,
        "speed_down_kbps": 4000,
        "speed_up_kbps": 2000,
        "max_devices": 2,
        "is_active": True,
    },
    {
        "name": "3 Days",
        "price": Decimal("120.00"),
        "duration_minutes": 3 * DAY,
        "data_limit_mb": None,
        "speed_down_kbps": 6000,
        "speed_up_kbps": 3000,
        "max_devices": 3,
        "is_active": True,
    },
    {
        "name": "1 Week",
        "price": Decimal("175.00"),
        "duration_minutes": WEEK,
        "data_limit_mb": None,
        "speed_down_kbps": 8000,
        "speed_up_kbps": 4000,
        "max_devices": 3,
        "is_active": True,
    },
    {
        "name": "1 Month",
        "price": Decimal("560.00"),
        "duration_minutes": MONTH,
        "data_limit_mb": None,
        "speed_down_kbps": 10000,
        "speed_up_kbps": 5000,
        "max_devices": 5,
        "is_active": True,
    },
]


class Command(BaseCommand):
    help = "Create or update the standard set of hotspot packages."

    def add_arguments(self, parser):
        parser.add_argument(
            "--list",
            action="store_true",
            help="Print the packages that would be created and exit.",
        )

    def handle(self, *args, **options):
        if options["list"]:
            self.stdout.write(f"{'Package':<12} {'Price (KES)':>11}  {'Duration':>10}  Down/up")
            for spec in DEFAULT_PACKAGES:
                package = Package(**spec)
                self.stdout.write(
                    f"{spec['name']:<12} {spec['price']:>11}  "
                    f"{package.duration_display:>10}  "
                    f"{spec['speed_down_kbps']}/{spec['speed_up_kbps']} kbps"
                )
            return

        created_count = 0
        updated_count = 0

        with transaction.atomic():
            for spec in DEFAULT_PACKAGES:
                # Match on the stable identifier (name) rather than any field a
                # shopkeeper might have edited.
                package, created = Package.objects.update_or_create(
                    name=spec["name"], defaults=spec
                )
                if created:
                    created_count += 1
                    self.stdout.write(self.style.SUCCESS(f"created  {package.name}"))
                else:
                    updated_count += 1
                    self.stdout.write(f"updated  {package.name}")

        self.stdout.write(
            self.style.SUCCESS(
                f"Done: {created_count} package(s) created, {updated_count} updated."
            )
        )

        # Packages dropped from the list are left untouched: vouchers and
        # payments reference them, so removing them is a deliberate admin
        # decision rather than something a seed command should do.
        known_names = {spec["name"] for spec in DEFAULT_PACKAGES}
        stale = Package.objects.exclude(name__in=known_names)
        for package in stale:
            self.stdout.write(
                self.style.WARNING(
                    f"note: '{package.name}' is not in the seed list "
                    "(left as is; deactivate or delete it in the admin)."
                )
            )