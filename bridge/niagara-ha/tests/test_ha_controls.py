"""Tests for the Home Assistant entities that write to a station.

These cover our decisions, not Home Assistant's — see `hastub.py` for why the
framework is stubbed and what that leaves unverified. The decisions tested
here are the ones that would move a building to the wrong value, or show a
value the building never reached:

* the bounds a setpoint offers somebody dragging a thermostat card
* whether a boolean that cannot be read says "off" or says nothing
* which of the station's own enum tags an HVAC mode writes
* whether the value just written is shown after the station said the write
  did not take effect
* that releasing a point is never blocked by the same gate as writing one
"""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hastub  # noqa: E402

hastub.install()
hastub.mount_integration()

from custom_components.niagara import climate as climate_mod  # noqa: E402
from custom_components.niagara import control as control_mod  # noqa: E402
from custom_components.niagara import fan as fan_mod  # noqa: E402
from custom_components.niagara import number as number_mod  # noqa: E402
from custom_components.niagara import select as select_mod  # noqa: E402
from custom_components.niagara import switch as switch_mod  # noqa: E402
from custom_components.niagara.coordinator import (  # noqa: E402
    NiagaraDevice,
    NiagaraPoint,
)
from homeassistant.components.climate import HVACMode  # noqa: E402
from homeassistant.components.number import NumberMode  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402


# ── Fakes ────────────────────────────────────────────────────────────────────

class FakeCoordinator:
    """A coordinator that records writes instead of making them.

    The write methods raise what the real ones raise — `HomeAssistantError`
    for a refusal — so an entity's error handling is tested against the same
    exception type Home Assistant would show somebody.
    """

    host = "192.0.2.10"
    device_name = "Station1"
    device_name_depth = 1
    stale_after = 300.0
    # The alarm console is a separate capability and no test here needs it;
    # off, so a platform that checks it builds the point entities only.
    alarms_supported = False

    def __init__(self, points=(), held=None, outcome="applied"):
        self.points = {p.path: p for p in points}
        self.data = dict(self.points)
        self.last_update_success = True
        self._held = dict(held or {})
        self.outcome = outcome
        self.writes: list[dict] = []
        self.releases: list[str] = []
        self.refreshes = 0
        self.raises: Exception | None = None

    # -- what the entities read --
    @property
    def held(self):
        return self._held

    @property
    def any_writable(self):
        return any(p.allow_write for p in self.points.values())

    def get_group(self, point):
        return point.group

    def get_area(self, point):
        return None

    def devices(self):
        return {}

    # -- what the entities call --
    async def async_write(self, path, value, *, action="override",
                          duration=None, actor=""):
        if self.raises is not None:
            raise self.raises
        self.writes.append({
            "path": path, "value": value, "action": action,
            "duration": duration, "actor": actor,
        })
        return {"outcome": self.outcome, "message": self.outcome}

    async def async_release(self, path, *, actor=""):
        self.releases.append(path)
        return {"outcome": "released"}

    async def async_request_refresh(self):
        self.refreshes += 1


def point(path="/Station1/AHU1/Setpoint", **kwargs) -> NiagaraPoint:
    defaults = {
        "name": path.rsplit("/", 1)[-1],
        "point_type": "numeric",
        "value": "21.0",
        "writable": True,
        "allow_write": True,
        "write_level": 14,
        "group": "Station1/AHU1",
    }
    defaults.update(kwargs)
    return NiagaraPoint(path=path, **defaults)


def run(coro):
    return asyncio.run(coro)


def make(cls, module, pt, held=None, outcome="applied"):
    """An entity wired to a fake coordinator, plus the coordinator."""
    coordinator = FakeCoordinator([pt], held=held, outcome=outcome)
    entity = cls(coordinator, pt)
    return entity, coordinator


# ── Reading a Niagara boolean ────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "true", "True", "1", "on", "ON", "yes", "active", "running", "run",
    "occupied", "enabled",
])
def test_the_booleans_a_station_spells_as_true(text):
    assert control_mod.truthy(text) is True


