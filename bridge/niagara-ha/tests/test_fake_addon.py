"""The stub add-on must produce the entities it promises.

`tools/fake-addon.py` exists so real Home Assistant can be pointed at
something that serves writable points. That is only worth anything if its
payload really does drive the integration down every branch it claims to --
otherwise a clean run against it proves nothing, which is the worst possible
outcome for a test fixture.

So these run the stub's own HTTP responses through the real parsing in
coordinator.py and the real `async_setup_entry` of each platform, and assert
the entity list. If someone edits the point list in the stub and quietly
drops the only enum, or the only unbounded number, this says so.
"""

import importlib.util
import json
import sys
import struct
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hastub  # noqa: E402

hastub.install()
hastub.mount_integration()

from custom_components.niagara import number as number_mod  # noqa: E402
from custom_components.niagara import select as select_mod  # noqa: E402
from custom_components.niagara import switch as switch_mod  # noqa: E402
from custom_components.niagara.coordinator import (  # noqa: E402
    NiagaraPoint,
    _as_float,
)

from test_ha_controls import FakeCoordinator, _entry, _hass, run  # noqa: E402

TOOLS = Path(__file__).resolve().parents[3] / "tools" / "fake-addon.py"


def load_stub():
    """Import fake-addon.py, whose name is not a Python identifier."""
    spec = importlib.util.spec_from_file_location("fake_addon", TOOLS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def stub():
    assert TOOLS.is_file(), f"no stub at {TOOLS}"
    return load_stub()


@pytest.fixture(scope="module")
def server(stub):
    """The stub actually serving, on a port the OS picks."""
    httpd = stub.Server(("127.0.0.1", 0), stub.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def get(base, path):
    # urlopen raises on 4xx, and a 404 is a real answer here -- it is how the
    # stub says it has no alarm console.
    try:
        with urllib.request.urlopen(base + path, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def post(base, path, payload):
    req = urllib.request.Request(
        base + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def points_from(payload):
    """The real parsing out of coordinator._fetch_points, not a copy of it."""
    points = {}
    for p in payload["points"]:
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
            precision=p.get("precision"),
        )
    return points


def entities_of(module, points):
    coordinator = FakeCoordinator(points.values())
    added: list = []
    run(module.async_setup_entry(
        _hass(coordinator), _entry(), lambda e: added.extend(e)))
    return added


@pytest.fixture(scope="module")
def parsed(server):
    status, payload = get(server, "/api/integration/points")
    assert status == 200
    return points_from(payload)


# ── What it serves ───────────────────────────────────────────────────────────

def test_the_config_flow_gets_what_it_checks_for(server):
    """The flow reads `enabled` and `total` and nothing else; without them it
    reports the add-on as unreachable."""
    status, payload = get(server, "/api/integration/points")
    assert status == 200
    assert payload["total"] == len(payload["points"])
    assert payload["enabled"] == len(payload["points"])


def test_values_carry_no_seq_so_the_listener_stands_down(server):
    """With a `seq` the integration would hold a long-poll open that this
    stub never completes, and every refresh would wait on it."""
    status, payload = get(server, "/api/integration/values")
    assert status == 200
    assert "seq" not in payload


def test_the_alarm_console_404s_rather_than_erroring(server):
    """404 is a supported answer and means no alarm entities. Anything else
    would be logged as a fault on every poll."""
    status, _ = get(server, "/api/integration/alarms")
    assert status == 404


def test_held_is_served_because_something_is_writable(server):
    status, payload = get(server, "/api/write/held")
    assert status == 200
    assert "held" in payload


# ── The entities it is supposed to produce ───────────────────────────────────

def _names(entities):
    return sorted(e._point.name for e in entities)


def test_it_produces_the_four_numbers(parsed):
    assert _names(entities_of(number_mod, parsed)) == [
        "DuctPressureSetpoint", "FanSpeedCommand",
        "SupplyAirSetpoint", "UnboundedSetpoint",
    ]


def test_it_produces_both_switches(parsed):
    assert _names(entities_of(switch_mod, parsed)) == [
        "FanEnable", "ReceptacleCircuit",
    ]


def test_it_produces_the_one_select(parsed):
    assert _names(entities_of(select_mod, parsed)) == ["OccupancyCommand"]


def test_a_bounded_setpoint_is_a_slider_with_the_stations_bounds(parsed):
    entity = next(e for e in entities_of(number_mod, parsed)
                  if e._point.name == "SupplyAirSetpoint")
    assert (entity._attr_native_min_value, entity._attr_native_max_value) == (10.0, 20.0)
    assert str(entity._attr_mode) == "slider"
    assert entity._attr_native_step == pytest.approx(0.1)
    assert entity._attr_device_class == "temperature"


def test_a_point_with_no_range_is_a_box(parsed):
    entity = next(e for e in entities_of(number_mod, parsed)
                  if e._point.name == "DuctPressureSetpoint")
    assert str(entity._attr_mode) == "box"


def test_the_float32_sentinels_do_not_become_a_range(parsed):
    """The whole reason the stub carries this point: 3.4e38 read as a bound
    would give a slider spanning the float range, and read as 3.4 -- the
    earlier bug -- would give a maximum that looks deliberate."""
    point = parsed["/Station1/AHU1/UnboundedSetpoint"]
    assert point.minimum is None and point.maximum is None
    entity = next(e for e in entities_of(number_mod, parsed)
                  if e._point.name == "UnboundedSetpoint")
    assert str(entity._attr_mode) == "box"


def test_an_integer_point_steps_by_one(parsed):
    entity = next(e for e in entities_of(number_mod, parsed)
                  if e._point.name == "FanSpeedCommand")
    assert entity._attr_native_step == 1.0


def test_the_receptacle_is_the_only_outlet(parsed):
    classes = {e._point.name: e._attr_device_class
               for e in entities_of(switch_mod, parsed)}
    assert classes["ReceptacleCircuit"] == "outlet"
    assert classes["FanEnable"] is None


@pytest.mark.parametrize("name,why", [
    ("ModeCommand", "an enum with an empty range"),
    ("StatusText", "a string, which writer.encode refuses"),
    ("NotAllowedSetpoint", "writable but not allowed"),
])
def test_the_points_that_must_produce_nothing(parsed, name, why):
    everything = (entities_of(number_mod, parsed)
                  + entities_of(switch_mod, parsed)
                  + entities_of(select_mod, parsed))
    assert name not in _names(everything), f"{name} is {why}"


# ── The write round trip ─────────────────────────────────────────────────────

def test_a_write_is_applied_and_reads_back(server):
    path = "/Station1/AHU1/SupplyAirSetpoint"
    status, result = post(server, "/api/write",
                          {"path": path, "value": 17.5, "actor": "test"})
    assert status == 200
    assert result["outcome"] == "applied"

    _s, values = get(server, "/api/integration/values")
    assert values[path]["value"] == 17.5


def test_a_write_shows_up_as_held(server):
    path = "/Station1/AHU1/FanEnable"
    post(server, "/api/write", {"path": path, "value": False, "actor": "test"})
    _s, payload = get(server, "/api/write/held")
    assert path in payload["held"]
    assert payload["held"][path]["level"] == 14


def test_releasing_gives_the_point_back(server):
    path = "/Station1/L1/ReceptacleCircuit"
    post(server, "/api/write", {"path": path, "value": True, "actor": "test"})
    status, result = post(server, "/api/write/release", {"path": path})
    assert status == 200
    assert result["outcome"] == "released"
    _s, payload = get(server, "/api/write/held")
    assert path not in payload["held"]


def test_writing_a_point_nobody_allowed_is_refused_with_409(server):
    """The status the integration turns into a visible error rather than a
    silent nothing, so it needs to be the real one."""
    status, result = post(server, "/api/write",
                          {"path": "/Station1/AHU1/NotAllowedSetpoint",
                           "value": 25.0, "actor": "test"})
    assert status == 409
    assert result["outcome"] == "refused"


def test_a_boolean_round_trips_as_the_station_spells_it(server):
    """Written as a Python bool, read back as the string a station reports,
    which is what `truthy` then has to cope with."""
    path = "/Station1/AHU1/FanEnable"
    post(server, "/api/write", {"path": path, "value": True, "actor": "test"})
    _s, values = get(server, "/api/integration/values")
    assert values[path]["value"] == "true"


# ── The whole inventory, because a doc now promises it ───────────────────────

ALL_PLATFORMS = ("number", "switch", "select", "binary_sensor", "sensor")


def every_entity(points):
    """Every entity all five platforms produce, by platform."""
    import importlib
    out = {}
    for name in ALL_PLATFORMS:
        module = importlib.import_module(f"custom_components.niagara.{name}")
        out[name] = entities_of(module, points)
    return out


def test_the_entity_count_docs_STUB_TEST_promises(parsed):
    """docs/STUB-TEST.md tells somebody what to look for in a real Home
    Assistant and to report anything else as a fault. A platform change that
    quietly moves these numbers would turn that doc into a false accusation
    against their instance, which is worse than no doc.
    """
    counts = {k: len(v) for k, v in every_entity(parsed).items()}
    assert counts == {
        "number": 4,
        "switch": 2,
        "select": 1,
        "binary_sensor": 12,  # 2 boolean + 9 per-point held + 1 anything-held
        "sensor": 9,
    }
    assert sum(counts.values()) == 28


def test_a_held_sensor_exists_even_where_no_control_does(parsed):
    """ModeCommand and StatusText get no control -- one has an empty enum
    range, the other is a string -- but the add-on still allows writing them,
    so the station can be held at a level Home Assistant cannot drive. The
    held sensor is the only thing that would show that, so it stays.
    """
    held = [e for e in every_entity(parsed)["binary_sensor"]
            if type(e).__name__ == "NiagaraPointHeld"]
    names = {e._point.name for e in held}
    assert {"ModeCommand", "StatusText"} <= names
    assert len(held) == 9, "one per allow_write point"


def test_a_writable_point_is_both_a_sensor_and_a_control(parsed):
    """Upstream gives every point a read-only sensor; this fork adds a control
    on top rather than replacing it. So a writable point appears twice, and
    the two share a unique id.

    That is not a clash: Home Assistant keys the entity registry by
    (domain, platform, unique_id) -- entity_registry.py, `_index_entry` --
    and the domains differ. Asserted here because it looks exactly like the
    bug it is not, and the next person to see it should find this test.
    """
    everything = every_entity(parsed)
    number = next(e for e in everything["number"]
                  if e._point.name == "SupplyAirSetpoint")
    sensor = next(e for e in everything["sensor"]
                  if getattr(e, "_point", None)
                  and e._point.name == "SupplyAirSetpoint")
    assert number._attr_unique_id == sensor._attr_unique_id

    for platform, entities in everything.items():
        uids = [e._attr_unique_id for e in entities]
        assert None not in uids, f"{platform} has an entity with no unique id"
        assert len(set(uids)) == len(uids), f"{platform} repeats a unique id"


def test_a_dropped_connection_prints_no_traceback(stub, capfd):
    """Home Assistant recycles keep-alive connections, so this happens on an
    interval forever. The stdlib's forty-line traceback per occurrence would
    bury the WRITE lines, which are the whole point of watching the terminal.
    """
    import socket
    httpd = stub.Server(("127.0.0.1", 0), stub.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        # Connect, say nothing, and reset rather than close cleanly.
        sock = socket.create_connection(httpd.server_address, timeout=5)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                        struct.pack("ii", 1, 0))
        sock.close()
        # And one that sends half a request line, then vanishes.
        sock = socket.create_connection(httpd.server_address, timeout=5)
        sock.sendall(b"GET /api/integration/po")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                        struct.pack("ii", 1, 0))
        sock.close()
        time.sleep(0.5)
    finally:
        httpd.shutdown()

    out, err = capfd.readouterr()
    assert "Traceback" not in out + err
    assert "ConnectionReset" not in out + err
    assert "handler error" not in out + err


def test_a_real_handler_fault_is_still_reported(stub, capfd):
    """The counterpart: the quiet handle_error must not swallow a genuine
    bug in the stub, or this fixture could fail silently for weeks.
    """
    class Broken(stub.Handler):
        def do_GET(self):
            raise RuntimeError("deliberate")

    httpd = stub.Server(("127.0.0.1", 0), Broken)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        try:
            get(f"http://127.0.0.1:{httpd.server_address[1]}", "/anything")
        except Exception:
            pass
        time.sleep(0.5)
    finally:
        httpd.shutdown()

    out, _ = capfd.readouterr()
    assert "handler error: RuntimeError: deliberate" in out
    assert "Traceback" not in out


# ── The command line, because somebody unfamiliar runs this ──────────────────

@pytest.mark.parametrize("args,rc,expect", [
    (["--help"], 0, "python3 fake-addon.py [port]"),
    (["-h"], 0, "python3 fake-addon.py [port]"),
    (["banana"], 2, "not a port number: 'banana'"),
    (["99999"], 2, "port out of range: 99999"),
    (["0"], 2, "port out of range: 0"),
])
def test_the_cli_refuses_bad_input_without_a_traceback(
        stub, capsys, monkeypatch, args, rc, expect):
    """`--help` used to die on int(sys.argv[1]). A traceback is a poor first
    impression from the one file whose job is to make testing easy."""
    monkeypatch.setattr(sys, "argv", ["fake-addon.py", *args])
    assert stub.main() == rc
    out = capsys.readouterr()
    assert expect in out.out + out.err
    assert "Traceback" not in out.out + out.err


def test_a_port_already_taken_is_explained(stub, capsys, monkeypatch):
    """Running a second copy is the likely mistake, and the message has to
    name it -- on Linux, where this is run, a listening socket is exclusive.
    """
    import socket as _socket

    held = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    # Windows hands the port to whoever asks unless told otherwise; on Linux
    # listening is already exclusive, so this only matters for this test.
    if hasattr(_socket, "SO_EXCLUSIVEADDRUSE"):
        held.setsockopt(_socket.SOL_SOCKET, _socket.SO_EXCLUSIVEADDRUSE, 1)
    held.bind(("0.0.0.0", 0))
    held.listen(1)
    port = held.getsockname()[1]
    try:
        monkeypatch.setattr(sys, "argv", ["fake-addon.py", str(port)])
        assert stub.main() == 1
        err = capsys.readouterr().err
        assert f"cannot listen on port {port}" in err
        assert "Another copy may already be running" in err
        assert "Traceback" not in err
    finally:
        held.close()
