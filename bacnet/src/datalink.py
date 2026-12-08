"""Where the BACnet datalink is chosen, and the only place that knows which.

BACnet/IP today, BACnet/SC when it is available. The point of this module is
that the switch costs one config value and no code above it.

That is possible because bacpypes3 already has the seam, so this does not
invent one. An `Application` is built from a list of BACnet objects, one of
which is a **Network Port** object, and `Application.add_object` chooses the
link layer from that object's `networkType` and `bacnetIPMode`
(`bacpypes3/app.py`, the `elif obj.networkType == NetworkType.ipv4` chain).
Add a network type, get a different datalink, with the network and application
layers untouched.

Inventing a wrapper above the application layer would have been the obvious
mistake: BACnet/SC plugs in *below* the network layer, so an abstraction above
it would have to be torn out again to make room.

Why real objects and not JSON
-----------------------------
`Application.from_json` looks like the configuration-driven entry point and is
a trap for BACnet/IP. It builds each object with `json_to_sequence`, which sets
declared properties but never runs `NetworkPortObject.__init__(addr)` -- and
that constructor is what fills in `protocolLevel`, `networkType`, `ipAddress`,
`ipSubnetMask`, `bacnetIPUDPPort` and `bacnetIPMode` from a single host/prefix
string (`bacpypes3/local/networkport.py`, the `default_kwargs` block).

The symptom is an application with `link_layers == {}`: no error, no traffic,
nothing to grep for. The cause is the *first* line of the dispatch,
`app.py:615`::

    if obj.protocolLevel != ProtocolLevel.bacnetApplication:
        pass

A JSON-built object has `protocolLevel` unset, so it takes that silent `pass`
and no link layer is ever considered. (It never reaches the address at all --
`address` is a property on `NetworkPortObject` that raises `TypeError` when
`ipAddress` is None, which is a different failure.) So each datalink here
builds a real `NetworkPortObject` with the address passed **positionally**,
exactly as `Application.from_args` does, and `build_application` uses
`from_object_list`.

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

Configuration is validated without bacpypes3
--------------------------------------------
Every check in `__post_init__` uses the standard library only, so a
configuration can be validated at config-flow time, before any object exists
and without an event loop. That is deliberate: a bad address should be a
config error with a sentence explaining it, not a `NetmaskValueError` out of a
library five frames down, or -- worse -- a `NotImplementedError` raised inside
`add_object` where this module cannot catch it.

The discipline this module exists to enforce
--------------------------------------------
Nothing above this file may mention an IP address, a port, or 47808. A BACnet
object is addressed by device instance and object identifier; how that device
is reached is this file's business. `tests/test_datalink.py` asserts it rather
than trusting it, because the leak that matters is the accidental one -- a
single ``f"{host}:{port}"`` in a client is enough to make BACnet/SC a rewrite.
"""

from __future__ import annotations

import ipaddress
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

#: 65535 is reserved by ASHRAE 135; 0 means "this network, number unknown".
MAX_NETWORK_NUMBER = 65534

#: `fdSubscriptionLifetime` is an Unsigned16 (`bacpypes3/object.py`).
MAX_BBMD_LIFETIME = 65535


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


def _parse_peer(entry: str, default_port: int, what: str) -> tuple[str, int]:
    """A literal IPv4 address with an optional `:port`, validated here.

    Hostnames are refused, and that is not this module being fussy.
    bacpypes3's `HostNPort` raises `NotImplementedError("HostNPort by name")`
    (`basetypes.py`) -- and it raises it from inside `Application.add_object`,
    where nothing in this module can catch it and the traceback names neither
    the setting nor the value. A sentence here is worth more than that.
    """
    text = entry.strip()
    if not text:
        raise ValueError(f"{what} is empty.")

    host, _, port_text = text.rpartition(":")
    if not host:
        host, port = text, default_port
    else:
        try:
            port = int(port_text)
        except ValueError:
            raise ValueError(
                f"{what} {entry!r} has a port that is not a number."
            ) from None

    if not 1 <= port <= 65535:
        raise ValueError(f"{what} {entry!r} has a port outside 1..65535.")

    try:
        ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        raise ValueError(
            f"{what} {entry!r} is not a literal IPv4 address. bacpypes3 "
            "cannot resolve names here -- it raises NotImplementedError "
            "('HostNPort by name') from inside the application build -- so "
            "give the address, e.g. 198.51.100.5 or 198.51.100.5:47809."
        ) from None

    return host, port


