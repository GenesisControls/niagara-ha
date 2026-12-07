"""Tests for the channel a write crosses between the add-on's two processes.

The properties that matter here are not about speed. They are: a taken
request is never executed twice, an unanswerable request reports "I don't
know" rather than "it failed", and a stale request is dropped rather than
applied late to a building.
"""
import json
import sys
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import write_queue  # noqa: E402


@pytest.fixture(autouse=True)
def queue_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(write_queue, "QUEUE_DIR", tmp_path / "writes")
    monkeypatch.setattr(write_queue, "HELD_FILE", tmp_path / "held.json")
    return tmp_path / "writes"


# ── Submitting ───────────────────────────────────────────────────────────────

def test_a_submitted_request_is_waiting_to_be_taken():
    request_id = write_queue.submit(
        write_queue.WRITE, "/config/AHU1/Setpoint", value="21.5", actor="ha")
    taken = write_queue.take_all()
    assert [r.id for r in taken] == [request_id]
    assert taken[0].path == "/config/AHU1/Setpoint"
    assert taken[0].value == "21.5"
    assert taken[0].actor == "ha"


def test_an_unknown_action_is_refused_at_the_door():
    with pytest.raises(ValueError):
        write_queue.submit("delete_everything", "/config/AHU1/Setpoint")


def test_a_value_is_stored_as_text_so_the_type_comes_from_the_point():
    write_queue.submit(write_queue.WRITE, "/p", value=21.5)
    assert write_queue.take_all()[0].value == "21.5"


def test_release_needs_no_value():
    write_queue.submit(write_queue.RELEASE, "/p")
    taken = write_queue.take_all()
    assert taken[0].action == write_queue.RELEASE
    assert taken[0].value is None


# ── Taking ───────────────────────────────────────────────────────────────────

def test_a_taken_request_is_gone_and_cannot_run_twice():
    """A write that crashes the loop must not be retried on the next pass,
    forever, against a building."""
    write_queue.submit(write_queue.WRITE, "/p", value="1")
    assert len(write_queue.take_all()) == 1
    assert write_queue.take_all() == []


def test_take_all_is_empty_when_nothing_was_ever_queued():
    assert write_queue.take_all() == []


def test_requests_come_back_in_the_order_they_were_asked_for():
    """Not the order their filenames sort in — those are uuid4 hex and sort
    at random, so two writes to one point could otherwise be applied the
    wrong way round and the last value asked for would not be the one that
    stuck.
    """
    now = time.time()
    ids = []
    for i in range(3):
        ids.append(write_queue.submit(write_queue.WRITE, f"/p{i}", value=str(i)))
    # Rewrite the timestamps so the intended order is the REVERSE of
    # whatever the random filenames happen to give.
    for offset, request_id in enumerate(reversed(ids)):
        path = write_queue.QUEUE_DIR / f"{request_id}.request"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["ts"] = now - 10 + offset
        path.write_text(json.dumps(data), encoding="utf-8")

    taken = write_queue.take_all()
    assert [r.path for r in taken] == ["/p2", "/p1", "/p0"]


def test_take_all_honours_its_limit():
    for i in range(5):
        write_queue.submit(write_queue.WRITE, f"/p{i}", value="1")
    assert len(write_queue.take_all(limit=2)) == 2
    assert len(write_queue.take_all()) == 3


def test_an_unreadable_request_is_dropped_not_retried(queue_dir):
    queue_dir.mkdir(parents=True, exist_ok=True)
    (queue_dir / "torn.request").write_text("{not json", encoding="utf-8")
    assert write_queue.take_all() == []
    assert not (queue_dir / "torn.request").exists()


def test_a_malformed_request_is_dropped(queue_dir):
    queue_dir.mkdir(parents=True, exist_ok=True)
    (queue_dir / "bad.request").write_text(
        json.dumps({"id": "x", "action": "write"}), encoding="utf-8")  # no path
    assert write_queue.take_all() == []


