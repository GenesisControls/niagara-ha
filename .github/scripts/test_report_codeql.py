"""Tests for report_codeql.py.

A reporting script that quietly reports nothing is worse than no script at
all: the job goes green and everyone believes CodeQL is clean. So the two
things worth testing are that a finding is actually found, and that an empty
or missing input fails loudly rather than passing.

The SARIF shapes here are the ones CodeQL really produces, and
`test_rules_may_live_on_an_extension` exists because `security-extended`
delivers its rules there rather than on the driver -- read only the driver
and every extended finding silently becomes a "warning".
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import report_codeql  # noqa: E402


def _sarif(results, rules=None, where="driver"):
    """A SARIF document with `rules` on the driver or on an extension."""
    driver = {"name": "CodeQL", "rules": [] if where != "driver" else (rules or [])}
    tool = {"driver": driver}
    if where == "extension":
        tool["extensions"] = [{"name": "codeql/python-queries",
                               "rules": rules or []}]
    return {"version": "2.1.0", "runs": [{"tool": tool, "results": results}]}


def _write(directory: Path, sarif, name="python.sarif"):
    (directory / name).write_text(json.dumps(sarif), encoding="utf-8")
    return directory


RESULT = {
    "ruleId": "py/sql-injection",
    "message": {"text": "This query depends on a user-provided value."},
    "locations": [{
        "physicalLocation": {
            "artifactLocation": {"uri": "bridge/niagara-ha/src/web.py"},
            "region": {"startLine": 412},
        }
    }],
}

ERROR_RULE = {
    "id": "py/sql-injection",
    "defaultConfiguration": {"level": "error"},
}


def test_a_finding_is_found(tmp_path):
    found = report_codeql.collect(_write(tmp_path, _sarif([RESULT], [ERROR_RULE])))
    assert len(found) == 1
    assert found[0].severity == "error"
    assert found[0].rule == "py/sql-injection"
    assert found[0].location == "bridge/niagara-ha/src/web.py:412"


def test_an_error_fails_the_job(tmp_path, monkeypatch, capsys):
    _write(tmp_path, _sarif([RESULT], [ERROR_RULE]))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert report_codeql.main(["report", str(tmp_path)]) == 1


def test_a_warning_does_not(tmp_path, monkeypatch):
    rule = {"id": "py/sql-injection",
            "defaultConfiguration": {"level": "warning"}}
    _write(tmp_path, _sarif([RESULT], [rule]))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert report_codeql.main(["report", str(tmp_path)]) == 0


def test_no_sarif_at_all_is_a_failure(tmp_path, monkeypatch):
    """The case that would otherwise pass silently.

    If `analyze` changes its output path or the step is reordered, the
    directory is empty. Returning 0 there would mean a green CodeQL check on
    a run that analysed nothing, which is the worst available outcome.
    """
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert report_codeql.main(["report", str(tmp_path)]) == 2
    with pytest.raises(FileNotFoundError):
        report_codeql.collect(tmp_path)


def test_a_clean_run_passes_and_says_so(tmp_path, monkeypatch, capsys):
    _write(tmp_path, _sarif([]))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert report_codeql.main(["report", str(tmp_path)]) == 0
    assert "0 total" in capsys.readouterr().out


def test_rules_may_live_on_an_extension(tmp_path):
    """security-extended puts its rules there, not on the driver."""
    found = report_codeql.collect(
        _write(tmp_path, _sarif([RESULT], [ERROR_RULE], where="extension")))
    assert found[0].severity == "error", (
        "an extension's rule severity was ignored, so every "
        "security-extended finding would be reported as a warning"
    )


def test_a_result_with_no_location_is_still_reported(tmp_path):
    bare = {"ruleId": "actions/missing-workflow-permissions",
            "message": {"text": "No permissions block."}}
    found = report_codeql.collect(_write(tmp_path, _sarif([bare])))
    assert len(found) == 1
    assert found[0].location == "unknown"


def test_every_sarif_in_the_directory_is_read(tmp_path):
    """One per language, and the summary has to cover all of them."""
    _write(tmp_path, _sarif([RESULT], [ERROR_RULE]), "python.sarif")
    _write(tmp_path, _sarif([RESULT], [ERROR_RULE]), "actions.sarif")
    assert len(report_codeql.collect(tmp_path)) == 2


def test_errors_sort_above_warnings(tmp_path):
    warn = dict(RESULT, ruleId="py/clear-text-logging-sensitive-data")
    rules = [ERROR_RULE,
             {"id": "py/clear-text-logging-sensitive-data",
              "defaultConfiguration": {"level": "warning"}}]
    found = report_codeql.collect(_write(tmp_path, _sarif([warn, RESULT], rules)))
    assert [f.severity for f in found] == ["error", "warning"]


def test_a_pipe_in_a_message_cannot_break_the_table(tmp_path):
    """A message containing `|` would otherwise corrupt the job summary."""
    piped = dict(RESULT, message={"text": "a | b\nand a newline"})
    found = report_codeql.collect(_write(tmp_path, _sarif([piped], [ERROR_RULE])))
    row = [line for line in report_codeql.as_markdown(found).splitlines()
           if line.startswith("| error")][0]
    assert "\\|" in row, "the pipe in the message was not escaped"
    # Count the pipes that still act as cell separators: four columns means
    # five of them. The escaped one must not be among them.
    assert row.replace("\\|", "").count("|") == 5, row
    assert "\n" not in row
