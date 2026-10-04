"""Editing an invoice: the parts that need a form.

Invoices are changed through a small formset rather than a generated ModelForm so
the rules stay explicit: a draft may be edited, an issued one may not, and each
line takes its description and price from the product at the moment it is saved
rather than trusting whatever the browser posted.
"""

from decimal import Decimal

from django import forms
from django.forms import formset_factory

from .models import Invoice, InvoiceItem, Product


class InvoiceForm(forms.ModelForm):
    class Meta:
        model = Invoice
        fields = [
            "customer", "customer_name", "customer_phone",
            "payment_method", "mpesa_receipt", "notes",
        ]
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3}),
        }


class InvoiceItemForm(forms.ModelForm):
    class Meta:
        model = InvoiceItem
        fields = ["product", "description", "qty", "unit_price"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].queryset = Product.objects.filter(is_active=True)
        self.fields["product"].required = False
        self.fields["product"].empty_label = "-- free text --"
        self.fields["unit_price"].required = False
        self.fields["unit_price"].min_value = Decimal("0.00")
        self.fields["qty"].min_value = 1
        # The model keeps description and qty required, so an issued line can
        # never be nameless. The *form* relaxes them because the formset always
        # renders spare blank rows; clean() below rejects only half-filled ones.
        self.fields["description"].required = False
        self.fields["qty"].required = False

    def clean(self):
        cleaned = super().clean()
        product = cleaned.get("product")
        description = (cleaned.get("description") or "").strip()
        # The formset always renders spare blank rows for extra items. A row with
        # neither a product nor a description means "nothing here", and services
        # drops it; only a half-filled row is an error worth reporting.
        if not product and not description:
            return cleaned
        if not cleaned.get("qty"):
            raise forms.ValidationError("Enter a quantity of at least 1.")
        return cleaned


# A plain formset, not an inlineformset: services.set_lines() replaces every line
# on save, so there is no existing child form to track and the inline machinery
# would only get in the way. Six blank rows cover a normal counter sale without
# needing JavaScript to add another.
InvoiceItemFormSet = formset_factory(
    InvoiceItemForm, extra=6, can_delete=False)


class VoidForm(forms.Form):
    """Voiding always needs a reason; it is the only thing that explains a gap."""

    reason = forms.CharField(
        label="Reason",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Recorded with your name and the time. Required.",
    )


class MarkPaidForm(forms.Form):
    payment_method = forms.ChoiceField(choices=Invoice.PaymentMethod.choices)
    mpesa_receipt = forms.CharField(
        required=False, max_length=64,
        help_text="M-Pesa confirmation code, if paid by M-Pesa.")