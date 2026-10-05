"""Tests for the hardening configuration added after the security audit.

Three things are covered:

1. `redis_url_with_password`, which had a real bug: it rebuilt the URL from the
   wrong side of the "redis://" separator and silently deleted the scheme,
   producing "://:pass@host/0" instead of "redis://:pass@host/0".
2. The production guards, which must refuse to boot rather than run insecurely.
3. The trusted-proxy and gunicorn-exposure checks, which warn at startup.

The guard tests reload `hotspot.settings` with a patched environment, so they
are slower than the rest of the suite and reload carefully to leave the module
as they found it.
"""

import importlib
import os
from contextlib import contextmanager

from django.core.checks import Warning as CheckWarning
from django.test import SimpleTestCase, TestCase, override_settings

from core import checks
from hotspot.settings import redis_url_with_password


class RedisUrlInjectionTests(SimpleTestCase):
    """The scheme must survive, and the password must be injected exactly once."""

    PASSWORD = "s3cret-password-value"

    def test_the_password_is_injected(self):
        self.assertEqual(
            redis_url_with_password("redis://redis:6379/0", self.PASSWORD),
            f"redis://:{self.PASSWORD}@redis:6379/0",
        )

    def test_the_scheme_is_preserved(self):
        """Regression: this used to return '://...' with no scheme at all.

        A schemeless URL makes kombu raise `No such transport: ` and the Celery
        worker crash-loop on start.
        """
        result = redis_url_with_password("redis://redis:6379/1", self.PASSWORD)
        self.assertTrue(result.startswith("redis://"), result)

    def test_it_is_idempotent(self):
        """CELERY_BROKER_URL is derived from the already-credentialed REDIS_URL."""
        once = redis_url_with_password("redis://redis:6379/0", self.PASSWORD)
        twice = redis_url_with_password(once, self.PASSWORD)
        self.assertEqual(
            once, twice,
            "a second pass must not glue a second password onto the front",
        )
        self.assertEqual(twice.count(self.PASSWORD), 1)

    def test_an_explicit_credential_in_the_url_wins(self):
        url = "redis://:other@redis:6379/0"
        self.assertEqual(redis_url_with_password(url, self.PASSWORD), url)

    def test_a_username_and_password_url_is_left_alone(self):
        url = "redis://user:pw@redis:6379/0"
        self.assertEqual(redis_url_with_password(url, self.PASSWORD), url)

    def test_no_password_leaves_the_url_untouched(self):
        self.assertEqual(
            redis_url_with_password("redis://redis:6379/0", ""),
            "redis://redis:6379/0",
        )

    def test_a_non_redis_url_is_left_alone(self):
        self.assertEqual(
            redis_url_with_password("unix:///tmp/redis.sock", self.PASSWORD),
            "unix:///tmp/redis.sock",
        )

    def test_the_database_number_survives(self):
        self.assertTrue(
            redis_url_with_password("redis://redis:6379/1", self.PASSWORD).endswith("/1")
        )


class _ReloadSettingsMixin:
    """Reload hotspot.settings with a patched environment, then restore it.

    Implemented as a context manager rather than a helper that returns the module,
    because `importlib.reload` mutates the *same* module object. A helper that
    restored the environment in a `finally` before the caller read the value
    would hand back a module already reloaded with the original environment --
    which is exactly the bug this shape avoids.
    """

    @contextmanager
    def settings_with(self, **env):
        keys = set(env) | {"DJANGO_DEBUG"}
        saved = {key: os.environ.get(key) for key in keys}
        os.environ["DJANGO_DEBUG"] = "False"
        for key, value in env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        module = None
        try:
            module = importlib.reload(importlib.import_module("hotspot.settings"))
            yield module
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            importlib.reload(importlib.import_module("hotspot.settings"))


