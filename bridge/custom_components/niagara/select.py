"""Select platform for Niagara BMS — a writable enum point.

An enum point is where the station's own vocabulary has to survive the trip.
Niagara writes an enum by tag, not by ordinal, and the tags come from the
point's `BEnumRange` — "Occupied", "Unoccupied", "Standby" for an occupancy
command, or a site's own spelling of them. So the options are the station's
tags verbatim: translating them to something tidier here would mean writing
back a word the station has never heard of.

A point whose range came back empty gets no entity at all. A select with no
options is an entity that can only fail, and the add-on's write path would
refuse the write anyway — an enum value outside the point's range is one of
the things `writer.encode` rejects before anything leaves the bridge.
"""

from __future__ import annotations

import logging
import re

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .control import NiagaraControlEntity
from .coordinator import NiagaraCoordinator, NiagaraPoint

_LOGGER = logging.getLogger(__name__)

_ICONS = [
    (re.compile(r"occup", re.I), "mdi:account-clock"),
    (re.compile(r"mode", re.I), "mdi:cog"),
    (re.compile(r"speed", re.I), "mdi:fan"),
    (re.compile(r"season", re.I), "mdi:sun-snowflake"),
    (re.compile(r"state|status", re.I), "mdi:format-list-bulleted"),
]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: NiagaraCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[NiagaraSelect] = []
    for point in coordinator.points.values():
        if not point.allow_write or point.point_type != "enum":
            continue
        if not point.enum_range:
            # Named in the log rather than dropped silently: a writable enum
            # with no range is a discovery problem on a point somebody went
            # to the trouble of exporting and allowing.
            _LOGGER.warning(
                "Niagara point %s is a writable enum but reported no range, "
                "so no select entity was created for it", point.path,
            )
            continue
        entities.append(NiagaraSelect(coordinator, point))
    async_add_entities(entities)


class NiagaraSelect(NiagaraControlEntity, SelectEntity):
    """A writable enum point."""

    def __init__(
        self, coordinator: NiagaraCoordinator, point: NiagaraPoint,
    ) -> None:
        super().__init__(coordinator, point)
        self._attr_options = list(point.enum_range)
        label = f"{point.name} {point.path}"
        for pattern, icon in _ICONS:
            if pattern.search(label):
                self._attr_icon = icon
                break

    @property
    def current_option(self) -> str | None:
        optimistic = self.optimistic
        if optimistic is not None:
            return str(optimistic)
        raw = self._live_value
        if raw is None:
            return None
        value = str(raw).strip()
        # Home Assistant blanks a state outside `options` by itself, so this
        # is not what stops a bad state reaching it. It is here so
        # `current_option` agrees with the state Home Assistant will show:
        # without it, a card reading the property directly would display a
        # tag the entity reports as unknown.
        if value not in self._attr_options:
            return None
        return value

    async def async_select_option(self, option: str) -> None:
        await self.async_send(option)
