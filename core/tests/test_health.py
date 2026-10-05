"""Tests for /healthz and /readyz.

The point of these is the *negative* space: the endpoint is unauthenticated, so
the tests spend most of their effort proving it cannot leak anything and cannot
lie about its own status.
"""

from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.branding import invalidate_cache
from jobs import conf, status


class HealthzTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.url = reverse("healthz")

    def test_it_reports_ok_when_everything_is_up(self):
        status.write_heartbeat()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["components"]["database"]["ok"])
        self.assertTrue(body["components"]["cache"]["ok"])
        self.assertTrue(body["components"]["celery"]["ok"])

    def test_it_never_needs_authentication(self):
        """A load balancer cannot log in, so it must be open."""
        response = self.client.get(self.url)
        self.assertIn(response.status_code, (200, 503))

    def test_a_dead_database_makes_it_503(self):
        status.write_heartbeat()
        with patch("core.health.connection.cursor", side_effect=Exception("boom")):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "degraded")
        self.assertFalse(response.json()["components"]["database"]["ok"])

    def test_a_dead_cache_makes_it_503(self):
        from django.core.cache import caches

        status.write_heartbeat()
        with patch.object(caches["default"], "get", side_effect=Exception("boom")):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["components"]["cache"]["ok"])

    def test_a_stale_heartbeat_makes_it_503(self):
        """Redis up but Celery wedged is the case worth catching."""
        old = timezone.now() - timezone.timedelta(seconds=conf.HEARTBEAT_STALE_SECONDS * 3)
        cache.set(conf.HEARTBEAT_CACHE_KEY, old.isoformat(), None)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["components"]["celery"]["ok"])

    def test_a_never_written_heartbeat_is_reported_but_not_a_failure(self):
        """A brand-new install has not ticked yet; it is not broken."""
        cache.delete(conf.HEARTBEAT_CACHE_KEY)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        celery = response.json()["components"]["celery"]
        self.assertIsNone(celery["ok"])
        self.assertEqual(celery["detail"], "never")

    def test_it_reveals_no_secrets(self):
        """The whole reason this endpoint is written the way it is."""
        status.write_heartbeat()
        body = self.client.get(self.url).content.decode()
        for secret_marker in (
            "password", "secret", "POSTGRES", "REDIS_PASSWORD", "MPESA",
            "DATABASES", "ConsumerKey", "/app", "Traceback",
            "Exception", "psycopg", "OperationalError",
        ):
            self.assertNotIn(
                secret_marker.lower(), body.lower(),
                f"/healthz leaked {secret_marker!r}",
            )

    def test_a_failing_component_reports_a_bare_word_not_an_exception(self):
        with patch("core.health.connection.cursor", side_effect=Exception("boom")):
            body = self.client.get(self.url).content.decode()
        self.assertIn("unreachable", body)
        self.assertNotIn("boom", body)

    def test_it_names_the_components_it_checks(self):
        status.write_heartbeat()
        components = self.client.get(self.url).json()["components"]
        self.assertEqual(set(components), {"database", "cache", "celery"})

    def test_it_answers_with_json(self):
        response = self.client.get(self.url)
        self.assertEqual(response["Content-Type"], "application/json")

    def test_it_is_never_cached(self):
        """A cached 200 would hide a dependency that has since died."""
        status.write_heartbeat()
        response = self.client.get(self.url)
        self.assertIn("no-store", response.get("Cache-Control", ""))

    def test_it_only_accepts_get(self):
        self.assertEqual(self.client.post(self.url).status_code, 405)


class ReadyzTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(invalidate_cache)

    def test_it_answers_ok(self):
        response = self.client.get(reverse("readyz"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    def test_it_stays_ok_when_the_database_is_down(self):
        """Liveness must not fail on a dependency, or the container restart-loops."""
        with patch("core.health.connection.cursor", side_effect=Exception("boom")):
            self.assertEqual(self.client.get(reverse("readyz")).status_code, 200)

    def test_it_stays_ok_when_redis_is_down(self):
        from django.core.cache import caches

        with patch.object(caches["default"], "get", side_effect=Exception("boom")):
            self.assertEqual(self.client.get(reverse("readyz")).status_code, 200)

    def test_it_reveals_no_dependency_detail(self):
        body = self.client.get(reverse("readyz")).content.decode()
        self.assertNotIn("database", body.lower())
        self.assertNotIn("redis", body.lower())

    def test_it_only_accepts_get(self):
        self.assertEqual(self.client.post(reverse("readyz")).status_code, 405)


class HealthzUnauthenticatedTests(TestCase):
    """Both endpoints must be reachable without a session, from a fresh client."""

    def test_healthz_works_with_no_cookies(self):
        response = self.client.get(reverse("healthz"))
        self.assertNotEqual(response.status_code, 302)
        self.assertIn(response.status_code, (200, 503))

    def test_readyz_works_with_no_cookies(self):
        self.assertEqual(self.client.get(reverse("readyz")).status_code, 200)

    def test_neither_is_behind_the_portal_login(self):
        """`portal:customer_login_required` must not have been applied by mistake."""
        for name in ("healthz", "readyz"):
            with self.subTest(name=name):
                response = self.client.get(reverse(name), follow=True)
                self.assertNotContains(response, "Your code", status_code=200)
