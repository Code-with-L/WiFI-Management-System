"""Voucher creation helpers.

Kept out of the admin so the same logic can be reused by a management command
or a future kiosk/printing integration.
"""

import uuid

from django.db import transaction

from .models import Voucher, generate_voucher_code

# Safety valve for the batch-generation loop below.
MAX_GENERATION_ATTEMPTS = 10


class VoucherCodeGenerationError(Exception):
    """Raised when unique codes could not be produced."""


def generate_unique_codes(quantity, attempts=MAX_GENERATION_ATTEMPTS):
    """Return `quantity` voucher codes that are unique in the database.

    Codes are generated in batches of 2x the requested size and checked against
    the database in a single query, then filtered down. This keeps bulk
    generation to a handful of queries instead of one per code.
    """
    if quantity < 1:
        raise ValueError("quantity must be at least 1")

    for _ in range(attempts):
        candidates = {generate_voucher_code() for _ in range(quantity * 2)}
        taken = set(
            Voucher.objects.filter(code__in=candidates).values_list("code", flat=True)
        )
        available = sorted(candidates - taken)
        if len(available) >= quantity:
            return available[:quantity]

    raise VoucherCodeGenerationError(
        f"Could not find {quantity} unused codes after {attempts} attempts."
    )


@transaction.atomic
def generate_vouchers(
    package,
    quantity,
    valid_for_days=0,
    batch_id=None,
    expires_at=None,
):
    """Create `quantity` unused vouchers for `package`.

    Args:
        package: the Package the vouchers grant access to.
        quantity: how many vouchers to create.
        valid_for_days: if > 0, every voucher gets an absolute `expires_at`
            that many days from now (used for pre-printed stock). If 0 the
            voucher gets no expiry and the clock starts at activation.
        batch_id: group identifier; a new UUID4 is generated when omitted.
        expires_at: explicit expiry, overrides `valid_for_days`.

    Returns:
        The created voucher codes.
    """
    codes = generate_unique_codes(quantity)
    batch_id = batch_id or uuid.uuid4()

    if expires_at is None and valid_for_days:
        from datetime import timedelta

        from django.utils import timezone

        expires_at = timezone.now() + timedelta(days=valid_for_days)

    vouchers = [
        Voucher(code=code, package=package, batch_id=batch_id, expires_at=expires_at)
        for code in codes
    ]
    # bulk_create is used because voucher lists can be long. The code column is
    # already unique at this point (see generate_unique_codes).
    Voucher.objects.bulk_create(vouchers, batch_size=500)

    return codes