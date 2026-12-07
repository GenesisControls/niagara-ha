"""Executing one queued write, in the process that owns the oBIX connection.

This is the only place where the rules (writer.py), the channel
(write_queue.py) and the station (obix_client.py) meet. It is kept separate
from all three so that each can be tested without the others.

The order is deliberate and must not be rearranged: decide, then act, then
confirm, then record. In particular the rails run before anything leaves the
process, so a refused write never touches the station and still appears in the
audit log — "we were asked and we said no" is worth as much as "we did it".
"""

from __future__ import annotations

import logging
import time
from typing import Optional

import writer
import write_queue

logger = logging.getLogger("niagara-ha.write_service")

REFUSED = "refused"
RELEASED = "released"
FAILED = "failed"
DRY_RUN = "dry_run"


class _PointView:
    """What writer.py needs to know about a point, from a points.yaml entry.

    Used only when the station cannot be read for the live point. The live
    point is preferred because its type and writability are authoritative,
    and points.yaml can be a discovery old.
    """

    def __init__(self, entry: dict):
        self.name = entry.get("name", "")
        self.point_type = entry.get("type", "unknown")
        self.writable = bool(entry.get("writable", False))
        self.precision = entry.get("precision")
        self.enum_range: list = []


def _result(
    request: write_queue.Request,
    outcome: str,
    message: str,
    *,
    level: Optional[int] = None,
    old: Optional[str] = None,
    new: Optional[str] = None,
) -> dict:
    return {
        "id": request.id,
        "action": request.action,
        "path": request.path,
        "outcome": outcome,
        "message": message,
        "level": level,
        "old": old,
        "new": new,
        "ts": time.time(),
    }


def execute(
    request: write_queue.Request,
    client,
    policy: dict,
    audit: writer.WriteAudit,
    *,
    default_level: int = writer.DEFAULT_LEVEL,
    entry: Optional[dict] = None,
) -> dict:
    """Carry out one request. Never raises: every outcome is a result dict."""
    path = request.path

    if request.action == write_queue.PROBE:
        # Read-only, so no rails and nothing audited. This is the report
        # whose absence let a 2,801-point station look as though nothing on
        # it was worth writing.
        probe = client.probe_writability(path)
        result = _result(request, "probed", "", level=policy.get("write_level"))
        result["probe"] = probe
        result["policy"] = policy
        result["message"] = _probe_summary(probe, policy)
        return result

    if request.action == write_queue.RELEASE:
        return _release(request, client, policy, audit)

    # The level the STATION will apply, from the export descriptor, recorded
    # per point in points.yaml. It is not sent anywhere — see obix_client —
    # but it is still validated, which means a point whose reserved level is
    # a life-safety level is refused outright rather than written to. That is
    # the one case where knowing the level without controlling it matters.
    level = policy.get("write_level") or default_level

    point = client.read_point(path)
    if point is None:
        if entry is None:
            return _result(
                request, FAILED,
                "could not read the point, and points.yaml has no record of it",
                level=level,
            )
        point = _PointView(entry)
    old = getattr(point, "value", None)

    try:
        encoded, level = writer.plan(
            point, request.value, level, policy.get("allow_write", False))
    except writer.WriteRefused as refusal:
        audit.record(
            point_path=path, name=getattr(point, "name", ""),
            action=request.action, old=old, new=str(request.value),
            level=level, outcome=REFUSED, detail=str(refusal),
            actor=request.actor, dry_run=request.dry_run,
        )
        return _result(request, REFUSED, str(refusal), level=level, old=old)

    if request.dry_run:
        audit.record(
            point_path=path, name=getattr(point, "name", ""),
            action=request.action, old=old, new=encoded.val, level=level,
            duration=request.duration, outcome=DRY_RUN,
            detail="dry run: nothing was sent",
            actor=request.actor, dry_run=True,
        )
        return _result(
            request, DRY_RUN,
            f"would write {encoded.to_xml()} at priority {level}",
            level=level, old=old, new=encoded.val,
        )

    if request.action == write_queue.OVERRIDE:
        duration = request.duration or "PT30M"
        sent = client.override_point(path, encoded.tag, encoded.val, duration)
    else:
        duration = None
        sent = client.write_point(path, encoded.tag, encoded.val)

    if not sent:
        audit.record(
            point_path=path, name=getattr(point, "name", ""),
            action=request.action, old=old, new=encoded.val, level=level,
            duration=duration, outcome=FAILED,
            detail="the station did not accept the request",
            actor=request.actor,
        )
        return _result(
            request, FAILED, "the station did not accept the write",
            level=level, old=old, new=encoded.val,
        )

    # Acceptance is not application. Re-read, and remember that a difference
    # is the ORDINARY case here: Home Assistant writes below the station's own
    # logic, so when the station is driving the point it correctly wins.
    observed = client.read_point_value(path)
    outcome = writer.classify_readback(encoded, observed)
    message = writer.readback_message(outcome, level)

    expires_at = None
    if duration:
        seconds = _duration_seconds(duration)
        expires_at = time.time() + seconds if seconds else None
    write_queue.record_held(path, level, expires_at)

    audit.record(
        point_path=path, name=getattr(point, "name", ""),
        action=request.action, old=old, new=encoded.val, level=level,
        duration=duration, outcome=outcome, detail=message,
        actor=request.actor,
    )
    return _result(
        request, outcome, message, level=level, old=old, new=encoded.val)


