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

    def test_unlabelled_rejects_fall_back_to_invalid_code(self):
        # Checked against the whole file: the post-auth section nests other
        # blocks, so a naive brace match would stop at the first inner `}`.
        self.assertIn("INVALID_CODE", self.site)

    def test_nothing_follows_sql_in_the_session_section(self):
        """An `if` here silently turns a Simultaneous-Use rejection into an accept.

        A conditional after the module call overwrites the section's return code,
        so `rcode` is lost and the reject never propagates. Verified with
        `freeradius -X`: the section logged `} # session = fail` and the request was
        answered Access-Accept. The DEVICE_LIMIT Reply-Message comes from
        radius_reply_v instead, so this section must stay a bare `sql`.
        """
        body = self._braced_section("session")
        # Strip comments: the prose above mentions `sql` by name.
        code = "\n".join(
            line for line in body.splitlines() if not line.strip().startswith("#"))
        self.assertEqual(
            code.strip(), "sql",
            "the session section must be a bare `sql` call; found "
            f"{code.strip()!r}")

    def test_post_auth_redacts_the_password_before_writing_radpostauth(self):
        self.assertIn('&User-Password := "<redacted>"', self._braced_section("post-auth"))

    def _braced_section(self, name):
        """Return a named section, matching braces so nesting is handled."""
        start = re.search(rf"^\s*{name}\s*\{{", self.site, re.M)
        self.assertIsNotNone(start, f"no {name} section in sites-enabled/default")
        depth, index = 0, start.end() - 1
        while index < len(self.site):
            if self.site[index] == "{":
                depth += 1
            elif self.site[index] == "}":
                depth -= 1
                if depth == 0:
                    return self.site[start.end():index]
            index += 1
        self.fail(f"unbalanced braces in the {name} section")


class RejectReasonTests(SimpleTestCase):
    """The reason codes come from the reply view, not from unlang branching.

    Setting them in unlang proved unreliable: rlm_expiration signals an expired
    account with `userlock` rather than `reject`, and a Simultaneous-Use reject
    replaces the reply with radiusd.conf's msg_denied before anything can tag it.
    """

    def setUp(self):
        self.migration = (
            DEPLOY.parents[1] / "radius" / "migrations"
            / "0004_reject_reply_message.py"
        ).read_text(encoding="utf-8")

    def test_reply_view_carries_every_code_the_login_page_understands(self):
        for code in ("DEVICE_LIMIT", "DATA_FINISHED", "EXPIRED"):
            self.assertIn(f"'{code}'", self.migration)

    def test_codes_live_in_the_reply_view_not_the_check_view(self):
        # A check-table Reply-Message never reaches the client; see the module
        # docstring. Guard against someone "simplifying" it back.
        self.assertNotIn("radius_check_v", self.migration)

    def test_reply_rows_use_distinct_synthetic_ids(self):
        used = {int(n) for n in re.findall(r"l\.id::bigint \* 10 \+ (\d)", self.migration)}
        # 1-3 come from 0002 and are restated in the reverse SQL; 4 is new, so it
        # only appears in the forward direction.
        self.assertEqual(used, {1, 2, 3, 4})
        for n in (1, 2, 3):
            self.assertEqual(
                len(re.findall(rf"\* 10 \+ {n}\)", self.migration)), 2,
                f"id offset {n} must appear in both the forward and reverse SQL")
        self.assertEqual(
            len(re.findall(r"\* 10 \+ 4\)", self.migration)), 1,
            "id offset 4 must appear exactly once")
