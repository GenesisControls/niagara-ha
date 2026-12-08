#!/usr/bin/env python3
"""Turn a CodeQL SARIF file into a readable report, and a pass/fail.

Why this exists: GitHub code scanning is free for public repositories and
otherwise needs Advanced Security, which a personal account does not have. On
a private personal repository the CodeQL analysis runs to completion and then
fails at the upload step -- so the expensive part has already happened and the
results exist, and all that is missing is somewhere to put them.

So the workflow runs `analyze` with `upload: never` and an `output:`
directory, and this reads what would have been uploaded: prints every result,
writes a table to the job summary, and exits non-zero on an error-severity
one. The effect is a CodeQL check that reports something on a private
repository rather than a red X meaning "not entitled".

It is a file rather than a `run: |` block so that it can be run by hand on a
downloaded artifact, and so that test_report_codeql.py can cover it.

Usage:
    python .github/scripts/report_codeql.py sarif-results
"""

from __future__ import annotations

import json
import os
import pathlib
import sys

#: Lowest first. Anything CodeQL emits that is not one of these sorts last.
SEVERITY_ORDER = {"error": 0, "warning": 1, "note": 2}

#: The severity that fails the build. CodeQL's own default for code scanning
#: is to alert on error and warning; failing on warning as well would stop
#: every push on this codebase's existing noise, so the gate is errors and
#: the warnings are reported for a human to read.
FAILING_SEVERITY = "error"


class Finding(tuple):
    """(severity, rule, location, message). A tuple so sorting is obvious."""

    __slots__ = ()

    def __new__(cls, severity: str, rule: str, location: str, message: str):
        return super().__new__(cls, (severity, rule, location, message))

    @property
    def severity(self) -> str:
        return self[0]

    @property
    def rule(self) -> str:
        return self[1]

    @property
    def location(self) -> str:
        return self[2]

    @property
    def message(self) -> str:
        return self[3]


def _location_of(result: dict) -> str:
    """The first physical location, as `path:line`, or "unknown".

    A SARIF result can carry several locations and some carry none at all
    (a rule about the configuration rather than a line of code). Reporting
    "unknown" is better than skipping the finding.
    """
    for location in result.get("locations", []):
        physical = location.get("physicalLocation", {})
        uri = physical.get("artifactLocation", {}).get("uri")
        if not uri:
            continue
        line = physical.get("region", {}).get("startLine")
        return f"{uri}:{line}" if line else uri
    return "unknown"


def _severity_of(result: dict, rules: dict) -> str:
    """The result's level, preferring the rule's configured default.

    CodeQL puts the severity on the rule, not usually on the result, so a
    reader of `result["level"]` alone sees almost everything as a warning.
    """
    rule = rules.get(result.get("ruleId"), {})
    configured = rule.get("defaultConfiguration", {}).get("level")
    return configured or result.get("level") or "warning"


def findings_in(sarif: dict) -> list[Finding]:
    """Every result in one parsed SARIF document."""
    found: list[Finding] = []
    for run in sarif.get("runs", []):
        driver = run.get("tool", {}).get("driver", {})
        rules = {rule.get("id"): rule for rule in driver.get("rules", [])}
        # An extension's rules live on the extension, not the driver, and
        # security-extended arrives that way -- miss these and the whole
        # point of asking for the extended query pack is lost.
        for extension in driver.get("extensions", []) or []:
            for rule in extension.get("rules", []) or []:
                rules.setdefault(rule.get("id"), rule)
        for extension in run.get("tool", {}).get("extensions", []) or []:
            for rule in extension.get("rules", []) or []:
                rules.setdefault(rule.get("id"), rule)

        for result in run.get("results", []):
            found.append(Finding(
                _severity_of(result, rules),
                result.get("ruleId") or "unknown-rule",
                _location_of(result),
                (result.get("message", {}).get("text") or "").strip(),
            ))
    return found


def collect(directory: pathlib.Path) -> list[Finding]:
    """Every finding across every SARIF file in `directory`, sorted."""
    files = sorted(directory.glob("*.sarif"))
    if not files:
        raise FileNotFoundError(
            f"no .sarif file in {directory}: the analysis did not complete"
        )
    found: list[Finding] = []
    for path in files:
        found.extend(findings_in(json.loads(path.read_text(encoding="utf-8"))))
    found.sort(key=lambda f: (SEVERITY_ORDER.get(f.severity, 3),
                              f.rule, f.location))
    return found


def _cell(text: str) -> str:
    """`text` safe to put in a Markdown table cell."""
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def as_markdown(found: list[Finding]) -> str:
    lines = [f"## CodeQL: {len(found)} result(s)", ""]
    if not found:
        lines += ["No results. The SARIF is attached to this run as an "
                  "artifact.", ""]
        return "\n".join(lines)
    lines += ["| severity | rule | where | message |", "|---|---|---|---|"]
    for finding in found:
        lines.append(
            f"| {finding.severity} | `{finding.rule}` "
            f"| `{finding.location}` | {_cell(finding.message)} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    directory = pathlib.Path(argv[1] if len(argv) > 1 else "sarif-results")
    try:
        found = collect(directory)
    except FileNotFoundError as err:
        print(err, file=sys.stderr)
        return 2

    for finding in found:
        print(f"{finding.severity:8} {finding.rule:45} "
              f"{finding.location}  {finding.message}")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(as_markdown(found))

    failing = [f for f in found if f.severity == FAILING_SEVERITY]
    if failing:
        print(f"\n{len(failing)} {FAILING_SEVERITY}-severity result(s); "
              f"failing the job.", file=sys.stderr)
        return 1
    print(f"\nNo {FAILING_SEVERITY}-severity results ({len(found)} total).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
