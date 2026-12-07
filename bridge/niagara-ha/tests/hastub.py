"""Just enough of Home Assistant to import the integration and test it.

Why this exists. The integration's entity logic is the part that moves a
building, so it is the last thing that should go untested — but Home
Assistant itself requires Python 3.13 and this environment is 3.12, so
`pytest-homeassistant-custom-component` cannot be installed here. Pinning an
old Home Assistant instead would test against an API the integration does not
target, which is worse than not testing.

So the framework is stubbed and *our* decisions are tested: the bounds a
setpoint offers, whether a boolean reads as off or as unknown, which station
tag an HVAC mode writes, whether the value just written is shown when the
station said it did not take effect. None of that is Home Assistant's
behaviour; all of it is ours, and all of it is wrong in a way that matters.

What this does NOT test, and what therefore still has to be checked against a
real Home Assistant: that the base classes are subclassed the way HA expects,
that the platforms are discovered, that a device class is one HA accepts for
that domain. Those are contract questions, and a stub that answers them is
only restating the assumption.

`install()` must be called before importing anything from
`custom_components.niagara`.
"""

from __future__ import annotations

import enum
import sys
import types
from typing import Any


def _module(name: str) -> types.ModuleType:
    """Create (or fetch) a module and register it, parents included."""
    if name in sys.modules:
        return sys.modules[name]
    mod = types.ModuleType(name)
    # Every stub is a package: `homeassistant.helpers` has to accept
    # `homeassistant.helpers.event` being imported after it, and a plain
    # module raises "is not a package" when something does.
    mod.__path__ = []
    sys.modules[name] = mod
    if "." in name:
        parent_name, _, child = name.rpartition(".")
        parent = _module(parent_name)
        setattr(parent, child, mod)
    return mod


class _StrEnum(str, enum.Enum):
    def __str__(self) -> str:
        return str(self.value)


class HomeAssistantError(Exception):
    """Stand-in for HA's own error; the integration raises this on refusal."""


class ConfigEntryNotReady(HomeAssistantError):
    pass


class _Entity:
    """The bits of HA's Entity that the integration's code actually touches.

    `entity_id` is None until HA assigns one, which is why the integration
    falls back to the point path when naming the actor on a write — a write
    made during setup would otherwise be audited as coming from "None".
    """

    entity_id: str | None = None
    _attr_name: Any = None
    _attr_unique_id: str | None = None
    _attr_device_info: Any = None
    _attr_icon: str | None = None
    _attr_device_class: Any = None
    _attr_entity_registry_enabled_default = True
    _attr_has_entity_name = False

    def __init__(self, *args, **kwargs) -> None:
        #: Every async_write_ha_state() the entity made, counted. A write
        #: that moves a building and never tells HA looks like it failed.
        self.state_writes = 0

    def async_write_ha_state(self) -> None:
        self.state_writes += 1

    @property
    def name(self):
        return self._attr_name

    @property
    def unique_id(self):
        return self._attr_unique_id


class _Subscriptable:
    """Accepts `Class[T]`, which the real generics do."""

    def __class_getitem__(cls, item):
        return cls


class _DataUpdateCoordinator(_Subscriptable):
    def __init__(self, *args, **kwargs) -> None:
        self.data: Any = {}
        self.last_update_success = True
        #: Every async_request_refresh() asked for. The write path has to ask
        #: for one after a write, or a dashboard shows the old value until the
        #: next poll and the write looks lost.
        self.refreshes = 0

    async def async_request_refresh(self) -> None:
        self.refreshes += 1

    async def async_config_entry_first_refresh(self) -> None:
        pass


class _CoordinatorEntity(_Entity, _Subscriptable):
    def __init__(self, coordinator, context: Any = None) -> None:
        super().__init__()
        self.coordinator = coordinator

    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


