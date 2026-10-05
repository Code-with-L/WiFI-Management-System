"""Per-install branding: validators, cached access, and env defaults.

The design is ONE INSTALL PER BUSINESS, so branding is a single row rather than
anything keyed to a tenant. There is deliberately no `business_id` on any other
model: moving from self-host to cloud, or between hosts, is a database dump, and
a dump that had to be rewritten per row would be a source of silent data loss.

Everything a template or an email needs goes through `get_profile()`, which reads
from the cache so the portal does not hit the database on every request. The cache
is invalidated by the post_save/post_delete signals registered in
`core.apps.CoreConfig.ready()`.
"""

import logging
import re

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.utils.deconstruct import deconstructible

log = logging.getLogger("core.branding")

# Cache key for the cached profile. The row is a singleton, so a single key is
# enough; a version suffix is not needed.
CACHE_KEY = "core:business-profile"
# Negative cache TTL: if the row is genuinely absent (a fresh install before the
# data migration ran) do not query on every single request.
CACHE_MISS_TTL = 30

DEFAULT_COLOUR = "#146b3a"
DEFAULT_CURRENCY = "KES"

# #rgb or #rrggbb. Deliberately strict, because this value is interpolated into a
# CSS `color:` declaration in several templates: anything that is not a plain hex
# triple is rejected rather than escaped.
validate_hex_colour = RegexValidator(
    regex=r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$",
    message=(
        "Enter a colour as a hex code, for example #146b3a or #0af. "
        "It must start with a # and contain only the characters 0-9 and a-f."
    ),
    code="invalid_hex_colour",
)

# A support number may legitimately be written many ways, so this fixes the
# character class and length rather than a single format. Rejecting a valid
# number is worse than accepting an odd-looking one.
validate_support_phone = RegexValidator(
    regex=r"^[0-9+()\s\-]{6,32}$",
    message=(
        "Enter a phone number using digits, spaces and the + - ( ) characters "
        "only, between 6 and 32 characters."
    ),
    code="invalid_support_phone",
)

# Optional, and some businesses quote other identifiers, so only the character
# class and length are fixed rather than the exact KRA shape.
validate_kra_pin = RegexValidator(
    regex=r"^[A-Za-z0-9\-]{3,32}$",
    message="A KRA PIN looks like P1 followed by 7 digits, e.g. P051234567X.",
    code="invalid_kra_pin",
)


@deconstructible
class validate_logo_size:
    """Reject a logo larger than `limit_bytes`, with the limit in KB or MB.

    The limit defaults to `settings.BRANDING_LOGO_MAX_BYTES` so an install can
    raise it without a code change.
    """

    message = "The logo must be {limit} or smaller."
    code = "logo_too_large"

    def __init__(self, limit_bytes=None):
        self.limit_bytes = limit_bytes

    def _limit(self):
        if self.limit_bytes is not None:
            return self.limit_bytes
        return getattr(settings, "BRANDING_LOGO_MAX_BYTES", 512 * 1024)

    @staticmethod
    def _friendly(size):
        if size >= 1024 * 1024:
            return f"{size / (1024 * 1024):.1f} MB"
        return f"{size // 1024} KB"

    def __call__(self, value):
        size = getattr(value, "size", None)
        if size is None:
            # Not an upload, or an object without a size. Nothing to measure;
            # the ImageField format check still applies.
            return
        limit = self._limit()
        if size > limit:
            raise ValidationError(
                self.message.format(limit=self._friendly(limit)),
                code=self.code,
            )

    def __eq__(self, other):
        return isinstance(other, self.__class__) and self._limit() == other._limit()


LOGO_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}

# Shapes that actually execute in a browser. An SVG served from our own origin is
# stored user input, so a script inside one would run against the portal, the
# admin and every staff session.
_SVG_ACTIVE_RE = re.compile(
    r"<\s*script|javascript\s*:|on(?:load|click|error|mouseover|focus)\s*=",
    re.IGNORECASE,
)


