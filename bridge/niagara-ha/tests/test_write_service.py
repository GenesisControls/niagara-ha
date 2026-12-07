"""Tests for carrying out one queued write.

The order write_service enforces — decide, act, confirm, record — is what
these check. Most of them are about what must NOT reach the station.
"""
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import write_queue  # noqa: E402
import write_service  # noqa: E402
import writer  # noqa: E402


@dataclass
class FakePoint:
    name: str = "RoomSetpoint"
    point_type: str = "numeric"
    writable: bool = True
    value: str = "19.0"
    precision: int | None = None
    enum_range: list = field(default_factory=list)


class FakeClient:
    """A station that records what it was asked to do."""

    def __init__(
        self,
        point=None,
        *,
        accept: bool = True,
        readback: str | None = None,
        can_release: bool = True,
    ):
        self.point = point if point is not None else FakePoint()
        self.accept = accept
        self.readback = readback
        self.can_release = can_release
        self.writes: list[tuple] = []
        self.overrides: list[tuple] = []
        self.releases: list[str] = []

    def read_point(self, path):
        return self.point

    def read_point_value(self, path):
        return self.readback

    def write_point(self, path, tag, val):
        self.writes.append((path, tag, val))
        return self.accept

    def override_point(self, path, tag, val, duration):
        self.overrides.append((path, tag, val, duration))
        return self.accept

    def release_point(self, path):
        self.releases.append(path)
        return self.can_release


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(write_queue, "QUEUE_DIR", tmp_path / "writes")
    monkeypatch.setattr(write_queue, "HELD_FILE", tmp_path / "held.json")


@pytest.fixture
def audit(tmp_path):
    return writer.WriteAudit(str(tmp_path / "writes.jsonl"))


def request(action=write_queue.WRITE, **kwargs):
    kwargs.setdefault("id", "req1")
    kwargs.setdefault("path", "/config/AHU1/Setpoint")
    kwargs.setdefault("ts", time.time())
    return write_queue.Request(action=action, **kwargs)


ALLOWED = {"allow_write": True, "write_level": 14}
NOT_ALLOWED = {"allow_write": False, "write_level": 14}


# ── The happy path ───────────────────────────────────────────────────────────

def test_an_applied_write_reports_the_old_and_new_value(audit):
    client = FakeClient(readback="21.5")
    result = write_service.execute(
        request(value="21.5"), client, ALLOWED, audit)
    assert result["outcome"] == writer.APPLIED
    assert result["old"] == "19.0"
    assert result["new"] == "21.5"
    assert result["level"] == 14
    assert client.writes == [("/config/AHU1/Setpoint", "real", "21.5")]


def test_the_write_is_audited_with_everything_needed_to_answer_did_we_do_that(audit):
    client = FakeClient(readback="21.5")
    write_service.execute(
        request(value="21.5", actor="ha:number.ahu1_setpoint"),
        client, ALLOWED, audit)
    entry = audit.tail()[0]
    assert entry["path"] == "/config/AHU1/Setpoint"
    assert entry["old"] == "19.0"
    assert entry["new"] == "21.5"
    assert entry["level"] == 14
    assert entry["actor"] == "ha:number.ahu1_setpoint"


def test_an_override_sends_a_duration_and_notes_when_it_lapses(audit):
    client = FakeClient(readback="22.0")
    result = write_service.execute(
        request(write_queue.OVERRIDE, value="22.0", duration="PT30M"),
        client, ALLOWED, audit)
    assert result["outcome"] == writer.APPLIED
    # "22" and not "22.0": writer.encode keeps an integral value integral,
    # because some stations echo the literal into a display string.
    assert client.overrides == [
        ("/config/AHU1/Setpoint", "real", "22", "PT30M")]
    held = write_queue.load_held()["/config/AHU1/Setpoint"]
    assert held["level"] == 14
    assert held["expires_at"] == pytest.approx(time.time() + 1800, abs=5)


def test_an_override_with_no_duration_still_gets_one(audit):
    """A hold with no expiry is the thing this design is trying to avoid, so
    a missing duration becomes a default rather than an indefinite hold."""
    client = FakeClient(readback="22.0")
    write_service.execute(
        request(write_queue.OVERRIDE, value="22.0"), client, ALLOWED, audit)
    assert client.overrides[0][3] == "PT30M"


# ── Accepted but not in effect: the ordinary case ────────────────────────────

