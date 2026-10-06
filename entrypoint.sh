#!/bin/sh
# Container entrypoint for the `web` service.
set -e

echo "==> Applying database migrations"
python manage.py migrate --noinput

echo "==> Collecting static files"
python manage.py collectstatic --noinput

echo "==> Starting gunicorn on ${GUNICORN_BIND:-0.0.0.0:8000}"
# The access log deliberately omits the path and query string.
#
# The payment callback authenticates Safaricom's notification with a secret token
# in the URL path (/api/pay/cb/<token>/), and the payment status endpoint takes
# its token as ?token=. Gunicorn's default format records the whole request line,
# so every callback Safaricom ever delivered wrote the live secret to stdout and
# from there into any log shipper. Anyone able to read the logs could then forge
# a settlement.
#
# The path is not lost: core.middleware.RedactedRequestLogMiddleware logs it with
# those secrets replaced, so the access log keeps its diagnostic value without
# ever writing the secret. Do not add %r, %U or %q back to this format.
#
# On GUNICORN_BIND: the container-side default is 0.0.0.0 and that is required,
# not a loose default. Docker publishes a port by forwarding to the container's
# network interface, so a gunicorn bound to 127.0.0.1 inside the container cannot
# be reached through the published port and the site returns 502. What keeps
# gunicorn off the internet is the host side of the mapping in
# docker-compose.yml, which binds to 127.0.0.1 by default
# (GUNICORN_BIND_HOST). Only nginx on the host can then reach it.
exec gunicorn hotspot.wsgi:application \
    --bind "${GUNICORN_BIND:-0.0.0.0:8000}" \
    --workers "${GUNICORN_WORKERS:-3}" \
    --timeout "${GUNICORN_TIMEOUT:-60}" \
    --access-logfile - \
    --access-logformat '%(h)s %(m)s %(s)s %(b)s %(D)sus "%(a)s"' \
    --error-logfile -