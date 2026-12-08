"""Tests for template loading, scoring and binding.

Point names here follow the conventions a Niagara station reports, including
its two different naming conventions for the same equipment: one meter
reports MeterTotal / Phase_1_V, another TotalActivePower / V1.
"""
import pathlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import device_templates as dt  # noqa: E402


@pytest.fixture(autouse=True)
def builtin_templates(monkeypatch):
    monkeypatch.setattr(dt, "BUILTIN_TEMPLATE_DIR", ROOT / "templates")
    monkeypatch.setattr(dt, "USER_TEMPLATE_DIR", Path("/nonexistent"))


@pytest.fixture
def templates():
    return dt.load_templates()


def point(name, unit="", point_type="numeric", path=None):
    return {
        "name": name,
        "unit": unit,
        "type": point_type,
        "path": path or f"/config/points/{name}/",
    }


# Convention A: MeterTotal / Phase_1_V / Active_Power_P1
METER_A = [
    point("MeterTotal", "kWh"),
    point("$33Phase_Active_Power", "kW"),
    point("$33Phase$20A_power_Factor"),
    point("Frequency", "Hz"),
    point("Phase_1_V", "V"), point("Phase_2_V", "V"), point("Phase_3_V", "V"),
    point("Phase_1_A", "A"), point("Phase_2_A", "A"), point("Phase_3_A", "A"),
]

# Convention B: TotalActivePower / V1 / A1
METER_B = [
    point("TotalActivePower", "kWh"),
    point("Power", "kW"),
    point("V1", "V"), point("V2", "V"), point("V3", "V"),
    point("A1", "A"), point("A2", "A"), point("A3", "A"),
    point("DailyUsage"), point("MonthlyUsage"),
]

FCU = [
    point("RoomTemp", "°C"),
    point("TempAdjust", "°C"),
    point("StartStopCommand", point_type="boolean"),
    point("AirConModeStatus", point_type="enum"),
    point("IndoorFanStatus", point_type="boolean"),
    point("Alarm", point_type="boolean"),
    point("AirConModeCommand", point_type="enum"),
]


def test_builtin_templates_load(templates):
    assert "electricity_meter" in templates
    assert "generic" in templates
    meter = templates["electricity_meter"]
    assert meter.required_slots
    assert all(s.key for s in meter.slots)


def test_decode_niagara_escapes():
    assert dt.decode_niagara_name("$33Phase_Active_Power") == "3Phase_Active_Power"
    assert dt.decode_niagara_name("DB$2dA2") == "DB-A2"
    assert dt.decode_niagara_name("Plant$20Room") == "Plant Room"
    assert dt.decode_niagara_name("plain") == "plain"


@pytest.mark.parametrize("points,expected_total", [
    (METER_A, "MeterTotal"),
    (METER_B, "TotalActivePower"),
])
def test_electricity_meter_binds_both_conventions(templates, points, expected_total):
    bindings = dt.bind_template(templates["electricity_meter"], points)
    assert bindings["energy_total"].endswith(f"/{expected_total}/")
    for slot in ("voltage_l1", "voltage_l2", "voltage_l3",
                 "current_l1", "current_l2", "current_l3"):
        assert bindings[slot], f"{slot} unbound for {expected_total}"


def test_voltage_and_current_do_not_cross(templates):
    bindings = dt.bind_template(templates["electricity_meter"], METER_B)
    assert bindings["voltage_l1"].endswith("/V1/")
    assert bindings["current_l1"].endswith("/A1/")


def test_no_point_fills_two_slots(templates):
    bindings = dt.bind_template(templates["electricity_meter"], METER_A)
    bound = [v for v in bindings.values() if v]
    assert len(bound) == len(set(bound))


def test_wrong_unit_disqualifies_a_point(templates):
    """A kWh slot must not accept a point reporting °C."""
    slot = next(s for s in templates["electricity_meter"].slots
                if s.key == "energy_total")
    assert dt.score_candidate(slot, point("MeterTotal", "°C")) is None
    assert dt.score_candidate(slot, point("MeterTotal", "kWh")) is not None


def test_missing_unit_is_allowed_but_not_preferred(templates):
    slot = next(s for s in templates["electricity_meter"].slots
                if s.key == "energy_total")
    with_unit = dt.score_candidate(slot, point("MeterTotal", "kWh"))
    without = dt.score_candidate(slot, point("MeterTotal", ""))
    assert without is not None
    assert with_unit > without


def test_point_type_is_enforced(templates):
    slot = next(s for s in templates["fcu"].slots if s.key == "command")
    assert dt.score_candidate(slot, point("StartStopCommand", point_type="boolean"))
    assert dt.score_candidate(
        slot, point("StartStopCommand", point_type="numeric")) is None


