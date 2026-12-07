"""Tests for the write rails.

These are the rules that stand between a dashboard and a building, so they
are tested without a station: no HTTP, no mocks of a station's moods, just
the decisions. Every test here is a thing that should never be allowed to
start working by accident.
"""
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import writer  # noqa: E402


@dataclass
class FakePoint:
    name: str = "RoomSetpoint"
    point_type: str = "numeric"
    writable: bool = True
    precision: int | None = None
    enum_range: list = field(default_factory=list)


# ── Priority levels ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("level", [1, 2])
def test_life_safety_levels_are_refused(level):
    """Level 1 overrides safety interlocks. This must never be reachable."""
    with pytest.raises(writer.WriteRefused, match="life-safety"):
        writer.check_level(level)


@pytest.mark.parametrize("level", [0, -1, 17, 100])
def test_levels_outside_the_array_are_refused(level):
    with pytest.raises(writer.WriteRefused, match="outside"):
        writer.check_level(level)


@pytest.mark.parametrize("level", ["eight", None, "", 3.7j])
def test_non_numeric_levels_are_refused(level):
    with pytest.raises(writer.WriteRefused):
        writer.check_level(level)


@pytest.mark.parametrize("level", [3, 8, 10, 14, 15, 16])
def test_usable_levels_pass(level):
    assert writer.check_level(level) == level


def test_the_default_level_is_below_the_conventional_operator_level():
    """The design puts Home Assistant UNDER the station's own logic.

    8 is the conventional manual-operator level and is typically where a
    station's own logic sits. An earlier draft of these rules defaulted to 8,
    which was wrong in the dangerous direction: a forgotten hold there can
    stop a schedule working. The default must stay below it.
    """
    assert writer.DEFAULT_LEVEL > 8


# ── The accumulator backstop ─────────────────────────────────────────────────

@pytest.mark.parametrize("name", [
    "TodaysTotal", "Todays_Total", "Yesterday", "ThisMonth", "LastMonth",
    "ThisWeek", "ThisYear", "Total", "kWh", "RunHours", "Runtime",
    "Energy Consumption", "pump-1-runtime",
])
def test_accumulators_are_refused_by_name(name):
    """Writing a meter total corrupts consumption history and the energy
    dashboard derived from it. 132 of the 303 writable points on the
    reference station were exactly this."""
    assert writer.is_accumulator(name)
    reason = writer.refuse_reason(FakePoint(name=name), allow_write=True)
    assert reason is not None and "accumulator" in reason


@pytest.mark.parametrize("name", [
    "TotalFlowSetpoint", "RoomSetpoint", "TempAdjust", "StartStopCommand",
    "AirConModeCommand", "TotaliserEnable", "SupplyAirTemp",
])
def test_setpoints_that_merely_mention_a_total_stay_writable(name):
    """The backstop is anchored to the end of the name on purpose."""
    assert not writer.is_accumulator(name)
    assert writer.refuse_reason(FakePoint(name=name), allow_write=True) is None


# ── Point-level refusals ─────────────────────────────────────────────────────

def test_allow_write_is_required_and_separate_from_exposing():
    reason = writer.refuse_reason(FakePoint(), allow_write=False)
    assert reason is not None and "Allow writing" in reason


def test_a_read_only_point_says_why_rather_than_just_no():
    """Upstream concluded a 2,801-point station had nothing writable. The
    reason was that nothing had been exported for writing, and the message
    has to be able to say so."""
    reason = writer.refuse_reason(FakePoint(writable=False), allow_write=True)
    assert reason is not None
    assert "export descriptor" in reason
    assert "permission" in reason


def test_string_points_are_never_written():
    """170 writable strings on the reference station were all metadata -
    Name, UnitServes. A dashboard does not rename plant."""
    reason = writer.refuse_reason(
        FakePoint(name="UnitServes", point_type="string"), allow_write=True)
    assert reason is not None and "string" in reason


def test_unwritable_types_are_refused():
    for point_type in ("datetime", "duration", "unknown"):
        reason = writer.refuse_reason(
            FakePoint(point_type=point_type), allow_write=True)
        assert reason is not None, point_type


