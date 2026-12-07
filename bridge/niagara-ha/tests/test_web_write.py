"""Tests for the write endpoints.

Nothing here reaches a station: the web process has no oBIX connection, so a
request crosses write_queue and the poll loop answers it. These tests stand in
for the loop, which is what lets them check the one behaviour that is easy to
get wrong and expensive to get wrong — what the API says when the loop does
not answer at all.
"""
import json
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

pytest.importorskip("flask", reason="Flask is needed to import web.py")

import web  # noqa: E402
import write_queue  # noqa: E402
import writer  # noqa: E402

POINT = "/config/AHU1/Setpoint"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(write_queue, "QUEUE_DIR", tmp_path / "writes")
    monkeypatch.setattr(write_queue, "HELD_FILE", tmp_path / "held.json")
    monkeypatch.setattr(web, "WRITE_AUDIT_FILE", tmp_path / "writes.jsonl")
    # Answer instantly rather than waiting on a loop that is not running.
    monkeypatch.setattr(web, "WRITE_TIMEOUT_SECONDS", 0.2)
    web.app.config["TESTING"] = True
    with web.app.test_client() as test_client:
        yield test_client


def answer(outcome="applied", **extra):
    """Stand in for the poll loop: take the request and publish a result."""
    taken = write_queue.take_all()
    assert len(taken) == 1, "expected exactly one queued request"
    request = taken[0]
    write_queue.complete(request.id, {"outcome": outcome, **extra})
    return request


# ── Writing ──────────────────────────────────────────────────────────────────

def test_a_write_defaults_to_an_override_so_the_hold_expires_itself(client):
    """The safest default: Niagara releases the level when the duration
    lapses, so a hold survives Home Assistant being restarted."""
    response = client.post("/api/write", json={"path": POINT, "value": 21.5})
    # The request is queued before the response is produced, so inspect it
    # after the fact via the queue - the endpoint itself timed out.
    assert response.status_code == 504
    taken = write_queue.take_all()
    assert taken[0].action == write_queue.OVERRIDE
    assert taken[0].value == "21.5"


def test_a_plain_write_can_be_asked_for_explicitly(client):
    client.post("/api/write", json={
        "path": POINT, "value": 21.5, "action": "write"})
    assert write_queue.take_all()[0].action == write_queue.WRITE


def test_an_unknown_action_is_refused(client):
    response = client.post("/api/write", json={
        "path": POINT, "value": 1, "action": "demolish"})
    assert response.status_code == 400
    assert write_queue.take_all() == []


def test_a_write_needs_a_path_and_a_value(client):
    assert client.post("/api/write", json={"value": 1}).status_code == 400
    assert client.post("/api/write", json={"path": POINT}).status_code == 400
    assert write_queue.take_all() == []


def test_a_value_of_zero_is_a_value(client):
    """`if not value` would drop a legitimate write of 0 - off, closed,
    stopped - which is exactly the write someone reaches for in a hurry."""
    client.post("/api/write", json={"path": POINT, "value": 0})
    assert write_queue.take_all()[0].value == "0"


def test_the_actor_is_recorded_so_the_audit_log_can_name_it(client):
    client.post("/api/write", json={
        "path": POINT, "value": 1, "actor": "ha:number.ahu1_setpoint"})
    assert write_queue.take_all()[0].actor == "ha:number.ahu1_setpoint"


def test_a_dry_run_is_passed_through(client):
    client.post("/api/write", json={
        "path": POINT, "value": 1, "dry_run": True})
    assert write_queue.take_all()[0].dry_run is True


# ── What happens when the loop does not answer ──────────────────────────────

def test_a_timeout_is_reported_as_unknown_and_never_as_a_failure(client):
    """Telling Home Assistant a write failed when we do not know would
    invite a retry against a point that may already have moved."""
    response = client.post("/api/write", json={"path": POINT, "value": 21.5})
    body = response.get_json()
    assert response.status_code == 504
    assert body["outcome"] == "unknown"
    assert "does NOT mean the write failed" in body["message"]
    assert "audit log" in body["message"]


def test_a_refusal_comes_back_as_a_conflict_not_a_server_error(
        client, monkeypatch):
    """A refused write is a decision, not a malfunction, and the integration
    has to be able to tell them apart."""
    monkeypatch.setattr(
        write_queue, "collect",
        lambda request_id, timeout=None: {
            "outcome": "refused", "message": "Allow writing is off"},
    )
    response = client.post("/api/write", json={"path": POINT, "value": 1})
    assert response.status_code == 409
    assert response.get_json()["outcome"] == "refused"


def test_an_applied_write_comes_back_with_its_result(client, monkeypatch):
    monkeypatch.setattr(
        write_queue, "collect",
        lambda request_id, timeout=None: {
            "outcome": "applied", "old": "19.0", "new": "21.5", "level": 14},
    )
    body = client.post(
        "/api/write", json={"path": POINT, "value": 21.5}).get_json()
    assert body["outcome"] == "applied"
    assert body["old"] == "19.0"
    assert body["level"] == 14


# ── Releasing ────────────────────────────────────────────────────────────────