def test_a_write_the_station_overrules_is_not_a_failure(audit):
    """Home Assistant writes BELOW the station's own logic, so when the
    station is driving the point it correctly wins. Reporting this as a
    failure would invite a retry against a building that is behaving."""
    client = FakeClient(readback="19.0")  # unchanged: the station is driving
    result = write_service.execute(
        request(value="21.5"), client, ALLOWED, audit)
    assert result["outcome"] == writer.NOT_IN_EFFECT
    assert "higher level" in result["message"]
    assert result["outcome"] != write_service.FAILED


def test_an_unconfirmable_write_says_so(audit):
    client = FakeClient(readback=None)
    result = write_service.execute(
        request(value="21.5"), client, ALLOWED, audit)
    assert result["outcome"] == writer.UNKNOWN
    assert "could not read the point back" in result["message"]


# ── Refusals: nothing reaches the station ───────────────────────────────────

def test_a_point_without_allow_write_is_never_sent(audit):
    client = FakeClient()
    result = write_service.execute(
        request(value="21.5"), client, NOT_ALLOWED, audit)
    assert result["outcome"] == write_service.REFUSED
    assert client.writes == []


def test_an_accumulator_is_never_sent(audit):
    client = FakeClient(FakePoint(name="TodaysTotal"))
    result = write_service.execute(
        request(value="0"), client, ALLOWED, audit)
    assert result["outcome"] == write_service.REFUSED
    assert "accumulator" in result["message"]
    assert client.writes == []


def test_a_point_whose_reserved_level_is_life_safety_is_refused(audit):
    """The level is not sent anywhere — the station applies it from the
    export descriptor. But if somebody engineered that descriptor at level 1,
    this point must not be written at all, and this is the only place that
    can notice."""
    client = FakeClient()
    result = write_service.execute(
        request(value="21.5"), client,
        {"allow_write": True, "write_level": 1}, audit)
    assert result["outcome"] == write_service.REFUSED
    assert "life-safety" in result["message"]
    assert client.writes == []


def test_a_refusal_is_audited_too(audit):
    """"We were asked and we said no" is worth as much in the log as
    "we did it"."""
    write_service.execute(
        request(value="21.5"), FakeClient(), NOT_ALLOWED, audit)
    entry = audit.tail()[0]
    assert entry["outcome"] == write_service.REFUSED
    assert "Allow writing" in entry["detail"]


def test_a_bad_value_is_refused_rather_than_guessed(audit):
    client = FakeClient()
    result = write_service.execute(
        request(value="warmer"), client, ALLOWED, audit)
    assert result["outcome"] == write_service.REFUSED
    assert client.writes == []


# ── Dry run ──────────────────────────────────────────────────────────────────

def test_a_dry_run_sends_nothing_and_says_what_it_would_have_sent(audit):
    client = FakeClient()
    result = write_service.execute(
        request(value="21.5", dry_run=True), client, ALLOWED, audit)
    assert result["outcome"] == write_service.DRY_RUN
    assert '<real val="21.5"/>' in result["message"]
    assert "priority 14" in result["message"]
    assert client.writes == [] and client.overrides == []


def test_a_dry_run_is_marked_in_the_audit_log(audit):
    write_service.execute(
        request(value="21.5", dry_run=True), FakeClient(), ALLOWED, audit)
    assert audit.tail()[0]["dry_run"] is True


def test_a_dry_run_records_nothing_as_held(audit):
    write_service.execute(
        request(value="21.5", dry_run=True), FakeClient(), ALLOWED, audit)
    assert write_queue.load_held() == {}


# ── Releasing ────────────────────────────────────────────────────────────────

def test_a_release_clears_the_hold(audit):
    write_queue.record_held("/config/AHU1/Setpoint", 14)
    client = FakeClient()
    result = write_service.execute(
        request(write_queue.RELEASE), client, ALLOWED, audit)
    assert result["outcome"] == write_service.RELEASED
    assert client.releases == ["/config/AHU1/Setpoint"]
    assert write_queue.load_held() == {}


def test_releasing_does_not_require_allow_write(audit):
    """If a point is held, the ability to give it back must not depend on a
    flag somebody may since have turned off."""
    client = FakeClient()
    result = write_service.execute(
        request(write_queue.RELEASE), client, NOT_ALLOWED, audit)
    assert result["outcome"] == write_service.RELEASED
    assert client.releases == ["/config/AHU1/Setpoint"]