def test_fcu_prefers_the_specific_status_slot(templates):
    """IndoorFanStatus belongs to fan_status, not the generic run_status."""
    bindings = dt.bind_template(templates["fcu"], FCU)
    assert bindings["fan_status"].endswith("/IndoorFanStatus/")
    assert bindings["room_temperature"].endswith("/RoomTemp/")
    assert bindings["command"].endswith("/StartStopCommand/")


def _values(**by_name):
    """A value cache keyed the way the add-on writes it."""
    return {
        f"/config/points/{name}/": {"value": value, "status": "ok", "ts": 1.0}
        for name, value in by_name.items()
    }


def test_temp_adjust_without_a_reading_is_an_offset(templates):
    """TempAdjust is an offset from the base setpoint, so 0 is normal for it.

    Binding it to the absolute setpoint slot, which expects 5-40 °C, blocked
    every guest room on a perfectly healthy reading. With nothing read yet
    the name alone cannot say which it is, so the offset stays the default.
    """
    bindings = dt.bind_template(templates["fcu"], FCU)
    assert bindings["temp_adjust"].endswith("/TempAdjust/")
    assert bindings["setpoint"] is None

    adjust = next(s for s in templates["fcu"].slots if s.key == "temp_adjust")
    assert adjust.validation["min"] < 0


def test_temp_adjust_reading_in_room_range_is_the_setpoint(templates):
    """On many controllers TempAdjust *is* the absolute room setpoint.

    A point sitting at 22 °C cannot be a +/-3K offset, so the offset slot
    must refuse it and the setpoint slot take it — otherwise the station's
    only setpoint is labelled an adjustment and no climate entity gets a
    target temperature.
    """
    bindings = dt.bind_template(
        templates["fcu"], FCU, _values(TempAdjust="22.0"),
    )
    assert bindings["setpoint"].endswith("/TempAdjust/")
    assert bindings["temp_adjust"] is None


def test_temp_adjust_reading_near_zero_stays_an_offset(templates):
    bindings = dt.bind_template(
        templates["fcu"], FCU, _values(TempAdjust="0.0"),
    )
    assert bindings["temp_adjust"].endswith("/TempAdjust/")
    assert bindings["setpoint"] is None


def test_a_real_setpoint_point_still_wins_the_setpoint_slot(templates):
    """The TempAdjust fallback must not outrank an actual Setpoint point.

    TempAdjust is left over and the second pass gives it to the offset slot
    on name. That is the right trade: what matters is that the setpoint slot
    holds the station's actual setpoint.
    """
    points = FCU + [point("RoomSetpoint", "°C")]
    bindings = dt.bind_template(
        templates["fcu"], points, _values(TempAdjust="22.0", RoomSetpoint="21.0"),
    )
    assert bindings["setpoint"].endswith("/RoomSetpoint/")


def test_a_reading_out_of_range_never_leaves_a_slot_unbound(templates):
    """A miscalibrated reading is not grounds for dropping the only candidate.

    A meter reporting power factor as 99 rather than 0.99, or one whose
    frequency point reads 499, still has exactly one of each. Vetoing the
    binding lost 34 real sensors on this station.
    """
    meter = templates["electricity_meter"]
    points = [
        point("MeterTotal", "kWh"),
        point("Active_Power", "kW"),
        point("Power_Factor"),
        point("Frequency", "Hz"),
    ]
    bindings = dt.bind_template(
        meter, points, _values(Power_Factor="99.0", Frequency="499.0"),
    )
    assert bindings["power_factor"].endswith("/Power_Factor/")
    assert bindings["frequency"].endswith("/Frequency/")


def test_an_unparseable_reading_does_not_block_binding(templates):
    """A point whose value is not a number binds on name, as before."""
    bindings = dt.bind_template(
        templates["fcu"], FCU, _values(TempAdjust="null"),
    )
    assert bindings["temp_adjust"].endswith("/TempAdjust/")


def test_range_filter_ignores_slots_declaring_no_range(templates):
    """Only a slot that declares min or max can reject on value."""
    slot = next(s for s in templates["fcu"].slots if s.key == "mode")
    assert not slot.validation
    assert dt.score_candidate(
        slot, dict(FCU[3]), _values(AirConModeStatus="HEATING"),
    ) is not None


def test_required_slots_are_filled_before_optional(templates):
    bindings = dt.bind_template(templates["room_sensor"], [point("RoomTemp", "°C")])
    assert bindings["temperature"] is not None


def test_suggest_picks_the_meter(templates):
    assert dt.suggest_template(templates, METER_A)[0] == "electricity_meter"
    assert dt.suggest_template(templates, METER_B)[0] == "electricity_meter"


