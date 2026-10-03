"""Guards on the shipped FreeRADIUS config.

These are cheap assertions on the deployment files rather than a live daemon, so
a regression like the accounting one below fails in CI instead of silently
discarding every Accounting-Request.
"""

from pathlib import Path
import re

from django.test import SimpleTestCase

DEPLOY = Path(__file__).resolve().parents[2] / "deploy" / "freeradius"

# The accounting section selects its query by name. If this expression is gone,
# rlm_sql expands an empty reference, searches for the literal config item
# ".query", finds nothing, and turns `[sql] = noop` on every request:
#     sql: WARNING: No such configuration item .query
# radiusd still answers Accounting-Response, so sessions look healthy while
# nothing is written to radacct.
ACCOUNTING_REFERENCE_RE = re.compile(r'reference\s*=\s*"%\{tolower:')


class PatchSqlTests(SimpleTestCase):
    def setUp(self):
        self.script = (DEPLOY / "patch-sql.sh").read_text(encoding="utf-8")

    def test_accounting_reference_is_not_deleted(self):
        deletions = re.findall(r"sed -i '[^']*reference[^']*'d'", self.script)
        self.assertEqual(
            deletions, [],
            "patch-sql.sh must not delete the accounting reference; doing so makes "
            "rlm_sql no-op on every Accounting-Request",
        )

    def test_accounting_reference_removal_is_guarded(self):
        self.assertIn(
            "accounting reference is missing", self.script,
            "patch-sql.sh should fail the image build if the accounting reference "
            "is ever absent",
        )

    def test_credentials_stay_out_of_the_image(self):
        """Connection settings are @@TOKEN@@ placeholders rendered at container start."""
        for line in self.script.splitlines():
            found = re.search(r"password\s*=\s*\"([^\"]*)\"", line)
            if found and not found.group(1).startswith("@@"):
                self.fail(f"literal password baked into the image: {line.strip()}")

    def test_dialect_and_driver_are_patched(self):
        self.assertIn('dialect[[:space:]]*=[[:space:]]*"sqlite"', self.script)
        self.assertIn('driver[[:space:]]*=[[:space:]]*"rlm_sql_null"', self.script)
        self.assertIn('radius_check_v', self.script)
        self.assertIn('radius_reply_v', self.script)


class SiteConfigTests(SimpleTestCase):
    def setUp(self):
        self.site = (DEPLOY / "default").read_text(encoding="utf-8")

    def _section(self, name):
        match = re.search(rf"^\s*{name}\s*\{{(.*?)^\s*\}}", self.site, re.M | re.S)
        self.assertIsNotNone(match, f"no {name} section in sites-enabled/default")
        return match.group(1)

    def test_preacct_computes_the_unique_session_id(self):
        # acct_unique builds Acct-Unique-Session-Id, which the accounting section
        # and the ingestion link both key on.
        self.assertIn("acct_unique", self._section("preacct"))

    def test_accounting_persists_via_sql(self):
        self.assertIn("sql", self._section("accounting"))

    def test_preacct_is_declared_before_accounting(self):
        # FreeRADIUS runs the server's preacct section before accounting, so the
        # unique id must be computed by an earlier block in the file.
        self.assertLess(
            self.site.index("preacct {"), self.site.index("accounting {"),
            "preacct must be declared before accounting so Acct-Unique-Session-Id "
            "is set before the sql module writes the row",
        )
