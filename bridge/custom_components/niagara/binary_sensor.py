"""Binary sensor platform for Niagara BMS."""

import logging
import re

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .alarm_state import alarm_attributes
from .const import DOMAIN
from .coordinator import NiagaraCoordinator, NiagaraPoint
from .entity import NiagaraDeviceEntity, NiagaraEntity, NiagaraStationEntity

_LOGGER = logging.getLogger(__name__)

# Short tokens are anchored: "run" previously matched any word containing
# those letters, so unrelated points were classed as running equipment.
NAME_PATTERNS_BINARY = [
    (re.compile(r"alarm|fault|trip|alert|emergency|smoke|\bfire\b", re.I), BinarySensorDeviceClass.PROBLEM),
    (re.compile(r"\bfan\b|motor|pump|compressor|\brun", re.I), BinarySensorDeviceClass.RUNNING),
    (re.compile(r"door|window|damper|valve", re.I), BinarySensorDeviceClass.OPENING),
    (re.compile(r"occup", re.I), BinarySensorDeviceClass.OCCUPANCY),
    (re.compile(r"motion|\bpir\b", re.I), BinarySensorDeviceClass.MOTION),
]

# Templates name classes as plain strings; map them to the enums once.
_DEVICE_CLASS_BY_NAME = {cls.value: cls for cls in BinarySensorDeviceClass}

# Niagara reports booleans in several shapes depending on the driver.
TRUE_VALUES = frozenset({"true", "1", "on", "active", "enabled", "yes", "open"})
FALSE_VALUES = frozenset({"false", "0", "off", "inactive", "disabled", "no", "closed"})

ICON_PATTERNS = [
    (re.compile(r"fan|vfd", re.I), "mdi:fan"),
    (re.compile(r"pump", re.I), "mdi:pump"),
    (re.compile(r"valve|vlv", re.I), "mdi:pipe-valve"),
    (re.compile(r"damper|dpr|dmpr", re.I), "mdi:valve"),
    (re.compile(r"alarm|fault", re.I), "mdi:alarm-light"),
]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: NiagaraCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[BinarySensorEntity] = []
    for point in coordinator.points.values():
        if point.point_type == "boolean":
            entities.append(NiagaraBinarySensor(coordinator, point))

    if coordinator.alarms_supported:
        for device in coordinator.devices().values():
            entities.append(NiagaraDeviceAlarm(coordinator, device))

    # One per writable point, plus one for the station. See NiagaraPointHeld.
    for point in coordinator.points.values():
        if point.allow_write:
            entities.append(NiagaraPointHeld(coordinator, point))
    if coordinator.any_writable:
        entities.append(NiagaraAnythingHeld(coordinator))

    async_add_entities(entities)


class NiagaraPointHeld(NiagaraEntity, BinarySensorEntity):
    """Whether Home Assistant is holding this point at its priority level.

    This is the entity that keeps the write path honest. A setpoint Home
    Assistant is holding reads exactly like one the station is running — same
    number, same status — so without this nobody can tell why a schedule
    stopped mattering. The upstream project refused two-way control for
    precisely that reason, and this is half the answer to it. (The other half
    is the priority level: below the station's own logic, a forgotten hold
    cannot stop the building.)

    On by default, unlike every other per-point entity: a point somebody
    deliberately allowed is one whose holds they want to see.
    """

    _attr_entity_registry_enabled_default = True
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_icon = "mdi:hand-back-right"

    def __init__(
        self, coordinator: NiagaraCoordinator, point: NiagaraPoint,
    ) -> None:
        super().__init__(coordinator, point)
        # Its own unique id, so it cannot collide with the point's reading.
        self._attr_unique_id = f"{self._attr_unique_id}_held"
        self._attr_name = f"{self._attr_name} held"

    @property
    def available(self) -> bool:
        """Available whenever the add-on is answering.

        Deliberately not the base class's rule. Whether a point is held is a
        fact about the bridge, not a reading from the station — and a point
        whose own value has gone stale or faulted is exactly when knowing it
        is still held matters most.
        """
        return self.coordinator.last_update_success

    @property
    def is_on(self) -> bool:
        return self._point.path in self.coordinator.held

    @property
    def extra_state_attributes(self) -> dict | None:
        attrs: dict = {"niagara_path": self._point.path}
        if self._point.write_level is not None:
            attrs["niagara_write_level"] = self._point.write_level
        held = self.coordinator.held.get(self._point.path)
        if held:
            for key in ("value", "level", "at", "expires", "actor"):
                if held.get(key) is not None:
                    attrs[key] = held[key]
        return attrs


