"""Deployment configuration checks.

These surface at `manage.py check` and `manage.py check --deploy`, so they are a
release gate rather than advice buried in a README.

The important one is the trusted-proxy pairing. `DJANGO_TRUSTED_PROXY_IPS` has
no safe default, because the correct value depends on whether a proxy is actually
in front, and neither default is safe in the wrong topology:

  empty, no proxy     correct: X-Forwarded-For is attacker-controlled and ignored
  empty, proxy in front
                      wrong: every request looks like it came from the proxy, so
                      the per-IP rate limits collapse into a single shared bucket
                      and one attacker exhausts the limit for everyone
  populated, no proxy
                      wrong: X-Forwarded-For is believed again, so any client can
                      mint a fresh rate-limit bucket per request

"I put nginx in front and forgot to set this" is the common case and the
dangerous one, so it warns loudly at startup instead of waiting to be found.
"""

from django.conf import settings
from django.core.checks import Tags, Warning, register


@register(Tags.security, deploy=True)
def trusted_proxy_configuration(app_configs, **kwargs):
    """Warn when DEBUG is off and no trusted proxy is configured."""
    if settings.DEBUG:
        return []

    if settings.TRUSTED_PROXY_IPS:
        return []

    return [
        Warning(
            "DJANGO_TRUSTED_PROXY_IPS is empty while DJANGO_DEBUG is off.",
            hint=(
                "If a reverse proxy (nginx/Caddy/Traefik) terminates TLS in front of "
                "gunicorn, every request will appear to come from the proxy's own IP, "
                "so all per-IP rate limits (portal sign-in, redeem, lost-code "
                "recovery, payment initiation) share one bucket and a single client "
                "can exhaust the limit for everyone. Set "
                "DJANGO_TRUSTED_PROXY_IPS to the proxy's address, e.g. "
                "DJANGO_TRUSTED_PROXY_IPS=172.18.0.1, and make sure the proxy SETS "
                "X-Forwarded-For rather than appending to it. Leave it empty if and "
                "only if gunicorn is reached directly."
            ),
            id="core.W001",
        )
    ]


@register(Tags.security, deploy=True)
def gunicorn_exposure(app_configs, **kwargs):
    """Warn if the host side of the gunicorn port is published on all interfaces."""
    if settings.DEBUG:
        return []

    if settings.GUNICORN_BIND_HOST in {"127.0.0.1", "::1", "localhost"}:
        return []

    return [
        Warning(
            "GUNICORN_BIND_HOST is set to "
            f"{settings.GUNICORN_BIND_HOST!r}, which publishes gunicorn on every "
            "interface.",
            hint=(
                "That exposes /admin/ and the whole site directly to the network, "
                "bypassing the TLS proxy, its security headers and its rate "
                "limiting. Use 127.0.0.1 and let nginx be the only thing that "
                "reaches gunicorn. 0.0.0.0 is for local development only."
            ),
            id="core.W002",
        )
    ]