@pytest.mark.parametrize("text", [
    "false", "0", "off", "no", "inactive", "stopped", "unoccupied", "disabled",
])
def test_the_booleans_a_station_spells_as_false(text):
    assert control_mod.truthy(text) is False


@pytest.mark.parametrize("text", ["", "Bogus", "fault", "21.5", None, "down"])
def test_a_boolean_we_cannot_read_is_not_quietly_off(text):
    """The one that matters.

    A switch showing "off" for a value it failed to understand is
    indistinguishable from a real off, so an automation would see a pump
    stopped that is in fact running.
    """
    assert control_mod.truthy(text) is None


# ── Number: the bounds a setpoint offers ─────────────────────────────────────

def test_a_reported_range_becomes_a_slider_with_those_bounds():
    entity, _ = make(number_mod.NiagaraNumber, number_mod,
                     point(minimum=16.0, maximum=26.0, unit="°C"))
    assert entity._attr_native_min_value == 16.0
    assert entity._attr_native_max_value == 26.0
    assert entity._attr_mode == NumberMode.SLIDER


def test_no_reported_range_gives_a_box_not_a_slider():
    """A slider track is a claim about the span, and we have none to make."""
    entity, _ = make(number_mod.NiagaraNumber, number_mod, point())
    assert entity._attr_mode == NumberMode.BOX
    assert entity._attr_native_min_value == number_mod.FALLBACK_MIN
    assert entity._attr_native_max_value == number_mod.FALLBACK_MAX


def test_the_fallback_bounds_are_never_home_assistants_own_default():
    """HA's default is 0-100.

    That is wrong for every temperature setpoint in a building, and inviting
    for a chilled water setpoint that tops out at 12.
    """
    assert (number_mod.FALLBACK_MIN, number_mod.FALLBACK_MAX) != (0.0, 100.0)
    assert number_mod.FALLBACK_MIN < 0
    assert number_mod.FALLBACK_MAX > 100


def test_a_backwards_range_is_ignored_rather_than_offered():
    entity, _ = make(number_mod.NiagaraNumber, number_mod,
                     point(minimum=50.0, maximum=10.0))
    assert entity._attr_mode == NumberMode.BOX


def test_a_half_reported_range_is_not_half_applied():
    entity, _ = make(number_mod.NiagaraNumber, number_mod,
                     point(minimum=16.0, maximum=None))
    assert entity._attr_mode == NumberMode.BOX
    assert entity._attr_native_min_value == number_mod.FALLBACK_MIN


@pytest.mark.parametrize("precision,step", [
    (0, 1.0), (1, 0.1), (2, 0.01), (None, 0.1),
])
def test_the_step_comes_from_the_points_precision(precision, step):
    entity, _ = make(number_mod.NiagaraNumber, number_mod,
                     point(precision=precision))
    assert entity._attr_native_step == pytest.approx(step)


def test_an_integer_point_steps_by_one_whatever_its_precision_says():
    entity, _ = make(number_mod.NiagaraNumber, number_mod,
                     point(point_type="integer", precision=2))
    assert entity._attr_native_step == 1.0


def test_a_temperature_unit_gives_the_number_a_device_class():
    entity, _ = make(number_mod.NiagaraNumber, number_mod, point(unit="°C"))
    assert entity._attr_device_class == "temperature"


def test_a_percentage_gets_no_device_class():
    """In a BMS a percentage is a damper or a VFD far more often than it is
    humidity, and a wrong device class converts units behind your back."""
    entity, _ = make(number_mod.NiagaraNumber, number_mod, point(unit="%"))
    assert entity._attr_device_class is None


def test_a_number_reads_the_live_value():
    entity, _ = make(number_mod.NiagaraNumber, number_mod, point(value="21.5"))
    assert entity.native_value == 21.5


