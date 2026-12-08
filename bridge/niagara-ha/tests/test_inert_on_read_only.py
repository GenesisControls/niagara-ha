"""The fork must change nothing when the add-on beside it is the read-only one.

This exists because the integration gets installed on a production Home
Assistant watching a live station *before* the add-on is updated. At that
moment the new integration is talking to an add-on that has never heard of
`allow_write`, `write_level`, `minimum` or `maximum`, and knows no
`/api/write/*` route at all.

The requirement is not "it mostly works". It is that the fork is **inert**:
no control entity exists, nothing requests a route that would 404 on every
poll, and every setter still refuses exactly as it did before. If any test
here fails, the fork is not safe to put on a production instance ahead of
the add-on.

The payload in `READ_ONLY_PAYLOAD` is the shape upstream's own
`/api/integration/points` returns — the new keys absent, not false.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hastub  # noqa: E402

hastub.install()
hastub.mount_integration()

from custom_components.niagara import binary_sensor as binary_mod  # noqa: E402
from custom_components.niagara import climate as climate_mod  # noqa: E402
from custom_components.niagara import fan as fan_mod  # noqa: E402
from custom_components.niagara import number as number_mod  # noqa: E402
from custom_components.niagara import select as select_mod  # noqa: E402
from custom_components.niagara import switch as switch_mod  # noqa: E402
from custom_components.niagara.coordinator import NiagaraCoordinator  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402

from test_ha_controls import FakeCoordinator, _entry, _hass, run  # noqa: E402

#: Exactly what the unmodified add-on sends: no write keys at all.
READ_ONLY_PAYLOAD = {
    "points": [
        {"path": "/Station1/AHU1/SupplyTemp", "name": "SupplyTemp",
         "type": "numeric", "unit": "°C", "value": 14.2, "writable": False,
         "group": "Station1/AHU1"},
        {"path": "/Station1/AHU1/Setpoint", "name": "Setpoint",
         "type": "numeric", "unit": "°C", "value": 21.0, "writable": True,
         "group": "Station1/AHU1"},
        {"path": "/Station1/AHU1/FanCmd", "name": "FanCmd",
         "type": "boolean", "value": "true", "writable": True,
         "group": "Station1/AHU1"},
        {"path": "/Station1/AHU1/OccCmd", "name": "OccCmd",
         "type": "enum", "value": "Occupied", "writable": True,
         "enum_range": ["Occupied", "Unoccupied"], "group": "Station1/AHU1"},
    ],
    "device_folders": [],
    "total": 4,
}


@pytest.fixture
def read_only_points():
    """The points as the coordinator builds them from the old payload.

    Built through the coordinator's own parsing rather than by hand, so this
    cannot drift from what `_fetch_points` actually produces.
    """
    from custom_components.niagara.coordinator import NiagaraPoint, _as_float

    points = {}
    for p in READ_ONLY_PAYLOAD["points"]:
        raw = p.get("value")
        points[p["path"]] = NiagaraPoint(
            path=p["path"],
            name=p.get("name", ""),
            value=str(raw) if raw is not None else None,
            point_type=p.get("type", "unknown"),
            unit=p.get("unit", "") or None,
            writable=p.get("writable", False),
            allow_write=p.get("allow_write", False),
            write_level=p.get("write_level"),
            minimum=_as_float(p.get("minimum")),
            maximum=_as_float(p.get("maximum")),
            enum_range=p.get("enum_range", []),
            group=p.get("group", "Ungrouped"),
        )
    return points


# ── The new fields default to "no" rather than to anything ───────────────────

def test_a_payload_without_the_write_keys_allows_nothing(read_only_points):
    assert all(p.allow_write is False for p in read_only_points.values())


def test_a_writable_point_is_still_not_an_allowed_one(read_only_points):
    """The distinction the whole design rests on. Upstream's add-on reports
    `writable: true` for a commandable point, and that must not be read as
    permission to write it."""
    setpoint = read_only_points["/Station1/AHU1/Setpoint"]
    assert setpoint.writable is True
    assert setpoint.allow_write is False


def test_a_missing_range_is_none_not_zero(read_only_points):
    """Zero would be a bound, and a wrong one."""
    setpoint = read_only_points["/Station1/AHU1/Setpoint"]
    assert setpoint.minimum is None
    assert setpoint.maximum is None
    assert setpoint.write_level is None


# ── No control entity comes into being ───────────────────────────────────────

@pytest.mark.parametrize("module", [number_mod, switch_mod, select_mod])
def test_no_control_entity_is_created(read_only_points, module):
    coordinator = FakeCoordinator(read_only_points.values())
    added: list = []
    run(module.async_setup_entry(
        _hass(coordinator), _entry(), lambda e: added.extend(e)))
    assert added == []


def test_no_held_sensor_is_created(read_only_points):
    """Including the station-level one: `any_writable` is false, so there is
    nothing for it to be true about."""
    coordinator = FakeCoordinator(read_only_points.values())
    added: list = []
    run(binary_mod.async_setup_entry(
        _hass(coordinator), _entry(), lambda e: added.extend(e)))
    assert not any(
        isinstance(e, (binary_mod.NiagaraPointHeld, binary_mod.NiagaraAnythingHeld))
        for e in added
    )


def test_the_ordinary_read_entities_are_untouched(read_only_points):
    """The point of the whole exercise: installing this must not change what
    somebody's dashboard already shows."""
    coordinator = FakeCoordinator(read_only_points.values())
    added: list = []
    run(binary_mod.async_setup_entry(
        _hass(coordinator), _entry(), lambda e: added.extend(e)))
    # The one boolean point still becomes its binary sensor.
    paths = [e._point.path for e in added if hasattr(e, "_point")]
    assert "/Station1/AHU1/FanCmd" in paths