def install() -> None:
    """Register the stub modules. Safe to call more than once."""
    if getattr(sys.modules.get("homeassistant"), "_niagara_stub", False):
        return

    ha = _module("homeassistant")
    ha._niagara_stub = True

    exc = _module("homeassistant.exceptions")
    exc.HomeAssistantError = HomeAssistantError
    exc.ConfigEntryNotReady = ConfigEntryNotReady

    core = _module("homeassistant.core")
    core.HomeAssistant = type("HomeAssistant", (), {})
    core.ServiceCall = type("ServiceCall", (), {})
    core.ServiceResponse = dict
    core.SupportsResponse = _StrEnum(
        "SupportsResponse", {"ONLY": "only", "OPTIONAL": "optional"},
    )
    core.callback = lambda func: func

    const = _module("homeassistant.const")
    const.Platform = _StrEnum("Platform", {
        "SENSOR": "sensor", "BINARY_SENSOR": "binary_sensor",
        "CLIMATE": "climate", "FAN": "fan", "EVENT": "event",
        "NUMBER": "number", "SWITCH": "switch", "SELECT": "select",
    })
    const.UnitOfTemperature = _StrEnum(
        "UnitOfTemperature", {"CELSIUS": "°C", "FAHRENHEIT": "°F"},
    )
    const.EntityCategory = _StrEnum(
        "EntityCategory", {"CONFIG": "config", "DIAGNOSTIC": "diagnostic"},
    )

    entries = _module("homeassistant.config_entries")
    entries.ConfigEntry = type("ConfigEntry", (), {})
    entries.ConfigFlow = type("ConfigFlow", (), {})
    entries.OptionsFlow = type("OptionsFlow", (), {})

    helpers = _module("homeassistant.helpers")
    _module("homeassistant.helpers.entity_platform").AddEntitiesCallback = Any
    _module("homeassistant.helpers.entity").Entity = _Entity

    registry = _module("homeassistant.helpers.device_registry")
    registry.DeviceInfo = dict
    registry.async_get = lambda hass: None

    for name, cls in (
        ("area_registry", "AreaRegistry"),
        ("entity_registry", "EntityRegistry"),
    ):
        mod = _module(f"homeassistant.helpers.{name}")
        mod.async_get = lambda hass: None
        # Named in type hints, so the class has to exist even though no test
        # here uses a registry.
        setattr(mod, cls, type(cls, (), {}))
    registry.DeviceRegistry = type("DeviceRegistry", (), {})

    cv = _module("homeassistant.helpers.config_validation")
    cv.ensure_list = lambda value: value if isinstance(value, list) else [value]
    cv.entity_id = str
    cv.string = str

    session = _module("homeassistant.helpers.aiohttp_client")
    session.async_get_clientsession = lambda hass: None

    # Timers. Returning a no-op canceller rather than None, so anything that
    # stores the handle and calls it on unload does not fail on a stub.
    event_helper = _module("homeassistant.helpers.event")
    event_helper.async_call_later = lambda *a, **k: (lambda: None)
    event_helper.async_track_time_interval = lambda *a, **k: (lambda: None)
    event_helper.async_track_point_in_utc_time = lambda *a, **k: (lambda: None)

    issue = _module("homeassistant.helpers.issue_registry")
    issue.async_create_issue = lambda *a, **k: None
    issue.async_delete_issue = lambda *a, **k: None
    issue.IssueSeverity = _StrEnum(
        "IssueSeverity", {"ERROR": "error", "WARNING": "warning"},
    )

    restore = _module("homeassistant.helpers.restore_state")
    restore.RestoreEntity = _Entity

    coord = _module("homeassistant.helpers.update_coordinator")
    coord.CoordinatorEntity = _CoordinatorEntity
    coord.DataUpdateCoordinator = _DataUpdateCoordinator
    coord.UpdateFailed = type("UpdateFailed", (HomeAssistantError,), {})

    util = _module("homeassistant.util")
    dt = _module("homeassistant.util.dt")
    dt.utcnow = None
    dt.parse_datetime = lambda value: None
    dt.as_utc = lambda value: value
    util.dt = dt

    # -- Platform base classes ---------------------------------------------

    number = _module("homeassistant.components.number")
    number.NumberEntity = type("NumberEntity", (_Entity,), {
        "_attr_native_min_value": 0.0,
        "_attr_native_max_value": 100.0,
        "_attr_native_step": 1.0,
        "_attr_native_unit_of_measurement": None,
        "_attr_mode": None,
    })
    number.NumberMode = _StrEnum("NumberMode", {"BOX": "box", "SLIDER": "slider"})
    number.NumberDeviceClass = _StrEnum("NumberDeviceClass", {
        "TEMPERATURE": "temperature", "PRESSURE": "pressure", "POWER": "power",
        "HUMIDITY": "humidity",
    })

    switch = _module("homeassistant.components.switch")
    switch.SwitchEntity = type("SwitchEntity", (_Entity,), {})
    switch.SwitchDeviceClass = _StrEnum(
        "SwitchDeviceClass", {"OUTLET": "outlet", "SWITCH": "switch"},
    )

    select = _module("homeassistant.components.select")
    select.SelectEntity = type("SelectEntity", (_Entity,), {"_attr_options": []})

    climate = _module("homeassistant.components.climate")
    climate.ClimateEntity = type("ClimateEntity", (_Entity,), {
        "_attr_temperature_unit": None,
        "_attr_supported_features": 0,
        "_attr_hvac_modes": [],
        "_attr_min_temp": 7,
        "_attr_max_temp": 35,
        "_attr_target_temperature_step": None,
    })

    class ClimateEntityFeature(enum.IntFlag):
        TARGET_TEMPERATURE = 1
        TURN_ON = 2
        TURN_OFF = 4
        FAN_MODE = 8
    climate.ClimateEntityFeature = ClimateEntityFeature
    climate.HVACMode = _StrEnum("HVACMode", {
        "OFF": "off", "HEAT": "heat", "COOL": "cool", "DRY": "dry",
        "FAN_ONLY": "fan_only", "AUTO": "auto", "HEAT_COOL": "heat_cool",
    })
    climate.HVACAction = _StrEnum("HVACAction", {
        "OFF": "off", "IDLE": "idle", "HEATING": "heating",
        "COOLING": "cooling", "DRYING": "drying", "FAN": "fan",
    })

    fan = _module("homeassistant.components.fan")
    fan.FanEntity = type("FanEntity", (_Entity,), {"_attr_supported_features": 0})

    class FanEntityFeature(enum.IntFlag):
        SET_SPEED = 1
        TURN_ON = 2
        TURN_OFF = 4
    fan.FanEntityFeature = FanEntityFeature

    sensor = _module("homeassistant.components.sensor")
    sensor.SensorEntity = type("SensorEntity", (_Entity,), {
        "_attr_native_unit_of_measurement": None,
        "_attr_state_class": None,
        "_attr_suggested_display_precision": None,
    })
    sensor.RestoreSensor = type("RestoreSensor", (sensor.SensorEntity,), {})
    sensor.SensorDeviceClass = _StrEnum("SensorDeviceClass", {
        "TEMPERATURE": "temperature", "HUMIDITY": "humidity", "CO2": "carbon_dioxide",
        "PRESSURE": "pressure", "POWER": "power", "ENERGY": "energy",
        "VOLTAGE": "voltage", "CURRENT": "current", "FREQUENCY": "frequency",
        "WATER": "water", "GAS": "gas", "BATTERY": "battery",
        "VOLUME": "volume", "APPARENT_POWER": "apparent_power",
        "DURATION": "duration", "TIMESTAMP": "timestamp", "ENUM": "enum",
    })
    sensor.SensorStateClass = _StrEnum("SensorStateClass", {
        "MEASUREMENT": "measurement", "TOTAL": "total",
        "TOTAL_INCREASING": "total_increasing",
    })

    binary = _module("homeassistant.components.binary_sensor")
    binary.BinarySensorEntity = type("BinarySensorEntity", (_Entity,), {})
    binary.BinarySensorDeviceClass = _StrEnum("BinarySensorDeviceClass", {
        "PROBLEM": "problem", "RUNNING": "running", "OPENING": "opening",
        "OCCUPANCY": "occupancy", "MOTION": "motion", "CONNECTIVITY": "connectivity",
    })

    event = _module("homeassistant.components.event")
    event.EventEntity = type("EventEntity", (_Entity,), {"_attr_event_types": []})
    event.EventDeviceClass = _StrEnum("EventDeviceClass", {"BUTTON": "button"})


def mount_integration() -> None:
    """Make `custom_components.niagara` importable without running its setup.

    The package's own `__init__.py` imports every corner of the integration —
    auto-repair timers, the statistics recorder, the config flow — which would
    mean stubbing all of Home Assistant to test one entity. So a package is
    synthesised whose `__path__` points at the real directory: relative
    imports inside the platform modules resolve normally, and `__init__.py`
    is never executed.
    """
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[2] / "custom_components"
    if "custom_components.niagara" in sys.modules:
        return
    parent = types.ModuleType("custom_components")
    parent.__path__ = [str(root)]
    sys.modules["custom_components"] = parent
    pkg = types.ModuleType("custom_components.niagara")
    pkg.__path__ = [str(root / "niagara")]
    sys.modules["custom_components.niagara"] = pkg
    parent.niagara = pkg
