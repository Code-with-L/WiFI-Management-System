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
        """Register the deployment checks and wire up branding.

        Two side-effect imports happen here rather than at module scope:

        * `core.checks` runs its @register decorators, which is what puts those
          checks in Django's registry.
        * `core.signals` connects the cache-invalidation receivers.

        Both use importlib rather than a plain `from ... import ...`, because an
        unused name is a lint error and CI runs pyflakes, which does not honour
        `# noqa`.
        """
        importlib.import_module("core.checks")
        importlib.import_module("core.signals")

        self._warn_about_topology()
        self._apply_admin_branding()

    @staticmethod
    def _apply_admin_branding():
        """Title the admin site with the business name, lazily.

        Deliberately lazy. `ready()` runs before the database connection is
        usable, so reading the profile here would either raise or trigger
        Django's "accessing the database during app initialization" warning. A
        `lazy` proxy defers the read to render time, which is a normal request,
        and lets a shop owner rename themselves without a redeploy.

        The admin renders `{{ site_header }}` / `{{ site_title }}` in its own
        templates, and a lazy str proxy resolves on exactly that coercion, so no
        template override is needed.
        """
        from django.contrib import admin
        from django.utils.functional import lazy

        from core import branding

        # Only assign if an operator has not already overridden it deliberately.
        if admin.site.site_header == "Django administration":
            admin.site.site_header = lazy(
                lambda: f"{branding.business_name()} administration", str
            )()
        if admin.site.site_title == "Django site admin":
            admin.site.site_title = lazy(branding.business_name, str)()
        if admin.site.index_title == "Site administration":
            admin.site.index_title = lazy(lambda: "Operations", str)()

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
