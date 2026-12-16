"""The client: addressing by instance, and reading a priority array.

No network and no bacpypes3 application. The application is a stand-in,
because what is worth testing here is the addressing discipline and the
judgement about which level is driving -- neither of which involves a socket.

The priority-array tests are the exception: they use REAL `PriorityValue`
objects from bacpypes3, because the whole hazard is how that library spells
"this slot is empty". A stand-in would have been written to match whatever
`client.py` already believed, and would have agreed with it while both were
wrong.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SRC = HERE.parents[0] / "src"
sys.path.insert(0, str(SRC))

from client import (  # noqa: E402
    PRIORITY_ARRAY_LENGTH,
    Client,
    DeviceNotFound,
    DiscoveredDevice,
    ObjectReadFailed,
    level_is_free,
    winning_level,
)

from bacpypes3.basetypes import PriorityValue  # noqa: E402


def run(coro):
    """Drive one coroutine to completion. The repo has no pytest-asyncio."""
    return asyncio.run(coro)


def empty_slot() -> PriorityValue:
    return PriorityValue(null=())


def real_slot(value: float) -> PriorityValue:
    return PriorityValue(real=value)


def array_with(**levels: float) -> list[PriorityValue]:
    """A 16-slot array, with the named 1-based levels occupied.

    `array_with(level14=21.5)` is the normal case: Home Assistant holding 14
    and nothing above it.
    """
    slots = [empty_slot() for _ in range(PRIORITY_ARRAY_LENGTH)]
    for name, value in levels.items():
        index = int(name.removeprefix("level"))
        slots[index - 1] = real_slot(value)
    return slots


# -- The falsy-null trap -----------------------------------------------------

def test_an_empty_slot_really_is_falsy():
    """Pins the hazard itself rather than our handling of it.

    If bacpypes3 ever spells an empty slot with something truthy, this fails
    and the module docstring's warning becomes obsolete -- which is a thing
    worth being told, because the rest of the file is written around it.
    """
    slot = empty_slot()
    assert slot.null is not None
    assert not slot.null, "an empty slot's null member is the empty tuple"


def test_an_occupied_slot_has_no_null_member():
    assert real_slot(21.5).null is None


def test_truthiness_would_invert_the_answer():
    """Why `is None`. Spelled out so nobody 'simplifies' it back.

    A truthiness test calls every empty slot occupied, so level 1 always looks
    like it is driving: Home Assistant would conclude a safety level had taken
    the point when in fact nothing holds it at all.
    """
    slots = array_with()
    truthiness_says = next(
        (i for i, s in enumerate(slots, 1) if not s.null), None)
    assert truthiness_says == 1, "the wrong test claims level 1 is driving"
    assert winning_level(slots) is None, "the right one says nothing is"


# -- winning_level -----------------------------------------------------------

def test_nothing_driving_is_none_not_zero():
    """None, not 0 and not 17. The point has fallen through to
    Relinquish_Default, and a sentinel level would be a lie about the array."""
    assert winning_level(array_with()) is None


def test_the_level_home_assistant_holds_is_reported():
    assert winning_level(array_with(level14=21.5)) == 14


def test_the_lowest_numbered_occupied_level_wins():
    """Station logic at 8 beats Home Assistant at 14, which is the whole
    safety argument for putting Home Assistant below it."""
    assert winning_level(array_with(level8=18.0, level14=21.5)) == 8


def test_a_life_safety_level_is_reported_as_such():
    """Not special-cased, deliberately: the client reports what the array
    says. Refusing to WRITE there is writer-side policy, and conflating the
    two would mean a station driving level 1 could not even be read."""
    assert winning_level(array_with(level1=0.0, level14=21.5)) == 1


# -- level_is_free -----------------------------------------------------------

def test_a_clear_level_is_free():
    assert level_is_free(array_with(level8=18.0), 14) is True


def test_an_occupied_level_is_not_free():
    assert level_is_free(array_with(level14=21.5), 14) is False


def test_a_level_above_being_driven_does_not_make_ours_occupied():
    """The ordinary case the write path must not misread as a failure."""
    slots = array_with(level8=18.0, level14=21.5)
    assert winning_level(slots) == 8
    assert level_is_free(slots, 14) is False
    assert level_is_free(slots, 15) is True


@pytest.mark.parametrize("level", [0, -1, 17, 99])
def test_an_impossible_level_is_refused(level):
    with pytest.raises(ValueError, match="outside 1-16"):
        level_is_free(array_with(), level)


def test_a_short_array_is_refused_rather_than_judged():
    """A truncated read must not be allowed to answer a safety question: slot
    14 of a 10-slot array does not exist, and indexing would either raise
    somewhere unhelpful or silently read the wrong level."""
    with pytest.raises(ObjectReadFailed, match="refusing to judge"):
        level_is_free([empty_slot() for _ in range(10)], 14)


# -- The stand-in application ------------------------------------------------

class FakeIAm:
    def __init__(self, instance, vendor=None):
        self.iAmDeviceIdentifier = ("device", instance)
        self.vendorID = vendor
        self.maxAPDULengthAccepted = 1024
        self.segmentationSupported = "segmentedBoth"


class FakeCache:
    """Mimics bacpypes3's cache: resolvable only after an I-Am is recorded."""

    def __init__(self):
        self.instance_cache = {}

    def set_device_info(self, apdu):
        instance = apdu.iAmDeviceIdentifier[1]
        self.instance_cache[instance] = type(
            "Info", (), {"device_address": f"address-of-{instance}"})()

    def get_device_info(self, addr):
        return self.instance_cache.get(addr)


