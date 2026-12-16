# oBIX or BACnet — the transport decision

**Supersedes [DECISION.md](DECISION.md) (oBIX export table, settled 2026-12-07).**
That record was sound on its own terms and is kept as it stands, because the
reasoning still holds wherever oBIX export is licensed. It is not licensed
here.

## The short version

| | oBIX | BACnet |
|---|---|---|
| Licensed on this JACE | **no** | **yes** |
| Transport | HTTPS, TCP, routable | UDP 47808, broadcast discovery |
| Authentication | HTTP Basic per user, over TLS | **none** on /IP; TLS 1.3 + certs on /SC, not yet usable from Python |
| Priority array | Niagara's, via a reserved export input | **native and standard** |
| Self-expiring hold | **yes** (`override` with a duration) | **no** |
| Release | `auto` op | write Null at the priority |
| Change notification | Watch service (HTTP long poll) | **COV subscription** |
| Histories and alarms | same protocol, same connection | Trend Log / intrinsic reporting, painful |
| Reach beyond Niagara | effectively none | **the industry standard** |
| HA client state | **built, 1,517 lines, tested** | to build or adopt |

**Decision: BACnet.** Not because it is the better protocol — on two axes it
is clearly worse — but because oBIX export is not licensed on this station,
and that is dispositive. Everything else is secondary to a protocol that
cannot be switched on.

## Where oBIX is genuinely better

These are not consolations. They are real regressions to accept knowingly.

### Security — the significant one

oBIX runs over HTTPS with per-user HTTP Basic authentication. BACnet/IP has
**no authentication and no encryption**. Any host on the subnet can write to
any commandable object at any priority, including priority 1.

That changes what the safety design is *for*. The `writer.py` guards — never
level 1 or 2, level range checks, read-back classification — protect against
**our own bugs**. They are not a security control, and under BACnet they
protect nobody from anyone else. With oBIX, authentication at least decided
who could write at all.

So moving to BACnet makes **network segmentation the only real control**. The
VLAN carrying BACnet/IP is now a trust boundary, and it must be treated as
one. BACnet/SC adds TLS, but it is a different datalink, new, and not what
the IRM controllers speak.

### No self-expiring hold

Niagara's `override` carries a duration and the station releases the level
when it lapses. That is why [DECISION.md](DECISION.md) could drop the
dead-man timer: a hold survived Home Assistant being restarted, upgraded or
disconnected, and expired on its own regardless.

BACnet has no timed override at the protocol level. A priority written stays
written until something writes Null to it. If Home Assistant dies holding
priority 14, it holds **until someone notices**.

Mitigation is engineering, not protocol: either Home Assistant refreshes its
holds on an interval and the station releases on comm loss, or the station
carries a per-point watchdog. Both are station-side work that oBIX made
unnecessary. Note this is a *recovery* problem, not a safety one — a stuck
hold at 14 still sits below station logic and cannot break the building — but
it is a real operational regression.

### Transport

HTTPS routes. It crosses subnets, traverses NAT, works down a VPN or the
existing JACE tunnel, uses one TCP port, and needs no broadcast.

BACnet/IP needs UDP 47808 and relies on broadcast for discovery (Who-Is /
I-Am). It does not cross subnets without a BBMD, and only one process per
host may bind the port. For a remotely connected site this is the harder
proposition by some distance.

### One protocol for everything

oBIX carried reads, writes, histories and alarms over one connection with one
credential. BACnet does reads and writes natively; trends mean Trend Log
objects, and alarms mean intrinsic reporting with event enrollment and
notification classes, which is genuinely unpleasant.

**This currently costs nothing** — schedules and alarms are explicitly out of
scope. It is listed because that may change, and the cost would land later.

## Where BACnet is better

### It is licensed, and oBIX is not

This decides it. `obixDriver` with `export=true` is a niche addition that this
licence does not carry. `bacnet` is the JACE's reason for existing — it polls
the IRM controllers — and export is available.

And there is a way to need even less of the station's licence: **make Home
Assistant the BACnet server.** Then the JACE only ever acts as a *client*,
which every JACE can do, and writes into Home Assistant's objects. No
`export=true` required on the station at all. Worth knowing for sites whose
licence is thinner than this one's.

### The priority array is standard, not a Niagara arrangement

Under oBIX the 16-level array was reachable only because Niagara's export
descriptor reserved an input, and the safety property depended on Niagara
faulting a descriptor whose level was already linked. Clever, and specific to
one vendor's driver.

