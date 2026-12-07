"""The channel a write crosses between the two processes.

The add-on runs a Flask UI and a polling loop, and the loop owns the oBIX
connection. They already coordinate through the filesystem — the loop watches
points.yaml, and a rescan is a request file — so a write is one more file
rather than a new channel. See rescan.py, which this deliberately resembles.

Giving the loop every write buys two things worth more than the latency it
costs:

  * **One writer per station.** Two processes writing would mean two audit
    logs and two opinions about what is currently held.
  * **Read-back for free**, because the loop is the thing that already knows
    each point's value.

A taken request is deleted BEFORE it is executed, which is rescan.py's lesson
applied where it matters more: a write that crashes the loop must not be
retried on the next pass, forever, against a building. The web side then waits
for a result that never arrives and reports that it does not know — which is
the honest answer and the safe one.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger("niagara-ha.write_queue")

QUEUE_DIR = Path("/config/niagara-ha/writes")
HELD_FILE = Path("/config/niagara-ha/held.json")

#: A result nobody collected is rubbish after this long. The web side waits
#: seconds; anything older than this means the asker went away.
RESULT_TTL_SECONDS = 300.0

#: A request the loop never got to — it was down, or restarting. Executing a
#: setpoint change somebody asked for ten minutes ago is not helpful, so these
#: expire rather than queue up.
REQUEST_TTL_SECONDS = 60.0

WRITE = "write"
OVERRIDE = "override"
RELEASE = "release"
#: Read-only: ask the station what it will and will not let us write. It goes
#: through this channel rather than opening a second connection from the web
#: process, for the same reason the writes do.
PROBE = "probe"
ACTIONS = frozenset({WRITE, OVERRIDE, RELEASE, PROBE})


@dataclass
class Request:
    id: str
    action: str
    path: str
    value: Optional[str] = None
    duration: Optional[str] = None
    actor: str = ""
    dry_run: bool = False
    ts: float = field(default_factory=time.time)

    @classmethod
    def from_dict(cls, data: dict) -> "Request":
        return cls(
            id=str(data.get("id", "")),
            action=str(data.get("action", "")),
            path=str(data.get("path", "")),
            value=data.get("value"),
            duration=data.get("duration"),
            actor=str(data.get("actor", "")),
            dry_run=bool(data.get("dry_run", False)),
            ts=float(data.get("ts", 0.0)),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "action": self.action,
            "path": self.path,
            "value": self.value,
            "duration": self.duration,
            "actor": self.actor,
            "dry_run": self.dry_run,
            "ts": self.ts,
        }

    @property
    def age(self) -> float:
        return time.time() - self.ts


def _atomic_write(path: Path, payload: dict) -> None:
    """Write via a temporary file so a reader never sees half a request."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(path)


# ── The asking side (web) ────────────────────────────────────────────────────