def check_svg_is_inert(value):
    """Refuse an SVG containing script.

    Many real logos are vectors, so banning SVG outright would be hostile. This
    checks for the constructs that execute and leaves the rest alone.
    """
    name = (getattr(value, "name", "") or "").lower()
    if not name.endswith(".svg"):
        return
    try:
        content = value.read()
    except (AttributeError, ValueError, OSError):
        return
    finally:
        # Leave the pointer where we found it for whoever reads next.
        try:
            value.seek(0)
        except (AttributeError, ValueError):
            pass

    text = (
        content.decode("utf-8", errors="ignore")
        if isinstance(content, bytes)
        else (content or "")
    )
    if _SVG_ACTIVE_RE.search(text):
        raise ValidationError(
            "That SVG contains script, which would run in your browser. "
            "Upload a plain logo, or export it as a PNG.",
            code="svg_contains_script",
        )


def env_defaults():
    """Branding taken from the environment, used to seed the row on first run.

    Read fresh every call rather than at import time so `override_settings` works
    in tests and a value changed at runtime is picked up without a restart.
    """
    return {
        "business_name": getattr(settings, "BILLING_BUSINESS_NAME", "") or "Wi-Fi Hotspot",
        "primary_colour": getattr(settings, "BRANDING_PRIMARY_COLOUR", "") or DEFAULT_COLOUR,
        "support_phone": getattr(settings, "BILLING_PHONE", "") or "",
        "address": getattr(settings, "BILLING_ADDRESS", "") or "",
        "kra_pin": getattr(settings, "BILLING_KRA_PIN", "") or "",
        "currency_label": getattr(settings, "BRANDING_CURRENCY_LABEL", "") or DEFAULT_CURRENCY,
        "welcome_en": getattr(settings, "BRANDING_WELCOME_EN", "") or "",
        "welcome_sw": getattr(settings, "BRANDING_WELCOME_SW", "") or "",
        "invoice_footer": getattr(settings, "BILLING_FOOTER_NOTE", "") or "",
        "portal_domain": getattr(settings, "PORTAL_DOMAIN", "") or "",
    }


def get_profile():
    """The BusinessProfile row, or None when there is not one yet.

    Cached, because the portal renders it on every page and a shop's homepage is
    the most-hit view in the system. Returns None rather than raising: templates
    and `billing.conf` both have sensible fallbacks, and a missing or unreadable
    branding row must not take the payment page down.

    A database error is swallowed on purpose and only a `django.db.Error`, not
    anything broader. Losing the brand is recoverable; refusing to take a
    payment because the brand could not be read is not. Everything that reaches
    a customer goes through `profile_value`, which falls back to the environment
    defaults, so the practical effect of a database hiccup is that the shop name
    reverts for the length of one cache entry rather than the site going down.
    """
    cached = cache.get(CACHE_KEY)
    if cached is not None:
        # A cached miss is stored as the empty string, not None, because
        # cache.get cannot tell "absent" from "cached None".
        return cached or None

    from django.db import Error as DatabaseError

    from core.models import BusinessProfile

    try:
        profile = BusinessProfile.objects.first()
    except DatabaseError:
        # Deliberately not cached: the database may come straight back, and
        # caching a failure would keep the fallback name in place for the TTL.
        log.warning("Could not read the business profile; using env defaults.")
        return None

    cache.set(CACHE_KEY, profile or "", CACHE_MISS_TTL)
    return profile


def invalidate_cache(**_kwargs):
    """Drop the cached profile. Wired to post_save and post_delete."""
    cache.delete(CACHE_KEY)


def profile_value(field, default=""):
    """Read one field from the profile, falling back to the environment.

    Every branding read goes through here so that "no profile row yet" and "field
    left blank" behave identically: the install still shows a usable name rather
    than an empty header.
    """
    profile = get_profile()
    if profile is not None:
        value = getattr(profile, field, "")
        if value:
            return value
    return env_defaults().get(field, default)


def business_name():
    return profile_value("business_name", "Wi-Fi Hotspot")


def primary_colour():
    """A colour that is always safe to interpolate into a CSS declaration.

    The profile field is validated, but an environment default read by
    `env_defaults()` is not, so a typo in a `.env` would otherwise reach a
    `<style>` block. RegexValidator raises rather than returning a value, hence
    the try/except.
    """
    value = profile_value("primary_colour", DEFAULT_COLOUR)
    try:
        validate_hex_colour(value)
    except ValidationError:
        log.warning(
            "primary_colour %r is not a hex colour; using the default.", value
        )
        return DEFAULT_COLOUR
    return value


def currency_label():
    return profile_value("currency_label", DEFAULT_CURRENCY)


def portal_domain():
    return profile_value("portal_domain", "")