def test_device_name_breaks_a_tie(templates):
    """A folder called SOLAR is a solar inverter, not a generic meter.

    TotalAccumEnergy rather than DailyEnergy: a cumulative slot refuses a
    register that resets, so a daily figure cannot fill energy_generated.
    """
    solar = [point("TotalAccumEnergy", "kWh"), point("ActivePower", "kW")]
    named = dt.suggest_template(templates, solar, "Site/Boards/SOLAR")[0]
    assert named == "solar_inverter"


def test_suggest_returns_none_when_nothing_fits(templates):
    assert dt.suggest_template(templates, [point("Widget", "")])[0] is None


def test_generic_template_is_never_suggested(templates):
    """It has no required slots, so it cannot win by matching nothing."""
    assert dt.suggest_template(templates, METER_A)[0] != "generic"


# -- Persistence ---------------------------------------------------------

@pytest.fixture
def types_file(tmp_path, monkeypatch):
    path = tmp_path / "device_types.yaml"
    monkeypatch.setattr(dt, "DEVICE_TYPES_FILE", path)
    return path


def test_round_trip(types_file):
    devices = {"Site/DB1": {
        "template": "electricity_meter",
        "bindings": {"energy_total": "/config/points/MeterTotal/"},
        "state": dt.STATE_DRAFT,
        "faceplate": "",
        "faceplate_options": {},
        "display": "both",
    }}
    dt.save_device_types(devices)
    assert dt.load_device_types() == devices


# -- Per-device faceplate options ---------------------------------------
#
# A parametric faceplate is the same drawing at different shapes, and
# which shape belongs to the device rather than the type. Without this,
# every six-door cabinet drew the template's two doors.

def test_faceplate_options_round_trip(types_file):
    devices = {"Site/Kitchen/UB1": {
        "template": "fridge",
        "bindings": {},
        "state": dt.STATE_DRAFT,
        "faceplate": "underbench-fridge",
        "faceplate_options": {"doors": 6, "drawers": 0},
        "display": "both",
    }}
    dt.save_device_types(devices)
    assert dt.load_device_types()["Site/Kitchen/UB1"]["faceplate_options"] == {
        "doors": 6, "drawers": 0,
    }


def test_a_device_with_no_options_round_trips_as_empty(types_file):
    dt.save_device_types({"Site/DB1": {
        "template": "electricity_meter", "bindings": {},
        "state": dt.STATE_DRAFT, "faceplate": "", "display": "both",
    }})
    assert dt.load_device_types()["Site/DB1"]["faceplate_options"] == {}


def test_non_numeric_options_do_not_survive_a_load(types_file):
    """The drawing does arithmetic with these; a string would throw inside
    the card, where nothing can report it."""
    types_file.write_text(
        "devices:\n"
        "  Site/DB1:\n"
        "    template: electricity_meter\n"
        "    bindings: {}\n"
        "    state: draft\n"
        "    faceplate_options:\n"
        "      doors: 6\n"
        "      label: six\n"
        "      shown: true\n"
    , encoding="utf-8")
    options = dt.load_device_types()["Site/DB1"]["faceplate_options"]
    assert options == {"doors": 6}


def test_faceplate_round_trips(types_file):
    devices = {"Site/DB1": {
        "template": "electricity_meter",
        "bindings": {},
        "state": dt.STATE_DRAFT,
        "faceplate": "schneider-pm2200",
    }}
    dt.save_device_types(devices)
    assert dt.load_device_types()["Site/DB1"]["faceplate"] == "schneider-pm2200"


def test_faceplate_defaults_to_empty(types_file):
    types_file.write_text(
        "devices:\n  Site/DB1:\n    template: pump\n", encoding="utf-8")
    assert dt.load_device_types()["Site/DB1"]["faceplate"] == ""


def test_missing_file_is_empty(types_file):
    assert dt.load_device_types() == {}


def test_entry_without_template_is_dropped(types_file):
    types_file.write_text("devices:\n  Site/DB1:\n    bindings: {}\n", encoding="utf-8")
    assert dt.load_device_types() == {}


def test_unknown_state_falls_back_to_draft(types_file):
    types_file.write_text(
        "devices:\n  Site/DB1:\n    template: pump\n    state: banana\n", encoding="utf-8")
    assert dt.load_device_types()["Site/DB1"]["state"] == dt.STATE_DRAFT


def test_empty_bindings_are_not_stored(types_file):
    dt.save_device_types({"Site/DB1": {
        "template": "pump", "bindings": {"run_status": None}, "state": "draft",
    }})
    assert dt.load_device_types()["Site/DB1"]["bindings"] == {}


# Carpark exhaust drives abbreviate hard: Sts for status, Spd for speed.
DRIVE = [
    point("Alarm", point_type="boolean"),
    point("Drive1Spd"),
    point("Name", point_type="string"),
    point("Sts", point_type="boolean"),
]