class FakeApp:
    def __init__(self, i_ams=(), value=None, objects=()):
        self.device_info_cache = FakeCache()
        self._i_ams = list(i_ams)
        self._value = value
        self._objects = list(objects)
        self.reads = []
        self.who_is_calls = []

    async def who_is(self, low_limit=None, high_limit=None):
        self.who_is_calls.append((low_limit, high_limit))
        return self._i_ams

    async def read_property(self, address, objid, prop, array_index=None):
        self.reads.append((address, objid, prop, array_index))
        return self._value

    async def read_object_list(self, address, device_identifier):
        self.reads.append((address, device_identifier, "object-list", None))
        return self._objects


# -- Discovery ---------------------------------------------------------------

def test_discovery_reports_devices_in_instance_order():
    app = FakeApp(i_ams=[FakeIAm(1001, 5), FakeIAm(7), FakeIAm(599, 42)])
    found = run(Client(app).discover())
    assert [d.instance for d in found] == [7, 599, 1001]
    assert found[1] == DiscoveredDevice(
        instance=599, vendor_identifier=42,
        max_apdu_length_accepted=1024,
        segmentation_supported="segmentedBoth")


def test_discovery_fills_the_cache_so_reads_can_resolve():
    """The reason discover() feeds the cache itself: without this, resolving
    an address depends on whether an unsolicited-I-Am handler happened to run,
    and the symptom is DeviceNotFound for a device that plainly answered."""
    app = FakeApp(i_ams=[FakeIAm(599)])
    client = Client(app)
    assert client.known_instances() == []
    run(client.discover())
    assert client.known_instances() == [599]


def test_a_repeated_i_am_does_not_duplicate_a_device():
    """Devices answer Who-Is more than once in practice."""
    app = FakeApp(i_ams=[FakeIAm(599), FakeIAm(599)])
    assert [d.instance for d in run(Client(app).discover())] == [599]


def test_the_instance_range_is_passed_through():
    app = FakeApp()
    run(Client(app).discover(500, 700))
    assert app.who_is_calls == [(500, 700)]


# -- Addressing --------------------------------------------------------------

def test_an_unknown_device_names_what_is_known():
    """The message has to say what to do. A bare KeyError here costs an
    afternoon, because 'no route' and 'did not answer' look identical."""
    app = FakeApp(i_ams=[FakeIAm(599)])
    client = Client(app)
    run(client.discover())
    with pytest.raises(DeviceNotFound) as err:
        run(client.read_present_value(1234, "analog-value,1"))
    assert "discover() first" in str(err.value)
    assert "[599]" in str(err.value)


def test_an_empty_cache_says_none_rather_than_an_empty_list():
    client = Client(FakeApp())
    with pytest.raises(DeviceNotFound, match="Known instances: none"):
        run(client.read_present_value(599, "analog-value,1"))


def test_reads_use_the_cached_address_and_never_compose_one():
    app = FakeApp(i_ams=[FakeIAm(599)], value=21.5)
    client = Client(app)
    run(client.discover())
    assert run(client.read_present_value(599, "analog-value,1")) == 21.5
    address, objid, prop, index = app.reads[-1]
    assert address == "address-of-599", "the address came from the cache"
    assert (objid, prop, index) == ("analog-value,1", "present-value", None)


def test_the_object_list_is_asked_of_the_device_object():
    app = FakeApp(i_ams=[FakeIAm(599)], objects=["analog-value,1"])
    client = Client(app)
    run(client.discover())
    assert run(client.object_list(599)) == ["analog-value,1"]
    assert app.reads[-1][1] == "device,599"


# -- Reading the array through the client ------------------------------------

def test_a_priority_array_read_returns_all_sixteen_slots():
    app = FakeApp(i_ams=[FakeIAm(599)], value=array_with(level14=21.5))
    client = Client(app)
    run(client.discover())
    slots = run(client.read_priority_array(599, "analog-value,1"))
    assert len(slots) == PRIORITY_ARRAY_LENGTH
    assert winning_level(slots) == 14


def test_no_priority_array_is_distinguished_from_an_empty_one():
    """A non-commandable object is not a free point, and reporting it as one
    would invite a write that can never take effect."""
    app = FakeApp(i_ams=[FakeIAm(599)], value=None)
    client = Client(app)
    run(client.discover())
    with pytest.raises(ObjectReadFailed, match="not commandable"):
        run(client.read_priority_array(599, "analog-value,1"))


def test_a_short_priority_array_from_the_device_is_refused():
    app = FakeApp(i_ams=[FakeIAm(599)],
                  value=[empty_slot() for _ in range(8)])
    client = Client(app)
    run(client.discover())
    with pytest.raises(ObjectReadFailed, match="expected 16"):
        run(client.read_priority_array(599, "analog-value,1"))