In BACnet the priority array *is the standard*: write at a priority,
relinquish by writing Null, `Relinquish_Default` underneath. Every client and
every tool understands it, and `writer.py` was written around exactly this
model — so the rules transfer rather than being adapted.

What is lost is Niagara's **link nub**, which made Framework logic unable to
contend for the reserved level and faulted the configuration otherwise. The
standard offers no equivalent; getting the level right becomes an engineering
discipline rather than something the station refuses to get wrong.

### COV beats long polling

oBIX change notification is the Watch service over HTTP long poll. BACnet has
COV subscriptions: native push, efficient, widely implemented. Straightforwardly
better.

### Reach

oBIX is Niagara-only in practice. BACnet is the industry standard — and this
is the strategic difference. A Home Assistant that speaks BACnet both ways is
visible to **any** head-end, works against the IRM controllers directly, and
is not a one-vendor integration. That is a product; the oBIX client was a
bridge to one station.

It also matches where the expertise already is: `ups-pi-adapter` and
`ups-to-esp32` are BACnet servers, and the licence analysis in
`ups-pi-adapter/tools/vendor_bacnet.py` is better than most.

## What the oBIX work was worth

Not wasted, and not reusable as code either. Be honest about which is which.

**Transfers:** `writer.py` — the level guards, `check_level`,
`classify_readback`, the audit trail. Protocol-pure, and written for the
priority-array model BACnet makes standard. The Home Assistant entity
platforms (`number`, `switch`, `select`, `climate`, `fan`, the held sensors,
the release service) map onto BACnet objects with their data source swapped.

**Does not transfer:** `obix_client.py`, 1,517 lines. And the architecture it
assumed — one station, discovered through one vendor's export table.

**Changes shape:** this stops being a fork of a Niagara bridge. Niagara
becomes one BACnet client among many, which argues for a project of its own
rather than carrying another author's read-only-Niagara licence, name and
issue tracker.

## BACnet/SC — the right answer, not yet available

BACnet/SC (Secure Connect, ASHRAE 135 addendum) would close **both** of the
regressions above. It is a different datalink: WebSocket over **TLS 1.3**,
with per-node operational certificates, hub-and-spoke rather than broadcast.
So it is authenticated, encrypted, and routable — no UDP 47808, no Who-Is
broadcast, no BBMD to cross a subnet. On paper it is better than oBIX on both
counts, because mutual certificate authentication beats HTTP Basic.

It should be the target. It cannot be the prerequisite.

### One thing it does not fix

SC provides **authentication and encryption, not authorization**. An
authenticated SC node can still write priority 1 to any commandable object.
So SC does not remove the need for write-policy enforcement — that stays a
separate concern under either datalink, and it is worth being clear about
before SC gets treated as "the security problem, solved".

### Niagara side: available, but check the licence

Standard in Niagara from **4.11**, and this station is 4.15. However,
Tridium's own datasheet says hosting a hub requires **BACnet/SC licence
features**, and that licensing may be **hub or node only**. At least one hub
is required, and every node holds an outbound connection to a primary hub.

Given that this licence has already surprised us once, read it rather than
assume it. Node-only licensing, or none, changes the topology: the hub then
has to live somewhere else.

Practical notes from the field write-ups: the hub URI path must match on hub
and client, and the default port 443 collides with the station's own web
server on some hardware.

### Home Assistant side: this is the blocker

`bacpypes3` 0.1.1 ships a `websockets` extra and SC **message codecs**. What
it does not ship is a usable **node datalink**: the hub connector, the
Connect-Request / Connect-Accept handshake, TLS **client certificates**,
heartbeat and failover.

