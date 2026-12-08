"""The rails every write to a Niagara station passes through.

No HTTP in this module, deliberately. Deciding whether a write is allowed is
the part that can break a building, so it is kept separable from the part that
can fail on the network, and it is tested without a station.

The architecture these rules assume is in ../../docs/DECISION.md
(SUPERSEDED -- the transport is now BACnet; see
../../docs/DECISION-TRANSPORT.md, and ../../docs/WRITE-PATH.md section 0,
because under BACnet the client chooses the priority level): Home
Assistant is given a *reserved* oBIX export input at a priority level BELOW
the station's own logic. Two consequences run through everything here:

  * A write that is accepted and does not take effect is ORDINARY. It means
    the station is driving the point from a higher level, which is the system
    working. It is reported as such and never as a failure.
  * A hold Home Assistant forgets to release cannot stop the building, because
    everything above it still wins. Release still matters; it is no longer the
    only thing standing between a dashboard and a cold building.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)


# ── Priority levels ──────────────────────────────────────────────────────────
# Niagara's priority array is 16 levels, 1 highest. Levels 1 and 2 are the
# life-safety levels: a write at level 1 overrides everything including safety
# interlocks. Nothing from Home Assistant goes there, and that is enforced
# here rather than documented and hoped for.
LIFE_SAFETY_LEVELS = frozenset({1, 2})

#: Where Home Assistant belongs: below anything that runs the building.
#: Not 8 — 8 is the conventional "manual operator" level and is typically
#: where the station's OWN logic sits. An earlier draft of the write rules
#: defaulted to 8, which was wrong in the dangerous direction.
DEFAULT_LEVEL = 14

#: The lowest numbered level Home Assistant may be configured to use. 3 rather
#: than 8 because a site may legitimately want HA above some of its own logic;
#: what it may never do is take a life-safety level.
MIN_CONFIGURABLE_LEVEL = 3
MAX_LEVEL = 16


# ── The pattern backstop ─────────────────────────────────────────────────────
# oBIX reporting a point as writable means "oBIX will accept a write". It does
# not mean "writing this is sensible". On the reference station 132 of the 303
# writable points were resettable meter totals, and writing one corrupts the
# consumption history and the energy dashboard derived from it.
#
# So accumulators are refused by name, whatever any flag says. Anchored to the
# end of the name: a point called `TotalFlowSetpoint` is a setpoint and must
# stay writable, while `TodaysTotal` must not.
_BLOCKED_SUFFIXES = (
    "total", "totals", "totalised", "totalized",
    "today", "todaystotal", "yesterday",
    "thisweek", "lastweek", "thismonth", "lastmonth",
    "thisyear", "lastyear", "thisday",
    "consumption", "accumulator", "accumulated",
    "runhours", "runtime", "ontime", "hoursrun", "kwh",
)
_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def _normalised_tail(name: str) -> str:
    """The point's name reduced to lowercase alphanumerics, for suffix tests."""
    return _SPLIT_RE.sub("", (name or "").lower())


def is_accumulator(name: str) -> bool:
    """Does this point's name mark it as a meter total or a runtime counter?

    Matched on the end of the name so that a setpoint which merely mentions a
    total stays writable. `TodaysTotal`, `Todays_Total` and `ThisMonth` are
    refused; `TotalFlowSetpoint` is not.
    """
    tail = _normalised_tail(name)
    return any(tail.endswith(suffix) for suffix in _BLOCKED_SUFFIXES)


# ── Types ────────────────────────────────────────────────────────────────────
#: Point types a write can be encoded for. `string` is deliberately absent:
#: see refuse_reason.
_TAG_FOR_TYPE = {
    "numeric": "real",
    "integer": "int",
    "boolean": "bool",
    "enum": "enum",
}

_TRUE = frozenset({"true", "on", "1", "yes", "active"})
_FALSE = frozenset({"false", "off", "0", "no", "inactive"})


class WriteRefused(Exception):
    """A write was refused before anything left the bridge.

    Raised for every rail in this module. It is not a transport error and must
    never be retried: the answer will be the same.
    """


