"""Contract tests for the backup and restore-drill scripts.

These cannot run pg_dump, so they assert the things that are cheap to get wrong
and expensive to discover during an incident:

  * the scripts are valid POSIX shell, so cron does not fail silently
  * they refuse to run unencrypted by accident
  * they verify rather than assume, at both ends
  * no key material is committed, and no plaintext dump can be committed
  * the environment variables the scripts read are documented in .env.example

The end-to-end behaviour (dump, encrypt, restore into a scratch database) was
exercised against a live PostgreSQL during development and is covered by
deploy/restore_drill.sh, which is what an operator runs on a schedule.
"""

import re
import shutil
import subprocess
from pathlib import Path

from django.test import SimpleTestCase

REPO = Path(__file__).resolve().parents[2]
DEPLOY = REPO / "deploy"
BACKUP_SH = DEPLOY / "backup.sh"
DRILL_SH = DEPLOY / "restore_drill.sh"


def read(path):
    return path.read_text(encoding="utf-8")


class ScriptSyntaxTests(SimpleTestCase):
    """A syntax error in a cron script means no backups, silently."""

    def test_the_scripts_exist(self):
        self.assertTrue(BACKUP_SH.is_file(), "deploy/backup.sh is missing")
        self.assertTrue(DRILL_SH.is_file(), "deploy/restore_drill.sh is missing")

    def test_backup_is_valid_shell(self):
        self._assert_valid_shell(BACKUP_SH)

    def test_the_drill_is_valid_shell(self):
        self._assert_valid_shell(DRILL_SH)

    def _assert_valid_shell(self, path):
        shell = shutil.which("sh") or shutil.which("bash")
        if not shell:
            self.skipTest("no POSIX shell available on this machine")
        result = subprocess.run(
            [shell, "-n", str(path)], capture_output=True, text=True
        )
        self.assertEqual(
            result.returncode, 0,
            f"{path.name} is not valid shell: {result.stderr.strip()}",
        )


class BackupScriptContractTests(SimpleTestCase):
    def setUp(self):
        self.text = read(BACKUP_SH)

    def test_it_refuses_an_unknown_encryption_mode(self):
        self.assertIn("BACKUP_ENCRYPT must be one of", self.text)
        self.assertIn("die", self.text)

    def test_unencrypted_is_opt_in(self):
        """`none` must be an explicit choice, never the fallback."""
        # The case statement reads the variable with an empty default, so an
        # unset BACKUP_ENCRYPT falls into the `*)` arm and dies rather than
        # quietly writing a plaintext dump.
        self.assertIn('case "${BACKUP_ENCRYPT:-}" in', self.text)
        self.assertIn("BACKUP_ENCRYPT must be one of", self.text)
        # An age recipient present is what selects age by default.
        self.assertIn('BACKUP_ENCRYPT="${BACKUP_ENCRYPT:-age}"', self.text)

    def test_it_warns_loudly_when_writing_in_the_clear(self):
        self.assertIn("UNENCRYPTED dump", self.text)

    def test_encryption_needs_a_key_and_a_tool(self):
        self.assertIn("BACKUP_AGE_RECIPIENT", self.text)
        self.assertIn("BACKUP_GPG_RECIPIENT", self.text)
        self.assertIn("age is not installed", self.text)
        self.assertIn("gpg is not installed", self.text)

    def test_the_plaintext_dump_is_removed_after_encrypting(self):
        """The unencrypted file must not survive next to the ciphertext."""
        encrypt_cases = self.text.split('case "${BACKUP_ENCRYPT:-}" in')[1]
        encrypt_cases = encrypt_cases.split("esac")[0]
        self.assertGreaterEqual(
            encrypt_cases.count('rm -f "$RAW"'), 2,
            "both the age and the gpg branch must delete the plaintext dump",
        )

    def test_the_encrypted_artifact_is_decrypted_before_upload(self):
        self.assertIn("age -d -i", self.text)
        self.assertIn("failed its own decrypt check", self.text)

    def test_the_dump_is_verified_before_and_after_the_copy(self):
        self.assertIn("pg_restore --list", self.text)
        self.assertIn("verify.dump", self.text)
        self.assertIn("could not be read back", self.text)

    def test_it_verifies_the_upload_rather_than_assuming(self):
        self.assertIn("Upload verified", self.text)
        self.assertIn("does not match local", self.text)
        self.assertIn("rclone", self.text)
        self.assertIn("scp", self.text)

    def test_it_says_so_when_there_is_no_offsite_target(self):
        self.assertIn("is NOT a backup", self.text)

    def test_daily_and_weekly_counts_are_configurable(self):
        self.assertIn("KEEP_DAILY", self.text)
        self.assertIn("KEEP_WEEKLY", self.text)

    def test_radacct_is_deliberately_included(self):
        """A restore missing radacct fails on the radius views. Keep it in."""
        self.assertIn("radacct is NOT excluded", self.text)
        self.assertNotIn("-T radacct", self.text)


