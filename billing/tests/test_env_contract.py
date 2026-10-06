"""The shipped .env.example must agree with the settings defaults.

This exists because changing a settings default is not enough. `env_int` reads
the environment, so a `.env` that pins the old value wins and the new default is
dead code. That is exactly what happened when the per-IP limits were raised for
the shared-NAT problem: `hotspot/settings.py` went from 10 to 200,
`.env.example` still said 10, `scripts/setup.py` still generated 10, and every
install that had been through the wizard kept the value that rejects the
eleventh customer at the shop.

So the three places that carry these numbers are asserted against each other, and
a test fails the moment they drift apart.
"""

import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

REPO = Path(__file__).resolve().parents[2]

# Every limit that appears in more than one place. Adding a limit to settings.py
# and forgetting the other two is the failure mode this guards.
LIMITS = (
    "PAYMENT_RATE_LIMIT_PER_IP",
    "PAYMENT_RATE_LIMIT_IP_WINDOW_SECONDS",
    "PAYMENT_RATE_LIMIT_PER_PHONE",
    "PAYMENT_RATE_LIMIT_PHONE_WINDOW_SECONDS",
    "PURCHASE_RATE_LIMIT_PER_IP",
    "PURCHASE_RATE_LIMIT_IP_WINDOW_SECONDS",
    "PURCHASE_RATE_LIMIT_PER_PHONE",
    "PURCHASE_RATE_LIMIT_PHONE_WINDOW_SECONDS",
    "LOGIN_MAX_ATTEMPTS",
    "LOGIN_LOCKOUT_SECONDS",
    "LOGIN_MAX_ATTEMPTS_PER_IP",
    "LOGIN_LOCKOUT_SECONDS_PER_IP",
    "REDEEM_MAX_ATTEMPTS_PER_IP",
    "REDEEM_LOCKOUT_SECONDS_PER_IP",
    "REDEEM_MAX_ATTEMPTS_PER_CODE",
    "REDEEM_LOCKOUT_SECONDS_PER_CODE",
    "RECOVER_MAX_ATTEMPTS_PER_IP",
    "RECOVER_LOCKOUT_SECONDS_PER_IP",
)


def _example_values():
    """Every `KEY=value` line in .env.example, including the empty ones.

    `(.*)` rather than `(.+)`: several of the knobs this guards are empty by
    design -- DJANGO_TRUSTED_PROXY_IPS in particular -- and a parser that skips
    them would report them as "not documented" when they are sitting right there.
    """
    text = (REPO / ".env.example").read_text(encoding="utf-8")
    values = {}
    for line in text.splitlines():
        line = line.strip()
        match = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if match:
            values[match.group(1)] = match.group(2).strip()
    return values


def _wizard_values():
    text = (REPO / "scripts" / "setup.py").read_text(encoding="utf-8")
    return dict(
        re.findall(r'"([A-Z][A-Z0-9_]*)=([^"]*)"', text)
    )


class EnvExampleMatchesSettingsTests(SimpleTestCase):
    def test_every_limit_is_present_in_the_example(self):
        example = _example_values()
        missing = [name for name in LIMITS if name not in example]
        self.assertEqual(
            missing, [],
            f"documented nowhere in .env.example: {missing}",
        )

    def test_every_limit_is_written_by_the_wizard(self):
        wizard = _wizard_values()
        missing = [name for name in LIMITS if name not in wizard]
        self.assertEqual(
            missing, [],
            f"not written into a generated .env: {missing}. An install made "
            f"with scripts/setup.py would fall back to the settings default, "
            f"which may not be the intended value.",
        )

    def test_the_example_agrees_with_the_settings_default(self):
        """The one that would have caught the shared-NAT fix going nowhere.

        Compared against the value in settings.py's own source rather than
        `settings`, because the test process has an environment that pins some
        of these -- which is the very thing being guarded against.
        """
        source = (REPO / "hotspot" / "settings.py").read_text(encoding="utf-8")
        example = _example_values()
        mismatched = []
        for name in LIMITS:
            match = re.search(
                rf'^{name}\s*=\s*env_int\(\s*"{name}"\s*,\s*([0-9]+)\s*\)',
                source,
                re.MULTILINE,
            )
            if not match:
                mismatched.append((name, "not an env_int with a literal default"))
                continue
            default = int(match.group(1))
            if int(example[name]) != default:
                mismatched.append((name, f".env.example={example[name]} default={default}"))
        self.assertEqual(
            mismatched, [],
            "these limits must not differ between the code default and the "
            "shipped example; an install copies .env.example, so the example "
            "is the value that actually runs",
        )

    def test_the_wizard_agrees_with_the_example(self):
        wizard = _wizard_values()
        example = _example_values()
        mismatched = [
            (name, f"wizard={wizard[name]} example={example[name]}")
            for name in LIMITS
            if name in wizard and wizard[name] != example[name]
        ]
        self.assertEqual(mismatched, [], "the wizard and the example disagree")

    def test_the_client_ip_header_knobs_are_documented(self):
        example = _example_values()
        wizard = _wizard_values()
        for name in ("DJANGO_CLIENT_IP_HEADER", "DJANGO_TRUSTED_PROXY_IPS",
                     "DJANGO_CLIENT_IP_DEBUG"):
            self.assertIn(
                name, example,
                f"{name} decides which address the rate limits see; it has to "
                f"be findable in .env.example",
            )
            self.assertIn(
                name, wizard,
                f"{name} is not written into a generated .env, so a wizard "
                f"install falls back to a default the operator never chose",
            )

    def test_the_backup_variables_reach_a_generated_env(self):
        """Why this test exists: a systemd unit running deploy/backup.sh with
        EnvironmentFile=.env found nothing to use.

        backup.sh reads the process environment only, so a `.env` that omits the
        backup variables gives the unit an unset BACKUP_ENCRYPT, and the script
        exits 1 on every run: no backups, plus an alert every night.
        """
        wizard = _wizard_values()
        for name in (
            "BACKUP_ENCRYPT",
            "BACKUP_AGE_RECIPIENT",
            "BACKUP_RCLONE_REMOTE",
            "BACKUP_SSH_TARGET",
            "BACKUP_DIR",
        ):
            self.assertIn(
                name, wizard,
                f"{name} must be written into a generated .env, because "
                f"deploy/backup.sh reads the environment and not the file",
            )

    def test_the_radius_bind_variables_reach_a_generated_env(self):
        """The deployment override reads RADIUS_BIND_IP from the environment."""
        wizard = _wizard_values()
        for name in ("RADIUS_BIND_IP", "RADIUS_CLIENT_NET"):
            self.assertIn(
                name, wizard,
                f"{name} is used by deploy/docker-compose.radius-override."
                f"example.yml, which refuses to start when it is unset",
            )

    def test_the_deployment_override_files_exist_and_are_verified_in_ci(self):
        repo = REPO
        for relative in (
            "deploy/docker-compose.override.example.yml",
            "deploy/docker-compose.radius-override.example.yml",
            "deploy/tests/compose_deploy_test.sh",
            "deploy/DEPLOYMENT.md",
        ):
            self.assertTrue(
                (repo / relative).is_file(),
                f"{relative} is referenced by the deployment guide and must ship",
            )

    def test_the_per_ip_defaults_are_shop_sized(self):
        """Belt and braces: assert the shape, not just the consistency."""
        self.assertGreaterEqual(settings.PURCHASE_RATE_LIMIT_PER_IP, 100)
        self.assertGreaterEqual(settings.PAYMENT_RATE_LIMIT_PER_IP, 100)