def _probe_summary(probe: dict, policy: dict) -> str:
    """One sentence a commissioning engineer can act on.

    The useful distinctions are not "writable true/false". They are: the
    station will not let us, the station will but nobody has allowed it here,
    or it will and we can but we could not give it back.
    """
    if not probe.get("exists"):
        return "the station does not have this point"
    if not probe.get("writable"):
        return (
            "the station exports this read-only: either no oBIX export "
            "descriptor reserves an input on it, or the oBIX user has no "
            "write permission on its category"
        )
    bits = []
    if not policy.get("allow_write"):
        bits.append("Allow writing is off here")
    if not probe.get("can_release"):
        bits.append(
            "the point advertises no auto operation, so a hold could not be "
            "released from here"
        )
    if not probe.get("can_override"):
        bits.append(
            "no override operation, so a hold would not expire on its own"
        )
    active = (probe.get("priority") or {}).get("active_level")
    level = policy.get("write_level")
    if active and level and active < level:
        bits.append(
            f"the station is driving it at priority {active}, above ours "
            f"({level}), so a write would be accepted and not take effect"
        )
    if not bits:
        return f"writable at priority {level or 'the descriptor default'}"
    return "writable, but: " + "; ".join(bits)


def _release(
    request: write_queue.Request,
    client,
    policy: dict,
    audit: writer.WriteAudit,
) -> dict:
    """Release what this client holds, by invoking the point's `auto`.

    Deliberately NOT gated on allow_write. Releasing is always safe and
    always allowed: if a point is held, the ability to give it back must not
    depend on a flag somebody may since have turned off.
    """
    path = request.path
    level = policy.get("write_level")

    if request.dry_run:
        audit.record(
            point_path=path, action=write_queue.RELEASE, level=level,
            outcome=DRY_RUN, detail="dry run: nothing was sent",
            actor=request.actor, dry_run=True,
        )
        return _result(request, DRY_RUN, "would release", level=level)

    if not client.release_point(path):
        audit.record(
            point_path=path, action=write_queue.RELEASE, level=level,
            outcome=FAILED,
            detail="the point does not advertise an auto operation, or it failed",
            actor=request.actor,
        )
        return _result(
            request, FAILED,
            "could not release: the point does not advertise an auto "
            "operation, or the station refused it",
            level=level,
        )

    write_queue.clear_held(path)
    audit.record(
        point_path=path, action=write_queue.RELEASE, level=level,
        outcome=RELEASED, detail="released to auto", actor=request.actor,
    )
    return _result(request, RELEASED, "released to auto", level=level)


def _duration_seconds(duration: str) -> Optional[float]:
    """Seconds in an ISO-8601 duration, for the hours/minutes/seconds we send.

    Only used to note when a hold is expected to lapse. Niagara is what
    actually expires it, so a duration this cannot parse costs a tidy record
    and nothing else.
    """
    import re

    match = re.fullmatch(
        r"PT(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?",
        (duration or "").strip().upper(),
    )
    if not match or not any(match.groups()):
        return None
    hours, minutes, seconds = (float(g or 0) for g in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def run_pending(
    client,
    audit: writer.WriteAudit,
    *,
    default_level: int = writer.DEFAULT_LEVEL,
    limit: int = 50,
) -> int:
    """Drain the write queue. Returns how many requests were carried out.

    Called from the poll loop's idle tick, so a write waits at most a second
    rather than a poll interval.
    """
    import point_manager

    requests = write_queue.take_all(limit=limit)
    if not requests:
        return 0

    selections = point_manager.load_point_selections()
    for request in requests:
        policy = point_manager.get_write_policy(request.path, selections)
        try:
            result = execute(
                request, client, policy, audit,
                default_level=default_level,
                entry=selections.get(request.path),
            )
        except Exception:
            # A request must always get an answer. Without this, the asking
            # side waits out its timeout and reports "unknown" for what was
            # really a bug here.
            logger.exception("Write request %s failed unexpectedly", request.id)
            result = _result(
                request, FAILED, "the bridge failed while carrying this out")
        write_queue.complete(request.id, result)
    return len(requests)