def test_abbreviated_drive_points_bind(templates):
    assert dt.suggest_template(templates, DRIVE, "Site/HVAC/Carpark/Drive1")[0] == "fan"
    bindings = dt.bind_template(templates["fan"], DRIVE)
    assert bindings["run_status"].endswith("/Sts/")
    assert bindings["speed"].endswith("/Drive1Spd/")
    assert bindings["fault"].endswith("/Alarm/")


def test_sts_pattern_does_not_capture_status_points(templates):
    """"sts" must not match "Status"; the FCU relies on that distinction."""
    bindings = dt.bind_template(templates["fcu"], FCU)
    assert bindings["fan_status"].endswith("/IndoorFanStatus/")


# -- User templates ------------------------------------------------------

@pytest.fixture
def user_dir(tmp_path, monkeypatch):
    path = tmp_path / "templates"
    monkeypatch.setattr(dt, "USER_TEMPLATE_DIR", path)
    return path


MINIMAL = {
    "id": "fridge_custom",
    "name": "Custom Fridge",
    "slots": [{"key": "temperature", "name": "Temperature", "required": True,
               "units": ["°C"], "match": ["*temp*"],
               "validation": {"min": -40, "max": 30}}],
}


def test_save_and_load_user_template(user_dir):
    dt.save_user_template(MINIMAL)
    loaded = dt.load_templates()
    assert "fridge_custom" in loaded
    template = loaded["fridge_custom"]
    assert template.builtin is False
    assert template.required_slots[0].validation == {"min": -40.0, "max": 30.0}


def test_user_template_shadows_a_builtin(user_dir):
    """Customizing a built-in must not need the built-in deleted."""
    custom = dict(MINIMAL, id="pump", name="Our Pumps")
    dt.save_user_template(custom)
    loaded = dt.load_templates()
    assert loaded["pump"].name == "Our Pumps"
    assert loaded["pump"].builtin is False


def test_deleting_a_shadow_restores_the_builtin(user_dir):
    dt.save_user_template(dict(MINIMAL, id="pump", name="Our Pumps"))
    assert dt.delete_user_template("pump") is True
    restored = dt.load_templates()["pump"]
    assert restored.builtin is True
    assert restored.name != "Our Pumps"


def test_deleting_a_builtin_is_refused(user_dir):
    """There is no user file to remove, so nothing happens."""
    assert dt.delete_user_template("electricity_meter") is False
    assert dt.load_templates()["electricity_meter"].builtin is True


@pytest.mark.parametrize("payload,reason", [
    ({"id": "Bad Id", "slots": []}, "uppercase and spaces"),
    ({"id": "", "slots": []}, "empty id"),
    ({"id": "ok", "slots": "nope"}, "slots not a list"),
    ({"id": "ok", "slots": [{"key": ""}]}, "empty slot key"),
    ({"id": "ok", "slots": [{"key": "a"}, {"key": "a"}]}, "duplicate slot key"),
    ({"id": "ok", "slots": [{"key": "a", "validation": {"min": "cold"}}]}, "min not a number"),
    ({"id": "ok", "slots": [{"key": "a", "units": "°C"}]}, "units not a list"),
])
def test_invalid_templates_are_refused(payload, reason):
    with pytest.raises(dt.TemplateError):
        dt.validate_template_payload(payload)


def test_slot_name_defaults_to_its_key():
    payload = dt.validate_template_payload({"id": "ok", "slots": [{"key": "door"}]})
    assert payload["slots"][0]["name"] == "door"


def test_empty_lists_are_not_written():
    payload = dt.validate_template_payload(
        {"id": "ok", "slots": [{"key": "a", "units": [], "match": ["  "]}]})
    assert "units" not in payload["slots"][0]
    assert "match" not in payload["slots"][0]


def test_fridge_template_binds_a_walk_in():
    templates = dt.load_templates()
    walkin = [
        point("Walkin-Fridge-Door", point_type="boolean"),
        point("Walkin-Fridge-Temp", "°C"),
        point("Walking-Fridge-Comp", point_type="boolean"),
    ]
    assert dt.suggest_template(templates, walkin, "Kitchens/Main/Fridge-1")[0] == "fridge"
    bindings = dt.bind_template(templates["fridge"], walkin)
    assert bindings["temperature"].endswith("-Temp/")
    assert bindings["door"].endswith("-Door/")
    assert bindings["compressor"].endswith("-Comp/")


# -- Cards ---------------------------------------------------------------

CARD_TEMPLATE = {
    "id": "carded", "name": "Carded",
    "slots": [{"key": "temperature", "name": "Temperature", "required": True},
              {"key": "door", "name": "Door"}],
    "card": {"type": "entities", "title": "{{device_name}}", "entities": [
        {"entity": "{{slot.temperature}}", "name": "Temperature"},
        {"entity": "{{slot.door}}", "name": "Door"},
    ]},
}


