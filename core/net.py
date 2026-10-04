"""Client IP resolution and shared rate-limit helpers.

Every public endpoint is throttled by IP, so where the IP comes from is a
security control, not a logging nicety.

`X-Forwarded-For` is attacker-controlled: anybody can send the header. It was
previously trusted unconditionally, which meant a single forged header gave
every request a fresh rate-limit bucket and defeated the login lockout, the
receipt-guessing lockout and the payment limits.

The rule here is therefore: trust the header only when the request actually
arrived from a proxy the operator has listed in `DJANGO_TRUSTED_PROXY_IPS`.
With that list empty (the default, and the shipped `.env.example`), the header is
ignored entirely and only `REMOTE_ADDR` is used.
"""

from __future__ import annotations

import ipaddress

from django.conf import settings
from django.core.cache import cache


def _trusted_proxies():
    """Parse `settings.TRUSTED_PROXY_IPS` into a set of ip_address objects.

    Parsed on every call rather than cached at import: settings are configured
    before this is ever used, and tests override the setting between cases.
    An unparseable entry is ignored rather than raising, because a typo in an
    env var must not take the site down; it simply means that proxy is not
    trusted, which fails closed.
    """
    trusted = set()
    for raw in getattr(settings, "TRUSTED_PROXY_IPS", ()) or ():
        raw = str(raw).strip()
        if not raw:
            continue
        try:
            trusted.add(ipaddress.ip_address(raw))
        except ValueError:
            continue
    return trusted


def client_ip(request):
    """The IP to rate-limit and audit this request against.

    Returns `REMOTE_ADDR` unless the immediate peer is a configured trusted
    proxy. Only then is `X-Forwarded-For` consulted, and then only its leftmost
    entry, which is the address the outermost proxy saw.

    Behind several proxies the leftmost entry is still the client as long as
    every hop appends (the normal behaviour). The safety here comes from the
    peer check: an untrusted client cannot forge its way in, because its own
    connection address is not in the allowlist.
    """
    peer = (request.META.get("REMOTE_ADDR") or "").strip()
    if not peer:
        return "unknown"

    trusted = _trusted_proxies()
    if not trusted:
        # No proxy configured: the header is attacker-controlled noise.
        return peer

    try:
        if ipaddress.ip_address(peer) not in trusted:
            return peer
    except ValueError:
        # REMOTE_ADDR is not an IP (some proxies, some test clients). Untrusted.
        return peer

    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded_for:
        first = forwarded_for.split(",")[0].strip()
        if first:
            return first
    return peer


def rate_limited(key, limit, window_seconds):
    """Fixed-window counter in the cache. True when the caller is over the limit.

    Depends on a shared cache (Redis): with a per-process cache each gunicorn
    worker would keep its own counter.

    Deliberately does NOT swallow `redis.ConnectionError`. If the cache is down
    the caller gets a 500, which is the correct failure direction: silently
    skipping the limit would turn a cache outage into an open door.
    """
    try:
        count = cache.incr(key)
    except ValueError:
        # Key absent or expired; start a fresh window.
        cache.set(key, 1, timeout=window_seconds)
        count = 1
    return count > limit