class RedisProductionGuardTests(_ReloadSettingsMixin, SimpleTestCase):
    """A production boot with no Redis password must fail, not limp along."""

    REQUIRED = {
        "DJANGO_SECRET_KEY": "guard-test-key-that-is-long-enough-0123456789",
        "POSTGRES_PASSWORD": "guard-test-db-password",
    }

    def test_an_unset_password_refuses_to_boot(self):
        with self.assertRaises(RuntimeError) as caught:
            with self.settings_with(**self.REQUIRED, REDIS_PASSWORD=None):
                pass
        self.assertIn("REDIS_PASSWORD", str(caught.exception))

    def test_the_placeholder_password_refuses_to_boot(self):
        with self.assertRaises(RuntimeError) as caught:
            with self.settings_with(**self.REQUIRED, REDIS_PASSWORD="change-me"):
                pass
        self.assertIn("REDIS_PASSWORD", str(caught.exception))

    def test_a_short_password_refuses_to_boot(self):
        with self.assertRaises(RuntimeError):
            with self.settings_with(**self.REQUIRED, REDIS_PASSWORD="short"):
                pass

    def test_a_real_password_boots_and_is_injected(self):
        password = "a-long-enough-password"
        with self.settings_with(**self.REQUIRED, REDIS_PASSWORD=password) as settings:
            self.assertIn(password, settings.REDIS_URL)
            self.assertIn(
                password, settings.CELERY_BROKER_URL,
                "the broker must get the same password as the cache",
            )
            self.assertEqual(
                settings.CELERY_BROKER_URL.count(password), 1,
                "the password must not be injected twice",
            )
            self.assertEqual(
                settings.CELERY_BROKER_URL.split("/")[-1], "1",
                "the broker stays on its own logical database",
            )

    def test_debug_allows_an_empty_password(self):
        """Local development keeps working with no Redis password at all."""
        saved = {k: os.environ.get(k) for k in
                 ("DJANGO_DEBUG", "REDIS_PASSWORD", "DJANGO_SECRET_KEY",
                  "POSTGRES_PASSWORD", "REDIS_URL")}
        configured_url = os.environ.get("REDIS_URL", "redis://redis:6379/0")
        os.environ["DJANGO_DEBUG"] = "True"
        os.environ["DJANGO_SECRET_KEY"] = "guard-test-key-that-is-long-enough-0123456789"
        os.environ["POSTGRES_PASSWORD"] = "guard-test-db-password"
        os.environ.pop("REDIS_PASSWORD", None)
        try:
            settings = importlib.reload(importlib.import_module("hotspot.settings"))

            # Asserted as properties rather than by string equality, because the
            # module also rewrites the database number when running tests, so a
            # literal comparison against the raw environment value is not the
            # thing under test and broke whenever that rewrite moved.
            authority = settings.REDIS_URL.removeprefix("redis://").split("/")[0]
            self.assertNotIn(
                "@", authority,
                "an empty password must leave the URL without credentials",
            )
            configured_host = configured_url.removeprefix("redis://").split("/")[0]
            self.assertEqual(
                authority, configured_host,
                "the host and port must pass through untouched",
            )
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            importlib.reload(importlib.import_module("hotspot.settings"))


class TestCacheIsolationTests(SimpleTestCase):
    """The test suite must not share a Redis database with the running stack.

    Roughly 45 tests call `cache.clear()`, which is FLUSHDB. Pointed at the live
    database that logs out every session and clears the job anti-overlap locks;
    it also produced an intermittent health-check failure when the running
    worker's one-per-minute heartbeat landed mid-assertion.
    """

    def test_tests_run_on_their_own_redis_database(self):
        from hotspot import settings as settings_module

        database = settings_module.REDIS_URL.rpartition("/")[2]
        self.assertEqual(
            database, str(settings_module.env_int("TEST_REDIS_DB", 15)),
            "manage.py test must not use the database the containers use",
        )

    def test_the_helper_points_a_url_at_another_database(self):
        from hotspot.settings import redis_url_with_db

        self.assertEqual(
            redis_url_with_db("redis://redis:6379/0", 15), "redis://redis:6379/15"
        )
        # Credentials are preserved.
        self.assertEqual(
            redis_url_with_db("redis://:pw@redis:6379/0", 9),
            "redis://:pw@redis:6379/9",
        )

    def test_a_non_redis_url_is_left_alone(self):
        from hotspot.settings import redis_url_with_db

        self.assertEqual(
            redis_url_with_db("unix:///tmp/redis.sock", 15),
            "unix:///tmp/redis.sock",
        )