def test_check_point_raises_what_refuse_reason_reports():
    with pytest.raises(writer.WriteRefused):
        writer.check_point(FakePoint(writable=False), allow_write=True)


# ── Encoding ─────────────────────────────────────────────────────────────────

def test_numeric_encodes_as_real():
    assert writer.encode(FakePoint(), "21.5") == writer.Encoded("real", "21.5")


def test_an_integral_numeric_does_not_gain_a_decimal_point():
    assert writer.encode(FakePoint(), 21).val == "21"
    assert writer.encode(FakePoint(), "21.0").val == "21"


def test_numeric_is_rounded_to_the_points_own_precision():
    point = FakePoint(precision=1)
    assert writer.encode(point, "21.46").val == "21.5"


def test_integer_encodes_as_int():
    assert writer.encode(FakePoint(point_type="integer"), "3") == \
        writer.Encoded("int", "3")


@pytest.mark.parametrize("given,expected", [
    ("true", "true"), ("on", "true"), ("1", "true"), ("Yes", "true"),
    ("false", "false"), ("OFF", "false"), ("0", "false"), ("no", "false"),
])
def test_boolean_accepts_the_words_home_assistant_actually_sends(given, expected):
    out = writer.encode(FakePoint(point_type="boolean"), given)
    assert out == writer.Encoded("bool", expected)


def test_a_non_boolean_is_refused_rather_than_guessed():
    with pytest.raises(writer.WriteRefused):
        writer.encode(FakePoint(point_type="boolean"), "maybe")


def test_enum_is_validated_against_the_points_own_range():
    point = FakePoint(point_type="enum", enum_range=["Off", "Heat", "Cool"])
    assert writer.encode(point, "Cool") == writer.Encoded("enum", "Cool")
    with pytest.raises(writer.WriteRefused, match="Off, Heat, Cool"):
        writer.encode(point, "Dehumidify")


def test_enum_with_no_known_range_is_passed_through():
    """A range the client could not fetch must not block a write it would
    otherwise allow - the station validates it too."""
    point = FakePoint(point_type="enum")
    assert writer.encode(point, "Cool").val == "Cool"


def test_a_number_is_refused_rather_than_sent_as_a_string():
    """Inferring the element from the Python value is how a setpoint gets
    written as a str and silently does nothing."""
    with pytest.raises(writer.WriteRefused, match="not a number"):
        writer.encode(FakePoint(), "warmer please")


def test_xml_escaping_of_a_value():
    point = FakePoint(point_type="enum")
    assert writer.encode(point, 'He said "no" & <left>').to_xml() == (
        '<enum val="He said &quot;no&quot; &amp; &lt;left&gt;"/>'
    )


# ── plan() ───────────────────────────────────────────────────────────────────

def test_plan_applies_every_rail():
    encoded, level = writer.plan(FakePoint(), "21.5", 14, allow_write=True)
    assert encoded.to_xml() == '<real val="21.5"/>'
    assert level == 14


def test_plan_refuses_the_level_before_looking_at_the_point():
    """A life-safety level is refused even for a point that is otherwise
    perfectly writable."""
    with pytest.raises(writer.WriteRefused, match="life-safety"):
        writer.plan(FakePoint(), "21.5", 1, allow_write=True)


# ── Read-back ────────────────────────────────────────────────────────────────

def test_a_matching_readback_is_applied():
    intended = writer.Encoded("real", "21.5")
    assert writer.classify_readback(intended, "21.5") == writer.APPLIED
    assert writer.classify_readback(intended, "21.500000") == writer.APPLIED


def test_a_differing_readback_is_not_an_error():
    """By design Home Assistant writes below the station's logic, so
    'accepted and not in effect' is the ordinary case and must not be
    reported as a failure."""
    intended = writer.Encoded("real", "21.5")
    outcome = writer.classify_readback(intended, "19.0")
    assert outcome == writer.NOT_IN_EFFECT
    message = writer.readback_message(outcome, 14)
    assert "higher level" in message
    assert "fail" not in message.lower()


def test_an_unreadable_point_is_unknown_not_applied():
    intended = writer.Encoded("real", "21.5")
    assert writer.classify_readback(intended, None) == writer.UNKNOWN
    assert writer.classify_readback(intended, "nonsense") == writer.UNKNOWN


