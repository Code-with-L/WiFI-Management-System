"""Result type, injected context and registry behind `manage.py doctor`.

Design notes worth reading before adding a check:

1. **A check never raises.** A doctor that dies on the first broken thing is
   useless during an incident, so every check is wrapped and an exception
   becomes a FAIL. The exception *type* is reported and the message is dropped,
   because an exception from Django, psycopg or redis routinely carries the
   connection string, and the connection string carries the password. Reporting
   `type(exc).__name__` keeps the failure visible without leaking.

2. **Configuration arrives through `Context`, not through `django.conf`.**
   That is what makes each check function unit-testable against a fake
   environment: a test builds a `Context` with a fake settings object and a fake
   environ dict and calls the real check function, instead of patching module
   internals and hoping the patch survives a refactor.

3. **Every message is written to be secret-free by construction.** Checks print
   names, lengths and "set / not set", never values. `core/tests/test_doctor.py`
   asserts this by running the whole suite of checks with known fake secrets and
   searching the rendered output for them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone

PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"
STATUSES = (PASS, WARN, FAIL)

#: Sections in report order.
SECTIONS = ("config", "services", "network", "security", "backups", "data")

#: Human-readable section titles.
SECTION_TITLES = {
    "config": "Configuration",
    "services": "Services",
    "network": "Network",
    "security": "Security",
    "backups": "Backups",
    "data": "Data protection",
}


@dataclass
class CheckResult:
    """One line of doctor output, plus enough detail to be machine-readable."""

    name: str
    section: str
    status: str
    message: str
    fix: str = ""
    detail: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.section}.{self.name}"

    def as_dict(self) -> dict:
        payload = {
            "name": self.name,
            "section": self.section,
            "key": self.key,
            "status": self.status,
            "message": self.message,
        }
        if self.fix:
            payload["fix"] = self.fix
        if self.detail:
            payload["detail"] = self.detail
        return payload


def pass_(name, section, message, **detail) -> CheckResult:
    return CheckResult(name, section, PASS, message, "", detail)


def warn(name, section, message, fix, **detail) -> CheckResult:
    return CheckResult(name, section, WARN, message, fix, detail)


def fail(name, section, message, fix, **detail) -> CheckResult:
    return CheckResult(name, section, FAIL, message, fix, detail)


class Context:
    """The environment a check reads, injectable so tests can fake it.

    With no arguments this reads the live Django settings and `os.environ`,
    which is what the management command uses. A test passes a fake settings
    object and a fake environ dict.
    """

    def __init__(self, settings=None, env=None, now=None):
        self._settings = settings
        self._env = env
        self._now = now

    def setting(self, name, default=None):
        if self._settings is not None:
            return getattr(self._settings, name, default)
        from django.conf import settings as live_settings

        return getattr(live_settings, name, default)

    def env(self, name, default=""):
        source = self._env if self._env is not None else os.environ
        value = source.get(name, default)
        return default if value is None else value

    def now(self) -> datetime:
        if self._now is not None:
            return self._now()
        return datetime.now(timezone.utc)


_REGISTRY: dict[str, list] = {section: [] for section in SECTIONS}


def check(section):
    """Register a check function under a section.

    The function's own name becomes the check name, so `def django_debug(ctx)`
    inside the config section is `config.django_debug` in `--json` output.
    """

    def register(function):
        if section not in _REGISTRY:
            raise ValueError(f"unknown doctor section {section!r}")
        _REGISTRY[section].append(function)
        function.doctor_section = section
        return function

    return register


def checks_for(section) -> list:
    return list(_REGISTRY.get(section, []))


def all_checks() -> list:
    return [fn for section in SECTIONS for fn in _REGISTRY[section]]


def _run_one(function, ctx) -> CheckResult:
    section = function.doctor_section
    name = function.__name__
    try:
        result = function(ctx)
    except Exception as exc:  # noqa: BLE001 - a doctor must survive anything
        # Deliberately only the type name: see the module docstring.
        return CheckResult(
            name,
            section,
            FAIL,
            f"This check could not finish: {type(exc).__name__}.",
            "Read the error above for the traceback. If the message mentions a "
            "password or connection string, that is this command refusing to "
            "print it; check the service directly.",
            {},
        )
    if not isinstance(result, CheckResult):
        return CheckResult(name, section, FAIL,
                           "This check returned the wrong type.", "", {})
    if result.status in (WARN, FAIL) and not result.fix:
        # A non-pass without a fix hint is a bug in the check, not in the shop.
        result.fix = "No fix hint was written for this check."
    return result


def run(ctx: Context | None = None, sections=None) -> list:
    """Run every check, in section order, and return the results."""
    ctx = ctx if ctx is not None else Context()
    wanted = list(sections) if sections else list(SECTIONS)
    unknown = [s for s in wanted if s not in SECTIONS]
    if unknown:
        raise ValueError(
            f"unknown section(s): {', '.join(unknown)}. "
            f"Choose from: {', '.join(SECTIONS)}"
        )
    results = []
    for section in SECTIONS:
        if section not in wanted:
            continue
        for function in _REGISTRY[section]:
            results.append(_run_one(function, ctx))
    return results


def summarise(results) -> dict:
    counts = {status: 0 for status in STATUSES}
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
    counts["total"] = len(results)
    counts["ok"] = counts[FAIL] == 0
    return counts


def describe_secret(value, minimum=None) -> str:
    """How a secret is described in output: name, length, and nothing else."""
    if value is None or value == "":
        return "not set"
    shown = f"set ({len(value)} characters)"
    if minimum is not None and len(value) < minimum:
        shown += f", too short (needs at least {minimum})"
    return shown


#: Substrings that mean a value was copied from an example and never replaced.
PLACEHOLDER_MARKERS = (
    "change-me",
    "changeme",
    "change_me",
    "replace-me",
    "replace_me",
    "your-",
    "your_",
    "example",
    "placeholder",
    "password",
    "supersecret",
    "letmein",
    "admin123",
    "root",
    "test-only",
)


def looks_like_placeholder(value: str) -> bool:
    if not value:
        return False
    lowered = value.strip().lower()
    if len(value.strip()) <= 12:
        return True
    return any(marker in lowered for marker in PLACEHOLDER_MARKERS)
