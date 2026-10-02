"""Reusable field validators.

Django validators may return a value, which lets us use them to *normalize*
input on the way in (see `normalize_kenyan_phone`) instead of only rejecting
bad data.
"""

import re

from django.core.exceptions import ValidationError

# Kenyan mobile numbers in international format: 254 + 9 digits.
# Mobile prefixes are 7 (Safaricom) and 1 (Airtel).
KENYAN_MOBILE_RE = re.compile(r"^254[17]\d{8}$")

# MAC address, colon or dash separated, e.g. AA:BB:CC:DD:EE:FF.
MAC_ADDRESS_RE = re.compile(r"^([0-9A-F]{2}[:-]){5}[0-9A-F]{2}$", re.IGNORECASE)


def normalize_kenyan_phone(value):
    """Normalize a Kenyan phone number to `254XXXXXXXX` (9-digit national part).

    Accepts the shapes people actually type:

        0712345678           -> 254712345678
        +254 712 345 678    -> 254712345678
        00254 712 345 678   -> 254712345678
        254712345678         -> 254712345678
        712345678            -> 254712345678

    Raises ValidationError when the number cannot be made sense of.
    """
    if value in (None, ""):
        raise ValidationError("Phone number is required.")

    # Keep digits only; this strips "+", spaces, dashes and parentheses.
    digits = re.sub(r"\D", "", str(value))

    # International dialling access prefix ("+254..." typed as "00254...").
    if digits.startswith("00"):
        digits = digits[2:]

    if digits.startswith("254"):
        national = digits[3:]
    elif digits.startswith("0"):
        # Local form, e.g. 0712345678 -> national part 712345678
        national = digits[1:]
    elif len(digits) == 9:
        # Already missing the country code, e.g. 712345678
        national = digits
    else:
        raise ValidationError(f"'{value}' is not a valid Kenyan phone number.")

    if len(national) != 9 or not national.isdigit():
        raise ValidationError(f"'{value}' is not a valid Kenyan phone number.")

    normalized = f"254{national}"
    if not KENYAN_MOBILE_RE.match(normalized):
        raise ValidationError(
            f"'{value}' is not a valid Kenyan mobile number "
            "(expected 2547XXXXXXXX or 2541XXXXXXXX)."
        )
    return normalized


def validate_kenyan_phone(value):
    """Model field validator: rejects anything `normalize_kenyan_phone` refuses.

    Note that Django ignores the return value of field validators, so callers
    that need the value rewritten (models, forms) should call
    `normalize_kenyan_phone` directly.
    """
    normalize_kenyan_phone(value)
    return value


def validate_mac_address(value):
    """Model field validator for a hardware MAC address."""
    if not MAC_ADDRESS_RE.match(str(value).strip()):
        raise ValidationError(
            f"'{value}' is not a valid MAC address (expected AA:BB:CC:DD:EE:FF)."
        )
    return value.strip().upper()