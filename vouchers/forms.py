from django import forms

from packages.models import Package


class BulkVoucherForm(forms.Form):
    """Drives the "generate vouchers in bulk" admin page."""

    package = forms.ModelChoiceField(
        queryset=Package.objects.none(),  # replaced in __init__ with active packages
        label="Package",
        help_text="Only active packages can be sold.",
    )
    quantity = forms.IntegerField(
        min_value=1,
        max_value=5000,
        initial=50,
        help_text="How many vouchers to generate (max 5000).",
    )
    valid_for_days = forms.IntegerField(
        required=False,
        min_value=0,
        max_value=365,
        initial=0,
        help_text=(
            "Print-ahead stock only: days before the voucher expires. "
            "Leave 0 so the clock starts when the customer activates it."
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["package"].queryset = Package.objects.filter(is_active=True)

    def clean_valid_for_days(self):
        # Empty input means "no absolute expiry".
        return self.cleaned_data.get("valid_for_days") or 0