That work is [PR #149](https://github.com/JoelBender/BACpypes3/pull/149),
opened 2026-07-03 and **still open** as of 2026-12-07 — actively touched, so
not abandoned, but unmerged after five months. Its author reports verifying it
against a production hub.

Without client certificates there is no SC node, because the operational
certificate *is* the authentication. So SC is not available to a Python add-on
today.

Other routes, if SC were wanted sooner:

- **`bacnet-stack` has `src/bacnet/datalink/bsc`** — full SC in C. It is on
  the exclusion list in `ups-pi-adapter/tools/vendor_bacnet.py` as "websockets,
  not BACnet/IP", so it was scoped out rather than ruled out. Its licences
  have not been through that script's gate, so they are unverified.
- **[`cB-Sigma/bacnet`](https://github.com/cB-Sigma/bacnet)** — pure Go, does
  SC. Client only, so it does not cover the Home Assistant-as-server half.
- **[`GalaxyGorilla/bacnet-shield`](https://github.com/GalaxyGorilla/bacnet-shield)**
  — a proxy that puts an SC (TLS 1.3) front leg on legacy BACnet/IP devices,
  with an IP allow-list, per-client rate limits and **object/property-scoped
  write policy**. Architecturally the most interesting of the three: it gets
  the SC benefit without SC in the Home Assistant stack, and its write policy
  addresses the authorization gap that SC itself leaves open.

### What this means for the build

Build on **BACnet/IP**, and keep the datalink behind an interface so SC drops
in when PR #149 lands rather than becoming a rewrite. Treat the segment as a
trust boundary in the meantime, exactly as recorded above.

And note the scope limit: the IRM controllers do not speak SC. It would secure
the Home Assistant-to-station hop and any other SC-capable node — not the
building.

> `bacpypes3`'s licence metadata is inconsistent: its `pyproject.toml` says
> MIT, a classifier says BSD, and PyPI reports none. Both candidates are
> permissive, but pin a version and record which licence text that version
> actually shipped.

## The two things to settle before building

1. **Which priority level, and how a stuck hold is recovered.** The level is
   the same answer as before — below station logic, 14 or 15. The recovery
   question is new, because BACnet will not expire a hold for us.
2. **Whether the server half already exists.** Responding to Who-Is/I-Am,
   serving an object list, ReadPropertyMultiple, WriteProperty against a real
   priority array and COV *as a server* is the substantial half.
   `magliaral/ha-bacnet-hub` and `BlackCreekInd/ha-bacnet-bridge` are worth an
   hour first. Both default to priorities that are wrong here — 8 is where
   station logic lives, 16 is below fallback — so neither is usable as shipped
   without changing that.

## The station module is retired

**Settled 2026-12-16: the stock `bacnet` driver on the station, no custom
Niagara module, and the BACnet implementation on the Home Assistant side.**

This closes the one question the pivot reopened. `GenesisHaBridge/` and its
Gradle build are deleted rather than parked, because a build nobody runs is a
build nobody maintains, and it was costing more than it returned:

- It delivered **nothing**. Forty-six lines, one frozen enum -- and that enum
  tracked *MQTT broker* states, scaffolding for a station-side MQTT client,
  which needs a licence this station does not carry either. It was parked on a
  branch already dead twice over.
- It needed a local Niagara installation to build at all, because the Tridium
  jars are proprietary and cannot be committed. A clone could not build it.
- It would only ever have worked on a Genesis-controlled site. The stock
  driver works on a customer's station, with nothing to sign or deploy.
- It unlocked no licence. `bacnet` is already licensed here, which is the
  whole reason oBIX was abandoned; a module buys nothing on that front.

What a module would genuinely have bought, recorded so the trade is not
re-litigated from memory: a **self-expiring hold**, and **refusal of level
contention** -- the link nub oBIX got for free from the export descriptor.
Both are real losses. Neither is worth a signed module:

- Expiry is handled client-side. Home Assistant refreshes its holds on an
  interval and the station releases when the writes stop. No station code.
- Contention becomes engineering discipline, as recorded above. With Home
  Assistant at 14 or 15, below station logic, a collision costs a hold that
  does not release -- not a building that misbehaves.

Revisit only if a bench test shows contention actually happening, or if a site
wants the station to police writes rather than trust the client.

### Client before server

**Settled 2026-12-16: the client half first.** This station's licence does
carry BACnet export, so the client path is reachable today and needs nothing
from the server half to be useful -- discover the station's objects, read them,
and read the priority array to see which level is driving. It is also where the
addressing discipline gets established, and everything above inherits it.

The server half stays the strategic one, and the licensing argument for it is
unchanged: with Home Assistant as the server the station is only ever a client,
so no `export=true` is needed anywhere. It is not needed *here*, and it is the
substantial half, so it waits.

### What went with it

`GenesisHaBridge/`, `gradlew`, `gradlew.bat`, `build.gradle.kts`,
`settings.gradle.kts`, `gradle/wrapper/`, `gradle.properties.example`, the
`gradle` Dependabot ecosystem with the test that guarded its ignore rule, and
the `java-kotlin` CodeQL matrix entry. No Java or Kotlin is tracked here any
more, and nothing in the repository needs a Niagara installation to build or
to test.
