# Protocol and architecture decision

> **SUPERSEDED by [DECISION-TRANSPORT.md](DECISION-TRANSPORT.md).** This
> station's licence does not carry `obixDriver` with `export=true`, so the
> architecture below cannot be switched on here. The record is kept as it
> stands rather than rewritten: the reasoning holds wherever oBIX export *is*
> licensed, and the caveat it raised itself — "the one thing that can stop
> this architecture dead and it is invisible until you try" — is exactly what
> happened.

**Settled 2026-12-07: stock `obixDriver`, no custom Niagara module.**

Two corrections from Tobias got us here, and both were right:

1. *"We could add points to write in the Niagara oBIX driver and oBIX HA can write to it. Similar to the
   Modbus Client driver."*
2. *"Can we use the regular Niagara module instead of developing our own one?"*

The answer to both is yes, and the official oBIX driver documentation shipped in
`$niagara_home/modules/docObix-doc.jar` says so explicitly. Everything below is quoted from it rather than
inferred.

## How writing actually works

> *"The ObixNetwork provides a mechanism to **reserve specific inputs** on any writable point
> (BooleanWritable, EnumWritable, NumericWritable, and StringWritable) in the station for op write access.
> Configuration is via the **Obix Export Manager** view on the **Exports** folder of the network."*
>
> *"a **Discover** button is available in which you discover local writable points in the station"*
>
> *"Configure Name and the **Priority level** of the points to expose to oBIX… Points with the Priority
> (input) you define are **reserved for oBIX clients**. Adding this descriptor automatically creates a link
> (nub) on the target writable control point, such that **link contention from within the Framework does not
> occur**."*
>
> — `ExposingWritableControlPointsForExt`

And from the `ObixExport` component reference:

> *"**While many Framework points allow oBIX clients to write a value to them (each action appears as an
> op)**, an ObixExport defines a link to the input property of a specific Framework point, at a particular
> control level."*
>
> *"**fault** indicates that a point does not reference a control point, or that **something is already
> linked into the control point at the priority level specified** in the Priority property."*

Four things follow, and together they dissolve the problem this project started with.

### 1. Discovery is built in

There is a **Discover** button. You do not hand-build 672 descriptors for 224 FCUs — the driver enumerates
every `BooleanWritable`, `EnumWritable`, `NumericWritable` and `StringWritable` in the station and you pick
from the tree. This was the main cost I attributed to the stock path and it is not real.

### 2. Home Assistant gets its own reserved priority input

The descriptor creates a link nub, so **Framework logic cannot contend for that level**, and Niagara puts
the export in **fault** if the level is already linked. You cannot accidentally give Home Assistant the
level the station's own schedule is using — the station refuses the configuration.

### 3. Release is already available — `auto` is an oBIX op

*"each action appears as an op."* A writable point's actions — `set`, `auto`, `override`,
`emergencyAuto`, `emergencyOverride` — are exposed to oBIX clients. So:

- **Release** is invoking `auto` at that level. It exists; it is not a gap.
- **`override` with a duration** is also an op, and `BOverride` carries a `duration` that Niagara expires by
  itself (`BNumericOverride(BRelTime, double)` is a real constructor in 4.15). A hold that expires on its own
  is a hold that survives Home Assistant being restarted or upgraded.

This was the one unknown that justified a custom module. It is answered.

### 4. The hazard is a configuration choice, not a protocol problem

`PLAN-TWO-WAY.md` refused two-way because *"a point held from Home Assistant looks normal in the BMS while
the station's own schedule quietly stops working."* That is true **only if Home Assistant's level sits above
the station's own logic.**

So don't put it there. **Give oBIX a level BELOW the station's logic** — station schedule at 8, Home
Assistant at 14 or 15, fallback beneath. Then:

- The station's own logic always wins. Home Assistant acts only when nothing above it is driving.
- A hold Home Assistant forgot to release **cannot break the building** — it is beneath everything that runs
  it.
- The station enforces the arrangement, because a colliding level faults the export.

That is a better safety property than anything a bridge could implement, and it is one drop-down.

## Decision

**Stock `obixDriver` export table + a Home Assistant integration. No custom Niagara module.**

| | |
|---|---|
| Station side | `ObixServer.Enabled = true`; `Exports` folder; Discover; one descriptor per writable point at a level **below** station logic |
| Write | oBIX write to the reserved input, or the point's `override` op with a duration |
| Release | the point's `auto` op |
| HA side | fork [`rellis-erigon/Niagara--HA`](https://github.com/rellis-erigon/Niagara--HA) (MIT) and add the write path its `ObixClient` never had |
| Niagara module | **not needed** |

Nothing to deploy to a JACE, nothing to sign, no BACnet, no MQTT broker, works on a customer's station, and
one protocol for reads, writes, histories and alarms.

### The one real caveat: the licence

> *"To support an oBIX server, the obixDriver license must contain the attribute **`export=true`** and be
> licensed for the **web** feature."*
>
> — `LicenseRequirement-OBIXDriver`

The oBIX **client** comes with the `obixDriver` feature; the **server** needs `export=true`. Check this per
site before promising two-way, because it is the one thing that can stop this architecture dead and it is
invisible until you try. If a customer's JACE lacks it, the fallbacks are BACnet (stock `bacnet` driver,
release by NULL write) or, on a Genesis-controlled site, the module.

## What happened to the module

`GenesisHaBridge/` stays in the repository, scaffolded and building, but it is **parked**. Its only
remaining advantage was a station-side dead-man release, and that is no longer needed: a level below station
logic cannot hurt the building, and `override`-with-duration expires by itself. It is worth keeping for a
site with no oBIX export licence, or if query-based discovery and push-instead-of-poll ever become worth a
signed module on their own. It is not worth building to get two-way control.

## What is still worth proving on a bench

Not the architecture — that is decided. Only the request shapes, so the HA client is written against
observed behaviour rather than a guess: see [BENCH-RELEASE-TEST.md](BENCH-RELEASE-TEST.md), now a short
confirmation rather than an investigation.

## Sources

- **`$niagara_home/modules/docObix-doc.jar`** — the official oBIX driver guide, 4.15.1.16:
  `ExposingWritableControlPointsForExt`, `obixDriver-ObixExport`, `EnablingAnOBIXServer`,
  `LicenseRequirement-OBIXDriver`. Everything decisive above is from here.
- Niagara 4.15.1.16 javadoc, `javax.baja.control` / `.util` / `javax.baja.status` —
  `BIWritablePoint.getInProperty(BPriorityLevel)`, `BStatusValue.setStatusNull(boolean)`,
  `BNumericOverride(BRelTime, double)`, `BOverride.duration`
- [rellis-erigon/Niagara--HA](https://github.com/rellis-erigon/Niagara--HA) — the read bridge to fork, and its `PLAN-TWO-WAY.md`
- [Niagara 4 components: slots, facets, links and the priority array](https://ilovebms.com/articles/niagara-4-components-slots-facets/) — priority scan, null handling, fallback
- [Morrine74/ha-bacnet](https://github.com/Morrine74/ha-bacnet) — the BACnet fallback, should a site lack the oBIX export licence