def test_a_stale_request_is_not_applied_late():
    """A setpoint somebody asked for ten minutes ago is not worth applying
    now - the loop may have been down, and the building has moved on."""
    request_id = write_queue.submit(write_queue.WRITE, "/p", value="21.5")
    path = write_queue.QUEUE_DIR / f"{request_id}.request"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["ts"] = time.time() - (write_queue.REQUEST_TTL_SECONDS + 10)
    path.write_text(json.dumps(data), encoding="utf-8")

    assert write_queue.take_all() == []
    result = write_queue.result_of(request_id)
    assert result["outcome"] == "expired"
    assert "sat for" in result["message"]


# ── Results ──────────────────────────────────────────────────────────────────

def test_a_result_reaches_whoever_asked():
    request_id = write_queue.submit(write_queue.WRITE, "/p", value="21.5")
    write_queue.take_all()
    write_queue.complete(request_id, {"outcome": "applied", "message": "ok"})
    assert write_queue.collect(request_id, timeout=0.2)["outcome"] == "applied"


def test_a_collected_result_is_taken_away():
    request_id = write_queue.submit(write_queue.WRITE, "/p", value="1")
    write_queue.take_all()
    write_queue.complete(request_id, {"outcome": "applied"})
    assert write_queue.collect(request_id, timeout=0.2) is not None
    assert write_queue.result_of(request_id) is None


def test_no_result_means_unknown_rather_than_failed():
    """The loop may be mid-cycle or down. Reporting a write as failed when we
    simply do not know would invite a retry against a point that may already
    have moved."""
    assert write_queue.collect("never-existed", timeout=0.1) is None


def test_a_result_carries_a_timestamp_even_if_the_caller_forgot():
    write_queue.complete("abc", {"outcome": "applied"})
    assert write_queue.result_of("abc")["ts"] > 0


def test_uncollected_results_are_purged():
    write_queue.complete("old", {"outcome": "applied"})
    path = write_queue.QUEUE_DIR / "old.result"
    import os
    stale = time.time() - (write_queue.RESULT_TTL_SECONDS + 60)
    os.utime(path, (stale, stale))
    assert write_queue.purge_stale() == 1
    assert not path.exists()


def test_purge_keeps_a_fresh_result():
    write_queue.complete("fresh", {"outcome": "applied"})
    assert write_queue.purge_stale() == 0
    assert write_queue.result_of("fresh") is not None


# ── Held points ──────────────────────────────────────────────────────────────

def test_a_hold_is_recorded_with_its_level():
    write_queue.record_held("/config/AHU1/Setpoint", 14)
    held = write_queue.load_held()
    assert held["/config/AHU1/Setpoint"]["level"] == 14
    assert held["/config/AHU1/Setpoint"]["since"] > 0


def test_releasing_clears_the_hold():
    write_queue.record_held("/p", 14)
    write_queue.clear_held("/p")
    assert write_queue.load_held() == {}


def test_clearing_a_hold_that_is_not_there_does_nothing():
    write_queue.clear_held("/never-held")
    assert write_queue.load_held() == {}


def test_a_lapsed_override_stops_being_reported_as_held():
    """Niagara is what actually releases it - this only keeps our record
    honest, and must never be mistaken for the thing that releases."""
    write_queue.record_held("/expired", 14, expires_at=time.time() - 1)
    write_queue.record_held("/still-held", 14, expires_at=time.time() + 3600)
    assert write_queue.expire_held() == ["/expired"]
    assert list(write_queue.load_held()) == ["/still-held"]


def test_a_hold_with_no_expiry_is_never_expired_by_us():
    write_queue.record_held("/indefinite", 14)
    assert write_queue.expire_held() == []
    assert "/indefinite" in write_queue.load_held()


def test_a_missing_or_torn_held_file_reads_as_nothing_held(queue_dir):
    assert write_queue.load_held() == {}
    write_queue.HELD_FILE.parent.mkdir(parents=True, exist_ok=True)
    write_queue.HELD_FILE.write_text("{tor", encoding="utf-8")
    assert write_queue.load_held() == {}