class NiagaraAnythingHeld(NiagaraStationEntity, BinarySensorEntity):
    """Whether the bridge is holding anything on this station at all.

    One entity to put on a dashboard or an alert, so "is Home Assistant
    driving any of this building right now" does not require knowing which
    points to look at. The list is in the attributes.
    """

    KEY = "anything_held"
    _attr_name = "Points held from Home Assistant"
    _attr_icon = "mdi:hand-back-right"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.held)

    @property
    def extra_state_attributes(self) -> dict:
        held = self.coordinator.held
        return {
            "count": len(held),
            # Capped, because an attribute is written into the state machine
            # on every change and a station with hundreds of holds would put
            # a large payload through the recorder on each one.
            "paths": sorted(held)[:50],
        }


class NiagaraDeviceAlarm(NiagaraDeviceEntity, BinarySensorEntity):
    """Whether the station's alarm console holds an alarm for this device.

    Distinct from the per-point `problem` sensors, which come from a point
    whose *name* matched `*alarm*`. This one comes from the alarm console:
    it knows the alarm's priority, when it started and whether anyone has
    acknowledged it, and it finds alarms on points nobody thought to enable.
    """

    DOMAIN_KEY = "device_alarm"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_name = "Station alarm"
    _attr_entity_registry_enabled_default = True

    @property
    def _records(self) -> list[dict]:
        return self.coordinator.alarms_by_group().get(self._group, [])

    @property
    def is_on(self) -> bool:
        return bool(self._records)

    @property
    def available(self) -> bool:
        """Tracks the console, not the device's own points.

        A device whose points have all faulted may well be exactly the one
        the station is alarming about, so this must not go unavailable with
        them — that would hide the alarm at the moment it matters.
        """
        return self.coordinator.last_update_success

    @property
    def extra_state_attributes(self) -> dict:
        attrs = {"niagara_group": self._group}
        attrs.update(alarm_attributes(self._records))
        return attrs


class NiagaraBinarySensor(NiagaraEntity, BinarySensorEntity):
    """Binary sensor from a Niagara BMS point."""

    def __init__(self, coordinator: NiagaraCoordinator, point: NiagaraPoint) -> None:
        super().__init__(coordinator, point)
        self._warned_unparseable = False

        if point.slot_device_class:
            declared = _DEVICE_CLASS_BY_NAME.get(point.slot_device_class.lower())
            if declared is not None:
                self._attr_device_class = declared
                return

        for pattern, dc in NAME_PATTERNS_BINARY:
            if pattern.search(point.name):
                self._attr_device_class = dc
                break

        if not hasattr(self, "_attr_device_class") or self._attr_device_class is None:
            for pattern, icon in ICON_PATTERNS:
                if pattern.search(point.name):
                    self._attr_icon = icon
                    break

    @property
    def is_on(self) -> bool | None:
        """Return None rather than False for a value we cannot interpret.

        Previously anything outside the true-list read as False, so an
        unrecognised state reported a confidently wrong "off" — bad for an
        alarm or a running status.
        """
        point = self._current_point
        if point is None or point.value is None:
            return None

        value = str(point.value).strip().lower()
        if value in TRUE_VALUES:
            return True
        if value in FALSE_VALUES:
            return False

        if not self._warned_unparseable:
            self._warned_unparseable = True
            _LOGGER.warning(
                "%s reported %r, which is not a recognised boolean",
                point.path, point.value,
            )
        return None
