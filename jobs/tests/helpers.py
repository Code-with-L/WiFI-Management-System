"""Shared helpers for the background-job tests.

The task factories deliberately avoid Celery's `delay()`: the tests assert on what
the task body does, so they call the underlying function through the task object.
`CELERY_TASK_ALWAYS_EAGER` would also work but obscures which layer is under test.
"""

import uuid
from decimal import Decimal

from django.core.cache import cache
from django.utils import timezone

from customers.models import Customer
from packages.models import Package
from payments.models import Payment
from radius.models import Radpostauth


def make_package(**overrides):
    data = dict(
        name=f"PKG-{uuid.uuid4().hex[:10]}",
        price=Decimal("20.00"),
        duration_minutes=60,
        data_limit_mb=None,
        speed_down_kbps=4096,
        speed_up_kbps=1024,
        max_devices=1,
        is_active=True,
    )
    data.update(overrides)
    return Package.objects.create(**data)


def make_customer(phone=None, **overrides):
    if phone is None:
        phone = f"2547{uuid.uuid4().int % 10 ** 8:08d}"
    return Customer.objects.create(phone=phone, **overrides)


def make_payment(status=Payment.Status.PENDING, needs_manual_review=False, age=None, **overrides):
    """A pending payment; `age` backdates created_at.

    created_at is auto_now_add, so it is written with a queryset update
    afterwards rather than on create.
    """
    data = dict(
        customer=make_customer(),
        package=make_package(),
        amount=Decimal("20.00"),
        phone="254712345678",
        checkout_request_id=f"ws_{uuid.uuid4().hex[:12]}",
        status=status,
        needs_manual_review=needs_manual_review,
    )
    data.update(overrides)
    payment = Payment.objects.create(**data)
    if age is not None:
        Payment.objects.filter(pk=payment.pk).update(created_at=timezone.now() - age)
        payment.refresh_from_db()
    return payment


def make_radpostauth(age):
    row = Radpostauth.objects.create(
        username=f"U{uuid.uuid4().hex[:6]}",
        passwd="secret",
        reply="Access-Accept",
        authdate=timezone.now() - age,
    )
    return row


def clear_cache():
    cache.clear()
