# The write path

For the architecture in [DECISION-TRANSPORT.md](DECISION-TRANSPORT.md): **BACnet**,
with Home Assistant as both a BACnet client and a BACnet server.
[DECISION.md](DECISION.md) is superseded — oBIX export is not licensed on the
target station — and sections 1 to 3 below have been rewritten because of it.
Sections 4 to 6 were always transport-independent and stand as they were.

## 0. The safety property inverted. Read this first.

This is the most consequential consequence of moving to BACnet, and it is the
opposite of what earlier drafts of these documents instructed.

**Under oBIX the station chose the priority level.** It lived on the export
descriptor, engineered in Workbench by whoever commissioned the station. Home
Assistant supplied a value and *could not ask for a level*. That was
structural: the client had no way to express a level, so no client bug could
write to the wrong one. [BENCH-RELEASE-TEST.md](BENCH-RELEASE-TEST.md) says
"**Do not add one.**" For oBIX that was right.

**Under BACnet the client chooses.** BACnet's WriteProperty carries the
priority as a parameter. There is no export descriptor, and a client that does
not supply a priority writes at 16. So the client *necessarily* names a level,
and the safety property moves from **structural** to **procedural**: the level
is now only as safe as this code and its configuration.

What follows from that, and is not optional:

- **Levels 1 and 2 are refused in code**, on every path, with no configuration
  that can turn it off. Life safety. This was always the rule; it is now the
  *only* mechanism rather than a backstop.
- **The configured level is the only level written.** It is set once, per
  installation, and no entity, service call or automation may pass one. The
  function that writes takes a value, not a value and a level.
- **Read the priority array back** and report which level is actually winning.
  Under oBIX a wrong level would have faulted the descriptor at engineering
  time. Nothing faults now, so the only detection is observation.
- Two station-side guards that oBIX gave free are **gone**: the **link nub**
  that stopped Framework logic contending for Home Assistant's input, and the
  **fault** Niagara raised if the chosen level was already linked. The BACnet
  standard has no equivalent. Getting the level right is engineering
  discipline, not something the station refuses to get wrong.

## 1. Priority: below the station's own logic

The level itself is unchanged, and was the right answer under either transport.

| Level | Who |
|---|---|
| 1–2 | Life safety. **Never Home Assistant.** |
| 8 | Manual operator — typically the station's own |
| **14–15** | **Home Assistant.** Below anything that runs the building. |
| 16 | What a BACnet client gets if it names no priority — below Home Assistant's own level |
| Relinquish_Default | The point's value when all 16 levels are null |

Why this is the whole safety story: upstream's `PLAN-TWO-WAY.md` refused
two-way because a forgotten hold would stop the station's schedule working. At
level 14 a forgotten hold **cannot** — everything above it still wins, and
Home Assistant only takes effect when nothing above it is driving.

Note what changed and what did not. The *hazard* is still a drop-down: a hold
at 14 cannot break the building. What is no longer free is the *guarantee* that
14 is what gets written.

## 2. There is no hold that expires itself

Under oBIX, `override` carried a `duration` and the station released the level
when it lapsed. That is why the earlier design needed no dead-man timer, and
why [DECISION.md](DECISION.md) could park the station module.

**BACnet has no timed override.** A priority written stays written until
something writes Null to it. If Home Assistant dies holding level 14, it holds
until a person notices.

So a hold must be made to expire by engineering instead of by protocol. Two
routes, and they are not exclusive:

| Route | How | Cost |
|---|---|---|
| **Client refresh** | Home Assistant rewrites its holds on an interval; the station releases the level when the writes stop | No station work, but depends on the station being configured to notice |
| **Station watchdog** | A per-point timer in the station relinquishes level 14 after a quiet period | Station-side work, and the station now runs stock components only — so it has to be built from those, not from a custom module |

Keep this in proportion: it is a **recovery** problem, not a safety one. A
stuck hold at 14 still sits below station logic and cannot hurt the building —
it just quietly stops Home Assistant's own control from being releasable
without someone intervening. That is an operational regression against oBIX,
honestly recorded, not a hazard.

