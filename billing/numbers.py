"""Race-safe sequential invoice numbers.

Format: INV-<year>-<6 digits>, e.g. INV-2026-000123. The sequence restarts each
year because the year is part of the number, so continuing 2025's counter into
2026 would produce INV-2026-000900 and look like hundreds of documents were
missed.

Race safety comes from a counter *row* locked with SELECT ... FOR UPDATE inside
the caller's transaction: two cashiers issuing invoices at the same moment
serialise on that row, so neither can read the same value. A unique constraint on
Invoice.number is the backstop, so a bug here produces a loud IntegrityError
rather than a duplicate document.
"""

import re

from django.db import IntegrityError, transaction

from .models import BillCounter

# Rows are keyed by year, e.g. "invoice:2026".
KEY_TEMPLATE = "invoice:{year}"
PREFIX = "INV"
DIGITS = 6

# How many times to retry if two transactions race to create the counter row for a
# brand new year. Once the row exists, SELECT FOR UPDATE does the serialising.
_CREATE_RETRIES = 3


def format_number(year: int, value: int) -> str:
    return f"{PREFIX}-{year}-{value:0{DIGITS}d}"


def parse_year(number: str) -> int:
    match = re.fullmatch(rf"{PREFIX}-(\d{{4}})-\d{{{DIGITS}}}", number or "")
    if not match:
        raise ValueError(f"not an invoice number: {number!r}")
    return int(match.group(1))


def allocate(now) -> str:
    """Return the next unused invoice number.

    Must run inside an atomic block: the lock is released on commit, which is what
    makes the read-then-increment safe.
    """
    year = now.year
    key = KEY_TEMPLATE.format(year=year)

    for attempt in range(_CREATE_RETRIES):
        counter, created = BillCounter.objects.get_or_create(key=key)
        if created:
            # Another transaction may have inserted the same key between our
            # SELECT and INSERT; the unique constraint decides, and the loser
            # simply locks the row the winner made.
            try:
                with transaction.atomic():
                    locked = BillCounter.objects.select_for_update().get(key=key)
                    locked.value += 1
                    locked.save(update_fields=["value"])
                    return format_number(year, locked.value)
            except IntegrityError:
                continue

        counter = (
            BillCounter.objects.select_for_update()
            .filter(key=key)
            .first()
        )
        if counter is None:
            continue
        counter.value += 1
        counter.save(update_fields=["value"])
        return format_number(year, counter.value)

    raise RuntimeError(
        f"could not allocate an invoice number for {year} after "
        f"{_CREATE_RETRIES} attempts"
    )