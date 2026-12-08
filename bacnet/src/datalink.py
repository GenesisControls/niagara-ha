"""Where the BACnet datalink is chosen, and the only place that knows which.

BACnet/IP today, BACnet/SC when it is available. The point of this module is
that the switch costs one config value and no code above it.

That is possible because bacpypes3 already has the seam, so this does not
invent one. An `Application` is built from a list of BACnet objects, one of
which is a **Network Port** object, and `Application.add_object` picks the link
layer from that object's `networkType` and `bacnetIPMode` (`bacpypes3/app.py`,
the `elif obj.networkType == NetworkType.ipv4` chain). Add a network type, get
a different datalink, with the network and application layers untouched.

Inventing a wrapper above the application layer would have been the obvious
mistake: BACnet/SC plugs in *below* the network layer, so an abstraction above
it would have to be torn out again to make room.

Why real objects and not JSON
-----------------------------
`Application.from_json` looks like the configuration-driven entry point and is
a trap for BACnet/IP. It builds each object with `json_to_sequence`, which sets
declared properties but never runs `NetworkPortObject.__init__(addr)` -- and
that constructor is what derives `address`, `ipAddress`, `ipSubnetMask` and
`bacnetIPMode` from a single host/prefix string. A JSON `"address"` key sets
nothing reachable, `add_object` then finds no `address` attribute, and the
application comes up with `link_layers == {}`: no error, no traffic, nothing to
grep for. So each datalink here builds a real `NetworkPortObject` with the
address passed positionally, exactly as `Application.from_args` does, and
`build_application` uses `from_object_list`.

Everything here needs a running event loop
-----------------------------------------
Not just the socket. `bacpypes3.local.object.Object.__init__` ends with
`asyncio.ensure_future(self._post_init())`, so *constructing* any local
object -- a device object, a Network Port, an analog value -- outside a
running loop schedules a task on no loop. On Python 3.12 the first offence is
only a DeprecationWarning and leaves a stray loop behind, so the failure
surfaces somewhere unrelated later. Inside Home Assistant this is free,
because everything already runs in the event loop; it is called out because
scripts and tests are where it bites.

The discipline this module exists to enforce
--------------------------------------------
Nothing above this file may mention an IP address, a port, or 47808. A BACnet
object is addressed by device instance and object identifier; how that device
is reached is this file's business. `tests/test_datalink.py` asserts it rather
than trusting it, because the leak that matters is the accidental one -- a
single `f"{host}:{port}"` in a client is enough to make BACnet/SC a rewrite.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol, Sequence, runtime_checkable

#: The default BACnet/IP port, 0xBAC0. Changeable per site: a second BACnet
#: application on one host needs its own port, because only one process may
#: bind a UDP port, and some sites run a non-standard port deliberately.
DEFAULT_PORT = 47808

#: BACnet/SC is network type 11 (`NetworkType.secureConnect` in
#: bacpypes3.basetypes). Named here so the SC datalink can describe itself
#: honestly without importing a code path that does not exist yet.
SECURE_CONNECT_NETWORK_TYPE = "secureConnect"

#: 4194303 is the "unconfigured" instance and may not be claimed.
MAX_DEVICE_INSTANCE = 4194302


class DatalinkUnavailable(RuntimeError):
    """A datalink that is understood but cannot be built with what is installed.

    Distinct from a configuration error: the configuration may be perfectly
    correct and simply ahead of the library.
    """


@runtime_checkable
class Datalink(Protocol):
    """A datalink describes one Network Port object and nothing else."""

    def network_port(self, instance: int = 1) -> Any:
        """A real `NetworkPortObject`, ready for `from_object_list`."""
        ...

    def describe(self) -> str:
        """One line for a log, with no secrets in it."""
        ...


@dataclass(frozen=True)
class DeviceIdentity:
    """Who this application says it is on the wire.

    All of it is visible to any BACnet client that reads the device object, and
    `location` and `description` are what an operator sees in a discovery list
    next to two hundred other devices. They are worth setting.

    `instance` must be unique across the whole BACnet internetwork, not just
    the subnet -- a duplicate is the classic "device appears and disappears"
    fault, because two devices answer the same Who-Is.
    """

    instance: int
    name: str
    #: 0 is ASHRAE itself. A real vendor identifier belongs here before
    #: anything ships, because other tools group devices by it.
    vendor_identifier: int = 0
    vendor_name: str = ""
    model_name: str = "niagara-ha"
    location: str = ""
    description: str = ""
    firmware_revision: str = ""
    application_software_version: str = ""
    serial_number: str = ""

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError(
                "a device needs an object-name: it must be unique across the "
                "BACnet internetwork and it is what operators see."
            )
        if not 0 <= self.instance <= MAX_DEVICE_INSTANCE:
            raise ValueError(
                f"device instance {self.instance} is outside 0.."
                f"{MAX_DEVICE_INSTANCE} (4194303 means 'unconfigured' and "
                "cannot be claimed)."
            )

    def device_object(self) -> Any:
        """The device object. Needs a running event loop (see module docs).

        Only non-empty optional properties are set, so an unset one is absent
        rather than present-and-blank -- a blank `location` reads as
        "configured, with nothing in it"."""
        from bacpypes3.local.device import DeviceObject

        optional = {
            "vendorName": self.vendor_name,
            "modelName": self.model_name,
            "location": self.location,
            "description": self.description,
            "firmwareRevision": self.firmware_revision,
            "applicationSoftwareVersion": self.application_software_version,
            "serialNumber": self.serial_number,
        }
        return DeviceObject(
            objectIdentifier=("device", self.instance),
            objectName=self.name,
            vendorIdentifier=self.vendor_identifier,
            **{key: value for key, value in optional.items() if value},
        )

    def describe(self) -> str:
        where = f"device {self.instance} {self.name!r}"
        if self.location:
            where += f" at {self.location}"
        return where


@dataclass(frozen=True)
class IPv4Datalink:
    """BACnet/IP: UDP, and broadcast for discovery.

    `address` carries the prefix length because BACnet/IP needs the broadcast
    address, and a bare host address does not determine it -- a /24 and a /16
    on the same host broadcast to different places. The port is a separate
    field so there is one place to change it:

        IPv4Datalink("192.0.2.10/24")                       # normal, 47808
        IPv4Datalink("192.0.2.10/24", port=47809)           # second app on a host
        IPv4Datalink("192.0.2.10/24", mode="foreign",       # across a subnet
                     bbmd_address="198.51.100.5")
        IPv4Datalink("192.0.2.10/24", mode="bbmd",          # be the BBMD
                     broadcast_distribution_table=("198.51.100.5",))

    The three modes are three answers to one problem: BACnet/IP discovery is a
    broadcast, and routers do not forward broadcasts.

    - **normal** -- one subnet, broadcast works, nothing to configure.
    - **foreign** -- Home Assistant is on a different subnet from the station.
      It registers with a BBMD, which then forwards broadcasts to it as
      unicast. The registration expires, so it is re-sent on a timer; if
      Home Assistant is down past the lifetime the BBMD forgets it.
    - **bbmd** -- Home Assistant *is* the forwarder for others. Each BBMD
      holds a Broadcast Distribution Table of its peers and relays broadcasts
      between subnets.

    Note the asymmetry worth knowing before choosing: a foreign device needs
    nothing configured on its own subnet but depends on a BBMD it does not
    control, while being a BBMD means every peer's BDT must list this host.
    Prefer foreign unless something actually needs Home Assistant to forward.
    """

    address: str
    port: int = DEFAULT_PORT
    network_number: int = 0
    #: "normal", "foreign" or "bbmd".
    mode: str = "normal"
    #: Required when mode is "foreign": the BBMD to register with. A bare
    #: address uses the standard port; add ":47809" for a non-standard one.
    bbmd_address: str = ""
    #: Seconds. The BBMD drops the registration if it is not renewed.
    bbmd_lifetime: int = 30
    #: Required when mode is "bbmd": the peer BBMDs to relay to. This host is
    #: added automatically, because the standard has a BBMD's own BDT include
    #: an entry for itself and a table without it is a silent misconfiguration.
    broadcast_distribution_table: Sequence[str] = ()
    #: Whether foreign devices may register with this BBMD.
    accept_foreign_registrations: bool = True

    def __post_init__(self) -> None:
        if "/" not in self.address:
            raise ValueError(
                f"address {self.address!r} has no prefix length. BACnet/IP "
                "needs it to work out the broadcast address; write it as "
                "192.0.2.10/24."
            )
        if ":" in self.address:
            raise ValueError(
                f"address {self.address!r} carries a port. Set the port "
                "field instead, so there is one place it is configured."
            )
        if not 1 <= self.port <= 65535:
            raise ValueError(f"port {self.port} is not a usable UDP port.")
        if self.mode not in ("normal", "foreign", "bbmd"):
            raise ValueError(
                f"mode {self.mode!r} is not one of 'normal', 'foreign' or "
                "'bbmd'."
            )
        if self.mode == "foreign" and not self.bbmd_address:
            raise ValueError(
                "mode 'foreign' needs bbmd_address: a foreign device "
                "registers with a BBMD so it can receive broadcasts from "
                "another subnet, and there is nothing to register with."
            )
        if self.mode == "foreign" and self.bbmd_lifetime < 1:
            raise ValueError(
                "bbmd_lifetime must be at least 1 second; the registration "
                "is renewed on this interval and 0 would never hold."
            )
        if self.mode != "bbmd" and self.broadcast_distribution_table:
            raise ValueError(
                "broadcast_distribution_table only applies to mode 'bbmd'; "
                "a foreign device has bbmd_address instead."
            )

    @property
    def bacnet_address(self) -> str:
        """What bacpypes3 wants: host, prefix length and port in one string."""
        return f"{self.address}:{self.port}"

    @property
    def host(self) -> str:
        """The address without its prefix length."""
        return self.address.split("/", 1)[0]

    def _bdt(self) -> list[str]:
        """The BDT with this host present, in configured order."""
        own = f"{self.host}:{self.port}"
        entries = [
            entry if ":" in entry else f"{entry}:{self.port}"
            for entry in self.broadcast_distribution_table
        ]
        return entries if own in entries else [own, *entries]

    def network_port(self, instance: int = 1) -> Any:
        """Needs a running event loop (see module docs)."""
        from bacpypes3.basetypes import BDTEntry, HostNPort, IPMode
        from bacpypes3.local.networkport import NetworkPortObject

        # Positionally, as `Application.from_args` does: this constructor is
        # what derives address, ipAddress, ipSubnetMask and bacnetIPMode. A
        # keyword would leave the object looking configured and bind nothing.
        port = NetworkPortObject(
            self.bacnet_address,
            objectIdentifier=("network-port", instance),
            objectName=f"BACnet/IP-{instance}",
            networkNumber=self.network_number,
            networkNumberQuality="configured" if self.network_number else "unknown",
        )

        if self.mode == "foreign":
            port.bacnetIPMode = IPMode.foreign
            port.fdBBMDAddress = HostNPort(self.bbmd_address)
            port.fdSubscriptionLifetime = self.bbmd_lifetime
        elif self.mode == "bbmd":
            port.bacnetIPMode = IPMode.bbmd
            port.bbmdAcceptFDRegistrations = self.accept_foreign_registrations
            port.bbmdForeignDeviceTable = []
            port.bbmdBroadcastDistributionTable = [
                BDTEntry(entry) for entry in self._bdt()
            ]

        return port

    def describe(self) -> str:
        where = f"BACnet/IP {self.bacnet_address}"
        if self.mode == "foreign":
            where += (
                f", foreign device registered with {self.bbmd_address}"
                f" every {self.bbmd_lifetime}s"
            )
        elif self.mode == "bbmd":
            peers = len(self._bdt()) - 1
            where += f", BBMD with {peers} peer(s)"
            if not self.accept_foreign_registrations:
                where += ", foreign registrations refused"
        if self.network_number:
            where += f", network {self.network_number}"
        return where + " -- unauthenticated and unencrypted"


@dataclass(frozen=True)
class SecureConnectDatalink:
    """BACnet/SC: WebSocket over TLS 1.3, hub and spoke, no broadcast.

    Configurable now and deliberately not buildable yet, so a site can be
    described correctly before the library catches up and the switch is a
    config change rather than a port.

    What is actually installed, read from bacpypes3 0.1.1 rather than from its
    release notes:

    - `sc/bvll.py` -- the SC BVLL message codecs. Present, complete-looking.
    - `sc/service.py` -- `SCHubClient`, `SCDirectConnectClient`,
      `SCNodeSwitch`, the service access points, and a `WebSocketClient`
      whose `**kwargs` reach `websockets.connect`, so a TLS context with
      client certificates can already be passed through. Present.
    - `sc/link.py` -- **absent.** `ipv4/` has one; there is no link layer for
      the network service access point to bind.
    - a `secureConnect` branch in `app.py` -- **absent.** `NetworkType`
      defines `secureConnect = 11`, and nothing dispatches on it.
    - TLS on the *serving* side -- **absent.** `websockets.serve` is called
      with no `ssl=` and no kwargs forwarded, so hosting a hub cannot be
      encrypted.

    So the node role (connecting out to a hub) is the near one: it needs the
    link layer and the app wiring, and the certificate plumbing is already
    reachable. Hosting a hub additionally needs TLS on the server side.

    Tracking https://github.com/JoelBender/BACpypes3/pull/149 (open since
    2026-07-03), which adds the hub connector, the connect handshake and the
    link layer.

    One thing SC does NOT provide, lest this class look like the answer to
    more than it is: **authentication and encryption, not authorization**. An
    authenticated SC node may still write priority 1 to anything. Write
    policy stays a separate concern under either datalink.
    """

    #: The hub to connect out to, e.g. "wss://192.0.2.10:443/hub". The path
    #: must match what the hub is configured with.
    hub_uri: str
    #: This node's operational certificate and key, and the CA to trust.
    #: These ARE the authentication in BACnet/SC -- there is no password.
    certificate: str = ""
    private_key: str = ""
    ca_certificate: str = ""
    failover_hub_uri: str = ""
    network_number: int = 0

    def network_port(self, instance: int = 1) -> Any:
        raise DatalinkUnavailable(
            "BACnet/SC cannot be built with bacpypes3 0.1.1: it ships the SC "
            "message codecs and hub client, but no sc/link.py link layer and "
            "no secureConnect branch in app.py, so there is nothing for the "
            "network layer to bind to. Hosting a hub would additionally need "
            "TLS on websockets.serve, which is called without it.\n"
            "Watch https://github.com/JoelBender/BACpypes3/pull/149 .\n"
            "Use IPv4Datalink until then, and treat its segment as a trust "
            "boundary: BACnet/IP has no authentication at all."
        )

    def describe(self) -> str:
        where = f"BACnet/SC node to {self.hub_uri}"
        if self.failover_hub_uri:
            where += f" (failover {self.failover_hub_uri})"
        # Never the key, and not the certificate body either.
        return where + (
            ", TLS 1.3 with a client certificate"
            if self.certificate else ", NO client certificate configured"
        )


@dataclass
class ApplicationSpec:
    """Everything needed to stand up one BACnet application.

    `objects` is whatever this node publishes -- the server half's analog and
    binary values, as constructed bacpypes3 objects. Empty is valid and means
    client-only: discover, read and write other devices while publishing
    nothing but a device object.
    """

    identity: DeviceIdentity
    datalink: Datalink
    objects: Iterable[Any] = field(default_factory=tuple)

    def object_list(self) -> list[Any]:
        """The object list `Application.from_object_list` takes.

        Needs a running event loop (see module docs).

        Device object first by convention and for readability --
        `from_object_list` scans for it rather than relying on position, so
        this is not load-bearing and should not be treated as if it were.
        """
        return [
            self.identity.device_object(),
            self.datalink.network_port(),
            *self.objects,
        ]

    def describe(self) -> str:
        return f"{self.identity.describe()} on {self.datalink.describe()}"


def build_application(spec: ApplicationSpec) -> Any:
    """The one place an Application is created.

    **Requires a running asyncio event loop.** The link layer opens its UDP
    endpoint through `asyncio.get_running_loop()`, so calling this from
    synchronous code raises `RuntimeError: no running event loop` from deep
    inside bacpypes3 rather than anywhere that names the cause.

    bacpypes3 is imported here rather than at module scope so this module can
    be imported, and its configuration validated, without bacpypes3 present --
    which is what lets the configuration tests run anywhere.
    """
    from bacpypes3.app import Application

    return Application.from_object_list(spec.object_list())