def test_boolean_and_enum_readbacks():
    assert writer.classify_readback(writer.Encoded("bool", "true"), "True") == \
        writer.APPLIED
    assert writer.classify_readback(writer.Encoded("enum", "Cool"), "Heat") == \
        writer.NOT_IN_EFFECT


# ── The audit log ────────────────────────────────────────────────────────────

def test_every_write_is_recorded_with_what_it_changed(tmp_path):
    audit = writer.WriteAudit(str(tmp_path / "writes.jsonl"))
    audit.record(
        point_path="/config/AHU1/Setpoint", name="Setpoint",
        old="19.0", new="21.5", level=14, outcome="applied", actor="ha",
    )
    entries = audit.tail()
    assert len(entries) == 1
    assert entries[0]["old"] == "19.0"
    assert entries[0]["new"] == "21.5"
    assert entries[0]["level"] == 14
    assert entries[0]["actor"] == "ha"
    assert entries[0]["ts"]


def test_the_audit_log_is_one_json_object_per_line(tmp_path):
    """So it survives a truncated write and can be read with anything."""
    path = tmp_path / "writes.jsonl"
    audit = writer.WriteAudit(str(path))
    for i in range(3):
        audit.record(point_path=f"/p{i}", new=str(i), action="write")
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3
    assert [json.loads(line)["new"] for line in lines] == ["0", "1", "2"]


def test_the_newest_entry_comes_first(tmp_path):
    audit = writer.WriteAudit(str(tmp_path / "writes.jsonl"))
    audit.record(point_path="/first", new="1")
    audit.record(point_path="/second", new="2")
    assert audit.tail()[0]["path"] == "/second"


def test_releases_are_audited_too(tmp_path):
    audit = writer.WriteAudit(str(tmp_path / "writes.jsonl"))
    audit.record(point_path="/p", action="release", level=14, outcome="released")
    assert audit.tail()[0]["action"] == "release"


def test_a_dry_run_is_recorded_as_one(tmp_path):
    """A dry run must be distinguishable in the log from a real write, or the
    audit trail lies about what the building was asked to do."""
    audit = writer.WriteAudit(str(tmp_path / "writes.jsonl"))
    audit.record(point_path="/p", new="21.5", level=14, dry_run=True)
    assert audit.tail()[0]["dry_run"] is True


def test_an_unwritable_audit_log_does_not_stop_a_release(tmp_path):
    """Losing a log line is bad. Refusing to release a held point because a
    disk is full is worse."""
    audit = writer.WriteAudit(str(tmp_path / "nope" / "x" / "writes.jsonl"))
    audit._path = str(tmp_path)  # a directory: open() for append will fail
    audit.record(point_path="/p", action="release")  # must not raise


def test_the_audit_log_rotates_rather_than_growing_without_bound(tmp_path):
    path = tmp_path / "writes.jsonl"
    audit = writer.WriteAudit(str(path), max_bytes=200)
    for i in range(40):
        audit.record(point_path=f"/some/long/point/path/number/{i}", new=str(i))
    assert (tmp_path / "writes.jsonl.1").exists()
    assert path.stat().st_size < 4000


def test_tail_of_a_missing_log_is_empty(tmp_path):
    assert writer.WriteAudit(str(tmp_path / "absent.jsonl")).tail() == []


def test_tail_skips_a_torn_line(tmp_path):
    path = tmp_path / "writes.jsonl"
    path.write_text('{"path": "/good"}\n{"path": "/tor\n', encoding="utf-8")
    entries = writer.WriteAudit(str(path)).tail()
    assert [e["path"] for e in entries] == ["/good"]


# ── Atomic state ─────────────────────────────────────────────────────────────

def test_atomic_write_json_leaves_no_partial_file(tmp_path):
    path = tmp_path / "held.json"
    writer.atomic_write_json(str(path), {"/config/AHU1/Setpoint": 14})
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "/config/AHU1/Setpoint": 14}
    assert list(tmp_path.glob("*.tmp")) == []


def test_atomic_write_json_creates_the_directory(tmp_path):
    path = tmp_path / "nested" / "held.json"
    writer.atomic_write_json(str(path), [])
    assert path.exists()
