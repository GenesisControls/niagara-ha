# Is oBIX the right protocol?

**Revised 2026-12-07** after Tobias's correction: *"we could add points to write in the Niagara oBIX
driver and oBIX HA can write to it. Similar to the Modbus Client driver."*

That is correct and it changes the verdict. The first draft of this document said oBIX was "the wrong way
to write a station". That was too strong, and it was wrong for the usual reason — it read the *default*
export (the whole tree, read-only) as the only export there is.

## The corrected picture

oBIX in Niagara has **two** faces, and only the first is what you get for free:

1. **The implicit tree.** Enable the servlet and the station's points appear under `/obix/config/...`,
   writability following the point contract and the oBIX user's permissions. This is what the prior-art
   bridge reads, and on a real station it exported 897 HVAC command points as read-only.
2. **An export table of descriptors you add deliberately** — `ObixExport` objects, one per point, exactly
   the way a Modbus server point map is built. Each descriptor advertises a `writePoint` operation, and
   each carries its **own `priority` property**: Tridium's engineering notes say an oBIX export object's
   Config tab has *"priority — The priority to be used for writing values at the prioritizedOutput"*
   (defaulting to 16 for the R2 export objects; the N4 descriptor's op defaults to `level_10`, and levels
   1–16 are all permitted).

So **writing over oBIX is an engineered, supported path, not a hack.** You add the points you intend to be
writable, set the level on each, and the oBIX client writes values to them. The Modbus analogy is the right
mental model and it is the one to design against.

## What that does and does not change

**Changed:** oBIX is viable for two-way on its own. No module to deploy, no second protocol, no licence —
and it still works on a customer's station where you cannot install anything. That is a big deal and it
makes the no-module path the default rather than the fallback.

**Not changed, and still the crux: release.**

- A write lands at the descriptor's level and **holds it until released**. That is the hazard
  `PLAN-TWO-WAY.md` refused to ship, and it is unaffected by how the point got exported.
- Niagara clears a hold when the override times out, or when an `auto` action is issued **at that same
  level**. Nothing in the oBIX servlet is documented as exposing that.
- There are two candidate routes, and **both need proving on hardware before any write ships**:
  - **Invoke the point's `auto` action through oBIX.** oBIX `POST` invokes operations, so if the export
    advertises `auto` (or `override`, which carries a `duration` Niagara expires by itself — `BOverride`
    has a `duration` property and `BNumericOverride(BRelTime, double)` is a real constructor), release
    becomes a normal client call and self-expiry comes free.
  - **Engineer release in the station.** A second exported `BooleanWritable` per device — "HA release" —
    linked to station logic that calls `auto` at the level. Ugly, more descriptors, and entirely reliable.

If neither is proven, oBIX still does not get a write, for the same reason as before: **a transport that
cannot give a point back does not get to take one.**

**Also not changed:** the priority is fixed per descriptor, not chosen per write. On reflection that is a
**feature**. Home Assistant cannot ask for level 1. The engineer who knows the plant sets the level in the
station, and the bridge can only supply a value. That is a better safety property than BACnet's, where the
client names the priority on every write.

## The alternatives, with that correction applied

| Option | Writes | Priority | Release | Station work | Works on a station you don't own |
|---|---|---|---|---|---|
| **oBIX implicit tree** | contract + permissions only | fixed, uncontrolled | ✗ | none | ✓ |
| **oBIX export table** | ✓ per added descriptor | **set per descriptor, in the station** | needs proving (`auto` op, or engineered) | per-point, Modbus-like | ✓ |
| **BACnet/IP** | WriteProperty | client names it per write | ✓ NULL write — standard, universal | export table | ✓ |
| **Niagara MQTT driver** | subscribe points | engineered per point | engineered | per-point + licence | ✗ |
| **JSON Toolkit** `SetPointHandler` | writes a named slot | ✓ target `in8` directly | write null to the slot | licence | ✗ |
| **Own Niagara module** | full Baja API | any level, per point | native `auto` + duration | deploy a signed module | ✗ |

BACnet's edge is now narrower than the first draft claimed: its advantage is that release is *proven and
universal*, not that oBIX cannot write. If the oBIX `auto` route works, oBIX wins on simplicity.

## Recommendation

**Prove the oBIX release path first. It is cheap, and it decides everything downstream.**

One station, one `NumericWritable`, one export descriptor at level 10:

1. Write a value. Confirm it lands and that `getActiveLevel()` reports level 10.
2. Try to invoke `auto` over oBIX. Does the descriptor advertise it? Does `POST` to it release the level?
3. Try `override` with a `duration`. Does Niagara expire it by itself?
4. Try writing a null-status value to the descriptor. What happens?

That is an afternoon on a bench JACE and it collapses the option space:

- **If `auto` or `override`-with-duration works over oBIX** → build the oBIX export-table bridge. No
  module, no BACnet, works everywhere, self-expiring holds. This becomes the whole project.
- **If it does not** → the station has to participate in release regardless, and at that point a signed
  Genesis module is less work than engineering a release point per device *and* strictly better: discovery
  by query instead of a tree walk, push instead of polling, any level per point, native release, and a
  **station-side dead-man** that survives the bridge dying. Nothing external can offer that last one.

The module scaffold already in this repo (`GenesisHaBridge/`) is not wasted either way — the write rules in
[WRITE-PATH.md](WRITE-PATH.md) are transport-independent, and the module remains the right answer for
Genesis-controlled sites even if oBIX turns out to be enough for customer ones.

## What is true regardless of transport

Phase 0 of the prior-art plan still comes first, and the export table is now the answer to it: on the
reference station **nothing worth writing was writable**, because nothing had been exported for writing. A
`checkWritability` probe that reports, per point, whether it is a writable type, whether the user has write
permission, and what the priority array currently holds, is the first useful thing to build on any path.

## Sources

- [rellis-erigon/Niagara--HA](https://github.com/rellis-erigon/Niagara--HA) — prior art, and its `PLAN-TWO-WAY.md`
- [UsamaIqbal0304/obix-mcp](https://github.com/UsamaIqbal0304/obix-mcp) — `BObixExport`'s `writePoint` op and its `priority` default of `level_10`, derived from the shipped Niagara 4.15 jars; the author states it was never run against a JACE
- [Niagara Engineering Notes](https://downloads.onesight.solutions/Tridium/Niagara%204%20Documents/niagara_engineering_notes_8-7-2025.pdf) — oBIX export object `priority`, defaults to 16
- [Niagara 4 components: slots, facets, links and the priority array](https://ilovebms.com/articles/niagara-4-components-slots-facets/) — priority scan, null handling, fallback
- Niagara 4.15.1.16 javadoc, `javax.baja.control` / `javax.baja.control.util` / `javax.baja.status` — `BIWritablePoint.getInProperty(BPriorityLevel)`, `BStatusValue.setStatusNull(boolean)`, `BNumericOverride(BRelTime, double)`, `BOverride.duration`
- [Niagara JSON Toolkit Guide](https://downloads.onesight.solutions/Tridium/Niagara%204%20Documents/niagara_json_toolkit_guide_8-7-2025.pdf) — `SetPointHandler`, `runAsUser`, write slot
- [Morrine74/ha-bacnet](https://github.com/Morrine74/ha-bacnet) — `bacnet.write_property` with priority 1–16
- [CervezaStallone/Home-Assistant-BACnet-integration #236](https://github.com/CervezaStallone/Home-Assistant-BACnet-integration/issues/236) — priority slot vs `Relinquish_Default`