def test_a_release_the_station_cannot_do_is_reported_clearly(audit):
    client = FakeClient(can_release=False)
    result = write_service.execute(
        request(write_queue.RELEASE), client, ALLOWED, audit)
    assert result["outcome"] == write_service.FAILED
    assert "auto operation" in result["message"]


def test_a_failed_release_leaves_the_hold_recorded(audit):
    """Forgetting a hold we could not release would be the worst outcome
    available: nothing would ever try again, and nothing would show it."""
    write_queue.record_held("/config/AHU1/Setpoint", 14)
    write_service.execute(
        request(write_queue.RELEASE), FakeClient(can_release=False),
        ALLOWED, audit)
    assert "/config/AHU1/Setpoint" in write_queue.load_held()


# ── When the station or the bridge misbehaves ───────────────────────────────

def test_a_write_the_station_rejects_is_reported_as_failed(audit):
    client = FakeClient(accept=False)
    result = write_service.execute(
        request(value="21.5"), client, ALLOWED, audit)
    assert result["outcome"] == write_service.FAILED
    assert "did not accept" in result["message"]


def test_an_unreadable_point_falls_back_to_what_points_yaml_knows(audit):
    """A station mid-reconnect should not make a write impossible when
    points.yaml already records the point's type."""
    client = FakeClient(point=None)
    client.point = None
    client.readback = "21.5"
    result = write_service.execute(
        request(value="21.5"), client, ALLOWED, audit,
        entry={"name": "RoomSetpoint", "type": "numeric", "writable": True})
    assert result["outcome"] == writer.APPLIED


def test_an_unknown_unreadable_point_is_a_clear_failure(audit):
    client = FakeClient()
    client.point = None
    result = write_service.execute(
        request(value="21.5"), client, ALLOWED, audit, entry=None)
    assert result["outcome"] == write_service.FAILED
    assert "no record of it" in result["message"]


# ── Draining the queue ───────────────────────────────────────────────────────

def test_run_pending_answers_every_request_even_when_one_blows_up(
        audit, monkeypatch):
    """Without this, the asking side waits out its timeout and reports
    "unknown" for what was really a bug in here."""
    import point_manager
    monkeypatch.setattr(point_manager, "load_point_selections", lambda: {
        "/config/AHU1/Setpoint": {
            "name": "RoomSetpoint", "type": "numeric",
            "writable": True, "allow_write": True, "write_level": 14,
        },
    })

    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(write_service, "execute", explode)
    request_id = write_queue.submit(
        write_queue.WRITE, "/config/AHU1/Setpoint", value="21.5")
    assert write_service.run_pending(FakeClient(), audit) == 1
    result = write_queue.result_of(request_id)
    assert result["outcome"] == write_service.FAILED


def test_run_pending_is_cheap_when_nothing_is_queued(audit):
    assert write_service.run_pending(FakeClient(), audit) == 0


def test_run_pending_carries_out_a_queued_write(audit, monkeypatch):
    import point_manager
    monkeypatch.setattr(point_manager, "load_point_selections", lambda: {
        "/config/AHU1/Setpoint": {
            "name": "RoomSetpoint", "type": "numeric",
            "writable": True, "allow_write": True, "write_level": 14,
        },
    })
    client = FakeClient(readback="21.5")
    request_id = write_queue.submit(
        write_queue.WRITE, "/config/AHU1/Setpoint", value="21.5", actor="ha")
    assert write_service.run_pending(client, audit) == 1
    assert client.writes == [("/config/AHU1/Setpoint", "real", "21.5")]
    assert write_queue.result_of(request_id)["outcome"] == writer.APPLIED


# ── Duration parsing ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("duration,seconds", [
    ("PT30M", 1800), ("PT1H", 3600), ("PT90S", 90),
    ("PT1H30M", 5400), ("pt15m", 900),
])
def test_durations_we_send_are_understood(duration, seconds):
    assert write_service._duration_seconds(duration) == seconds


@pytest.mark.parametrize("duration", ["", None, "PT", "30 minutes", "P1D"])
def test_an_unparseable_duration_costs_a_tidy_record_and_nothing_else(duration):
    """Niagara is what expires the hold. Failing to parse the duration must
    not stop the write."""
    assert write_service._duration_seconds(duration) is None