def test_card_renders_with_every_slot_bound(user_dir):
    dt.save_user_template(CARD_TEMPLATE)
    template = dt.load_templates()["carded"]
    card = dt.render_card(template, {
        "temperature": "/p/temp/", "door": "/p/door/", "device_name": "Fridge 1",
    })
    assert card["title"] == "Fridge 1"
    assert [e["entity"] for e in card["entities"]] == ["/p/temp/", "/p/door/"]


def test_unbound_slot_rows_are_dropped(user_dir):
    """A card naming an entity that does not exist renders broken."""
    dt.save_user_template(CARD_TEMPLATE)
    template = dt.load_templates()["carded"]
    card = dt.render_card(template, {"temperature": "/p/temp/", "device_name": "F"})
    assert len(card["entities"]) == 1
    assert card["entities"][0]["entity"] == "/p/temp/"


def test_template_without_a_card_renders_none(user_dir):
    dt.save_user_template(MINIMAL)
    assert dt.render_card(dt.load_templates()["fridge_custom"], {}) is None


def test_card_must_have_a_type():
    with pytest.raises(dt.TemplateError):
        dt.validate_template_payload(
            {"id": "x", "slots": [], "card": {"entities": []}})


def test_card_must_be_an_object():
    with pytest.raises(dt.TemplateError):
        dt.validate_template_payload({"id": "x", "slots": [], "card": "entities"})


def test_builtin_templates_carry_cards():
    templates = dt.load_templates()
    assert templates["room_sensor"].card.get("type") == "entities"


@pytest.mark.parametrize("template_id,card_type", [
    ("electricity_meter", "custom:bms-meter-card"),
    ("water_meter", "custom:bms-meter-card"),
    ("pump_system_3", "custom:pump-system-card"),
    ("fan", "custom:plant-equipment-card"),
    ("fcu", "custom:hvac-controller-card"),
    ("fip", "custom:fire-panel-card"),
])
def test_faceplate_templates_lead_with_the_custom_card(template_id, card_type):
    """The graphic comes first; the plain list below it is the remainder."""
    card = dt.load_templates()[template_id].card
    assert card["type"] == "vertical-stack"
    first = card["cards"][0]
    assert first["type"] == card_type
    assert first.get("faceplate")
    # The role map is a mapping, not a list of rows: that is what tells the
    # card which reading belongs in which region.
    assert isinstance(first["entities"], dict)


def test_card_with_no_resolvable_roles_is_dropped():
    """An empty role map draws a blank faceplate, which reads as working
    hardware with nothing to say. It must not be generated at all."""
    card = {
        "type": "vertical-stack",
        "cards": [{
            "type": "custom:bms-meter-card",
            "faceplate": "din-3phase-analyser",
            "entities": {"energy_total": "{{slot.energy_total}}"},
        }],
    }
    assert dt.resolve_card(card, {"energy_total": None}) == {"__drop__": True}


def test_card_keeps_the_roles_that_do_resolve():
    card = {
        "type": "custom:bms-meter-card",
        "entities": {
            "energy_total": "{{slot.energy_total}}",
            "power_total": "{{slot.power_active}}",
        },
    }
    out = dt.resolve_card(
        card, {"energy_total": "/points/kwh/", "power_active": None})
    assert out["entities"] == {"energy_total": "/points/kwh/"}


# -- Import / export -----------------------------------------------------

def test_export_then_import_round_trips(user_dir):
    dt.save_user_template(CARD_TEMPLATE)
    exported = dt.export_templates([dt.load_templates()["carded"]])
    assert dt.delete_user_template("carded") is True

    saved, errors = dt.import_templates(exported)
    assert saved == ["carded"]
    assert errors == []
    restored = dt.load_templates()["carded"]
    assert restored.card["type"] == "entities"
    assert [s.key for s in restored.slots] == ["temperature", "door"]


def test_import_keeps_good_templates_when_one_is_bad(user_dir):
    text = (
        "id: good_one\nname: Good\nslots:\n  - key: temperature\n"
        "---\n"
        "id: BAD ID\nname: Bad\nslots: []\n"
    )
    saved, errors = dt.import_templates(text)
    assert saved == ["good_one"]
    assert len(errors) == 1
    assert "good_one" in dt.load_templates()


def test_import_rejects_unparseable_yaml(user_dir):
    with pytest.raises(dt.TemplateError):
        dt.import_templates("id: x\n  bad: [indent")


def test_import_rejects_yaml_with_no_templates(user_dir):
    with pytest.raises(dt.TemplateError):
        dt.import_templates("# just a comment\n")


def test_export_all_includes_every_template(user_dir):
    templates = dt.load_templates()
    exported = dt.export_templates(sorted(templates.values(), key=lambda t: t.id))
    for template_id in ("fcu", "electricity_meter", "ups_3phase", "fridge"):
        assert f"id: {template_id}" in exported


