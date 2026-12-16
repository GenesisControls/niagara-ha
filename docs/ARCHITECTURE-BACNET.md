# BACnet architecture, and where BACnet/SC plugs in

Why BACnet rather than oBIX is settled in
[DECISION-TRANSPORT.md](DECISION-TRANSPORT.md): oBIX export is not licensed on
this station and BACnet is. This document records **how** the BACnet side is
put together, and specifically what has to stay true for BACnet/SC to arrive
as a configuration change rather than a rewrite.

Status is marked throughout, because most of this is not built yet and a
document that reads as though it were would be worse than no document.

| | status |
|---|---|
| Datalink seam, BACnet/IP, three modes | **built, 77 tests** |
| Device identity | **built** |
| BACnet/SC | configurable, deliberately not buildable — blocked on the library |
| Client half: discover, read, priority array | **built, 26 tests** |
| Client half: write at a priority, relinquish, COV | not started |
| Server half (publish HA entities as objects) | not started |
| Schedules, histories, alarm recipients | **evaluated, not started** — see [DECISION-SCHEDULES-TRENDS-ALARMS.md](DECISION-SCHEDULES-TRENDS-ALARMS.md) |

## The seam

`bacnet/src/datalink.py` is the only module that knows how BACnet is reached.
Everything above it addresses a device by **instance number** and an object by
**object identifier**. No module above it may mention an IP address, a port,
or 47808.

That rule is not a convention here — `bacnet/tests/test_datalink.py` reads the
source of every module above `datalink.py` and fails on a match, and a further
test plants a leak to prove the guard still catches one. The reason for the
severity is that BACnet/SC replaces the datalink *below* the network layer, so
a single `f"{host}:{port}"` in a client turns a config change into a port.

### The seam is bacpypes3's, not ours

This is worth stating because the obvious design is wrong. An `Application` is
built from a list of BACnet objects, one of which is a **Network Port** object,
and `Application.add_object` chooses the link layer from that object's
`networkType` and `bacnetIPMode` (`bacpypes3/app.py`, the
`elif obj.networkType == NetworkType.ipv4` chain). Adding a network type gets a
different datalink with the network and application layers untouched.

So there is deliberately **no** abstraction wrapping the application layer. One
would have had to be torn out again to make room, because SC goes underneath.

### The trap, recorded because it cost real time

`Application.from_json` looks like the configuration-driven entry point and
**silently does not work for BACnet/IP**. It builds each object with
`json_to_sequence`, which sets declared properties but never runs
`NetworkPortObject.__init__(addr)` — and that constructor is what derives
`address`, `ipAddress`, `ipSubnetMask` and `bacnetIPMode` from a single
host/prefix string.

The symptom is an application with `link_layers == {}`: no exception, no
traffic, nothing to grep for. The cause is the **first** line of the dispatch,
`app.py:615`:

```python
if obj.protocolLevel != ProtocolLevel.bacnetApplication:
    pass
```

A JSON-built object has `protocolLevel` unset, so it takes that silent `pass`
and no link layer is ever considered. It never reaches the address at all --
worth being precise about, because an earlier version of this document said
the dispatch failed on a missing `address` attribute, and that was wrong. The
conclusion held and the mechanism did not, which matters when the paragraph is
the whole justification for the module's design.

Each datalink here builds a real `NetworkPortObject` with the address passed
**positionally**, exactly as `Application.from_args` does, and
`build_application` uses `from_object_list`. The tests assert the link layer's
presence and its concrete type rather than comparing configuration, because
configuration that looks right and binds nothing is the failure mode.

### Everything needs a running event loop

Not only the socket. `bacpypes3.local.object.Object.__init__` ends with
`asyncio.ensure_future(self._post_init())`, so merely **constructing** any
local object — a device object, a Network Port, an analog value — outside a
running loop schedules a task on no loop. On Python 3.12 the first offence is
only a `DeprecationWarning` and leaves a stray loop behind, so the failure
surfaces somewhere unrelated later.

Inside Home Assistant this costs nothing, because everything already runs in
the event loop. It is called out because scripts and tests are where it bites.

## BACnet/IP: three modes, one problem