@dataclass(frozen=True)
class DeviceIdentity:
    """Who this application says it is on the wire.

    All of it is visible to any BACnet client that reads the device object, and
    `location` and `description` are what an operator sees in a discovery list
    next to two hundred other devices. They are worth setting.

    `instance` must be unique across the whole BACnet internetwork, not just
    the subnet -- a duplicate is the classic "device appears and disappears"
    fault, because two devices answer the same Who-Is.

    On which fields are genuinely optional, because this is easy to get wrong:
    `location`, `description` and `serial_number` really are absent when
    unset. The others are **not** -- `bacpypes3.local.device.DeviceObject`
    carries class defaults for `vendorName` ("BACpypes"), `modelName` ("N/A"),
    `firmwareRevision` ("N/A") and `applicationSoftwareVersion` ("1.0"), so
    leaving one unset accepts the library's value rather than omitting the
    property. In particular the default identity is self-contradictory on the
    wire: `vendor_identifier` 0 is ASHRAE while `vendorName` reads
    "BACpypes". Set a real vendor identifier and name before anything ships;
    other tools group devices by them.
    """

    instance: int
    name: str
    #: 0 is ASHRAE itself. A real vendor identifier belongs here before
    #: anything ships. Note bacpypes3's own `Application.from_args` refuses 0
    #: outright ("missing vendor info"); `from_object_list`, which this module
    #: uses, does not -- which is the only reason 0 works at all.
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

        Only non-empty values are passed, so `location`, `description` and
        `serial_number` are absent when unset -- a blank `location` reads as
        "configured, with nothing in it". For the four properties that carry
        library defaults, omitting one accepts bacpypes3's value; see the class
        docstring.
        """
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
        if not self.vendor_identifier:
            where += " [vendor identifier 0 -- set a real one before shipping]"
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
      unicast. bacpypes3 renews the registration on the lifetime by itself
      (`BIPForeign._start_tracking_registration`), so nothing above here has
      to drive it -- but see `close_application`, because nothing tears it
      down by itself either.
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
    #: Required when mode is "foreign", and refused otherwise: the BBMD to
    #: register with. A bare address uses this datalink's port; add ":47809"
    #: for a different one.
    bbmd_address: str = ""
    #: Seconds. The BBMD drops the registration if it is not renewed.
    bbmd_lifetime: int = 30
    #: Required when mode is "bbmd", and refused otherwise: the peer BBMDs to
    #: relay to. This host is added automatically -- the standard needs a
    #: BBMD's own BDT to contain an entry for itself, and `ipv4/service.py`
    #: only re-broadcasts a forwarded message locally `if self.bbmdAddress in
    #: self.bbmdBDT`, so a table without it is accepted by everything and then
    #: quietly fails to relay.
    broadcast_distribution_table: Sequence[str] = ()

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

        # Parsed here, with the standard library, so a bad address is a config
        # error rather than a NetmaskValueError from inside the library at
        # build time.
        try:
            interface = ipaddress.ip_interface(self.address)
        except ValueError as err:
            raise ValueError(
                f"address {self.address!r} is not a valid IPv4 "
                f"address/prefix: {err}"
            ) from None
        if not isinstance(interface, ipaddress.IPv4Interface):
            raise ValueError(
                f"address {self.address!r} is not IPv4. BACnet/IP is IPv4; "
                "bacpypes3 raises NotImplementedError for IPv6."
            )
        if interface.network.prefixlen >= 31:
            # /31 and /32 build cleanly and then cannot broadcast at all:
            # `ipv4/__init__.py` skips the broadcast listener when the
            # broadcast tuple equals the host tuple, leaving
            # `broadcast_address` None, and the first Who-Is raises
            # RuntimeError("no broadcast") from inside an asyncio task. That
            # is the exact class of silent failure the prefix length is
            # required to prevent, so it is refused here.
            raise ValueError(
                f"address {self.address!r} has a /"
                f"{interface.network.prefixlen} prefix, which leaves no "
                "broadcast address. BACnet/IP discovery is a broadcast, so "
                "this would bind successfully and then never discover "
                "anything. Use a real subnet prefix, e.g. /24."
            )

        if self.mode not in ("normal", "foreign", "bbmd"):
            raise ValueError(
                f"mode {self.mode!r} is not one of 'normal', 'foreign' or "
                "'bbmd'."
            )
        if not 0 <= self.network_number <= MAX_NETWORK_NUMBER:
            raise ValueError(
                f"network_number {self.network_number} is outside 0.."
                f"{MAX_NETWORK_NUMBER} (0 means 'this network, number "
                "unknown'; 65535 is reserved)."
            )

        if self.mode == "foreign":
            if not self.bbmd_address:
                raise ValueError(
                    "mode 'foreign' needs bbmd_address: a foreign device "
                    "registers with a BBMD so it can receive broadcasts from "
                    "another subnet, and there is nothing to register with."
                )
            _parse_peer(self.bbmd_address, self.port, "bbmd_address")
            if not 1 <= self.bbmd_lifetime <= MAX_BBMD_LIFETIME:
                raise ValueError(
                    f"bbmd_lifetime {self.bbmd_lifetime} is outside 1.."
                    f"{MAX_BBMD_LIFETIME} seconds. The registration is "
                    "renewed on this interval, so 0 would never hold, and "
                    "the property is an Unsigned16."
                )
        elif self.bbmd_address:
            # Symmetric with the BDT check below. Someone who forgot
            # mode="foreign" would otherwise get a normal device that never
            # registers, with no error and nothing in describe() to show it.
            raise ValueError(
                "bbmd_address only applies to mode 'foreign'. A BBMD lists "
                "its peers in broadcast_distribution_table instead; did you "
                "mean mode='foreign'?"
            )

        if self.mode == "bbmd":
            for entry in self.broadcast_distribution_table:
                _parse_peer(entry, self.port, "a broadcast_distribution_table entry")
        elif self.broadcast_distribution_table:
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
        """The BDT with this host present exactly once, in configured order.

        Compared as parsed (host, port) pairs rather than as strings: a self
        entry written "192.0.2.10/24" and one written "192.0.2.10" are the
        same peer, and a string compare would list both. The link layer
        tolerates that (`BIPBBMD.add_peer` dedups by address), but the
        `bbmdBroadcastDistributionTable` property is what remote peers read
        back, and a duplicate there carries two different broadcast masks.
        """
        own = (self.host, self.port)
        entries: list[str] = []
        seen: set[tuple[str, int]] = set()
        for entry in self.broadcast_distribution_table:
            parsed = _parse_peer(entry, self.port, "a BDT entry")
            if parsed in seen:
                continue
            seen.add(parsed)
            entries.append(f"{parsed[0]}:{parsed[1]}")
        if own in seen:
            return entries
        return [f"{own[0]}:{own[1]}", *entries]

    def network_port(self, instance: int = 1) -> Any:
        """Needs a running event loop (see module docs)."""
        from bacpypes3.basetypes import BDTEntry, HostNPort, IPMode
        from bacpypes3.local.networkport import NetworkPortObject

        # Positionally, as `Application.from_args` does: this constructor is
        # what fills in protocolLevel, networkType, ipAddress, ipSubnetMask,
        # bacnetIPUDPPort and bacnetIPMode. A keyword would leave the object
        # looking configured and bind nothing -- see the module docstring.
        port = NetworkPortObject(
            self.bacnet_address,
            objectIdentifier=("network-port", instance),
            objectName=f"BACnet/IP-{instance}",
            networkNumber=self.network_number,
            networkNumberQuality="configured" if self.network_number else "unknown",
        )

        if self.mode == "normal":
            # The constructor already defaults to normal. Set it anyway: this
            # module's whole failure mode is an object that looks configured
            # and binds nothing, and relying on a library default for the
            # value that selects the link layer is one upstream change away
            # from exactly that.
            port.bacnetIPMode = IPMode.normal
        elif self.mode == "foreign":
            port.bacnetIPMode = IPMode.foreign
            port.fdBBMDAddress = HostNPort(self.bbmd_address)
            port.fdSubscriptionLifetime = self.bbmd_lifetime
        elif self.mode == "bbmd":
            port.bacnetIPMode = IPMode.bbmd
            # Set for completeness, but note they are a snapshot: the live
            # tables live on the link layer (`BIPBBMD.bbmdFDT` / `bbmdBDT`)
            # and bacpypes3 never writes back to this object, so a remote
            # Read-Property of the foreign device table always returns [].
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
                f", renewed every {self.bbmd_lifetime}s"
            )
        elif self.mode == "bbmd":
            peers = len(self._bdt()) - 1
            where += f", BBMD with {peers} peer(s)"
            if not peers:
                where += " (relays to nobody; it only serves foreign devices)"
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
      defines `secureConnect = 11`, and `add_object` ends in
      `raise NotImplementedError(f"{obj.networkType}")`.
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

    def __post_init__(self) -> None:
        for label, uri in (("hub_uri", self.hub_uri),
                           ("failover_hub_uri", self.failover_hub_uri)):
            if label == "hub_uri" and not uri.strip():
                raise ValueError("hub_uri is required: a BACnet/SC node "
                                 "connects out to a hub.")
            if not uri:
                continue
            if uri.startswith("ws://"):
                raise ValueError(
                    f"{label} {uri!r} is plain ws://. BACnet/SC is defined "
                    "over TLS, and the certificate is the only "
                    "authentication there is, so an unencrypted hub "
                    "connection is not a degraded mode -- it is no security "
                    "at all. Use wss://."
                )
            if not uri.startswith("wss://"):
                raise ValueError(f"{label} {uri!r} must be a wss:// URI.")
        if not 0 <= self.network_number <= MAX_NETWORK_NUMBER:
            raise ValueError(
                f"network_number {self.network_number} is outside 0.."
                f"{MAX_NETWORK_NUMBER}."
            )

    def network_port(self, instance: int = 1) -> Any:
        raise DatalinkUnavailable(
            "BACnet/SC cannot be built with bacpypes3 0.1.1: it ships the SC "
            "message codecs and hub client, but no sc/link.py link layer and "
            f"no {SECURE_CONNECT_NETWORK_TYPE} branch in app.py, so there is "
            "nothing for the network layer to bind to. Hosting a hub would "
            "additionally need TLS on websockets.serve, which is called "
            "without it.\n"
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

    **Requires a running asyncio event loop**, both to open the UDP endpoint
    and to construct the objects at all (see module docs). Called from
    synchronous code it raises `RuntimeError` from deep inside bacpypes3,
    naming asyncio rather than anything in this project.

    Pair every call with `close_application`, not `Application.close`.

    bacpypes3 is imported here rather than at module scope so this module can
    be imported, and its configuration validated, without bacpypes3 present --
    which is what lets the configuration tests run anywhere.
    """
    from bacpypes3.app import Application

    return Application.from_object_list(spec.object_list())


def close_application(app: Any) -> None:
    """Shut an application down without leaving timers or registrations behind.

    `Application.close` only closes each link layer's socket, and a link
    layer's `close` is only `self.server.close()`. What it does *not* do:

    - **Foreign mode:** it never calls `BIPForeign.unregister`, so the
      re-registration callback stays scheduled and keeps firing. In Home
      Assistant a config reload would leak one of those per reload. The
      registration also stays live on the BBMD, which goes on unicasting
      broadcasts to a listener that has gone away until the lifetime lapses.
    - **BBMD mode:** it never cancels `_fdt_clock_handle`, the one-second
      foreign-device-table clock, which likewise keeps firing.

    So this is the teardown half of the seam. A module whose job is to be the
    single place that knows how BACnet is reached should own the shutdown path
    too, rather than leaving each caller to know these two details.
    """
    for link_layer in list(getattr(app, "link_layers", {}).values()):
        unregister = getattr(link_layer, "unregister", None)
        if callable(unregister):
            try:
                unregister()
            except Exception:  # noqa: BLE001 - teardown must not raise
                pass
        handle = getattr(link_layer, "_fdt_clock_handle", None)
        if handle is not None:
            handle.cancel()
    app.close()