# -- Unit overrides ------------------------------------------------------
#
# Niagara does not always report a unit — on the reference station only one
# of 22 identical meters tags kWh — and is sometimes plainly wrong. A user
# override has to win everywhere the unit is consulted.

def test_effective_unit_prefers_the_override():
    assert dt.effective_unit({"unit": "", "custom_unit": "kWh"}) == "kWh"
    assert dt.effective_unit({"unit": "Wh", "custom_unit": "kWh"}) == "kWh"


def test_effective_unit_falls_back_to_the_reported_one():
    assert dt.effective_unit({"unit": "kWh"}) == "kWh"
    assert dt.effective_unit({"unit": "kWh", "custom_unit": ""}) == "kWh"
    assert dt.effective_unit({}) == ""


def test_an_override_makes_a_point_bindable(templates):
    """A kWh slot rejects a unitless point far less readily once corrected."""
    slot = next(s for s in templates["electricity_meter"].slots
                if s.key == "energy_total")
    bare = point("MeterTotal", "")
    fixed = point("MeterTotal", "")
    fixed["custom_unit"] = "kWh"
    assert dt.score_candidate(slot, fixed) > dt.score_candidate(slot, bare)


def test_a_wrong_override_disqualifies_a_point(templates):
    """An override is authoritative, so a bad one must be refused like any."""
    slot = next(s for s in templates["electricity_meter"].slots
                if s.key == "energy_total")
    wrong = point("MeterTotal", "kWh")
    wrong["custom_unit"] = "°C"
    assert dt.score_candidate(slot, wrong) is None


# -- Resetting registers -------------------------------------------------
#
# Meters expose period accumulators beside their lifetime total. The main
# incomer on the reference station bound energy_total to DailyUsage and so
# reported 1,726 kWh instead of 5,540,147, which silently broke the energy
# dashboard: the reading looks plausible and only the magnitude is wrong.

@pytest.mark.parametrize("name", [
    "DailyUsage", "WeeklyUsage", "MonthlyUsage", "TodaysTotal", "Yesterday",
    "ThisWeek", "ThisMonth", "LastMonth", "LastWeekTotal", "DailyEnergy",
])
def test_period_accumulators_are_detected(name):
    assert dt.is_resetting_register(name) is True


@pytest.mark.parametrize("name", [
    "MeterTotal", "TotalActivePower", "TotalAccumEnergy", "Phase_1_V",
    "RoomTemp", "$33Phase_Active_Power", "DCW_CubicMetre", "Power",
])
def test_lifetime_totals_are_not_flagged(name):
    assert dt.is_resetting_register(name) is False


def test_a_monotonic_slot_refuses_a_resetting_register(templates):
    slot = next(s for s in templates["electricity_meter"].slots
                if s.key == "energy_total")
    assert slot.validation.get("monotonic")
    assert dt.score_candidate(slot, point("DailyUsage", "kWh")) is None
    assert dt.score_candidate(slot, point("MeterTotal", "kWh")) is not None


def test_a_plain_slot_still_accepts_one(templates):
    """Only cumulative slots care; a power reading may well be a daily figure."""
    slot = next(s for s in templates["electricity_meter"].slots
                if s.key == "power_active")
    assert not slot.validation.get("monotonic")
    assert dt.score_candidate(slot, point("DailyPower", "kW")) is not None


def test_the_main_incomer_binds_to_its_lifetime_total(templates):
    """Both are kWh and both match; only one is cumulative."""
    meter = [point("DailyUsage", "kWh"), point("MonthlyUsage", "kWh"),
             point("TotalActivePower", "kWh"), point("Power", "kW")]
    bindings = dt.bind_template(templates["electricity_meter"], meter)
    assert bindings["energy_total"].endswith("/TotalActivePower/")


def test_solar_binds_to_its_accumulated_total(templates):
    """TotalAccumEnergy, not DailyEnergy, which resets each day."""
    solar = [point("DailyEnergy", "kWh"), point("DailyUsage", "kWh"),
             point("TotalAccumEnergy", "kWh"), point("ActivePower", "kW")]
    bindings = dt.bind_template(templates["solar_inverter"], solar)
    assert bindings["energy_generated"].endswith("/TotalAccumEnergy/")


# -- points that are also folders ----------------------------------------