def test_a_numeric_point_reporting_text_reads_as_unknown():
    entity, _ = make(number_mod.NiagaraNumber, number_mod, point(value="fault"))
    assert entity.native_value is None


def test_setting_a_number_writes_the_point():
    entity, coordinator = make(number_mod.NiagaraNumber, number_mod, point())
    run(entity.async_set_native_value(22.5))
    assert coordinator.writes == [{
        "path": "/Station1/AHU1/Setpoint", "value": 22.5,
        "action": "override", "duration": None,
        "actor": "/Station1/AHU1/Setpoint",
    }]


def test_a_number_defaults_to_override_not_a_persistent_hold():
    """An override carries a duration Niagara expires by itself, so a hold
    survives Home Assistant being restarted without anything remembering."""
    entity, coordinator = make(number_mod.NiagaraNumber, number_mod, point())
    run(entity.async_set_native_value(22.5))
    assert coordinator.writes[0]["action"] == "override"


def test_an_unbounded_number_says_so_in_its_attributes():
    entity, _ = make(number_mod.NiagaraNumber, number_mod, point())
    assert "niagara_range" in entity.extra_state_attributes

    bounded, _ = make(number_mod.NiagaraNumber, number_mod,
                      point(minimum=0.0, maximum=50.0))
    assert "niagara_range" not in bounded.extra_state_attributes


# ── Optimistic state: only when the output actually moved ────────────────────

def test_an_applied_write_is_shown_at_once():
    """Without this the control snaps back to the old reading until the next
    poll, which looks exactly like the write being lost."""
    entity, _ = make(number_mod.NiagaraNumber, number_mod,
                     point(value="21.0"), outcome="applied")
    run(entity.async_set_native_value(23.0))
    assert entity.native_value == 23.0


def test_a_write_the_station_overrode_is_not_shown_as_if_it_took():
    """`not_in_effect` is the ordinary case by design: Home Assistant writes
    below the station's own logic, so when the station is driving the point it
    wins. The output did not move, so the slider must not say it did."""
    entity, _ = make(number_mod.NiagaraNumber, number_mod,
                     point(value="21.0"), outcome="not_in_effect")
    run(entity.async_set_native_value(23.0))
    assert entity.native_value == 21.0


def test_a_write_the_station_overrode_is_not_an_error():
    entity, _ = make(number_mod.NiagaraNumber, number_mod,
                     point(), outcome="not_in_effect")
    result = run(entity.async_send(23.0))
    assert result["outcome"] == "not_in_effect"


def test_a_refused_write_reaches_whoever_moved_the_control():
    entity, coordinator = make(number_mod.NiagaraNumber, number_mod, point())
    coordinator.raises = HomeAssistantError("Niagara refused the write: nope")
    with pytest.raises(HomeAssistantError):
        run(entity.async_set_native_value(23.0))


def test_the_optimistic_value_expires_rather_than_lingering():
    """Holding it until something contradicts it would show a value the
    building never reached if the write silently stopped working."""
    entity, _ = make(number_mod.NiagaraNumber, number_mod, point(value="21.0"))
    run(entity.async_set_native_value(23.0))
    assert entity.native_value == 23.0

    stale = entity._optimistic[1] - control_mod.OPTIMISTIC_SECONDS - 1
    entity._optimistic = (entity._optimistic[0], stale)
    assert entity.native_value == 21.0


def test_the_optimistic_value_is_dropped_once_the_station_agrees():
    entity, coordinator = make(number_mod.NiagaraNumber, number_mod,
                               point(value="21.0", precision=1))
    run(entity.async_set_native_value(23.0))
    assert entity._optimistic is not None

    coordinator.data["/Station1/AHU1/Setpoint"] = point(value="23.0", precision=1)
    entity._handle_coordinator_update()
    assert entity._optimistic is None


