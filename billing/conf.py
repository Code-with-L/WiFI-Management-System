"""Business details printed on invoices and receipts.

Read from settings on every call rather than copied into module constants at
import time. That keeps `override_settings` working in tests, and means a setting
changed at runtime is picked up without a restart.

Only the name has a fallback: a missing address or KRA PIN must not stop a cashier
printing a receipt.
"""

from django.conf import settings

DEFAULT_NAME = "Wi-Fi Hotspot"
DEFAULT_FOOTER = "Thank you for your business."


def business_name() -> str:
    return getattr(settings, "BILLING_BUSINESS_NAME", "") or DEFAULT_NAME


def address() -> str:
    return getattr(settings, "BILLING_ADDRESS", "")


def phone() -> str:
    return getattr(settings, "BILLING_PHONE", "")


def kra_pin() -> str:
    # Optional: Kenyan businesses quote a KRA PIN on tax invoices.
    return getattr(settings, "BILLING_KRA_PIN", "")


def footer_note() -> str:
    return getattr(settings, "BILLING_FOOTER_NOTE", "") or DEFAULT_FOOTER


def as_lines() -> list[str]:
    """Address, phone and KRA PIN as printable lines, skipping anything unset."""
    lines = [address(), phone()]
    if kra_pin():
        lines.append(f"KRA PIN: {kra_pin()}")
    return [line for line in lines if line]