def test_a_release_is_queued_with_no_value(client):
    client.post("/api/write/release", json={"path": POINT})
    taken = write_queue.take_all()[0]
    assert taken.action == write_queue.RELEASE
    assert taken.value is None


def test_a_release_needs_a_path(client):
    assert client.post("/api/write/release", json={}).status_code == 400


# ── Probing ──────────────────────────────────────────────────────────────────

def test_a_probe_is_queued_as_a_read_only_request(client):
    client.get(f"/api/write/probe?path={POINT}")
    assert write_queue.take_all()[0].action == write_queue.PROBE


def test_a_probe_needs_a_path(client):
    assert client.get("/api/write/probe").status_code == 400


# ── Policy ───────────────────────────────────────────────────────────────────

def test_the_policy_of_a_point_can_be_read(client, monkeypatch):
    monkeypatch.setattr(web, "get_write_policy", lambda path: {
        "path": path, "allow_write": True, "write_level": 14})
    body = client.get(f"/api/write/policy?path={POINT}").get_json()
    assert body["allow_write"] is True
    assert body["write_level"] == 14


def test_allow_writing_can_be_turned_on(client, monkeypatch):
    recorded = {}

    def fake_set(path, *, allow_write=None, write_level=None):
        recorded.update(
            path=path, allow_write=allow_write, write_level=write_level)
        return {"path": path, "allow_write": allow_write,
                "write_level": write_level}

    monkeypatch.setattr(web, "set_write_policy", fake_set)
    response = client.post("/api/write/policy", json={
        "path": POINT, "allow_write": True, "write_level": 14})
    assert response.status_code == 200
    assert recorded == {"path": POINT, "allow_write": True, "write_level": 14}


def test_a_life_safety_level_cannot_be_recorded_as_a_points_level(client):
    """The level is engineered on the export descriptor, not here - but if
    somebody types 1 into this field, refusing it is the last chance to
    notice before a write goes out at a level above every interlock."""
    for level in (1, 2):
        response = client.post("/api/write/policy", json={
            "path": POINT, "allow_write": True, "write_level": level})
        assert response.status_code == 400
        assert "life-safety" in response.get_json()["error"]


def test_a_nonsense_level_is_refused(client):
    for level in (0, 17, "eight"):
        response = client.post("/api/write/policy", json={
            "path": POINT, "write_level": level})
        assert response.status_code == 400, level


def test_a_policy_for_an_unknown_point_is_a_404(client, monkeypatch):
    def missing(path, **kwargs):
        raise KeyError(path)

    monkeypatch.setattr(web, "set_write_policy", missing)
    response = client.post("/api/write/policy", json={
        "path": "/config/Gone", "allow_write": True})
    assert response.status_code == 404


def test_the_policy_endpoint_needs_a_path(client):
    assert client.get("/api/write/policy").status_code == 400
    assert client.post("/api/write/policy", json={}).status_code == 400


def test_everything_currently_writable_can_be_listed(client, monkeypatch):
    monkeypatch.setattr(web, "write_allowed_points", lambda: [
        {"path": "/a", "allow_write": True, "write_level": 14},
        {"path": "/b", "allow_write": True, "write_level": 15},
    ])
    body = client.get("/api/write/allowed").get_json()
    assert body["count"] == 2
    assert [p["path"] for p in body["points"]] == ["/a", "/b"]


# ── Held and audit ───────────────────────────────────────────────────────────

def test_what_is_held_is_reported(client):
    write_queue.record_held(POINT, 14)
    body = client.get("/api/write/held").get_json()
    assert body["count"] == 1
    assert body["held"][POINT]["level"] == 14


def test_nothing_held_is_an_empty_answer_not_an_error(client):
    body = client.get("/api/write/held").get_json()
    assert body == {"count": 0, "held": {}}


def test_the_audit_log_is_readable_newest_first(client, tmp_path):
    audit = writer.WriteAudit(str(tmp_path / "writes.jsonl"))
    audit.record(point_path="/first", new="1", level=14, outcome="applied")
    audit.record(point_path="/second", new="2", level=14, outcome="refused")
    body = client.get("/api/write/audit").get_json()
    assert body["count"] == 2
    assert body["entries"][0]["path"] == "/second"


def test_refusals_appear_in_the_audit_log_too(client, tmp_path):
    audit = writer.WriteAudit(str(tmp_path / "writes.jsonl"))
    audit.record(
        point_path="/p", action="write", outcome="refused",
        detail="refused by the accumulator backstop")
    entries = client.get("/api/write/audit").get_json()["entries"]
    assert entries[0]["outcome"] == "refused"
    assert "accumulator" in entries[0]["detail"]


def test_a_missing_audit_log_reads_as_empty(client):
    assert client.get("/api/write/audit").get_json() == {
        "count": 0, "entries": []}


def test_the_audit_limit_is_clamped_rather_than_trusted(client, tmp_path):
    audit = writer.WriteAudit(str(tmp_path / "writes.jsonl"))
    for i in range(5):
        audit.record(point_path=f"/p{i}", new=str(i))
    assert client.get("/api/write/audit?limit=0").status_code == 200
    assert client.get("/api/write/audit?limit=999999").status_code == 200
    assert client.get("/api/write/audit?limit=nonsense").status_code == 200