def test_a_station_rounding_the_echo_still_counts_as_agreement():
    """A float32 setpoint echoes 22.499999 for 22.5, and an exact comparison
    would keep the optimistic value alive for its whole window every time."""
    entity, coordinator = make(number_mod.NiagaraNumber, number_mod,
                               point(value="21.0", precision=1))
    run(entity.async_set_native_value(22.5))
    coordinator.data["/Station1/AHU1/Setpoint"] = point(
        value="22.499999", precision=1)
    entity._handle_coordinator_update()
    assert entity._optimistic is None


# ── What a person needs to see about a control ───────────────────────────────

def test_a_held_point_does_not_look_like_an_ordinary_one():
    """Upstream refused two-way control because a point held from Home
    Assistant looks normal in the BMS. This attribute is half the answer."""
    pt = point()
    entity, _ = make(number_mod.NiagaraNumber, number_mod, pt,
                     held={pt.path: {"value": "23.0", "level": 14,
                                     "actor": "number.setpoint"}})
    attrs = entity.extra_state_attributes
    assert attrs["niagara_held"] is True
    assert attrs["niagara_held_level"] == 14
    assert attrs["niagara_write_level"] == 14


def test_an_unheld_point_says_so_rather_than_saying_nothing():
    entity, _ = make(number_mod.NiagaraNumber, number_mod, point())
    assert entity.extra_state_attributes["niagara_held"] is False


def test_a_control_is_enabled_in_the_registry_by_default():
    """Unlike the read entities. A point somebody deliberately exported and
    allowed is one they want to see, and hiding it would make a correctly
    configured write path look broken."""
    entity, _ = make(number_mod.NiagaraNumber, number_mod, point())
    assert entity._attr_entity_registry_enabled_default is True


# ── Switch ───────────────────────────────────────────────────────────────────

def test_a_switch_reads_the_station_not_the_last_command():
    entity, _ = make(switch_mod.NiagaraSwitch, switch_mod,
                     point(point_type="boolean", value="false"))
    assert entity.is_on is False


def test_a_switch_whose_value_is_unreadable_is_unknown_not_off():
    entity, _ = make(switch_mod.NiagaraSwitch, switch_mod,
                     point(point_type="boolean", value="???"))
    assert entity.is_on is None


def test_turning_a_switch_on_and_off_writes_booleans():
    entity, coordinator = make(switch_mod.NiagaraSwitch, switch_mod,
                               point(point_type="boolean", value="false"))
    run(entity.async_turn_on())
    run(entity.async_turn_off())
    assert [w["value"] for w in coordinator.writes] == [True, False]


def test_a_receptacle_is_an_outlet_and_a_damper_is_not():
    outlet, _ = make(switch_mod.NiagaraSwitch, switch_mod,
                     point("/Station1/L1/Receptacle", point_type="boolean"))
    assert outlet._attr_device_class == "outlet"

    damper, _ = make(switch_mod.NiagaraSwitch, switch_mod,
                     point("/Station1/AHU1/DamperCmd", point_type="boolean"))
    assert damper._attr_device_class is None
    assert damper._attr_icon == "mdi:valve"


# ── Select ───────────────────────────────────────────────────────────────────

def _enum_point(**kwargs):
    defaults = {"point_type": "enum", "value": "Occupied",
                "enum_range": ["Occupied", "Unoccupied", "Standby"]}
    defaults.update(kwargs)
    return point("/Station1/AHU1/OccCmd", **defaults)


def test_a_select_offers_the_stations_own_tags_verbatim():
    """Niagara writes an enum by tag, so a tidier label here would mean
    writing back a word the station has never heard of."""
    entity, _ = make(select_mod.NiagaraSelect, select_mod, _enum_point())
    assert entity._attr_options == ["Occupied", "Unoccupied", "Standby"]


def test_a_select_writes_the_tag_it_was_given():
    entity, coordinator = make(select_mod.NiagaraSelect, select_mod, _enum_point())
    run(entity.async_select_option("Standby"))
    assert coordinator.writes[0]["value"] == "Standby"


