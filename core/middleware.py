"""Redacted request logging.

Daraja's callback is an unsigned JSON POST to a URL, which means the only thing
that distinguishes a genuine notification from an attacker's forgery is a long
random token embedded in the path (`/api/pay/cb/<token>/`). Safaricom cannot send
a custom header on that request, so the secret has to stay in the URL.

That makes the access log a liability: gunicorn's default access log format
records the full request line, so every legitimate callback Safaricom delivers
wrote the live secret to stdout, and from there to journald, Docker's json log
and whatever log shipper the operator runs. Anyone with log read access could
then forge a settlement. The payment status endpoint leaked its token the same
way through the query string.

The split implemented here:

- gunicorn's access log records IP, method, status, bytes, duration and user
  agent -- but NOT the path or query string (see `entrypoint.sh`).
- this middleware logs the path itself, after replacing anything secret.

So the access log keeps its diagnostic value and loses nothing an operator
actually needs, and the one genuinely sensitive value in the URL never reaches a
log file.
"""

from __future__ import annotations

import logging
import re

from payments.daraja import CALLBACK_PATH_PREFIX

logger = logging.getLogger("hotspot.request")


# The callback secret: any path segment following the callback prefix.
#
# Built from CALLBACK_PATH_PREFIX rather than hardcoded, so renaming the route
# cannot leave the redactor still matching the old path -- which would silently
# stop redacting, and the symptom is a live secret sitting in the logs.
#
# re.escape matters: the prefix is interpolated into a pattern, and an unescaped
# '.' or '/' would quietly widen the match.
_CALLBACK_SECRET_RE = re.compile(
    r"(?P<prefix>" + re.escape(CALLBACK_PATH_PREFIX) + r")(?P<secret>[^/]+)/"
)

# The payment status token, passed as ?token=... on the JSON API.
_TOKEN_PARAM_RE = re.compile(r"(?P<key>[?&]token=)(?P<value>[^&\s]+)")


def redacted_path(request):
    """The request path and query with every known secret value replaced.

    Returns something safe to write to a log file.
    """
    full_path = request.get_full_path()
    full_path = _CALLBACK_SECRET_RE.sub(r"\g<prefix>***/", full_path)
    full_path = _TOKEN_PARAM_RE.sub(r"\g<key>***", full_path)
    return full_path


class RedactedRequestLogMiddleware:
    """Log method, redacted path and status for every request.

    Deliberately does not record the body, the session cookie, the
    Authorization header or any header value, since all of those carry personal
    data or credentials on this site.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        logger.info(
            "%s %s %s",
            request.method,
            redacted_path(request),
            response.status_code,
        )
        return response