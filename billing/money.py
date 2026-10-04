"""Money arithmetic.

Rules, so an invoice never disagrees with its own lines:

* every amount is a Decimal quantised to 2 decimal places, ROUND_HALF_UP, which
  is the usual commercial rounding and the one a shopkeeper expects when a
  discounted line lands on a half-cent;
* a line total is rounded once, from quantity x unit price;
* an invoice total is the sum of the already-rounded line totals, never a
  re-rounded sum of unrounded products. Rounding each line first means the
  printed lines always add up to the printed total, which is what matters when
  someone counts cash against the receipt.

No float ever touches a price: `round()` on a float would introduce binary
floating point error (0.1 + 0.2 != 0.3) into a money record.
"""

from decimal import ROUND_HALF_UP, Decimal

CENTS = Decimal("0.01")
ZERO = Decimal("0.00")


def money(value) -> Decimal:
    """Quantise to 2dp, rounding half up."""
    return Decimal(value).quantize(CENTS, rounding=ROUND_HALF_UP)


def line_total(quantity, unit_price) -> Decimal:
    """One line: quantity x unit price, rounded once."""
    quantity = Decimal(quantity)
    return money(quantity * Decimal(unit_price))


def sum_money(values) -> Decimal:
    """Add already-quantised amounts. Starts at 0.00 so the result is never None."""
    return money(sum(values, ZERO))