"""Model factories for the billing tests.

Kept deliberately plain, in the style of radius/tests/helpers.py: readable
inserts beat a factory library at this size.
"""

import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.utils import timezone

from billing.models import Product
from customers.models import Customer
from packages.models import Package
from payments.models import Payment


def make_product(name=None, price="100.00", *, track_stock=False, stock_qty=None,
                 is_active=True, sku=""):
    return Product.objects.create(
        name=name or f"Item-{uuid.uuid4().hex[:8]}",
        sku=sku,
        unit_price=Decimal(price),
        is_active=is_active,
        track_stock=track_stock,
        stock_qty=stock_qty,
    )


def make_package(name=None, price="50.00"):
    return Package.objects.create(
        name=name or f"PKG-{uuid.uuid4().hex[:8]}",
        price=Decimal(price),
        duration_minutes=60,
        data_limit_mb=None,
        speed_down_kbps=2048,
        speed_up_kbps=1024,
        max_devices=1,
        is_active=True,
    )


def make_customer(phone=None):
    return Customer.objects.create(
        phone=phone or f"2547{uuid.uuid4().int % 10 ** 8:08d}")


def make_staff(username=None, *, groups=(), superuser=False):
    user = User.objects.create_user(
        username or f"user{uuid.uuid4().hex[:6]}",
        password="test-password-123",
        is_staff=True,
        is_superuser=superuser,
    )
    for name in groups:
        user.groups.add(Group.objects.get(name=name))
    return user


def make_payment(*, status=Payment.Status.SUCCESS, package=None, amount="50.00",
                 customer=None, mpesa_receipt=None, age=None):
    """A payment row written directly.

    The M-Pesa client is never contacted: these tests are about what billing does
    once a payment exists, not about Daraja.
    """
    package = package or make_package()
    customer = customer or make_customer()
    now = timezone.now()
    payment = Payment.objects.create(
        customer=customer,
        package=package,
        amount=Decimal(amount),
        phone=customer.phone,
        status=status,
        checkout_request_id=f"ws_{uuid.uuid4().hex[:12]}",
        mpesa_receipt=mpesa_receipt,
    )
    if age is not None:
        Payment.objects.filter(pk=payment.pk).update(created_at=now - age)
        payment.refresh_from_db()
    return payment


def at_nairobi(year, month, day, hour=0, minute=0, second=0):
    """An aware datetime for a Nairobi wall-clock time.

    Reports bucket by Africa/Nairobi days, so a boundary test has to be written in
    the same zone or it proves nothing about the conversion.
    """
    from datetime import datetime

    return timezone.make_aware(
        datetime(year, month, day, hour, minute, second),
        timezone.get_current_timezone(),
    )


def days_ago(count, hour=12):
    return at_nairobi(
        (timezone.localdate() - timedelta(days=count)).year,
        (timezone.localdate() - timedelta(days=count)).month,
        (timezone.localdate() - timedelta(days=count)).day,
        hour=hour,
    )