It briefly reopened the station-module question that
[DECISION.md](DECISION.md) closed. That is now settled the same way and for
good: no custom module, stock `bacnet` only, expiry by client refresh. See
[DECISION-TRANSPORT.md](DECISION-TRANSPORT.md).

## 3. Release is a first-class action

**Release is writing Null at the priority** — BACnet's relinquish. Not an
action, not an op: the same WriteProperty with no value. Every client and every
tool understands it, which is the one place BACnet is plainly better than the
arrangement it replaced.

Every writable entity ships with a release, and the release is as easy to reach
as the write. Derive a **held** binary sensor from the point's active priority
so a card never shows a setpoint as normal while Home Assistant is holding it.

Reading the priority array is how "held" is known, and it is also how a release
is confirmed: after writing Null, level 14 must read as null. A release that is
reported without being verified is the same class of mistake as an unverified
write.

## 4. Writability is never inferred

A commandable BACnet object means "this may be written". It does not mean
"writing this is sensible".

- An **Allow writing** flag per point, off by default, **independent of
  Expose**. Seeing a point and driving it are different decisions and get
  different switches.
- A **pattern backstop** refuses accumulators outright, anchored: `*Total`,
  `*Yesterday`, `*ThisMonth`, `*Consumption`. Flag or no flag. On the prior-art
  reference station 132 of 303 writable points were resettable meter totals,
  and writing one corrupts the energy dashboard derived from it.
- String metadata (`Object_Name`, `Description`) is never written from Home
  Assistant. It is writable because it is an ordinary property, not because
  anyone wants HA renaming plant.

One BACnet-specific addition: **presence of a priority array is the test for
commandability**, not the object type. An Analog Value without a
`Priority_Array` property is not commandable, and a write to its
`Present_Value` either errors or — worse, on some implementations — takes
effect with no priority semantics at all.

## 5. Write, read back, confirm

Acceptance is not application. A write at a lower priority than an existing
hold is accepted, returns cleanly, and changes nothing at the output — which is
the normal case here by design.

- Re-read after writing. Surface a mismatch rather than showing the optimistic
  value.
- **Expect "accepted but not applied" to be ordinary**, not an error: if the
  station is driving the point from above, that is the system working. Show it
  as *overruled by the station*, not as a failure.
- Log every write: point, old value, new value, level, who asked. A building
  that moves unexpectedly needs an audit trail.

BACnet makes this easier than oBIX did: the priority array is a readable
property, so "which level is winning" is a direct question rather than an
inference. Read `Priority_Array` and `Present_Value` together.

## 6. Prove it small

- A **dry-run mode** that logs what would be written and writes nothing, so
  bindings can be checked against a live station safely.
- **One unit first.** 224 air conditioners is not where to discover the level
  was wrong.
- A **writability probe** per point: is it commandable, does it have a priority
  array, what does that array currently hold, and what is the
  `Relinquish_Default`. On the reference station this alone would have shown
  that nothing had been exported for writing at all.

And one that BACnet adds: **the segment is a trust boundary.** BACnet/IP has no
authentication and no encryption, so any host on the subnet can write any
commandable object at any priority, including 1. Every rule in this document
protects against *our own bugs*. None of it is a security control, and network
segmentation is the only real one until BACnet/SC is usable — see
[ARCHITECTURE-BACNET.md](ARCHITECTURE-BACNET.md).

## Entity mapping

| Point | Becomes |
|---|---|
| Binary Value / Binary Output, commandable | `switch` |
| Analog Value / Analog Output, commandable | `number`, with the object's own min/max and resolution |
| Multi-state Value / Multi-state Output, commandable | `select`, from `State_Text` |
| a grouped set of objects for one unit | one `climate` — room temp, setpoint, mode, run status |

This mapping is unchanged from the oBIX design apart from the object types, and
that is the point: the Home Assistant entity platforms were written against the
priority-array model, which BACnet makes standard. **No entity id or attribute
name changes** when the transport underneath them does.
