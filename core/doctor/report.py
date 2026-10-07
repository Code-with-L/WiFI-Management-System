"""Rendering: plain text one line per check, or --json for a script.

Two rules the rendering has to keep:

* Every non-pass shows its fix hint. A health check that says something is wrong
  without saying what to do about it just moves the work to the reader.
* Nothing here can invent a value to print. The renderer only formats what the
  checks already decided is safe, which is why no check passes a secret into a
  message in the first place.
"""

from __future__ import annotations

from .base import FAIL, PASS, SECTION_TITLES, WARN

STATUS_MARK = {PASS: "PASS", WARN: "WARN", FAIL: "FAIL"}

#: Plain-language summary of what the counts mean, so the last line is not just
#: arithmetic.
VERDICTS = {
    (True, 0): "Ready for customers.",
    (True, 1): "Usable, with one thing to look at.",
    (False, 0): "Not ready. See the failures above.",
}


def render_text(results, counts, *, show_fix_hints=True, quiet=False) -> str:
    """One line per check, grouped by section, with a summary at the end."""
    lines = []
    if quiet:
        lines.append("Spotting problems only. Showing PASS results: use without --quiet.")
        quiet = False

    current = None
    for result in results:
        if result.section != current:
            current = result.section
            title = SECTION_TITLES.get(result.section, result.section)
            lines.append("")
            lines.append(f"{title}")
            lines.append("-" * len(title))
        mark = STATUS_MARK.get(result.status, "?")
        lines.append(f"  [{mark}] {result.name}: {result.message}")
        if result.fix and result.status in (WARN, FAIL) and show_fix_hints:
            lines.append(f"         fix: {result.fix}")

    lines.append("")
    lines.append(_summary_line(counts))
    return "\n".join(lines)


def _summary_line(counts) -> str:
    passes = counts.get(PASS, 0)
    warns = counts.get(WARN, 0)
    fails = counts.get(FAIL, 0)
    parts = [f"{passes} passed"]
    if warns:
        parts.append(f"{warns} warning{'s' if warns != 1 else ''}")
    if fails:
        parts.append(f"{fails} failure{'s' if fails != 1 else ''}")
    verdict = _verdict(counts)
    return f"{counts['total']} checks: " + ", ".join(parts) + f". {verdict}"


def _verdict(counts) -> str:
    fails = counts.get(FAIL, 0)
    warns = counts.get(WARN, 0)
    if fails:
        return ("Not ready. Fix the failures above before taking customers."
                if fails > 1 else
                "Not ready. Fix the failure above before taking customers.")
    if warns:
        return ("Ready for customers, with warnings worth reading."
                if warns > 1 else
                "Ready for customers, with one warning worth reading.")
    return "Ready for customers."


def render_json(results, counts, *, generated_by="manage.py doctor") -> str:
    """Stable schema for scripts and CI.

    Keys are sorted so a diff between two runs is readable. `detail` is whatever
    the check chose to publish, and is already secret-free by construction.
    """
    import json

    return json.dumps(
        {
            "tool": generated_by,
            "sections": list(SECTION_TITLES),
            "summary": {
                "total": counts["total"],
                "passed": counts.get(PASS, 0),
                "warnings": counts.get(WARN, 0),
                "failures": counts.get(FAIL, 0),
                "ok": bool(counts.get("ok")),
            },
            "checks": [result.as_dict() for result in results],
        },
        indent=2,
        sort_keys=True,
    )
