"""Climate platform for Niagara BMS.

A published FCU is already described by its template — room temperature,
setpoint, mode, fan and start/stop all identified by slot — so it can be a
real `climate` entity instead of a handful of unrelated sensors. That gets
the native thermostat card, `current_temperature` in automations and voice
assistant exposure without anyone having to know what a Niagara point is.

The setters write, through the add-on's write path, for a slot whose point
somebody has allowed. The features are declared whether or not the write is
allowed: without TARGET_TEMPERATURE, Home Assistant strips the setpoint out
of the state entirely and the card shows a bare number, which defeats the
purpose. A slot that was never allowed raises on being set, and says which
point to allow — not "the bridge is read-only", which was true before the
write path existed and would now send somebody looking in the wrong place.
"""

import logging

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import NiagaraCoordinator, NiagaraDevice, decode_niagara_name
from .entity import NiagaraDeviceEntity

_LOGGER = logging.getLogger(__name__)

# Templates whose devices become a climate entity, and the slot each role
# reads from. A template absent here keeps its plain sensors.
CLIMATE_TEMPLATES: dict[str, dict[str, str]] = {
    "fcu": {
        "current_temperature": "room_temperature",
        "target_temperature": "setpoint",
        "mode": "mode",
        "running": "fan_status",
        "power": "command",
    },
    "ahu": {
        "current_temperature": "supply_air_temp",
        "running": "supply_fan_status",
    },
}

# Niagara enum labels vary by controller, so match on a substring rather
# than equality. Order matters: "FAN" would otherwise claim "FAN_ONLY".
MODE_WORDS: tuple[tuple[str, HVACMode], ...] = (
    ("HEAT", HVACMode.HEAT),
    ("COOL", HVACMode.COOL),
    ("DEHUM", HVACMode.DRY),
    ("DRY", HVACMode.DRY),
    ("VENT", HVACMode.FAN_ONLY),
    ("FAN", HVACMode.FAN_ONLY),
    ("AUTO", HVACMode.AUTO),
    ("OFF", HVACMode.OFF),
)

ACTION_BY_MODE: dict[HVACMode, HVACAction] = {
    HVACMode.HEAT: HVACAction.HEATING,
    HVACMode.COOL: HVACAction.COOLING,
    HVACMode.DRY: HVACAction.DRYING,
    HVACMode.FAN_ONLY: HVACAction.FAN,
}

def not_allowed(what: str, point) -> str:
    """Why a setter will not write, and what to do about it.

    Three different situations read identically from a dashboard — the
    template has no such slot, the station never exported the point for
    writing, or the point is exported but nobody allowed it here — and each
    is fixed somewhere else. So each gets its own sentence.
    """
    if point is None:
        return (
            f"This device has no {what} point, so there is nothing to write. "
            "Bind one on the device's template in the add-on."
        )
    if not point.writable:
        return (
            f"{point.path} is not writable by the station. Add an oBIX export "
            "descriptor for it in Workbench, on a priority level below the "
            "station's own logic."
        )
    return (
        f"Writing {point.path} has not been allowed. Turn on allow_write for "
        "it in the add-on, then try again."
    )


def hvac_mode_from_text(text: str | None) -> HVACMode | None:
    """Map a Niagara mode label onto an HVAC mode."""
    if not text:
        return None
    upper = decode_niagara_name(text).upper()
    for word, mode in MODE_WORDS:
        if word in upper:
            return mode
    return None


def resolve_hvac_mode(
    mode_text: str | None, powered: bool | None, running: bool | None,
) -> HVACMode | None:
    """The mode a unit is in, with a stopped unit reported as off.

    A stopped FCU still reports HEATING on its mode point — that is the mode
    it would run in, not what it is doing — so the start/stop point has to
    win, or every idle unit in the building reads as heating.
    """
    if powered is False:
        return HVACMode.OFF
    mode = hvac_mode_from_text(mode_text)
    if mode is not None:
        return mode
    if powered is True or running is True:
        return HVACMode.AUTO
    if running is False:
        return HVACMode.OFF
    return None