def test_a_value_outside_the_range_reads_as_unknown():
    """HA logs an error for a state outside `options`, on every poll."""
    entity, _ = make(select_mod.NiagaraSelect, select_mod,
                     _enum_point(value="Warmup"))
    assert entity.current_option is None


def test_a_writable_enum_with_no_range_gets_no_entity():
    pt = _enum_point(enum_range=[])
    coordinator = FakeCoordinator([pt])
    added: list = []
    run(select_mod.async_setup_entry(
        _hass(coordinator), _entry(), lambda e: added.extend(e)))
    assert added == []


def test_a_writable_enum_with_a_range_does_get_one():
    pt = _enum_point()
    coordinator = FakeCoordinator([pt])
    added: list = []
    run(select_mod.async_setup_entry(
        _hass(coordinator), _entry(), lambda e: added.extend(e)))
    assert len(added) == 1


# ── Which points become controls at all ──────────────────────────────────────

class _entry:
    entry_id = "test"


def _hass(coordinator):
    from custom_components.niagara.const import DOMAIN

    return type("Hass", (), {"data": {DOMAIN: {"test": coordinator}}})()


def test_a_point_nobody_allowed_gets_no_control():
    """`writable` says the station would accept a write; `allow_write` says
    this bridge will send one. A knob nobody enabled is worse than no knob."""
    coordinator = FakeCoordinator([point(writable=True, allow_write=False)])
    added: list = []
    run(number_mod.async_setup_entry(
        _hass(coordinator), _entry(), lambda e: added.extend(e)))
    assert added == []


def test_an_allowed_point_gets_a_control():
    coordinator = FakeCoordinator([point(allow_write=True)])
    added: list = []
    run(number_mod.async_setup_entry(
        _hass(coordinator), _entry(), lambda e: added.extend(e)))
    assert len(added) == 1


def test_each_point_type_lands_on_its_own_platform():
    points = [
        point("/Station1/A/Num", point_type="numeric"),
        point("/Station1/A/Int", point_type="integer"),
        point("/Station1/A/Bool", point_type="boolean"),
        point("/Station1/A/Enum", point_type="enum",
              enum_range=["On", "Off"], value="On"),
        point("/Station1/A/Str", point_type="string", value="text"),
    ]
    coordinator = FakeCoordinator(points)
    hass, entry = _hass(coordinator), _entry()

    for module, expected in (
        (number_mod, {"/Station1/A/Num", "/Station1/A/Int"}),
        (switch_mod, {"/Station1/A/Bool"}),
        (select_mod, {"/Station1/A/Enum"}),
    ):
        added: list = []
        run(module.async_setup_entry(hass, entry, lambda e: added.extend(e)))
        assert {e._point.path for e in added} == expected

    # A string point gets no control on any platform: writer.encode refuses
    # the type outright, so an entity for it could only ever fail.
    for module in (number_mod, switch_mod, select_mod):
        added = []
        run(module.async_setup_entry(hass, entry, lambda e: added.extend(e)))
        assert "/Station1/A/Str" not in {e._point.path for e in added}


# ── Climate ──────────────────────────────────────────────────────────────────

def _fcu(allow_write=True, mode_range=("HEATING", "COOLING", "FAN_ONLY"),
         **setpoint_kwargs):
    slots = {
        "room_temperature": point("/Station1/FCU1/RoomTemp", unit="°C",
                                  value="21.4", allow_write=False,
                                  writable=False),
        "setpoint": point("/Station1/FCU1/Setpoint", unit="°C", value="22.0",
                          allow_write=allow_write, **setpoint_kwargs),
        "mode": point("/Station1/FCU1/Mode", point_type="enum", value="HEATING",
                      enum_range=list(mode_range), allow_write=allow_write),
        "fan_status": point("/Station1/FCU1/FanStatus", point_type="boolean",
                            value="true", allow_write=False, writable=False),
        "command": point("/Station1/FCU1/Command", point_type="boolean",
                         value="true", allow_write=allow_write),
    }
    device = NiagaraDevice(group="Station1/FCU1", device_type="fcu", slots=slots)
    coordinator = FakeCoordinator(list(slots.values()))
    entity = climate_mod.NiagaraClimate(
        coordinator, device, climate_mod.CLIMATE_TEMPLATES["fcu"])
    return entity, coordinator


