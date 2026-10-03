"""Portal forms.

Phone validation delegates to `core.validators.normalize_kenyan_phone` so the
portal and the rest of the project agree on exactly what a valid number is, and
so what a customer types is stored normalized.
"""

from django import forms

from core.validators import normalize_kenyan_phone
from django.core.exceptions import ValidationError

from .services import normalize_voucher_code

# Blocks obvious bot noise before it reaches the database.
MAX_PHONE_LENGTH = 20
MAX_CODE_LENGTH = 16


class NormalizedPhoneField(forms.CharField):
    """A phone field that cleans to `254XXXXXXXX`.

    Overriding `clean` rather than adding a validator is deliberate: Django
    discards a validator's return value, so a validator cannot rewrite the input.
    """

    default_validators = []

    def clean(self, value):
        value = super().clean(value)
        try:
            return normalize_kenyan_phone(value)
        except ValidationError as exc:
            # Name a concrete example: customers type this on a phone keypad
            # and "invalid" alone is not actionable.
            raise ValidationError(
                "Enter a valid phone number, for example 0712345678 or 0112345678."
            ) from exc


class BuyForm(forms.Form):
    """Step 1 of the purchase flow: which phone pays for it."""

    phone = NormalizedPhoneField(
        max_length=MAX_PHONE_LENGTH,
        label="Phone number",
        widget=forms.TextInput(
            attrs={
                "inputmode": "tel",  # numeric keypad on a phone
                "autocomplete": "tel",
                "placeholder": "07XX XXX XXX",
                "autocapitalize": "off",
                "autocorrect": "off",
            }
        ),
    )

    def __init__(self, *args, package=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.package = package


class LoginForm(forms.Form):
    """Sign in with a phone number and a voucher code. No password."""

    phone = NormalizedPhoneField(
        max_length=MAX_PHONE_LENGTH,
        label="Phone number",
        widget=forms.TextInput(
            attrs={
                "inputmode": "tel",
                "autocomplete": "tel",
                "placeholder": "07XX XXX XXX",
                "autocapitalize": "off",
            }
        ),
    )
    code = forms.CharField(
        max_length=MAX_CODE_LENGTH,
        label="Voucher code",
        widget=forms.TextInput(
            attrs={
                # Codes are upper-case letters and digits.
                "autocapitalize": "characters",
                "autocorrect": "off",
                "spellcheck": "false",
                "placeholder": "ABCD2345",
            }
        ),
    )

    def clean_code(self):
        return normalize_voucher_code(self.cleaned_data["code"])


class RedeemForm(forms.Form):
    """Activate a code bought by cash or over WhatsApp."""

    phone = NormalizedPhoneField(
        max_length=MAX_PHONE_LENGTH,
        label="Phone number",
        widget=forms.TextInput(
            attrs={
                "inputmode": "tel",
                "autocomplete": "tel",
                "placeholder": "07XX XXX XXX",
                "autocapitalize": "off",
            }
        ),
    )
    code = forms.CharField(
        max_length=MAX_CODE_LENGTH,
        label="Voucher code",
        widget=forms.TextInput(
            attrs={
                "autocapitalize": "characters",
                "autocorrect": "off",
                "spellcheck": "false",
                "placeholder": "ABCD2345",
            }
        ),
    )

    def clean_code(self):
        return normalize_voucher_code(self.cleaned_data["code"])


class RecoverForm(forms.Form):
    """Step 1 of recovery: which number to look up."""

    phone = NormalizedPhoneField(
        max_length=MAX_PHONE_LENGTH,
        label="Phone number",
        widget=forms.TextInput(
            attrs={
                "inputmode": "tel",
                "autocomplete": "tel",
                "placeholder": "07XX XXX XXX",
                "autocapitalize": "off",
            }
        ),
    )


class RevealCodeForm(forms.Form):
    """Step 2 of recovery: prove ownership with the M-Pesa receipt."""

    receipt = forms.CharField(
        max_length=64,
        label="M-Pesa receipt",
        widget=forms.TextInput(
            attrs={
                "autocapitalize": "characters",
                "autocorrect": "off",
                "spellcheck": "false",
                "placeholder": "QJG7RT61SV",
            }
        ),
    )

    def clean_receipt(self):
        return (self.cleaned_data["receipt"] or "").strip().upper()