def resolve_hvac_action(
    mode: HVACMode | None, powered: bool | None, running: bool | None,
) -> HVACAction | None:
    """What the unit is doing now, as distinct from the mode it is in."""
    if powered is False:
        return HVACAction.OFF
    if running is False:
        return HVACAction.IDLE
    if mode == HVACMode.OFF:
        return HVACAction.OFF
    if running is None and powered is None:
        return None
    return ACTION_BY_MODE.get(mode, HVACAction.IDLE)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: NiagaraCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[ClimateEntity] = []
    for device in coordinator.devices().values():
        roles = CLIMATE_TEMPLATES.get(device.device_type)
        if roles is None:
            continue
        # Without a temperature there is nothing a thermostat card can show,
        # and the entity would read as permanently unknown.
        if roles["current_temperature"] not in device.slots:
            continue
        entities.append(NiagaraClimate(coordinator, device, roles))
    if entities:
        _LOGGER.info("Creating %d climate entities", len(entities))
    async_add_entities(entities)


class NiagaraClimate(NiagaraDeviceEntity, ClimateEntity):
    """A published HVAC device as a climate entity."""

    DOMAIN_KEY = "climate"
    _attr_name = None  # The device name is the entity name.
    _attr_entity_registry_enabled_default = True

    def __init__(
        self,
        coordinator: NiagaraCoordinator,
        device: NiagaraDevice,
        roles: dict[str, str],
    ) -> None:
        super().__init__(coordinator, device)
        self._roles = roles

        current = device.slots[roles["current_temperature"]]
        self._attr_temperature_unit = (
            UnitOfTemperature.FAHRENHEIT if (current.unit or "").endswith("F")
            else UnitOfTemperature.CELSIUS
        )

        features = ClimateEntityFeature(0)
        if self._role_slot("target_temperature"):
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        if self._role_slot("power"):
            features |= ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
        self._attr_supported_features = features

        self._attr_hvac_modes = self._discover_modes()

        setpoint = self._role_slot("target_temperature")
        if setpoint is not None:
            # The point's own range where the station reports one, because
            # these bounds are now what somebody can drag a thermostat card
            # to. The 5-40 fallback matches the range the fcu template
            # declares for the slot, and is only reached for a point whose
            # facets carry no range at all.
            low, high = setpoint.minimum, setpoint.maximum
            if low is not None and high is not None and low < high:
                self._attr_min_temp = low
                self._attr_max_temp = high
            else:
                self._attr_min_temp = 5
                self._attr_max_temp = 40
            precision = setpoint.precision
            self._attr_target_temperature_step = (
                float(10 ** -min(precision, 4)) if precision and precision > 0
                else 1.0 if precision == 0
                else 0.5
            )

    def _role_slot(self, role: str):
        """The point filling a role, by template slot — regardless of health."""
        key = self._roles.get(role)
        return self._device.slots.get(key) if key else None

    def _discover_modes(self) -> list[HVACMode]:
        """The modes this unit can report.

        Taken from the mode point's own enum range where the station
        publishes one, so the card offers exactly the unit's real modes
        rather than a guess. OFF is always included when the unit has a
        start/stop point, because that is a state it genuinely reaches.
        """
        modes: list[HVACMode] = []
        mode_point = self._role_slot("mode")
        if mode_point is not None:
            for label in mode_point.enum_range:
                mapped = hvac_mode_from_text(label)
                if mapped and mapped not in modes:
                    modes.append(mapped)
        if not modes and mode_point is not None:
            modes = [HVACMode.HEAT, HVACMode.COOL, HVACMode.FAN_ONLY]
        if self._role_slot("power") is not None and HVACMode.OFF not in modes:
            modes.insert(0, HVACMode.OFF)
        # A unit with neither a mode nor a start/stop point still has to
        # offer something; it reports whether it is running.
        return modes or [HVACMode.OFF, HVACMode.AUTO]

    @property
    def _is_powered(self) -> bool | None:
        key = self._roles.get("power")
        return self._boolean(key) if key else None

    @property
    def _is_running(self) -> bool | None:
        key = self._roles.get("running")
        return self._boolean(key) if key else None

    @property
    def current_temperature(self) -> float | None:
        return self._number(self._roles["current_temperature"])

    @property
    def target_temperature(self) -> float | None:
        key = self._roles.get("target_temperature")
        return self._number(key) if key else None

    @property
    def hvac_mode(self) -> HVACMode | None:
        key = self._roles.get("mode")
        return resolve_hvac_mode(
            self._text(key) if key else None, self._is_powered, self._is_running,
        )

    @property
    def hvac_action(self) -> HVACAction | None:
        return resolve_hvac_action(
            self.hvac_mode, self._is_powered, self._is_running,
        )

    # -- Writes ----------------------------------------------------------
    # Each setter writes the one point that role reads from, through the
    # add-on's write path — so the same rails apply here as to a number
    # entity: the reserved priority level, the refusal of levels 1 and 2, the
    # audit record, and the read-back that says whether the output moved.

    def _writable_point(self, role: str):
        """The point a role writes to, or a refusal explaining why not."""
        point = self._role_slot(role)
        if point is None or not point.allow_write:
            raise HomeAssistantError(not_allowed(role.replace("_", " "), point))
        return point

    async def _write(self, role: str, value) -> None:
        point = self._writable_point(role)
        await self.coordinator.async_write(
            point.path, value, actor=self.entity_id or point.path,
        )
        self.async_write_ha_state()

    def _station_tag_for(self, mode: HVACMode) -> str | None:
        """The station's own label for an HVAC mode.

        Niagara writes an enum by tag, and the tags are the station's, so the
        mapping is inverted through the point's published range rather than
        guessed. That way this can only ever write a word the station already
        uses — "HEATING", "Heat", "HEAT_ONLY", whatever this controller says.
        """
        point = self._role_slot("mode")
        if point is None:
            return None
        for label in point.enum_range:
            if hvac_mode_from_text(label) == mode:
                return label
        return None

    async def async_set_temperature(self, **kwargs) -> None:
        temperature = kwargs.get("temperature")
        if temperature is None:
            raise HomeAssistantError("No temperature given")
        await self._write("target_temperature", temperature)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
            return

        tag = self._station_tag_for(hvac_mode)
        if tag is None:
            raise HomeAssistantError(
                f"This unit's mode point does not offer {hvac_mode}. It "
                f"publishes: {', '.join(self._role_slot('mode').enum_range)}"
                if self._role_slot("mode") is not None
                else "This device has no mode point to write."
            )
        await self._write("mode", tag)

        # A stopped unit asked for a mode is being asked to run in it. The
        # mode goes first so the unit never starts in the mode it was last
        # left in, and the start is skipped when it is already running —
        # writing a point that is already at the value still records a write
        # against the building, and there is no reason to.
        if self._role_slot("power") is not None and self._is_powered is False:
            await self._write("power", True)

    async def async_turn_on(self) -> None:
        await self._write("power", True)

    async def async_turn_off(self) -> None:
        """Stop the unit.

        By the start/stop point where there is one, because that is what
        `resolve_hvac_mode` reads to decide the unit is off — writing an OFF
        mode tag instead would leave the entity reporting whatever the
        start/stop point still says. A unit with no start/stop point falls
        back to the mode tag, if its range has one.
        """
        if self._role_slot("power") is not None:
            await self._write("power", False)
            return
        tag = self._station_tag_for(HVACMode.OFF)
        if tag is None:
            raise HomeAssistantError(
                not_allowed("start/stop", self._role_slot("power"))
            )
        await self._write("mode", tag)
