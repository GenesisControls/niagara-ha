"""Base for the entities that write to a Niagara point.

Everything read-only hangs off `NiagaraEntity`. A control adds three things
on top, and they are the same three for a number, a switch and a select, so
they live here rather than three times over:

* **It exists only when writing it was allowed.** `writable` says the station
  would accept a write; `allow_write` says this bridge will send one. A knob
  that nobody enabled is worse than no knob, so the platforms filter on
  `allow_write` and this class assumes it.

* **It is enabled in the registry by default**, unlike every read entity.
  There are thousands of readings on a station and a handful of points
  somebody deliberately exported and allowed — hiding those by default would
  mean the write path looked broken after it was set up correctly.

* **It tells the truth about what happened.** A write to a point the station
  is driving from a higher priority is *accepted and correctly does nothing*
  (`not_in_effect`). That is the ordinary case by design, so it must not look
  like a failure — but the slider must not sit at the new value either,
  because the output never moved.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .coordinator import NiagaraCoordinator, NiagaraPoint
from .entity import NiagaraEntity

_LOGGER = logging.getLogger(__name__)

#: How long a control may show the value it just wrote before falling back to
#: what the station reports. The coordinator asks for a refresh after every
#: write, but that request is debounced and the poll interval is typically 30
#: seconds, so without this the control snaps back to the old reading for a
#: moment and looks like it lost the write. Bounded because the alternative —
#: holding the optimistic value until something contradicts it — would show a
#: value the building never reached if the write silently stopped working.
OPTIMISTIC_SECONDS = 45.0

_TRUE_TEXT = frozenset({
    "true", "1", "on", "yes", "active", "running", "run", "occupied", "enabled",
})
_FALSE_TEXT = frozenset({
    "false", "0", "off", "no", "inactive", "stopped", "stop", "unoccupied",
    "disabled",
})


def truthy(value: Any) -> bool | None:
    """Read a Niagara boolean, or None when the text is not one.

    Stations spell a boolean several ways depending on the point's trueText
    and falseText facets, and a point whose text is neither must not quietly
    read as off — a switch showing "off" for a value it failed to understand
    is indistinguishable from a real off.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE_TEXT:
        return True
    if text in _FALSE_TEXT:
        return False
    return None


class NiagaraControlEntity(NiagaraEntity):
    """A Niagara point Home Assistant is allowed to write."""

    # See the module docstring: a control is a deliberate, hand-picked point.
    _attr_entity_registry_enabled_default = True

    def __init__(
        self, coordinator: NiagaraCoordinator, point: NiagaraPoint,
    ) -> None:
        super().__init__(coordinator, point)
        self._optimistic: tuple[Any, float] | None = None

    # -- What the station currently reports ---------------------------------

    @property
    def _live_value(self) -> str | None:
        point = self._current_point
        return None if point is None else point.value

    # -- Optimistic state ---------------------------------------------------

    @property
    def optimistic(self) -> Any | None:
        """The value just written, while it is still worth showing."""
        if self._optimistic is None:
            return None
        value, written_at = self._optimistic
        if time.monotonic() - written_at > OPTIMISTIC_SECONDS:
            self._optimistic = None
            return None
        return value

    def _forget_optimistic_if_confirmed(self) -> None:
        """Drop the optimistic value once the station agrees with it.

        Subclasses compare in their own terms — a number within its step, a
        boolean by truthiness — so the comparison is theirs to make.
        """
        if self._optimistic is None:
            return
        if self._station_agrees(self._optimistic[0], self._live_value):
            self._optimistic = None

    def _station_agrees(self, written: Any, reported: Any) -> bool:
        return str(written).strip().lower() == str(reported).strip().lower()

    def _handle_coordinator_update(self) -> None:
        self._forget_optimistic_if_confirmed()
        super()._handle_coordinator_update()

    # -- Writing ------------------------------------------------------------

    async def async_send(
        self, value: Any, *, duration: str | None = None,
    ) -> dict:
        """Write a value and record it only if it reached the output.

        Raises `HomeAssistantError` through the coordinator when the write was
        refused, failed, or could not be confirmed — Home Assistant shows
        those to whoever moved the control, which is the point.
        """
        result = await self.coordinator.async_write(
            self._point.path, value,
            duration=duration,
            actor=self.entity_id or self._point.path,
        )
        outcome = result.get("outcome")
        if outcome == "applied":
            self._optimistic = (value, time.monotonic())
        else:
            # `not_in_effect`: accepted, and the station is driving the point
            # from a higher priority, so the output did not move. Showing the
            # written value would claim otherwise.
            self._optimistic = None
        self.async_write_ha_state()
        return result

    async def async_release(self) -> dict:
        """Give the point's priority input back to the station."""
        self._optimistic = None
        result = await self.coordinator.async_release(
            self._point.path, actor=self.entity_id or self._point.path,
        )
        self.async_write_ha_state()
        return result

    # -- What a person needs to see about a control --------------------------

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The read attributes, plus what is true of a control.

        `niagara_held` is the one that matters on a dashboard: a setpoint
        Home Assistant is holding must not look identical to one the station
        is running, or nobody can tell why the schedule stopped mattering.
        """
        attrs = dict(super().extra_state_attributes or {})
        if self._point.write_level is not None:
            attrs["niagara_write_level"] = self._point.write_level
        held = self.coordinator.held.get(self._point.path)
        attrs["niagara_held"] = held is not None
        if held:
            for key in ("value", "level", "at", "expires", "actor"):
                if held.get(key) is not None:
                    attrs[f"niagara_held_{key}"] = held[key]
        return attrs
