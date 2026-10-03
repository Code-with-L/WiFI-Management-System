import uuid
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from customers.models import Customer
from packages.models import Package
from radius.models import Radacct
from vouchers.models import Voucher

GIB = 1024 ** 3

# Sentinel so a test can ask for a voucher with genuinely no customer by
# passing customer=None, while the default is a real one.
_UNSET = object()


def make_package(**kw):
    # Package.name is unique, so every helper call needs its own name.
    data = dict(name=f"P-{uuid.uuid4().hex[:10]}", price=Decimal("20.00"), duration_minutes=60,
                data_limit_mb=None, speed_down_kbps=4096, speed_up_kbps=1024, max_devices=1,
                is_active=True)
    data.update(kw)
    return Package.objects.create(**data)


def make_customer(phone=None, **kw):
    return Customer.objects.create(phone=phone or f"2547{uuid.uuid4().int % 10**8:08d}", **kw)


def make_voucher(package=None, customer=_UNSET, status="active",
                expires_in=timedelta(hours=1), **kw):
    now = timezone.now()
    if customer is _UNSET:
        customer = make_customer()
    data = dict(code=uuid.uuid4().hex[:8].upper(), package=package or make_package(),
                customer=customer, status=status, activated_at=now, expires_at=now + expires_in)
    data.update(kw)
    return Voucher.objects.create(**data)


def make_acct(username, in_octets=0, out_octets=0, stop=None, cause=None, mac="aa-bb-cc-dd-ee-ff",
              ip="10.5.50.10", nas="10.66.0.2", session_id=None, **kw):
    now = timezone.now()
    sid = session_id or uuid.uuid4().hex[:12]
    return Radacct.objects.create(
        acctsessionid=sid, acctuniqueid=uuid.uuid4().hex, username=username, nasipaddress=nas,
        acctstarttime=now - timedelta(minutes=5), acctupdatetime=now, acctstoptime=stop,
        acctinputoctets=in_octets, acctoutputoctets=out_octets, callingstationid=mac,
        framedipaddress=ip, acctterminatecause=cause, **kw)
