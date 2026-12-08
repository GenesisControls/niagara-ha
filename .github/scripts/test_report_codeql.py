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


@pytest.fixture
def no_baseline(tmp_path, monkeypatch):
    """An empty baseline file, so these tests never read the real one."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    path = tmp_path / "empty-baseline.txt"
    path.write_text("# nothing baselined\n", encoding="utf-8")
    return str(path)


def test_an_error_fails_the_job(tmp_path, no_baseline):
    _write(tmp_path, _sarif([RESULT], [ERROR_RULE]))
    assert report_codeql.main(["report", str(tmp_path), no_baseline]) == 1


def test_a_warning_does_not(tmp_path, no_baseline):
    rule = {"id": "py/sql-injection",
            "defaultConfiguration": {"level": "warning"}}
    _write(tmp_path, _sarif([RESULT], [rule]))
    assert report_codeql.main(["report", str(tmp_path), no_baseline]) == 0


def test_no_sarif_at_all_is_a_failure(tmp_path, no_baseline):
    """The case that would otherwise pass silently.

    If `analyze` changes its output path or the step is reordered, the
    directory is empty. Returning 0 there would mean a green CodeQL check on
    a run that analysed nothing, which is the worst available outcome.
    """
    empty = tmp_path / "empty"
    empty.mkdir()
    assert report_codeql.main(["report", str(empty), no_baseline]) == 2
    with pytest.raises(FileNotFoundError):
        report_codeql.collect(empty)


def test_a_clean_run_passes_and_says_so(tmp_path, no_baseline, capsys):
    _write(tmp_path, _sarif([]))
    assert report_codeql.main(["report", str(tmp_path), no_baseline]) == 0
    assert "0 total" in capsys.readouterr().out


# -- the baseline --------------------------------------------------------

def test_a_baselined_error_does_not_fail_the_job(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    _write(tmp_path, _sarif([RESULT], [ERROR_RULE]))
    baseline = tmp_path / "baseline.txt"
    baseline.write_text(
        "# a comment, and a trailing one below\n"
        "py/sql-injection bridge/niagara-ha/src/web.py  # triaged\n",
        encoding="utf-8")

    assert report_codeql.main(["report", str(tmp_path), str(baseline)]) == 0
    out = capsys.readouterr().out
    assert "1 baselined" in out
    assert "py/sql-injection" in out, "a baselined finding must still be shown"


def test_a_new_error_still_fails_even_with_a_baseline(tmp_path, monkeypatch):
    """The whole point: the baseline must not become a blanket exemption."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    other = dict(RESULT, ruleId="py/code-injection")
    rules = [ERROR_RULE, {"id": "py/code-injection",
                          "defaultConfiguration": {"level": "error"}}]
    _write(tmp_path, _sarif([RESULT, other], rules))
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("py/sql-injection bridge/niagara-ha/src/web.py\n",
                        encoding="utf-8")

    assert report_codeql.main(["report", str(tmp_path), str(baseline)]) == 1


def test_the_baseline_ignores_the_line_number(tmp_path):
    """Deliberate: a line number goes stale on the next edit above it."""
    moved = dict(RESULT)
    moved["locations"] = [{"physicalLocation": {
        "artifactLocation": {"uri": "bridge/niagara-ha/src/web.py"},
        "region": {"startLine": 9999},
    }}]
    found = report_codeql.collect(_write(tmp_path, _sarif([moved], [ERROR_RULE])))
    assert found[0].key == "py/sql-injection bridge/niagara-ha/src/web.py"


def test_a_stale_baseline_entry_is_reported_but_does_not_fail(
        tmp_path, monkeypatch, capsys):
    """A build that went red for a fix would teach people to stop fixing."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    _write(tmp_path, _sarif([RESULT], [ERROR_RULE]))
    baseline = tmp_path / "baseline.txt"
    baseline.write_text(
        "py/sql-injection bridge/niagara-ha/src/web.py\n"
        "py/gone bridge/niagara-ha/src/old.py\n",
        encoding="utf-8")

    assert report_codeql.main(["report", str(tmp_path), str(baseline)]) == 0
    out = capsys.readouterr().out
    assert "py/gone" in out
    assert "can be deleted" in out


def test_a_run_that_found_nothing_calls_no_entry_stale(
        tmp_path, monkeypatch, capsys):
    """The workflow runs one job per language.

    The `actions` job legitimately finds nothing, and from its SARIF alone
    every Python baseline entry looks fixed. Reporting them as deletable on
    every run is how a real signal becomes noise.
    """
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    _write(tmp_path, _sarif([]), "actions.sarif")
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("py/log-injection bridge/niagara-ha/src/web.py\n",
                        encoding="utf-8")

    assert report_codeql.main(["report", str(tmp_path), str(baseline)]) == 0
    assert "can be deleted" not in capsys.readouterr().out


def test_a_missing_baseline_file_baselines_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    _write(tmp_path, _sarif([RESULT], [ERROR_RULE]))
    assert report_codeql.main(
        ["report", str(tmp_path), str(tmp_path / "nope.txt")]) == 1


def test_the_real_baseline_file_parses_and_is_scoped_to_the_retired_tree():
    """A guard on the baseline itself.

    The baseline exists for the oBIX add-on, which is being retired. An entry
    for bacnet/ or bridge/custom_components/ would be exempting the code that
    has a future, which is the one thing this file must not be used for.
    """
    path = Path(__file__).resolve().parent / report_codeql.BASELINE_FILE
    keys = report_codeql.load_baseline(path)
    assert keys, "the real baseline file did not parse"
    for key in keys:
        rule, _, location = key.partition(" ")
        assert rule.startswith("py/") or rule.startswith("actions/"), key
        assert location.startswith("bridge/niagara-ha/src/"), (
            f"{key}: only the retired oBIX transport may be baselined"
        )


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
           if "py/sql-injection" in line and line.startswith("|")][0]
    assert "\\|" in row, "the pipe in the message was not escaped"
    # Count the pipes that still act as cell separators. Five columns --
    # marker, severity, rule, where, message -- means six of them, and the
    # escaped one must not be among them.
    assert row.replace("\\|", "").count("|") == 6, row
    assert "\n" not in row
