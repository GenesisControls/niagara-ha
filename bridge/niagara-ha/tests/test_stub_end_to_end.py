"""The real coordinator, over real HTTP, against the real stub.

Everything else in `test_fake_addon.py` reimplements the coordinator's
parsing in order to inspect it. That is fine for asserting entity shapes, but
it means the one thing nobody had exercised was the actual network path: the
aiohttp client in `coordinator.py` talking to the HTTP server in
`tools/fake-addon.py`.

That path is exactly what fails when somebody runs the stub for real --
a shape the parser tolerates in a dict but the client never receives, a
keep-alive that resets, a 404 that raises instead of meaning "no alarms". So
these start the server on a real socket and drive the coordinator's own
methods through it, with nothing stubbed between them.

It needs no Home Assistant: the coordinator builds its own aiohttp session
rather than asking `async_get_clientsession`, which is what makes this
possible at all.
"""

import asyncio
import importlib.util
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hastub  # noqa: E402

hastub.install()
hastub.mount_integration()

from custom_components.niagara.coordinator import (  # noqa: E402
    NiagaraCoordinator,
)

from test_ha_controls import _hass  # noqa: E402

TOOLS = Path(__file__).resolve().parents[3] / "tools" / "fake-addon.py"


@pytest.fixture(scope="module")
def stub():
    spec = importlib.util.spec_from_file_location("fake_addon", TOOLS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def served(stub):
    """A stub on a real socket, with fresh state for each test."""
    stub.STATE.update({p["path"]: p["value"] for p in stub.POINTS})
    stub.HELD.clear()
    httpd = stub.Server(("127.0.0.1", 0), stub.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


class _Entry:
    entry_id = "test"
    options: dict = {}

    def __init__(self, url):
        self.data = {"addon_url": url}


def drive(url, body):
    """Run `body(coordinator)` and always close the session it opened."""
    async def main():
        coordinator = NiagaraCoordinator(_hass(None), _Entry(url))
        try:
            return await body(coordinator)
        finally:
            session = coordinator._session
            if session is not None and not session.closed:
                await session.close()

    return asyncio.run(main())


def test_fetch_points_over_http_parses_every_point(served):
    async def body(c):
        return await c._fetch_points()

    data = drive(served, body)
    points = data["points"]
    assert len(points) == 11
    assert data["device_folders"] == []

    sp = points["/Station1/AHU1/SupplyAirSetpoint"]
    assert (sp.minimum, sp.maximum) == (10.0, 20.0)
    assert sp.allow_write is True
    assert sp.write_level == 14
    assert sp.unit == "°C"
    assert sp.precision == 1

    # The sentinels have to survive JSON and the client, not just a dict.
    unbounded = points["/Station1/AHU1/UnboundedSetpoint"]
    assert unbounded.minimum is None and unbounded.maximum is None

    # No range reported at all, which must not become a range.
    duct = points["/Station1/AHU1/DuctPressureSetpoint"]
    assert duct.minimum is None and duct.maximum is None

    assert points["/Station1/AHU1/OccupancyCommand"].enum_range == [
        "Occupied", "Unoccupied", "Standby"]
    assert points["/Station1/AHU1/NotAllowedSetpoint"].allow_write is False


def test_values_apply_to_the_points(served):
    async def body(c):
        c.points = (await c._fetch_points())["points"]
        c._apply_values(await c._fetch_values())
        return c.points

    points = drive(served, body)
    assert points["/Station1/AHU1/SupplyAirTemp"].value == "14.2"


def test_a_404_alarm_console_means_no_alarms_not_a_failure(served):
    """The stub answers 404 because it has no alarm console. If that raised,
    every poll would log a fault -- on a real add-on too."""
    async def body(c):
        c.points = (await c._fetch_points())["points"]
        await c._async_fetch_alarms()
        return c.alarms_supported, c.alarms

    supported, alarms = drive(served, body)
    assert supported is False
    assert alarms == []


def test_the_write_round_trip_over_http(served):
    """The whole point of the stub: a value written by the real client comes
    back out of the server, and shows as held until released."""
    path = "/Station1/AHU1/SupplyAirSetpoint"

    async def body(c):
        c.points = (await c._fetch_points())["points"]
        written = await c.async_write(path, 17.5, actor="test")

        values = await c._fetch_values()
        await c._async_fetch_held()
        held_paths = list(c._held)

        released = await c.async_release(path)
        await c._async_fetch_held()
        return written, values[path]["value"], held_paths, released, list(c._held)

    written, read_back, held, released, after = drive(served, body)
    assert written["outcome"] == "applied"
    assert read_back == 17.5
    assert held == [path]
    assert released["outcome"] == "released"
    assert after == []


def test_writing_a_point_nobody_allowed_raises_with_the_reason(served):
    """The add-on answers 409 and the coordinator raises HomeAssistantError,
    which is the Home Assistant idiom for a service call that failed for a
    reason the user can act on -- the message reaches the UI. Returning a
    quiet "refused" result instead would make a blocked write look like a
    successful one.

    The reason has to survive: it is the difference between "turn on Allow
    writing" and "no idea why nothing happened".
    """
    async def body(c):
        c.points = (await c._fetch_points())["points"]
        return await c.async_write(
            "/Station1/AHU1/NotAllowedSetpoint", 25.0, actor="test")

    with pytest.raises(hastub.HomeAssistantError) as caught:
        drive(served, body)
    assert "has not been allowed" in str(caught.value)


def test_nothing_is_held_before_anything_is_written(served):
    async def body(c):
        c.points = (await c._fetch_points())["points"]
        await c._async_fetch_held()
        return c._held, c.any_writable

    held, any_writable = drive(served, body)
    assert held == {}
    assert any_writable is True