def test_a_points_children_belong_to_the_equipment_not_the_point():
    """MeterTotal is a reading and a folder holding LastMonth, ThisWeek...

    Without this, every board's period totals formed a device called
    "MeterTotal" — 109 of them on one station, all identically named and
    none attached to the board they measure.
    """
    import sys
    from pathlib import Path as _P
    sys.path.insert(0, str(_P(__file__).parent.parent / "src"))
    from point_manager import get_group_from_path, point_paths_as_folders

    board = "/config/Drivers/NiagaraNetwork/J1/points/Site/Electrical/DB1"
    paths = [f"{board}/MeterTotal/", f"{board}/MeterTotal/LastMonth/",
             f"{board}/Active_Power_P1/"]
    point_paths = point_paths_as_folders(paths)

    for path in paths:
        assert get_group_from_path(path, point_paths=point_paths).endswith("DB1")


def test_a_normal_point_is_unaffected():
    import sys
    from pathlib import Path as _P
    sys.path.insert(0, str(_P(__file__).parent.parent / "src"))
    from point_manager import get_group_from_path, point_paths_as_folders

    paths = ["/config/Drivers/NiagaraNetwork/J1/points/Site/AHU1/SupplyTemp/"]
    group = get_group_from_path(paths[0], point_paths=point_paths_as_folders(paths))
    assert group.endswith("AHU1")


def test_grouping_without_the_point_set_behaves_as_before():
    """The argument is optional; old call sites must not change meaning."""
    import sys
    from pathlib import Path as _P
    sys.path.insert(0, str(_P(__file__).parent.parent / "src"))
    from point_manager import get_group_from_path

    path = "/config/Drivers/NiagaraNetwork/J1/points/Site/DB1/MeterTotal/LastMonth/"
    assert get_group_from_path(path).endswith("MeterTotal")


def test_nesting_more_than_one_deep_still_finds_the_equipment():
    import sys
    from pathlib import Path as _P
    sys.path.insert(0, str(_P(__file__).parent.parent / "src"))
    from point_manager import get_group_from_path, point_paths_as_folders

    board = "/config/Drivers/NiagaraNetwork/J1/points/Site/DB1"
    paths = [f"{board}/MeterTotal/", f"{board}/MeterTotal/LastMonth/",
             f"{board}/MeterTotal/LastMonth/Peak/"]
    point_paths = point_paths_as_folders(paths)
    assert get_group_from_path(paths[2], point_paths=point_paths).endswith("DB1")


# -- three-pump system and fire panel ------------------------------------

def _load_builtin():
    import sys
    from pathlib import Path as _P
    sys.path.insert(0, str(_P(__file__).parent.parent / "src"))
    import device_templates as _dt
    _dt.BUILTIN_TEMPLATE_DIR = _P(__file__).parent.parent / "templates"
    _dt.USER_TEMPLATE_DIR = _P("/nonexistent")
    return _dt, _dt.load_templates()


def _point(name, ptype="numeric", unit=""):
    return {"path": f"/p/{name}/", "name": name, "type": ptype, "unit": unit}


# Point names in the shape an inverter-driven triplex set reports.
PUMP_SET = [
    _point("Current Pressure", unit="bar"),
    _point("Set Pressure", unit="bar"),
    _point("PumpStatus-Running"),
    _point("PumpStatus-Ready"),
    _point("System Fault History"),
] + [
    _point(f"Pump {n} Inverter Output {suffix}", unit=unit)
    for n in (1, 2, 3)
    for suffix, unit in (("%", "%"), ("A", "A"), ("Hz", "Hz"), ("kW", "kW"))
]

# Point names in the shape a fire indicator panel board reports.
FIP_POINTS = [
    _point("FIP Normal", "boolean"),
    _point("FIP Fault", "boolean"),
    _point("Zone 3 MCP", "boolean"),
    _point("Diesel Pump-1 Run", "boolean"),
    _point("Diesel Pump-1 Fault", "boolean"),
    _point("Diesel Pump-2 Run", "boolean"),
    _point("Diesel Pump-2 Fault", "boolean"),
    _point("Sprinkler F/SW Zone 2", "boolean"),
    _point("Sprinkler Zone 1 C/V", "boolean"),
    _point("Sprinkler Zone 1 P/SW", "boolean"),
]


def test_the_pump_system_binds_an_inverter_driven_set():
    dt, templates = _load_builtin()
    bindings = dt.bind_template(templates["pump_system_3"], PUMP_SET)
    named = {k: v for k, v in bindings.items() if v}
    assert "system_pressure" in named
    assert "pressure_setpoint" in named
    for pump in (1, 2, 3):
        assert named.get(f"pump{pump}_speed"), f"pump {pump} speed unbound"
        assert named.get(f"pump{pump}_current"), f"pump {pump} current unbound"


def test_the_pump_system_requires_only_a_pressure():
    """Which of run-contacts or inverter telemetry a site has is not knowable."""
    dt, templates = _load_builtin()
    required = [s.key for s in templates["pump_system_3"].required_slots]
    assert required == ["system_pressure"]


