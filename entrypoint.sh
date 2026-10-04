#!/bin/sh
# Container entrypoint for the `web` service.
set -e

echo "==> Applying database migrations"
python manage.py migrate --noinput

echo "==> Collecting static files"
python manage.py collectstatic --noinput

echo "==> Starting gunicorn on 0.0.0.0:${GUNICORN_PORT:-8000}"
# The access log deliberately omits the path and query string.
#
# The M-Pesa callback authenticates Safaricom's notification with a secret token
# in the URL path, and the payment status endpoint takes its token as ?token=.
# Gunicorn's default format records the whole request line, so every callback
# Safaricom ever delivered wrote the live secret to stdout and from there into
# any log shipper. Anyone able to read the logs could then forge a settlement.
#
# The path is not lost: core.middleware.RedactedRequestLogMiddleware logs it with
# those secrets replaced, so the access log keeps its diagnostic value without
# ever writing the secret. Do not add %r, %U or %q back to this format.
exec gunicorn hotspot.wsgi:application \
    --bind "0.0.0.0:${GUNICORN_PORT:-8000}" \
    --workers "${GUNICORN_WORKERS:-3}" \
    --timeout "${GUNICORN_TIMEOUT:-60}" \
    --access-logfile - \
    --access-logformat '%(h)s %(m)s %(s)s %(b)s %(D)sus "%(a)s"' \
    --error-logfile -