class RestoreDrillContractTests(SimpleTestCase):
    def setUp(self):
        self.text = read(DRILL_SH)

    def test_it_uses_a_throwaway_database(self):
        self.assertIn("hotspot_restore_drill", self.text)
        self.assertIn("DROP DATABASE IF EXISTS", self.text)
        self.assertNotIn(
            "-d $PGDATABASE ", self.text,
            "the drill must never restore over the live database",
        )

    def test_it_cleans_up_even_on_failure(self):
        self.assertIn("trap cleanup EXIT", self.text)

    def test_it_checks_the_restore_reported_no_errors(self):
        self.assertIn("pg_restore reported errors", self.text)

    def test_it_verifies_required_tables(self):
        self.assertIn("required tables missing", self.text)
        for table in ("billing_invoice", "payments_payment", "vouchers_voucher"):
            self.assertIn(table, self.text)

    def test_it_verifies_the_money_constraints_survived(self):
        self.assertIn("billing_item_", self.text)
        self.assertIn("predates them", self.text)

    def test_an_empty_restore_is_a_failure(self):
        self.assertIn("the restore is empty", self.text)

    def test_it_reports_pass_or_fail(self):
        self.assertIn("PASS:", self.text)
        self.assertIn("fail()", self.text)

    def test_it_can_pull_from_offsite(self):
        self.assertIn("--from-offsite", self.text)
        self.assertIn("BACKUP_RCLONE_REMOTE", self.text)
        self.assertIn("BACKUP_SSH_TARGET", self.text)

    def test_it_finds_the_newest_artifact_by_default(self):
        self.assertIn("sort -r | head -1", self.text)


class NoSecretsCommittedTests(SimpleTestCase):
    """A private key or a plaintext dump in git would be a real incident."""

    # This file necessarily contains the patterns it searches for, so it is
    # excluded from its own scan. Everything else in the repo is fair game.
    THIS_FILE = Path(__file__).resolve()

    FORBIDDEN = (
        r"AGE-SECRET-KEY-1",              # an age identity
        r"-----BEGIN PGP PRIVATE KEY-----",
    )

    def _repo_files(self):
        for path in REPO.rglob("*"):
            if not path.is_file():
                continue
            if path == self.THIS_FILE:
                continue
            parts = path.relative_to(REPO).as_posix().split("/")
            if ".git" in parts or "node_modules" in parts:
                continue
            yield path

    def test_the_repo_ships_no_key_material(self):
        offenders = []
        for path in self._repo_files():
            if path.suffix == ".pyc":
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for pattern in self.FORBIDDEN:
                if re.search(pattern, content):
                    offenders.append(f"{path.relative_to(REPO)} matches {pattern}")
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_no_encrypted_artifact_is_committed(self):
        if not shutil.which("git"):
            self.skipTest("git is not installed in this environment")
        tracked = subprocess.run(
            ["git", "ls-files"], cwd=REPO, capture_output=True, text=True
        )
        if tracked.returncode != 0:
            self.skipTest("git ls-files failed in this environment")
        bad = [
            name for name in tracked.stdout.splitlines()
            if name.endswith((".dump", ".dump.age", ".dump.gpg"))
        ]
        self.assertEqual(bad, [], f"backup artifacts are tracked in git: {bad}")

    def test_dumps_and_artifacts_are_gitignored(self):
        ignore = read(REPO / ".gitignore")
        for pattern in ("*.dump", "*.dump.age", "*.dump.gpg", "/deploy/backups/"):
            self.assertIn(pattern, ignore, f"{pattern} missing from .gitignore")

    def test_env_example_has_no_real_key(self):
        example = read(REPO / ".env.example")
        self.assertNotIn("AGE-SECRET-KEY", example)
        self.assertNotIn("BEGIN PGP PRIVATE KEY", example)
        # A recipient is public and fine to publish; a live one still must not
        # ship, so require blank or an obvious placeholder.
        for line in example.splitlines():
            if line.startswith("BACKUP_AGE_RECIPIENT="):
                value = line.split("=", 1)[1].strip()
                self.assertIn(
                    value, {"", "age1..."},
                    "BACKUP_AGE_RECIPIENT must ship blank or as a placeholder",
                )


class DocumentedEnvironmentTests(SimpleTestCase):
    """Every variable the scripts read must be discoverable in .env.example."""

    SCRIPTS = (BACKUP_SH, DRILL_SH)

    def _script_vars(self):
        names = set()
        pattern = re.compile(r"\$\{(BACKUP_[A-Z0-9_]+|RESTORE_DRILL_DB)(?::?[-=][^}]*)?\}")
        for path in self.SCRIPTS:
            for match in pattern.finditer(read(path)):
                names.add(match.group(1))
        return names

    def test_backup_variables_are_documented(self):
        example = read(REPO / ".env.example")
        undocumented = sorted(
            name for name in self._script_vars()
            if f"{name}=" not in example
        )
        self.assertEqual(
            undocumented, [],
            f"these backup variables are read but not in .env.example: {undocumented}",
        )

    def test_the_retention_windows_are_documented(self):
        example = read(REPO / ".env.example")
        for name in ("RETENTION_SESSIONS_DAYS", "RETENTION_RAW_CALLBACK_DAYS"):
            self.assertIn(f"{name}=", example)

    def test_redis_and_proxy_settings_are_documented(self):
        example = read(REPO / ".env.example")
        for name in (
            "REDIS_PASSWORD",
            "REDIS_MAXMEMORY",
            "REDIS_MAXMEMORY_POLICY",
            "DJANGO_TRUSTED_PROXY_IPS",
            "GUNICORN_BIND",
            "GUNICORN_BIND_HOST",
        ):
            self.assertIn(f"{name}=", example, f"{name} missing from .env.example")


class NoEvictionPolicyIsDocumentedTests(SimpleTestCase):
    """The cache tradeoff must be explained where an operator will read it."""

    def test_settings_explain_the_policy_choice(self):
        settings = read(REPO / "hotspot" / "settings.py")
        self.assertIn("noeviction", settings)
        # The rejected alternative must be named, with the reason.
        self.assertIn("allkeys-lru", settings)
        self.assertIn("worse than a loud", settings)
        self.assertIn("raise REDIS_MAXMEMORY", settings)

    def test_readme_documents_the_window_choices(self):
        readme = read(REPO / "README.md")
        self.assertIn("RETENTION_SESSIONS_DAYS", readme)
        self.assertIn("RETENTION_RAW_CALLBACK_DAYS", readme)