@dataclass(frozen=True)
class Encoded:
    """An oBIX value element, ready to be the body of a write."""

    tag: str
    val: str

    def to_xml(self) -> str:
        # The element name IS the type, and it has to match the point or
        # Niagara rejects the write. Inferring it from the Python value is how
        # a setpoint gets written as a string, so the caller passes the point
        # and the type comes from the point.
        return f'<{self.tag} val="{_xml_attr(self.val)}"/>'


def _xml_attr(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# ── The rails ────────────────────────────────────────────────────────────────

def check_level(level: int) -> int:
    """Refuse a priority level Home Assistant must not write at."""
    try:
        level = int(level)
    except (TypeError, ValueError):
        raise WriteRefused(f"priority level {level!r} is not a number")
    if not 1 <= level <= MAX_LEVEL:
        raise WriteRefused(f"priority level {level} is outside 1-{MAX_LEVEL}")
    if level in LIFE_SAFETY_LEVELS:
        raise WriteRefused(
            f"priority level {level} is a life-safety level and is never "
            "written from Home Assistant"
        )
    if level < MIN_CONFIGURABLE_LEVEL:
        raise WriteRefused(f"priority level {level} is below the configurable minimum")
    return level


def refuse_reason(point, allow_write: bool) -> Optional[str]:
    """Why this point may not be written, or None if it may.

    Separate from check_point so the UI and the writability probe can show the
    reason without catching an exception for every read-only point in a
    station of twenty thousand.
    """
    if not getattr(point, "writable", False):
        return (
            "not writable: the point is a read-only type, or no oBIX export "
            "descriptor reserves an input on it, or the oBIX user has no write "
            "permission on its category"
        )
    if not allow_write:
        # Independent of Expose on purpose. Exposing a point says "I want to
        # see this"; writing it is a different decision and gets its own
        # switch, off by default.
        return "writing not allowed: turn on Allow writing for this point first"
    point_type = getattr(point, "point_type", "unknown")
    if point_type == "string":
        # Every writable string on the reference station was metadata - 170 of
        # them, `Name` and `UnitServes`. They report writable because they are
        # ordinary properties, not because anyone wants a dashboard renaming
        # plant. Refused outright rather than flagged; if a real use appears,
        # this is one line.
        return "string points are not written from Home Assistant"
    if point_type not in _TAG_FOR_TYPE:
        return f"point type {point_type!r} cannot be written"
    if is_accumulator(getattr(point, "name", "")):
        return (
            "refused by the accumulator backstop: this looks like a meter "
            "total or a runtime counter, and writing it corrupts consumption "
            "history"
        )
    return None


def check_point(point, allow_write: bool) -> None:
    reason = refuse_reason(point, allow_write)
    if reason:
        raise WriteRefused(reason)


def encode(point, value) -> Encoded:
    """Encode a value as the oBIX element this point's type requires."""
    point_type = getattr(point, "point_type", "unknown")
    tag = _TAG_FOR_TYPE.get(point_type)
    if tag is None:
        raise WriteRefused(f"point type {point_type!r} cannot be written")

    if point_type == "boolean":
        text = str(value).strip().lower()
        if text in _TRUE:
            return Encoded(tag, "true")
        if text in _FALSE:
            return Encoded(tag, "false")
        raise WriteRefused(f"{value!r} is not a boolean")

    if point_type == "enum":
        text = str(value).strip()
        allowed = list(getattr(point, "enum_range", None) or [])
        if allowed and text not in allowed:
            raise WriteRefused(
                f"{text!r} is not one of this point's values ({', '.join(allowed)})"
            )
        return Encoded(tag, text)

    if point_type == "integer":
        try:
            return Encoded(tag, str(int(str(value).strip())))
        except (TypeError, ValueError):
            raise WriteRefused(f"{value!r} is not an integer")

    # numeric
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        raise WriteRefused(f"{value!r} is not a number")
    precision = getattr(point, "precision", None)
    if precision is not None:
        number = round(number, precision)
    # Keep an integral value integral in the XML rather than sending 21.0 for
    # 21: some stations echo the literal back into a display string.
    text = str(int(number)) if number == int(number) else repr(number)
    return Encoded(tag, text)


def plan(point, value, level: int, allow_write: bool) -> tuple[Encoded, int]:
    """Every rail at once. Raises WriteRefused, or returns what to send."""
    level = check_level(level)
    check_point(point, allow_write)
    return encode(point, value), level


# ── Confirming a write ───────────────────────────────────────────────────────

APPLIED = "applied"
#: Accepted by the station and not visible at the output. By design this is
#: the normal case when the station is driving the point from above.
NOT_IN_EFFECT = "not_in_effect"
UNKNOWN = "unknown"


def classify_readback(intended: Encoded, observed: Optional[str]) -> str:
    """Compare a read-back against what was written.

    oBIX accepting a write does not mean the point took it, so the caller
    re-reads. A difference is not automatically an error: see the module
    docstring.
    """
    if observed is None:
        return UNKNOWN
    if intended.tag == "real":
        try:
            if abs(float(observed) - float(intended.val)) < 1e-6:
                return APPLIED
        except (TypeError, ValueError):
            return UNKNOWN
        return NOT_IN_EFFECT
    if intended.tag == "bool":
        return APPLIED if str(observed).strip().lower() == intended.val else NOT_IN_EFFECT
    return APPLIED if str(observed).strip() == intended.val else NOT_IN_EFFECT


def readback_message(outcome: str, level: int) -> str:
    if outcome == APPLIED:
        return f"applied at priority {level}"
    if outcome == NOT_IN_EFFECT:
        return (
            f"accepted at priority {level} but not in effect - the station is "
            "driving this point from a higher level"
        )
    return f"written at priority {level}; could not read the point back to confirm"


# ── The audit log ────────────────────────────────────────────────────────────

class WriteAudit:
    """Append-only record of every write the bridge sends, or refuses to.

    A building that moves unexpectedly needs to be able to answer "did we do
    that". One JSON object per line so it survives a truncated write and can
    be read with anything.
    """

    def __init__(self, path: str, max_bytes: int = 4 * 1024 * 1024):
        self._path = path
        self._max_bytes = max_bytes

    @property
    def path(self) -> str:
        return self._path

    def record(
        self,
        *,
        point_path: str,
        name: str = "",
        action: str = "write",
        old: Optional[str] = None,
        new: Optional[str] = None,
        level: Optional[int] = None,
        duration: Optional[str] = None,
        outcome: str = "",
        detail: str = "",
        actor: str = "",
        dry_run: bool = False,
    ) -> None:
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "action": action,
            "path": point_path,
            "name": name,
            "old": old,
            "new": new,
            "level": level,
            "duration": duration,
            "outcome": outcome,
            "detail": detail,
            "actor": actor,
            "dry_run": dry_run,
        }
        line = json.dumps({k: v for k, v in entry.items() if v not in (None, "")})
        try:
            self._rotate_if_needed()
            directory = os.path.dirname(self._path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self._path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as e:
            # Never let the audit log stop a release. Losing a line is bad;
            # refusing to release a held point because a disk is full is worse.
            logger.error("Could not write the audit log: %s", e)
        logger.info("[write-audit] %s", line)

    def _rotate_if_needed(self) -> None:
        try:
            if os.path.getsize(self._path) < self._max_bytes:
                return
        except OSError:
            return
        try:
            os.replace(self._path, self._path + ".1")
        except OSError as e:
            logger.error("Could not rotate the audit log: %s", e)

    def tail(self, limit: int = 100) -> list[dict]:
        """The most recent entries, newest first. For the UI and diagnostics."""
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                lines = handle.readlines()[-limit:]
        except OSError:
            return []
        out = []
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out


def atomic_write_json(path: str, payload) -> None:
    """Write JSON so a reader never sees half a file.

    Used for the held-points file the integration polls; a torn read there
    would make a held point look released.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=directory, delete=False, suffix=".tmp",
    )
    try:
        with handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
    except BaseException:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
        raise
