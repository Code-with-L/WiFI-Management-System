"""Client IP resolution and shared rate-limit helpers.

Every public endpoint is throttled by IP, so where the IP comes from is a
security control, not a logging nicety.

A header is attacker-controlled: anybody can send `X-Forwarded-For`. It was
previously trusted unconditionally, which meant a single forged header gave
every request a fresh rate-limit bucket and defeated the login lockout, the
receipt-guessing lockout and the payment limits.

The rule here is therefore: a header is consulted ONLY when the request actually
arrived from a proxy the operator has listed in `DJANGO_TRUSTED_PROXY_IPS`. With
that list empty (the default, and the shipped `.env.example`) every header is
ignored and only `REMOTE_ADDR` is used.

WHICH HEADER
------------
`DJANGO_CLIENT_IP_HEADER` chooses it:

  remote_addr          never read a header. The socket peer, full stop.
  x_forwarded_for      default. The conventional proxy chain header.
  cf_connecting_ip     Cloudflare's single-value header, for a tunnel in front.

CHOOSING WHICH X-Forwarded-For ENTRY
------------------------------------
The **rightmost entry that is not a trusted proxy**. This is the only correct
choice, and it is worth being explicit about why, because the leftmost entry --
the intuitive reading, and what a lot of code does -- is forgeable.

A well-behaved proxy *appends* the address it received the request from. So for
a real request through two proxies:

    X-Forwarded-For: 203.0.113.9, 172.18.0.5      <- client, then inner proxy
    REMOTE_ADDR: 172.29.0.1                       <- outer proxy (trusted)

Reading the rightmost non-trusted entry: 172.18.0.5 is a trusted proxy so skip
it, and 203.0.113.9 is the client. Correct.

Now the same request from an attacker who sends their own header first. The
outer proxy appends, so nginx turns `X-Forwarded-For: 6.6.6.6` into:

    X-Forwarded-For: 6.6.6.6, 203.0.113.9
    REMOTE_ADDR: 172.29.0.1

The leftmost entry is now the attacker's own forged `6.6.6.6`, and a limiter
keyed on it hands every forged request a fresh bucket. Walking from the right,
the first untrusted entry is still the real 203.0.113.9, because everything to
its left was written by the client and everything to its right by trusted
proxies. The forged value is discarded.

If every entry in the chain is a trusted proxy then there is no client address
in the header at all, and the socket peer is returned rather than inventing one.
"""

from __future__ import annotations

import ipaddress

from django.conf import settings
from django.core.cache import cache

# The header names DJANGO_CLIENT_IP_HEADER accepts, mapped to the WSGI META key
# Django exposes them as. Kept as data so an unknown value is a configuration
# error rather than an AttributeError deep inside a request.
_HEADER_META_KEYS = {
    "remote_addr": None,
    "x_forwarded_for": "HTTP_X_FORWARDED_FOR",
    "cf_connecting_ip": "HTTP_CF_CONNECTING_IP",
}

VALID_CLIENT_IP_HEADERS = tuple(_HEADER_META_KEYS)


def client_ip_header():
    """The configured header name, lower-cased and validated.

    An unrecognised value falls back to `remote_addr` rather than raising: a typo
    in an env var must not take the site down, and `remote_addr` is the choice
    that trusts nothing.
    """
    raw = str(getattr(settings, "CLIENT_IP_HEADER", "x_forwarded_for") or "")
    name = raw.strip().lower()
    return name if name in _HEADER_META_KEYS else "remote_addr"


