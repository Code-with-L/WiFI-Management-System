"""Cross-cutting models, validators and helpers shared by the hotspot apps."""

import importlib
import logging

from django.apps import AppConfig
from django.conf import settings

log = logging.getLogger("hotspot.startup")


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"
    verbose_name = "Core"

    def ready(self):
        """Register the deployment checks and warn loudly about a bad topology.

        The system checks in `core.checks` only run for management commands and
        `runserver`. Gunicorn does not run them, so a misconfigured deployment
        would start up silently. Logging the same conditions here means the
        warning appears in the container log for every process that boots.
        """
        # Imported for its side effect: importing core.checks runs the
        # @register(Tags.security, deploy=True) decorators, which is what puts
        # those checks in Django's registry. importlib rather than a plain
        # `from core import checks`, because an unused name is a lint error and
        # CI runs pyflakes, which does not honour `# noqa`.
        importlib.import_module("core.checks")

        self._warn_about_topology()

    @staticmethod
    def _warn_about_topology():
        if settings.DEBUG:
            return

        if not settings.TRUSTED_PROXY_IPS:
            log.warning(
                "DJANGO_TRUSTED_PROXY_IPS is empty and DJANGO_DEBUG is off. If a "
                "reverse proxy is in front of gunicorn, every request will look "
                "like it came from the proxy, so all per-IP rate limits share one "
                "bucket. Set DJANGO_TRUSTED_PROXY_IPS to the proxy's address. "
                "Ignore this only if gunicorn is reached directly."
            )

        if settings.GUNICORN_BIND_HOST not in {"127.0.0.1", "::1", "localhost"}:
            log.warning(
                "GUNICORN_BIND_HOST is %r, so gunicorn is published on every "
                "interface. /admin/ is then reachable directly, bypassing the TLS "
                "proxy. Use 127.0.0.1 in production.",
                settings.GUNICORN_BIND_HOST,
            )