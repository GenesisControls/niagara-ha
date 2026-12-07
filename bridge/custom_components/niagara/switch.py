"""Switch platform for Niagara BMS — a writable boolean point.

The commands worth having: enable a loop, start a pump, force occupancy. A
boolean is the one point type where the control and the reading can disagree
for an honest reason — an output commanded on whose status reads off is a
plant problem, not an integration problem — so this entity shows what the
station reports, not what was last asked for.
"""

from __future__ import annotations

import logging
import re

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .control import NiagaraControlEntity, truthy
from .coordinator import NiagaraCoordinator, NiagaraPoint

_LOGGER = logging.getLogger(__name__)

# A switch is an outlet or a switch to Home Assistant, and neither describes a
# damper. Only name it an outlet when the point really is one; everything else
# stays classless and takes an icon instead, which is what reads correctly on
# a dashboard.
_OUTLET_RE = re.compile(r"receptacle|outlet|socket|plug", re.I)

_ICONS = [
    (re.compile(r"pump", re.I), "mdi:pump"),
    (re.compile(r"fan|vfd", re.I), "mdi:fan"),
    (re.compile(r"valve|vlv", re.I), "mdi:pipe-valve"),
    (re.compile(r"damper|dpr|dmpr", re.I), "mdi:valve"),
    (re.compile(r"light|lt\b|lighting", re.I), "mdi:lightbulb"),
    (re.compile(r"heat", re.I), "mdi:fire"),
    (re.compile(r"cool|chill", re.I), "mdi:snowflake"),
    (re.compile(r"occup", re.I), "mdi:account-check"),
    (re.compile(r"enable|\ben\b", re.I), "mdi:toggle-switch"),
]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: NiagaraCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        NiagaraSwitch(coordinator, point)
        for point in coordinator.points.values()
        if point.allow_write and point.point_type == "boolean"
    )


class NiagaraSwitch(NiagaraControlEntity, SwitchEntity):
    """A writable boolean point."""

    def __init__(
        self, coordinator: NiagaraCoordinator, point: NiagaraPoint,
    ) -> None:
        super().__init__(coordinator, point)
        label = f"{point.name} {point.path}"
        if _OUTLET_RE.search(label):
            self._attr_device_class = SwitchDeviceClass.OUTLET
        else:
            for pattern, icon in _ICONS:
                if pattern.search(label):
                    self._attr_icon = icon
                    break

    @property
    def is_on(self) -> bool | None:
        optimistic = self.optimistic
        if optimistic is not None:
            return bool(optimistic)
        # None rather than False when the text is not a boolean we recognise:
        # a switch showing "off" for a value it failed to read is
        # indistinguishable from a real off.
        return truthy(self._live_value)

    def _station_agrees(self, written, reported) -> bool:
        read = truthy(reported)
        return read is not None and read is bool(written)

    async def async_turn_on(self, **kwargs) -> None:
        await self.async_send(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.async_send(False)