def test_a_setpoints_own_range_bounds_the_thermostat_card():
    entity, _ = _fcu(minimum=16.0, maximum=26.0)
    assert (entity._attr_min_temp, entity._attr_max_temp) == (16.0, 26.0)


def test_a_setpoint_with_no_range_falls_back_to_the_template_bounds():
    entity, _ = _fcu()
    assert (entity._attr_min_temp, entity._attr_max_temp) == (5, 40)


def test_setting_a_temperature_writes_the_setpoint_point():
    entity, coordinator = _fcu()
    run(entity.async_set_temperature(temperature=23.0))
    assert coordinator.writes[0]["path"] == "/Station1/FCU1/Setpoint"
    assert coordinator.writes[0]["value"] == 23.0


def test_setting_a_temperature_on_a_point_nobody_allowed_says_what_to_do():
    entity, coordinator = _fcu(allow_write=False)
    with pytest.raises(HomeAssistantError) as err:
        run(entity.async_set_temperature(temperature=23.0))
    assert "allow_write" in str(err.value)
    assert coordinator.writes == []


def test_a_point_the_station_never_exported_says_that_instead():
    """Three situations read identically from a dashboard and each is fixed
    somewhere else, so each gets its own sentence."""
    message = climate_mod.not_allowed(
        "setpoint", point(writable=False, allow_write=False))
    assert "Workbench" in message
    assert "allow_write" not in message


def test_a_missing_slot_says_to_bind_one():
    message = climate_mod.not_allowed("setpoint", None)
    assert "template" in message


def test_a_mode_is_written_as_the_stations_own_tag():
    """The inverse mapping goes through the point's published range, so this
    can only ever write a word the station already uses."""
    entity, coordinator = _fcu(mode_range=("HEATING", "COOLING"))
    run(entity.async_set_hvac_mode(HVACMode.COOL))
    assert coordinator.writes[0]["path"] == "/Station1/FCU1/Mode"
    assert coordinator.writes[0]["value"] == "COOLING"


def test_a_mode_the_unit_does_not_offer_is_refused_with_the_list():
    entity, coordinator = _fcu(mode_range=("HEATING", "COOLING"))
    with pytest.raises(HomeAssistantError) as err:
        run(entity.async_set_hvac_mode(HVACMode.DRY))
    assert "HEATING" in str(err.value)
    assert coordinator.writes == []


def test_asking_a_stopped_unit_for_a_mode_starts_it_in_that_mode():
    entity, coordinator = _fcu()
    coordinator.data["/Station1/FCU1/Command"] = point(
        "/Station1/FCU1/Command", point_type="boolean", value="false")
    run(entity.async_set_hvac_mode(HVACMode.HEAT))
    # Mode first, so the unit never starts in the mode it was last left in.
    assert [(w["path"], w["value"]) for w in coordinator.writes] == [
        ("/Station1/FCU1/Mode", "HEATING"),
        ("/Station1/FCU1/Command", True),
    ]


def test_a_running_unit_asked_for_a_mode_is_not_restarted():
    """Writing a point already at its value still records a write against the
    building, and there is no reason to."""
    entity, coordinator = _fcu()
    run(entity.async_set_hvac_mode(HVACMode.HEAT))
    assert [w["path"] for w in coordinator.writes] == ["/Station1/FCU1/Mode"]


