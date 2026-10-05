"""Business details printed on invoices and receipts.

Order of preference is BusinessProfile first, then the environment, then a
hard-coded default. The profile wins because it is what the shop owner edits in
the admin; the environment is the fallback for an install that has somehow lost
the row (a fresh database mid-restore, say), and the default exists so a missing
value can never stop a cashier printing a receipt.

Reads happen per call rather than being cached into module constants, so a
profile edit is visible on the next print with no restart and `override_settings`
keeps working in tests.
"""

from core import branding

DEFAULT_NAME = "Wi-Fi Hotspot"
DEFAULT_FOOTER = "Thank you for your business."
DEFAULT_CURRENCY = "KES"


def business_name() -> str:
    return branding.profile_value("business_name", DEFAULT_NAME)


def address() -> str:
    return branding.profile_value("address", "")


def phone() -> str:
    return branding.profile_value("support_phone", "")


def kra_pin() -> str:
    # Optional: Kenyan businesses quote a KRA PIN on tax invoices.
    return branding.profile_value("kra_pin", "")


def footer_note() -> str:
    return branding.profile_value("invoice_footer", DEFAULT_FOOTER)


def currency_label() -> str:
    return branding.profile_value("currency_label", DEFAULT_CURRENCY)


def logo_url() -> str:
    """URL of the uploaded logo, or "" when there is no usable logo.

    Returns "" for three cases: no profile row, no logo on it, and a logo whose
    file has gone missing (someone deleted it from the volume by hand, or a
    restore did not carry the media directory). `FieldFile.url` alone only raises
    when the field is empty -- it happily returns a URL to a file that is not
    there -- so existence is checked explicitly.

    That costs one local filesystem stat per print. Cheap, and it is the
    difference between a clean receipt and a broken-image icon on one handed to a
    customer.
    """
    profile = branding.get_profile()
    if profile is None or not profile.logo:
        return ""
    try:
        if not profile.logo.storage.exists(profile.logo.name):
            return ""
        return profile.logo.url
    except (ValueError, OSError):
        # Unreadable storage, or a name Django refuses to build a URL from.
        return ""


def as_lines() -> list[str]:
    """Address, phone and KRA PIN as printable lines, skipping anything unset."""
    lines = [address(), phone()]
    if kra_pin():
        lines.append(f"KRA PIN: {kra_pin()}")
    return [line for line in lines if line]


def alert_prefix() -> str:
    """Prefix for operator alert subjects, so alerts are attributable.

    "[Acme WiFi] Payment needs manual review" is far easier to route than the
    same subject from three different shops on one server.
    """
    name = business_name()
    return f"[{name}]" if name else ""
