"""Response headers for the customer portal.

The settings module already turns on the production-only set (HSTS, secure
cookies) when DEBUG is off. These are the headers that are safe and useful in
both environments, applied only to portal pages so the admin keeps its own
behaviour.
"""

SECURITY_HEADERS = {
    # Stops MIME sniffing turning a JSON response into something executable.
    "X-Content-Type-Options": "nosniff",
    # Voucher codes and receipts should not leak to other sites via the Referer.
    "Referrer-Policy": "no-referrer",
    # The portal is a phone-facing app, not a frame target.
    "X-Frame-Options": "DENY",
    # Nothing here loads third-party code: no CDN, no analytics, no fonts.
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'none'"
    ),
}


class PortalSecurityHeadersMiddleware:
    """Attach conservative security headers to portal responses.

    Deliberately does not set HSTS or the secure-cookie flags: those need to
    know whether the deployment is behind TLS, which is settings' job.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        for header, value in SECURITY_HEADERS.items():
            response.setdefault(header, value)
        return response