def _trusted_proxies():
    """Parse `settings.TRUSTED_PROXY_IPS` into matchable network objects.

    Accepts both bare addresses (`172.29.0.1`) and CIDR blocks
    (`172.29.0.0/24`, `fd00::/8`), because a Docker bridge subnet is not a
    single address and listing all 254 of them is how an operator ends up with a
    list that silently rots.

    Parsed on every call rather than cached at import: settings are configured
    before this is ever used, and tests override the setting between cases. An
    unparseable entry is ignored rather than raising, because a typo must not
    take the site down; it simply means that proxy is not trusted, which fails
    closed.
    """
    networks = []
    for raw in getattr(settings, "TRUSTED_PROXY_IPS", ()) or ():
        raw = str(raw).strip()
        if not raw:
            continue
        try:
            networks.append(ipaddress.ip_network(raw, strict=False))
        except ValueError:
            continue
    return networks


def _parse_ip(value):
    """Parse one address, tolerating the forms that appear in real headers.

    Returns an `ip_address`, or None. Handles:
      - bracketed IPv6 as it appears in Host headers, `[::1]`
      - an IPv6 zone id, `fe80::1%eth0`
      - an IPv6 address with a port, `[::1]:8000`
      - IPv4 with a port, `10.0.0.1:8000` (a port in X-Forwarded-For is not
        standard, but proxies have been known to add one and rejecting the whole
        entry would silently fall back to the peer)
    """
    candidate = (value or "").strip()
    if not candidate:
        return None

    # Strip a zone id before anything else: fe80::1%eth0 must not be treated as
    # malformed just because of the suffix.
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]

    if candidate.startswith("["):
        # [::1] or [::1]:8000
        closing = candidate.find("]")
        if closing == -1:
            return None
        candidate = candidate[1:closing]
    elif candidate.count(":") == 1:
        # Exactly one colon: either IPv4:port, or a bare IPv6 has no single colon.
        head, _, tail = candidate.rpartition(":")
        if head and tail.isdigit() and "." in head:
            candidate = head

    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _is_trusted(address, networks):
    if address is None:
        return False
    for network in networks:
        # Comparing across families raises TypeError, so guard it: an IPv6 client
        # is never inside an IPv4 network and vice versa.
        if address.version != network.version:
            continue
        if address in network:
            return True
    return False


def client_ip(request):
    """The IP to rate-limit and audit this request against.

    Returns the socket peer unless a header is configured AND the peer is a
    trusted proxy. Only then is the header read, and only its rightmost
    untrusted entry.
    """
    peer = (request.META.get("REMOTE_ADDR") or "").strip()
    if not peer:
        return "unknown"

    header = client_ip_header()
    if header == "remote_addr":
        return peer

    networks = _trusted_proxies()
    if not networks:
        # No proxy configured: the header is attacker-controlled noise.
        return peer

    if not _is_trusted(_parse_ip(peer), networks):
        # The request did not come from our proxy, so any header on it was typed
        # by the caller. This is the line that makes header trust safe.
        return peer

    meta_key = _HEADER_META_KEYS[header]
    raw = (request.META.get(meta_key) or "").strip()
    if not raw:
        # A trusted proxy that set no header. Falling back to the peer puts every
        # caller in one bucket, which applies the limit shop-wide -- see
        # core.checks, which warns about exactly this pairing.
        return peer

    if header == "cf_connecting_ip":
        # Single value, never a chain.
        candidate = _parse_ip(raw.split(",")[0])
        if candidate is None:
            return peer
        return str(candidate)

    # x_forwarded_for: a comma-separated chain, oldest first.
    chain = [entry.strip() for entry in raw.split(",") if entry.strip()]
    if not chain:
        return peer

    for entry in reversed(chain):
        candidate = _parse_ip(entry)
        if candidate is None:
            # Malformed entry: skip rather than return it. Returning it would put
            # a junk string into a cache key shared with every other junk string.
            continue
        if _is_trusted(candidate, networks):
            # Another one of our proxies. Keep walking towards the client.
            continue
        # Returned parsed and re-rendered, not as the raw header text, so the
        # value is a canonical address: `[2001:db8::1]` and `2001:db8::1` must
        # not become two rate-limit buckets, and the audit log should read the
        # same address whatever form the proxy used.
        return str(candidate)

    # Every entry was a trusted proxy, so the header holds no client address.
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
