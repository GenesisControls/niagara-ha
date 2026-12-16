"""The BACnet client: how Home Assistant reads a station's objects.

A device is an **instance number** here and an object is an **object
identifier**. Nothing in this module builds, parses, stores or formats an
address. The only addresses in play come out of bacpypes3's own device-info
cache, which `Client.discover` fills from the I-Am responses it collected, and
they are passed straight back to bacpypes3 as opaque values.

That is not style. `bacnet/tests/test_datalink.py` reads the source of this
file and fails on IP addressing, because BACnet/SC replaces the datalink
*below* the network layer -- so a single composed host and port here would
turn a configuration change into a porting job. See
docs/ARCHITECTURE-BACNET.md.

Everything that touches the network is async, and not merely because the
socket is: constructing a bacpypes3 local object schedules its own
`_post_init`, so there has to be a running loop before any of this is reached.

## The priority array, and the trap in reading it

An unoccupied slot of a `PriorityArray` is a `PriorityValue` whose `null`
member is set, and bacpypes3 sets it to the empty tuple -- which is **falsy**.
An occupied slot has `null is None`. So the obvious test

    if slot.null:        # WRONG

is wrong in the direction that matters: every empty slot reads as occupied, so
a free level looks driven and Home Assistant concludes its write was overridden
by station logic that is not there. `_slot_is_empty` tests `is None` for that
reason, and `test_client.py` pins the behaviour against real `PriorityValue`
objects rather than a stand-in, so a bacpypes3 change cannot quietly invert it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

#: ASHRAE 135 fixes the commandable priority array at 16 slots. Slot 1 is the
#: highest priority. The array is indexed from 0 in Python and from 1 in the
#: standard, and every public result here speaks the standard's numbering.
PRIORITY_ARRAY_LENGTH = 16


class DeviceNotFound(LookupError):
    """A device instance that is not in the cache.

    Raised rather than returning None because every caller would otherwise
    have to remember to check, and the failure is a configuration error with a
    clear remedy: discover first, or the device is not answering.
    """


class ObjectReadFailed(RuntimeError):
    """A read reached the device and did not come back usable."""


@dataclass(frozen=True)
class DiscoveredDevice:
    """What an I-Am told us, without the address it arrived from.

    The address is deliberately absent: it lives in the device-info cache and
    is reached by instance. A caller that held one would be addressing BACnet
    by network location, which is the thing this layer exists to prevent.
    """

    instance: int
    vendor_identifier: Optional[int] = None
    max_apdu_length_accepted: Optional[int] = None
    segmentation_supported: Optional[str] = None

    def describe(self) -> str:
        vendor = ("vendor " + str(self.vendor_identifier)
                  if self.vendor_identifier is not None else "vendor unknown")
        return f"device {self.instance} ({vendor})"


def _slot_is_empty(slot: Any) -> bool:
    """Whether a priority slot holds nothing.

    `is None` and not truthiness -- see the module docstring. A slot object
    with no `null` member at all is treated as occupied, because something
    that is not a PriorityValue is not something to guess about.
    """
    if slot is None:
        return True
    return getattr(slot, "null", None) is not None


def winning_level(priority_array: Iterable[Any]) -> Optional[int]:
    """The lowest-numbered occupied slot: the level actually driving.

    Returns the standard's 1-based level, or None when nothing is commanding
    the point and it has fallen through to Relinquish_Default.
    """
    for index, slot in enumerate(priority_array, start=1):
        if not _slot_is_empty(slot):
            return index
    return None


def level_is_free(priority_array: Iterable[Any], level: int) -> bool:
    """Whether one specific level is unoccupied.

    Distinct from `winning_level` on purpose: Home Assistant needs to know
    whether *its own* level is clear, which is a different question from which
    level is winning. A level above it being driven is ordinary; its own level
    being occupied when it believes it released is not.
    """
    if not 1 <= level <= PRIORITY_ARRAY_LENGTH:
        raise ValueError(
            f"priority level {level} is outside 1-{PRIORITY_ARRAY_LENGTH}")
    slots = list(priority_array)
    if len(slots) != PRIORITY_ARRAY_LENGTH:
        raise ObjectReadFailed(
            f"a priority array has {PRIORITY_ARRAY_LENGTH} slots, read "
            f"{len(slots)}; refusing to judge a level from a short array")
    return _slot_is_empty(slots[level - 1])


class Client:
    """Reads against a station, addressed by device instance.

    Takes a built bacpypes3 application rather than building one, so the
    datalink stays the only thing that decides how BACnet is reached and the
    tests need no network.
    """

    def __init__(self, application: Any) -> None:
        self._app = application

    # -- Discovery -----------------------------------------------------------

    async def discover(
        self,
        low_limit: Optional[int] = None,
        high_limit: Optional[int] = None,
    ) -> list[DiscoveredDevice]:
        """Broadcast Who-Is and record what answers.

        The I-Am responses are fed back into bacpypes3's device-info cache
        explicitly. bacpypes3 populates it from unsolicited I-Am traffic too,
        but relying on that would make `_address_for` depend on whether a
        handler happened to run -- and the symptom of it not running is a
        DeviceNotFound for a device that plainly answered.
        """
        i_ams = await self._app.who_is(low_limit, high_limit)
        devices: dict[int, DiscoveredDevice] = {}
        for apdu in i_ams or ():
            instance = apdu.iAmDeviceIdentifier[1]
            self._app.device_info_cache.set_device_info(apdu)
            devices[instance] = DiscoveredDevice(
                instance=instance,
                vendor_identifier=getattr(apdu, "vendorID", None),
                max_apdu_length_accepted=getattr(
                    apdu, "maxAPDULengthAccepted", None),
                segmentation_supported=str(
                    getattr(apdu, "segmentationSupported", "")) or None,
            )
        logger.info("discovered %d device(s)", len(devices))
        return [devices[key] for key in sorted(devices)]

    def known_instances(self) -> list[int]:
        """Device instances the cache can already resolve."""
        cache = getattr(self._app.device_info_cache, "instance_cache", {})
        return sorted(cache)

    def _address_for(self, instance: int) -> Any:
        """The cached address for a device instance, as an opaque value."""
        info = self._app.device_info_cache.get_device_info(instance)
        if info is None:
            known = self.known_instances()
            raise DeviceNotFound(
                f"device {instance} is not in the device cache, so there is "
                f"no route to it. Call discover() first, or the device did "
                f"not answer Who-Is. Known instances: "
                f"{known if known else 'none'}")
        return info.device_address

    # -- Reads ---------------------------------------------------------------

    async def object_list(self, instance: int) -> list[Any]:
        """Every object identifier the device publishes."""
        return await self._app.read_object_list(
            self._address_for(instance), f"device,{instance}")

    async def read_property(
        self,
        instance: int,
        object_id: Any,
        prop: str,
        array_index: Optional[int] = None,
    ) -> Any:
        """One property of one object."""
        return await self._app.read_property(
            self._address_for(instance), object_id, prop, array_index)

    async def read_present_value(self, instance: int, object_id: Any) -> Any:
        """The value the object is presenting right now.

        Note what this does NOT tell you: which priority produced it. A point
        reading 21.5 says nothing about whether Home Assistant's level is
        winning or whether station logic above it is. That question is
        `read_priority_array` and nothing else.
        """
        return await self.read_property(instance, object_id, "present-value")

    async def read_priority_array(
        self, instance: int, object_id: Any,
    ) -> list[Any]:
        """All 16 slots, in the standard's order.

        A device that is not commandable has no priority array and raises
        rather than returning an empty list, because "no array" and "an array
        with nothing in it" mean opposite things about a write.
        """
        array = await self.read_property(
            instance, object_id, "priority-array")
        if array is None:
            raise ObjectReadFailed(
                f"object {object_id} on device {instance} returned no "
                f"priority array; it is probably not commandable, which is a "
                f"different thing from being free")
        slots = list(array)
        if len(slots) != PRIORITY_ARRAY_LENGTH:
            raise ObjectReadFailed(
                f"object {object_id} on device {instance} returned "
                f"{len(slots)} priority slots, expected "
                f"{PRIORITY_ARRAY_LENGTH}")
        return slots