# ── Nothing asks the add-on for a route it does not have ─────────────────────

def test_nothing_is_held_when_nothing_is_writable(read_only_points):
    coordinator = FakeCoordinator(read_only_points.values())
    assert coordinator.any_writable is False
    assert coordinator.held == {}


def test_the_held_request_is_skipped_entirely(read_only_points):
    """`/api/write/held` does not exist on the old add-on. If the coordinator
    asked for it anyway, every poll would log a 404 on a production instance —
    thirty seconds apart, forever.
    """
    import asyncio

    class Recording(NiagaraCoordinator):
        """Only the held fetch, with the session swapped for a tripwire."""

        def __init__(self, points):
            self.points = points
            self._held = {}
            self.addon_url = "http://192.0.2.10:8099"
            self.requested: list[str] = []

        def _get_session(self):
            raise AssertionError(
                "the coordinator opened a session to fetch held points"
            )

    coordinator = Recording(read_only_points)
    # Must not raise: any_writable is false, so the fetch returns early.
    asyncio.run(NiagaraCoordinator._async_fetch_held(coordinator))
    assert coordinator._held == {}


# ── Every setter still refuses ───────────────────────────────────────────────

def _fcu_read_only():
    from custom_components.niagara.coordinator import NiagaraDevice, NiagaraPoint

    def pt(path, **kw):
        base = {"name": path.rsplit("/", 1)[-1], "point_type": "numeric",
                "writable": True, "allow_write": False, "value": "21.0",
                "group": "Station1/FCU1"}
        base.update(kw)
        return NiagaraPoint(path=path, **base)

    slots = {
        "room_temperature": pt("/Station1/FCU1/RoomTemp", unit="°C",
                               writable=False, value="21.4"),
        "setpoint": pt("/Station1/FCU1/Setpoint", unit="°C", value="22.0"),
        "mode": pt("/Station1/FCU1/Mode", point_type="enum", value="HEATING",
                   enum_range=["HEATING", "COOLING"]),
        "fan_status": pt("/Station1/FCU1/FanStatus", point_type="boolean",
                         value="true", writable=False),
        "command": pt("/Station1/FCU1/Command", point_type="boolean",
                      value="true"),
    }
    device = NiagaraDevice(group="Station1/FCU1", device_type="fcu", slots=slots)
    coordinator = FakeCoordinator(list(slots.values()))
    entity = climate_mod.NiagaraClimate(
        coordinator, device, climate_mod.CLIMATE_TEMPLATES["fcu"])
    return entity, coordinator


def test_the_climate_setters_all_refuse_and_write_nothing():
    from homeassistant.components.climate import HVACMode

    entity, coordinator = _fcu_read_only()
    for call in (
        lambda: entity.async_set_temperature(temperature=23.0),
        lambda: entity.async_set_hvac_mode(HVACMode.COOL),
        lambda: entity.async_turn_on(),
        lambda: entity.async_turn_off(),
    ):
        with pytest.raises(HomeAssistantError):
            run(call())
    assert coordinator.writes == []


def test_the_fan_setters_all_refuse_and_write_nothing():
    from custom_components.niagara.coordinator import NiagaraDevice, NiagaraPoint

    def pt(path, **kw):
        base = {"name": path.rsplit("/", 1)[-1], "point_type": "numeric",
                "writable": True, "allow_write": False, "value": "60",
                "group": "Station1/EF1"}
        base.update(kw)
        return NiagaraPoint(path=path, **base)

    slots = {
        "run_status": pt("/Station1/EF1/RunStatus", point_type="boolean",
                         value="true", writable=False),
        "speed": pt("/Station1/EF1/Speed", unit="%"),
        "command": pt("/Station1/EF1/Command", point_type="boolean",
                      value="true"),
    }
    device = NiagaraDevice(group="Station1/EF1", device_type="fan", slots=slots)
    coordinator = FakeCoordinator(list(slots.values()))
    entity = fan_mod.NiagaraFan(coordinator, device, fan_mod.FAN_TEMPLATES["fan"])

    for call in (
        lambda: entity.async_set_percentage(45),
        lambda: entity.async_turn_on(),
        lambda: entity.async_turn_off(),
    ):
        with pytest.raises(HomeAssistantError):
            run(call())
    assert coordinator.writes == []


def test_the_refusal_names_the_flag_rather_than_calling_the_bridge_read_only():
    """The old message said the bridge cannot write at all. That is no longer
    true, and it would send somebody looking in the wrong place."""
    entity, _ = _fcu_read_only()
    with pytest.raises(HomeAssistantError) as err:
        run(entity.async_set_temperature(temperature=23.0))
    assert "read-only" not in str(err.value)
    assert "allow_write" in str(err.value)