def test_the_pump_system_does_not_claim_an_ordinary_pump():
    dt, templates = _load_builtin()
    points = [_point("Sts", "boolean"), _point("Spd", unit="%")]
    suggested, _ = dt.suggest_template(templates, points, "Site/HVAC/Pump1")
    assert suggested != "pump_system_3"


def test_the_fire_panel_binds_a_board():
    dt, templates = _load_builtin()
    bindings = dt.bind_template(templates["fip"], FIP_POINTS)
    assert bindings["panel_normal"].endswith("FIP Normal/")
    assert bindings["panel_fault"].endswith("FIP Fault/")
    assert bindings["pump1_run"].endswith("Diesel Pump-1 Run/")
    assert bindings["sprinkler_flow"].endswith("Sprinkler F/SW Zone 2/")


def test_a_call_point_is_not_mistaken_for_the_brigade_signal():
    """"*ase*" matched "B-ase-ment" and bound a call point as the
    brigade signal on the first attempt."""
    dt, templates = _load_builtin()
    bindings = dt.bind_template(templates["fip"], FIP_POINTS)
    assert not bindings.get("brigade_call")
    assert bindings["call_point"].endswith("Zone 3 MCP/")


def test_the_fire_panel_is_suggested_for_a_fip_folder():
    dt, templates = _load_builtin()
    suggested, _ = dt.suggest_template(templates, FIP_POINTS, "Site/MISC/FIP")
    assert suggested == "fip"


def test_every_builtin_template_still_loads_and_is_unique():
    """Every file in templates/ loads.

    Counted against the directory rather than a number written here: a
    hardcoded count fails on every new template whether or not anything is
    wrong, and the invariant worth holding is that nothing on disk fails to
    parse and vanishes silently.
    """
    dt, templates = _load_builtin()
    on_disk = {
        path.stem for path in
        (pathlib.Path(__file__).resolve().parents[1] / "templates").glob("*.yaml")
    }
    assert set(templates) == on_disk, (
        f"did not load: {sorted(on_disk - set(templates))}"
    )
    ids = [t.id for t in templates.values()]
    assert len(ids) == len(set(ids))
    for template in templates.values():
        keys = [s.key for s in template.slots]
        assert len(keys) == len(set(keys)), f"{template.id} has duplicate slots"


def test_the_fire_panel_card_is_never_actionable():
    """The FIP template must not put a control on a life-safety mimic.

    The card itself refuses actions, but a template could still stack a
    button or a switch beside it, and that is the thing someone reaches
    for in an incident."""
    card = dt.load_templates()["fip"].card
    forbidden = {"button", "custom:button-card", "light", "switch"}

    def walk(node):
        if isinstance(node, dict):
            assert node.get("type") not in forbidden, node.get("type")
            assert "tap_action" not in node, "a tap action on the fire card"
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(card)



def test_display_round_trips(types_file):
    devices = {"Site/DB1": {
        "template": "electricity_meter", "bindings": {},
        "state": dt.STATE_DRAFT, "faceplate": "", "display": "card",
    }}
    dt.save_device_types(devices)
    assert dt.load_device_types()["Site/DB1"]["display"] == "card"


def test_display_defaults_to_both(types_file):
    types_file.write_text("devices:\n  Site/DB1:\n    template: pump\n", encoding="utf-8")
    assert dt.load_device_types()["Site/DB1"]["display"] == "both"


def test_a_fridge_is_not_suggested_as_a_fan_coil_unit():
    """The fcu template matched "*fridge*" and claimed a kitchen cabinet,
    whose -18 °C then bound happily to its room temperature slot."""
    dt, templates = _load_builtin()
    fcu = templates["fcu"]
    assert not fcu.matches_device_name("Site/Kitchens/Bar-Fridge")
    assert not fcu.matches_device_name("Site/Kitchens/Walkin-Freezer")
    # Matching is on the folder's own name, not the path, so this is the
    # shape an FCU folder actually has.
    assert fcu.matches_device_name("Site/HVAC/AC/Room301")
    assert fcu.matches_device_name("Site/HVAC/FCU-01-01")


def test_the_fridge_template_claims_them_instead():
    dt, templates = _load_builtin()
    fridge = templates["fridge"]
    for name in ("Site/Kitchens/Bar-Fridge", "Site/Kitchens/Walkin-Freezer",
                 "Site/Kitchens/Main/UnderBenchFrezzer-6D"):
        assert fridge.matches_device_name(name), name


def test_a_misspelling_of_freezer_is_matched():
    """Cabinets get commissioned as "Frezzer". A template that only
    knows the correct spelling leaves them untyped forever."""
    dt, templates = _load_builtin()
    fridge = templates["fridge"]
    assert fridge.matches_device_name("Site/Kitchens/Main/UnderBenchFrezzer")
    assert fridge.matches_device_name("Site/Kitchens/Main/UnderBenchFrezzer-6D")