class RedisMemoryPolicyTests(SimpleTestCase):
    """The cache/broker policy tradeoff, asserted so it cannot be flipped silently."""

    def test_the_default_policy_does_not_evict(self):
        from hotspot import settings as settings_module

        self.assertEqual(settings_module.REDIS_MAXMEMORY_POLICY, "noeviction")

    def test_the_default_ceiling_is_256mb(self):
        from hotspot import settings as settings_module

        self.assertEqual(settings_module.REDIS_MAXMEMORY, "256mb")

    def test_compose_does_not_ask_redis_to_evict(self):
        """Guard against a compose edit that would drop queued tasks."""
        from pathlib import Path

        compose = Path(__file__).resolve().parents[2] / "docker-compose.yml"
        text = compose.read_text(encoding="utf-8")
        self.assertIn("--maxmemory-policy", text)
        self.assertIn("REDIS_MAXMEMORY_POLICY", text)
        # Comment lines are ignored on purpose: the compose file explains *why*
        # allkeys-lru is rejected, and that prose must not fail this assertion.
        active = "\n".join(
            line for line in text.splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertNotIn(
            "allkeys-lru", active,
            "allkeys-lru would evict queued Celery tasks and live sessions alike",
        )
        self.assertIn('noeviction', active)


class GunicornExposureTests(_ReloadSettingsMixin, SimpleTestCase):
    def test_the_host_side_defaults_to_loopback(self):
        from hotspot import settings as settings_module

        self.assertEqual(
            settings_module.GUNICORN_BIND_HOST, "127.0.0.1",
            "gunicorn must not be published on every interface by default",
        )

    def test_the_container_side_binds_all_interfaces(self):
        """Required, not lax: Docker cannot publish a port to container-loopback."""
        from hotspot import settings as settings_module

        self.assertTrue(
            settings_module.GUNICORN_BIND.startswith("0.0.0.0:"),
            "gunicorn must bind 0.0.0.0 inside the container or the site 502s",
        )

    def test_the_bind_is_overridable(self):
        with self.settings_with(GUNICORN_BIND="127.0.0.1:9000") as settings:
            self.assertEqual(settings.GUNICORN_BIND, "127.0.0.1:9000")

    def test_compose_publishes_on_loopback_by_default(self):
        from pathlib import Path

        compose = Path(__file__).resolve().parents[2] / "docker-compose.yml"
        text = compose.read_text(encoding="utf-8")
        self.assertIn(
            "${GUNICORN_BIND_HOST:-127.0.0.1}", text,
            "the port mapping must bind loopback unless overridden",
        )
        self.assertNotIn(
            '"${GUNICORN_PORT:-8000}:${GUNICORN_PORT:-8000}"', text,
            "a bare port mapping publishes on 0.0.0.0",
        )

    def test_entrypoint_uses_the_bind_variable(self):
        from pathlib import Path

        entrypoint = Path(__file__).resolve().parents[2] / "entrypoint.sh"
        text = entrypoint.read_text(encoding="utf-8")
        self.assertIn("--bind \"${GUNICORN_BIND:-0.0.0.0:8000}\"", text)


class TrustedProxyCheckTests(TestCase):
    """core.W001: the pairing that has no safe default must warn."""

    def test_warns_when_debug_is_off_and_no_proxy_is_configured(self):
        with override_settings(DEBUG=False, TRUSTED_PROXY_IPS=[]):
            found = checks.trusted_proxy_configuration(None)
        self.assertEqual(len(found), 1)
        self.assertIsInstance(found[0], CheckWarning)
        self.assertEqual(found[0].id, "core.W001")
        self.assertIn("DJANGO_TRUSTED_PROXY_IPS", found[0].hint)

    def test_silent_when_a_proxy_is_configured(self):
        with override_settings(DEBUG=False, TRUSTED_PROXY_IPS=["172.18.0.1"]):
            self.assertEqual(checks.trusted_proxy_configuration(None), [])

    def test_silent_in_debug(self):
        """Local development is exactly the case with no proxy, and is fine."""
        with override_settings(DEBUG=True, TRUSTED_PROXY_IPS=[]):
            self.assertEqual(checks.trusted_proxy_configuration(None), [])

    def test_the_check_is_registered_for_deploy_checks(self):
        from django.core.checks import registry

        # Registered as a deployment check, so it runs under `check --deploy`
        # and is skipped during ordinary `check`/`migrate`.
        registered = registry.registry.get_checks(include_deployment_checks=True)
        self.assertIn(checks.trusted_proxy_configuration, registered)
        self.assertNotIn(
            checks.trusted_proxy_configuration,
            registry.registry.get_checks(include_deployment_checks=False),
        )

    def test_it_appears_among_the_deployment_checks(self):
        from django.core.checks import run_checks

        with override_settings(DEBUG=False, TRUSTED_PROXY_IPS=[]):
            ids = {check.id for check in run_checks(include_deployment_checks=True)}
        self.assertIn("core.W001", ids)

    def test_it_is_absent_when_the_topology_is_right(self):
        from django.core.checks import run_checks

        with override_settings(DEBUG=False, TRUSTED_PROXY_IPS=["172.18.0.1"]):
            ids = {check.id for check in run_checks(include_deployment_checks=True)}
        self.assertNotIn("core.W001", ids)


class GunicornExposureCheckTests(TestCase):
    """core.W002: gunicorn published on every interface is a deployment error."""

    def test_warns_when_the_host_side_is_wildcard(self):
        with override_settings(DEBUG=False, GUNICORN_BIND_HOST="0.0.0.0"):
            found = checks.gunicorn_exposure(None)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].id, "core.W002")

    def test_silent_on_loopback(self):
        with override_settings(DEBUG=False, GUNICORN_BIND_HOST="127.0.0.1"):
            self.assertEqual(checks.gunicorn_exposure(None), [])

    def test_silent_in_debug(self):
        with override_settings(DEBUG=True, GUNICORN_BIND_HOST="0.0.0.0"):
            self.assertEqual(checks.gunicorn_exposure(None), [])

    def test_appears_among_the_deployment_checks(self):
        from django.core.checks import run_checks

        with override_settings(DEBUG=False, GUNICORN_BIND_HOST="0.0.0.0"):
            ids = {check.id for check in run_checks(include_deployment_checks=True)}
        self.assertIn("core.W002", ids)

    def test_absent_on_loopback(self):
        from django.core.checks import run_checks

        with override_settings(DEBUG=False, GUNICORN_BIND_HOST="127.0.0.1"):
            ids = {check.id for check in run_checks(include_deployment_checks=True)}
        self.assertNotIn("core.W002", ids)


class CeleryBrokerUrlTests(SimpleTestCase):
    """The broker must not silently fall back to an unauthenticated env value."""

    def test_celery_uses_the_django_settings_url(self):
        """
        Regression: Celery also honours a legacy CELERY_BROKER_URL environment
        variable, which in compose is set without a password. Left alone, the
        worker connected with no password and crash-looped once Redis required
        one. hotspot/celery.py now assigns from settings explicitly.
        """
        from hotspot.celery import app
        from django.conf import settings as django_settings

        self.assertEqual(app.conf.broker_url, django_settings.CELERY_BROKER_URL)

    def test_compose_does_not_shadow_the_broker_url(self):
        """
        One source of truth: if compose sets CELERY_BROKER_URL, that passwordless
        value shadows the one settings builds.
        """
        from pathlib import Path

        compose = Path(__file__).resolve().parents[2] / "docker-compose.yml"
        text = compose.read_text(encoding="utf-8")
        self.assertNotIn(
            "CELERY_BROKER_URL:", text,
            "settings derives the broker from REDIS_URL and injects the password",
        )