BACnet/IP discovery is a broadcast (Who-Is / I-Am), and routers do not forward
broadcasts. The three modes are three answers to that.

```python
IPv4Datalink("192.0.2.10/24")                      # normal
IPv4Datalink("192.0.2.10/24", port=47809)          # second app on one host
IPv4Datalink("192.0.2.10/24", mode="foreign",      # across a subnet
             bbmd_address="198.51.100.5")
IPv4Datalink("192.0.2.10/24", mode="bbmd",         # be the forwarder
             broadcast_distribution_table=("198.51.100.5",))
```

- **normal** — one subnet, broadcast works, nothing to configure.
- **foreign** — Home Assistant is on a different subnet from the station. It
  registers with a BBMD, which forwards broadcasts to it as unicast. The
  registration expires and must be renewed; if Home Assistant is down past the
  lifetime, the BBMD forgets it.
- **bbmd** — Home Assistant *is* the forwarder. Each BBMD holds a Broadcast
  Distribution Table of its peers.

The asymmetry matters when choosing. A foreign device needs nothing configured
on its own subnet but depends on a BBMD it does not control; being a BBMD means
every peer's BDT has to list this host, which is a change on equipment someone
else owns. **Prefer foreign** unless something genuinely needs Home Assistant
to forward.

A BBMD's own BDT gets an entry for itself automatically. The standard requires
it, and a table without it is accepted by everything and then quietly fails to
relay — so it is added here rather than left to whoever writes the config.

### Why the port is its own field

`bacpypes3` takes host, prefix length and port as one string, so the port could
be configured in two places and disagree. It is a separate field, and a port
inside the address string is refused. The prefix length is required and not
defaulted, because BACnet/IP needs the broadcast address and a bare host
address does not determine it — a /24 and a /16 broadcast to different places,
which would mean discovery that works on one site and not the next for a reason
nobody would look for.

## Device identity

Configurable throughout: instance, name, location, description, vendor
identifier and name, model, firmware revision, application software version,
serial number. An unset field is left **absent** rather than present-and-blank,
because a blank `location` reads to an operator as "somebody configured this
and left it empty".

Two of these are not cosmetic:

- **`instance` must be unique across the whole BACnet internetwork**, not just
  the subnet. A duplicate is the classic appears-and-disappears fault, because
  two devices answer the same Who-Is. 4194303 means "unconfigured" and is
  refused.
- **`location` and `description`** are what an operator sees next to two
  hundred other devices in a discovery list.

`vendor_identifier` still defaults to 0, which is ASHRAE itself. A real
identifier belongs there before anything ships, because other tools group
devices by it.

## Where BACnet/SC plugs in

`SecureConnectDatalink` is **configurable now and deliberately not buildable**,
so a site can be described correctly before the library catches up. Calling
`network_port()` raises `DatalinkUnavailable` with the reason, the missing
pieces, the upstream PR to watch, and what to do meanwhile — because a bare
failure would read as a bug in this code rather than a gap in the library.

What bacpypes3 0.1.1 actually ships, read from the installed source rather than
from release notes:

| piece | state |
|---|---|
| `sc/bvll.py` — SC BVLL message codecs | present |
| `sc/service.py` — hub client, direct connect, node switch | present |
| TLS client certificates through `websockets.connect` `**kwargs` | reachable |
| `sc/link.py` — the link layer | **absent** |
| a `secureConnect` branch in `app.py` | **absent** |
| TLS on the serving side (`websockets.serve` has no `ssl=`) | **absent** |

So the **node** role — connecting out to a hub — is the near one: it needs the
link layer and the app wiring, and the certificate plumbing is already
reachable. **Hosting a hub** additionally needs TLS on the server side.

