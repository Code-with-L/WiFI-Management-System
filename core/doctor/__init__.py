"""Production readiness checks for the hotspot install.

Run with `python manage.py doctor` (or `docker compose exec web python manage.py
doctor`). The check functions live next to this in `config`, `services`,
`network`, `security` and `backups`; importing this package registers them all.

The names below are this package's public surface: the management command, the
drill and the tests import them from `core.doctor` rather than from `core.doctor.base`.
`__all__` is declared so that pyflakes treats the re-exports as used, which is
why they are not flagged as unused imports.
"""

from .base import (
    FAIL,
    PASS,
    SECTION_TITLES,
    SECTIONS,
    STATUSES,
    WARN,
    CheckResult,
    Context,
    all_checks,
    check,
    checks_for,
    describe_secret,
    fail,
    looks_like_placeholder,
    pass_,
    run,
    summarise,
    warn,
)

# Importing each module is what registers its checks, so they are part of the
# public surface in the sense that matters: dropping one would silently reduce
# the number of checks the doctor runs.
from . import backups, config, network, security, services

__all__ = (
    "FAIL",
    "PASS",
    "SECTION_TITLES",
    "SECTIONS",
    "STATUSES",
    "WARN",
    "CheckResult",
    "Context",
    "all_checks",
    "backups",
    "check",
    "checks_for",
    "config",
    "describe_secret",
    "fail",
    "looks_like_placeholder",
    "network",
    "pass_",
    "run",
    "security",
    "services",
    "summarise",
    "warn",
)
