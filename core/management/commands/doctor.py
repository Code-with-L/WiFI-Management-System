"""`python manage.py doctor` - is this install ready to take customers?

Runs six groups of checks (config, services, network, security, backups, data)
and prints one line per check with PASS, WARN or FAIL, a fix hint for anything
that is not a pass, and a summary count. Exits non-zero if any check failed, so
it can gate a deploy script or a CI step.

    python manage.py doctor
    docker compose exec web python manage.py doctor
    python manage.py doctor --section config --fix-hints
    python manage.py doctor --json | jq '.summary'
    python manage.py doctor --send-test-alert

No secret value is ever printed. Secrets are reported by name and length only,
and a check that crashes reports the exception type rather than the message,
because a connection error carries the password with it.
"""

from __future__ import annotations

import sys

from django.core.management.base import BaseCommand

from core.doctor import Context, FAIL, SECTIONS, run, summarise
from core.doctor import report as reporting
from core.doctor import security as security_checks


class Command(BaseCommand):
    help = "Check whether this install is configured and running well enough for customers."

    def add_arguments(self, parser):
        parser.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="Machine-readable output: summary counts plus one object per check.",
        )
        parser.add_argument(
            "--section",
            action="append",
            choices=list(SECTIONS),
            dest="sections",
            help=(
                "Only run one section. Repeat for several: "
                "--section config --section services. Default: all of them."
            ),
        )
        parser.add_argument(
            "--fix-hints",
            action="store_true",
            dest="fix_hints",
            help="Print the fix hint under every warning and failure (the default).",
        )
        parser.add_argument(
            "--no-fix-hints",
            action="store_true",
            dest="no_fix_hints",
            help="Leave the fix hints out, for a shorter report.",
        )
        parser.add_argument(
            "--quiet",
            action="store_true",
            help="Only show warnings and failures.",
        )
        parser.add_argument(
            "--send-test-alert",
            action="store_true",
            dest="send_test_alert",
            help="Also send one test alert through the configured alert channel.",
        )

    def handle(self, *args, **options):
        ctx = Context()
        results = run(ctx, sections=options["sections"])
        counts = summarise(results)

        # The hint is on by default; --fix-hints is accepted so the intent is
        # explicit in a runbook, and --no-fix-hints turns them off.
        show_hints = not options["no_fix_hints"] or options["fix_hints"]

        if options["as_json"]:
            # JSON goes to stdout alone, so it can be piped straight into jq.
            self.stdout.write(reporting.render_json(results, counts))
        else:
            if options["quiet"]:
                results = [r for r in results if r.status != "PASS"]
            self.stdout.write(
                reporting.render_text(
                    results, counts,
                    show_fix_hints=show_hints,
                )
            )

        if options["send_test_alert"]:
            self._send_test_alert(ctx, as_json=options["as_json"])

        if counts.get(FAIL):
            sys.exit(1)

    def _send_test_alert(self, ctx, *, as_json):
        sent, message = security_checks.send_test_alert(ctx)
        if as_json:
            # Keep stdout valid JSON: the alert line goes to stderr instead.
            self.stderr.write(message)
        else:
            self.stdout.write("")
            self.stdout.write(message if sent else self.style.WARNING(message))