def submit(
    action: str,
    path: str,
    *,
    value: Optional[str] = None,
    duration: Optional[str] = None,
    actor: str = "",
    dry_run: bool = False,
) -> str:
    """Queue one write, override or release. Returns its id."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    request = Request(
        id=uuid.uuid4().hex, action=action, path=path,
        value=None if value is None else str(value),
        duration=duration, actor=actor, dry_run=dry_run,
    )
    _atomic_write(QUEUE_DIR / f"{request.id}.request", request.to_dict())
    logger.info(
        "Queued %s for %s%s", action, path, " (dry run)" if dry_run else "")
    return request.id


def result_of(request_id: str) -> Optional[dict]:
    """The result of a request, or None while it is still in flight."""
    try:
        return json.loads(
            (QUEUE_DIR / f"{request_id}.result").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def collect(request_id: str, timeout: float = 5.0, interval: float = 0.05) -> Optional[dict]:
    """Wait for a result, then take it away. None if it did not arrive.

    None does NOT mean the write failed — it means this process does not know
    whether it happened, which is a different thing and must be reported as
    such. The loop may be mid-cycle, or down.
    """
    deadline = time.time() + timeout
    while True:
        result = result_of(request_id)
        if result is not None:
            try:
                (QUEUE_DIR / f"{request_id}.result").unlink()
            except OSError:
                pass
            return result
        if time.time() >= deadline:
            logger.warning(
                "No result for request %s after %.1fs", request_id, timeout)
            return None
        time.sleep(interval)


# ── The executing side (the poll loop) ───────────────────────────────────────

def take_all(limit: int = 50) -> list[Request]:
    """Consume every pending request, oldest first.

    Each is deleted before it is returned, so a crash mid-write loses the
    request rather than repeating it. Requests older than REQUEST_TTL_SECONDS
    are dropped without executing: a setpoint somebody asked for ten minutes
    ago is not worth applying now.
    """
    try:
        files = list(QUEUE_DIR.glob("*.request"))
    except OSError:
        return []

    # Read first, then order by when each was ASKED FOR, then take. An
    # earlier version sorted the filenames, which are uuid4 hex and therefore
    # sort at random — so two writes queued to one point could be applied in
    # the wrong order, and the last value to arrive would not be the one that
    # stuck. Ordering by `ts` is the whole reason the field is in the file.
    pending: list[tuple[Path, dict]] = []
    for path in files:
        try:
            pending.append((path, json.loads(path.read_text(encoding="utf-8"))))
        except (OSError, ValueError) as err:
            logger.warning("Dropping unreadable request %s: %s", path.name, err)
            _unlink(path)
    pending.sort(key=lambda item: (item[1].get("ts") or 0.0, item[0].name))

    taken: list[Request] = []
    for path, data in pending[:limit]:
        _unlink(path)
        request = Request.from_dict(data)
        if not request.id or request.action not in ACTIONS or not request.path:
            logger.warning("Dropping malformed request %s", path.name)
            continue
        if request.age > REQUEST_TTL_SECONDS:
            logger.warning(
                "Dropping %s for %s: asked for %.0fs ago",
                request.action, request.path, request.age,
            )
            complete(request.id, {
                "outcome": "expired",
                "message": f"not applied: the request sat for {request.age:.0f}s",
            })
            continue
        taken.append(request)
    return taken


def complete(request_id: str, result: dict) -> None:
    """Publish the result of a request for whoever asked."""
    payload = dict(result)
    payload.setdefault("ts", time.time())
    try:
        _atomic_write(QUEUE_DIR / f"{request_id}.result", payload)
    except OSError as err:
        logger.error("Could not publish the result of %s: %s", request_id, err)


def purge_stale(now: Optional[float] = None) -> int:
    """Drop results nobody collected. Returns how many went."""
    now = time.time() if now is None else now
    removed = 0
    try:
        files = list(QUEUE_DIR.glob("*.result"))
    except OSError:
        return 0
    for path in files:
        try:
            if now - path.stat().st_mtime > RESULT_TTL_SECONDS:
                _unlink(path)
                removed += 1
        except OSError:
            continue
    return removed


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError as err:
        logger.warning("Could not remove %s: %s", path.name, err)


# ── What is currently held ───────────────────────────────────────────────────
# So a card never shows a setpoint as normal while Home Assistant is holding
# it, and so a commissioning visit can ask "what are we holding right now"
# and get an answer.

def load_held() -> dict:
    try:
        data = json.loads(HELD_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_held(held: dict) -> None:
    import writer  # local: writer must not import this module

    try:
        writer.atomic_write_json(str(HELD_FILE), held)
    except OSError as err:
        logger.error("Could not record what is held: %s", err)


def record_held(
    path: str, level: Optional[int], expires_at: Optional[float] = None
) -> None:
    held = load_held()
    held[path] = {"level": level, "since": time.time(), "expires_at": expires_at}
    save_held(held)


def clear_held(path: str) -> None:
    held = load_held()
    if held.pop(path, None) is not None:
        save_held(held)


def expire_held(now: Optional[float] = None) -> list[str]:
    """Forget holds whose override duration has lapsed.

    Niagara releases them itself — that is the point of writing with a
    duration — so this only keeps our record honest. It is not the thing that
    releases anything, and must never be relied on as if it were.
    """
    now = time.time() if now is None else now
    held = load_held()
    gone = [
        path for path, entry in held.items()
        if entry.get("expires_at") and entry["expires_at"] <= now
    ]
    if gone:
        for path in gone:
            held.pop(path, None)
        save_held(held)
    return gone