Tracking [BACpypes3 PR #149](https://github.com/JoelBender/BACpypes3/pull/149).

When it lands, the work is: construct an SC Network Port object with
`networkType = secureConnect`, and nothing above `datalink.py` changes. That is
the whole point of the module.

### What SC does not fix

SC provides **authentication and encryption, not authorization**. An
authenticated SC node may still write priority 1 to anything. Write policy
stays a separate concern under either datalink — and the IRM controllers do not
speak SC at all, so SC would secure the Home Assistant-to-station hop and no
part of the building.

Until then, **the BACnet/IP segment is a trust boundary**. BACnet/IP has no
authentication and no encryption: any host on the subnet can write any
commandable object at any priority. The safety rules in this project protect
against *our own bugs*; they are not a security control. Network segmentation
is the only real one.

## Still to build

### Client half, the rest of it
Discovery (Who-Is / I-Am), ReadProperty and the priority-array read are built,
in `bacnet/src/client.py`. What is left is WriteProperty at a configured
priority, relinquish by writing Null, and COV subscriptions instead of polling.

Two things the read path settled, worth not re-deriving:

**Addressing stays inside the seam without an abstraction.** bacpypes3's
`read_property` and `write_property` both take an address, which is exactly
what must not appear above `datalink.py`. The client takes a device *instance*
and resolves it through bacpypes3's own `DeviceInfoCache`, so the address is
never built here -- it arrives as an opaque value from an I-Am and goes
straight back to the library. `discover` feeds that cache explicitly rather
than relying on the unsolicited-I-Am handler, because the symptom of the
handler not having run is a "device not found" for a device that answered.

**An empty priority slot is falsy.** `PriorityValue(null=())` -- the
prototype bacpypes3 fills a `PriorityArray` with -- has `null == ()`, while an
occupied slot has `null is None`. So `if slot.null:` is wrong in the dangerous
direction: every empty slot reads as occupied, level 1 always looks like it is
driving, and Home Assistant concludes a safety level took the point when
nothing holds it. `test_client.py` pins this against real `PriorityValue`
objects, not a stand-in, so the library cannot quietly invert it.

### Server half
Publish Home Assistant entities as BACnet objects: answer Who-Is with I-Am,
serve an object list, ReadProperty / ReadPropertyMultiple, accept WriteProperty
into a real priority array, and serve COV subscriptions.

This is the substantial half, and making Home Assistant the server has a
licensing benefit worth remembering: the station then only ever acts as a
*client*, which every JACE can do, so no `export=true` feature is needed on the
station at all.

### Schedules, trends and alarms
Evaluated, with the verdicts and build order in
[DECISION-SCHEDULES-TRENDS-ALARMS.md](DECISION-SCHEDULES-TRENDS-ALARMS.md).
In short: build trend **import** first, then the two event-notification
handlers plus `GetEventInformation` polling, then schedule read and migrate.
Do not build trend export, and defer a schedule editing UI indefinitely — no
Home Assistant concept can represent a BACnet schedule, so that is a frontend
project that dwarfs the BACnet work.

Two findings from that evaluation change things here.

**Registering as an alarm recipient today would be worse than not doing it.**
bacpypes3 has no `do_ConfirmedEventNotificationRequest` and no
`do_UnconfirmedEventNotificationRequest`, so a confirmed notification raises
`UnrecognizedService` and **sends a RejectPDU back to the device**, which logs
a failed recipient; an unconfirmed one is dropped silently. The handlers come
before the registration, not after.

**There is a second reason to want BACnet/SC**, independent of encryption.
Receiving notifications means being a server at a stable address on UDP/47808,
which NAT breaks. The foreign-device and BBMD modes above are one answer; SC is
hub-based and outbound-only, and Niagara 4.14 claims B-SCHUB.

## Two decisions still open

1. **Which priority level, and how a stuck hold is recovered.** The level is
   the same answer as under oBIX: below station logic, so 14 or 15. Levels 1
   and 2 are life safety and must never be written. The recovery question is
   new — BACnet has no timed override, so a priority written stays written
   until something writes Null. If Home Assistant dies holding 14, it holds
   until someone notices. Mitigation is engineering, not protocol: either Home
   Assistant refreshes its holds on an interval and the station releases on
   comm loss, or the station carries a per-point watchdog. Note this is a
   *recovery* problem and not a safety one, because a hold at 14 still sits
   below station logic and cannot break the building.
2. **Whether the server half is adopted or written.** Two candidate projects
   exist; both default to write priorities that are wrong for this design — 8
   is where station logic lives and 16 sits below the relinquish default — so
   neither is usable as shipped without changing that.