def test_turning_a_unit_off_uses_the_start_stop_point():
    """Not the mode tag: resolve_hvac_mode reads start/stop to decide a unit
    is off, so writing an OFF mode would leave the entity reporting on."""
    entity, coordinator = _fcu(mode_range=("HEATING", "COOLING", "OFF"))
    run(entity.async_set_hvac_mode(HVACMode.OFF))
    assert [(w["path"], w["value"]) for w in coordinator.writes] == [
        ("/Station1/FCU1/Command", False),
    ]


def test_turning_on_writes_the_start_stop_point():
    entity, coordinator = _fcu()
    run(entity.async_turn_on())
    assert coordinator.writes[0] == {
        "path": "/Station1/FCU1/Command", "value": True,
        "action": "override", "duration": None,
        "actor": "/Station1/FCU1/Command",
    }


# ── Fan ──────────────────────────────────────────────────────────────────────

def _fan(allow_write=True, speed_unit="%"):
    slots = {
        "run_status": point("/Station1/EF1/RunStatus", point_type="boolean",
                            value="true", allow_write=False, writable=False),
        "speed": point("/Station1/EF1/Speed", unit=speed_unit, value="60",
                       allow_write=allow_write),
        "command": point("/Station1/EF1/Command", point_type="boolean",
                         value="true", allow_write=allow_write),
    }
    device = NiagaraDevice(group="Station1/EF1", device_type="fan", slots=slots)
    coordinator = FakeCoordinator(list(slots.values()))
    entity = fan_mod.NiagaraFan(
        coordinator, device, fan_mod.FAN_TEMPLATES["fan"])
    return entity, coordinator


def test_setting_a_fan_speed_writes_the_speed_point():
    entity, coordinator = _fan()
    run(entity.async_set_percentage(45))
    assert (coordinator.writes[0]["path"], coordinator.writes[0]["value"]) == (
        "/Station1/EF1/Speed", 45)


def test_a_speed_of_zero_stops_the_fan_rather_than_commanding_zero_percent():
    """Home Assistant sends 0% for "off" on a fan with speed support, and many
    drives run at their minimum when commanded 0% while still enabled."""
    entity, coordinator = _fan()
    run(entity.async_set_percentage(0))
    assert [(w["path"], w["value"]) for w in coordinator.writes] == [
        ("/Station1/EF1/Command", False),
    ]


def test_turning_a_fan_on_with_a_speed_does_both():
    entity, coordinator = _fan()
    run(entity.async_turn_on(percentage=70))
    assert [(w["path"], w["value"]) for w in coordinator.writes] == [
        ("/Station1/EF1/Command", True),
        ("/Station1/EF1/Speed", 70),
    ]


def test_a_fan_whose_speed_is_not_a_percentage_does_not_write_one():
    """A VFD reporting 43 Hz would be commanded 43% — or clipped at 100."""
    entity, coordinator = _fan(speed_unit="Hz")
    run(entity.async_turn_on(percentage=70))
    assert [w["path"] for w in coordinator.writes] == ["/Station1/EF1/Command"]


def test_a_fan_slot_nobody_allowed_is_refused():
    entity, coordinator = _fan(allow_write=False)
    with pytest.raises(HomeAssistantError):
        run(entity.async_turn_off())
    assert coordinator.writes == []


# ── Release ──────────────────────────────────────────────────────────────────

def test_releasing_is_not_gated_on_allow_write():
    """If a point is held, giving it back must not depend on a flag somebody
    may since have turned off."""
    pt = point(allow_write=False)
    coordinator = FakeCoordinator([pt], held={pt.path: {"level": 14}})
    entity = number_mod.NiagaraNumber(coordinator, pt)
    run(entity.async_release())
    assert coordinator.releases == [pt.path]


def test_releasing_forgets_the_optimistic_value():
    entity, coordinator = make(number_mod.NiagaraNumber, number_mod,
                               point(value="21.0"))
    run(entity.async_set_native_value(23.0))
    run(entity.async_release())
    assert entity.native_value == 21.0
