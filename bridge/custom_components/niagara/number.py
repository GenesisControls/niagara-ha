"""Number platform for Niagara BMS — a writable numeric or integer point.

This is the entity a setpoint becomes, so the bounds matter more than
anything else here. Home Assistant's own default for a number is 0–100,
which is wrong for every temperature setpoint in a building and dangerous
for a few of them: a chilled water setpoint offered a range of 0–100 invites
somebody to ask a loop that tops out at 12 for 80.

So the range comes from the station's own facets where it has them, and where
it has none the entity presents a typed box rather than a slider — a slider
track is a claim about the span, and we have none to make.
"""

from __future__ import annotations

import logging

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .control import NiagaraControlEntity
from .coordinator import NiagaraCoordinator, NiagaraPoint
from .sensor import UNIT_MAP

_LOGGER = logging.getLogger(__name__)

# Only the classes a BMS setpoint actually is. Deliberately short: a device
# class HA does not expect for a number raises on setup, and a wrong one is
# worse than none — it converts units behind your back.
_DEVICE_CLASS_BY_UNIT = {
    "°C": NumberDeviceClass.TEMPERATURE,
    "°F": NumberDeviceClass.TEMPERATURE,
    "kPa": NumberDeviceClass.PRESSURE,
    "Pa": NumberDeviceClass.PRESSURE,
    "psi": NumberDeviceClass.PRESSURE,
    "bar": NumberDeviceClass.PRESSURE,
    "mbar": NumberDeviceClass.PRESSURE,
    "kW": NumberDeviceClass.POWER,
    "W": NumberDeviceClass.POWER,
}

# The box bounds used when the station reports no range at all. They are not
# a guess at the point's engineering range — nothing here knows it — only a
# limit on a typo. Wide enough for any plant value in any unit, narrow enough
# that a stray keypress cannot send 1e9 to a building.
FALLBACK_MIN = -100000.0
FALLBACK_MAX = 100000.0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: NiagaraCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        NiagaraNumber(coordinator, point)
        for point in coordinator.points.values()
        if point.allow_write and point.point_type in ("numeric", "integer")
    )


class NiagaraNumber(NiagaraControlEntity, NumberEntity):
    """A writable numeric point."""

    def __init__(
        self, coordinator: NiagaraCoordinator, point: NiagaraPoint,
    ) -> None:
        super().__init__(coordinator, point)

        unit = UNIT_MAP.get(point.unit or "", point.unit or None)
        self._attr_native_unit_of_measurement = unit
        if unit in _DEVICE_CLASS_BY_UNIT:
            self._attr_device_class = _DEVICE_CLASS_BY_UNIT[unit]

        low, high = point.minimum, point.maximum
        # A range needs both ends and has to be the right way round. A station
        # with min 50 and max 10 on one point should not break that point's
        # entity, let alone the platform.
        bounded = low is not None and high is not None and low < high
        if bounded:
            self._attr_native_min_value = float(low)
            self._attr_native_max_value = float(high)
            self._attr_mode = NumberMode.SLIDER
        else:
            self._attr_native_min_value = FALLBACK_MIN
            self._attr_native_max_value = FALLBACK_MAX
            # See the module docstring: no range, no slider.
            self._attr_mode = NumberMode.BOX

        self._attr_native_step = self._step_for(point)
        self._bounded = bounded

    @staticmethod
    def _step_for(point: NiagaraPoint) -> float:
        """How finely the control may be moved.

        From the point's own precision facet, so a setpoint displayed to one
        decimal in Workbench is adjustable to one decimal here. An integer
        point steps by one whatever its precision says.
        """
        if point.point_type == "integer":
            return 1.0
        precision = point.precision
        if precision is None:
            return 0.1
        if precision <= 0:
            return 1.0
        return float(10 ** -min(precision, 4))

    @property
    def native_value(self) -> float | None:
        optimistic = self.optimistic
        if optimistic is not None:
            return float(optimistic)
        raw = self._live_value
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            # A numeric point reporting text is a point whose status is bad;
            # `available` already covers the usual cases, and None is honest
            # for the rest.
            return None

    def _station_agrees(self, written, reported) -> bool:
        """Whether the station has caught up with the value just written.

        Compared within the step rather than exactly: a station that rounds
        21.5 to 21.5 echoes "21.5", but one holding a float32 may echo
        21.499999, and an exact comparison would keep the optimistic value
        alive for its full window on every write.
        """
        try:
            return abs(float(written) - float(reported)) < (
                self._attr_native_step or 0.1
            ) / 2
        except (TypeError, ValueError):
            return False

    async def async_set_native_value(self, value: float) -> None:
        await self.async_send(value)

    @property
    def extra_state_attributes(self) -> dict | None:
        attrs = dict(super().extra_state_attributes or {})
        if not self._bounded:
            # Said out loud, because the box bounds look like a range and are
            # not one. Somebody wiring up a dashboard should know the station
            # never told us what this point accepts.
            attrs["niagara_range"] = "not reported by the station"
        return attrs
