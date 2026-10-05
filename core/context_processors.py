"""Expose the BusinessProfile to every template.

Registered globally rather than per-app, because branding has to reach the
portal, the invoices, the dashboard and the admin, and a context processor in
one place is less error-prone than remembering to add it to five render calls.

Two shapes are exposed on purpose:

* `business` -- the cached BusinessProfile row, or None. Use it where a template
  genuinely needs the whole record (the logo's `.url`, for example).
* Flattened fallbacks -- `business_name`, `business_colour`, `currency_label`,
  `welcome_text`, `invoice_footer`, `support_phone`. These come from
  `branding.profile_value()`, which prefers the row and falls back to the
  environment and then to a built-in default, so a template never renders an
  empty shop name just because the row has not been created yet.

Nothing here marks a value safe. Every field is stored text and Django
autoescapes it, which is what keeps a shop name containing `<` or a logo
filename containing a quote from breaking the page.
"""

from django.utils.functional import SimpleLazyObject

from core import branding


def business(request):
    """Add the branding values to the template context."""
    return {
        "business": SimpleLazyObject(branding.get_profile),
        # SimpleLazyObject each, so a page that renders one branding value does
        # not pay for all of them, and `SimpleLazyObject` still defers the first
        # database read until something is actually printed.
        "business_name": SimpleLazyObject(branding.business_name),
        "business_colour": SimpleLazyObject(branding.primary_colour),
        "currency_label": SimpleLazyObject(branding.currency_label),
        "support_phone": SimpleLazyObject(
            lambda: branding.profile_value("support_phone", "")
        ),
        "invoice_footer": SimpleLazyObject(
            lambda: branding.profile_value("invoice_footer", "")
        ),
    }
